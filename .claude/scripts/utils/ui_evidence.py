"""UI-evidence gate for ``prep_pr_finalize.py arm-automerge --require-ui-evidence``.

A stdlib-only copy of the judgement cw makes at FINALIZE Step 4d
(``cw.stage_verification.finalize_ui_evidence`` and
``finalize_pr.strip_cw_regions``): a PR that changes UI files and carries no
screenshot or video in its description is held, not armed. Scripts under
``.claude/scripts`` must not import ``cw``, so the constants and the region
stripper are copied here and pinned to cw's by
``tests/test_prep_pr_finalize_ui_evidence.py``.

:func:`hold_reason` returns ``None`` when the arm may go ahead and a one-line
refusal otherwise. Anything it cannot read is a refusal (fail closed).
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from types import ModuleType

    Gh = Callable[[list[str]], subprocess.CompletedProcess[str]]

MISSING: Final = "ui_evidence_missing"
UNREADABLE: Final = "ui_evidence_unreadable"

CONFIG_KEY: Final = "ui_paths_regex"
DEFAULT_UI_PATHS: Final = r"^frontends/.*\.(tsx|ts)$"
TEST_PATHS: Final = re.compile(r"(__tests__|\.test\.|\.spec\.)")
MEDIA: Final = re.compile(r"<img|!\[.*\]\(.*\)|user-attachments|\.webm|\.mp4")

REVIEW_ADJUDICATION_HEADING: Final = "## Review adjudication"
OVERRIDE_HEADING: Final = "## Operator override"
SIGNOFF_PREFIX: Final = "<!-- cw-review-signoff:"
START_MARKER: Final = "<!-- cw-review-signoff:start -->"
END_MARKER: Final = "<!-- cw-review-signoff:end -->"
_NEXT_REGION: Final = re.compile(rf"\n(?:## |[ \t]*{re.escape(SIGNOFF_PREFIX)})")

_MAX_LISTED_FILES: Final = 5
# The pull-request files API returns at most this many, so a list this long may
# be missing files.
_API_FILE_CAP: Final = 3000
_FILES_LABEL: Final = "gh api pulls/files"


class _UnreadableError(Exception):
    """An input the gate needs could not be read; the message is the cause."""


# --- cw-region stripping (copy of finalize_pr.strip_cw_regions) ---


def _heading_spans(text: str, heading: str) -> list[tuple[int, int]]:
    found = re.finditer(rf"^{re.escape(heading)}[ \t\r]*$", text, re.MULTILINE)
    spans: list[tuple[int, int]] = []
    for match in found:
        after = _NEXT_REGION.search(text, match.end())
        spans.append((match.start(), after.start() if after else len(text)))
    return spans


def _signoff_spans(text: str) -> list[tuple[int, int]]:
    """Each sign-off block, with an unterminated start running to the end."""
    spans: list[tuple[int, int]] = []
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    index = 0
    while index < len(lines):
        marker = lines[index].strip()
        if marker == START_MARKER:
            end = next(
                (
                    n
                    for n in range(index + 1, len(lines))
                    if lines[n].strip() == END_MARKER
                ),
                None,
            )
            stop = len(lines) - 1 if end is None else end
            spans.append((offsets[index], offsets[stop + 1]))
            index = stop + 1
            continue
        if marker == END_MARKER:
            spans.append((offsets[index], offsets[index + 1]))
        index += 1
    return spans


def strip_cw_regions(body: str) -> str:
    """*body* without the regions cw itself writes into a PR body.

    Same output as ``cw.stage_verification.finalize_pr.strip_cw_regions``.
    """
    text = body.replace("\r\n", "\n")
    spans = sorted(
        _heading_spans(text, REVIEW_ADJUDICATION_HEADING)
        + _heading_spans(text, OVERRIDE_HEADING)
        + _signoff_spans(text)
    )
    kept: list[str] = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            kept.append(text[cursor:start])
        cursor = max(cursor, end)
    kept.append(text[cursor:])
    return "".join(kept)


# --- the gate ---


def unreadable_reason(pr_number: int, cause: str) -> str:
    """The refusal line for an input that could not be read."""
    return f"{UNREADABLE}: PR #{pr_number}: {cause}; not arming auto-merge."


def _missing_reason(pr_number: int, paths: list[str]) -> str:
    listed = ", ".join(paths[:_MAX_LISTED_FILES])
    return (
        f"{MISSING}: PR #{pr_number} changes UI files ({listed}) and its"
        " description has no screenshot or video; not arming auto-merge."
        " A human attaches evidence, then arms it."
    )


def _ui_regex(config_path: Path, yaml_module: ModuleType | None) -> re.Pattern[str]:
    """The config's ``ui_paths_regex`` (or the default); raises when unreadable."""
    try:
        text = config_path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return re.compile(DEFAULT_UI_PATHS)
    except (OSError, ValueError) as err:
        message = f"cannot read {config_path}"
        raise _UnreadableError(message) from err
    value: object = None
    if yaml_module is None:
        if CONFIG_KEY in text:
            message = f"{config_path} declares {CONFIG_KEY} but PyYAML is unavailable"
            raise _UnreadableError(message)
    else:
        try:
            parsed = yaml_module.safe_load(text)
        except (yaml_module.YAMLError, ValueError) as err:
            message = f"cannot parse {config_path}"
            raise _UnreadableError(message) from err
        value = parsed.get(CONFIG_KEY) if isinstance(parsed, dict) else None
    if isinstance(value, str):
        try:
            return re.compile(value)
        except re.error:
            return re.compile(DEFAULT_UI_PATHS)
    return re.compile(DEFAULT_UI_PATHS)


def first_line(text: str, fallback: str) -> str:
    """The first line of *text* once stripped, or *fallback* when it is blank."""
    lines = text.strip().splitlines()
    return lines[0] if lines else fallback


def _gh_output(gh: Gh, argv: list[str], label: str) -> str:
    """Stdout of ``gh *argv``; raises ``_UnreadableError`` on any failure."""
    try:
        done = gh(["gh", *argv])
    except subprocess.TimeoutExpired as err:
        seconds = f"{err.timeout:g}" if err.timeout is not None else "?"
        message = f"gh timed out after {seconds}s"
        raise _UnreadableError(message) from err
    except OSError as err:
        message = f"gh could not run: {err}"
        raise _UnreadableError(message) from err
    if done.returncode != 0:
        first = first_line(done.stderr, f"exit {done.returncode}")
        message = f"{label} failed: {first}"
        raise _UnreadableError(message)
    return done.stdout


def _changed_files(pr_number: int, gh: Gh) -> list[str]:
    """Every changed file name of the PR, raw; raises when the list may be short.

    Not ``gh pr diff --name-only``: that keeps git's C-quoting on non-ASCII
    names, which then match no path regex, and GitHub refuses it past 300 files.
    gh fills ``{owner}/{repo}`` from the repository of its cwd (or ``GH_REPO``),
    the same one ``gh pr view`` reads.
    """
    endpoint = f"repos/{{owner}}/{{repo}}/pulls/{pr_number}/files?per_page=100"
    out = _gh_output(
        gh, ["api", "--paginate", endpoint, "--jq", ".[].filename"], _FILES_LABEL
    )
    names = [line for line in out.splitlines() if line]
    if len(names) >= _API_FILE_CAP:
        message = (
            f"{_FILES_LABEL} returned {len(names)} files and the API stops at"
            f" {_API_FILE_CAP}, so the list may be truncated"
        )
        raise _UnreadableError(message)
    return names


def _ui_files(pr_number: int, pattern: re.Pattern[str], gh: Gh) -> list[str]:
    return [
        path
        for path in _changed_files(pr_number, gh)
        if pattern.search(path) and not TEST_PATHS.search(path)
    ]


def _pr_body(pr_number: int, gh: Gh) -> str:
    out = _gh_output(
        gh, ["pr", "view", str(pr_number), "--json", "body"], "gh pr view --json body"
    )
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        data = None
    body = data.get("body") if isinstance(data, dict) else None
    if not isinstance(body, str):
        message = "gh pr view --json body returned no body string"
        raise _UnreadableError(message)
    return body


def hold_reason(
    pr_number: int,
    *,
    config_path: Path,
    yaml_module: ModuleType | None,
    gh: Gh,
) -> str | None:
    """The refusal line when the PR must not be armed, else ``None``.

    UI files are the PR's changed paths matching ``ui_paths_regex`` (read from
    *config_path*; absent file means the default) minus test paths. With none,
    the arm is clear and no body is read. Otherwise the PR description, with
    cw's own regions removed, must contain a screenshot or video.
    """
    try:
        pattern = _ui_regex(config_path, yaml_module)
        paths = _ui_files(pr_number, pattern, gh)
        if not paths:
            return None
        body = _pr_body(pr_number, gh)
    except _UnreadableError as err:
        return unreadable_reason(pr_number, str(err))
    if MEDIA.search(strip_cw_regions(body)) is None:
        return _missing_reason(pr_number, paths)
    return None
