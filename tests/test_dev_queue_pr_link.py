"""Tests for :mod:`cw.dev_queue.pr_link`: the posted PR link on the row (#4604)."""

from __future__ import annotations

import pytest

from cw.dev_queue.pr_link import record_pr_link_posted
from cw.dev_queue.storage import load_dev_queue
from cw.exceptions import CwError
from cw.models import TicketTask
from tests._cli_review_helpers import _seed_review_row

_TICKET = "4604"
_CLIENT = "acme"
_PR = "https://github.com/owner/repo/pull/9"


def _recorded() -> str | None:
    (row,) = [t for t in load_dev_queue().tasks if t.ticket_id == _TICKET]
    return row.pr_link_posted_url


def test_a_row_records_no_link_until_one_is_posted() -> None:
    _seed_review_row(_TICKET, _CLIENT)
    assert _recorded() is None


def test_the_posted_link_lands_on_the_row_and_survives_a_reload() -> None:
    _seed_review_row(_TICKET, _CLIENT)
    record_pr_link_posted(_TICKET, _CLIENT, _PR)
    assert _recorded() == _PR


def test_a_later_link_replaces_the_earlier_one() -> None:
    _seed_review_row(_TICKET, _CLIENT)
    record_pr_link_posted(_TICKET, _CLIENT, _PR)
    record_pr_link_posted(_TICKET, _CLIENT, f"{_PR}0")
    assert _recorded() == f"{_PR}0"


def test_a_row_saved_without_the_field_loads_as_unposted() -> None:
    raw = TicketTask(ticket_id=_TICKET, client=_CLIENT).model_dump(mode="json")
    del raw["pr_link_posted_url"]
    assert TicketTask.model_validate(raw).pr_link_posted_url is None


def test_a_missing_row_raises() -> None:
    with pytest.raises(CwError):
        record_pr_link_posted(_TICKET, _CLIENT, _PR)
