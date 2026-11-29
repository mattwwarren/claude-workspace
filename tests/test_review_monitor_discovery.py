"""Characterization tests for review-monitor PR discovery and recovery (#2499).

Covers ``cmd_discover`` (open author PRs) and ``cmd_recover_reviews`` with its
helpers ``_search_reviewed_prs``, ``_our_reviews``, ``_our_unresolved_threads``
and ``_recover_one_review`` (moving to ``review_monitor_lib/discovery.py``).
``gh search prs`` / reviews / ``gh review view`` payloads are hand-authored
from the fields the code reads.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from freezegun import freeze_time

from tests import _review_monitor_helpers as helpers

_ME = "matt-w"
_NOW = "2026-10-08T12:00:00+00:00"
_SEARCH = ("gh", "search", "prs")
_MARKER = "<!-- cw-review-monitor: exclude -->"
_FIXTURE = Path(__file__).parent / "fixtures" / "gh_search_prs_review_monitor.json"
_EMPTY_DISCOVERY: dict[str, Any] = {
    "registered": [],
    "skipped": [],
    "dropped": [],
    "excluded": [],
    "unreadable": [],
    "repo": helpers.REPO,
}


def _captured_pr(number: int, *, body: object = ...) -> dict[str, Any]:
    """A captured ``gh search prs`` entry (redacted), renumbered.

    ``body=...`` keeps the captured body; any other value replaces it.
    """
    entry: dict[str, Any] = json.loads(_FIXTURE.read_text())[0]
    entry["number"] = number
    if body is not ...:
        entry["body"] = body
    return entry


def _discover(
    monkeypatch: pytest.MonkeyPatch, found: list[Any]
) -> helpers.FakeCommands:
    fake = helpers.FakeCommands().add(_SEARCH, json.dumps(found))
    for entry in found:
        number = entry.get("number") if isinstance(entry, dict) else None
        if isinstance(number, int):
            fake.add(_head_sha_route(number), f"sha-{number}\n")
    return fake.install(monkeypatch)


def _head_sha_route(number: int) -> tuple[str, ...]:
    return ("gh", "pr", "view", str(number), "--json", "headRefOid")


def _reviews_route(number: int) -> tuple[str, ...]:
    return ("gh", "api", f"repos/acme/widgets/pulls/{number}/reviews")


def _threads_route(number: int) -> tuple[str, ...]:
    return ("gh", "review", "view", str(number))


def _thread(tid: str, opener: str, *, resolved: bool = False) -> dict[str, Any]:
    return {
        "id": tid,
        "path": "a.py",
        "line": 4,
        "isResolved": resolved,
        "comments": [{"author": {"login": opener}, "body": "x"}],
    }


@freeze_time(_NOW)
def test_discover_registers_new_author_prs_and_skips_monitored(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = [
        {"number": 1, "title": "a", "body": "plain body"},
        {"number": 2},
        {"number": "3"},
    ]
    fake = helpers.FakeCommands()
    fake.add(_SEARCH, json.dumps(found)).add(_head_sha_route(1), " sha-one \n")
    fake.install(monkeypatch)
    helpers.seed_prs(helpers.make_pr(pr_number=2))

    result = helpers.get("cmd_discover")(helpers.REPO, 3, "/canon/widgets")

    assert result == {**_EMPTY_DISCOVERY, "registered": [1], "skipped": [2]}
    pr = helpers.stored_pr("acme/widgets#1")
    assert (pr.role, pr.last_seen_sha, pr.repo_path) == (
        "author",
        "sha-one",
        "/canon/widgets",
    )
    assert fake.calls[0] == (
        (
            *_SEARCH,
            "--repo",
            helpers.REPO,
            "--author",
            "@me",
            "--state",
            "open",
            "--created",
            ">=2026-10-05",
            "--json",
            "number,title,body",
            "--limit",
            "100",
        ),
        None,
    )
    assert fake.calls[1] == (
        (*_head_sha_route(1), "--jq", ".headRefOid"),
        helpers.REPO,
    )


def test_discover_with_unparseable_search_registers_nothing(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers.FakeCommands().add(_SEARCH, "").install(monkeypatch)

    assert helpers.get("cmd_discover")(helpers.REPO, 7, "/r") == _EMPTY_DISCOVERY


@freeze_time(_NOW)
def test_search_reviewed_prs_excludes_own_and_malformed(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = [
        {"number": 1, "author": {"login": "bob"}},
        {"number": 2, "author": {"login": _ME}},
        {"number": "3", "author": {"login": "bob"}},
        {"number": 4, "author": None},
    ]
    fake = helpers.FakeCommands().add(_SEARCH, json.dumps(found)).install(monkeypatch)

    assert helpers.get("_search_reviewed_prs")(helpers.REPO, 2, _ME) == [1, 4]
    argv = fake.argvs()[0]
    assert argv[argv.index("--reviewed-by") + 1] == "@me"
    assert argv[argv.index("--updated") + 1] == ">=2026-10-06"


@pytest.mark.parametrize(
    ("helper", "route"),
    [
        ("_search_reviewed_prs", _SEARCH),
        ("_our_reviews", _reviews_route(42)),
        ("_our_unresolved_threads", _threads_route(42)),
    ],
)
def test_discovery_queries_tolerate_unparseable_output(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    helper: str,
    route: tuple[str, ...],
) -> None:
    helpers.FakeCommands().add(route, "oops").install(monkeypatch)
    args = (
        (helpers.REPO, 7, _ME)
        if helper == "_search_reviewed_prs"
        else (42, helpers.REPO, _ME)
    )

    assert helpers.get(helper)(*args) == []


def test_our_reviews_filters_by_login_with_jq(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviews = [{"id": 1, "state": "COMMENTED"}]
    fake = helpers.FakeCommands().add(_reviews_route(42), json.dumps(reviews))
    fake.install(monkeypatch)

    assert helpers.get("_our_reviews")(42, helpers.REPO, _ME) == reviews
    assert fake.calls == [
        (
            (*_reviews_route(42), "--jq", '[.[] | select(.user.login=="matt-w")]'),
            None,
        )
    ]


def test_our_unresolved_threads_keeps_only_our_open_threads(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads = [
        _thread("mine", _ME),
        _thread("resolved", _ME, resolved=True),
        _thread("theirs", "bob"),
        {"id": "", "comments": [{"author": _ME}]},
        {"id": "empty", "comments": []},
    ]
    fake = helpers.FakeCommands().add(
        _threads_route(42), json.dumps({"threads": threads})
    )
    fake.install(monkeypatch)

    result = helpers.get("_our_unresolved_threads")(42, helpers.REPO, _ME)

    assert [t["id"] for t in result] == ["mine"]
    assert fake.calls[0][1] == helpers.REPO


def _recovery_fake(monkeypatch: pytest.MonkeyPatch) -> helpers.FakeCommands:
    """Search hits 1-6; each PR's reviews/threads chosen to land in one bucket."""
    fake = helpers.FakeCommands()
    fake.add(("gh", "api", "user"), _ME)
    fake.add(
        _SEARCH,
        json.dumps([{"number": n, "author": {"login": "bob"}} for n in range(1, 7)]),
    )
    approved = [{"state": "COMMENTED", "commit_id": "a"}, {"state": "APPROVED"}]
    fake.add(_reviews_route(3), json.dumps(approved))
    fake.add(_reviews_route(4), json.dumps([{"state": "COMMENTED", "commit_id": "c4"}]))
    fake.add(_threads_route(4), json.dumps({"threads": [_thread("x", "bob")]}))
    fake.add(
        _reviews_route(5), json.dumps([{"state": "COMMENTED", "commit_id": " c5 "}])
    )
    fake.add(_threads_route(5), json.dumps({"threads": [_thread("t5", _ME)]}))
    fake.add(_reviews_route(6), "[]")
    fake.add(_threads_route(6), json.dumps({"threads": [_thread("t6", _ME)]}))
    fake.add(_head_sha_route(6), "head6\n")
    return fake.install(monkeypatch)


def test_recover_reviews_sorts_every_search_hit_into_one_bucket(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _recovery_fake(monkeypatch)
    helpers.seed_prs(
        helpers.make_pr(pr_number=1),
        completed={"acme/widgets#2": {"reason": "approved"}},
    )

    result = helpers.get("cmd_recover_reviews")(helpers.REPO, 7, "/canon/widgets")

    assert result == {
        "recovered": [5, 6],
        "skipped_monitored": [1],
        "skipped_completed": [2],
        "skipped_already_approved": [3],
        "skipped_no_open_threads": [4],
        "repo": helpers.REPO,
    }
    five = helpers.stored_pr("acme/widgets#5")
    assert (five.role, five.last_seen_sha, five.our_threads) == (
        "reviewer",
        "c5",
        ["t5"],
    )
    assert five.thread_status["t5"].line == 4
    assert helpers.stored_pr("acme/widgets#6").last_seen_sha == "head6"
    assert _threads_route(3) not in fake.argvs()


def _marked(body: str) -> str:
    return f"{_MARKER}\n\n{body}"


def test_discover_excludes_marked_body_without_a_head_sha_lookup(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marked = _captured_pr(7, body=_marked(_captured_pr(7)["body"]))
    fake = _discover(monkeypatch, [marked, _captured_pr(8)])

    result = helpers.get("cmd_discover")(helpers.REPO, 3, "/r")

    assert result == {**_EMPTY_DISCOVERY, "registered": [8], "excluded": [7]}
    assert _head_sha_route(7) not in [argv[:6] for argv in fake.argvs()]
    assert helpers.get("load_state")(helpers.REPO).monitored.keys() == {
        "acme/widgets#8"
    }


@pytest.mark.parametrize(
    ("body", "excluded"),
    [
        (f"text\r\n{_MARKER}\r\nmore", True),
        (f"{_MARKER}   \t", True),
        (f"a\n{_MARKER}", True),
        (f"quoted: {_MARKER} inline", False),
        (f"> {_MARKER}", False),
        (f"{_MARKER}x", False),
        ("", False),
    ],
    ids=[
        "crlf",
        "trailing-blanks",
        "last-line",
        "mid-line",
        "quoted",
        "suffix",
        "empty",
    ],
)
def test_body_bucket_matches_whole_marker_lines_only(body: str, excluded: bool) -> None:
    assert helpers.get("_body_bucket")(body) == ("excluded" if excluded else None)


@pytest.mark.parametrize("body", [None, 7, ["x"], {"a": 1}])
def test_body_bucket_non_string_is_unreadable(body: object) -> None:
    assert helpers.get("_body_bucket")(body) == "unreadable"


def test_discover_files_missing_or_null_body_as_unreadable(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = _captured_pr(5)
    del missing["body"]
    fake = _discover(monkeypatch, [missing, _captured_pr(6, body=None)])

    result = helpers.get("cmd_discover")(helpers.REPO, 3, "/r")

    assert result == {**_EMPTY_DISCOVERY, "unreadable": [5, 6]}
    assert not any(argv[:3] == ("gh", "pr", "view") for argv in fake.argvs())
    assert helpers.get("load_state")(helpers.REPO).monitored == {}


def test_discover_logs_repo_and_number_never_the_body(
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    body_text = "BODY-TEXT-THAT-MUST-NOT-LOG"
    _discover(monkeypatch, [_captured_pr(7, body=_marked(body_text))])

    with caplog.at_level("INFO"):
        helpers.get("cmd_discover")(helpers.REPO, 3, "/r")

    assert any(helpers.REPO in r.message and "#7" in r.message for r in caplog.records)
    assert body_text not in caplog.text


def test_discover_skips_a_dropped_pr_and_it_stays_unmonitored(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers.seed_prs(helpers.make_pr(pr_number=9))
    helpers.get("cmd_drop")(9, helpers.REPO)
    helpers.get("cmd_drop")(10, helpers.REPO)  # never monitored: still sticks
    fake = _discover(monkeypatch, [_captured_pr(9), _captured_pr(10)])

    result = helpers.get("cmd_discover")(helpers.REPO, 3, "/r")

    assert result == {**_EMPTY_DISCOVERY, "dropped": [9, 10]}
    assert helpers.get("load_state")(helpers.REPO).monitored == {}
    assert not any(argv[:3] == ("gh", "pr", "view") for argv in fake.argvs())


def test_discover_files_a_register_refusal_under_dropped(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _discover(monkeypatch, [_captured_pr(4)])
    helpers.patch(
        monkeypatch,
        "cmd_register",
        lambda **_: {"registered": False, "dropped": True, "key": "k"},
    )

    result = helpers.get("cmd_discover")(helpers.REPO, 3, "/r")

    assert result == {**_EMPTY_DISCOVERY, "dropped": [4]}


def _unreadable_state() -> None:
    """Make the repo's state path unreadable: a directory where the file goes."""
    helpers.get("state_path_for_repo")(helpers.REPO).mkdir(parents=True)


@pytest.mark.parametrize("command", ["cmd_discover", "cmd_recover_reviews"])
def test_discovery_commands_raise_on_unreadable_state(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    helpers.FakeCommands().add(("gh", "api", "user"), _ME).add(_SEARCH, "[]").install(
        monkeypatch
    )
    _unreadable_state()

    with pytest.raises(IsADirectoryError):
        helpers.get(command)(helpers.REPO, 7, "/r")


def test_recover_reviews_files_a_dropped_pr_under_skipped_completed(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers.seed_prs(helpers.make_pr(pr_number=5))
    helpers.get("cmd_drop")(5, helpers.REPO)
    fake = helpers.FakeCommands().add(("gh", "api", "user"), _ME)
    fake.add(_SEARCH, json.dumps([{"number": 5, "author": {"login": "bob"}}]))
    fake.install(monkeypatch)

    result = helpers.get("cmd_recover_reviews")(helpers.REPO, 7, "/r")

    assert result["skipped_completed"] == [5]
    assert result["recovered"] == []
    assert helpers.get("load_state")(helpers.REPO).monitored == {}


def test_recover_one_review_returns_completed_when_register_refuses(
    review_monitor_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers.get("cmd_drop")(5, helpers.REPO)
    fake = helpers.FakeCommands()
    fake.add(_reviews_route(5), json.dumps([{"state": "COMMENTED", "commit_id": "c5"}]))
    fake.add(_threads_route(5), json.dumps({"threads": [_thread("t5", _ME)]}))
    fake.install(monkeypatch)

    verdict = helpers.get("_recover_one_review")(5, helpers.REPO, "/r", _ME)

    assert verdict == "completed"
    assert helpers.get("load_state")(helpers.REPO).monitored == {}
