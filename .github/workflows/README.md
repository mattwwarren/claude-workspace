# GitHub Actions Workflows

| Workflow | Schedule | Runner | Purpose |
|---|---|---|---|
| `ci.yml` | Push / PR | ubuntu | Lint, type check, workflow lint (actionlint), unit tests, integration tests, diff coverage, and on PRs a merge-time CHANGELOG freeze re-check against the latest base (#3190). On Ubuntu the unit tests run as 4 parallel shards with the integration tests on shard 1, and `test (ubuntu-latest, 3.13)` combines their coverage and fails unless `test-gates` and every shard succeeded |
| `macos-weekly.yml` | Weekly, Sunday 07:23 UTC / Manual (`workflow_dispatch`) | macOS | Runs the `platform_sensitive` smoke tests listed in `tests/macos-smoke.txt`; pull requests run no macOS job (#4553) |
| `macos-weekly-report.yml` | macOS Weekly workflow_run completed, default branch only | ubuntu | Re-runs a macOS job that no hosted runner acquired (cancelled, no runner, no steps), up to 5 attempts in total (#4496, #4521). Files one tracking issue for a stall past that bound and a separate one for a failure, and comments on the open issue instead of filing a duplicate. A pass comments on the open issues; a person closes them (#4553) |
| `nightly-native.yml` | Manual (`workflow_dispatch`) | ubuntu | Full test suite (incl. integration) + native daemon smoke tests |
| `nightly-codex.yml` | Manual (`workflow_dispatch`) | ubuntu | Live `codex exec` CLI contract suite (requires `OPENAI_CI_KEY`) |
| `release.yml` | Tag push | ubuntu | Creates a GitHub Release via `softprops/action-gh-release` (fixed install-instructions body) and closes `dispatch-drift` issues on any `v*` tag push; no PyPI publish step exists — this is the manual-tag path (`release-tag.yml` is the automated release path and creates its own release directly, so this rarely fires against a fresh tag) |
| `release-tag.yml` | CI run completed on `main` / Manual (`workflow_dispatch`, `dry_run` input, default `true`) | ubuntu | Detects a `chore(release): ...` version-bump commit, runs no gates; tags only a commit whose `CI` run succeeded (#4349), creates and pushes the version tag, creates the GitHub Release (CHANGELOG-derived notes via `Extract CHANGELOG section` when available, else `--generate-notes`), and closes `dispatch-drift` issues — the real automated release path (`release.yml` reacts to any hand-pushed `v*` tag as a fallback) |
| `dispatch-guard.yml` | Push to `main` (dispatch/reconcile/spawn) | ubuntu | Opens a `dispatch-drift` issue when critical files are unreleased; closed by `release-tag.yml`'s "Close dispatch-drift issues" step on the next automated release (`release.yml` carries an idempotent copy for the manual-tag path) |
| `pr-events.yml` | PR closed / review submitted / CI workflow_run completed | ubuntu | Pushes PR lifecycle events to `cw_pr_events_server` `/pr-event` via an operator-provisioned relay (GitHub #930); no-ops if `CW_PR_EVENTS_RELAY_URL` repo variable is unset |
| `changelog-advisory.yml` | PR (`pull_request`) | ubuntu | Advisory-only `::warning::` when a PR touches `src/cw/**` without updating `CHANGELOG.md` (GitHub #1532); never fails the job, so do not mark it required |
| `changelog-gate.yml` | PR (opened / synchronize / reopened / edited / labeled / unlabeled) | ubuntu | Blocking counterpart to the advisory (GitHub #1612): fails a `feat(`/`fix(` PR that touches `src/` without updating `CHANGELOG.md`, unless the `no-changelog` label is applied; safe to mark required |

## Triggering workflows manually

```bash
# Trigger the native nightly
gh workflow run nightly-native.yml

# Trigger the codex contract nightly
gh workflow run nightly-codex.yml

# Trigger the macOS smoke tests
gh workflow run macos-weekly.yml

# Watch the run
gh run watch
```

## Debugging failures

1. Open the failed run in the Actions tab and expand the failing step.
2. For native daemon smoke failures: check the `Diagnose claude install` step first.
3. Rerun locally with `INTEGRATION_REAL_API=1 uv run pytest tests/test_native_smoke.py -v`.
