"""Claude-native review adjudication seam (#1805).

``cw review consolidate`` leaves every surviving :class:`AcceptedFinding` at
``disposition="fixed"`` — an optimistic default, correct at the moment it is
written because nothing has been adjudicated yet. The Codex fix-loop adapter
overwrites it from its own re-review. The Claude-native ``/auto-dev-review``
pipeline had no equivalent overwrite: Checkpoint 3a's FIX / REJECT / DEFER
adjudication happened entirely in LLM prose, and ``.cw/deferred-findings.md``
was hand-authored from that same prose — two independently typed records of
one judgment, only one of which was accurate.

This package is that missing seam. :func:`apply_adjudication` stamps the
dispositions from a structured :class:`Adjudication` list and recomputes the
gate-feeding fields from the stamped result;
:func:`render_deferred_findings_md` renders the *same* list into the
``.cw/deferred-findings.md`` artifact, so the two records cannot disagree.
:func:`verify_fixed_dispositions` then downgrades any ``"fixed"`` claim the
fix-cycle diff does not substantiate. The judgment step itself is untouched —
only its serialization becomes mechanical.

**Why this is a Claude-native-only seam, and why it must not be unified with
the Codex path (#1805 R2 — the durable principle lives here rather than in a
new ADR).** :func:`cw.codex_fix_loop.convergence._survivors_only_verdict`
also stamps ``disposition`` and recomputes ``blocking``, but its
``"unresolved"`` (#2352; formerly the same ``"deferred"`` literal this package
uses) means the opposite of this package's ``"deferred"``: there it means "the
fix loop capped out, this MUST_FIX is still genuinely unresolved" (so
``blocking`` must stay
``True`` for an unresolved survivor, which is exactly why that function
computes ``blocking`` from the open-finding set rather than from
dispositions). Here ``"deferred"`` means "the coordinating session
deliberately decided this may ship un-fixed" — so a deferred finding
correctly stops blocking. The two shapes must NOT be unified by generalizing
one to cover the other. If a
second consumer ever needs *this* seam (not merely the ``Disposition`` /
:class:`AcceptedFinding` types, which are shared already), that is the trigger
to write an ADR; until then this docstring is the record of why they differ.

**What both lanes share.** An operator's settled ``"reject"`` means the same on
both lanes and lives in :mod:`cw.review_finding_dispositions`, on the dev-queue
row (#4654). See ADR-0015 for the durable invariant.

Public surface: :class:`Adjudication`, :data:`AdjudicationOutcome`,
:func:`apply_adjudication`, :func:`has_engine_reject`,
:func:`matched_adjudications`,
:func:`verify_fixed_dispositions`, :func:`render_deferred_findings_md`,
:func:`parse_deferred_findings_md`, :func:`read_deferred_findings_md`,
:func:`merge_deferred_adjudications`,
:data:`REJECTED_ENTRY_SEVERITY`, :data:`REVIEW_ADJUDICATION_HEADING`,
:data:`VOIDED_RATIONALE_PREFIX`.

This package was split out of a single ``review_adjudication.py`` module
(#2011); the public import surface (``from cw.review_adjudication import X``)
is preserved here via re-exports. The four paragraphs above are why the split
runs along these seams rather than any other: the module bundled four
concerns that cross-reference each other only through the shared
``Adjudication``/``AcceptedFinding`` types, never through logic. Submodules:

- ``_models`` — :class:`Adjudication`, the
  ``AdjudicationOutcome`` vocabulary and its disposition mapping. Imports from
  no sibling.
- ``_match`` — the #1805 core: location-key matching of adjudication entries
  against accepted findings, disposition stamping, and the gate-feeding
  recompute. Imports ``_models``.
- ``_voided`` — what outlives the removed comment void record: the rationale
  prefix old ``review.finding_voided`` events are read by, and the summary
  normalizer the converge ledger uses.
- ``_verify`` — the #2000/#2007 fix-claim verification, with its inline
  ``review.fixed_disposition_downgraded`` event (#2009). A clean leaf: it
  does not touch :class:`Adjudication`, so it
  imports no sibling.
- ``_deferred_md`` — the ``.cw/deferred-findings.md`` artifact's
  read/render/parse/merge, including :data:`REJECTED_ENTRY_SEVERITY`, the
  ``DEFERRED-REVIEW-FINDINGS`` markdown sentinel and :func:`with_tickets`,
  which writes review-debt ``ticket:`` lines back (#3041). Imports
  ``_models``.

``_fix_is_substantiated`` is re-exported despite being private because
``tests/test_review_adjudication.py`` imports it directly — the same economy
:mod:`cw.review_findings` applies to ``_select_rejected_must_fix``. Every
other private helper stays inside its submodule;
``tests/test_review_adjudication_reexports.py`` is the falsifiable guard on
that surface.
"""

from __future__ import annotations

from cw.review_adjudication._deferred_md import (
    DEFERRED_FINDINGS_RELATIVE_PATH,
    REJECTED_ENTRY_SEVERITY,
    REVIEW_ADJUDICATION_HEADING,
    merge_deferred_adjudications,
    parse_deferred_findings_md,
    read_deferred_findings_md,
    render_deferred_findings_md,
    with_tickets,
)
from cw.review_adjudication._match import (
    NO_ENTRY_DETAIL,
    apply_adjudication,
    has_engine_reject,
    matched_adjudications,
)
from cw.review_adjudication._models import (
    Adjudication,
    AdjudicationOutcome,
)
from cw.review_adjudication._verify import (
    _fix_is_substantiated,
    verify_fixed_dispositions,
)
from cw.review_adjudication._voided import VOIDED_RATIONALE_PREFIX

__all__ = [
    "DEFERRED_FINDINGS_RELATIVE_PATH",
    "NO_ENTRY_DETAIL",
    "REJECTED_ENTRY_SEVERITY",
    "REVIEW_ADJUDICATION_HEADING",
    "VOIDED_RATIONALE_PREFIX",
    "Adjudication",
    "AdjudicationOutcome",
    "_fix_is_substantiated",
    "apply_adjudication",
    "has_engine_reject",
    "matched_adjudications",
    "merge_deferred_adjudications",
    "parse_deferred_findings_md",
    "read_deferred_findings_md",
    "render_deferred_findings_md",
    "verify_fixed_dispositions",
    "with_tickets",
]
