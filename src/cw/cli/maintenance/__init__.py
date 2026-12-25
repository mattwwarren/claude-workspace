"""Maintenance and inspection commands: doctor, upgrade-workers, init, schema, board.

One private submodule per concern; importing this package registers every command
on ``main``. Only the commands are re-exported. Patch a dependency on the
submodule that reads it.
"""

from __future__ import annotations

from cw.cli.maintenance._board import board
from cw.cli.maintenance._client_setup import init
from cw.cli.maintenance._doctor import doctor
from cw.cli.maintenance._schema import (
    schema,
    schema_list,
    schema_show,
    schema_stage_output,
)
from cw.cli.maintenance._upgrade_workers import upgrade_workers

__all__ = [
    "board",
    "doctor",
    "init",
    "schema",
    "schema_list",
    "schema_show",
    "schema_stage_output",
    "upgrade_workers",
]
