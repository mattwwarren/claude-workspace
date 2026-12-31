"""``cw.plan_review._post_report``: what a codex turn says it posted (#4601)."""

from __future__ import annotations

from typing import Any

import pytest

from cw.openai_strict_schema import to_openai_strict_schema
from cw.plan_review._post_report import PostReportFields, split_post_report

_KEYS = ("posted_comment_ids", "post_failure_reason")


@pytest.mark.parametrize(
    "payload", ["{}", '{"posted_comment_ids": null, "post_failure_reason": null}']
)
def test_absent_and_null_read_as_nothing_posted(payload: str) -> None:
    report = PostReportFields.model_validate_json(payload, strict=True)
    assert report.posted_comment_ids == []
    assert report.post_failure_reason is None


def test_values_are_normalized_like_the_result_fields() -> None:
    report = PostReportFields.model_validate_json(
        '{"posted_comment_ids": [" IC_1 ", 7, "IC_1", ""],'
        ' "post_failure_reason": "  no network  "}',
        strict=True,
    )
    assert report.posted_comment_ids == ["IC_1", "7"]
    assert report.post_failure_reason == "no network"


def test_the_strict_schema_requires_both_as_nullable() -> None:
    schema: dict[str, Any] = to_openai_strict_schema(
        PostReportFields.model_json_schema()
    )
    assert schema["required"] == list(_KEYS)
    for key in _KEYS:
        assert {"type": "null"} in schema["properties"][key]["anyOf"]


def test_split_takes_only_the_report_keys_out() -> None:
    payload = {"findings": [], "posted_comment_ids": ["IC_1"]}
    rest, report = split_post_report(payload)
    assert rest == {"findings": []}
    assert report.posted_comment_ids == ["IC_1"]
    assert payload == {"findings": [], "posted_comment_ids": ["IC_1"]}
