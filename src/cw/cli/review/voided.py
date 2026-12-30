"""``cw review check-voided`` — apply the row's settled findings (#1814, #4654).

``cw review check-voided <path>`` runs between consolidate and adjudicate on the
Claude lane: a finding the operator already settled on the ticket's dev-queue
row (``cw review settle``, ``cw review converge operator-settle``) is stamped
rejected, and the command prints one ``reject`` adjudication per stamped
finding. Nothing is read from a ticket comment: a comment settles nothing.

It is the same suppression the codex lane applies, through the same provenance,
claim-tier and drift gates (:mod:`cw.cli.review._row_suppression`).

Split out of :mod:`cw.cli.review.commands` (#2319). The request/response
envelopes (``_CheckVoidedInput`` / ``_CheckVoidedOutput``) stay there, because
they annotate ``ReviewVerdict`` at runtime for pydantic under that module's
existing ``TC001`` per-file entry.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import click

from cw.cli._base import handle_errors
from cw.cli._hook_io import context_identity
from cw.cli.review._group import _parse_payload_or_exit, review
from cw.cli.review._row_suppression import row_suppressed_verdict
from cw.cli.review.commands import _CheckVoidedInput, _CheckVoidedOutput
from cw.exceptions import ClaimTierArmingError, CwError
from cw.review_adjudication import Adjudication

if TYPE_CHECKING:
    from cw.review_findings import AcceptedFinding, ReviewVerdict

_REJECTED = "rejected"
_NOT_APPLIED = (
    "warning: no settled finding was applied: {reason}. The verdict is "
    "unchanged, so every finding still blocks."
)
_NO_CLIENT = "no client (pass -c, or run inside a cw session)"


def _reject_entry(accepted: AcceptedFinding) -> Adjudication:
    """The ``reject`` entry a suppressed finding contributes to ``ADJUDICATIONS``."""
    finding = accepted.finding
    return Adjudication(
        severity=finding.severity,
        file=finding.file,
        line_start=finding.line_start,
        line_end=finding.line_end,
        evidence=finding.evidence,
        summary=finding.summary,
        fingerprint=finding.fingerprint,
        outcome="reject",
        rationale=accepted.disposition_detail,
    )


def _new_rejects(before: ReviewVerdict, after: ReviewVerdict) -> list[Adjudication]:
    """One entry per finding *after* stamped rejected that *before* had not."""
    return [
        _reject_entry(stamped)
        for original, stamped in zip(before.accepted, after.accepted, strict=True)
        if stamped.disposition == _REJECTED and original.disposition != _REJECTED
    ]


def _suppress(
    verdict: ReviewVerdict, ticket_id: str, client: str | None
) -> ReviewVerdict:
    """*verdict* with the row's dispositions applied, or unchanged with a warning."""
    if client is None:
        click.echo(_NOT_APPLIED.format(reason=_NO_CLIENT), err=True)
        return verdict
    try:
        return row_suppressed_verdict(
            verdict,
            ticket_id=ticket_id,
            client=client,
            worktree=Path.cwd(),
            emit_events=True,
        )
    except ClaimTierArmingError:
        raise
    except (CwError, OSError, ValueError) as exc:
        reason = str(exc).rstrip(".") or exc.__class__.__name__
        click.echo(_NOT_APPLIED.format(reason=reason), err=True)
        return verdict


@review.command(name="check-voided")
@click.argument("path")
@click.option(
    "--client",
    "-c",
    default=None,
    type=str,
    help=(
        "Client that owns the ticket's dev-queue row. Defaults to the client in "
        ".claude/cw-context.json."
    ),
)
@handle_errors
def review_check_voided(path: str, client: str | None) -> None:
    """Suppress findings an operator already settled on the row (#1814, #4654).

    PATH is a file path or '-' for stdin. Payload: {"verdict": <the
    ReviewVerdict from `cw review consolidate`>, "ticket_id": "<id>"}.

    Reads the finding dispositions on the ticket's dev-queue row, which
    `cw review settle` and `cw review converge operator-settle` write. A ticket
    comment settles nothing. The claim-match tier and the drift check resolve
    from the row's lane exactly as on the codex lane, and the drift check
    compares against the current directory's checkout.

    Each suppression stamps `disposition="rejected"`, drops the finding from
    `must_fix`/`blocking`, and emits one
    `review.finding_disposition_suppressed` event correlated to `ticket_id`. A
    record whose code moved since is reported in `verdict.stale_dispositions`
    and not applied. A repo review engine's `coverage.*` or `acceptance.*`
    finding is never suppressed.

    When no client resolves, the ticket has no row, or the config or the store
    cannot be read, the verdict is printed unchanged with no adjudications, a
    warning on stderr names the cause, and the exit code is 0: every finding
    keeps blocking.

    On success: exits 0, prints {"verdict": ..., "adjudications": [...]} to
    stdout. Append the adjudications verbatim to your ADJUDICATIONS array.
    On failure (a malformed payload, or a lane that arms the claim tier with
    the drift check off): exits 1 with the cause on stderr.
    """
    parsed = _parse_payload_or_exit(path, _CheckVoidedInput)
    resolved = client or context_identity(Path.cwd()).client
    verdict = _suppress(parsed.verdict, parsed.ticket_id, resolved)
    output = _CheckVoidedOutput(
        verdict=verdict, adjudications=_new_rejects(parsed.verdict, verdict)
    )
    click.echo(output.model_dump_json(indent=2))
