"""The disposition marker's renderer, and the ledger builder.

:func:`render_finding_disposition_block` prints the ``## Review Finding
Dispositions`` ticket comment, the human-readable mirror of a settle. Nothing
reads it back (#4654): the dev-queue row is the only record that settles a
finding. :func:`build_finding_disposition_ledger` is what ``cw review settle``
and ``cw review converge operator-settle`` mint row records through. Split out
of the flat ``review_finding_dispositions.py`` (#2498).

Imports nothing from ``cw`` at module scope beyond :mod:`cw.review_markers`
and this package's own submodules (see the package docstring's "Import
discipline" section).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from cw.review_finding_dispositions.model import _disposition_key
from cw.review_finding_dispositions.provenance import (
    _provenance_gaps,
    merge_finding_dispositions,
)
from cw.review_markers import DISPOSITION_SENTINEL

if TYPE_CHECKING:
    from collections.abc import Iterable

    from cw.review_finding_dispositions.model import FindingDisposition

#: Ticket-comment header the ledger block renders under, and the sentinel that
#: carries the payload as JSON inside an HTML comment.
_DISPOSITION_MD_TITLE = "## Review Finding Dispositions"
#: The payload's own shape version. ``cw`` prints it and never reads it back.
_DISPOSITION_SCHEMA_VERSION = 1


def render_finding_disposition_block(ledger: dict[str, FindingDisposition]) -> str:
    """Render *ledger* as the postable ``## Review Finding Dispositions`` comment.

    Embeds its own markdown header so the caller posts the returned text as-is,
    and carries the payload as JSON inside the HTML comment. It mirrors the row
    record for a human reader; cw never reads it back.

    Returns ``""`` for an empty ledger — nothing to record means no comment.
    """
    if not ledger:
        return ""
    payload = {
        "schema_version": _DISPOSITION_SCHEMA_VERSION,
        "dispositions": {
            key: entry.model_dump(mode="json") for key, entry in sorted(ledger.items())
        },
    }
    body = json.dumps(payload, indent=2, sort_keys=True)
    return (
        f"{_DISPOSITION_MD_TITLE}\n\n"
        f"<!-- {DISPOSITION_SENTINEL}\n{body}\n{DISPOSITION_SENTINEL} -->\n"
    )


def build_finding_disposition_ledger(
    entries: Iterable[tuple[str, str, FindingDisposition]],
) -> dict[str, FindingDisposition]:
    """Fold ``(file, summary, entry)`` triples into a keyed ledger (#2210).

    The seam ``cw review settle`` and ``cw review converge operator-settle`` build their
    row records through. Keying goes through :func:`_disposition_key`, so a record
    minted here and a finding re-derived later cannot disagree about identity.

    Raises ``ValueError`` for an un-keyable file rather than silently dropping
    the entry: an operator asking to settle a finding and getting a record that
    quietly omits it is the worst of both outcomes. It raises for an entry that
    fails provenance for the same reason: :func:`merge_finding_dispositions`
    would refuse to write it, and ``cw review settle`` always supplies the full
    set, so a refusal here is a bug to surface, not a record to drop.
    Duplicates fold through :func:`merge_finding_dispositions`, so the newest
    ``recorded_at`` wins.
    """
    ledger: dict[str, FindingDisposition] = {}
    for file, summary, entry in entries:
        key = _disposition_key(file, summary)
        if key is None:
            msg = f"cannot record a disposition for file={file!r}: no path to key on"
            raise ValueError(msg)
        gaps = _provenance_gaps(key, entry)
        if gaps:
            msg = (
                f"cannot record a disposition for file={file!r}: it fails "
                f"provenance (missing {', '.join(gaps)})"
            )
            raise ValueError(msg)
        ledger = merge_finding_dispositions(ledger, {key: entry})
    return ledger
