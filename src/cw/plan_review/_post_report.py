"""What a codex PLAN turn reports about the comments it posted (#4601, R9).

The two fields have the names and the normalizers of the same fields on
:class:`~cw.auto_dev_result.AutoDevResult`. They are never a reason to refuse a
turn: a strict ``--output-schema`` sends ``null`` for a field left at its
default, and an unusable value reads as nothing reported.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from cw.auto_dev_result.schema._validators import (
    normalize_post_failure_reason,
    normalize_posted_comment_ids,
)


class PostReportFields(BaseModel):
    """The ids of the comments a turn posted, and why a post failed."""

    posted_comment_ids: list[str] = Field(default_factory=list)
    post_failure_reason: str | None = None

    @field_validator("posted_comment_ids", mode="before")
    @classmethod
    def _normalize_ids(cls, value: object) -> list[str]:
        return normalize_posted_comment_ids(value)

    @field_validator("post_failure_reason", mode="before")
    @classmethod
    def _normalize_failure(cls, value: object) -> str | None:
        return normalize_post_failure_reason(value)


def split_post_report(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], PostReportFields]:
    """*payload* without the two report keys, and those keys as a typed report."""
    keys = PostReportFields.model_fields.keys()
    rest = {key: value for key, value in payload.items() if key not in keys}
    report = {key: value for key, value in payload.items() if key in keys}
    return rest, PostReportFields.model_validate(report)


__all__ = ["PostReportFields", "split_post_report"]
