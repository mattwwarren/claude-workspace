"""Tests for cw.process_start_time."""

from __future__ import annotations

import subprocess
from unittest.mock import patch

import psutil
import pytest

from cw.process_start_time import read_process_start_time_ns

pytestmark = pytest.mark.platform_sensitive


def test_read_start_time_ns_live_process() -> None:
    """read_process_start_time_ns returns a positive int for a live process."""
    proc = subprocess.Popen(
        ["sleep", "60"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        start = read_process_start_time_ns(proc.pid)
        assert start is not None
        assert start > 0
    finally:
        proc.kill()
        proc.wait()


def test_read_start_time_ns_dead_pid_returns_none() -> None:
    """read_process_start_time_ns returns None for a PID with no live process."""
    proc = subprocess.Popen(
        ["true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    proc.wait()
    # Reap complete; a PID this high is almost certainly free on a test host.
    assert read_process_start_time_ns(2_000_000_000) is None


def test_read_start_time_ns_value_error_reads_as_none() -> None:
    """A ``ValueError`` from psutil (invalid pid) reads as an unreadable start time."""
    with patch.object(psutil, "Process", side_effect=ValueError("bad pid")):
        assert read_process_start_time_ns(-1) is None
