"""Tests for cw.session_caller: which session an MCP inbox call speaks for (#4606)."""

from __future__ import annotations

import pytest

from cw.exceptions import SessionCallerError
from cw.models import CwState, Session
from cw.session_caller import resolve_caller
from tests._shared.session_seeding import _make_daemon_session

_ID = "abc12345"
_NAME = "client-a/auto-dev/T-1"
_SHORT = "1f2e3d4c"
_HARNESS = "1f2e3d4c-5b6a-4798-8a9b-0c1d2e3f4a5b"
# Same short id as _HARNESS, a different full id.
_SAME_PREFIX = "1f2e3d4c-0000-4000-8000-000000000000"

_BOTH_LEVELS = pytest.mark.parametrize("ack", [False, True], ids=["read", "ack"])


def _row(**overrides: object) -> Session:
    fields: dict[str, object] = {
        "id": _ID,
        "name": _NAME,
        "surface_ref": _SHORT,
        "claude_session_id": _HARNESS,
    }
    fields.update(overrides)
    return _make_daemon_session(**fields)


def _resolve(
    row: Session,
    *,
    ack: bool,
    context_id: str | None = _ID,
    harness_id: str | None = _HARNESS,
) -> Session:
    return resolve_caller(
        CwState(sessions=[row]),
        context_session_id=context_id,
        harness_session_id=harness_id,
        require_recorded_id=ack,
    )


@_BOTH_LEVELS
@pytest.mark.parametrize("surface_ref", [_SHORT, "moved000", None])
def test_recorded_id_match_allows_read_and_ack(
    surface_ref: str | None, ack: bool
) -> None:
    assert _resolve(_row(surface_ref=surface_ref), ack=ack).id == _ID


@_BOTH_LEVELS
@pytest.mark.parametrize("harness_id", [None, ""])
def test_missing_harness_id_refused(harness_id: str | None, ack: bool) -> None:
    with pytest.raises(SessionCallerError) as caught:
        _resolve(_row(), ack=ack, harness_id=harness_id)
    assert caught.value.code == "no_harness_id"


@_BOTH_LEVELS
def test_recorded_id_differs_refused_even_with_surface_ref_prefix(ack: bool) -> None:
    with pytest.raises(SessionCallerError) as caught:
        _resolve(_row(claude_session_id=_SAME_PREFIX), ack=ack)
    assert caught.value.code == "session_mismatch"


def test_unrecorded_id_read_allowed_on_surface_ref_prefix() -> None:
    assert _resolve(_row(claude_session_id=None), ack=False).id == _ID


def test_unrecorded_id_ack_refused() -> None:
    with pytest.raises(SessionCallerError) as caught:
        _resolve(_row(claude_session_id=None), ack=True)
    assert caught.value.code == "identity_unconfirmed"
    assert caught.value.detail == (
        "cw has not recorded this session's Claude session id yet; the messages "
        "stay queued. Retry later."
    )


@_BOTH_LEVELS
@pytest.mark.parametrize("surface_ref", ["99999999", None])
def test_unrecorded_id_without_prefix_refused(
    surface_ref: str | None, ack: bool
) -> None:
    with pytest.raises(SessionCallerError) as caught:
        _resolve(_row(claude_session_id=None, surface_ref=surface_ref), ack=ack)
    assert caught.value.code == "session_mismatch"


@pytest.mark.parametrize("context_id", [None, ""])
def test_no_context_session_id_refused(context_id: str | None) -> None:
    with pytest.raises(SessionCallerError) as caught:
        _resolve(_row(), ack=False, context_id=context_id)
    assert caught.value.code == "no_cw_context"


def test_unknown_row_refused() -> None:
    with pytest.raises(SessionCallerError) as caught:
        _resolve(_row(id="other000"), ack=False)
    assert caught.value.code == "unknown_session"


def test_name_is_not_accepted_as_context_id() -> None:
    with pytest.raises(SessionCallerError) as caught:
        _resolve(_row(), ack=False, context_id=_NAME)
    assert caught.value.code == "unknown_session"


def test_error_text_carries_code_and_detail() -> None:
    error = SessionCallerError("some_code", "some detail")
    assert str(error) == "some_code: some detail"
