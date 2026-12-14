## Non-Goals

- I1 (#4248): the repair turn, the whole-change fence and provenance records.
- Changing the claude-native gate 2 fence or its stage docs (#4262).
- Guarding `.cw/plan.md` across codex REVIEW fix turns (#4263).
- Pinning the worktree's root `pyproject.toml` thresholds to their pre-turn value (#4262).
- Protecting other turn-writable `.cw/` artifacts, such as verdicts or deferred findings.
- Surviving a driver process killed mid-turn.
- Hardening against a `danger-full-access` sandbox or processes that outlive the turn.
- Changing `check_plan_scope_conformance.py` or its version marker.

### Critical Files for Implementation

- `src/cw/codex_impl/_run.py`
- `src/cw/stage_verification/impl_gates.py`
- `src/cw/stage_verification/impl_plan_pin.py` (new)
- `tests/test_codex_impl_resume.py`
- `tests/test_codex_impl_run.py`

## Files Modified

- src/cw/stage_verification/impl_plan_pin.py (~100 lines)
- src/cw/stage_verification/impl_gates.py (~45 lines)
- src/cw/codex_impl/_run.py (~22 lines)
