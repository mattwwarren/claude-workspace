"""Skip markers shared by tests that execute a doc fence."""

from __future__ import annotations

import os
import shutil

import pytest

# Skip only off CI: a CI runner without jq must fail, not silently pass unrun.
requires_jq = pytest.mark.skipif(
    shutil.which("jq") is None and not os.environ.get("CI"),
    reason="jq not installed",
)
