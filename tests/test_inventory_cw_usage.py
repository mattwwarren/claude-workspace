"""Offline tests for scripts/inventory_cw_usage.py (RFC 0026 S2, #4418).

Every fixture is a synthetic file under ``tmp_path``. The record shapes (key
names, the undated ``hash`` copies of Claude records, the JavaScript body of a
codex ``exec`` call) were observed in real transcripts; every value is invented.
Nothing here reads the real home or launches a binary.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click
import pytest
from scripts import inventory_cw_usage as inv

import cw
from cw.cli._shell_scan import MAX_NESTING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[1]
_REPORT = _REPO_ROOT / "docs" / "rfc-0026-s2-command-inventory-2026-12.md"
_T1 = "2026-12-21T10:00:00.000Z"
_T2 = "2026-12-21T12:00:00.000Z"
_T3 = "2026-12-21T14:00:00.000Z"
_CLASSES = ("correct the docs", "retain", "investigate", "remove with migration")
_DECOYS = (
    "acmecorp",
    "ACME-4242",
    "/home/decoyuser/acme",
    "sk-decoytoken123456",
    "decoy@example.com",
)
_BUNDLE = inv.Bundle(
    source="test",
    skills=frozenset({"cw-fanout"}),
    commands=frozenset({"review", "session-done"}),
    scripts=frozenset({"scripts/gate_job.py"}),
)


def _leaf(name: str, *options: str) -> click.Command:
    return click.Command(name, params=[click.Option([opt]) for opt in options])


def _group(name: str, *commands: click.Command) -> click.Group:
    return click.Group(name, commands={str(c.name): c for c in commands})


@pytest.fixture
def root() -> click.Group:
    return _group(
        "cw",
        _leaf("status", "--json"),
        _leaf("doctor", "--reap", "--json"),
        _leaf("guard-cwd"),
        _group("dev-queue", _leaf("tasks", "--json"), _leaf("requeue", "--stage")),
        _group("watchdog", _leaf("tick")),
        _group("queue-channel", _leaf("proxy", "--client-id")),
        _group("spawn", _leaf("complete", "--status")),
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _jsonl(path: Path, records: Iterable[object]) -> Path:
    return _write(path, "".join(json.dumps(r) + "\n" for r in records))


def _use(
    call_id: str,
    command: str,
    ts: str | None = _T1,
    *,
    cwd: str = "/work/repo",
    name: str = "Bash",
) -> dict[str, object]:
    tool_input = {"skill": command} if name == "Skill" else {"command": command}
    block = {
        "type": "tool_use",
        "id": call_id,
        "name": name,
        "input": tool_input,
        "caller": {"type": "direct"},
    }
    record: dict[str, object] = {
        "type": "assistant",
        "sessionId": "s",
        "message": {"role": "assistant", "content": [block]},
    }
    if ts is None:
        return {**record, "hash": "h"}
    return {**record, "timestamp": ts, "cwd": cwd}


def _result(
    call_id: str, *, is_error: bool | None = None, ts: str = _T1
) -> dict[str, object]:
    block: dict[str, object] = {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": "out",
    }
    if is_error is not None:
        block["is_error"] = is_error
    return {
        "type": "user",
        "timestamp": ts,
        "message": {"role": "user", "content": [block]},
    }


def _claude(home: Path, name: str, records: Iterable[object]) -> Path:
    return _jsonl(home / ".claude" / "projects" / "p" / name, records)


def _usage(
    home: Path,
    root: click.Command,
    *,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    return inv.usage_report(
        home,
        root,
        _BUNDLE,
        inv.Window(
            inv.parse_time(since) if since else None,
            inv.parse_time(until) if until else None,
        ),
    )


def _labels(root: click.Command, command: str) -> list[str]:
    return [inv.label(root, call.args) for call in inv.cw_calls(command)]


class TestInvocationExtraction:
    @pytest.mark.parametrize(
        ("command", "form"),
        [
            ("cw status", "direct"),
            ("uv run cw status", "uv run"),
            ("uv run --extra mcp cw status", "uv run"),
            ("timeout 60 cw status", "timeout"),
            ("timeout -k 5 60 cw status", "timeout"),
            ("CW_X=1 cw status", "env"),
            ("env CW_X=1 cw status", "env"),
            ("/opt/tools/bin/cw status", "absolute path"),
            ("python3 -m cw status", "python -m"),
            ("bash -c 'cw status'", "nested shell"),
            ("python3 x/gate_job.py run --name a --command 'cw status'", "gate job"),
            ('OUT="$(cw status --json)"; echo "$OUT"', "substitution"),
        ],
    )
    def test_wrapper_forms(self, root: click.Group, command: str, form: str) -> None:
        calls = inv.cw_calls(command)
        assert [inv.label(root, c.args) for c in calls] == ["status"]
        assert form in calls[0].forms

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("cw status && cw doctor --reap", ["status", "doctor"]),
            ("for t in 1 2; do cw dev-queue requeue $t; done", ["dev-queue requeue"]),
            ("if ! cw doctor; then cw status; fi", ["doctor", "status"]),
            ("cw status 2>&1 | head -5", ["status"]),
            ("printf '1\\n' | xargs -n 1 cw dev-queue requeue", ["dev-queue requeue"]),
            ("bash <<'EOF'\ncw status\nEOF\n", ["status"]),
            ("bash -c 'X=$(cw status)'", ["status"]),
            ('echo "a <<EOF b"\ncw status', ["status"]),
            ("echo '<<EOF'\ncw status", ["status"]),
            ("x=$((1<<n))\ncw status", ["status"]),
            ("((x <<= n))\ncw status", ["status"]),
            ("echo $(( (1<<n) + 1 ))\ncw status", ["status"]),
            ("# see <<EOF\ncw status", ["status"]),
            ("true # see <<EOF\ncw status", ["status"]),
            ('git commit -m "handle <<EOF"; echo\ncw status', ["status"]),
            ('echo "\\" <<EOF"\ncw status', ["status"]),
            ("echo ${#x} a#b; cat <<EOF\ncw start\nEOF\ncw status", ["status"]),
            ("cat > f <<\\EOF\ncw start\nEOF\ncw status", ["status"]),
            ("cat > f <<'END-X'\ncw start\nEND-X\ncw status", ["status"]),
            ('cat > f <<"EOF"\ncw start\nEOF\ncw status', ["status"]),
            ("cat > f <<-EOF\n\tcw start\n\tEOF\ncw status", ["status"]),
            ("cat > f <<'EOF'\ncw start\nEOF\ncw status", ["status"]),
            ("cat > f <<E\\OF\ncw start\nEOF\ncw status", ["status"]),
            ("cat > f << 'a b'\ncw start\na b\ncw status", ["status"]),
        ],
    )
    def test_chains(self, root: click.Group, command: str, expected: list[str]) -> None:
        assert _labels(root, command) == expected

    @pytest.mark.parametrize(
        "command",
        [
            'echo "cw start"',
            "git commit -m 'cw status is now quiet'",
            "cat > notes.md <<'EOF'\ncw start\ncw status\nEOF\n",
            "git commit -m \"$(cat <<'EOF'\ndon't use cw status\nEOF\n)\"",
            'git commit -m "$(cat <<\'EOF\'\nrun "a; cw status" first\nEOF\n)"',
            'git commit -m "fix (#1)"; cat > f <<EOF\ncw status\nEOF',
            'echo "$(date) (x"; cat > f <<EOF\ncw status\nEOF',
            "command -v cw",
            "grep -rn cw src",
            "ls src/cw",
        ],
    )
    def test_not_an_invocation(self, command: str) -> None:
        assert inv.cw_calls(command) == []

    def test_commands_after_a_heredoc_are_seen(self, root: click.Group) -> None:
        command = "cat > f <<EOF\ncw start\nEOF\ncw status"
        assert _labels(root, command) == ["status"]

    def test_deep_nesting_is_bounded(self) -> None:
        command = "cw status"
        for _ in range(MAX_NESTING + 1):
            command = f"eval {command}"
        assert len(inv.cw_calls(command)) <= MAX_NESTING + 1

    def test_unterminated_quote_is_counted_not_raised(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        _claude(tmp_path, "a.jsonl", [_use("t1", "cw status 'oops")])
        claude = _usage(tmp_path, root)["sources"]["claude"]
        assert claude["unparsed"] == 1
        assert claude["commands"] == {}


class TestResolution:
    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            (["dev-queue", "tasks", "--json"], "dev-queue tasks"),
            (["dev-queue", "requeue", "ACME-1"], "dev-queue requeue"),
            (["dev-queue"], "dev-queue"),
            (["dev-queue", "--help"], "dev-queue"),
            (["--version"], inv.ROOT_LABEL),
            ([], inv.ROOT_LABEL),
            (["start", "acmecorp"], "start (missing)"),
            (["watch"], "watch (missing)"),
            (["acmecorp"], inv.UNRECOGNIZED),
            (["dev-queue", "acmecorp"], f"dev-queue {inv.UNRECOGNIZED}"),
            (["$name"], inv.VARIABLE),
            (["dev-queue", "$verb"], f"dev-queue {inv.VARIABLE}"),
        ],
    )
    def test_label(self, root: click.Group, args: list[str], expected: str) -> None:
        assert inv.label(root, args) == expected

    def test_a_restored_command_is_not_called_missing(self) -> None:
        assert inv.label(_group("cw", _leaf("start")), ["start"]) == "start"


class TestClaudeReader:
    def test_deduplicates_by_tool_use_id_and_prefers_the_dated_copy(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        _claude(
            tmp_path,
            "a.jsonl",
            [
                _use("t1", "cw status", None),
                _use("t1", "cw status"),
                _use("t1", "cw status"),
            ],
        )
        _claude(tmp_path, "b.jsonl", [_use("t1", "cw status")])
        claude = _usage(tmp_path, root, until=_T2)["sources"]["claude"]
        assert claude["commands"]["status"]["calls"] == 1
        assert claude["commands"]["status"]["sessions"] == 1
        assert claude["undated_calls"] == 0

    def test_a_call_with_no_dated_copy_is_reported_not_counted(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        _claude(tmp_path, "a.jsonl", [_use("t1", "cw status", None)])
        claude = _usage(tmp_path, root)["sources"]["claude"]
        assert claude["undated_calls"] == 1
        assert claude["commands"] == {}

    def test_sessions_count_files_not_calls(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        _claude(tmp_path, "a.jsonl", [_use("t1", "cw status"), _use("t2", "cw status")])
        _claude(tmp_path, "b.jsonl", [_use("t3", "cw status; cw status")])
        stats = _usage(tmp_path, root)["sources"]["claude"]["commands"]["status"]
        assert (stats["calls"], stats["sessions"]) == (4, 2)

    def test_a_call_that_only_names_a_command_is_reported_apart(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        records = [_use("t1", "grep -r 'cw status' ."), _use("t2", "cw status")]
        _claude(tmp_path, "a.jsonl", records)
        _claude(tmp_path, "b.jsonl", [_use("t3", "cw status", _T3)])
        claude = _usage(tmp_path, root, until=_T2)["sources"]["claude"]
        assert claude["mention_only_calls"] == 1
        assert (claude["files"], claude["files_in_window"]) == (2, 1)

    def test_a_worktree_beside_the_repo_is_a_worker(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        cwd = "/x/.worktrees/client/dev-1"
        _claude(tmp_path, "a.jsonl", [_use("t1", "cw status", cwd=cwd)])
        lanes = _usage(tmp_path, root)["sources"]["claude"]["lanes"]
        assert list(lanes) == ["worker"]

    def test_lanes(self, tmp_path: Path, root: click.Group) -> None:
        worker = "/x/.cw/wt/abc/dev-1"
        _claude(tmp_path, "a.jsonl", [_use("t1", "cw status")])
        _claude(tmp_path, "s/subagents/agent-1.jsonl", [_use("t2", "cw status")])
        _claude(tmp_path, "b.jsonl", [_use("t3", "cw status", cwd=worker)])
        _claude(
            tmp_path, "t/subagents/agent-2.jsonl", [_use("t4", "cw status", cwd=worker)]
        )
        report = _usage(tmp_path, root)
        lanes = report["sources"]["claude"]["lanes"]
        assert {k: v["commands"] for k, v in lanes.items()} == {
            "main": {"status": 1},
            "subagent": {"status": 1},
            "worker": {"status": 1},
            "worker subagent": {"status": 1},
        }
        assert ".cw/wt" not in json.dumps(report)

    def test_outcomes(self, tmp_path: Path, root: click.Group) -> None:
        _claude(
            tmp_path,
            "a.jsonl",
            [
                _use("t1", "cw status"),
                _use("t2", "cw status"),
                _use("t3", "cw status"),
                _use("t4", "cw status"),
                _result("t1", is_error=False),
                _result("t2", is_error=True),
                _result("t4"),
            ],
        )
        stats = _usage(tmp_path, root)["sources"]["claude"]["commands"]["status"]
        assert stats["call_ok"] == 2
        assert stats["call_errored"] == 1
        assert stats["no_result"] == 1

    def test_window_is_inclusive_of_since_and_exclusive_of_until(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        _claude(
            tmp_path,
            "a.jsonl",
            [
                _use("t1", "cw status", _T1),
                _use("t2", "cw doctor", _T2),
                _use("t3", "cw guard-cwd", _T3),
            ],
        )
        claude = _usage(tmp_path, root, since=_T2, until=_T3)["sources"]["claude"]
        assert set(claude["commands"]) == {"doctor"}
        assert claude["records"] == 1
        assert claude["first"] == claude["last"] == "2026-12-21T12:00Z"

    def test_result_after_until_leaves_the_call_unresolved(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        records = [_use("t1", "cw status"), _result("t1", is_error=True, ts=_T3)]
        _claude(tmp_path, "a.jsonl", records)
        claude = _usage(tmp_path, root, until=_T2)["sources"]["claude"]
        assert claude["commands"]["status"]["no_result"] == 1

    def test_malformed_lines_are_counted(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        path = _claude(tmp_path, "a.jsonl", [_use("t1", "cw status")])
        path.write_text(path.read_text() + '{"bad\n[1]\n', encoding="utf-8")
        claude = _usage(tmp_path, root)["sources"]["claude"]
        assert claude["skipped_lines"] == 2
        assert claude["commands"]["status"]["calls"] == 1

    def test_records_of_an_unexpected_shape_are_tolerated(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        no_input = _use("t1", "x")
        no_input["message"] = {
            "content": ["text", {"type": "tool_use", "id": "t1", "name": "Bash"}]
        }
        bad_time = {**_use("t2", "cw status"), "timestamp": "soon"}
        _claude(tmp_path, "a.jsonl", [no_input, bad_time, _use("t3", "cw doctor")])
        claude = _usage(tmp_path, root)["sources"]["claude"]
        assert list(claude["commands"]) == ["doctor"]
        assert claude["undated_calls"] == 1

    def test_skill_and_typed_slash_counts_name_packaged_only(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        typed = {
            "type": "user",
            "uuid": "u1",
            "timestamp": _T1,
            "message": {
                "role": "user",
                "content": "<command-message>review</command-message>\n"
                "<command-name>/review</command-name>",
            },
        }
        _claude(
            tmp_path,
            "a.jsonl",
            [
                _use("t1", "cw-fanout", name="Skill"),
                _use("t2", "acmecorp", name="Skill"),
                typed,
                typed,
                {
                    **typed,
                    "uuid": "u2",
                    "message": {"content": "<command-name>/acmecorp</command-name>"},
                },
            ],
        )
        claude = _usage(tmp_path, root)["sources"]["claude"]
        assert claude["skill_calls"] == {"cw-fanout": 1}
        assert claude["skill_calls_other"] == 1
        assert claude["typed_slash"] == {"review": 1}


def _codex_call(call_id: str, source: str, ts: str = _T1) -> dict[str, object]:
    return {
        "timestamp": ts,
        "type": "response_item",
        "payload": {
            "type": "custom_tool_call",
            "id": "x",
            "status": "completed",
            "call_id": call_id,
            "name": "exec",
            "input": source,
        },
    }


class TestCodexReader:
    @pytest.mark.parametrize(
        "source",
        [
            'text(await tools.exec_command({cmd:"cw status"}))\n',
            "text(await tools.exec_command({cmd:'cw status',yield_time_ms:9}))\n",
            "text((await tools.exec_command({cmd:`cw status` })).output)\n",
            'await eval(load("run"))(`cw status`)\n',
            'text(await tools.exec_command({cmd:eval(load("q"))(`cw status`)}))\n',
            'text(await tools.exec_command({"cmd":"echo \\"a\\"; cw status"}))\n',
        ],
    )
    def test_extracts_cmd(self, tmp_path: Path, root: click.Group, source: str) -> None:
        _jsonl(tmp_path / ".codex/sessions/2026/a.jsonl", [_codex_call("c1", source)])
        codex = _usage(tmp_path, root)["sources"]["codex"]
        assert codex["commands"]["status"]["calls"] == 1
        assert codex["unextracted"] == 0

    def test_function_call_shell_form(self, tmp_path: Path, root: click.Group) -> None:
        def call(call_id: str, arguments: object) -> dict[str, object]:
            return {
                "timestamp": _T1,
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "shell",
                    "call_id": call_id,
                    "arguments": json.dumps(arguments),
                },
            }

        records = [
            call("c1", {"command": ["bash", "-lc", "cw status"]}),
            call("c2", {"cmd": "cw doctor"}),
            call("c3", {"session_id": 3}),
            call("c4", ["cw status"]),
            {"timestamp": _T1, "payload": {"type": "message", "arguments": "{"}},
        ]
        _jsonl(tmp_path / ".codex/archived_sessions/a.jsonl", records)
        codex = _usage(tmp_path, root)["sources"]["codex"]
        assert set(codex["commands"]) == {"status", "doctor"}
        assert codex["unextracted"] == 0

    def test_unreadable_function_arguments_are_counted(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        payload = {"type": "function_call", "call_id": "c1", "arguments": "{"}
        record = {"timestamp": _T1, "payload": payload}
        _jsonl(tmp_path / ".codex/sessions/a.jsonl", [record])
        assert _usage(tmp_path, root)["sources"]["codex"]["unextracted"] == 1

    def test_unextractable_and_unrelated_calls(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        records = [
            _codex_call("c1", 'await tools.exec_command({cmd:load("q")})'),
            _codex_call("c2", 'await tools.web__run({q:"cw status"})'),
            _codex_call("c3", 'await tools.exec_command({cmd:"cw doctor"})', _T3),
        ]
        _jsonl(tmp_path / ".codex/sessions/a.jsonl", records)
        codex = _usage(tmp_path, root, until=_T2)["sources"]["codex"]
        assert codex["unextracted"] == 1
        assert codex["commands"] == {}


class TestCoverage:
    def test_missing_sources_are_not_zero_usage(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        report = _usage(tmp_path, root)
        for source in report["sources"].values():
            assert source == {"status": inv.NOT_FOUND}

    def test_present_but_unread_opencode_is_not_sampled(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        (tmp_path / ".local/share/opencode").mkdir(parents=True)
        opencode = _usage(tmp_path, root)["sources"]["opencode"]
        assert opencode == {"status": inv.NOT_SAMPLED}

    def test_unreadable_source_is_counted(
        self, tmp_path: Path, root: click.Group, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _claude(tmp_path, "a.jsonl", [_use("t1", "cw status")])

        def refuse(*_args: object, **_kwargs: object) -> object:
            raise PermissionError

        monkeypatch.setattr(Path, "open", refuse)
        claude = _usage(tmp_path, root)["sources"]["claude"]
        assert claude["unreadable_files"] == 1

    def test_typed_history(self, tmp_path: Path, root: click.Group) -> None:
        ms = int(inv.parse_time(_T1).timestamp() * 1000)
        late = int(inv.parse_time(_T3).timestamp() * 1000)
        _jsonl(
            tmp_path / ".claude/history.jsonl",
            [
                {"display": "/review 12", "timestamp": ms},
                {"display": "/acmecorp", "timestamp": ms},
                {"display": "/review late", "timestamp": late},
                {"display": "hello", "timestamp": ms},
                {"display": "/review undated"},
            ],
        )
        _jsonl(
            tmp_path / ".codex/history.jsonl",
            [
                {"session_id": "s", "ts": ms // 1000, "text": "$cw-fanout go"},
                {"session_id": "s", "ts": ms // 1000, "text": "$acmecorp go"},
            ],
        )
        sources = _usage(tmp_path, root, until=_T2)["sources"]
        assert sources["claude history"]["typed_slash"] == {"review": 1}
        assert sources["claude history"]["records"] == 3
        assert sources["codex history"]["typed_slash"] == {"cw-fanout": 1}

    def test_shell_history_is_marked_undated(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        _write(tmp_path / ".bash_history", "cw status\nls\ncw 'x\n")
        _write(tmp_path / ".zsh_history", ": 1766000000:0;cw doctor\n")
        shell = _usage(tmp_path, root, until=_T1)["sources"]["shell history"]
        assert shell["commands"] == {"doctor": 1, "status": 1}
        assert shell["unparsed"] == 1
        assert shell["windowed"] is False

    def test_host_callers(self, tmp_path: Path, root: click.Group) -> None:
        _write(
            tmp_path / ".config/systemd/user/a.service",
            "[Service]\nExecStart=/home/decoyuser/bin/cw watchdog tick\n",
        )
        _write(
            tmp_path / ".claude/settings.json",
            json.dumps({"hooks": {"X": [{"command": "cw guard-cwd"}]}}),
        )
        report = _usage(tmp_path, root)
        host = report["host_callers"]
        assert host["systemd user units"] == {
            "files": 1,
            "commands": {"watchdog tick": 1},
        }
        assert host["claude settings"]["commands"] == {"guard-cwd": 1}
        assert host["launchd agents"] == {"status": inv.NOT_FOUND}
        assert host["cron"] == {"status": inv.NOT_SAMPLED}
        assert "decoyuser" not in json.dumps(report)


def _docs(repo: Path, root: click.Command, readme: str) -> dict[str, Any]:
    _write(repo / "README.md", readme)
    return inv.docs_report(repo, root, _BUNDLE)


def _refs(findings: Sequence[dict[str, Any]]) -> list[tuple[str, int]]:
    return [(f["ref"], f["line"]) for f in findings]


class TestDocsScan:
    def test_fences_and_spans_are_checked(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        text = (
            "# T\n"
            "Use `cw start` then `cw dev-queue tasks`.\n"
            "```bash\n"
            "cw dev-queue inspect\n"
            "cw doctor --reap --nope\n"
            "cw status \\\n"
            "  --bogus\n"
            "```\n"
        )
        report = _docs(tmp_path, root, text)
        assert _refs(report["unknown_commands"]) == [
            ("cw start", 2),
            ("cw dev-queue inspect", 4),
        ]
        assert _refs(report["unknown_options"]) == [
            ("cw doctor --nope", 5),
            ("cw status --bogus", 6),
        ]

    @pytest.mark.parametrize(
        "span", ['cw status "a; b" --bogus', "cw status <a|b> --bogus"]
    )
    def test_an_option_after_an_operand_is_checked(
        self, tmp_path: Path, root: click.Group, span: str
    ) -> None:
        report = _docs(tmp_path, root, f"`{span}`\n")
        assert _refs(report["unknown_options"]) == [("cw status --bogus", 1)]

    def test_the_inventory_does_not_scan_its_own_report(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        _write(tmp_path / "docs/rfc-0026-s2-x.md", "`cw start`\n")
        assert _docs(tmp_path, root, "x\n")["unknown_commands"] == []
        assert _callers(tmp_path, root)["commands"] == {}

    def test_a_quoted_command_inside_a_span_is_checked(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        report = _docs(tmp_path, root, '`pgrep -f "cw daemon" && echo "yes"`\n')
        assert _refs(report["unknown_commands"]) == [("cw daemon", 1)]

    def test_a_span_wrapped_over_two_lines_is_checked(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        report = _docs(tmp_path, root, "see `cw dev-queue\ninspect` now\n")
        assert _refs(report["unknown_commands"]) == [("cw dev-queue inspect", 1)]

    @pytest.mark.parametrize(
        "text",
        [
            "plain cw passes the flag\n",
            "`cw` passes the flag\n",
            "`cw dev-queue requeue - `\n",
            "`cw dev-queue TICKET`\n",
            "`cw dev-queue <verb>`\n",
            "`cw spawn complete ID --status shipped`\n",
            "`cw status --help`\n",
            "`cw status; other --flag`\n",
            "`cw status 'a --flag'`\n",
            "`src/cw regress`\n",
            "`pytest --cov=cw --cov=x`\n",
        ],
    )
    def test_not_reported(self, tmp_path: Path, root: click.Group, text: str) -> None:
        report = _docs(tmp_path, root, text)
        assert report["unknown_commands"] == []
        assert report["unknown_options"] == []

    def test_unpackaged_slash_commands_and_scripts(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        text = (
            "`/review` `/cw-fanout` `/nope 12` prose /never `a/path` `/tmp/x`\n"
            "`$HOME/.claude/scripts/gate_job.py` `~/.claude/scripts/gone.py`\n"
        )
        report = _docs(tmp_path, root, text)
        assert _refs(report["unpackaged_slash_commands"]) == [("/nope", 1)]
        assert _refs(report["unpackaged_scripts"]) == [("scripts/gone.py", 2)]

    def test_retired_names_absent_from_the_tree(self, tmp_path: Path) -> None:
        report = _docs(tmp_path, _group("cw", _leaf("done")), "x\n")
        assert report["retired_and_missing"] == ["start", "bg", "resume", "watch"]

    def test_file_groups(self, tmp_path: Path, root: click.Group) -> None:
        _write(tmp_path / "docs/linked.md", "`cw bg`\n")
        _write(tmp_path / "docs/adr/0001.md", "`cw done`\n")
        _write(tmp_path / "docs/unlinked.md", "`cw watch`\n")
        _write(tmp_path / "docs/rfcs/0001.md", "`cw resume`\n")
        _write(tmp_path / ".claude/commands/x.md", "`cw start`\n")
        text = (
            "[a](docs/linked.md#top) [b](docs/adr/) [c](https://x.test/y.md) "
            "[d](docs/missing.md)\n"
        )
        report = _docs(tmp_path, root, text)
        found = {f["ref"]: f["group"] for f in report["unknown_commands"]}
        assert found == {
            "cw bg": "readme-linked",
            "cw done": "readme-linked directory",
            "cw watch": "unlinked docs",
            "cw start": "packaged",
        }
        assert report["broken_readme_links"] == ["docs/missing.md"]
        assert report["files_scanned"]["readme"] == 1


_CLEAN_PAGE = "# Page\n"


def _check(repo: Path, root: click.Command, page: str, text: str) -> dict[str, Any]:
    """``check_report`` for a repo whose other pages are clean."""
    for rel in (*inv.STRICT_PAGES, *inv.LINKED_PAGES):
        _write(repo / rel, _CLEAN_PAGE)
    _write(repo / page, text)
    return inv.check_report(repo, root, _BUNDLE)


def _found(report: dict[str, Any]) -> dict[str, list[Any]]:
    return {kind: found for kind, found in report.items() if found}


class TestCheck:
    def test_clean_pages_have_no_finding(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        report = _check(tmp_path, root, "README.md", "# T\n`cw status --json`\n")
        assert set(report) == {
            "missing_pages",
            "broken_links",
            "unknown_commands",
            "unknown_options",
            "unpackaged",
            "bad_examples",
        }
        assert _found(report) == {}

    @pytest.mark.parametrize("page", ["docs/recipes.md", "ARCHITECTURE.md"])
    def test_a_missing_page_is_reported(
        self, tmp_path: Path, root: click.Group, page: str
    ) -> None:
        _check(tmp_path, root, "README.md", _CLEAN_PAGE)
        (tmp_path / page).unlink()
        report = inv.check_report(tmp_path, root, _BUNDLE)
        assert _found(report) == {"missing_pages": [page]}

    @pytest.mark.parametrize("page", ["docs/recipes.md", "docs/operator-channel.md"])
    @pytest.mark.parametrize(
        "target",
        ["gone.md", "INSTALL.md#gone", "#gone", "../README.md#page-1", "#in-a-fence"],
    )
    def test_a_broken_link_is_reported(
        self, tmp_path: Path, root: click.Group, page: str, target: str
    ) -> None:
        text = f"# T\n```\n# In a fence\n```\n[`x`]({target})\n"
        report = _check(tmp_path, root, page, text)
        assert _found(report) == {
            "broken_links": [{"ref": target, "file": page, "line": 5}]
        }

    @pytest.mark.parametrize(
        "target",
        [
            "INSTALL.md",
            "INSTALL.md#page",
            "../README.md#page",
            "#a-b_c-x-1",
            "#same",
            "#same-1",
            "https://x.test/y.md#z",
            "../config/a.json#L3",
        ],
    )
    def test_a_good_link_is_not_reported(
        self, tmp_path: Path, root: click.Group, target: str
    ) -> None:
        _write(tmp_path / "config/a.json", "{}")
        text = f"# T\n## A-b_c (`x`, #1)\n## Same\n## Same\n[x]({target})\n"
        assert _found(_check(tmp_path, root, "docs/recipes.md", text)) == {}

    def test_a_link_in_code_is_not_a_link(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        text = "# T\n`[x](gone.md)`\n```\n[x](gone.md)\n```\n"
        assert _found(_check(tmp_path, root, "README.md", text)) == {}

    @pytest.mark.parametrize("page", ["docs/INSTALL.md", "docs/dispatch-runbook.md"])
    def test_unknown_commands_and_options_on_both_page_sets(
        self, tmp_path: Path, root: click.Group, page: str
    ) -> None:
        report = _check(tmp_path, root, page, "`cw start` `cw status --nope`\n")
        assert _found(report) == {
            "unknown_commands": [{"ref": "cw start", "file": page, "line": 1}],
            "unknown_options": [{"ref": "cw status --nope", "file": page, "line": 1}],
        }

    def test_allowlisted_prose_is_not_a_command(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        page = "config/CONFIG_REFERENCE.md"
        text = "`x` cw never fails: `the cw deployment`, `cw does it`\n"
        assert _found(_check(tmp_path, root, page, text)) == {}

    def test_unpackaged_names_are_checked_on_strict_pages_only(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        text = "`/nope` `/ship-it` `/review` `~/.claude/scripts/gone.py`\n"
        page = "docs/command-reference.md"
        report = _check(tmp_path, root, page, text)
        assert _found(report) == {
            "unpackaged": [
                {"ref": "/nope", "file": page, "line": 1},
                {"ref": "scripts/gone.py", "file": page, "line": 1},
            ]
        }
        linked = _check(tmp_path / "b", root, "docs/operator-channel.md", text)
        assert _found(linked) == {}

    @pytest.mark.parametrize(
        ("language", "body", "error"),
        [
            ("yaml", "clients:\n  demo:\n    bogus: 1", "bogus"),
            ("yaml", "per_client_ceiling:\n  demo: many", "per_client_ceiling"),
            ("yaml", "per_client_ceiling:\n  demo: 1\nother: 1", "unrecognized shape"),
            ("yaml", "- a", "unrecognized shape"),
            ("yaml", "a: [", "not valid YAML"),
            ("yaml", "pr:\n  auto_merge: never", "pr.auto_merge is not a boolean"),
            ("yaml", "pr: false", "pr.auto_merge is not a boolean"),
            ("json", "<<<X\n{}", "not valid JSON"),
            (
                "json",
                '{"mcpServers": {"q": {"command": "cw", "args": ["gone", "x"]}}}',
                "cw gone",
            ),
            (
                "json",
                '{"mcpServers": {"q": {"command": "cw", '
                '"args": ["queue-channel", "proxy", "--client-idd=demo"]}}}',
                "unknown option cw queue-channel proxy --client-idd",
            ),
        ],
    )
    def test_a_bad_example_is_reported(
        self,
        tmp_path: Path,
        root: click.Group,
        language: str,
        body: str,
        error: str,
    ) -> None:
        text = f"# T\n\n```{language}\n{body}\n```\n"
        found = _found(_check(tmp_path, root, "docs/recipes.md", text))
        assert list(found) == ["bad_examples"]
        (example,) = found["bad_examples"]
        assert (example["file"], example["line"]) == ("docs/recipes.md", 4)
        assert error in example["ref"]
        linked = _check(tmp_path / "b", root, "docs/operator-channel.md", text)
        assert _found(linked) == {}

    @pytest.mark.parametrize(
        ("language", "body"),
        [
            ("yaml", "clients:\n  demo:\n    workspace_path: /path/to/demo"),
            ("yaml", "per_client_ceiling:\n  demo: 1"),
            ("yaml", "  pr:\n    auto_merge: false"),
            (
                "json",
                '{"mcpServers": {"q": {"command": "cw", '
                '"args": ["queue-channel", "proxy", "--client-id", "demo"]}, '
                '"r": {"command": "other", "args": ["gone"]}}}',
            ),
            ("json", '["any", "json"]'),
            ("text", "a: ["),
            ("", "a: ["),
        ],
    )
    def test_a_good_example_is_not_reported(
        self, tmp_path: Path, root: click.Group, language: str, body: str
    ) -> None:
        text = f"# T\n\n```{language}\n{body}\n```\n"
        assert _found(_check(tmp_path, root, "docs/recipes.md", text)) == {}


def _callers(repo: Path, root: click.Command) -> dict[str, Any]:
    return inv.callers_report(repo, root)


class TestCallersScan:
    @pytest.mark.parametrize(
        ("path", "kind"),
        [
            (".claude/commands/x.md", "skill"),
            (".claude/skills/x/SKILL.md", "skill"),
            (".pre-commit-config.yaml", "hook"),
            (".github/workflows/ci.yml", "ci"),
            ("scripts/x.sh", "source"),
            ("docs/dispatch-runbook.md", "recovery"),
            ("docs/events.md", "docs"),
            ("README.md", "docs"),
        ],
    )
    def test_text_kinds(
        self, tmp_path: Path, root: click.Group, path: str, kind: str
    ) -> None:
        _write(tmp_path / path, "```\ncw status\n```\n")
        commands = _callers(tmp_path, root)["commands"]
        assert commands == {"status": {kind: [f"{path}:2"]}}

    @pytest.mark.parametrize(
        ("path", "kind"),
        [
            ("src/cw/spawn_hooks.py", "hook"),
            ("src/cw/watchdog.py", "service"),
            ("src/cw/reconcile/x.py", "recovery"),
            ("src/cw/other.py", "source"),
        ],
    )
    def test_python_kinds(
        self, tmp_path: Path, root: click.Group, path: str, kind: str
    ) -> None:
        _write(tmp_path / path, 'X = "cw status"\n')
        commands = _callers(tmp_path, root)["commands"]
        assert commands == {"status": {kind: [f"{path}:1"]}}

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ('X = "Run cw dev-queue tasks now"', "dev-queue tasks"),
            ('X = ["cw", "dev-queue", "tasks", "--json"]', "dev-queue tasks"),
            ('X = [sys.executable, "-m", "cw", "status"]', "status"),
            ('cw = shutil.which("cw")\nX = [cw, "doctor", "--json"]', "doctor"),
            (
                'X = {"command": "cw", "args": ["queue-channel", "proxy"]}',
                "queue-channel proxy",
            ),
            ('X = f"ExecStart={cw_path} watchdog tick\\n"', "watchdog tick"),
            (
                'X = (f"<string>{cw_path}</string>\\n"\n'
                '     "<string>watchdog</string>\\n<string>tick</string>")',
                "watchdog tick",
            ),
            ('X = f"cw start {name}"', "start (missing)"),
            (
                'X = run_cw_cli(tree, ["dev-queue", "tasks", "-c", c])',
                "dev-queue tasks",
            ),
        ],
    )
    def test_python_forms(
        self, tmp_path: Path, root: click.Group, source: str, expected: str
    ) -> None:
        _write(tmp_path / "src/cw/a.py", source + "\n")
        assert list(_callers(tmp_path, root)["commands"]) == [expected]

    @pytest.mark.parametrize(
        "source",
        [
            'X = dev_queue_command("requeue", task)',
            "X = dev_queue_command(REQUEUE_VERB, task)",
        ],
    )
    def test_recovery_recipe_builder(
        self, tmp_path: Path, root: click.Group, source: str
    ) -> None:
        _write(tmp_path / "src/cw/names.py", 'REQUEUE_VERB: Final = "requeue"\n')
        _write(tmp_path / "src/cw/a.py", source + "\n")
        report = _callers(tmp_path, root)
        assert report["commands"] == {
            "dev-queue requeue": {"recovery": ["src/cw/a.py:1"]}
        }
        assert report["dynamic_argv"] == []

    def test_named_constant_in_an_fstring(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        source = 'GUARD = "guard-cwd"\nX = f"cw {GUARD}"\n'
        _write(tmp_path / "src/cw/a.py", source)
        commands = _callers(tmp_path, root)["commands"]
        assert commands == {"guard-cwd": {"source": ["src/cw/a.py:2"]}}

    def test_json_mcp_server(self, tmp_path: Path, root: click.Group) -> None:
        server = {"command": "cw", "args": ["queue-channel", "proxy", "--client-id"]}
        _write(
            tmp_path / "config/a.mcp.json.example",
            json.dumps({"mcpServers": {"q": server}}),
        )
        commands = _callers(tmp_path, root)["commands"]
        assert commands == {
            "queue-channel proxy": {"service": ["config/a.mcp.json.example:1"]}
        }

    def test_not_callers(self, tmp_path: Path, root: click.Group) -> None:
        _write(
            tmp_path / "src/cw/a.py",
            '"""Docs name cw status."""\n# cw doctor\nX = "the cw dev-queue row"\n',
        )
        _write(tmp_path / "scripts/x.sh", "# cw doctor\n")
        _write(tmp_path / "tests/test_x.py", 'X = "cw status"\n')
        _write(tmp_path / "docs/rfcs/0001.md", "`cw status`\n")
        _write(tmp_path / "CHANGELOG.md", "`cw status`\n")
        _write(tmp_path / "README.md", "`cw dev-queue` is a group\n")
        assert _callers(tmp_path, root)["commands"] == {}

    def test_nested_checkouts_are_not_callers(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        nested = tmp_path / ".claude/worktrees/x"
        _write(nested / "src/cw/a.py", 'X = "cw status"\n')
        _write(nested / "README.md", "`cw status`\n")
        assert _callers(tmp_path, root)["commands"] == {}

    def test_dynamic_argv_is_listed_for_a_hand_check(
        self, tmp_path: Path, root: click.Group
    ) -> None:
        _write(tmp_path / "src/cw/a.py", 'X = ["cw", "dev-queue", verb]\n')
        report = _callers(tmp_path, root)
        assert report["commands"] == {}
        assert report["dynamic_argv"] == ["src/cw/a.py:1"]

    def test_leaves_without_a_caller(self, tmp_path: Path, root: click.Group) -> None:
        _write(tmp_path / "README.md", "`cw status`\n")
        report = _callers(tmp_path, root)
        assert "doctor" in report["without_caller"]
        assert "status" in report["docs_only"]
        assert "dev-queue" not in report["without_caller"]


class TestBundle:
    def test_source_tree_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(inv, "load_bundle", lambda: None)
        _write(tmp_path / ".claude/skills/a/SKILL.md", "x")
        _write(tmp_path / ".claude/commands/b.md", "x")
        _write(tmp_path / ".claude/commands/own.md", "---\nproject-scope: true\n---\n")
        _write(tmp_path / ".claude/scripts/c.py", "x")
        _write(tmp_path / ".claude/scripts/private.py", "x")
        _write(tmp_path / "scripts/excluded-scripts.txt", "private.py\n")
        assert inv.read_bundle(tmp_path) == inv.Bundle(
            source="source tree",
            skills=frozenset({"a"}),
            commands=frozenset({"b"}),
            scripts=frozenset({"scripts/c.py"}),
        )

    def test_packaged_bundle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.skills_bundle import BundleAsset, SkillsBundle

        assets = tuple(
            BundleAsset(relpath=rel, entry=rel, source=tmp_path)
            for rel in ("skills/a", "commands/b.md", "scripts/c.py", "agents/d.md")
        )
        bundle = SkillsBundle(assets=assets, project_scoped=0, excluded_scripts=0)
        monkeypatch.setattr(inv, "load_bundle", lambda: bundle)
        assert inv.read_bundle(tmp_path) == inv.Bundle(
            source="installed wheel",
            skills=frozenset({"a"}),
            commands=frozenset({"b"}),
            scripts=frozenset({"scripts/c.py"}),
        )


class TestPrivacy:
    def test_no_reader_leaks_a_decoy(self, tmp_path: Path, root: click.Group) -> None:
        blob = " ".join(_DECOYS)
        ms = int(inv.parse_time(_T1).timestamp() * 1000)
        _claude(
            tmp_path,
            "ACME-4242.jsonl",
            [
                _use("t1", f"cw status {blob}", cwd=_DECOYS[2]),
                _use("t2", f"cw acmecorp {blob}"),
                _use("t3", f"cw dev-queue ACME-4242; cw start {blob}"),
                _use("t4", f"cw status '{blob}"),
                _use("t5", "acmecorp", name="Skill"),
            ],
        )
        _jsonl(
            tmp_path / ".codex/sessions/a.jsonl",
            [
                _codex_call("c1", f"tools.exec_command({{cmd:`cw status {blob}`}})"),
                _codex_call("c2", f"tools.exec_command({{cmd:`cw acmecorp {blob}`}})"),
            ],
        )
        _jsonl(
            tmp_path / ".claude/history.jsonl",
            [{"display": f"/acmecorp {blob}", "timestamp": ms}],
        )
        _jsonl(
            tmp_path / ".codex/history.jsonl",
            [{"ts": ms // 1000, "text": f"/acmecorp {blob}"}],
        )
        _write(tmp_path / ".bash_history", f"cw acmecorp {blob}\n")
        _write(tmp_path / ".claude/settings.json", json.dumps({"x": f"cw {blob}"}))
        report = _usage(tmp_path, root)
        assert report["sources"]["claude"]["commands"]["status"]["calls"] == 1
        commands = report["sources"]["claude"]["commands"]
        assert commands[inv.UNRECOGNIZED]["calls"] == 1
        assert commands[f"dev-queue {inv.UNRECOGNIZED}"]["calls"] == 1
        text = json.dumps(report)
        assert [d for d in (*_DECOYS, str(tmp_path)) if d in text] == []


class TestCli:
    def test_usage_prints_one_json_object(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _claude(tmp_path, "a.jsonl", [_use("t1", "cw doctor"), _use("t2", "ls", _T3)])
        argv = ["usage", "--home", str(tmp_path), "--until", "2026-12-21T12:00:00Z"]
        assert inv.main(argv) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["sources"]["claude"]["records"] == 1
        assert out["cw_version"]
        assert out["command_tree"] in {"installed", "source tree"}
        assert out["until"] == "2026-12-21T12:00Z"

    @pytest.mark.parametrize("name", ["docs", "callers"])
    def test_repo_scans(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
    ) -> None:
        _write(tmp_path / "README.md", "`cw doctor`\n")
        assert inv.main([name, "--repo", str(tmp_path)]) == 0
        out = capsys.readouterr().out
        assert json.loads(out)["cw_version"]
        assert str(tmp_path) not in out

    @pytest.mark.parametrize(
        ("text", "code"), [("`cw doctor`\n", 0), ("`cw start`\n", 1)]
    )
    def test_check_exits_1_on_any_finding(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str, code: int
    ) -> None:
        for rel in (*inv.STRICT_PAGES, *inv.LINKED_PAGES):
            _write(tmp_path / rel, _CLEAN_PAGE)
        _write(tmp_path / "README.md", text)
        assert inv.main(["check", "--repo", str(tmp_path)]) == code
        out = json.loads(capsys.readouterr().out)
        assert len(out["unknown_commands"]) == code
        assert out["cw_version"]

    @pytest.mark.parametrize(
        ("location", "expected"),
        [
            ("/venv/lib/python3.13/site-packages/cw/__init__.py", "installed"),
            ("/repo/src/cw/__init__.py", "source tree"),
        ],
    )
    def test_says_which_command_tree_was_used(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        location: str,
        expected: str,
    ) -> None:
        monkeypatch.setattr(cw, "__file__", location)
        assert inv.main(["usage", "--home", str(tmp_path)]) == 0
        assert json.loads(capsys.readouterr().out)["command_tree"] == expected

    def test_a_time_without_a_zone_is_utc(self) -> None:
        assert inv.parse_time("2026-12-21T10:00:00") == inv.parse_time(_T1)


class TestCommittedReport:
    """Shape only: the live docs it describes will be corrected by A3."""

    def _text(self) -> str:
        return _REPORT.read_text(encoding="utf-8")

    def test_names_the_five_missing_commands(self) -> None:
        text = self._text()
        missing = [c for c in inv.RETIRED if f"`cw {c}`" not in text]
        assert missing == []

    def test_every_candidate_has_one_class(self) -> None:
        section = self._text().split("\n## Classification", 1)[1].split("\n## ", 1)[0]
        entries = re.split(r"^### ", section, flags=re.MULTILINE)[1:]
        assert len(entries) >= len(inv.RETIRED)
        for entry in entries:
            classes = re.findall(r"^- Class: ([a-z ]+)$", entry, flags=re.MULTILINE)
            assert len(classes) == 1, entry.splitlines()[0]
            assert classes[0] in _CLASSES, entry.splitlines()[0]
            assert "\n- Owner: " in entry, entry.splitlines()[0]

    @pytest.mark.parametrize(
        "pattern",
        [
            r"/home/",
            r"/Users/",
            r"[\w.+-]+@[\w-]+\.[a-z]{2,}",
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}",
            r"\bsk-[A-Za-z0-9]{8,}",
            r"\bghp_[A-Za-z0-9]{8,}",
        ],
    )
    def test_carries_no_identifier(self, pattern: str) -> None:
        assert re.findall(pattern, self._text()) == []
