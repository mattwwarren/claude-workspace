"""The posted PR link on the cw dev-queue row (GitHub #4604, RFC 0028 P4).

The codex FINALIZE session posts the pull request's link on the ticket itself and
reports the comment id. cw then records the PR's URL here, on
:attr:`TicketTask.pr_link_posted_url` of the row ``_find_ticket`` selects, so a
rerun on the same PR does not ask for a second comment.

Modelled on :mod:`cw.dev_queue.review_debt_records`: take the dev-queue lock, load,
find the row, mutate, save. It never spawns a process or takes ``sessions_lock``.
"""

from __future__ import annotations

from cw.dev_queue.crud import _find_ticket
from cw.dev_queue.storage import _lock, load_dev_queue, save_dev_queue


def record_pr_link_posted(ticket_id: str, client_name: str, pr_url: str) -> None:
    """Record on *ticket_id*'s row that the link to *pr_url* is on the ticket.

    Raises:
        CwError: if no row exists for ``(ticket_id, client_name)``.
        OSError: if the store could not be read or written.
        ValueError: if the stored queue is corrupt.
    """
    with _lock():
        store = load_dev_queue()
        _find_ticket(store, ticket_id, client_name).pr_link_posted_url = pr_url
        save_dev_queue(store)
