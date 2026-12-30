"""Tests for cw.claude_settings: the defensive settings reader and the
``enabledPlugins`` shape reader (RFC 0022 P4, #4107).

Every consumer of a user-level settings file goes through :func:`read_settings`
(#2226). A file it cannot read is a *value* the caller turns into a WARN, never
an exception.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.claude_settings import SettingsReadFailure, parse_enabled_plugins, read_settings

if TYPE_CHECKING:
    from pathlib import Path

_CANARY = "sekrit-token"


def test_object_json_is_returned_as_dict(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"skipDangerousModePermissionPrompt": true}', encoding="utf-8")

    result = read_settings(path)

    assert result == {"skipDangerousModePermissionPrompt": True}


def test_missing_file_is_flagged_missing(tmp_path: Path) -> None:
    result = read_settings(tmp_path / "absent.json")

    assert isinstance(result, SettingsReadFailure)
    assert result.missing is True


def test_invalid_utf8_is_a_failure_not_an_exception(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_bytes(b'{"k": "\xff\xfe\x80"}')

    result = read_settings(path)

    assert isinstance(result, SettingsReadFailure)
    assert result.missing is False
    assert result.reason == "invalid UTF-8"


def test_malformed_json_is_a_failure(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{{{ nope", encoding="utf-8")

    result = read_settings(path)

    assert isinstance(result, SettingsReadFailure)
    assert result.missing is False
    assert result.reason == "malformed JSON"


@pytest.mark.parametrize("raw", ["[]", '"a string"', "3", "null", "true"])
def test_valid_json_that_is_not_an_object_is_a_failure(
    tmp_path: Path, raw: str
) -> None:
    """``json.loads('[]').get`` used to raise AttributeError out of run_doctor."""
    path = tmp_path / "settings.json"
    path.write_text(raw, encoding="utf-8")

    result = read_settings(path)

    assert isinstance(result, SettingsReadFailure)
    assert result.missing is False
    assert result.reason == "not a JSON object"


def test_directory_in_place_of_file_is_a_failure(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.mkdir()

    result = read_settings(path)

    assert isinstance(result, SettingsReadFailure)
    assert result.missing is False
    assert result.reason == "unreadable: IsADirectoryError"


def test_reason_never_echoes_file_contents(tmp_path: Path) -> None:
    """A failure label is a class name; exception text can quote the file."""
    for name, payload in (
        ("utf8.json", f"{_CANARY}-".encode() + b"\xff"),
        ("malformed.json", f"{_CANARY} {{".encode()),
        ("list.json", f'["{_CANARY}"]'.encode()),
    ):
        path = tmp_path / name
        path.write_bytes(payload)

        result = read_settings(path)

        assert isinstance(result, SettingsReadFailure)
        assert _CANARY not in result.reason


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"a@m": True, "b@m": False}, {"a@m": True, "b@m": False}),
        ({}, {}),
        (["a@m", "b@m"], {"a@m": True, "b@m": True}),
        ([], {}),
        ({"a@m": "yes"}, None),
        ({1: True}, None),
        (["a@m", 2], None),
        ("a@m", None),
        (None, None),
    ],
    ids=[
        "object-of-booleans",
        "empty-object",
        "list-of-ids",
        "empty-list",
        "non-boolean-value",
        "non-string-key",
        "non-string-item",
        "string",
        "none",
    ],
)
def test_parse_enabled_plugins_shapes(
    raw: object, expected: dict[str, bool] | None
) -> None:
    assert parse_enabled_plugins(raw) == expected
