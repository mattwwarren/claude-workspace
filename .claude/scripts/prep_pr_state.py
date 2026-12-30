#!/usr/bin/env python3
"""
PR preparation state management: gate detection, scope tracking, state persistence.

Subcommands:
  detect-gates  — Auto-detect quality gates from project files + CLAUDE.md overrides
  snapshot      — Capture diff metrics, append to state
  check-scope   — Compare latest vs initial snapshot, report growth
  status        — Show current cycle state
  clean         — Remove state file
  gate-timeout  — Slow-gate signal threshold for a named gate
  gate-pass     — Record a gate pass at HEAD, or check whether one still applies
  gate-ci-evidence — Whether green CI at a PR's live head proves a gate (opt-in)
  ci-deferral   — Which detected gates the base branch maps to CI checks (create path)
  ci-reuse-plan — Per detected gate: skip (CI green, or required on the base
                  branch and unfinished), park (CI pending/red) or run
  gate-run      — Run a detected gate by name; a host_slot gate first takes the
                  host-wide slot (exit 75 with CW_GATE_SLOT_BUSY: not run, re-issue)
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from types import ModuleType

# resolve(): an installed per-file symlink must still find its sibling script.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gate_slot

try:
    yaml: ModuleType | None = import_module("yaml")
except ImportError:  # pragma: no cover - downstream repo without PyYAML
    yaml = None

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

# State file lives in the repo's .claude/ directory
STATE_FILE = Path(".claude/prep-pr-state.json")

# Per-repo config, read for quality_gates.timeouts (cwd-relative like STATE_FILE)
PROJECT_CONFIG_PATH = Path(".claude/project-config.yaml")

# Scope creep thresholds
SCOPE_FILE_COUNT_THRESHOLD = 0.30  # 30% increase
SCOPE_LINE_COUNT_THRESHOLD = 0.50  # 50% increase

# Minimum fields expected in numstat output (additions, deletions, filename)
_NUMSTAT_MIN_FIELDS = 2

# Minimum snapshots needed for scope comparison
_MIN_SNAPSHOTS_FOR_SCOPE = 2


# --- Data Models ---


@dataclass
class Gate:
    """A quality gate command."""

    name: str
    command: str
    autofix: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        result: dict[str, Any] = {"name": self.name, "command": self.command}
        if self.autofix:
            result["autofix"] = self.autofix
        if gate_slot.uses_all_cores(self.command):
            result["host_slot"] = True
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Gate:
        """Create from dictionary."""
        return cls(
            name=data["name"],
            command=data["command"],
            autofix=data.get("autofix"),
        )


@dataclass
class ScopeSnapshot:
    """A snapshot of diff metrics at a point in time."""

    timestamp: str
    cycle: int
    files: list[str]
    additions: int
    deletions: int
    directories: list[str]

    @property
    def file_count(self) -> int:
        """Number of files changed."""
        return len(self.files)

    @property
    def line_count(self) -> int:
        """Total lines changed."""
        return self.additions + self.deletions

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScopeSnapshot:
        """Create from dictionary."""
        return cls(**data)


@dataclass
class GatePass:
    """A gate that passed at ``sha`` with ``command`` on a clean worktree."""

    name: str
    command: str
    sha: str
    recorded: str
    skipped_at: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GatePass:
        """Create from dictionary."""
        return cls(
            name=data["name"],
            command=data["command"],
            sha=data["sha"],
            recorded=data["recorded"],
            skipped_at=list(data.get("skipped_at", [])),
        )


@dataclass
class PrepPrState:
    """Complete state for a prep-pr session."""

    base_branch: str
    current_cycle: int = 0
    max_cycles: int = 3
    snapshots: list[ScopeSnapshot] = field(default_factory=list)
    gates: list[Gate] = field(default_factory=list)
    detected_from: list[str] = field(default_factory=list)
    started: str = ""
    updated: str = ""
    gate_passes: list[GatePass] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Set timestamps if not already set."""
        if not self.started:
            self.started = datetime.now(UTC).isoformat()
        if not self.updated:
            self.updated = self.started

    def to_dict(self) -> dict[str, Any]:
        """Convert state to dictionary for JSON serialization."""
        return {
            "base_branch": self.base_branch,
            "current_cycle": self.current_cycle,
            "max_cycles": self.max_cycles,
            "snapshots": [s.to_dict() for s in self.snapshots],
            "gates": [g.to_dict() for g in self.gates],
            "detected_from": self.detected_from,
            "started": self.started,
            "updated": self.updated,
            "gate_passes": [p.to_dict() for p in self.gate_passes],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PrepPrState:
        """Create state from dictionary."""
        data["snapshots"] = [
            ScopeSnapshot.from_dict(s) for s in data.get("snapshots", [])
        ]
        data["gates"] = [Gate.from_dict(g) for g in data.get("gates", [])]
        data["gate_passes"] = [
            GatePass.from_dict(p) for p in data.get("gate_passes", [])
        ]
        return cls(**data)

    def add_snapshot(self, snapshot: ScopeSnapshot) -> None:
        """Add a scope snapshot and update timestamp."""
        self.snapshots.append(snapshot)
        self.updated = datetime.now(UTC).isoformat()

    def increment_cycle(self) -> bool:
        """Increment cycle counter. Returns True if within limit."""
        self.current_cycle += 1
        self.updated = datetime.now(UTC).isoformat()
        return self.current_cycle <= self.max_cycles


# --- Persistence ---


def load_state() -> PrepPrState | None:
    """Load state from JSON file."""
    if not STATE_FILE.exists():
        return None
    try:
        data = json.loads(STATE_FILE.read_text())
        return PrepPrState.from_dict(data)
    except (json.JSONDecodeError, OSError, KeyError, TypeError):
        logger.exception("Failed to load prep-pr state")
        return None


def save_state(state: PrepPrState) -> None:
    """Save state to JSON file."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state.updated = datetime.now(UTC).isoformat()
    STATE_FILE.write_text(json.dumps(state.to_dict(), indent=2) + "\n")


def clean_state() -> bool:
    """Remove state file. Returns True if removed."""
    if STATE_FILE.exists():
        STATE_FILE.unlink()
        logger.info("Removed %s", STATE_FILE)
        return True
    logger.info("No state file to remove")
    return False


# --- Git Helpers ---


def _git_env() -> dict[str, str]:
    """``os.environ`` without ``GIT_*``, for every git launch here (#3078).

    Run inside a git hook, the inherited ``GIT_DIR``/``GIT_WORK_TREE``/
    ``GIT_INDEX_FILE`` would point git at the hook's repository instead of the
    one this script was aimed at. Same rule as ``cw._git.git_clean_env``; a
    local copy because this script must not import ``cw``.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _run_git(args: list[str], *, default: str = "", quiet: bool = False) -> str:
    """Run a git command and return stdout.

    Returns *default* (empty string unless given) on failure instead of raising.
    A failure is logged unless *quiet*, for callers where failing is the normal
    fallback path rather than a problem worth a warning.
    """
    cmd = ["git", *args]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            env=_git_env(),
        )
    except FileNotFoundError:
        if not quiet:
            logger.exception("git not found")
        return default
    except subprocess.CalledProcessError as e:
        if not quiet:
            logger.warning(
                "git command failed: %s\n%s", " ".join(cmd), e.stderr.strip()
            )
        return default
    return result.stdout.strip()


# --- Gate Detection ---


# What `npm init` writes as scripts.test: a placeholder, not a test suite.
_NPM_INIT_TEST_PLACEHOLDER = 'echo "Error: no test specified" && exit 1'
_TSCONFIG = "tsconfig.json"
_NPM_SCRIPT_LINT = "lint"
_NPM_SCRIPT_TYPECHECK = "typecheck"
_NPM_SCRIPT_TEST = "test"


def _package_json_scripts(path: Path) -> dict[str, object]:
    """``scripts`` declared in *path*, or ``{}`` when unreadable or malformed.

    Read errors warn and degrade to no scripts, as the gate-timeout reader does.
    There is no fallback to a static gate triple: a package.json that cannot be
    parsed cannot run ``npm run`` anyway.
    """
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring scripts in %s: %s", path, exc)
        return {}
    if not isinstance(data, dict):
        return {}
    scripts = data.get("scripts")
    if not isinstance(scripts, dict):
        return {}
    return {key: value for key, value in scripts.items() if isinstance(key, str)}


def _usable_script(scripts: dict[str, object], name: str) -> bool:
    """True when *name* is declared as a non-blank string."""
    value = scripts.get(name)
    return isinstance(value, str) and bool(value.strip())


def _package_json_gates(cwd: Path) -> list[Gate]:
    """npm gates derived from the branch's own package.json and root tsconfig.

    lint and test come from declared ``scripts``; typecheck prefers
    ``scripts.typecheck`` (a workspaces root has no tsconfig) and falls back to
    ``npx tsc --noEmit`` only when a root tsconfig.json exists.
    """
    scripts = _package_json_scripts(cwd / "package.json")
    gates: list[Gate] = []
    if _usable_script(scripts, _NPM_SCRIPT_LINT):
        gates.append(
            Gate(
                name=_NPM_SCRIPT_LINT,
                command="npm run lint",
                autofix="npm run lint -- --fix",
            )
        )
    if _usable_script(scripts, _NPM_SCRIPT_TYPECHECK):
        gates.append(Gate(name=_NPM_SCRIPT_TYPECHECK, command="npm run typecheck"))
    elif (cwd / _TSCONFIG).is_file():
        gates.append(Gate(name=_NPM_SCRIPT_TYPECHECK, command="npx tsc --noEmit"))
    if (
        _usable_script(scripts, _NPM_SCRIPT_TEST)
        and str(scripts[_NPM_SCRIPT_TEST]).strip() != _NPM_INIT_TEST_PLACEHOLDER
    ):
        gates.append(Gate(name=_NPM_SCRIPT_TEST, command="npm test"))
    return gates


# Default gate commands per ecosystem marker file. A value is either a fixed list
# or a resolver that inspects the project (package.json scripts).
ECOSYSTEM_GATES: dict[str, list[Gate] | Callable[[Path], list[Gate]]] = {
    "pyproject.toml": [
        Gate(
            name="ruff",
            command="uv run ruff check .",
            autofix="uv run ruff check --fix .",
        ),
        Gate(
            name="ruff-format",
            command="uv run ruff format --check .",
            autofix="uv run ruff format .",
        ),
        Gate(name="mypy", command="uv run mypy ."),
        Gate(name="pytest", command="uv run pytest"),
    ],
    "package.json": _package_json_gates,
    "Cargo.toml": [
        Gate(name="clippy", command="cargo clippy -- -D warnings"),
        Gate(name="test", command="cargo test"),
    ],
    "go.mod": [
        Gate(name="vet", command="go vet ./..."),
        Gate(name="test", command="go test ./..."),
    ],
}


# --- Gate Timeout / Liveness (#1432) ---

# Per-gate threshold (seconds) at which a gate counts as slow. A signal
# threshold only, never a budget: no gate is ended because it ran past it
# (#4268, ADR-0014). The codex fix loop reads ``foreground_ceiling_s`` to
# raise ``gate_slow``; every quality gate itself runs as a gate job with no
# time limit. Tunable per-gate; unlisted gates fall back to
# GATE_TIMEOUT_FALLBACK_SECONDS. Keys match by longest hyphen-delimited
# prefix of the gate name (see gate_timeout_seconds), so derived names such
# as ``pytest-integration`` inherit the ``pytest`` threshold.
GATE_TIMEOUT_DEFAULTS: dict[str, int] = {
    "mypy": 600,
    "pytest": 600,
    "pre-commit": 480,
}
GATE_TIMEOUT_FALLBACK_SECONDS: int = 480

# The Bash tool's own foreground timeout cap (600000 ms). A configured ceiling
# above it cannot be honoured, so every resolved ceiling is clamped to it (#2758).
BASH_FOREGROUND_CAP_SECONDS: int = 600

# project-config.yaml location of per-repo ceiling overrides:
# quality_gates.timeouts.<gate-name>: <seconds> (#2758).
GATE_TIMEOUT_CONFIG_SECTION = "quality_gates"
GATE_TIMEOUT_CONFIG_KEY = "timeouts"

# One ``key: value`` entry line inside the canonical timeouts block, and the
# integer shape the PyYAML-free scanner converts (anything else stays a string
# so the shared validator rejects it, as PyYAML's float/bool/str would be).
_TIMEOUT_ENTRY_RE = re.compile(r"(?P<key>[^\s:]+):[ ]+(?P<value>\S.*)")
_INT_RE = re.compile(r"-?\d+")


def _matching_key(name: str, table: Mapping[str, object]) -> str | None:
    """Longest hyphen-delimited prefix of *name* that is a key of *table*.

    The full name first, then with trailing ``-segment`` parts dropped one at a
    time, so ``pytest-integration`` matches ``pytest`` and ``pre-commit`` still
    matches its own exact key. None when no prefix is a key.
    """
    parts = name.split("-")
    for end in range(len(parts), 0, -1):
        prefix = "-".join(parts[:end])
        if prefix in table:
            return prefix
    return None


def gate_timeout_seconds(name: str) -> int:
    """Foreground ceiling for a gate by name, falling back to the default.

    Lookup is by longest hyphen-delimited prefix (see ``_matching_key``), so a
    derived name such as ``pytest-integration`` resolves to ``pytest``.
    """
    key = _matching_key(name, GATE_TIMEOUT_DEFAULTS)
    if key is None:
        return GATE_TIMEOUT_FALLBACK_SECONDS
    return GATE_TIMEOUT_DEFAULTS[key]


def _non_canonical(detail: str) -> ValueError:
    msg = (
        f"{GATE_TIMEOUT_CONFIG_SECTION}.{GATE_TIMEOUT_CONFIG_KEY} is not in the "
        f"canonical block shape the PyYAML-free reader needs ({detail})"
    )
    return ValueError(msg)


def _timeouts_block(lines: list[str]) -> list[str]:
    """Stripped entry lines under a column-0 ``quality_gates:`` / ``timeouts:``.

    The block ends at the first line indented at or below ``timeouts:``. Raises
    ValueError on an inline (flow-style) value for either key.
    """
    section_header = f"{GATE_TIMEOUT_CONFIG_SECTION}:"
    key_header = f"{GATE_TIMEOUT_CONFIG_KEY}:"
    in_section = False
    block_indent: int | None = None
    block: list[str] = []
    for line in lines:
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if block_indent is not None:
            if indent <= block_indent:
                break
            block.append(stripped)
        elif indent == 0:
            in_section = stripped == section_header
            if not in_section and stripped.startswith(section_header):
                raise _non_canonical(stripped)
        elif in_section and stripped.startswith(key_header):
            if stripped != key_header:
                raise _non_canonical(stripped)
            block_indent = indent
    return block


def _scan_timeouts(text: str) -> dict[object, object]:
    """Read ``quality_gates.timeouts`` without PyYAML (canonical block shape).

    Comment lines and trailing `` #`` comments are dropped. Integer values
    become ``int``; any other value stays a string for the validator to reject.
    Raises ValueError on an entry that is not ``key: value``.
    """
    lines = [_strip_inline_comment(line).rstrip() for line in text.splitlines()]
    lines = [
        line for line in lines if line.strip() and not line.lstrip().startswith("#")
    ]
    entries: dict[object, object] = {}
    for entry in _timeouts_block(lines):
        match = _TIMEOUT_ENTRY_RE.fullmatch(entry)
        if match is None:
            raise _non_canonical(entry)
        value = match["value"]
        entries[match["key"]] = int(value) if _INT_RE.fullmatch(value) else value
    return entries


def _nested_mapping(
    parent: Mapping[object, object], key: str
) -> Mapping[object, object]:
    """``parent[key]`` as a mapping: absent/null is empty, anything else raises."""
    child = parent.get(key)
    if child is None:
        return {}
    if not isinstance(child, dict):
        msg = f"{key} is not a mapping"
        raise TypeError(msg)
    return child


def _parse_timeouts(text: str) -> Mapping[object, object]:
    """The raw ``quality_gates.timeouts`` mapping from config *text*."""
    if yaml is None:
        return _scan_timeouts(text)
    doc = yaml.safe_load(text)
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        msg = "root is not a mapping"
        raise TypeError(msg)
    section = _nested_mapping(doc, GATE_TIMEOUT_CONFIG_SECTION)
    return _nested_mapping(section, GATE_TIMEOUT_CONFIG_KEY)


def load_timeout_overrides(config_path: Path = PROJECT_CONFIG_PATH) -> dict[str, int]:
    """Valid ``quality_gates.timeouts`` entries from *config_path*.

    A missing file is silently empty. An unreadable or malformed file, or a
    wrong shape at either level (TypeError), logs a warning and yields ``{}``.
    Each entry needs a string key and a positive integer (not bool) value; an
    invalid entry is logged and skipped without affecting its siblings.
    """
    if not config_path.exists():
        return {}
    errors: tuple[type[Exception], ...] = (OSError, ValueError, TypeError)
    if yaml is not None:
        errors = (*errors, yaml.YAMLError)
    try:
        raw = _parse_timeouts(config_path.read_text(encoding="utf-8"))
    except errors as exc:
        logger.warning("Ignoring gate timeouts in %s: %s", config_path, exc)
        return {}
    overrides: dict[str, int] = {}
    for key, value in raw.items():
        if (
            isinstance(key, str)
            and isinstance(value, int)
            and not isinstance(value, bool)
            and value > 0
        ):
            overrides[key] = value
        else:
            logger.warning(
                "Ignoring %s.%s.%s = %r in %s: not a positive integer of seconds",
                GATE_TIMEOUT_CONFIG_SECTION,
                GATE_TIMEOUT_CONFIG_KEY,
                key,
                value,
                config_path,
            )
    return overrides


def resolve_gate_timeout(
    name: str, config_path: Path = PROJECT_CONFIG_PATH
) -> dict[str, Any]:
    """Resolve a gate's foreground ceiling: config override, default, clamp.

    A configured key (exact or longest hyphen prefix) wins over the built-in
    table. The result is clamped to the Bash tool's 600 s foreground cap, and
    ``clamped``/``note`` say so when the clamp changed it.
    """
    overrides = load_timeout_overrides(config_path)
    key = _matching_key(name, overrides)
    configured = overrides[key] if key is not None else None
    value = configured if configured is not None else gate_timeout_seconds(name)
    clamped = value > BASH_FOREGROUND_CAP_SECONDS
    note = (
        f"configured {value}s exceeds the {BASH_FOREGROUND_CAP_SECONDS}s Bash "
        f"foreground cap; using {BASH_FOREGROUND_CAP_SECONDS}s"
        if clamped
        else None
    )
    return {
        "gate": name,
        "foreground_ceiling_s": min(value, BASH_FOREGROUND_CAP_SECONDS),
        "source": "project-config" if configured is not None else "default",
        "configured_s": configured,
        "clamped": clamped,
        "note": note,
    }


# uv run flags that consume the next token as their argument value
_UV_RUN_ARGUMENT_FLAGS: frozenset[str] = frozenset(
    {
        "--extra",
        "--python",
        "--with",
        "--directory",
        "--project",
        "--package",
        "--env-file",
        "--python-preference",
    }
)


def _strip_inline_comment(line: str) -> str:
    """Remove trailing shell comment (first ' #' to end-of-line)."""
    idx = line.find(" #")
    return line[:idx] if idx != -1 else line


# A bullet gate name is one identifier-like token: names are passed as CLI args
# (``gate-timeout <name>``) and printed in ``gate: <name>`` blocks, so they
# cannot contain spaces or backticks. This is what separates ``- mypy: cmd``
# from a prose bullet such as ``- Test suite: 100% pass rate required``.
_GATE_NAME_RE = re.compile(r"[\w][\w.+-]*")

# A subcommand token (``check`` in ``ruff check``) usable as a name qualifier.
_SUBCOMMAND_RE = re.compile(r"[a-z][a-z-]*")

# ``-m <expr>`` pytest marker expression, bare or single/double quoted.
_MARKER_RE = re.compile(r"""(?:^|\s)-m\s+(?P<q>['"]?)(?P<expr>.+?)(?P=q)(?:\s|$)""")

# A command wrapped in exactly one backtick pair: ``- name: `cmd` ``.
_BACKTICKS_IN_FENCE = 2


def _split_command(command: str) -> tuple[str, list[str]]:
    """Split a shell command into ``(executable, remaining_tokens)``.

    - ``uv run [options] <cmd> ...`` → ``<cmd>`` (skips uv-run flags and their
      args; the remaining tokens are those after ``<cmd>``)
    - ``npx <cmd> ...`` → ``<cmd>``
    - Anything else → first token
    """
    tokens = command.split()
    if not tokens:
        return "", []
    if len(tokens) >= 2 and tokens[0] == "uv" and tokens[1] == "run":
        i = 2
        while i < len(tokens):
            tok = tokens[i]
            if tok.startswith("-"):
                i += 1
                if (
                    tok.startswith("--")
                    and "=" not in tok
                    and tok in _UV_RUN_ARGUMENT_FLAGS
                    and i < len(tokens)
                ):
                    i += 1  # skip the flag's value token
            else:
                return tok, tokens[i + 1 :]
        return "", []
    if tokens[0] == "npx" and len(tokens) >= 2:
        return tokens[1], tokens[2:]
    return tokens[0], tokens[1:]


def _gate_qualifier(command: str) -> str:
    """Name qualifier that tells a gate apart from same-executable siblings.

    - the first argument when it is a bare subcommand (``ruff check`` →
      ``check``, ``ruff format`` → ``format``)
    - otherwise the slugified ``-m <marker>`` expression
      (``-m 'not integration'`` → ``not-integration``)
    - otherwise ``""`` (no qualifier available)
    """
    _, args = _split_command(command)
    if args and _SUBCOMMAND_RE.fullmatch(args[0]):
        return args[0]
    marker = _MARKER_RE.search(command)
    if marker:
        return re.sub(r"[^a-z0-9]+", "-", marker.group("expr").lower()).strip("-")
    return ""


def _disambiguate_gate_names(gates: list[Gate]) -> list[Gate]:
    """Make gate names unique, qualifying only the names that collide.

    A gate keeps its bare executable name unless another gate shares it; the
    colliding gates get ``-<qualifier>`` (see ``_gate_qualifier``). Any names
    still duplicated afterwards get an ordinal suffix on the second and later
    occurrences (``mypy``, ``mypy-2``).
    """
    counts = Counter(g.name for g in gates)
    qualified: list[Gate] = []
    for gate in gates:
        qualifier = _gate_qualifier(gate.command) if counts[gate.name] > 1 else ""
        qualified.append(
            replace(gate, name=f"{gate.name}-{qualifier}") if qualifier else gate
        )

    seen: Counter[str] = Counter()
    unique: list[Gate] = []
    for gate in qualified:
        prior = seen[gate.name]
        seen[gate.name] += 1
        unique.append(replace(gate, name=f"{gate.name}-{prior + 1}") if prior else gate)
    return unique


def _parse_bash_block_gates(fence_lines: list[str]) -> list[Gate]:
    """Parse Gate objects from the lines inside a bash code fence.

    Joins continuation lines (trailing backslash), strips inline comments,
    and derives gate names from executables. No autofix for bash-block gates.
    """
    gates: list[Gate] = []
    pending = ""
    for raw in fence_lines:
        if raw.rstrip().endswith("\\"):
            pending += raw.rstrip()[:-1].rstrip() + " "
        else:
            full = (pending + raw.strip()).strip()
            pending = ""
            command = _strip_inline_comment(full).strip()
            if not command or command.startswith("#"):
                continue
            name, _ = _split_command(command)
            if name:
                gates.append(Gate(name=name, command=command))
    if pending.strip():
        command = _strip_inline_comment(pending.strip()).strip()
        if command and not command.startswith("#"):
            name, _ = _split_command(command)
            if name:
                gates.append(Gate(name=name, command=command))
    return gates


@dataclass(frozen=True)
class ClaudeMdGates:
    """Gates parsed from a CLAUDE.md ``## Quality Gates`` section.

    ``authoritative`` is True when a bash block contributed at least one gate:
    the block then defines the complete gate set, so ecosystem defaults must
    not be merged in.
    """

    gates: list[Gate]
    authoritative: bool


def _strip_backtick_fence(text: str) -> str:
    """Unwrap exactly one surrounding backtick pair; otherwise return unchanged."""
    if (
        text.count("`") == _BACKTICKS_IN_FENCE
        and text.startswith("`")
        and text.endswith("`")
    ):
        return text[1:-1].strip()
    return text


def _parse_bullet_gate(gate_text: str) -> Gate | None:
    """Parse ``name: command [| autofix]`` into a Gate, or None for prose.

    The name before the first ``": "`` must be a single identifier-like token
    (``_GATE_NAME_RE``), and the command must be non-empty. Anything else is
    treated as prose, not a gate. A command or autofix wrapped in one backtick
    pair is unwrapped.
    """
    name, separator, rest = gate_text.partition(": ")
    name = name.strip()
    if not separator or not _GATE_NAME_RE.fullmatch(name):
        return None
    command, _, autofix = rest.partition(" | ")
    command = _strip_backtick_fence(command.strip())
    autofix = _strip_backtick_fence(autofix.strip())
    if not command:
        return None
    return Gate(name=name, command=command, autofix=autofix or None)


def _parse_claude_md_gates(claude_md_path: Path) -> ClaudeMdGates:
    """Parse quality gates from a CLAUDE.md file.

    Supports two formats inside the ``## Quality Gates`` section:

    Bullet lines (single-token name, optional autofix)::

        - name: command
        - name: command | autofix_command
        - name: `command` | `autofix_command`

    A bullet is a gate only when the text before the first ``": "`` is one
    identifier-like token and the command is non-empty; prose bullets such as
    ``- Test suite: 100% pass rate required`` are ignored. One wrapping
    backtick pair around the command or autofix is stripped.

    Bash code block (gate name derived from executable)::

        ```bash
        uv run ruff check src/ tests/
        uv run diff-cover coverage.xml --compare-branch=origin/main \\
          --fail-under=90
        ```

    Bash-block gates keep their bare executable name unless another gate in the
    section shares it, in which case each colliding gate is qualified by its
    subcommand or ``-m`` marker (``ruff-check``, ``ruff-format``,
    ``pytest-not-integration``); leftover duplicates get an ordinal suffix.
    The result is authoritative when a bash block yielded at least one gate
    (see ``ClaudeMdGates``); an empty or unclosed block is not.

    When both formats appear in the same section, bash-block gates override
    bullet gates that share the same name (bullets first, then bash-block wins).
    Inline comments (`` # …``) are stripped from bash-block commands.
    An unclosed fence returns no bash-block gates and raises no exception.
    """
    if not claude_md_path.exists():
        return ClaudeMdGates(gates=[], authoritative=False)

    try:
        content = claude_md_path.read_text()
    except OSError:
        return ClaudeMdGates(gates=[], authoritative=False)
    return _parse_claude_md_gates_text(content)


def _parse_claude_md_gates_text(content: str) -> ClaudeMdGates:
    """``_parse_claude_md_gates`` over CLAUDE.md text already read.

    See ``_parse_claude_md_gates`` for the formats. Split out so the text can
    come from git (the default branch's committed copy) rather than a file.
    """
    in_gates_section = False
    in_bash_fence = False
    fence_lines: list[str] = []
    bullet_gates: list[Gate] = []
    block_gates: list[Gate] = []

    for line in content.splitlines():
        stripped = line.strip()

        # While inside a bash fence, ## headers are treated as fence content
        # (rare/malformed, but avoids false section-exit on ## inside code blocks).
        if not in_bash_fence and stripped.startswith("## "):
            in_gates_section = stripped == "## Quality Gates"
            continue

        if not in_gates_section:
            continue

        if in_bash_fence:
            if stripped == "```":
                block_gates.extend(_parse_bash_block_gates(fence_lines))
                in_bash_fence = False
                fence_lines = []
            else:
                fence_lines.append(line)
        elif stripped in ("```bash", "```sh", "```"):
            in_bash_fence = True
            fence_lines = []
        elif stripped.startswith("- "):
            bullet_gate = _parse_bullet_gate(stripped[2:].strip())
            if bullet_gate is not None:
                bullet_gates.append(bullet_gate)

    # Disambiguate once, after every fence in the section has been collected,
    # so same-executable gates split across fences are still told apart.
    block_gates = _disambiguate_gate_names(block_gates)

    # Bash-block gates override bullet gates of the same name; bullets kept first
    # for any names not overridden.
    block_names = {g.name for g in block_gates}
    merged = [g for g in bullet_gates if g.name not in block_names]
    merged.extend(block_gates)
    return ClaudeMdGates(gates=merged, authoritative=bool(block_gates))


# Where detect_gates read CLAUDE.md from (the ``claude_md_source`` result key).
CLAUDE_MD_SOURCE_DEFAULT_BRANCH = "default-branch"
CLAUDE_MD_SOURCE_WORKTREE = "worktree"

# Sentinel default for quiet git reads: distinguishes failure from empty output.
_GIT_QUIET_FAILED = "git-quiet-failed"


def detect_gates(claude_md_path: Path | None = None) -> dict[str, Any]:
    """Auto-detect quality gates from project files and CLAUDE.md overrides.

    Returns dict with 'gates' list, 'detected_from' list, and
    'claude_md_source' (``default-branch`` when CLAUDE.md came from the remote
    default branch's committed copy, ``worktree`` otherwise; an explicit
    ``claude_md_path`` is always ``worktree``).

    A CLAUDE.md bash block that yields at least one gate is authoritative:
    ecosystem defaults are dropped and ``detected_from`` lists only
    ``CLAUDE.md``. Otherwise CLAUDE.md bullet gates override same-named
    ecosystem defaults. package.json gates are derived from its ``scripts``
    and the root tsconfig.json.
    """
    cwd = Path.cwd()
    gates: list[Gate] = []
    detected_from: list[str] = []

    # Scan for ecosystem marker files
    for marker, ecosystem_gates in ECOSYSTEM_GATES.items():
        if (cwd / marker).exists():
            detected_from.append(marker)
            default_gates = (
                ecosystem_gates(cwd) if callable(ecosystem_gates) else ecosystem_gates
            )
            gates.extend(default_gates)

    # Check for CLAUDE.md overrides. Gates are repo policy, so with no explicit
    # path they come from the default branch's committed CLAUDE.md: a branch cut
    # before a gate change, or one that edits its own gates, is still held to the
    # default branch's gates. Not a git repo, no origin/HEAD, or no such file
    # there -> the worktree's CLAUDE.md, as before. An explicit path always wins.
    source = CLAUDE_MD_SOURCE_WORKTREE
    default_branch_text = (
        _default_branch_claude_md() if claude_md_path is None else None
    )
    if default_branch_text is not None:
        parsed = _parse_claude_md_gates_text(default_branch_text)
        source = CLAUDE_MD_SOURCE_DEFAULT_BRANCH
    else:
        parsed = _parse_claude_md_gates(claude_md_path or cwd / "CLAUDE.md")
    if parsed.authoritative:
        # The bash block is the complete gate set: drop every ecosystem default.
        gates = []
        detected_from = ["CLAUDE.md"]
    elif parsed.gates:
        detected_from.append("CLAUDE.md")
        # Override: if a CLAUDE.md gate has the same name as a default, replace it
        override_names = {g.name for g in parsed.gates}
        gates = [g for g in gates if g.name not in override_names]
    gates.extend(parsed.gates)

    return {
        "gates": [g.to_dict() for g in gates],
        "detected_from": detected_from,
        "claude_md_source": source,
    }


def _default_branch_claude_md() -> str | None:
    """``./CLAUDE.md`` as committed on the remote default branch, or None.

    The default branch is whatever ``origin/HEAD`` points at. ``./`` keeps the
    path relative to the current directory, so a subdirectory with its own
    CLAUDE.md reads that one. Quiet on purpose: outside a git repo, with no
    ``origin/HEAD``, or with no such file there, None is the normal fallback
    (the worktree copy), not a failure worth a warning.
    """
    ref = _run_git(
        ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        default=_GIT_QUIET_FAILED,
        quiet=True,
    )
    if not ref or ref == _GIT_QUIET_FAILED:
        return None
    text = _run_git(
        ["show", f"{ref}:./CLAUDE.md"], default=_GIT_QUIET_FAILED, quiet=True
    )
    return None if text == _GIT_QUIET_FAILED else text


# --- Gate-Pass Stamps (#2758) ---

# _run_git default for `git status`: a failed status reads as dirty (fail closed).
_GIT_STATUS_FAILED = "git-status-failed"

# Install and sync gates change the environment itself, so skipping one would
# leave the venv unsynced. ``uv run`` gates are not in this set: each performs
# its own sync as it runs, and the environment-sync gate (``uv sync``, never
# stampable) re-runs first on every pass, so skipping a stamped ``uv run`` gate
# never skips the sync. A ``uv run`` does not upgrade an already-installed stale
# extra (CLAUDE.md Gate 2, #2188); that is why a by-hand run follows a ``uv
# sync``. An implicit relock dirties ``uv.lock``, and the clean-tree requirement
# on record and check already refuses that.
ENVIRONMENT_MUTATING_REASON = "environment-mutating"
_ENVIRONMENT_MUTATING_GATE_RE = re.compile(
    r"(?<![\w-])(?:"
    r"uv\s+sync|uv\s+pip\s+install|"
    r"(?:python(?:\d+(?:\.\d+)?)?\s+-m\s+)?pip\s+install|"
    r"(?:npm|yarn|pnpm)\s+(?:install|ci)|poetry\s+install|cargo\s+fetch"
    r")(?![\w-])"
)


def _is_environment_mutating_gate(command: str) -> bool:
    """Whether *command* explicitly installs or synchronizes dependencies."""
    return _ENVIRONMENT_MUTATING_GATE_RE.search(command) is not None


def _gate_command(name: str) -> str | None:
    """Command of the gate called *name* in ``detect_gates()``, else None.

    The command is looked up here rather than passed in, so a re-quoted
    command string can never drift from the one ``detect-gates`` printed.
    """
    for gate in detect_gates()["gates"]:
        if gate["name"] == name:
            return str(gate["command"])
    return None


def _worktree_state() -> tuple[str, bool]:
    """``(HEAD sha or "", dirty)`` for the cwd worktree.

    Untracked non-ignored files count as dirty; ignored files do not. The state
    file is excluded by pathspec, so it never dirties the tree whether or not
    the repo ignores it.
    """
    head = _run_git(["rev-parse", "HEAD"])
    status = _run_git(
        ["status", "--porcelain", "--", ".", f":(exclude){STATE_FILE.as_posix()}"],
        default=_GIT_STATUS_FAILED,
    )
    return head, bool(status)


def gate_skip_reason(
    stamp: GatePass | None, command: str, head: str, dirty: bool
) -> str:
    """Why a gate may (``matched``) or may not be skipped, fail-closed order."""
    if stamp is None:
        return "no-stamp"
    if not head:
        return "head-unresolved"
    if dirty:
        return "dirty-worktree"
    if stamp.sha != head:
        return "sha-changed"
    if stamp.command != command:
        return "command-changed"
    return "matched"


def gate_pass_check(name: str) -> dict[str, Any]:
    """Report whether *name* already passed at HEAD; record the skip if so.

    Never creates the state file; writes it only to append a skip timestamp.
    """
    command = _gate_command(name)
    head, dirty = _worktree_state()
    state = load_state()
    stamps = state.gate_passes if state is not None else []
    stamp = next((p for p in stamps if p.name == name), None)
    if command is None:
        reason = "unknown-gate"
    elif _is_environment_mutating_gate(command):
        reason = ENVIRONMENT_MUTATING_REASON
    else:
        reason = gate_skip_reason(stamp, command, head, dirty)
    skip = reason == "matched"
    message = None
    if skip and state is not None and stamp is not None:
        stamp.skipped_at.append(datetime.now(UTC).isoformat())
        save_state(state)
        message = (
            f"gate-skip: {name} already passed at {head} earlier in this prep-pr "
            "run; worktree clean; not re-run"
        )
    return {
        "gate": name,
        "skip": skip,
        "reason": reason,
        "sha": head or None,
        "stamped_sha": stamp.sha if stamp is not None else None,
        "message": message,
    }


def gate_pass_record(name: str, base: str) -> dict[str, Any]:
    """Stamp *name* as passed at HEAD, only on a clean worktree."""
    command = _gate_command(name)
    if command is None:
        return {"gate": name, "recorded": False, "reason": "unknown-gate"}
    if _is_environment_mutating_gate(command):
        return {
            "gate": name,
            "recorded": False,
            "reason": ENVIRONMENT_MUTATING_REASON,
        }
    head, dirty = _worktree_state()
    if not head or dirty:
        reason = "head-unresolved" if not head else "dirty-worktree"
        return {"gate": name, "recorded": False, "reason": reason}
    state = load_state() or PrepPrState(base_branch=base)
    state.gate_passes = [p for p in state.gate_passes if p.name != name]
    state.gate_passes.append(
        GatePass(
            name=name,
            command=command,
            sha=head,
            recorded=datetime.now(UTC).isoformat(),
        )
    )
    save_state(state)
    return {"gate": name, "recorded": True, "sha": head}


# --- CI Evidence (open-PR reuse path) ---

# project-config.yaml, opt-in per repo: quality_gates.ci_evidence maps a gate
# name (exactly as detect-gates prints it) to the CI check name(s) whose
# success at the PR's live head already proves that gate. The map is read from
# the committed file on origin/<base>, never from the working tree, so a PR
# cannot opt itself in. A repo with no map, or a gate with no entry, never
# skips anything.
GATE_CI_EVIDENCE_CONFIG_KEY = "ci_evidence"
GH_CALL_TIMEOUT_SECONDS = 60
GH_API_PAGE_SIZE = 100
GH_REQUIRED_CHECKS = "required_status_checks"
GH_BYPASS_NEVER = "never"
GH_ENFORCED_FOR_EVERYONE = "everyone"
CI_CHECK_SUCCESS = "success"
CI_CHECK_COMPLETED = "completed"
CI_PR_OPEN = "open"
CI_CHECK_MISSING = "missing"
CI_STATUS_PENDING = "pending"
CI_FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
CI_FAILED_STATES = frozenset({"failure", "error"})

# What a mapped check's state means to the caller. ``local`` is every state
# that is neither a proof nor a CI-owned wait (cancelled, skipped, neutral,
# stale, action_required, signal unavailable, ...): the gate runs locally.
CI_OUTCOME_GREEN = "green"
CI_OUTCOME_LOCAL = "local"
CI_OUTCOME_PENDING = "pending"
CI_OUTCOME_RED = "red"
# Worst wins when several entries or checks disagree: red > pending > local > green.
_CI_OUTCOME_RANK = {
    CI_OUTCOME_GREEN: 0,
    CI_OUTCOME_LOCAL: 1,
    CI_OUTCOME_PENDING: 2,
    CI_OUTCOME_RED: 3,
}
# The outcomes a check required on the base branch can cover (#4539).
_CI_COVERABLE_OUTCOMES = frozenset({CI_OUTCOME_GREEN, CI_OUTCOME_PENDING})


def _ci_evidence_entry(key: object, value: object) -> list[str] | None:
    """One map entry as a non-empty list of check names, else None (invalid)."""
    if not isinstance(key, str):
        return None
    names = [value] if isinstance(value, str) else value
    if (
        not isinstance(names, list)
        or not names
        or not all(isinstance(n, str) and n.strip() for n in names)
    ):
        return None
    return [str(n).strip() for n in names]


def _parse_ci_evidence(text: str) -> Mapping[object, object]:
    """The raw ``quality_gates.ci_evidence`` mapping from config *text*.

    Needs PyYAML (``parse_ci_evidence_map`` checks); absent or null is empty.
    """
    if yaml is None:
        return {}
    doc = yaml.safe_load(text)
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        msg = "root is not a mapping"
        raise TypeError(msg)
    section = _nested_mapping(doc, GATE_TIMEOUT_CONFIG_SECTION)
    return _nested_mapping(section, GATE_CI_EVIDENCE_CONFIG_KEY)


def parse_ci_evidence_map(text: str, source: str) -> dict[str, list[str]]:
    """Valid ``quality_gates.ci_evidence`` entries from config *text*.

    Fail closed: no PyYAML, or a malformed document, yields ``{}``, which makes
    every gate run locally. An invalid entry is logged (naming *source*) and
    skipped without affecting its siblings.
    """
    if yaml is None:
        return {}
    try:
        raw = _parse_ci_evidence(text)
    except (ValueError, TypeError, RecursionError, yaml.YAMLError) as exc:
        logger.warning("Ignoring gate CI evidence in %s: %s", source, exc)
        return {}
    evidence: dict[str, list[str]] = {}
    for key, value in raw.items():
        checks = _ci_evidence_entry(key, value)
        if checks is None:
            logger.warning(
                "Ignoring %s.%s.%s = %r in %s: want a check name or a list of them",
                GATE_TIMEOUT_CONFIG_SECTION,
                GATE_CI_EVIDENCE_CONFIG_KEY,
                key,
                value,
                source,
            )
            continue
        evidence[str(key)] = checks
    return evidence


CI_PARK_HOLD_ERROR = "hold_error"
CI_REASON_PYYAML_UNAVAILABLE = "pyyaml-unavailable"
_PYYAML_DECLARED = (
    "quality_gates.ci_evidence is declared on origin/{base} but PyYAML is"
    f" unavailable to this python3 ({CI_REASON_PYYAML_UNAVAILABLE})"
)
# A ``ci_evidence`` key, bare or quoted, anywhere on a line; ``value`` is the rest.
_CI_EVIDENCE_KEY_RE = re.compile(
    rf"""(?<![\w-])["']?{GATE_CI_EVIDENCE_CONFIG_KEY}["']?\s*:(?P<value>.*)"""
)
# The only inline values that mean "declares no map" (exact case: Null/NULL do not).
_CI_EVIDENCE_EMPTY_VALUES = frozenset({"{}", "null", "~"})


class CiEvidenceUnreadableError(Exception):
    """The base config declares ``ci_evidence`` but PyYAML is missing (#3673)."""


def _declares_ci_evidence(text: str) -> bool:
    """Whether *text* declares a ``ci_evidence`` key with a non-empty inline value.

    A text-level, nesting-blind, fail-closed scan: it does not track
    ``quality_gates:`` nesting, so an unrelated key of the same name also counts.
    A false positive yields a named park or friction with a stated remedy; a
    false negative is the silent local-run bug this scan exists to prevent.
    """
    for raw in text.splitlines():
        line = _strip_inline_comment(raw)
        if line.lstrip().startswith("#"):
            continue
        match = _CI_EVIDENCE_KEY_RE.search(line)
        if match and match["value"].strip() not in _CI_EVIDENCE_EMPTY_VALUES:
            return True
    return False


def _ci_evidence_unreadable(base: str) -> bool:
    """Whether ``origin/<base>`` declares ``ci_evidence`` and PyYAML cannot read it."""
    return yaml is None and _declares_ci_evidence(_base_config_text(base))


def _pyyaml_park() -> dict[str, Any]:
    """The ``hold_error`` park for a declared map that no PyYAML can read (#3673)."""
    return {
        "flavor": CI_PARK_HOLD_ERROR,
        "cause": CI_REASON_PYYAML_UNAVAILABLE,
        "gate": None,
        "checks": [],
        "failed_check": None,
        "check_state": None,
        "failed_url": None,
        "sha": _run_git(["rev-parse", "HEAD"]) or None,
    }


def _base_config_text(base: str) -> str:
    """Committed project config on ``origin/<base>``; ``""`` if absent or unreadable.

    Read from git, not the working tree: the code under review must not be able
    to declare its own gates proven.
    """
    ref = f"origin/{base}:{PROJECT_CONFIG_PATH.as_posix()}"
    try:
        result = subprocess.run(
            ["git", "show", ref],
            capture_output=True,
            text=True,
            check=False,
            env=_git_env(),
            timeout=GH_CALL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout if result.returncode == 0 else ""


def _gh_json(args: list[str]) -> Any | None:
    """Parsed JSON stdout of ``gh <args>``, or None on any failure."""
    try:
        result = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            check=True,
            env=_git_env(),
            timeout=GH_CALL_TIMEOUT_SECONDS,
        )
        return json.loads(result.stdout)
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        ValueError,
    ) as exc:
        logger.warning("gh %s failed: %s", " ".join(args[:2]), exc)
        return None


def _pr_state(pr: int, repo: str | None) -> dict[str, Any] | None:
    """Live ``headRefOid``, ``baseRefName`` and ``state`` of PR *pr*, or None."""
    args = ["pr", "view", str(pr), "--json", "headRefOid,baseRefName,state"]
    if repo:
        args += ["--repo", repo]
    parsed = _gh_json(args)
    return parsed if isinstance(parsed, dict) else None


def _commit_api_path(repo: str | None, sha: str, leaf: str) -> str:
    """REST path under a commit; ``{owner}/{repo}`` is gh's current-repo placeholder."""
    slug = repo or "{owner}/{repo}"
    return f"repos/{slug}/commits/{sha}/{leaf}"


def _check_entries(
    repo: str | None, sha: str, check: str
) -> list[dict[str, Any]] | None:
    """Latest check runs and commit statuses named *check* on *sha*.

    Queried by name rather than through the PR's ``statusCheckRollup``, which
    ``gh`` caps at 100 entries. None when GitHub cannot say (gh failure, odd
    shape, or an incomplete page), so the caller fails closed.
    """
    page = ["-f", f"per_page={GH_API_PAGE_SIZE}"]
    runs = _gh_json(
        [
            "api",
            "-X",
            "GET",
            _commit_api_path(repo, sha, "check-runs"),
            "-f",
            f"check_name={check}",
            "-f",
            "filter=latest",
            *page,
        ]
    )
    statuses = _gh_json(
        ["api", "-X", "GET", _commit_api_path(repo, sha, "status"), *page]
    )
    if not isinstance(runs, dict) or not isinstance(statuses, dict):
        return None
    run_items = runs.get("check_runs")
    status_items = statuses.get("statuses")
    if not isinstance(run_items, list) or not isinstance(status_items, list):
        return None
    if runs.get("total_count") != len(run_items):
        return None
    entries = [e for e in run_items if isinstance(e, dict) and e.get("name") == check]
    entries += [
        e for e in status_items if isinstance(e, dict) and e.get("context") == check
    ]
    return entries


def _dict_value(value: object, key: str) -> Any | None:
    """``value[key]`` when *value* is a dict holding it, else None."""
    return value.get(key) if isinstance(value, dict) else None


def _context_names(value: object) -> set[str]:
    """Check names in a list of ``{"context": name}`` objects."""
    entries = value if isinstance(value, list) else []
    names = [_dict_value(entry, "context") for entry in entries]
    return {name for name in names if isinstance(name, str)}


def _ruleset_required(slug: str, branch: str) -> set[str]:
    """Checks required on *branch* by rulesets this user can never bypass.

    The branch rules name the checks; only the ruleset detail says who can
    bypass them, so one that cannot be read proves nothing.
    """
    rules = _gh_json(
        [
            "api",
            "-X",
            "GET",
            f"repos/{slug}/rules/branches/{branch}",
            "-f",
            f"per_page={GH_API_PAGE_SIZE}",
        ]
    )
    by_ruleset: dict[int, set[str]] = {}
    for rule in rules if isinstance(rules, list) else []:
        ruleset_id = _dict_value(rule, "ruleset_id")
        if _dict_value(rule, "type") == GH_REQUIRED_CHECKS and isinstance(
            ruleset_id, int
        ):
            by_ruleset.setdefault(ruleset_id, set()).update(
                _context_names(
                    _dict_value(_dict_value(rule, "parameters"), GH_REQUIRED_CHECKS)
                )
            )
    required: set[str] = set()
    for ruleset_id, names in by_ruleset.items():
        detail = _gh_json(["api", "-X", "GET", f"repos/{slug}/rulesets/{ruleset_id}"])
        if _dict_value(detail, "current_user_can_bypass") == GH_BYPASS_NEVER:
            required |= names
    return required


def _protection_required(slug: str, branch: str) -> set[str]:
    """Checks classic protection of *branch* enforces for everyone, admins included.

    Read from the branch's protection summary: the full protection endpoint
    needs admin rights.
    """
    summary = _gh_json(["api", "-X", "GET", f"repos/{slug}/branches/{branch}"])
    checks = _dict_value(_dict_value(summary, "protection"), GH_REQUIRED_CHECKS)
    if _dict_value(checks, "enforcement_level") != GH_ENFORCED_FOR_EVERYONE:
        return set()
    contexts = _dict_value(checks, "contexts")
    bare = contexts if isinstance(contexts, list) else []
    return {name for name in bare if isinstance(name, str)} | _context_names(
        _dict_value(checks, "checks")
    )


def _required_on_base(repo: str | None, base: str) -> frozenset[str]:
    """Check names proven required on *base* with no bypass for this user (#4539).

    GitHub enforces rulesets and classic protection together, so either one is
    proof. Anything unreadable or oddly shaped contributes nothing: the caller
    then treats the check as not required.
    """
    slug = repo or "{owner}/{repo}"
    branch = quote(base, safe="")
    return frozenset(
        _ruleset_required(slug, branch) | _protection_required(slug, branch)
    )


def _lower(value: object) -> str:
    """*value* lower-cased if a string else ``""`` (GraphQL is upper, REST lower)."""
    return value.lower() if isinstance(value, str) else ""


@dataclass(frozen=True)
class _CheckVerdict:
    """What one check run, commit status or whole check says (see ``CI_OUTCOME_*``)."""

    outcome: str
    state: str | None = None
    url: str | None = None


def _entry_url(entry: Mapping[str, Any], key: str) -> str | None:
    value = entry.get(key)
    return value if isinstance(value, str) and value else None


def _classify_entry(entry: Mapping[str, Any]) -> _CheckVerdict:
    """Classify a check run or commit status.

    A commit status has ``state`` and no ``conclusion``; anything else is a
    check run. ``state`` on a pending or red verdict is the lower-cased
    ``status``/``conclusion``/``state`` that decided it.
    """
    if "state" in entry and "conclusion" not in entry:
        state = _lower(entry.get("state"))
        url = _entry_url(entry, "target_url")
        if state == CI_CHECK_SUCCESS:
            return _CheckVerdict(CI_OUTCOME_GREEN)
        if state in CI_FAILED_STATES:
            return _CheckVerdict(CI_OUTCOME_RED, state, url)
        if state == CI_STATUS_PENDING:
            return _CheckVerdict(CI_OUTCOME_PENDING, state, url)
        return _CheckVerdict(CI_OUTCOME_LOCAL)
    status = _lower(entry.get("status"))
    conclusion = _lower(entry.get("conclusion"))
    url = _entry_url(entry, "html_url")
    if status and status != CI_CHECK_COMPLETED:
        return _CheckVerdict(CI_OUTCOME_PENDING, status, url)
    if status != CI_CHECK_COMPLETED:
        return _CheckVerdict(CI_OUTCOME_LOCAL)
    if conclusion == CI_CHECK_SUCCESS:
        return _CheckVerdict(CI_OUTCOME_GREEN)
    if conclusion in CI_FAILED_CONCLUSIONS:
        return _CheckVerdict(CI_OUTCOME_RED, conclusion, url)
    return _CheckVerdict(CI_OUTCOME_LOCAL)


def _worst(verdicts: list[_CheckVerdict]) -> _CheckVerdict:
    """The worst verdict; the first one wins a tie. Empty is a missing check."""
    if not verdicts:
        return _CheckVerdict(CI_OUTCOME_PENDING, CI_CHECK_MISSING)
    worst = verdicts[0]
    for verdict in verdicts[1:]:
        if _CI_OUTCOME_RANK[verdict.outcome] > _CI_OUTCOME_RANK[worst.outcome]:
            worst = verdict
    return worst


def _decide_checks(repo: str | None, head: str, checks: list[str]) -> dict[str, Any]:
    """Verdict fields for every mapped *check* at *head*.

    Every check is queried; the worst one decides (red > pending, including a
    check with no entry yet > local > green). GitHub being unable to say about
    any check fails closed at once with ``ci-signal-unavailable``.
    ``inconclusive`` is set when any entry classified ``local`` (skipped,
    neutral, cancelled), even if a pending or red one decided.
    """
    inconclusive = False
    decided: _CheckVerdict | None = None
    decided_check = ""
    for check in checks:
        entries = _check_entries(repo, head, check)
        if entries is None:
            return {"reason": "ci-signal-unavailable", "failed_check": check}
        classified = [_classify_entry(e) for e in entries]
        inconclusive |= any(v.outcome == CI_OUTCOME_LOCAL for v in classified)
        verdict = _worst(classified)
        if decided is None or (
            _CI_OUTCOME_RANK[verdict.outcome] > _CI_OUTCOME_RANK[decided.outcome]
        ):
            decided, decided_check = verdict, check
    if decided is None or decided.outcome == CI_OUTCOME_GREEN:
        return {"skip": True, "reason": "matched", "outcome": CI_OUTCOME_GREEN}
    fields: dict[str, Any] = {
        "reason": (
            "check-missing"
            if decided.state == CI_CHECK_MISSING
            else "check-not-success"
        ),
        "failed_check": decided_check,
        "outcome": decided.outcome,
    }
    # A ``local`` verdict carries no state or url, so these are None for it.
    fields["check_state"] = decided.state
    fields["failed_url"] = decided.url
    if inconclusive:
        fields["inconclusive"] = True
    return fields


def gate_ci_evidence(
    name: str,
    pr: int,
    repo: str | None = None,
    base: str = "main",
) -> dict[str, Any]:
    """Whether green CI at the PR's live head already proves gate *name*.

    ``skip`` is true only when the gate has an exact ``ci_evidence`` entry on
    ``origin/<base>``, the PR is open against *base*, local HEAD equals the PR
    head read live from GitHub, and every mapped check has at least one entry
    on that commit with every entry a finished success. Every other outcome
    (no PyYAML, no entry, GitHub unreachable, PR closed or retargeted, head
    moved, check missing, pending, red, cancelled, skipped or neutral) is
    ``skip: false`` with the reason, so the caller runs the gate locally.

    ``outcome`` is the aggregate decision for the caller: ``green`` (skip),
    ``pending`` (a mapped check is missing or unfinished), ``red`` (a mapped
    check failed) or ``local`` (everything else: run the gate yourself).
    ``check_state`` and ``failed_url`` describe the check that decided a
    ``pending`` or ``red`` outcome and are ``None`` otherwise.
    """
    verdict: dict[str, Any] = {
        "gate": name,
        "skip": False,
        "reason": "",
        "sha": None,
        "checks": [],
        "outcome": CI_OUTCOME_LOCAL,
        "check_state": None,
        "failed_url": None,
    }
    if yaml is None:
        # Distinct from "no-map-entry": the map cannot be read at all, so a
        # configured repo must be able to see why nothing is being skipped.
        if _ci_evidence_unreadable(base):
            logger.warning(
                "%s; gate %s runs locally and the opt-in is ignored. Install PyYAML"
                " into the interpreter that runs prep_pr_state.py.",
                _PYYAML_DECLARED.format(base=base),
                name,
            )
        return {**verdict, "reason": CI_REASON_PYYAML_UNAVAILABLE}
    checks = parse_ci_evidence_map(_base_config_text(base), f"origin/{base}").get(
        name, []
    )
    head = _run_git(["rev-parse", "HEAD"])
    verdict = {**verdict, "sha": head or None, "checks": checks}
    if not checks:
        return {**verdict, "reason": "no-map-entry"}
    if not head:
        return {**verdict, "reason": "head-unresolved"}
    state = _pr_state(pr, repo)
    if state is None:
        return {**verdict, "reason": "ci-signal-unavailable"}
    if _lower(state.get("state")) != CI_PR_OPEN:
        return {**verdict, "reason": "pr-not-open", "pr_state": state.get("state")}
    if state.get("baseRefName") != base:
        return {
            **verdict,
            "reason": "pr-base-mismatch",
            "live_base": state.get("baseRefName"),
        }
    live_head = state.get("headRefOid")
    if live_head != head:
        return {**verdict, "reason": "head-mismatch", "live_sha": live_head}
    return {**verdict, **_decide_checks(repo, head, checks)}


def _gate_names() -> list[str]:
    """Detected gate names, in ``detect-gates`` order (process cwd)."""
    return [str(g["name"]) for g in detect_gates()["gates"]]


def ci_deferral(base: str) -> dict[str, Any]:
    """Which detected gates ``origin/<base>`` maps to CI checks (create path).

    A gate is deferred only on an exact-name ``quality_gates.ci_evidence``
    entry; everything else, including an unreadable or malformed map, stays
    local, except PyYAML missing with the key declared, which raises
    ``CiEvidenceUnreadableError`` (the create path cannot park). ``deferred``
    and ``local`` follow detect order and are disjoint. No PR is needed and
    GitHub is never consulted.
    """
    if _ci_evidence_unreadable(base):
        raise CiEvidenceUnreadableError(
            _PYYAML_DECLARED.format(base=base)
            + "; install PyYAML into the interpreter that runs prep_pr_state.py,"
            " or remove the entry"
        )
    names = _gate_names()
    mapping = (
        parse_ci_evidence_map(_base_config_text(base), f"origin/{base}")
        if yaml is not None
        else {}
    )
    deferred = [{"gate": n, "checks": list(mapping[n])} for n in names if n in mapping]
    if deferred:
        reason = "mapped"
    elif yaml is None:
        reason = CI_REASON_PYYAML_UNAVAILABLE
    elif not names:
        reason = "no-gates"
    else:
        reason = "no-map-entry"
    return {
        "deferred": deferred,
        "local": [n for n in names if n not in mapping],
        "reason": reason,
    }


def _reuse_park(verdicts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The gate verdict to park on: the first red one, else the first pending one."""
    for flavor in (CI_OUTCOME_RED, CI_OUTCOME_PENDING):
        for verdict in verdicts:
            if verdict["outcome"] == flavor:
                return {
                    "flavor": flavor,
                    "gate": verdict["gate"],
                    "checks": verdict["checks"],
                    "failed_check": verdict["failed_check"],
                    "check_state": verdict["check_state"],
                    "failed_url": verdict["failed_url"],
                    "sha": verdict["sha"],
                }
    return None


def _is_covered(verdict: Mapping[str, Any], required: frozenset[str]) -> bool:
    """Whether GitHub itself holds the merge for this gate's checks (#4539).

    Every check must be *required*, and the gate green or pending. A check
    already known skipped or neutral satisfies GitHub without having run, so an
    ``inconclusive`` gate is never covered.
    """
    return (
        verdict["outcome"] in _CI_COVERABLE_OUTCOMES
        and not verdict.get("inconclusive")
        and required.issuperset(verdict["checks"])
    )


def _skip_entry(verdict: Mapping[str, Any], *, covered: bool) -> dict[str, Any]:
    """One ``skip`` entry; ``required`` and ``pending`` appear only when true."""
    entry = {"gate": verdict["gate"], "checks": verdict["checks"]}
    if covered:
        entry["required"] = True
    if verdict["outcome"] == CI_OUTCOME_PENDING:
        entry["pending"] = True
    return entry


def ci_reuse_plan(pr: int, repo: str | None, base: str) -> dict[str, Any]:
    """Per detected gate: skip (green, or required on *base*), park or run.

    A red mapped check parks the whole run, and so does a pending or missing
    one unless every check of its gate is proven required on *base*
    (``_required_on_base``): GitHub then holds the merge until it reports. A
    base branch that declares ``ci_evidence`` when PyYAML is unavailable parks
    too (``hold_error``, cause ``pyyaml-unavailable``). ``skip`` and ``run``
    are empty on a park. Otherwise ``skip`` holds every gate that is green or
    covered that way (``required: true`` when proven required, ``pending:
    true`` when not green yet) and ``run`` every other gate: a consumer runs
    any gate not named in ``skip`` locally.
    """
    if _ci_evidence_unreadable(base):
        return {"park": _pyyaml_park(), "skip": [], "run": []}
    verdicts = [gate_ci_evidence(n, pr, repo, base) for n in _gate_names()]
    required: frozenset[str] = frozenset()
    if any(v["outcome"] in _CI_COVERABLE_OUTCOMES for v in verdicts):
        required = _required_on_base(repo, base)
    covered = {v["gate"] for v in verdicts if _is_covered(v, required)}
    park = _reuse_park([v for v in verdicts if v["gate"] not in covered])
    if park is not None:
        return {"park": park, "skip": [], "run": []}
    return {
        "park": None,
        "skip": [
            _skip_entry(v, covered=v["gate"] in covered)
            for v in verdicts
            if v["outcome"] in _CI_COVERABLE_OUTCOMES
        ],
        "run": [
            v["gate"] for v in verdicts if v["outcome"] not in _CI_COVERABLE_OUTCOMES
        ],
    }


# --- Scope Tracking ---


def _resolve_base_ref(base: str, fork_point: str | None = None) -> str:
    """Resolve the best ref for diffing against a base branch.

    If *fork_point* is supplied (a commit SHA recorded at worktree creation),
    it is used directly — this eliminates drift when origin/<base> advances
    between implementation and review.

    Otherwise prefers origin/<base> (up-to-date after fetch) over the local
    branch, which may be stale and cause inflated diffs after merging origin
    into a feature branch.
    """
    if fork_point:
        # Validate the SHA exists in the local object store
        if _run_git(["rev-parse", "--verify", f"{fork_point}^{{commit}}"]):
            return fork_point
        logger.warning(
            "fork-point %s not found locally, falling back to branch ref", fork_point
        )

    remote_ref = f"origin/{base}"
    # Check if the remote ref exists
    if _run_git(["rev-parse", "--verify", remote_ref]):
        return remote_ref
    return base


def capture_snapshot(
    base: str, cycle: int, *, fork_point: str | None = None
) -> ScopeSnapshot:
    """Capture current diff metrics vs base branch."""
    base_ref = _resolve_base_ref(base, fork_point=fork_point)

    # Get changed files
    files_raw = _run_git(["diff", "--name-only", f"{base_ref}...HEAD"])
    files = [f for f in files_raw.splitlines() if f] if files_raw else []

    # Get diff stats
    stat_raw = _run_git(["diff", "--stat", f"{base_ref}...HEAD"])
    additions = 0
    deletions = 0
    if stat_raw:
        # Parse numstat for accurate counts
        numstat_raw = _run_git(["diff", "--numstat", f"{base_ref}...HEAD"])
        for numstat_line in numstat_raw.splitlines():
            parts = numstat_line.split("\t")
            if len(parts) >= _NUMSTAT_MIN_FIELDS:
                with contextlib.suppress(ValueError):
                    additions += int(parts[0])
                with contextlib.suppress(ValueError):
                    deletions += int(parts[1])

    # Get unique directories
    directories = sorted({str(Path(f).parent) for f in files if f})

    return ScopeSnapshot(
        timestamp=datetime.now(UTC).isoformat(),
        cycle=cycle,
        files=files,
        additions=additions,
        deletions=deletions,
        directories=directories,
    )


def check_scope(state: PrepPrState) -> dict[str, Any]:
    """Compare latest vs initial snapshot, report scope changes.

    Returns dict with warnings and metrics.
    """
    if len(state.snapshots) < _MIN_SNAPSHOTS_FOR_SCOPE:
        return {"warnings": [], "metrics": {}}

    initial = state.snapshots[0]
    latest = state.snapshots[-1]

    warnings: list[str] = []
    metrics: dict[str, Any] = {
        "initial_files": initial.file_count,
        "current_files": latest.file_count,
        "initial_lines": initial.line_count,
        "current_lines": latest.line_count,
    }

    # File count growth
    if initial.file_count > 0:
        file_growth = (latest.file_count - initial.file_count) / initial.file_count
        metrics["file_growth_pct"] = round(file_growth * 100, 1)
        if file_growth > SCOPE_FILE_COUNT_THRESHOLD:
            warnings.append(
                f"File count grew by {metrics['file_growth_pct']}% "
                f"({initial.file_count} → {latest.file_count})"
            )

    # Line count growth
    if initial.line_count > 0:
        line_growth = (latest.line_count - initial.line_count) / initial.line_count
        metrics["line_growth_pct"] = round(line_growth * 100, 1)
        if line_growth > SCOPE_LINE_COUNT_THRESHOLD:
            warnings.append(
                f"Line count grew by {metrics['line_growth_pct']}% "
                f"({initial.line_count} → {latest.line_count})"
            )

    # New non-test files
    initial_files = set(initial.files)
    new_files = [f for f in latest.files if f not in initial_files]
    non_test_new = [f for f in new_files if not _is_test_file(f)]
    if non_test_new:
        warnings.append(f"New non-test files added: {', '.join(non_test_new)}")
        metrics["new_non_test_files"] = non_test_new

    # New directories
    initial_dirs = set(initial.directories)
    new_dirs = [d for d in latest.directories if d not in initial_dirs]
    if new_dirs:
        warnings.append(f"New directories touched: {', '.join(new_dirs)}")
        metrics["new_directories"] = new_dirs

    return {"warnings": warnings, "metrics": metrics}


def _is_test_file(filepath: str) -> bool:
    """Check if a file path looks like a test file."""
    parts = Path(filepath).parts
    name = parts[-1] if parts else ""
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or "tests" in parts
        or "test" in parts
    )


# --- CLI Subcommands ---


def cmd_detect_gates(args: argparse.Namespace) -> None:
    """Handle detect-gates subcommand."""
    claude_md = Path(args.claude_md) if args.claude_md else None
    result = detect_gates(claude_md_path=claude_md)
    print(json.dumps(result, indent=2))


def cmd_snapshot(args: argparse.Namespace) -> None:
    """Handle snapshot subcommand."""
    base = args.base
    fork_point: str | None = getattr(args, "fork_point", None)
    state = load_state()

    if state is None:
        state = PrepPrState(base_branch=base)
        if args.max_cycles:
            state.max_cycles = args.max_cycles

    cycle = state.current_cycle
    snapshot = capture_snapshot(base, cycle, fork_point=fork_point)
    state.add_snapshot(snapshot)
    save_state(state)

    print(json.dumps(snapshot.to_dict(), indent=2))


def cmd_check_scope(args: argparse.Namespace) -> None:  # noqa: ARG001
    """Handle check-scope subcommand."""
    state = load_state()
    if state is None:
        logger.error("No prep-pr state found. Run 'snapshot' first.")
        sys.exit(1)

    result = check_scope(state)
    print(json.dumps(result, indent=2))


def cmd_status(args: argparse.Namespace) -> None:  # noqa: ARG001
    """Handle status subcommand."""
    state = load_state()
    if state is None:
        print(json.dumps({"error": "No active prep-pr session"}))
        return

    status = {
        "base_branch": state.base_branch,
        "current_cycle": state.current_cycle,
        "max_cycles": state.max_cycles,
        "snapshot_count": len(state.snapshots),
        "gate_count": len(state.gates),
        "started": state.started,
        "updated": state.updated,
        "gate_skips": [
            {"gate": p.name, "sha": p.sha, "count": len(p.skipped_at)}
            for p in state.gate_passes
            if p.skipped_at
        ],
    }
    print(json.dumps(status, indent=2))


def cmd_clean(args: argparse.Namespace) -> None:  # noqa: ARG001
    """Handle clean subcommand."""
    removed = clean_state()
    print(json.dumps({"removed": removed}))


def cmd_gate_timeout(args: argparse.Namespace) -> None:
    """Handle gate-timeout subcommand."""
    print(json.dumps(resolve_gate_timeout(args.name), indent=2))


def cmd_gate_run(args: argparse.Namespace) -> None:
    """Handle gate-run subcommand: run a detected gate, slotted when it is all-core."""
    command = _gate_command(args.name)
    if command is None:
        logger.error("gate-run: unknown gate %r (see detect-gates)", args.name)
        sys.exit(2)
    sys.exit(gate_slot.run(command, gate=args.name))


def cmd_gate_pass(args: argparse.Namespace) -> None:
    """Handle gate-pass subcommand (``record`` or ``check``)."""
    if args.action == "record":
        result = gate_pass_record(args.name, args.base)
    else:
        result = gate_pass_check(args.name)
    print(json.dumps(result, indent=2))


def cmd_gate_ci_evidence(args: argparse.Namespace) -> None:
    """Handle gate-ci-evidence subcommand."""
    result = gate_ci_evidence(args.name, args.pr, args.repo, args.base)
    print(json.dumps(result, indent=2))


def cmd_ci_deferral(args: argparse.Namespace) -> None:
    """Handle ci-deferral subcommand."""
    try:
        result = ci_deferral(args.base)
    except CiEvidenceUnreadableError:
        logger.exception("ci-deferral refused: PyYAML is unavailable")
        sys.exit(1)
    print(json.dumps(result, indent=2))


def cmd_ci_reuse_plan(args: argparse.Namespace) -> None:
    """Handle ci-reuse-plan subcommand."""
    print(json.dumps(ci_reuse_plan(args.pr, args.repo, args.base), indent=2))


# --- CLI Entry Point ---


def _add_ci_evidence_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register ``gate-ci-evidence``, ``ci-deferral`` and ``ci-reuse-plan``."""
    # gate-ci-evidence
    gate_ci_parser = subparsers.add_parser(
        "gate-ci-evidence",
        help=(
            "Report whether green CI at the PR's live head already proves a"
            " gate (open-PR reuse path; opt-in via quality_gates.ci_evidence)"
        ),
    )
    gate_ci_parser.add_argument(
        "name", help="Gate name exactly as detect-gates printed it"
    )
    gate_ci_parser.add_argument(
        "--pr", type=int, required=True, help="Pull request number"
    )
    gate_ci_parser.add_argument(
        "--repo", default=None, help="owner/name (default: gh's current repo)"
    )
    gate_ci_parser.add_argument(
        "--base",
        default="main",
        help=(
            "Base branch the PR targets; the ci_evidence map is read from the"
            " committed config on origin/<base> (default: main)"
        ),
    )

    # ci-deferral
    deferral_parser = subparsers.add_parser(
        "ci-deferral",
        help=(
            "Report which detected gates the base branch's"
            " quality_gates.ci_evidence maps to CI checks (create path: those"
            " gates are deferred to CI instead of run locally); exit 0, except"
            " exit 1 when PyYAML is missing and the base config declares"
            " ci_evidence"
        ),
    )
    deferral_parser.add_argument(
        "--base",
        default="main",
        help=(
            "Base branch the PR will target; the ci_evidence map is read from"
            " the committed config on origin/<base> (default: main)"
        ),
    )

    # ci-reuse-plan
    reuse_parser = subparsers.add_parser(
        "ci-reuse-plan",
        help=(
            "For every detected gate decide skip (mapped checks green at the"
            " PR's live head, or all required on the base branch with no bypass"
            " and still pending or missing), park (a mapped check is red, or"
            " pending or missing and not proven required, or the base config"
            " declares ci_evidence without PyYAML) or run locally; one JSON"
            " object, exit 0"
        ),
    )
    reuse_parser.add_argument(
        "--pr", type=int, required=True, help="Pull request number"
    )
    reuse_parser.add_argument(
        "--repo", default=None, help="owner/name (default: gh's current repo)"
    )
    reuse_parser.add_argument(
        "--base",
        default="main",
        help=(
            "Base branch the PR targets; the ci_evidence map is read from the"
            " committed config on origin/<base> (default: main)"
        ),
    )


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="PR preparation: gate detection, scope tracking, state persistence",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # detect-gates
    gates_parser = subparsers.add_parser(
        "detect-gates", help="Auto-detect quality gates"
    )
    gates_parser.add_argument(
        "--claude-md", help="Path to CLAUDE.md (default: ./CLAUDE.md)"
    )

    # snapshot
    snap_parser = subparsers.add_parser("snapshot", help="Capture diff metrics")
    snap_parser.add_argument(
        "--base", default="main", help="Base branch (default: main)"
    )
    snap_parser.add_argument(
        "--fork-point",
        default=None,
        help=(
            "Exact commit SHA the feature branch diverged from"
            " (overrides --base for diff)"
        ),
    )
    snap_parser.add_argument("--max-cycles", type=int, help="Max review cycles")

    # check-scope
    subparsers.add_parser("check-scope", help="Compare latest vs initial snapshot")

    # status
    subparsers.add_parser("status", help="Show current session state")

    # clean
    subparsers.add_parser("clean", help="Remove state file")

    # gate-timeout
    gate_timeout_parser = subparsers.add_parser(
        "gate-timeout", help="Slow-gate signal threshold for a named gate"
    )
    gate_timeout_parser.add_argument("name", help="Gate name (e.g. mypy, pytest)")

    # gate-run
    gate_run_parser = subparsers.add_parser(
        "gate-run",
        help=(
            "Run a detected gate by name; a host_slot gate first takes the"
            " host-wide slot. Exit 75 with CW_GATE_SLOT_BUSY: not run, re-issue."
        ),
    )
    gate_run_parser.add_argument(
        "name",
        help=(
            "Gate name exactly as detect-gates printed it (its command is looked"
            " up from CLAUDE.md, not passed)"
        ),
    )

    # gate-pass
    gate_pass_parser = subparsers.add_parser(
        "gate-pass",
        help=(
            "Skip a redundant gate re-run: record a pass, or check for one at the"
            " current HEAD"
        ),
    )
    gate_pass_parser.add_argument(
        "action",
        choices=["record", "check"],
        help=(
            "record: stamp the gate as passed at HEAD (clean tree only); check:"
            " report whether a stamp still applies"
        ),
    )
    gate_pass_parser.add_argument(
        "name",
        help=(
            "Gate name exactly as detect-gates printed it (its command is looked"
            " up from CLAUDE.md, not passed)"
        ),
    )
    gate_pass_parser.add_argument(
        "--base",
        default="main",
        help=(
            "Base branch recorded if a new state file is created (record only;"
            " default: main)"
        ),
    )

    _add_ci_evidence_parsers(subparsers)

    args = parser.parse_args()

    dispatch = {
        "gate-ci-evidence": cmd_gate_ci_evidence,
        "ci-deferral": cmd_ci_deferral,
        "ci-reuse-plan": cmd_ci_reuse_plan,
        "detect-gates": cmd_detect_gates,
        "snapshot": cmd_snapshot,
        "check-scope": cmd_check_scope,
        "status": cmd_status,
        "clean": cmd_clean,
        "gate-timeout": cmd_gate_timeout,
        "gate-pass": cmd_gate_pass,
        "gate-run": cmd_gate_run,
    }

    handler = dispatch.get(args.command)
    if handler:
        handler(args)


if __name__ == "__main__":
    main()
