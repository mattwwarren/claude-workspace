"""Never-created stand-in paths for builder defaults (#4202).

A shared builder that needs *some* workspace or worktree path when the caller
passes none must not name a real host path such as ``/tmp/ws``: a test that
creates or writes through it escapes ``tmp_path`` and is visible to every
concurrent worker. ``default_path`` returns a path under the per-test ``HOME``
instead (the autouse ``_isolate_home`` fixture points it at ``tmp_path``; at
collection time ``tests/_session_home.py`` has already pointed it at a session
temp dir). The directory is never created, matching what the old literals did
on a clean host.

Call it inside a function body, never in a signature default or a module
constant, so it resolves against the ``HOME`` in force when the builder runs.
"""

from __future__ import annotations

from pathlib import Path

_DEFAULT_ROOT_NAME = "_cw_default_paths"


def default_path(name: str) -> Path:
    """Return a never-created stand-in path *name* for a builder default (#4202)."""
    return Path.home() / _DEFAULT_ROOT_NAME / name
