"""Shared test infrastructure, split out of ``tests/conftest.py`` (#2668).

Each module owns one concern. Fixture-bearing modules are registered through
``pytest_plugins`` in ``tests/conftest.py``; helpers are imported explicitly
(``from tests._shared.<module> import name``). New shared helpers go in the
concern module here, never into ``tests/conftest.py``. Every module stays under
the ~1000-line ceiling (pinned by ``tests/test_shared_layer.py``).

Concern -> module:

- stage procedure ownership, launch sites and deferred REVIEW cells:
  ``stage_ownership``
- repo paths, ``src/`` walk, workflow/command prose and fence readers
  (``_REPO_ROOT``, ``_cmd``, ``_bash_fences``), the single-yaml-fence parser
  (``yaml_fence_containing``), and the whole-CHANGELOG reader
  (``changelog_text``, ``changelog_entry``): ``workflow_text``
- guard-script fences and ``cw-script-version`` marker cases
  (``run_guard_fence``, ``GUARD_MARKER_*``): ``guard_fences``
- fake ``~/.claude`` skill/command/context files (``write_skill``):
  ``claude_home_files``
- Step 2.5 gate key, claimants and gate fences (``gate_key_for``,
  ``clean_gate_env``, ``sleeper``): ``step25_gates`` (plugin)
- seeded sessions, ticket tasks, tick summaries (``_seed_sessions``,
  ``_make_daemon_session``): ``session_seeding``
- usage-report flow sessions, events, event archives and codex rollout lines
  (``flow_session``, ``requeued``, ``_archive``, ``rollout_reply``):
  ``flow_builders``
- stop-hook transcripts and hook-context files (``_write_hook_context_file``):
  ``stop_hook_context``
- codex engine round and completion check (``run_pass``, ``engine_runner``,
  ``make_checker_repo``, ``tamper_roles``, ``checker_tmpdir``, ``engine_repo``):
  ``engine_round_helpers`` (plugin)
- flock holders, fake lock clock, lock-hold records (``fake_lock_clock``,
  ``lock_hold_clock``): ``lock_helpers`` (plugin)
- review findings, constraints, debt records, diffs (``_make_finding``,
  ``_make_diff``): ``review_builders``
- the codex lane's clean-mode confirm gate drivers (``_apply``, ``_resume``,
  ``_awaiting_at``, ``confirm_repo``): ``clean_confirm_gate`` (plain helpers)
- CLI preflight config writers and Click tree walk (``walk_click_tree``):
  ``cli_preflight``
- git repos, origins, worktrees (``git_in``, ``make_git_repo``):
  ``git_repos`` (plugin)
- gate job release-file gates and the cleaning job launcher
  (``release_gate_command``, ``gate_jobs``): ``gate_job_fixtures`` (plugin)
- sample client/session/state, native-daemon fake, event capture
  (``sample_state``, ``mock_native_daemon``, ``capture_events``):
  ``daemon_fakes`` (plugin)
- dispatch, repair and inbox fixtures (``tmp_dispatch_dirs``,
  ``simple_config``): ``dispatch_fixtures`` (plugin)
- every function-scope autouse fixture (``tmp_config_dir``, ``_isolate_home``,
  ``_hide_optional_binaries``, ``_raw_git_guard``): ``autouse_isolation``
  (plugin)
- session-scope autouse guards (``_git_sandbox_root``): ``session_guards``
  (plugin)
- failing dispatch-sidecar writer for failure-path tests
  (``fail_state_writes``): ``sidecar_failures``
- CPU-time bounds for algorithmic (ReDoS/quadratic) guards
  (``run_within_cpu_budget``, ``cpu_seconds``): ``cpu_bounds``
- roster-entry builders over captured ``claude agents --json`` fixtures
  (``agent_entry``, ``waiting_agent``): ``roster_entries``
- operator-channel bridge reset (non-autouse ``operator_channel_state``) and
  ``stop_stuck_scan_thread``: ``operator_channel_fixtures`` (plugin)
- channel-proxy builders, stdio client harness, scripted and local SSE servers
  (``_make_test_config``, ``run_with_client``, ``capture_sse_url``,
  ``LocalSseServer``), live-only SSE route driver (``find_mount_app``,
  ``drive_sse_route``), real uvicorn server (``LiveAsgiServer``):
  ``channel_proxy`` (plain helpers, not fixtures)
- fake cw-operator registry client (``FakeRegistryClient``):
  ``operator_registry``
- never-created builder-default paths under the per-test ``HOME``
  (``default_path``): ``default_paths``
- anyio memory-object stream pairs closed at teardown (non-autouse
  ``memory_stream`` fixture): ``memory_streams`` (plugin)
- the ``acme`` client on GitHub or Linear and the worktree its ``cw ticket``
  commands run in (``github_client``, ``linear_client``, ``worktree``):
  ``ticket_client_fixtures`` (plugin)
- codex usage-limit turn results over the hand-authored stream fixture
  (``usage_limit_result``, ``USAGE_LIMIT_MESSAGE``): ``codex_limit_streams``
- scripted child processes for the supervisor and ``cw up`` tests
  (``ChildScript``, ``FakeChild``): ``fake_children``
- Markdown doc readers: UTF-8 file read, whitespace flattener, heading lister
  and ``##`` section extractor (``read_doc``, ``flatten``, ``headings``,
  ``section``): ``doc_text``
"""
