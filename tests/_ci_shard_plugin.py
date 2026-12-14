"""Split one pytest run into CI shards by node id (#4327).

The Ubuntu unit suite runs as a matrix of shards. Each shard keeps the node ids
whose `crc32(nodeid) % N` lands on its index, so the assignment is a pure
function of the id and needs no timings file. The shards are disjoint and
together cover the suite only if every runner sees the same collected ids; each
shard therefore writes a report with a digest of its pre-shard selection, and
`check_reports` (run by the aggregate `test` job) fails unless the reports agree
on that digest and their counts partition the total.

Inert unless `--shard-index` and `--num-shards` are given, so local runs and
every other job are unchanged. The flags are CLI options, not environment
variables, so they cannot leak into the subprocess pytest runs some tests spawn.

Run as `python -m tests._ci_shard_plugin <report-directory>` to check a set of
downloaded reports; its exit status is what CI gates on.
"""

from __future__ import annotations

import hashlib
import json
import sys
import zlib
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict, cast, get_type_hints

import pytest

if TYPE_CHECKING:
    from collections.abc import Sequence

SHARD_INDEX_OPT = "--shard-index"
NUM_SHARDS_OPT = "--num-shards"
REPORT_OPT = "--shard-report"
REPORT_GLOB = "report-*.json"
# Under xdist every worker collects the whole suite; one of them writes the report.
REPORT_WORKER_ID = "gw0"


class ShardReport(TypedDict):
    """One shard's partition report: the schema written, validated and checked."""

    num_shards: int
    shard: int
    total: int
    digest: str
    selected: int


REPORT_FIELDS: dict[str, type] = get_type_hints(ShardReport)


def shard_of(nodeid: str, num_shards: int) -> int:
    """The 1-based shard that owns *nodeid*. Stable across processes and runs."""
    return zlib.crc32(nodeid.encode("utf-8")) % num_shards + 1


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("ci-shard", "CI test sharding (#4327)")
    group.addoption(
        SHARD_INDEX_OPT,
        type=int,
        default=None,
        help="run only this 1-based shard of --num-shards",
    )
    group.addoption(
        NUM_SHARDS_OPT,
        type=int,
        default=None,
        help="split the collected suite into this many shards",
    )
    group.addoption(
        REPORT_OPT,
        default=None,
        metavar="PATH",
        help="write this shard's partition report (JSON) to PATH",
    )


def pytest_configure(config: pytest.Config) -> None:
    index: int | None = config.getoption(SHARD_INDEX_OPT)
    num_shards: int | None = config.getoption(NUM_SHARDS_OPT)
    report: str | None = config.getoption(REPORT_OPT)
    if index is None and num_shards is None:
        if report is not None:
            message = f"{REPORT_OPT} needs {SHARD_INDEX_OPT} and {NUM_SHARDS_OPT}"
            raise pytest.UsageError(message)
        return
    if index is None or num_shards is None:
        message = f"{SHARD_INDEX_OPT} and {NUM_SHARDS_OPT} must be given together"
        raise pytest.UsageError(message)
    if num_shards < 1 or not 1 <= index <= num_shards:
        message = f"shard index {index} is outside 1..{num_shards}"
        raise pytest.UsageError(message)


def _digest(nodeids: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(sorted(nodeids)).encode("utf-8")).hexdigest()


def _writes_report(config: pytest.Config) -> bool:
    workerinput: dict[str, Any] | None = getattr(config, "workerinput", None)
    if workerinput is None:
        return True
    return workerinput.get("workerid") == REPORT_WORKER_ID


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Keep this shard's items. Runs after `-m` and `-k` have deselected."""
    num_shards: int | None = config.getoption(NUM_SHARDS_OPT)
    if num_shards is None:
        return
    index: int = config.getoption(SHARD_INDEX_OPT)
    pre_shard_ids = [item.nodeid for item in items]
    kept = [item for item in items if shard_of(item.nodeid, num_shards) == index]
    dropped = [item for item in items if shard_of(item.nodeid, num_shards) != index]
    items[:] = kept
    if dropped:
        config.hook.pytest_deselected(items=dropped)

    report: str | None = config.getoption(REPORT_OPT)
    if report is None or not _writes_report(config):
        return
    payload = ShardReport(
        num_shards=num_shards,
        shard=index,
        total=len(pre_shard_ids),
        digest=_digest(pre_shard_ids),
        selected=len(kept),
    )
    path = Path(report)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")


def _load_report(path: Path) -> tuple[ShardReport | None, str | None]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"{path.name}: unreadable ({exc})"
    if not isinstance(payload, dict):
        return None, f"{path.name}: not a JSON object"
    for field, kind in REPORT_FIELDS.items():
        value = payload.get(field)
        if not isinstance(value, kind) or isinstance(value, bool):
            return (
                None,
                f"{path.name}: field {field!r} is missing or not a {kind.__name__}",
            )
    return cast("ShardReport", payload), None


def check_reports(directory: Path) -> list[str]:
    """Every way the shard reports in *directory* fail to prove a partition."""
    paths = sorted(directory.glob(REPORT_GLOB))
    if not paths:
        return [f"no {REPORT_GLOB} files under {directory}"]

    problems: list[str] = []
    reports: list[ShardReport] = []
    for path in paths:
        payload, problem = _load_report(path)
        if problem is not None:
            problems.append(problem)
        elif payload is not None:
            reports.append(payload)
    if not reports:
        return problems

    for field in ("num_shards", "total", "digest"):
        values = {report[field] for report in reports}
        if len(values) > 1:
            problems.append(f"shards disagree on {field}: {sorted(map(str, values))}")

    total = reports[0]["total"]
    if total == 0:
        problems.append("total is 0: the shards ran no tests")
    indices = Counter(report["shard"] for report in reports)
    for index, count in sorted(indices.items()):
        if count > 1:
            problems.append(f"duplicate shard index {index} ({count} reports)")
    num_shards = reports[0]["num_shards"]
    missing = sorted(set(range(1, num_shards + 1)) - set(indices))
    if missing:
        problems.append(f"missing shard(s): {missing} of {num_shards}")

    selected = sum(report["selected"] for report in reports)
    if selected != total:
        problems.append(f"selected counts sum to {selected}, not total {total}")
    return problems


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m tests._ci_shard_plugin <report-directory>")
        return 2
    problems = check_reports(Path(args[0]))
    for problem in problems:
        print(f"shard partition: {problem}")
    if problems:
        return 1
    print(f"shard partition ok: {args[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
