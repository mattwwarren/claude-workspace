"""Shrink-only byte pins for the auto-dev stage docs (RFC 0022 K1).

Every ``auto-dev-*.md`` under ``.claude/commands/`` (the orchestrator monolith
``auto-dev.md`` excluded) carries a byte-size pin. A deviation in either
direction fails: growth means the stage doc got heavier and the pin must be
raised deliberately; shrinkage means the pin is stale and must be lowered to
track reality. Sizes are ``st_size`` bytes of the raw file, not characters and
not the tag-stripped text ``_cmd`` returns.

Pins live in the two constants below. Every failure message names this file,
so the one place to edit is always stated.
"""

from __future__ import annotations

import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING, Final

from tests._shared.workflow_text import _COMMANDS_ROOT, _REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Mapping

_PIN_FILE: Final = "tests/test_stage_doc_size_pins.py"
_DOC_GLOB: Final = "auto-dev-*.md"
_APPENDIX_SUFFIX: Final = "-appendix.md"

CORE_PINS: Final[dict[str, int]] = {
    "auto-dev-intake.md": 18382,
    "auto-dev-plan.md": 148159,
    "auto-dev-impl.md": 107929,
    "auto-dev-review.md": 169119,
    "auto-dev-finalize.md": 183819,
}
APPENDIX_PINS: Final[dict[str, int]] = {
    "auto-dev-intake-appendix.md": 14924,
    "auto-dev-plan-appendix.md": 51427,
    "auto-dev-impl-appendix.md": 44458,
    "auto-dev-review-appendix.md": 36070,
    "auto-dev-finalize-appendix.md": 55454,
}


def _on_disk(commands_dir: Path) -> tuple[dict[str, int], dict[str, int]]:
    """Return ``(core, appendix)`` maps of name -> ``st_size`` bytes."""
    core: dict[str, int] = {}
    appendix: dict[str, int] = {}
    for doc in commands_dir.glob(_DOC_GLOB):
        if not doc.is_file():
            continue
        target = appendix if doc.name.endswith(_APPENDIX_SUFFIX) else core
        target[doc.name] = doc.stat().st_size
    return core, appendix


def _group_problems(
    label: str,
    pins_name: str,
    pins: Mapping[str, int],
    found: Mapping[str, int],
) -> list[str]:
    problems: list[str] = []
    for name in sorted({*pins, *found}):
        if name not in pins:
            size = found[name]
            problems.append(
                f"{label} doc {name} is {size} bytes and has no pin; add "
                f'"{name}": {size} to {pins_name} in {_PIN_FILE}.'
            )
        elif name not in found:
            problems.append(
                f"{label} doc {name} is pinned at {pins[name]} bytes in {pins_name} "
                f"but is not in .claude/commands/; delete its pin in {_PIN_FILE} "
                "or restore the doc."
            )
        else:
            size, pin = found[name], pins[name]
            if size > pin:
                problems.append(
                    f"{label} doc {name} is {size} bytes, exceeds its pin of {pin} "
                    f"by {size - pin}; stage docs are shrink-only: cut it back to "
                    f"{pin} bytes or fewer. If the growth is deliberate, raise the "
                    f'pin to {size} in {_PIN_FILE} ({pins_name}["{name}"]).'
                )
            elif size < pin:
                problems.append(
                    f"{label} doc {name} shrank to {size} bytes, {pin - size} under "
                    f'its pin of {pin}; lower it to "{name}": {size} in {pins_name} '
                    f"in {_PIN_FILE} so it tracks reality."
                )
    return problems


def size_pin_problems(
    commands_dir: Path,
    core_pins: Mapping[str, int],
    appendix_pins: Mapping[str, int],
) -> list[str]:
    """Return one message per doc whose size deviates from its pin, either way."""
    core_found, appendix_found = _on_disk(commands_dir)
    return [
        *_group_problems("core", "CORE_PINS", core_pins, core_found),
        *_group_problems("appendix", "APPENDIX_PINS", appendix_pins, appendix_found),
    ]


def _write(directory: Path, name: str, n: int) -> None:
    directory.mkdir(exist_ok=True)
    (directory / name).write_bytes(b"x" * n)


def _commands(tmp_path: Path) -> Path:
    commands = tmp_path / "commands"
    commands.mkdir()
    return commands


# --- helper behaviour on synthetic directories -----------------------------


def test_equal_size_has_no_problems(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    _write(commands, "auto-dev-intake.md", 10)
    _write(commands, "auto-dev-intake-appendix.md", 20)
    problems = size_pin_problems(
        commands,
        {"auto-dev-intake.md": 10},
        {"auto-dev-intake-appendix.md": 20},
    )
    assert problems == []


def test_core_doc_over_its_pin_is_reported(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    _write(commands, "auto-dev-intake.md", 11)
    (problem,) = size_pin_problems(commands, {"auto-dev-intake.md": 10}, {})
    assert "auto-dev-intake.md" in problem
    assert "11" in problem
    assert "10" in problem
    assert "exceeds" in problem
    assert _PIN_FILE in problem


def test_core_doc_under_its_pin_must_lower_the_pin(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    _write(commands, "auto-dev-intake.md", 9)
    (problem,) = size_pin_problems(commands, {"auto-dev-intake.md": 10}, {})
    assert "auto-dev-intake.md" in problem
    assert "9" in problem
    assert "10" in problem
    assert "shrank" in problem
    assert '"auto-dev-intake.md": 9' in problem
    assert _PIN_FILE in problem


def test_appendix_over_and_under_pin_name_the_appendix_group(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    _write(commands, "auto-dev-intake-appendix.md", 21)
    (over,) = size_pin_problems(commands, {}, {"auto-dev-intake-appendix.md": 20})
    assert "exceeds" in over
    assert "APPENDIX_PINS" in over
    assert "CORE_PINS" not in over

    _write(commands, "auto-dev-intake-appendix.md", 19)
    (under,) = size_pin_problems(commands, {}, {"auto-dev-intake-appendix.md": 20})
    assert "shrank" in under
    assert "APPENDIX_PINS" in under
    assert "CORE_PINS" not in under


def test_unpinned_new_core_doc_is_reported(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    _write(commands, "auto-dev-new.md", 7)
    (problem,) = size_pin_problems(commands, {}, {})
    assert "auto-dev-new.md" in problem
    assert "no pin" in problem
    assert "CORE_PINS" in problem
    assert '"auto-dev-new.md": 7' in problem
    assert _PIN_FILE in problem


def test_unpinned_new_appendix_is_reported(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    _write(commands, "auto-dev-new-appendix.md", 7)
    (problem,) = size_pin_problems(commands, {}, {})
    assert "auto-dev-new-appendix.md" in problem
    assert "APPENDIX_PINS" in problem


def test_pinned_doc_missing_from_disk_is_reported(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    (problem,) = size_pin_problems(commands, {"auto-dev-gone.md": 5}, {})
    assert "auto-dev-gone.md" in problem
    assert "is not in" in problem
    assert "delete its pin" in problem
    assert _PIN_FILE in problem


def test_monolith_and_other_commands_are_not_pinned(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    _write(commands, "auto-dev.md", 1_000_000)
    _write(commands, "prep-pr.md", 500_000)
    assert size_pin_problems(commands, {}, {}) == []


def test_sizes_are_bytes_not_characters(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    # "—" is 3 bytes in UTF-8: three characters are nine bytes.
    (commands / "auto-dev-intake.md").write_text("—" * 3, encoding="utf-8")
    assert size_pin_problems(commands, {"auto-dev-intake.md": 9}, {}) == []
    (problem,) = size_pin_problems(commands, {"auto-dev-intake.md": 3}, {})
    assert "exceeds" in problem


def test_every_deviation_is_reported_sorted(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    _write(commands, "auto-dev-plan.md", 2)  # pin 1: over
    _write(commands, "auto-dev-impl.md", 4)  # pin 5: under
    _write(commands, "auto-dev-review.md", 8)  # unpinned
    problems = size_pin_problems(
        commands,
        {"auto-dev-plan.md": 148159, "auto-dev-impl.md": 107929, "auto-dev-zzz.md": 3},
        {},
    )
    assert len(problems) == 4
    expected = [
        "auto-dev-impl.md",
        "auto-dev-plan.md",
        "auto-dev-review.md",
        "auto-dev-zzz.md",
    ]
    for name, problem in zip(expected, problems, strict=True):
        assert name in problem


def test_core_and_appendix_groups_do_not_cross(tmp_path: Path) -> None:
    commands = _commands(tmp_path)
    _write(commands, "auto-dev-plan.md", 3)
    _write(commands, "auto-dev-plan-appendix.md", 7)
    # The core pin matches the core doc; the appendix doc has no appendix pin.
    (problem,) = size_pin_problems(commands, {"auto-dev-plan.md": 3}, {})
    assert "auto-dev-plan-appendix.md" in problem
    assert "APPENDIX_PINS" in problem
    assert "auto-dev-plan.md is" not in problem


# --- pin-set well-formedness (pure) ----------------------------------------


def test_pin_groups_are_well_formed() -> None:
    assert CORE_PINS
    assert APPENDIX_PINS
    for name in CORE_PINS:
        assert fnmatch.fnmatch(name, _DOC_GLOB), name
        assert not name.endswith(_APPENDIX_SUFFIX), name
    for name in APPENDIX_PINS:
        assert fnmatch.fnmatch(name, _DOC_GLOB), name
        assert name.endswith(_APPENDIX_SUFFIX), name
    assert not set(CORE_PINS) & set(APPENDIX_PINS)
    for value in (*CORE_PINS.values(), *APPENDIX_PINS.values()):
        assert isinstance(value, int)
        assert value > 0


def test_pin_file_constant_names_this_file() -> None:
    assert (_REPO_ROOT / _PIN_FILE).resolve() == Path(__file__).resolve()


# --- real tree -------------------------------------------------------------


def test_stage_doc_sizes_match_their_pins() -> None:
    problems = size_pin_problems(_COMMANDS_ROOT, CORE_PINS, APPENDIX_PINS)
    assert problems == [], "\n".join(problems)
