"""Defensive reader for Claude Code settings files (RFC 0022 P4, #4107).

A leaf module: stdlib only, so the spawn path, the doctor package and the
binding probe can all import it without a cycle. It owns the one reader every
settings consumer uses (:func:`read_settings`) and the one shape reader for
``enabledPlugins`` (:func:`parse_enabled_plugins`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


@dataclass(frozen=True)
class SettingsReadFailure:
    """Why a user-level settings file could not be read as a JSON object.

    ``reason`` is a short class label (``invalid UTF-8``, ``malformed JSON``,
    ``not a JSON object``, ``unreadable: <ExcName>``), never exception text,
    which can quote the file's contents. ``missing`` marks the ordinary
    file-not-there case so each caller can decide whether that is silent (the
    Stop-hook scan) or worth a note (the bypass-disclaimer check).
    """

    reason: str
    missing: bool = False


def read_settings(path: Path) -> dict[str, object] | SettingsReadFailure:
    """Read a user-level settings file defensively (#2226).

    The one reader for every check or spawn step that opens a settings file. A
    check whose purpose is to diagnose a broken install must survive that broken
    install, so ``UnicodeDecodeError``, ``OSError`` (a directory, a permission
    error), ``json.JSONDecodeError`` and valid JSON that is not an object all
    come back as a :class:`SettingsReadFailure` for the caller to turn into a
    WARN. Nothing here raises.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return SettingsReadFailure("not found", missing=True)
    except UnicodeDecodeError:
        return SettingsReadFailure("invalid UTF-8")
    except OSError as exc:
        return SettingsReadFailure(f"unreadable: {type(exc).__name__}")

    try:
        data: object = json.loads(raw)
    except json.JSONDecodeError:
        return SettingsReadFailure("malformed JSON")

    if not isinstance(data, dict):
        return SettingsReadFailure("not a JSON object")
    return data


def parse_enabled_plugins(raw: object) -> dict[str, bool] | None:
    """Normalize an ``enabledPlugins`` value to ``{plugin_id: enabled}``.

    Claude Code documents two shapes: an object of ``"<plugin>@<marketplace>":
    bool``, returned as it is, and a list of plugin-id strings, where each id
    maps to ``True``. Anything else -- a non-string key, a non-boolean value, a
    non-string list item, a string or ``None`` -- returns ``None``:
    unrecognized, so the caller fails open.
    """
    if isinstance(raw, dict):
        if not all(
            isinstance(key, str) and isinstance(value, bool)
            for key, value in raw.items()
        ):
            return None
        return dict(raw)
    if isinstance(raw, list):
        if not all(isinstance(plugin, str) for plugin in raw):
            return None
        return dict.fromkeys(raw, True)
    return None
