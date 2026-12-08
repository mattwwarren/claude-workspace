"""Transcript and sentinel parsing for ``cw queue peek``.

Walks a claude-jsonl transcript (or an opencode log) for first/last activity
timestamps, the last ``AUTO_DEV_RESULT`` sentinel, the sentinel PR, the
unverified ``gh pr create`` PR candidate and the usage-limit signal. Reads only
the file it is given.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from cw._transcript import subagent_transcript_paths
from cw._util import _iter_tool_result_text
from cw.auto_dev_result import AutoDevResult, parse_last_block
from cw.cli._shell_scan import basename, command_matches
from cw.exceptions import USAGE_LIMIT_RE
from cw.opencode_runner import parse_last_sentinel
from cw.pr_hydrate import _PR_URL_RE

if TYPE_CHECKING:
    from pathlib import Path


def _newest_subagent_ts(project_dir: Path, claude_session_id: str | None) -> str | None:
    """Return the newest content-based last-activity ts across one parent
    session's subagent transcripts, or None (#2028).

    Reuses ``parse_transcript`` per child so the result inherits its
    away_summary immunity (only ``entry_type == "assistant"`` counts) — no
    separate parser needed. ISO-8601 timestamp strings sort correctly
    lexicographically, matching the comparison idiom already used elsewhere
    in this module.
    """
    if claude_session_id is None:
        return None
    newest: str | None = None
    for child in subagent_transcript_paths(project_dir, claude_session_id):
        child_ts = parse_transcript(child).get("last_asst_ts")
        if child_ts is not None and (newest is None or child_ts > newest):
            newest = child_ts
    return newest


def _scan_assistant_content(contents: list[Any]) -> tuple[AutoDevResult | None, bool]:
    """Scan one assistant message's content blocks.

    Returns ``(sentinel, usage_limit_detected)`` — the last real
    ``AutoDevResult`` in each text block (the last block of a chunk that quotes
    several wins, #2577), or None, and whether any text block matched
    :data:`USAGE_LIMIT_RE`. An unusable (``BlockedResult``) block is ignored
    here, so it never replaces an earlier valid sentinel. Usage-limit
    detection is independent of sentinel framing — it scans every text block
    regardless of whether it is wrapped in a ``<<<AUTO_DEV_RESULT`` marker.
    """
    sentinel: AutoDevResult | None = None
    usage_limit_detected = False
    for block in contents:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text", "")
        if not isinstance(text, str):
            continue
        if USAGE_LIMIT_RE.search(text):
            usage_limit_detected = True
        parsed = parse_last_block(text)
        if isinstance(parsed, AutoDevResult):
            sentinel = parsed
    return sentinel, usage_limit_detected


_PR_CREATE_ARGS: Final = ["pr", "create"]
# Makes ``gh pr create`` print the details and open nothing.
_DRY_RUN_FLAG: Final = "--dry-run"
# Go's ``strconv.ParseBool`` spellings of false. Any other ``=value`` is a dry
# run or an error, and neither opens a PR.
_GO_FALSE: Final = frozenset({"0", "f", "F", "FALSE", "false", "False"})
# The ``gh pr create`` options that take a value (``gh pr create --help``), so a
# value spelled ``--dry-run`` is not read as the flag.
_LONG_VALUE_OPTIONS: Final = frozenset(
    {
        "--assignee",
        "--attach",
        "--base",
        "--body",
        "--body-file",
        "--head",
        "--label",
        "--milestone",
        "--project",
        "--recover",
        "--repo",
        "--reviewer",
        "--template",
        "--title",
    }
)
_SHORT_VALUE_OPTIONS: Final = frozenset("aBbFHlmpRrTt")
# Shell keywords that may stand before the command word.
_KEYWORD_PREFIXES: Final = frozenset(
    {"!", "{", "if", "then", "elif", "else", "while", "until", "do"}
)
_ASSIGNMENT_RE: Final = re.compile(r"[A-Za-z_]\w*=.*", re.DOTALL)


class _Wrapper(NamedTuple):
    """The options of a command wrapper that leave the next command running.

    Any other option can change what runs (``env -S``, ``timeout --help``), so
    it is not skipped and the segment does not match.
    """

    option: re.Pattern[str]  # one whole word
    value_options: frozenset[str]  # options whose value is the next word


_TIMEOUT: Final = "timeout"
_DURATION_RE: Final = re.compile(r"\d+(?:\.\d+)?[smhd]?")
_WRAPPERS: Final = {
    "time": _Wrapper(re.compile(r"-p"), frozenset()),
    "env": _Wrapper(
        re.compile(
            r"-[iv]?|--ignore-environment|--debug|-[uC].+|--(?:unset|chdir)=.+",
            re.DOTALL,
        ),
        frozenset({"-u", "-C", "--unset", "--chdir"}),
    ),
    _TIMEOUT: _Wrapper(
        re.compile(
            r"-v|--verbose|--foreground|--preserve-status"
            r"|-[ks].+|--(?:kill-after|signal)=.+"
        ),
        frozenset({"-k", "-s", "--kill-after", "--signal"}),
    ),
}


def _takes_next_word(arg: str) -> bool:
    """Whether the ``gh pr create`` word *arg* consumes the one after it.

    In a short cluster (``-dt``) the first value option takes the rest of the
    word, or the next word when it is the last letter.
    """
    if arg.startswith("--"):
        return arg in _LONG_VALUE_OPTIONS
    if not arg.startswith("-"):
        return False
    letters = arg[1:]
    first = next((i for i, c in enumerate(letters) if c in _SHORT_VALUE_OPTIONS), None)
    return first == len(letters) - 1


def _is_dry_run(args: list[str]) -> bool:
    """The effective ``--dry-run`` value of ``gh pr create`` *args* (last wins)."""
    dry_run = False
    words = iter(args)
    for arg in words:
        if _takes_next_word(arg):
            next(words, None)
            continue
        flag, separator, value = arg.partition("=")
        if flag == _DRY_RUN_FLAG:
            dry_run = not separator or value not in _GO_FALSE
    return dry_run


def _skip_options(segment: list[str], index: int, wrapper: _Wrapper) -> int:
    """The index of the first word at or after *index* that is not an option of
    *wrapper* known to be safe, nor such an option's value."""
    while index < len(segment):
        if segment[index] in wrapper.value_options:
            index += 2
        elif wrapper.option.fullmatch(segment[index]):
            index += 1
        else:
            break
    return index


def _command_words(segment: list[str]) -> list[str]:
    """*segment* from its command word on, past keywords, assignments and
    wrappers. A ``timeout`` with no duration, or with an assignment where its
    command should be, yields nothing."""
    index = 0
    while index < len(segment):
        word = segment[index]
        if word in _KEYWORD_PREFIXES or _ASSIGNMENT_RE.fullmatch(word):
            index += 1
        elif word in _WRAPPERS:
            index = _skip_options(segment, index + 1, _WRAPPERS[word])
            if word != _TIMEOUT:
                continue
            duration, *command = segment[index : index + 2] or [""]
            if not _DURATION_RE.fullmatch(duration):
                return []
            if command and _ASSIGNMENT_RE.fullmatch(command[0]):
                return []
            index += 1
        else:
            break
    return segment[index:]


def _is_pr_create_segment(segment: list[str]) -> bool:
    """Whether *segment* runs ``gh pr create`` with ``gh`` in command position
    (see ``_command_words``).

    The predicate is anchored at the command word on purpose: ``echo gh pr
    create`` and ``git commit -m "gh pr create"`` must not match (#4151). A dry
    run (see ``_is_dry_run``) creates nothing, so it does not match. The
    residual this accepts, a shell name or ``eval`` nesting the words at a
    position other than the first, is contrived and still needs the repo and
    head-branch check in ``pr_owner``.
    """
    words = _command_words(segment)
    # Slicing, so no length check or magic number is needed.
    return (
        bool(words)
        and basename(words[0]) == "gh"
        and words[1:3] == _PR_CREATE_ARGS
        and not _is_dry_run(words[3:])
    )


def _runs_pr_create(command: str) -> bool:
    """Whether the Bash *command* runs ``gh pr create`` as a real invocation.

    A command that does not parse is not treated as a create (fail closed).
    """
    if "create" not in command:  # cheap prefilter; every Bash call passes here
        return False
    try:
        return command_matches(
            command,
            _is_pr_create_segment,
            heredoc_bodies=False,
            operators_only=True,
        )
    except ValueError:
        return False


def _collect_pr_create_ids(contents: list[Any], create_ids: set[str]) -> None:
    """Add the id of every Bash ``tool_use`` running ``gh pr create`` (#3988).

    Only a ``tool_use`` block naming the Bash tool, with a dict ``input`` whose
    ``command`` is a string that runs ``gh pr create`` (see ``_runs_pr_create``)
    and a string ``id``, registers. A mention in an ``echo``, a log search or a
    heredoc body does not (#4151). Anything else is skipped, so a tool_result
    can only be correlated to a create the session itself ran.
    """
    for block in contents:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        tool_input = block.get("input")
        tool_use_id = block.get("id")
        if block.get("name") != "Bash" or not isinstance(tool_input, dict):
            continue
        command = tool_input.get("command")
        if (
            isinstance(command, str)
            and isinstance(tool_use_id, str)
            and _runs_pr_create(command)
        ):
            create_ids.add(tool_use_id)


def _pr_create_ref(
    record: dict[str, Any], create_ids: set[str]
) -> tuple[str, int] | None:
    """Return the last ``(owner/repo, number)`` a ``gh pr create`` printed (#3988).

    Candidate evidence only: a ``tool_result`` block counts when its
    ``tool_use_id`` is a string in *create_ids*, the Bash uses that ran
    ``gh pr create``, and the result is not an error (#4151: a failed create
    opened nothing). A malformed id is skipped, not raised on. A PR URL in any
    other tool's output (a file, issue or log the session merely read) or in
    assistant prose is not evidence this session opened it. The result is
    unverified; ``pr_owner`` checks it against the ticket's branch and repo.
    """
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    contents = message.get("content")
    if not isinstance(contents, list):
        return None
    ref: tuple[str, int] | None = None
    for block in contents:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        tool_use_id = block.get("tool_use_id")
        if not isinstance(tool_use_id, str) or tool_use_id not in create_ids:
            continue
        if block.get("is_error") is True:
            continue
        for text in _iter_tool_result_text(block):
            for match in _PR_URL_RE.finditer(text):
                ref = (match.group(1), int(match.group(2)))
    return ref


def _evidence_ts(ts: object) -> str | None:
    """A record timestamp used to date PR evidence; a non-string is undated."""
    return ts if isinstance(ts, str) else None


def parse_transcript(path: Path) -> dict[str, Any]:
    """Walk the jsonl, return first/last activity timestamps + last sentinel status.

    Uses ``auto_dev_result.parse_last_block`` per assistant text block for
    sentinel parsing so the same framing and coercion rules apply here as in
    the rest of the pipeline.
    """
    first_user_ts: str | None = None
    last_asst_ts: str | None = None
    last_sentinel: AutoDevResult | None = None
    pr_create_ref: tuple[str, int] | None = None
    pr_create_ts: str | None = None
    last_sentinel_ts: str | None = None
    create_ids: set[str] = set()
    usage_limit_detected = False

    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                entry_type = d.get("type")
                ts = d.get("timestamp")
                if entry_type == "user":
                    if not first_user_ts and ts:
                        first_user_ts = ts
                    ref = _pr_create_ref(d, create_ids)
                    if ref is not None:
                        pr_create_ref, pr_create_ts = ref, _evidence_ts(ts)
                if entry_type == "assistant" and ts:
                    last_asst_ts = ts
                    msg = d.get("message", {})
                    contents = msg.get("content", [])
                    if not isinstance(contents, list):
                        continue
                    _collect_pr_create_ids(contents, create_ids)
                    sentinel, hit_limit = _scan_assistant_content(contents)
                    usage_limit_detected = usage_limit_detected or hit_limit
                    if sentinel is not None:
                        last_sentinel = sentinel
                        last_sentinel_ts = _evidence_ts(ts)
    except OSError:
        pass

    return {
        "first_user_ts": first_user_ts,
        "last_asst_ts": last_asst_ts,
        "last_sentinel_status": last_sentinel.status if last_sentinel else None,
        "last_sentinel_stage": last_sentinel.stage_reached if last_sentinel else None,
        "last_pr_number": (
            last_sentinel.pr.number if last_sentinel and last_sentinel.pr else None
        ),
        "pr_create_ref": pr_create_ref,
        "pr_create_ts": pr_create_ts,
        "last_sentinel_ts": last_sentinel_ts,
        "usage_limit_detected": usage_limit_detected,
    }


def parse_opencode_transcript(path: Path, ticket_id: str) -> dict[str, Any]:
    """Parse an opencode JSONL log for queue_peek (#1671 R3).

    opencode's ``--format json`` output has a different shape than claude-jsonl
    (event types: ``step_start``/``step_finish``/``text``; no user/assistant
    distinction; no timestamps in events). This reader shares
    ``parse_last_sentinel`` with the harvest path so peek and harvest always
    agree on which sentinel a log carries (#2490): the last one for *ticket_id*,
    a block quoted for another ticket is ignored.

    Since opencode events carry no timestamps, the file's mtime serves as the
    last-activity proxy (``last_asst_ts``). ``first_user_ts`` is None —
    ``format_row`` falls through to ``claim_started_at`` for age computation.
    """
    last_sentinel: AutoDevResult | None = None
    # Stat before the read: a launch that truncates the log mid-peek must not
    # date the earlier claim's sentinel with the new mtime (#4151).
    last_asst_ts: str | None = None
    try:
        mtime = path.stat().st_mtime
        last_asst_ts = dt.datetime.fromtimestamp(mtime, tz=dt.UTC).isoformat()
    except OSError:
        pass

    try:
        log_content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {
            "first_user_ts": None,
            "last_asst_ts": None,
            "last_sentinel_status": None,
            "last_sentinel_stage": None,
            "last_pr_number": None,
            "pr_create_ref": None,
            "pr_create_ts": None,
            "last_sentinel_ts": None,
            "usage_limit_detected": False,
        }

    if log_content:
        result = parse_last_sentinel(log_content, ticket_id=ticket_id)
        if isinstance(result, AutoDevResult):
            last_sentinel = result

    return {
        "first_user_ts": None,
        "last_asst_ts": last_asst_ts,
        "last_sentinel_status": last_sentinel.status if last_sentinel else None,
        "last_sentinel_stage": last_sentinel.stage_reached if last_sentinel else None,
        "last_pr_number": (
            last_sentinel.pr.number if last_sentinel and last_sentinel.pr else None
        ),
        "pr_create_ref": None,
        "pr_create_ts": None,
        "last_sentinel_ts": last_asst_ts,
        "usage_limit_detected": False,
    }
