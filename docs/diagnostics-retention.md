# Executor Diagnostics Retention (#1239)

When an executor fails to produce a usable result — a codex reviewer role that
timed out / exited non-zero / returned unparseable output, or a fire-and-forget
run that died before exec — `cw` writes a
**diagnostics bundle** capturing what happened, for local post-mortem.

## Bundle location

```
~/.local/share/cw/sessions/<session_id>/diagnostics/
```

(`$XDG_DATA_HOME/cw/...` when `XDG_DATA_HOME` is set.) The path is
executor-neutral and keyed by the cw session id.

## Bundle contents (naming convention)

Each failure writes up to four files, all prefixed
`<role-slug>-<category>-<timestamp>`:

- `<role-slug>-<category>-<timestamp>.json` — the typed, **sanitized**
  `ExecutorFailure` record: classified failure category, redacted `argv`,
  secret-scrubbed and length-bounded (4000 char) stdout/stderr/
  structured-output excerpts, timing, and exit code.
- `<role-slug>-<category>-<timestamp>-schema.json` — a raw copy of the output
  schema handed to the executor (codex reviewer roles only), when present.
- `<role-slug>-<category>-<timestamp>-output.json` — a raw, **unredacted**
  copy of the executor's structured output scratch file, when present.
- `<role-slug>-<category>-<timestamp>-stream.jsonl` — the codex event stream of
  a failed turn (#4603), **sanitized** and limited to its last 1,000,000
  characters. Lines that name a secret are withheld, here and from the `.json`
  record's stdout excerpt. Written for `codex-review-session` (the one-session
  review round), `engine-turn`, `engine-aggregator` and a repo review engine's
  role turns (that role's slug). A successful turn writes none, and neither does
  a role turn on a per-role review lane.

`<role-slug>` is the reviewer role for codex (e.g. `code-quality-reviewer`), or
`opencode` for an opencode run. Bundles written by the removed aider backend
(#3995) carry `aider` as the slug; they still exist on disk and age out by the
same retention. `<category>` is the typed failure
category: `timeout`, `nonzero_exit`, `spawn_error`, `missing_output`,
`empty_output`, `invalid_json`, `schema_mismatch`, `runtime_error`, or
(reserved) `semantic_validation_failure`. `<timestamp>` is the failure's
`occurred_at` field (microsecond precision, `%Y%m%dT%H%M%S%f`), which
disambiguates repeat same-role/same-category failures within one session so
they no longer overwrite each other's bundle files.

The `-schema.json` / `-output.json` copies are the only unredacted tier and are
**state-dir-only** — never echoed to stdout or GitHub. The blocked sentinel's
`blocker.details` carries only a pointer to the bundle directory, never the raw
excerpts.

## Codex review diagnostics

Use the reviewer documents and failures in the session bundle to diagnose
access problems. Since #4393 review runs directly with the configured Codex
environment. cw no longer emits `codex-capability.json` or
`codex-review-profile.json` and ignores old `capability-cache.json` files.

## Plan Reviewer classification sidecar (#4246)

On every parsed reply, the codex Plan Reviewer station writes its role
document as `plan-reviewer-document-<timestamp>.json` (as every reviewer role
does) and, beside it, a classification sidecar
`plan-reviewer-classification-<timestamp>.json` (`%Y%m%dT%H%M%S%f`). The
Plan Soundness station writes no sidecar. A failed write logs a warning and
never blocks the station.

```json
{
  "schema_version": 1,
  "rule_list_version": 2,
  "role": "Plan Reviewer",
  "spec_source": "repo",
  "spec_sha256": "<64 hex>",
  "plan_sha256": "<64 hex>",
  "findings": [
    {"finding_index": 0, "severity": "MUST_FIX", "effective_severity": "SHOULD_FIX",
     "reason": "unknown", "check": "1", "category": "Other", "rule_id": "ARCH-2",
     "kind": "gap"}
  ]
}
```

`spec_sha256` is the sha256 of the resolved agent spec text. `plan_sha256` is
the sha256 of the exact plan text the station reviewed (not the plan-draft
fingerprint, which strips bookkeeping lines), so revision rounds can be told
apart. Each `findings` entry is one finding that passed validation, at the same
index as the document's `findings` and `plan_findings`. The sidecar holds no
prose field (`file`, `summary`, `consequence`, `suggested_fix`, `evidence`,
`rule_evidence`); `check`, `category` and `rule_id` are the model's stripped
strings (`null` when blank or not a string), unsanitized. The full text,
plan fields included, is in the sibling `-document-` file's `plan_findings`.
The sidecar never gates. With `RULE_BAR_ACTIVE` enabled in
`cw.plan_ledger._review`, the ledger gates at the effective severity on
both planning lanes (RFC 0024 P10).

## Retention

Bundles are swept on a retention window. Every `dispatch_tick` runs a best-effort
cleanup pass (outside any lock, errors swallowed) that removes any bundle whose
newest file is older than the window. The sweep itself is internally throttled
to at most once per hour (tracked via a sentinel file's mtime under
`state_dir()`), independent of the retention window, so a full
`sessions/` filesystem walk doesn't run on every tick.

- **Default:** 24 hours.
- **Configurable** via `diagnostics_retention_hours` in `orchestrator.yaml`:

  ```yaml
  diagnostics_retention_hours: 48   # keep bundles for two days
  ```
