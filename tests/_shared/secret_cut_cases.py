"""Secrets that straddle a 500-character tail cut (#3935).

Each case puts the secret's prefix (``password=`` or ``Bearer``) more than 500
characters before the end, so a cut-then-redact site keeps the value but drops
the prefix the redactor matches on. The values are synthetic and exercise cw's
own redactor; they do not model any external payload.

``CUT_LEAK_MARKER`` is a run of the value that must never appear in posted
text. Each case also carries the marker the redacted text must show instead,
so an empty result cannot pass a leak assertion vacuously.

No fixtures live here, so the module is imported directly rather than
registered in conftest's ``pytest_plugins``.

``NEXT_LINE_SECRET_CASES`` (#4043) are secrets that end at their operator, so
the value sits on the next line and a per-line check cannot see it.
"""

from __future__ import annotations

from typing import Final

import pytest

from cw.stage_verification.posted_text import WITHHELD

CUT_LEAK_MARKER: Final = "qzqz"

CUT_SECRET_CASES: Final = [
    pytest.param("password=" + "qz" * 300, WITHHELD, id="assignment"),
    pytest.param("Bearer " + "qz" * 300, "<redacted>", id="bearer"),
]

NEXT_LINE_VALUE: Final = "synthetic-pw"

NEXT_LINE_SECRET_CASES: Final = [
    pytest.param("token:\n" + NEXT_LINE_VALUE, id="colon-marker"),
    pytest.param("error token =\n  " + NEXT_LINE_VALUE, id="spaced-marker"),
    pytest.param("x_token: Bearer\n" + NEXT_LINE_VALUE, id="bearer-scheme"),
]
