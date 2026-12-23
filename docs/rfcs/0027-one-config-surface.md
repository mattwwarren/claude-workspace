# RFC 0027 — One config surface: layers, presets, one directory

## Summary

cw reads its configuration from several files and merges them in several places, each with its own rules. This RFC gives it one model: six layers (built-in, host defaults, preset, client, lane, runtime override), one resolver that every reader calls, and one command, `cw config show --effective`, that shows the resolved value of every key with the layer and file that supplied it. A client can reference a named preset instead of repeating a block, and `cw init` can register a client from a preset or from a copy of another client.

Host defaults move beside `clients.yaml` so cw has one configuration directory that honors XDG. The old location is read as a fallback and a `cw config migrate` command moves it; nothing moves or deletes automatically. The repository-committed layer stays what it is: guidance for any agent working in the repository. cw policy (lanes, caps, pipeline, review, gates) stays machine-local.

## Motivation

Configuration is spread across `clients.yaml` (client registry, lanes, pipeline, review), `orchestrator.yaml` (host defaults, in a directory hardcoded to the home directory), `concurrency_overrides.json` (runtime overrides), per repository `.claude/project-config.yaml`, `.mcp.json` and `.claude/settings.json` (written by `cw init`), and the `cw-context.json` stamped at spawn. There is no way to see the resolved result.

The layers disagree. A client with no declared lanes is capped at the client ceiling by dispatch (`src/cw/dispatch/tick.py:395`) and by `cw dev-queue status` (`src/cw/cli/dev_queue/status.py:124`, which copies the rule), but `cw lane ls` reads `effective_lanes` with no rule (`src/cw/cli/config_cmds.py:495`) and prints `max_parallel 1` for a client that runs at the ceiling (#4453). Two writers set one number: `cw config concurrency set ceiling=N` writes the runtime override and `cw lane set max_parallel=N` writes the lane.

Onboarding is thin and validation is late. `cw init` writes the client and onboarding files (`src/cw/cli/maintenance.py:548`) and never runs the project-config check, which exists only in `cw doctor` (`src/cw/doctor/config_checks.py:147`, called once from `src/cw/doctor/core.py:384`). A project whose tracker key is the legacy one fails there and nowhere earlier. Near-identical clients are registered by hand, repeating the same lanes, pipeline and review blocks in each entry.

## Design

The resolver is the existing `load_effective_config` / `load_effective_clients` seam (`src/cw/config.py:781`, `:812`), extended so it owns every merge rule, including the ceiling-to-lane-cap rule that is duplicated today. Dispatch, `cw lane ls`, `cw dev-queue status` and the spawn-time context stamp (`src/cw/spawn.py:407`) call it. Writers keep a raw declared view, so editing a value never flattens an inherited one.

Layers, lowest to highest: built-in defaults, host defaults (`orchestrator.yaml`), preset, client, lane, runtime override (`concurrency_overrides.json`). Environment variables that already override a key are reported by the effective view as `env:NAME`. Per-key merge semantics that exist today are unchanged: the four-level model precedence, and wholesale replacement for `pipeline.stages` and `worker_profile`.

### Epic I — One resolver and the effective view

One function resolves a client's configuration, with the layer of every key. Every reader that computes a cap calls it, the duplicated rule is deleted, and `cw config show --effective` renders its output. #4453 closes by construction.

### Epic II — Presets

A `presets:` block in `clients.yaml` holds named bundles of client settings, and a client names one with `preset: <name>`. Resolution is one level, so a preset cannot name a preset. Dicts merge, lists replace wholesale and `null` inherits. Identity and location fields are never inherited. Writers are copy-on-write, and a separate command edits a preset after previewing every client it affects. `cw init --preset` is a live reference and `cw init --like` is a one-shot copy.

### Epic III — One config directory and one onboarding path

Host defaults live in `<config dir>/orchestrator.yaml`, with a fallback read of the legacy file, a migrate command and a doctor warning. `cw init` runs the same config validators as `cw doctor`.

## Phasing

Each phase ships alone.

- Phase 1, resolver and effective view: A1, then A2. C3 rides alongside in sprint 1.
- Phase 2, presets: B1 (after A1), then B2 and B3.
- Phase 3, host-file move: C1, then C2. Independent of phases 1 and 2.
- Phase 4, documentation: S1 rewrites `config/CONFIG_REFERENCE.md` around the layer model after A2, B2, B3 and C2.

## Resolved decisions

- **D-1 — Scope is one directory, layers and presets, effective view first.** The effective view and resolver ship before presets, so each later phase is measured against a view that already works.

- **D-2 — The repository layer stays guidance, cw policy stays machine-local.** `CLAUDE.md` and `.claude/project-config.yaml` remain general guidance that any agent benefits from. Lanes, caps, pipeline, review and gate settings stay in the machine-local files. Reason: a policy key a dispatched worker can edit in its own worktree is a way to loosen its own limits.

- **D-3 — Presets are a `presets:` block plus a `preset: <name>` field.** One level only. Identity and location fields (`name`, `workspace_path`, `repo_path`, `branch`, `default_branch`, `worktree_base`) are never inherited and are refused inside a preset. Dicts merge key by key, lists replace wholesale and `null` on a client inherits. An unknown preset name is a load error. YAML anchors and merge keys were considered and rejected: an edit made through a merged-in key mutates the shared anchor and so changes every client that merges it.

- **D-4 — Host defaults move to `<config dir>/orchestrator.yaml`.** The loader falls back to `~/.claude-workspace/orchestrator.yaml`, `cw doctor` warns while the legacy file exists, and `cw config migrate` copies it and leaves the original as `.bak`. Nothing moves or deletes automatically. Two files stay (clients and host defaults), so a typo breaks only its own file.

- **D-5 — One resolver owns every merge rule.** It extends `load_effective_config` and `load_effective_clients` and owns the ceiling-to-lane-cap rule. Dispatch, `cw lane ls`, `cw dev-queue status` and the context stamp call it, and the duplicate rule is deleted. Writers keep the raw declared view.

- **D-6 — The effective view is `cw config show --effective -c <client> [--lane L] [--json]`.** It shows each key's value, source layer and source file, and `env:NAME` where a variable overrides the key. It reads only.

- **D-7 — Writers are copy-on-write; presets have their own editor.** `cw lane set`, `add` and `rm` on an inherited lane write the override onto the client. `cw config preset set <name> KEY=VAL` previews the referencing clients and the effective diff, refuses inside a dispatch worker and refuses the keys that ADR-0020 reserves for a human.

- **D-8 — `cw init --preset` is a live reference; `cw init --like` is a one-shot copy.** `--preset` writes `preset: <name>` and nothing else inherited. `--like` copies the source client's non-identity declared keys as explicit values and leaves no link.

- **D-9 — `cw init` runs `cw doctor`'s config validators.** It reports what doctor would report, through the same function.

- **D-10 — The name is `preset`.** `profile` collides with `worker_profile` and `template` with the `*-template` clients in use.

- **D-11 — Downgrade is unsupported and there are no compatibility shims.** cw owns every consumer of these files, so the readers and writers change together.

## Tickets

### A1 — Single client-config resolver

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Four places derive a client's effective concurrency from the ceiling and the lanes and they disagree: dispatch replaces a lane-less client's default lane cap with the client ceiling (`src/cw/dispatch/tick.py:395`), `cw dev-queue status` repeats that rule in `_lane_caps_for_client` (`src/cw/cli/dev_queue/status.py:124`), `cw lane ls` applies none (`src/cw/cli/config_cmds.py:495`) and so prints `max_parallel 1` for a client dispatch runs at its ceiling (#4453), and the ceiling lookup itself is repeated at `src/cw/dispatch/tick.py:274`, `src/cw/board.py:565` and `src/cw/dispatch/gating/usage_limit.py:60`. This ticket moves the rule into one resolver that extends `load_effective_clients`, and every reader that computes a cap calls it.
- **Scope:** D-5, D-11
- **Acceptance:**
  - One function in `src/cw/config.py` returns a client's resolved view, including each lane's effective `max_parallel` (the client ceiling for a client with no declared lanes, the declared lane value otherwise, after any runtime override), and is the only place the ceiling-to-lane-cap rule is written.
  - `dispatch/tick.py` (both sites), `cli/dev_queue/status.py` (`_lane_caps_for_client`), `cw lane ls` in text and `--json`, `board.py` and `dispatch/gating/usage_limit.py` take their caps from it, and the inline override in `tick.py` and the copied rule in `status.py` are deleted.
  - The resolved view records, for every key, the layer it came from (built-in, host, client, lane or override) so A2 renders provenance without a second pass.
  - A contract test builds a client with no lanes and a client with declared lanes, each with and without a runtime ceiling override, and asserts that dispatch, `cw lane ls` and `cw dev-queue status` report the same cap per lane; it fails if the rule is reintroduced in one reader only.
  - `cw lane set|add|rm`, `cw config concurrency` and `cw init` still read the raw declared view, and a client with no lanes gains no `lanes:` entry in `clients.yaml` after any of them.
  - The spawn-time `cw-context.json` stamp (`src/cw/spawn.py:407`) reads the client fields it records through the resolver, and the stamped values are unchanged for every existing example configuration.
  - Dispatch behavior is unchanged for every client; the only visible change is the corrected `cw lane ls` figure.
  - All repo quality gates pass with coverage floors unchanged.

### A2 — `cw config show --effective`

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** A1
- **Context:** `cw config show` prints the declared configuration (`src/cw/cli/config_cmds.py:125`), so an operator cannot see which layer set a value, or that a runtime override or an environment variable replaced it. This ticket adds the effective view over A1's resolver.
- **Scope:** D-6
- **Acceptance:**
  - `cw config show --effective -c <client>` prints every resolved key of the client with its value, its source layer and the file (or `concurrency_overrides.json`, or `env:NAME`) that supplied it.
  - `--lane <name>` narrows the output to one lane and its resolved cap, and `--json` emits the same data under a schema registered with `cw schema`.
  - A client with no declared lanes shows its synthetic default lane with the client ceiling as the cap and the ceiling as its source, matching what dispatch uses.
  - The view only reads: it takes no lock, writes no file, and does not create a default `orchestrator.yaml` when none exists.
  - `cw config show` without `--effective` is unchanged, and the new flag has help text.
  - All repo quality gates pass with coverage floors unchanged.

### C3 — `cw init` runs doctor's config validators

- **Epic:** III
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** A repository whose `.claude/project-config.yaml` has no recognized `tracking.primary.system`, including one still on the legacy tracker key, fails only in `cw doctor` (`src/cw/doctor/config_checks.py:147`, called from `src/cw/doctor/core.py:384`); `cw init` (`src/cw/cli/maintenance.py:548`) registers the client and writes onboarding files without running it. This ticket runs the same check at the end of `cw init` and of `cw init --onboard-only`.
- **Scope:** D-9
- **Acceptance:**
  - After `cw init` and `cw init --onboard-only`, the client's project-config check runs through the function `cw doctor` calls, with no second copy of the rule, and its failures and warnings print before the next-steps block.
  - The check reads and never writes, so it also runs under `--no-onboarding`.
  - `cw init` reports a failing check without undoing the registration or changing the exit status; the operator fixes the file and re-runs `cw init <name> --onboard-only`.
  - A test initializes a client whose project config uses the legacy tracker key and asserts the printed message names `tracking.primary.system`; a second test covers a valid config printing nothing extra.
  - All repo quality gates pass with coverage floors unchanged.

### C1 — New host-file location with fallback read

- **Epic:** III
- **Wave:** 0
- **Sprint:** 2
- **Depends on:** none
- **Context:** Host defaults live in a directory hardcoded to the home directory (`src/cw/config.py:166`, reached through `orchestrator_config_file()` at `:259`) while `clients.yaml` honors XDG (`src/cw/config.py:145`), and `load_orchestrator_config` writes a default file when none exists (`src/cw/config.py:737`). This ticket makes `<config dir>/orchestrator.yaml` the primary location and reads the legacy file when the primary is absent.
- **Scope:** D-4, D-11
- **Acceptance:**
  - `orchestrator_config_file()` resolves to `config_dir()/orchestrator.yaml`, honoring `XDG_CONFIG_HOME`; when that file is absent and `~/.claude-workspace/orchestrator.yaml` exists the loader reads the legacy file and does not create a default beside it.
  - When neither file exists the default is written at the primary location, and when both exist the primary wins.
  - Every reference to `ORCHESTRATOR_CONFIG_DIR` and `ORCHESTRATOR_CONFIG_FILE` under `src/` goes through one accessor, and the PR description records the grep count before and after.
  - `tests/_shared/autouse_isolation.py` redirects the new accessor so no unit test reads or writes the real host file.
  - A test per case (primary only, legacy only, both, neither) asserts which file is read and that the legacy file is never modified.
  - All repo quality gates pass with coverage floors unchanged.

### C2 — `cw config migrate` and the doctor warning

- **Epic:** III
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** C1
- **Context:** After C1 the legacy host file is read as a fallback forever unless an operator moves it. This ticket adds the one command that moves it and a doctor warning that points at the command.
- **Scope:** D-4
- **Acceptance:**
  - `cw config migrate` copies the legacy file to the primary location, re-reads and validates the copy, and only then renames the legacy file to `orchestrator.yaml.bak`; it prints both paths and is a no-op with exit 0 when there is nothing to migrate.
  - `--dry-run` prints the plan and writes nothing.
  - When the primary exists and differs from the legacy file it refuses, names both paths and never overwrites either.
  - It refuses inside a dispatch worker, the way `cw lane set` does, and no other command moves or deletes either file.
  - `cw doctor` warns while the legacy file exists and names `cw config migrate`, with a distinct message when both files exist.
  - All repo quality gates pass with coverage floors unchanged.

### B1 — Preset schema and load-time resolution

- **Epic:** II
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** A1
- **Context:** Near-identical clients repeat the same lanes, pipeline and review blocks in `clients.yaml` (`ClientConfig`, `src/cw/models/client.py:594`). This ticket adds a `presets:` mapping and a `preset: <name>` field and resolves them in A1's resolver as the layer between host defaults and the client.
- **Scope:** D-3, D-5, D-10
- **Acceptance:**
  - `clients.yaml` accepts a top-level `presets:` mapping and a `preset: <name>` field on a client; a preset may hold any `ClientConfig` field except `name`, `workspace_path`, `repo_path`, `branch`, `default_branch` and `worktree_base`, and a preset holding one fails to load with an error naming the key.
  - Resolution is one level and a preset cannot name a preset; dicts merge key by key, lists replace wholesale, `null` on a client inherits, and `pipeline.stages` and `worker_profile` keep the wholesale replacement they have between client and lane today.
  - An unknown preset name is a load error naming the client and the preset.
  - The resolved view reports `preset:<name>` as the source of every inherited key, so A2 shows it.
  - Every call site of `load_clients()` is classified as declared-view (writers) or resolved-view (readers) and moved to a loader that says which; the PR description records the grep counts of `load_clients(` and `load_effective_clients(` and the classification.
  - `cw doctor` reports a client whose `preset:` names no preset and a preset that no client references.
  - The PR description records which client keys the spawn-time stamp (`src/cw/spawn.py:407`) captures and which a running worker reads live, since a preset edit reaches only the latter.
  - A `clients.yaml` with no `presets:` and no `preset:` field resolves identically to before, checked against every example under `config/`.
  - All repo quality gates pass with coverage floors unchanged.

### B2 — Copy-on-write writers and `cw config preset set`

- **Epic:** II
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** B1
- **Context:** `cw lane set`, `add` and `rm` write the client's own YAML entry (`src/cw/cli/lane_set.py:210`, `src/cw/cli/config_cmds.py:565`, `:646`); once lanes can come from a preset they would edit the wrong layer or fail. This ticket makes them copy-on-write and adds the one command that edits a preset.
- **Scope:** D-7
- **Acceptance:**
  - On a client whose lanes come from a preset, `cw lane set|add|rm` writes the full override onto the client and never onto the preset, and prints which layer it wrote; a test with two clients sharing one preset proves the second is unchanged.
  - `cw config preset set <name> KEY=VAL` edits the preset in place, prints every client that references it with the effective before and after of each key that changes, and applies only after confirmation or `--yes`.
  - It refuses inside a dispatch worker and refuses the keys ADR-0020 reserves for a human through the same refusal `cw lane set` uses (`src/cw/cli/lane_set.py:69`), not a copy of it.
  - `cw config concurrency set ceiling=N -c <client>` is unchanged and still writes `concurrency_overrides.json`.
  - Writes preserve comments and key order through the existing ruamel round trip (`src/cw/config.py:951`).
  - All repo quality gates pass with coverage floors unchanged.

### B3 — `cw init --preset` and `--like`

- **Epic:** II
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** B1
- **Context:** `cw init` registers a client with only a name, path and branch (`src/cw/cli/maintenance.py:548`, `init_client` at `src/cw/config.py:951`), so every near-identical client is then edited by hand. This ticket lets it start from a preset or from a copy of an existing client.
- **Scope:** D-8
- **Acceptance:**
  - `cw init <name> --path P --preset <preset>` writes `preset: <preset>` on the new client and no copied keys, and an unknown preset is refused before anything is written.
  - `cw init <name> --path P --like <client>` copies the source client's non-identity declared keys onto the new client as explicit values, including the source's own `preset:` field if it has one, and leaves no other link between the two.
  - `--preset` and `--like` are mutually exclusive, and either with `--onboard-only` is an error because the client already exists.
  - Identity and location fields (`name`, `workspace_path`, `repo_path`, `branch`, `default_branch`, `worktree_base`) are never copied; a test asserts the new client's paths and branch come from `--path` and `--branch`.
  - All repo quality gates pass with coverage floors unchanged.

### S1 — Rewrite the configuration reference around the layer model

- **Epic:** none
- **Wave:** 3
- **Sprint:** 3
- **Depends on:** A2, B2, B3, C2
- **Context:** `config/CONFIG_REFERENCE.md` describes the client file location (`:29`), several separate precedence chains (`:1027` and the three-tier gate sections) and the orchestrator file under its old path (`:2205`). Once the layers exist it should describe one model.
- **Scope:** D-1, D-2, D-5
- **Acceptance:**
  - `config/CONFIG_REFERENCE.md` opens with the layer model (built-in, host defaults, preset, client, lane, runtime override), the file each layer lives in, the commands that read and write each, and `cw config show --effective` as the way to see the result.
  - The existing precedence sections say where they sit in the one layer order without changing their rules.
  - The location section and the orchestrator section name `<config dir>/orchestrator.yaml` as primary, the legacy path as a fallback, and `cw config migrate`.
  - The reference states D-2: the repository-committed layer is guidance for any agent, and lanes, caps, pipeline, review and gates are machine-local.
  - Every file that mentions `.claude-workspace` (20 at the authored commit, 2 under `src/` and 6 under `tests/`) is checked, and each mention of the host file is updated or recorded as intentionally legacy.
  - The change is documentation only and all repo quality gates pass with coverage floors unchanged.

## References

- `src/cw/config.py:145` — `CONFIG_DIR` and `CLIENTS_FILE`, XDG-aware; `:166` `ORCHESTRATOR_CONFIG_DIR`, hardcoded to the home directory; `:215` `config_dir()`, `:259` `orchestrator_config_file()`.
- `src/cw/config.py:620` — `load_clients`, the declared view; 45 call sites of `load_clients(` and 23 of `load_effective_clients(` at the authored commit (a floor, since string-keyed lookups do not show).
- `src/cw/config.py:737` — `load_orchestrator_config`, which writes a default file when none exists.
- `src/cw/config.py:762` — `_load_concurrency_overrides`; `:773` `_save_concurrency_overrides`.
- `src/cw/config.py:781` — `load_effective_config`, host defaults merged with ceiling overrides; `:812` `load_effective_clients`, client file merged with lane `paused` overrides only; `:852` `get_effective_client`.
- `src/cw/config.py:951` — `init_client`, the ruamel round-trip writer.
- `src/cw/models/client.py:594` — `ClientConfig`; `:747` `effective_lanes` synthesizes a default lane when none are declared.
- `src/cw/models/orchestrator_config/lane.py:50` — `LaneConfig`; `orchestrator.py:31` — `OrchestratorConfig`; `concurrency.py:93` — `ConcurrencyOverrides`.
- `src/cw/dispatch/tick.py:274` — client ceiling lookup; `:395` the lane-less override that caps the synthetic default lane at the ceiling.
- `src/cw/board.py:565` and `src/cw/dispatch/gating/usage_limit.py:60` — two more ceiling lookups.
- `src/cw/cli/dev_queue/status.py:124` — `_lane_caps_for_client`, the copied rule.
- `src/cw/cli/config_cmds.py:125` — `cw config show`; `:495` `cw lane ls`; `:565` `lane add`; `:646` `lane rm`; `:340` `cw config concurrency set`, which writes the runtime override.
- `src/cw/cli/lane_set.py:52` — settable lane keys; `:55` the human-only gate keys; `:69` the refusal message; `:210` `cw lane set`.
- `src/cw/cli/maintenance.py:548` — `cw init`.
- `src/cw/doctor/config_checks.py:147` — the project-config tracker check; `src/cw/doctor/core.py:384` its only caller.
- `src/cw/spawn.py:407` — `_write_hook_context`, which writes the `cw-context.json` stamp at spawn.
- `docs/adr/0020-the-operator-is-the-orchestrator-session.md` — human-held gates that no CLI writer may set.
- `config/CONFIG_REFERENCE.md:29` — client file location; `:1027` four-level model precedence; `:2205` orchestrator file.
- `docs/rfcs/0025-one-review-engine-skill.md` — house style for this RFC.

## Handoff Brief

**Authored:** 2026-12-21 at 7f4f780b
**Exit:** 1 sprint block

### Decisions

- **D-1 to D-11** live in `## Resolved decisions`, which is the single source. All are operator-settled.

### Rejected approaches

- **A single configuration file for everything.** One typo would break dispatch and the client registry together; two files keep a typo inside its own file (D-4).
- **A repository-committed cw policy layer.** A dispatched worker can edit files in its own worktree, so a policy key there lets a worker loosen its own limits (D-2).
- **YAML anchors and merge keys for sharing.** A simulated ruamel round trip kept the anchors, but an edit made through a merged-in key mutates the shared anchor and so every client that merges it (D-3).
- **Multi-level or chained presets.** One level covers the observed duplication and keeps the effective view readable (D-3).
- **Naming it `profile` or `template`.** Both collide with existing names (D-10).
- **Moving the host file automatically, or deleting the old one.** The operator runs `cw config migrate`; nothing else touches either file (D-4).
- **Compatibility shims for a downgrade.** cw owns every reader and writer of these files (D-11).

### Evidence

- See `## References`; every line there was read at 7f4f780b.
- `cw lane ls` reads `get_effective_client(...).effective_lanes` and applies no ceiling rule (`src/cw/cli/config_cmds.py:495`), while dispatch applies one at `src/cw/dispatch/tick.py:395`; the status helper's docstring says it mirrors dispatch (`src/cw/cli/dev_queue/status.py:124`).
- `cw init` never calls the project-config check; its only caller is the doctor (`src/cw/doctor/core.py:384`).
- `load_orchestrator_config` creates a default file when none exists (`src/cw/config.py:737`), which C1 must not do beside an existing legacy file.
- Not established: which `ClientConfig` keys are captured by the spawn-time stamp and which a running worker reads live (B1 records it), and how many of the 45 `load_clients(` call sites are writers (B1 classifies them).

### Do not re-adjudicate

- **Cut from scope:** the cockpit app's own configuration files, which are a separate app; per-lane presets; a presets file separate from `clients.yaml`.
- **Deferred:** an audit of the roughly 50 `CW_*` environment names → resolved by A2's author at ticket hardening, who needs only the keys that already override a client or host value. Typing `.claude/project-config.yaml`, which carries cw policy keys (`quality_gates.timeouts` and `.autofix`) a worker could edit → decision debt, not filed by this RFC; the operator decides how it is paid down.
- **Exit choice:** 1 sprint block, because the work has three epics and a documentation close-out across four phases that each ship alone.

### Orchestrator brief

- **Drives:** `sprint-buildout` on this RFC. Dispatch A1, C3 and C1 first (all wave 0, no dependencies), then A2, B1 and C2, then B2 and B3, then S1.
- **Gates:** the standing human gates are unchanged (ADR-0020). B2 touches the writer refusals, so its review checks that no human-only key became settable.
- **Terminal state:** all nine tickets shipped, #4453 closed by A1, and `cw config show --effective` answering for any client.

## Issues

Issues: [milestone 32](https://github.com/mattwwarren/claude-workspace/milestone/32) (v2.1.0, scheduled after v2.0.0), epics #4472 (I), #4473 (II) and #4474 (III), tickets #4475 (A1), #4476 (A2), #4477 (C3), #4478 (C1), #4479 (C2), #4480 (B1), #4481 (B2), #4482 (B3) and #4483 (S1).
