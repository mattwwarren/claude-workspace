"""The plan sign-off marker lines, built from the ``cw.dev_queue`` constants."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Literal

from cw.dev_queue.lifecycle import (
    _PLAN_SOUNDNESS_MARKER,
    _PLAN_SOUNDNESS_MARKER_VERSION,
    _PLAN_SPEC_MARKER,
    _PLAN_SPEC_MARKER_VERSION,
)

if TYPE_CHECKING:
    from datetime import date

Station = Literal["plan-spec", "plan-soundness"]

_MARKERS: Final = {
    "plan-spec": (_PLAN_SPEC_MARKER, _PLAN_SPEC_MARKER_VERSION),
    "plan-soundness": (_PLAN_SOUNDNESS_MARKER, _PLAN_SOUNDNESS_MARKER_VERSION),
}


def marker_line(station: Station, today: date) -> str:
    """*station*'s sign-off marker line stamped *today*, without a newline."""
    marker, version = _MARKERS[station]
    return f"{marker}: {today.isoformat()} {version} -->"


__all__ = ["Station", "marker_line"]
