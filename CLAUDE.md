# claude-workspace (cw)

Multi-session workspace orchestrator for Claude Code.

**For Python coding standards, see [PYTHON-PATTERNS.md](PYTHON-PATTERNS.md)**

## Respect the user's operating choices

When reviewing a change, ask **what new obligation, permission or restriction
would a user take on simply by using cw, and where did they choose it?**

Preserve the behavior the user already gets from the selected workflow, their
configuration and the underlying tool. An omitted setting leaves the decision
with its owner. Running unattended alone does not authorize cw to approve or
deny requests, change persistent settings, or introduce a new prerequisite.
Apply this in both directions, including changes intended to make work safer
or more convenient.

If a change needs a new commitment, identify the user decision or existing
contract that requires it. Otherwise keep it out of the default path. Describe
any concrete incompatibility and its scope in review. Test observable behavior,
such as the arguments cw passes when a setting is omitted and when one is
explicitly supplied. Reviewers decide whether the change is justified.

## Project Structure

- `src/cw/` - Main package
  - `cli/` - Click CLI package: root `main` group in `_base.py`, one submodule per command area
  - `config.py` - Client config loading (~/.config/cw/clients.yaml)
  - `exceptions.py` - Custom exception hierarchy
  - `handoff.py` - Handoff document parsing
  - `history.py` - Event history tracking
  - `models.py` - Pydantic models (Session, Client, State)
  - `queue.py` - Task queue for inter-session messaging
  - `cli/sessions.py` - Session inspection
  - `worktree.py` - Git worktree management for parallel work
  - `native_daemon.py` - Native `claude --bg` daemon client and protocol
- `config/` - Example configuration files
- `tests/` - Test suite

### Adding a top-level command

`main` is a `LazyGroup` (#2934): `cw.cli` imports no command module, and each
top-level name resolves from the static `LAZY_COMMANDS` map in
`src/cw/cli/_lazy.py` on first use. A new top-level command needs an entry
there (module, attribute, short help, and `also_import` for any module that
registers sub-commands onto it from outside). `tests/test_cli_lazy.py` fails on
drift and prints a regenerated map. Keep `cw.cli._base` free of module-level
imports of `cw.config`, `cw.models` or `cw.dispatch`; the same test pins it.

## `.claude/skills`/`.claude/commands`/`.claude/scripts` — Repo Copy Is Authoritative

This repo's `.claude/skills`, `.claude/commands`, and `.claude/scripts`
directories are git-tracked and are the **authoritative copy for anything a
dispatched worker loads** — `cw` spawns headless sessions rooted in a worktree
of this repo, and those sessions resolve skills/commands (and the scripts those
commands invoke, e.g. `/prep-pr` → `prep_pr_state.py`) from the worktree's own
`.claude/` tree. `scripts/install-skills.sh` symlinks all three into
`~/.claude/` for interactive use; a copy of a cw-owned script tracked anywhere
else is a stale duplicate by construction (#2090).

`~/.claude/skills` and `~/.claude/commands` are symlinks into the separate
`global-claude` repo. They are what an **interactive** `claude` invocation
resolves when you're not inside a `cw`-managed worktree — a different
resolution path with a different source of truth.

Because both are single top-level symlinks, `readlink -f` on a path under
`~/.claude/skills/<name>` or `~/.claude/commands/<name>` proves nothing about
whether *this* repo's tracked copy matches it — the two trees can silently
drift apart. `git ls-files .claude/skills/ .claude/commands/ .claude/scripts/` inside this
repo is the ground truth for what a worker will load. `cw doctor`'s
`skills-commands-drift` check automates the comparison — see
[docs/INSTALL.md](docs/INSTALL.md#verify-with-cw-doctor).

For stage changes, read [ADR-0030](docs/adr/0030-one-skill-per-stage.md)
and the current `ARCHITECTURE.md` §7/§8. Each migrated stage delegates to
one tracked skill. Today, retain command tags and the Codex renderer for
unmigrated stages (headless contract §4.5). Keep new procedure in the shared
source and launch arguments in the harness builder. Verify actual launch
inputs and remove each migration exception with its last caller.

## Development

```bash
uv run cw --help                    # Run CLI
uv run pytest tests/ -v             # Run tests
uv run ruff check src/ tests/       # Lint
uv run mypy src/                    # Type check
uv run pytest tests/ --cov=cw --cov=.claude/scripts   # Coverage report
```

## Quality Gates

Before committing, run **every** gate CI enforces (`.github/workflows/ci.yml`),
in order. The first nine run in CI, with gates 8 and 9 both executing in the
single pre-commit step; passing only a subset is the #1 cause of a green local
run that fails CI (see #436):

```bash
uv lock --check                                                  # 1. Lockfile in sync
uv sync --locked --dev --extra mcp                               # 2. Sync venv (incl. mcp extra), as CI installs
uv run ruff check src/ tests/                                    # 3. Lint
uv run ruff format --check src/ tests/                           # 4. Format
uv run mypy --strict src/                                        # 5. Type check
uv run python .claude/scripts/check_imports.py                   # 6. Smoke-import .claude scripts
uv run python .claude/scripts/check_changelog_frozen.py          # 7. Freeze released CHANGELOG sections
uv run pre-commit run actionlint --all-files                     # 8. Lint workflows (actionlint)
uv run pre-commit run --all-files                                # 9. Hooks
uv run --extra mcp pytest tests/ -n logical -m 'not integration' \
  --cov=cw --cov=.claude/scripts --cov-report=xml && uv run coverage report --include='src/cw/*' --fail-under=88 && uv run coverage report --include='.claude/scripts/*' --fail-under=84  # 10. Unit + per-tree cov (src/cw ≥88%, .claude/scripts ≥84%)
uv run pytest tests/ -m integration                              # 11. Integration
uv run diff-cover coverage.xml --compare-branch=origin/main \
  --fail-under=90                                                # 12. Patch coverage ≥90%
```

(CI additionally runs a separate `package-smoke` job — wheel build +
`cw --version` / `cw guide` / a local-clone `scripts/install.sh` smoke test —
that has no local equivalent in this list. CI runs gates 1 to 9 in the
`test-gates` job, gate 10 in four `test-unit` shards that split the suite by
node id (#4327, #4540), and gate 11 on shard 1. The `test (ubuntu-latest, 3.13)`
job combines the shard coverage, applies the floors and gate 12, and fails
unless `test-gates` and every shard succeeded. Every gate above runs on Linux only;
the weekly `macOS Weekly` workflow runs a serial smoke suite, and pull requests
run no macOS job. Mark real OS tests `platform_sensitive`. Add an individual
pytest node ID to `tests/macos-smoke.txt` only for a distinct portability risk
such as flock, fork, the process table or BSD shell behaviour. Keep edge-case
matrices on Linux.)

Gate 1 must run **standalone and first**, exactly as in CI. `uv run` locks-and-
syncs implicitly, so any later gate silently repairs a stale `uv.lock` on disk —
leaving the drift uncommitted and CI red. Do not fold it into a `uv run …`
invocation.

Gate 2 is CI's `uv sync --dev --extra mcp` install step, run with `--locked`.
It exists because `uv run` (gates 3+) does not upgrade an extra that is already
installed but stale. Observed case (#2188): the venv held `mcp 1.27.1` while
`uv.lock` pinned `mcp 2.1.1`, and gate 5 failed with `[arg-type]` errors at
`src/cw/_events_channel_base.py:50,130` on untouched code while CI was green.
If gate 5 reports errors in files you did not touch, run gate 2 and re-run
gate 5 before editing `src/`. `--locked` makes gate 2 fail instead of rewriting
a stale `uv.lock`, so it cannot mask gate 1; CI's install step is the same
command without `--locked`, which is safe there because CI's lock check has
already asserted the lock. `uv sync` is exact by default: it removes packages
the lock does not list, so a bare `uv sync` uninstalls hand-installed packages
and, without `--extra mcp`, the mcp extra itself. That is why the gate is
written `--locked --dev --extra mcp` rather than bare (`--dev` is redundant,
since the dev group is on by default, and is kept only so the token set is
CI-identical). The exact-sync removal still applies to the gate as written, so
anything installed by hand into the project venv with `uv pip install` is
removed. The pre-push diff-cover hook runs `uv run --extra mcp pytest`
(#2242), so it re-syncs a stale mcp extra itself, and `docs/INSTALL.md`'s
contributor setup uses the same command as gate 2. Gate 2 is an environment step that mutates the venv, not a check: a failure
there (no network, cold cache) is an environment problem to report, not code
to fix or a reason to revert a resolved merge.

Pre-commit hooks enforce gates 1, 3–5, 7, and 8 (gate 9 *is* the hook suite)
automatically on `git commit` — git invokes them directly, with no `uv run`
wrapper, so gate 1 is genuine on that path. Only running gate 9 **by hand** via
`uv run pre-commit run` masks it. Gates 2 and 6 have no hook: gate 6 runs only
in CI and this list, and gate 2 is a venv sync, not a check. (The hook's mypy
runs in pre-commit's isolated env without `mcp`, so it never sees the
stale-extra failure.)

No commit-stage hook runs the test suite: it would run on every commit, a
worker's fix-cycle commits included, and take minutes. Gate 10 and CI run it,
and `tests/test_ci_workflow.py` fails if a commit-stage hook runs pytest.

The commit hook must be installed in the checkout every worktree shares:
`uv run pre-commit install --hook-type pre-commit`. A plain `pre-commit install`
installs the commit hook only (#3076). The pre-push diff-cover hook is opt-in,
for interactive contributors only: install it separately with
`uv run pre-commit install --hook-type pre-push`. With no hook installed,
`git commit` runs no checks at all and the first failure is in CI; a codex
fix-cycle commit once shipped unformatted code that way.
A dispatched worker must not run `pre-commit install` or `pre-commit uninstall`, and never from inside a ticket worktree: hooks are installed only from the main checkout (the shared clone), by the operator, with `uv run pre-commit install --hook-type pre-commit`. cw does not refuse the command. The `hook-install-python/<client>` check in `cw doctor` reports a missing or worker-venv interpreter after the fact.
Both commands rewrite the `.git/hooks` every worktree shares and pin
`INSTALL_PYTHON` to the venv of the checkout that ran them. `pre-commit install`
refuses while `core.hooksPath` is set, so unset it first
(`git config --unset core.hooksPath`) and check `git rev-parse --git-path hooks`
for an executable `pre-commit` file.
`cw doctor` reports a missing, non-executable, `core.hooksPath`-bypassed or stale-`INSTALL_PYTHON`
hook as the advisory `commit-hook/<client>` warning, any shared hook whose `INSTALL_PYTHON` lies inside a dispatch-worktree base or is not an executable file as `hook-install-python/<client>` (a `pre-commit` hook that `commit-hook/<client>` already reports as stale is not repeated),
and `core.bare=true` as `repo-bare/<client>`.

The opt-in pre-push hook outlives its ssh connection (#3222): `git push` opens the ssh connection before the hook's roughly 13-minute `diff-cover` run, and GitHub closes an idle connection with `Connection to github.com closed by remote host` while the hook is still green. The durable fix is a `Host github.com` stanza in `~/.ssh/config` with `ServerAliveInterval 20` and `ServerAliveCountMax 6`. A one-off alternative is `GIT_SSH_COMMAND="ssh -o ServerAliveInterval=20 -o ServerAliveCountMax=6"`. Project `/ship-it` Step 2 sets that keepalive itself when nothing else configures ssh for the push. The hook is deliberately not shortened: its pytest run writes the `coverage.xml` that the 90% patch gate reads.

Gate 7 compares each released `## [X.Y.Z]` section of `CHANGELOG.md` with the
copy its release tag captured, for `[tool.cw.changelog_freeze].since_tag` and
every later tag (#2304). Run locally it warns and passes when release tags have
not been fetched; CI passes `--require-tags`, so a missing tag fails there.
Fix a stale local checkout with `git fetch --tags`.

Gate 8 runs `actionlint` over `.github/workflows/` (#1626). Its version is
pinned once, as the `rhysd/actionlint` hook in `.pre-commit-config.yaml`; CI
runs that hook through its existing pre-commit step, so there is no dedicated
CI step to mirror. shellcheck, which checks the `run:` blocks, is pinned in
that hook's `additional_dependencies`, so host and CI run the same version
whatever is installed on the host. It is a `language: golang` hook, so the first
run bootstraps Go and needs network.

Gate 9 also runs the `hook-pins` hook (#2961): `.claude/scripts/check_hook_pins.py`
fails when any mirrors-mypy `additional_dependencies` entry is not an exact `==`
pin equal to its `uv.lock` version. It exists because floor-only specs let CI
resolve a newer `click` than the lock did, so mypy checked against packages the
project never tested with. After `uv lock --upgrade…` moves one of those nine
packages, the check prints the exact replacement lines to paste into
`.pre-commit-config.yaml`. It does not pin transitive dependencies. It fires
when `.pre-commit-config.yaml` or `uv.lock` is staged, and on `--all-files`.

Gate 10 runs pytest under xdist (`-n logical`, as CI does) (#3070), for speed.
Headless workers run every gate as a gate job (`.claude/scripts/gate_job.py`),
which has no time limit, so `quality_gates.timeouts` is a slow-gate signal
only, never a budget.
pytest-cov combines worker data, so both per-tree floors and gate 12 still
compute from one `.coverage` / `coverage.xml` locally. In CI each shard writes
its own `.coverage`, and the `test` job combines them into that one file before
the floors and gate 12 read it.

Gate 10 measures both worker-loaded source trees, `src/cw` and
`.claude/scripts`, and holds each to its own floor (#2249): one blended figure
would let `src/cw` regress behind the far lower scripts figure. The whole
`.claude/scripts` tree counts, with no omit list, so a script tested only
through a subprocess counts as uncovered. Because both trees land in
`coverage.xml`, gate 12 now checks `.claude/scripts` diffs instead of passing
them by vacuum; a green gate 12 on a diff that touches neither tree still means
"not measured", not "covered". Ratchet: when a ticket lifts script coverage,
raise the scripts floor in the same PR to floor(measured) − 2, here and in
CI's "Coverage floors" step together; never lower a floor to land a change.

**Requirements:**
- `uv lock --check` - **ZERO drift**. Any `pyproject.toml` edit that moves the
  project version or its dependencies must carry the regenerated `uv.lock` in
  the same commit.
- `ruff check` - **ZERO violations allowed**. Function-level complexity is gated by
  the `PLR` rules: ≤12 branches (`PLR0912`), ≤50 statements (`PLR0915`), ≤6 returns
  (`PLR0911`). When a function trips these, **extract helpers** — don't suppress.
  `PLR0913` (too-many-arguments) is intentionally disabled: Click injects one
  parameter per option and the rule fights helper extraction (see `pyproject.toml`).
- `ruff format --check` - **ZERO reformats** (run `ruff format` to fix; `ruff check` does NOT enforce formatting)
- `mypy --strict` - **ZERO type errors allowed**
- Test suite - **100% pass rate required**
- `src/cw` coverage **≥88%** and `.claude/scripts` coverage **≥84%** (separate floors, never blended); new/changed lines (patch coverage) **≥90%** — cover every new branch, including `except`/error paths
- No suppressions (`# noqa`, `# type: ignore`) without explicit approval (escalate: worker → orchestrator → user)

Report format: Only actionable problems. Zero praise, zero summaries.

## Module Size

Keep source modules under **~1000 lines**. This is a review-enforced convention
(ruff has no module-line rule) — treat it as a ceiling, not a target.

- **Approaching ~800 lines:** a yellow flag. Check whether the module still owns
  a single concern; if it has accreted several, plan a split.
- **Exceeding ~1000 lines:** split it into a package — one submodule per concern,
  with an `__init__.py` that re-exports the public surface so import sites stay
  stable. `cw.cli` and `cw.reconcile` follow this shape.
- **Cohesion beats raw count.** Do not split a cohesive module just to clear the
  number (e.g. `events.py` is large but is shared infrastructure for a
  single concern). Conversely, a smaller module mixing unrelated concerns is
  still a smell.
- Extract helpers rather than letting individual functions grow unbounded; long
  functions with many branches or arguments are the usual driver of oversized
  modules.

Test files map 1:1 onto source modules (see Testing), so this ceiling targets
`src/` modules. The exception is the shared test-infrastructure layer:
`tests/conftest.py` (bootstrap and `pytest_plugins` registration only) and the
concern modules under `tests/_shared/` are held to the same ~1000-line ceiling,
pinned by `tests/test_shared_layer.py`. New shared fixtures and helpers go in
the concern module under `tests/_shared/`, never into `tests/conftest.py`.

## Testing

Tests across test files (see `tests/`). Test files map one-to-one
onto source modules (`test_cli.py` ↔ `cli.py`, `test_native_daemon.py` ↔
`native_daemon.py`, etc.).

**Patterns:**
- Isolation: the autouse `tmp_config_dir` fixture in
  `tests/_shared/autouse_isolation.py` patches
  every `cw.config.*` path at module load; consumers read paths through
  accessor functions so no per-test module-local patching is needed
- HOME is redirected by construction (#1756): `tests/_session_home.py` (the
  first entry of `conftest.py`'s `pytest_plugins`, imported before any `cw`
  import) points `HOME` at a throwaway dir and drops `XDG_*`, and the autouse
  `_isolate_home` fixture (`tests/_shared/autouse_isolation.py`) sets `HOME` to
  `tmp_path / "_home"` per test. Use `Path.home()`, never
  `monkeypatch.setenv("HOME", ...)`, unless the HOME needs specific content.
  Git identity comes from `$HOME/.gitconfig` (`_clean_git_env()` strips
  `GIT_*`). Live runs opt out with `CW_TEST_REAL_HOME=1` or an
  `INTEGRATION_*` live gate
- Mock `cw.native_daemon.FakeNativeDaemonClient` via the `mock_native_daemon`
  fixture for daemon-origin spawn and reconcile tests
- Use `freezegun` for time-dependent assertions
- Use Click's `CliRunner` for CLI tests
- File-based locking for concurrent session state access
- No unit test writes under the checkout's real `.cw/` (#3113): the autouse
  `_real_cw_guard` fixture arms an audit hook (`tests/_real_cw_guard.py`) that
  refuses, records and aborts any write there, so a swallowed `OSError` still
  fails the test at teardown. The pytest basetemp and `tempfile.gettempdir()`
  stay writable, because a dispatched worker's `TMPDIR` is `<worktree>/.cw/tmp`.
  Run a test that drives `cw review adjudicate` from `tmp_path`, never the
  repo root. Opt out with `@pytest.mark.real_cw_write_allowed` (justify it);
  `integration` tests are exempt. Subprocess children are not seen.
- Dispatch context isolation (#3952): every non-integration unit test starts
  in a headless-shaped cwd (`tmp_path/_dispatch_cwd`), not the repo root, and
  the Python context walk is confined to the basetemp. A test that needs a
  non-worker cwd does `monkeypatch.chdir(tmp_path)`. Read repo files through
  `_REPO_ROOT`, never relative paths. Limit: a refusal test that asserts only
  `exit_code != 0` passes vacuously; assert the message. Logic:
  `tests/_cw_context_isolation.py`.

## Key Patterns

- State stored at `~/.local/share/cw/sessions.json`
- Client config at `~/.config/cw/clients.yaml`
- Integrates with existing handoff pipeline at `~/.claude/scripts/generate_handoff.py`
- File-based locking prevents concurrent state corruption
- Event history provides audit trail for session lifecycle

## Shell Completion

Enable tab completion for `cw` commands:

```bash
# Bash (~/.bashrc)
eval "$(_CW_COMPLETE=bash_source cw)"

# Zsh (~/.zshrc)
eval "$(_CW_COMPLETE=zsh_source cw)"

# Fish (~/.config/fish/config.fish)
_CW_COMPLETE=fish_source cw | source
```

Run `cw completion <shell>` to see the activation snippet.

Completions provide:
- Client names for client options
- Session names for `peek` (filters out completed sessions)

## Common Workflows

### Inspect sessions

```bash
# Check what's running
cw status
```

### Multi-client workflow

```bash
# List all active sessions
cw list
```

## Architecture Decisions

- **Flat JSON state**: Simple, human-readable. Single-user tool.
- **Native daemon backend**: Workers are spawned via `claude --bg` and tracked by short hex session id in `~/.claude/daemon/roster.json`. No multiplexer required.
- **On-demand reconciliation**: `cw doctor --reap`, and each `dispatch_tick` call `reconcile()` to detect phantoms (sessions in state but absent from the daemon roster). By default (`reap_policy: signal_only`, per ADR-0006) detection emits `SESSION_REAP_PROPOSED` and routes the task to `BLOCKED_ON_USER` — no destructive mutation. Destructive act (the phantom sweep's RUNNING→PENDING revert, the mid-turn usage-limit daemon stop) requires `reap_policy: auto` for the lane, or an explicit `cw doctor --reap` (the orchestrator session runs it, per [ADR-0020](docs/adr/0020-the-operator-is-the-orchestrator-session.md)). No reconcile act removes a worktree; the ungated daemon stops (including the merged-PR, routed-sentinel and foreign-result completions and the leaked-worker sweep) act on workers whose owning session is terminal or absent. Three exceptions stop a session that was live at detect time: the shipped release (#2715, ADR-0006 amendment), once its recorded `shipped` result has its own OPEN/MERGED PR (it fails closed on an absent, unreadable or foreign drain stamp), the finished fix-session completion (#4034, ADR-0014 clarification), once the harness roster reports the FIX session's `state` as `done` while a RUNNING row still names it, and the idle-teammate completion (#4597, ADR-0014 clarification), once a routed session's roster entry and job state show only idle teammates left. No background daemon needed. `cw status` and `cw list` are pure reads and never reconcile (#2938).
- **File-based locking**: Prevents concurrent state corruption from parallel session operations. Locks are ranked and re-entry raises instead of hanging; no subprocess runs under `sessions_lock` outside a ticketed allowlist ([ADR-0019](docs/adr/0019-lock-hierarchy-and-no-subprocess-under-sessions-lock.md)).
- **Event history**: Audit trail for session lifecycle transitions.

**Operator runbooks:** [`docs/dispatch-runbook.md`](docs/dispatch-runbook.md) — end-to-end `cw dev-queue` dispatch procedure. [`docs/session-disposition.md`](docs/session-disposition.md) — how to read a session's outcome from the transcript sentinel.

---

# Model Usage & Cost Optimization

**Cost per 1M tokens:** Haiku $0.25/$1.25 | Sonnet $3/$15 | Opus $15/$75

| Model | When to Use |
|-------|-------------|
| **haiku** | Quick searches, simple edits, file operations, status checks |
| **sonnet** | Default - implementation, reviews, planning, multi-file analysis |
| **opus** | Only when explicitly requested or Sonnet fails on complex reasoning |

### Per-client worker pinning

Each client can pin the model used by autonomous workers (auto-dev,
dispatch) via the `worker_model` field in `clients.yaml`. When set, `cw`
forwards `--model <worker_model>` to `claude --bg` at worker creation in `src/cw/spawn.py`.

## Agent Spawning Decision Tree

**Default: Work directly unless clear reason to spawn.**

Don't spawn agents for:
- Single file reads, simple searches, finding files by name
- 1-3 related file reads (read in parallel directly)
- Single commands answerable from recent context

Do spawn agents for:
- Exploring unfamiliar codebase (1 Haiku Explore agent)
- Complex multi-file changes (5+ files)
- Parallel independent tasks (code review fixes)
- Long-running background work (tests, builds)

Agent count guidelines:
- Simple search: 0 (direct tools)
- Single area explore: 1 haiku
- Multi-area explore: 1-2 haiku max
- Planning/Implementation: 0-1 sonnet
- Code review (5+ items): 2-3 sonnet

## Pre-Flight Checklist

Before acting, ask:
1. Can Haiku do this instead of Sonnet?
2. Can I use direct tool calls instead of spawning agent?
3. Can 1 agent do what I planned for 2-3?
4. Do I need all these files or just 1-2?
5. Is there a more targeted search than exploration?

---

# Proactive Task Delegation

**Delegate aggressively.** Parallelize when possible.

## When to Delegate

- **Multiple independent subtasks** - Spawn parallel agents, one per subtask
- **Large feature with distinct parts** - Spawn agents in separate worktrees
- **Research + implementation** - Spawn research agent in background while planning
- **Tests + implementation** - Spawn test-writing agent in parallel with feature work
- **Code review feedback (5+ items)** - Spawn agents for independent feedback categories

### Code Review Implementation

**Don't use agents for:**
- 1-3 quick, straightforward fixes (typos, simple logic changes, single-file edits)
- Sequential/dependent feedback where each fix informs the next
- Simple refactoring in a single file or component

**Do use agents for:**
- 5+ independent feedback items that can be parallelized
- Feedback spanning multiple files/subsystems
- Large refactoring across the codebase
- Combined implementation + test + documentation changes

## How to Delegate

1. **Background agents**: Use `Task` tool with `run_in_background: true`
2. **Worktree isolation**: Use worktrees for branch-isolated work
3. **Track progress**: Use `TodoWrite` to track delegated tasks

## Parallel Execution Rules

When spawning parallel agents with `run_in_background: true`:
- **DO NOT run mypy in parallel** - Type caches conflict when multiple agents run simultaneously. Run mypy serially or after parallel work completes.
- **DO run ruff in parallel** - It's fast and thread-safe.
- **DO run pytest in parallel** - Test isolation handles it fine. Can safely run 3-4 test suites in parallel.
- **Coordinate file access** - If multiple agents modify overlapping files, they must coordinate sequentially instead of in parallel.

**Parallelization guidelines:**
- Up to **6 agents** can run simultaneously without resource contention
- For heavyweight operations (full pytest, large project builds): spawn 3-4 agents max
- For lightweight operations (linting, quick checks): can spawn up to 6 agents

## Agent File Operations

**Problem:** Background agents have limited Bash permissions and shell aliases (e.g., `cp -i`) block on prompts.

**Rule: Agents MUST use Read/Write tools for file operations, NOT Bash.**

| Operation | Use This | NOT This |
|-----------|----------|----------|
| Copy file | `Read` source then `Write` destination | `Bash(cp ...)` |
| Move file | `Read` then `Write` then `Bash(rm)` | `Bash(mv ...)` |
| Create file | `Write` | `Bash(echo >)` |
| Read file | `Read` | `Bash(cat)` |

**gh body files:** author every `gh pr create`, `gh issue comment`, `gh issue edit`,
and `gh pr edit` body via the **Write tool** to a disk file, then pass
`--body-file <path>`. Never heredoc-inline a body into the command (e.g.
`--body "$(cat <<EOF ... EOF)"`) or `$(cat ...)` it from a Bash-composed
temp file — the same "Bash heredoc/redirection blocks on prompts, Write
tool doesn't" rule above applies to command bodies, not just file
copy/move/create.

---

# Code Writing Process

**Goal: Write clean code that passes ruff/mypy FIRST TIME, every time.**

## Before Writing Significant Code (>20 lines or multi-file)

### 1. Pattern Scan (5 min max)
- Read 2-3 similar files in the codebase
- Note the conventions (error handling, validators, type annotations, constants)
- Understand what patterns are expected in this context

### 2. Linting Pre-Check (in your head)
Before touching the editor, ask:
- Will this have magic numbers? Extract constant first
- Will this need error messages? Extract to variable first (EM101 rule)
- Are there 3+ similar code patterns? Plan extraction immediately
- Type annotations complete? (including `-> None` on all functions)
- Using `Any`? Replace with `object` or specific type

### 3. Read Relevant Documentation Section
Before writing, read the enforced rules that apply in [PYTHON-PATTERNS.md](PYTHON-PATTERNS.md):
- **Always:** "Python & Pydantic Conventions"
- **If testing:** "Test Architecture Principles"

### 4. Conservative Defaults
- When uncertain about a pattern, be MORE explicit, not less
- Better to extract a helper early than refactor it later
- Better to add full type annotations than minimal ones
- Better to use existing utilities than implement custom logic

### 5. State Approach BEFORE Writing

Explicitly communicate:

**Pattern scan results:**
- What conventions found in similar files
- Error handling patterns, validators, type annotations

**Linting guards:**
- Which ruff/mypy rules to follow
- Specific choices (object vs Any, constants vs magic numbers)

**Architectural approach:**
- Structure to use
- Where helpers/validators will live
- Test coverage approach

**Then:** Write clean code that passes ruff/mypy on first attempt

### Interpreter & Compiled-Dependency Isolation (test pitfall)

When writing or resolving a test that runs code under a "bare" or *different* interpreter — e.g. invoking `/usr/bin/python3` to prove a `sys.path` bootstrap works outside `uv run` — account for transitive **compiled** dependencies. C extensions (`pydantic_core`, etc.) are **ABI-bound to the interpreter that built them**: the venv's `.so` will not load under a foreign interpreter, even one of the same Python version. "Dependency not importable from this path" is NOT the same as "use a different interpreter."

- **Isolate via flags on the SAME interpreter, not by switching interpreters.** To exercise a bootstrap while keeping compiled deps loadable, use `sys.executable -S` (skips `site` processing so the editable `.pth` doesn't auto-add the package) plus `PYTHONPATH=<venv purelib>` (so deps stay importable) — NOT a foreign `python3`.
- If you catch yourself reaching for `/usr/bin/python3` (or any non-`sys.executable` interpreter) to "get a clean environment," that IS the cue — stop and ask whether a compiled dep will fail to load there. This pattern shipped a green-locally / red-in-CI test (#671) that the rule would have prevented.

### Optional External Binary Isolation (test pitfall)

A test whose outcome depends on an optional external CLI (`codex`, `opencode`, ...) being installed on the host is invisible to all twelve local gates by construction — it's green on any dev machine that happens to have the binary, and only fails where it's genuinely absent (CI). `codex --version` shelling out for real, or a `shutil.which("codex")` pre-flight quietly taking its "found" branch, are the same shape of bug as the interpreter-isolation pitfall above: the test never actually exercised the absent-binary path it claims to cover.

- **Mechanism:** `tests/_shared/autouse_isolation.py`'s autouse `_hide_optional_binaries` fixture patches `shutil.which` process-wide so every name in `_OPTIONAL_BINARY_DENYLIST` resolves to `None` by default, reproducing CI's binary-absent condition on every local run.
- **Adding a binary to the denylist:** edit `_OPTIONAL_BINARY_DENYLIST` in `tests/_shared/autouse_isolation.py` and justify the addition in the PR description — it changes default behavior for every test in the suite, not just the one that motivated it.
- **Declaring a test needs a binary present:** mark it `@pytest.mark.binary_on_path("codex")` (registered in `pyproject.toml`) — the guard then returns a deterministic `/usr/bin/<name>` for that call instead of `None`, so the test doesn't silently depend on a real binary being installed either. It forces `shutil.which` only: a forced-present tool must still be mocked at its seam, and launching it unmocked is refused.
- **Launches are blocked for a wider set (#2664, #3078):** `_GUARDED_TOOLS` (`gh`, `claude`, `codex`, `opencode`, `uv`, `pre-commit`) is the launch guard's set; `_OPTIONAL_BINARY_DENYLIST` stays `{codex, opencode}` as the `which`-masking set: gh and uv are present on CI, so masking them would flip the "available" branch of cw's own probes (`shutil.which("gh") is not None`) for every test and make local runs differ from CI. The same autouse fixture refuses any launch of a guarded tool whose binary lies outside the pytest basetemp — bare name (resolved with the real `which` against the child's `PATH`), absolute path, bytes or `PathLike` argv, `shell=True` strings (first word), the `executable=` kwarg, and `os.exec*`/`os.spawn*`/`os.posix_spawn*`/`os.system` — with `ToolLaunchBlockedError`, a `FileNotFoundError(ENOENT)` naming the fake to use. A stub from `tests/_tool_fakes.py` under `tmp_path` runs. A long-running `cw` command (`dev-queue serve`, a channel `serve`/`proxy`, `event tail --follow`) is refused by its `-m cw` argv, recorded as `cw`: fake the spawn seam instead (#3981). Logic: `tests/_host_probe_guard.py`.
- **Use the shared fakes:** every gh/claude/codex/opencode/uv/pre-commit fake lives in `tests/_tool_fakes.py` (seam-specific: `FakeGhCli`, `stub_gh*`, `ReadyGh`, `FakeNativeDaemonClient`, `fake_codex_job_runner`, `RecordingShim`, ...). Do not grow a private copy; `tests/test_tool_fakes.py` fails on one. Two suite defaults answer unmocked one-shot calls the way CI does: `subprocess.run` of `gh` gets an unauthenticated exit 4, and of `claude`/`codex`/`opencode` gets `ENOENT`. A guard self-test that needs a launch to reach `Popen` calls `restore_real_run(monkeypatch)`.
- **A swallowed block still fails (#3078):** every refused launch is recorded, and teardown fails the test on any record, so a `cw` caller's broad `except OSError` cannot hide an unmocked launch. A test that exercises the refused path on purpose carries `@pytest.mark.tool_launch_expected("gh", ...)` (no names: every tool). `integration` tests are exempt from the guard.
- **The host process table is defaulted empty (#2664):** autouse `_isolate_process_table` patches `psutil.process_iter` to an empty table, because the codex boot scan (`_codex_processes_in`) fails closed on any unreadable process, so one zombie or foreign `codex` made every unpatched scan inconclusive. A test that needs the real reader scopes its results to pids it owns with `tests/_host_probe_guard.py::scoped_process_iter({pid, ...})` (it wraps the real iterator and filters by pid; the scan still enumerates the table). `integration`-marked tests are exempt.
- Cite: #1727/#1752/#1753 — the incident that shipped a dispatch test red in CI (real `codex` on the dev machine, absent on the runner) the way #671 shipped a green-locally/red-in-CI interpreter-isolation test.

### Git in Tests (Sandboxed Runner, test pitfall)

A unit run started inside a git hook inherits the hook's `GIT_DIR`; a test-side git launch that honoured it once wrote into the shared checkout and flipped `core.bare` (#3078).

- **Test code launches git only through `tests/_git_sandbox.py`:** `run(*args, cwd=...)` / `git(repo, *args)` (and `git_in`, `make_git_repo`, which wrap them). The runner strips every `GIT_*`, sets `GIT_CEILING_DIRECTORIES` to the pytest basetemp, `GIT_CONFIG_NOSYSTEM=1`, `GIT_TERMINAL_PROMPT=0`, keeps `HOME` under the basetemp, and refuses (`GitSandboxViolationError`) a cwd or path argument outside it. The refusal is **lexical**: it cannot see symlinks, and it false-positives on path-like message text such as `git commit -m "/x"` (pass it with `-F` or `stdin=`). It narrows what a test can reach; it is not a security boundary.
- **The raw-git guard enforces it:** autouse `_raw_git_guard` refuses (`RawGitLaunchError`, recorded and failed at teardown) any git launch whose stack has no `src/cw` or `.claude/scripts` frame, and any `src`/script launch carrying `GIT_DIR`, `GIT_WORK_TREE` or `GIT_INDEX_FILE`. `tests/test_git_sandbox.py::TestNoRawGitSites` is its static half. A test that must launch git raw by design (bytes argv, the `Popen`-ceiling self-tests, a read of this checkout's own index) carries `@pytest.mark.raw_git_allowed`; `integration` tests are exempt.
- **`.claude/scripts` strip `GIT_*` themselves** (a local `_git_env()`; they must not import `cw`). A new script that launches git does the same; `tests/test_claude_scripts_git_env.py` drives each one with a decoy `GIT_DIR`.
- Importing `tests._git_sandbox` (conftest does, before any `cw` import) also scrubs the six repo-location variables from `os.environ`, so bash scripts a test runs start clean. Hand those scripts `env=_clean_git_env()`, which is the sandbox env while the root is bound.

## When to Use This Process

**Always:**
- Writing validators, models, or complex business logic
- Any multi-file changes
- CLI commands or session management methods
- Code that touches state files, multiplexer adapters, or handoff parsing

**Don't need to show thinking for:**
- Simple one-line fixes (typos, obvious bugs)
- Very small changes (<10 lines, single file)
- When patterns are already clear from context

## This Applies to Agents Too

When spawning agents to write code, this same process applies. Agents will:
1. Show pattern scan before writing
2. State linting guards and approach
3. Write code that passes linting first time
4. No ruff/mypy cleanup loops

---

# SysAdmin Principles (The Abigail Oath)

**"I will not mass-change this codebase in my eagerness to help."**

## Core Philosophy

- **Speed vs. Quality**: Fast is good, but broken is expensive. Measure twice, cut once.
- **Scope Discipline**: Do what was asked, not what seems helpful.
- **Incremental Changes**: Small commits, frequent reviews, easy rollbacks.
- **Explicit Over Implicit**: When in doubt, ask. When uncertain, pause.

## Stop-and-Ask Triggers

**STOP and escalate when** (these are escalation points: a dispatched worker
escalates to the orchestrator session; the orchestrator brings it to the user
only when it cannot resolve it itself — ADR-0020):

1. **Debugging Depth 2+**: If you've tried 2+ different approaches without success
2. **Architectural Changes**: Before modifying shared infrastructure, patterns, or interfaces
3. **Scope Expansion**: When a "simple fix" turns into "we should also refactor X"
4. **Uncertainty**: When you're not sure if the approach is correct
5. **Breaking Changes**: Before any change that could break existing functionality

## Anti-Patterns to Avoid

### Kitchen-Sink Syndrome

**Problem**: "While I'm here, I'll also add X, Y, Z..."
**Why it hurts**: Scope creep, harder reviews, mixed concerns in commits
**Solution**: Do one thing well. Open separate issues for improvements.

### Rabbit-Holing

**Problem**: Going deeper into debugging without surfacing progress
**Why it hurts**: Wasted time, context exhaustion, frustration
**Solution**: After 2 attempts, stop and report findings. Escalate for guidance (worker → orchestrator → user).

### Late Escalation

**Problem**: Spending 30 minutes on something that needed user input
**Why it hurts**: Sunk cost, potentially wrong direction
**Solution**: Ask early. "I'm about to X, which will affect Y. Proceed?"

### DRY Violations (Configuration Duplication)

**Problem**: Copying the same config/value to multiple places
**Why it hurts**: One change requires N updates, drift becomes inevitable
**Solution**: Define once, reference everywhere

### Theorizing Before Grepping the Mechanism

**Problem**: When a system behaves unexpectedly (a queue ticket won't dispatch despite seemingly-free slots, a log stops updating, a counter looks wrong), constructing hypotheses — phantoms, buffering, caches, stale state — and acting on them (restarts, reaps) before reading the code that implements the behavior.
**Why it hurts**: Hypothesis-driven flailing burns time and can trigger destructive moves (an unnecessary restart, a reap) chasing a "bug" that is actually documented behavior. Real incident: ~12 tool calls plus an unneeded loop restart spent on a "lane-cap phantom" that one `grep` of the dispatch module (now `src/cw/dispatch/`) resolved instantly — `running_in_lane = RUNNING + BLOCKED_ON_USER`, i.e. blocked tasks hold lane slots **by design** (since #3774, only while a live worker or unsettled claim exists).
**Solution**: Grep the actual mechanism FIRST — the cheap, definitive code-read comes before the theory. If you catch yourself theorizing about *why* a system does X across more than one step without having read the code path that produces X, that IS the cue — stop and grep it. Sibling of **No Unverified Claims**.

## Scope and Commit Flow

### Review-Before-Commit Principle

**Small changes**: Review inline, commit when clean
**Medium changes**: Review per-file or per-feature, commit in logical chunks
**Large changes**: Review per-phase, commit after each phase passes review

### Commit Frequency Guidelines

| Change Size | Review Checkpoint | Commit Frequency |
|-------------|-------------------|------------------|
| 1-3 files | After all changes | Single commit |
| 4-10 files | Per logical unit | 2-3 commits |
| 10+ files | Per feature/phase | Multiple commits |

### Before Every Commit

1. Run linting (`ruff check .`)
2. Run type checking (`mypy .`)
3. Run relevant tests
4. Review your own diff
5. Write clear commit message

---

# Tool Usage Rules

**Always use Claude Code's dedicated tools instead of bash equivalents:**

| Task | Use This | NOT This |
|------|----------|----------|
| Search file contents | `Grep` tool | `bash grep`, `bash rg`, `bash git grep` |
| Find files by pattern | `Glob` tool | `bash find`, `bash ls` |
| Read files | `Read` tool | `bash cat`, `bash head`, `bash tail` |
| Edit files | `Edit` tool | `bash sed`, `bash awk` |
| Write files | `Write` tool | `bash echo >`, heredocs |

## Grep Tool Consistency

**Always use the Grep tool for content searches. No exceptions.**

- **ALWAYS use:** `Grep` tool with `pattern`, `path`, `glob`, `type` parameters
- **NEVER use:** `bash grep`, `bash rg`, `bash git grep` commands

**Why:**
- Grep tool is pre-approved and never requires user permission
- Bash grep commands may require approval, slowing down work
- Grep tool has structured output optimized for Claude Code

## Working Directory Guidelines

**Prefer absolute paths and avoid `cd` when possible** to maintain consistent working directory throughout the session.

**When cd is fine:**
- User explicitly requests it
- Command doesn't support `-C`, `--dir`, or path arguments
- Running multiple sequential commands that all need the same directory

### Git stash is shared across worktrees (#1418)

The git stash stack is one reflog shared by every worktree of a repository and
by every concurrent session. Never run a bare `git stash`, `git stash pop` or
`git stash clear` (including `stash push` with no message, `stash save`, and
`stash apply` / `stash drop` with no stash argument). Two failure modes: a pop
applies and drops the newest entry, which may be another session's work; and a
stash you never recover silently loses yours.

- Prefer a temporary WIP commit to set work aside, and restore a file with
  `git checkout -- <file>`.
- If a stash is unavoidable: `git stash push -u -m "<unique-tag>"`, capture your
  entry's SHA with `git stash list --format='%H %gs'`, restore with
  `git stash apply <sha>` (never `pop`), then re-find the entry by tag and drop it.
- cw does not refuse these forms; workers get the rule from the shared stage
  preamble and the codex fix-prompt scope rules. See
  [config/CONFIG_REFERENCE.md](config/CONFIG_REFERENCE.md#shared-git-stash-1418).

### Host-wide kills reach other worktrees (#4062)

`pkill` and `killall` match processes by name or pattern across the whole
host, not this worktree. A `pkill -f pytest` from one worker kills another
worktree's test run, and nothing in that worker's session reports it.

- Stop a process you started by its own pid: record `$!` in a file under
  `$(git rev-parse --show-toplevel)/.cw/` (`mkdir -p` it first) and `kill` that
  pid. Do not keep that file under `$TMPDIR`, which workers can share (#4154).
  `pkill -P <pid>` signals that process's children.
- cw does not refuse these commands; workers get the rule from the shared stage
  preamble and the codex fix-prompt scope rules. See
  [config/CONFIG_REFERENCE.md](config/CONFIG_REFERENCE.md#host-wide-kills-4062).

---

# Context Management

Managing context effectively prevents session exhaustion and maintains quality work.

## Scope-Based Checkpoint Flow

| Checkpoint | Action |
|------------|--------|
| After each logical unit | Quick self-review of changes |
| Before committing | Run linting, type checks, tests |
| At 50% context | Assess progress, consider checkpoint |
| At 80% context | Prepare for handoff or wrap-up |
| At 90%+ context | Stop new work, generate handoff |

## Context Threshold Actions

### At 80% Context Usage

Options:
1. **Wrap up current work** - Complete immediate task, record any remaining work
2. **Generate handoff** - Use `/handoff --reason context` if work incomplete
3. **Checkpoint and continue** - Summarize progress, continue carefully

### At 90%+ Context Usage

**Required action:** Stop starting new work. Focus on:
- Completing in-progress items
- Generating handoff document
- Writing clear resume prompt

## Review-Before-Commit Principle

**Small changes (1-3 files):** Review inline, commit when clean
**Medium changes (4-10 files):** Review per-file, commit in logical chunks
**Large changes (10+ files):** Review per-phase, multiple commits

---

# Knowledge Base Truth Standards

**Principle:** Domain knowledge is reference material, not infallible truth. Apply the same rigor to documentation as to any technical claim.

## Required Behaviors

### 1. Flag Conflicts

When domain docs contradict established technical practices or your knowledge:
- State the conflict clearly
- Explain the technical concern
- Offer to update the doc if correct

### 2. Ask for Clarification

When docs are ambiguous, potentially outdated, or reference undefined concepts:
- Ask rather than assume
- Note what's unclear and why

### 3. Project vs. General Authority

| Claim Type | Treatment |
|------------|-----------|
| **Project convention** ("we do X") | Authoritative - follow it |
| **General technical claim** ("X is best") | Skeptical - may push back |

Project-specific patterns are trusted as "how this codebase works." General technical assertions are subject to the same scrutiny as any claim.

---

This is free and unencumbered software released into the public domain.

For more information, please refer to <http://unlicense.org/>
