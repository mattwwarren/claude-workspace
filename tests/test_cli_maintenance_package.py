"""Surface pins for the ``cw.cli.maintenance`` package split (#4579).

``tests/test_cli_lazy.py`` covers registration and lazy resolution. These pin
what it cannot see: the package exports the commands and nothing else, so a
patch on the package namespace fails loudly instead of not intercepting, and no
command re-export rebinds a submodule's name, so a dotted patch target reaches
the submodule that reads it.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil

import click
import pytest

_PACKAGE = "cw.cli.maintenance"

_COMMANDS = (
    "board",
    "doctor",
    "init",
    "schema",
    "schema_list",
    "schema_show",
    "schema_stage_output",
    "upgrade_workers",
)


@pytest.mark.parametrize("name", _COMMANDS)
def test_command_resolves_from_package(name: str) -> None:
    package = importlib.import_module(_PACKAGE)
    assert isinstance(getattr(package, name), click.Command)


def test_all_lists_only_the_commands() -> None:
    package = importlib.import_module(_PACKAGE)
    assert set(package.__all__) == set(_COMMANDS)


def test_no_export_shadows_a_submodule() -> None:
    package = importlib.import_module(_PACKAGE)
    submodules = [info.name for info in pkgutil.iter_modules(package.__path__)]
    assert submodules
    shadowed = [
        name for name in submodules if not inspect.ismodule(getattr(package, name))
    ]
    assert shadowed == []
