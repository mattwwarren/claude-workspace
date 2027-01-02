# Contributing to cw

This page takes you from a checkout to a pull request.

## Set up a checkout

You need git and [uv](https://docs.astral.sh/uv/). Clone the repository and enter it; the
clone commands are in [Installing cw](docs/INSTALL.md#for-development). Then install the
dependencies and the commit hook:

```bash
uv sync --locked --dev --extra mcp
uv run pre-commit install --hook-type pre-commit
```

The hook runs the linters and the type checker when you commit. It does not run the tests.

## Run the gates and tests

Run these before you push:

```bash
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/
uv run mypy --strict src/
uv run --extra mcp pytest tests/ -n logical -m 'not integration'
```

CI enforces more than these four. The full numbered list, with the coverage floors, is in
[Quality Gates](CLAUDE.md#quality-gates). Coding standards are in
[Python patterns](PYTHON-PATTERNS.md).

## Open a pull request

1. Create a branch from `main`.
2. Commit in small steps, with conventional-commit titles such as `fix(doctor): ...` or
   `docs: ...`.
3. If the pull request title starts with `feat(` or `fix(` and the change touches `src/`,
   add an entry under `[Unreleased]` in [CHANGELOG.md](CHANGELOG.md). If the change needs
   no entry, the `no-changelog` label skips the check.
4. Push the branch and open a pull request against `main`.

CI runs the gates on the pull request. Merging is a person's decision.

## Files written for agents

`CLAUDE.md`, [AGENTS.md](AGENTS.md), `.claude/skills/`, `.claude/commands/` and
`.claude/agents/` hold instructions for coding agents. You do not need them to contribute,
apart from the gate list linked above. The docs index lists them under
[Agent-facing contracts](docs/README.md#agent-facing-contracts).

### Changing a stage

Follow [ADR-0030](docs/adr/0030-one-skill-per-stage.md). Each stage has one
procedure. Put reviewer selection in the shared REVIEW skill and model or
output-file arguments in the harness builder. Test what the launch actually
delivers, including prompt input and any role files.

During migration, keep tagging rules in existing command docs as described
in [the headless contract](docs/headless-contract.md#45-contract-element-manifest-rfc-0018-s1).
Codex still renders tagged blocks for PLAN, IMPL and FINALIZE. Keep current
exceptions bounded. When a skill takes over, remove the duplicate with its
last caller and retire its entry in the [test inventory](tests/fixtures/stage_workflow_exceptions.json).

If you run a queue of tickets with cw, start at [Run a queue](docs/README.md#run-a-queue).
