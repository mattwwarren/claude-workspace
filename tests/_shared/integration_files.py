"""Reuse the Linux unit job's collection to find integration test modules."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--integration-files",
        type=Path,
        help="Write integration module paths for a later pytest @file run.",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    # Each xdist worker collects the same suite. Only one writes the manifest.
    if os.environ.get("PYTEST_XDIST_WORKER", "gw0") != "gw0":
        return
    target = config.getoption("integration_files")
    if target is None:
        return
    paths = {item.path for item in items if item.get_closest_marker("integration")}
    if not paths:
        msg = "No integration tests collected"
        raise pytest.UsageError(msg)
    target.write_text("".join(f"{path}\n" for path in sorted(paths)), encoding="utf-8")
