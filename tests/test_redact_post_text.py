"""Unit tests for :mod:`cw.redact_post_text` (#2794, #2810).

``cw post-comment`` redacts agent-authored text with this module before it
splits the text into parts and posts them to a public tracker. Finding text
routinely carries worktree paths, home directories and transcript-dir names.
Two properties are load-bearing: every path and secret shape is replaced, and
nothing else is removed, so a finding is never truncated on its way to the
reader.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cw import _text
from cw import redact_post_text as _mod
from cw.models import ClientConfig
from tests._shared.cpu_bounds import run_within_cpu_budget

if TYPE_CHECKING:
    from collections.abc import Callable

HOME = "/home/alice"
WORKTREE = "/home/alice/.cw/wt/abcd1234/dev-2794"
TRANSCRIPT = (
    "/home/alice/.claude/projects/-home-alice--cw-wt-abcd1234-dev-2794/abc.jsonl"
)
TRANSCRIPT_REDACTED = "<home>/.claude/projects/<redacted>"

# Secret shapes, assembled so no literal reads as a hard-coded credential.
SK_SHAPE = "sk-" + "A1b2C3d4" * 3
GHP_SHAPE = "ghp_" + "x" * 36
BEARER_SHAPE = "Bearer abc.def"
AUTH_SHAPE = "Authorization: xyz"

LONG_TARGET_CHARS = 70_000
LONG_RUN_MAX_CPU_SECONDS = 2.0


def _redact(text: str, *, home: str = HOME, worktrees: tuple[str, ...] = ()) -> str:
    result = _mod.redact_post_text(text, home=home, worktrees=list(worktrees))
    assert isinstance(result, str)
    return result


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def test_worktree_path_keeps_its_remainder() -> None:
    assert _redact(f"{WORKTREE}/src/cw/x.py") == "<worktree>/src/cw/x.py"


def test_bare_worktree_path_becomes_placeholder() -> None:
    assert _redact(f"in {WORKTREE} now") == "in <worktree> now"


def test_explicit_worktree_anywhere_longest_first() -> None:
    text = "see /srv/build/wt-7/a.py and /srv/build/other"
    result = _redact(text, worktrees=("/srv/build", "/srv/build/wt-7"))
    assert result == "see <worktree>/a.py and <worktree>/other"


@pytest.mark.parametrize(
    "worktrees",
    [("/srv/build", "/srv/build/wt-7"), ("/srv/build/wt-7", "/srv/build")],
    ids=["short-first", "long-first"],
)
def test_overlapping_worktree_anchors_redact_whole_in_either_order(
    worktrees: tuple[str, ...],
) -> None:
    """The longest anchor wins regardless of the order the anchors arrive in."""
    text = "see /srv/build/wt-7/a.py and /srv/build/other and /srv/build/wt-70/z"
    result = _redact(text, worktrees=worktrees)
    assert result == "see <worktree>/a.py and <worktree>/other and <worktree>/wt-70/z"
    assert "/srv" not in result


def test_overlapping_anchors_equal_after_normalization_collapse() -> None:
    result = _redact("/srv/wt/x", worktrees=("/srv/wt", "/srv/wt/"))
    assert result == "<worktree>/x"


def test_home_nested_under_a_worktree_anchor_is_still_fully_redacted() -> None:
    """The worktree pass runs before the home pass, so ``<home>`` is not
    guaranteed here; the test pins that nothing leaks, not which placeholder.
    """
    result = _redact(
        "w /t/u/wt/x.py h /t/u/_home/notes",
        home="/t/u/_home",
        worktrees=("/t/u",),
    )
    assert result == "w <worktree>/wt/x.py h <worktree>/_home/notes"
    assert "/t/u" not in result


def test_worktree_nested_under_home_keeps_both_placeholders() -> None:
    result = _redact(
        "w /t/u/wt/x.py h /t/u/notes",
        home="/t/u",
        worktrees=("/t/u/wt",),
    )
    assert result == "w <worktree>/x.py h <home>/notes"


def test_pytest_basetemp_under_var_tmp_overlapping_anchors() -> None:
    """Gate-shaped case from #3140: a gate ``TMPDIR`` under ``/var/tmp`` with
    overlapping worktree anchors and a home nested under the basetemp.
    """
    base = "/var/tmp/cw-gate-tmp-0123456789abcdef/pytest-of-alice/pytest-0/t0"
    text = f"see {base}/wt/x.py and {base}/_home/notes"
    result = _redact(text, home=f"{base}/_home", worktrees=(base, f"{base}/wt"))
    assert "/var/tmp" not in result
    assert "alice" not in result


def test_explicit_worktree_does_not_eat_a_longer_name() -> None:
    result = _redact("/srv/wt-7 and /srv/wt-70", worktrees=("/srv/wt-7",))
    assert result == "<worktree> and /srv/wt-70"


def test_explicit_worktree_trailing_slash_is_normalized() -> None:
    assert _redact("/srv/wt/x", worktrees=("/srv/wt/",)) == "<worktree>/x"


def test_home_directories_become_placeholder() -> None:
    assert _redact("/home/alice/projects/foo") == "<home>/projects/foo"
    assert _redact("/home/bob/projects/foo") == "<home>/projects/foo"
    assert _redact("/Users/carol/src") == "<home>/src"


def test_custom_home_value_becomes_placeholder() -> None:
    assert _redact("/var/lib/dave/notes", home="/var/lib/dave") == "<home>/notes"


def test_custom_home_value_does_not_eat_a_longer_name() -> None:
    assert _redact("/var/lib/dave2/x", home="/var/lib/dave") == "/var/lib/dave2/x"


def test_custom_home_value_keeps_trailing_punctuation() -> None:
    assert _redact("/var/lib/dave.", home="/var/lib/dave") == "<home>."


def test_tilde_worktree_shape_becomes_placeholder() -> None:
    assert _redact("~/.cw/wt/abcd1234/dev-2794/src") == "<worktree>/src"


def test_users_worktree_shape_becomes_placeholder() -> None:
    assert _redact("/Users/erin/.cw/wt/ff00/auto-dev-12.") == "<worktree>."


def test_transcript_dir_encoded_segment_is_redacted() -> None:
    assert _redact(TRANSCRIPT) == TRANSCRIPT_REDACTED
    assert _redact("~/.claude/projects/-home-x/y.jsonl") == TRANSCRIPT_REDACTED
    assert (
        _redact("/var/lib/dave/.claude/projects/-a-b/c.jsonl", home="/var/lib/dave")
        == TRANSCRIPT_REDACTED
    )


@pytest.mark.parametrize(
    "text",
    [
        "web/src/home/Hero.tsx:12",
        "src/home/x.tsx",
        "app/Users/y.py:3",
        "https://x.io/Users/guide",
        "see ../home/alice/x",
        "a-/home/alice/x",
        "docs/~/x",
        "a-I/home/alice/x",
        "x--I/home/alice/x",
        "src/-I/home/alice/x",
        "-IJ/home/alice/x",
        "-1/home/alice/x",
    ],
)
def test_mid_path_home_lookalikes_pass_through(text: str) -> None:
    """F2: the home shapes only match where a path starts."""
    assert _redact(text, home="/srv/other") == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/home/alice/x", "<home>/x"),
        (" /home/alice/x", " <home>/x"),
        ('"/home/alice/x"', '"<home>/x"'),
        ("path=/home/alice/x", "path=<home>/x"),
        ("(/Users/bob/x)", "(<home>/x)"),
        ("a:/home/alice/x,/Users/bob/y", "a:<home>/x,<home>/y"),
        ("[~/.cw/wt/ab12/dev-1/x]", "[<worktree>/x]"),
        ("-I/home/alice/inc", "-I<home>/inc"),
        ("gcc -L/home/alice/lib -lfoo", "gcc -L<home>/lib -lfoo"),
        ("git -C/home/alice/.cw/wt/abc/dev-1 status", "git -C<worktree> status"),
        ("-I/Users/bob/inc", "-I<home>/inc"),
        ("-I~alice/inc", "-I<home>/inc"),
        (
            "'/home/alice/.claude/projects/-a/b.jsonl'",
            "'<home>/.claude/projects/<redacted>'",
        ),
    ],
)
def test_home_shapes_at_a_path_start_still_redact(text: str, expected: str) -> None:
    assert _redact(text) == expected


# (raw, whole-string result). The OS username is in pytest's tmp root and in the
# `~user` form; neither is `$HOME`, `/home/<u>` or `/Users/<u>`.
_USERNAME_PATH_SHAPES = (
    (
        "/tmp/pytest-of-matthew/pytest-3/test_x0/a.py",
        "/tmp/pytest-of-<redacted>/pytest-3/test_x0/a.py",
    ),
    ("pytest-of-jane.doe/pytest-0", "pytest-of-<redacted>/pytest-0"),
    ("~matthew/x", "<home>/x"),
    ("~jane.doe/src/cw", "<home>/src/cw"),
    ("/home/john+doe/y", "<home>/y"),
    ("/Users/john+doe/.cw/wt/abcd1234/dev-1/y", "<worktree>/y"),
    ("~matthew/.cw/wt/abcd1234/dev-1/y", "<worktree>/y"),
    ("~matthew/.claude/projects/-a-b/c.jsonl", TRANSCRIPT_REDACTED),
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    _USERNAME_PATH_SHAPES,
    ids=[raw for raw, _ in _USERNAME_PATH_SHAPES],
)
def test_username_path_shapes_are_redacted_whole(raw: str, expected: str) -> None:
    """A tail the pattern missed would survive; so would a stray username."""
    assert _redact(raw, home="/srv/other") == expected
    assert _redact(f"at ({raw}) end", home="/srv/other") == f"at ({expected}) end"
    assert _redact(expected, home="/srv/other") == expected
    assert "matthew" not in _redact(raw, home="/srv/other")


@pytest.mark.parametrize(
    "text",
    [
        "took ~3 files and ~100ms",
        "~/notes and ~ alone",
        "docs/~matthew/x",
        "no-pytest-of-matthew-here",
        "mypytest-of-matthew/x",
    ],
)
def test_username_path_shapes_leave_lookalikes_alone(text: str) -> None:
    assert _redact(text, home="/srv/other") == text


ENCODED_CWD = "-home-alice--cw-wt-abcd1234-dev-2794"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"see /tmp/claude-1000/{ENCODED_CWD}/tasks/b1.output",
            "see /tmp/claude-<redacted>/<redacted>/tasks/b1.output",
        ),
        (
            "/private/tmp/claude-501/-Users-bob-src/tasks/x.output",
            "/private/tmp/claude-<redacted>/<redacted>/tasks/x.output",
        ),
        ("cat /tmp/claude-1000.", "cat /tmp/claude-<redacted>."),
        ("/tmp/claude-1000/", "/tmp/claude-<redacted>/"),
    ],
)
def test_claude_tmp_dir_hides_the_uid_and_encoded_cwd(text: str, expected: str) -> None:
    """The uid dir and its encoded-cwd child go even when HOME is unknown."""
    assert _redact(text, home="/srv/other") == expected
    assert _redact(text, home=HOME, worktrees=(WORKTREE,)) == expected
    assert _redact(expected, home="/srv/other") == expected


def test_claude_tmp_lookalikes_pass_through() -> None:
    text = "/tmp/claude-abc/x and /tmp/claudette-1000/x and claude-1000/x"
    assert _redact(text, home="/srv/other") == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"cwd {ENCODED_CWD} now", "cwd <worktree> now"),
        (f"{ENCODED_CWD}/x", "<worktree>/x"),
        ("-home-alice-projects-foo", "<home>-projects-foo"),
        ("'-home-alice'", "'<home>'"),
        ("at -srv-wt-7 now", "at <worktree> now"),
    ],
)
def test_encoded_home_and_worktree_names_are_redacted(text: str, expected: str) -> None:
    result = _redact(text, home=HOME, worktrees=("/srv/wt-7",))
    assert result == expected
    assert _redact(result, home=HOME, worktrees=("/srv/wt-7",)) == result


def test_encoded_worktree_value_replaces_with_the_worktree_placeholder() -> None:
    result = _redact(f"x {ENCODED_CWD}", home="/srv/other", worktrees=(WORKTREE,))
    assert result == "x <worktree>"
    assert "alice" not in result


@pytest.mark.parametrize(
    "text", ["-home-alice2-x", "x-home-alice-y", "a.-home-alice", "-srv-wt-70"]
)
def test_encoded_names_leave_lookalikes_alone(text: str) -> None:
    assert _redact(text, home=HOME, worktrees=("/srv/wt-7",)) == text


def test_single_segment_encoded_home_is_not_treated_as_a_path() -> None:
    """HOME=/root encodes to `-root`, which is also a CLI flag."""
    assert _redact("run -root now", home="/root") == "run -root now"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("file:///home/alice/x", "file://<home>/x"),
        ("file:///home/jane.doe/x.py", "file://<home>/x.py"),
        ("see file:///Users/bob/src.", "see file://<home>/src."),
        ("file:///home/alice/.cw/wt/ab12/dev-1/y", "file://<worktree>/y"),
        (
            "file:///home/bob/.claude/projects/-a/b.jsonl",
            f"file://{TRANSCRIPT_REDACTED}",
        ),
        ("file:///var/lib/dave/notes", "file://<home>/notes"),
        ("file:///srv/wt-7/x.py", "file://<worktree>/x.py"),
    ],
)
def test_file_url_home_paths_are_redacted(text: str, expected: str) -> None:
    """`file://` is a path start; the scheme stays and the path part goes."""
    result = _redact(text, home="/var/lib/dave", worktrees=("/srv/wt-7",))
    assert result == expected
    assert _redact(result, home="/var/lib/dave", worktrees=("/srv/wt-7",)) == result


def test_file_url_lookalikes_pass_through() -> None:
    for text in ("file:///srv/other/x", "http://x.io/home/alice/x", "xfile:///home/a"):
        assert _redact(text, home="/srv/none") == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/srv/root/x.py", "/srv/root/x.py"),
        ("a.b/root/x", "a.b/root/x"),
        ("/root/x.py", "<home>/x.py"),
        ("(/root/x)", "(<home>/x)"),
        ("path=/root/x", "path=<home>/x"),
        ("/root/.cw/wt/ab12/dev-1/y", "<worktree>/y"),
        ("/srv/root/.cw/wt/ab12/dev-1/y", "/srv/root/.cw/wt/ab12/dev-1/y"),
        ("/root/.claude/projects/-a/b.jsonl", TRANSCRIPT_REDACTED),
        ("/srv/root/.claude/projects/-a/b", "/srv/root/.claude/projects/-a/b"),
    ],
)
def test_literal_home_only_matches_at_a_path_start(text: str, expected: str) -> None:
    """HOME=/root is the container default; it must not mangle `/srv/root/x`."""
    assert _redact(text, home="/root") == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("src/cw/wt-7/x", "src/cw/wt-7/x"),
        ("/srv/wt-7/x", "<worktree>/x"),
        ("see (/srv/wt-7/x)", "see (<worktree>/x)"),
        ("cwd=/srv/wt-7", "cwd=<worktree>"),
    ],
)
def test_explicit_worktree_only_matches_at_a_path_start(
    text: str, expected: str
) -> None:
    assert _redact(text, worktrees=("/srv/wt-7",)) == expected
    assert _redact("src/cw/wt-7/x", worktrees=("/wt-7",)) == "src/cw/wt-7/x"
    assert _redact("/wt-7/x", worktrees=("/wt-7",)) == "<worktree>/x"


def test_dotted_username_is_one_home() -> None:
    assert _redact("/home/jane.doe/x") == "<home>/x"


def test_home_value_with_regex_metacharacters_is_escaped() -> None:
    home = "/srv/a.b+c"
    assert _redact("/srv/a.b+c/x and /srv/axbbc/y", home=home) == (
        "<home>/x and /srv/axbbc/y"
    )


# ---------------------------------------------------------------------------
# Secrets, and parity with cw._text.redact
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("secret", [SK_SHAPE, GHP_SHAPE, BEARER_SHAPE, AUTH_SHAPE])
def test_secret_shapes_are_redacted(secret: str) -> None:
    result = _redact(f"found {secret} here")
    assert secret not in result
    assert "<redacted>" in result


_PARITY_FIXTURES = (
    f"key {SK_SHAPE} end",
    f"gh {GHP_SHAPE}",
    f"curl -H '{BEARER_SHAPE}'",
    AUTH_SHAPE,
    "token=short",
    "value=" + "Z" * 40,
    "nothing secret at all",
)


@pytest.mark.parametrize("text", _PARITY_FIXTURES)
def test_secret_redaction_matches_cw_text_redact(text: str) -> None:
    assert _mod.redact_secrets(text) == _text.redact(text)


def test_secret_patterns_are_a_superset_of_cw_text() -> None:
    """The cw._text shapes are imported, not copied; the extras are distinct.

    Order between the two groups is behaviour, not pinned here: the tail-leak
    tests below fail if a narrow cw._text shape runs before a wider extra one.
    """
    # vars(): the alias is an import, not an export, and only identity is checked.
    alias: object = vars(_mod)["_CW_TEXT_SECRET_PATTERNS"]
    assert alias is _text._SECRET_PATTERNS
    upstream = [p.pattern for p in _text._SECRET_PATTERNS]
    extras = [p.pattern for p in _mod._EXTRA_SECRET_PATTERNS]
    local = [p.pattern for p in _mod._SECRET_PATTERNS]
    assert extras
    assert not set(extras) & set(upstream)
    assert sorted(local) == sorted(upstream + extras)


# (name, raw shape, whole-string result of redacting it, the span one extra pattern
# must fullmatch). Each shape is assembled from parts so no literal reads as a
# hard-coded credential. The exact result is what catches a pattern that covers
# only a prefix of its shape.
_EXTRA_SHAPES = (
    ("sk-ant", "sk-" + "ant-api03-" + "Ab1_" * 8, "<redacted>", None),
    ("sk-live", "sk_" + "live_" + "a1B2c3D4e5F6", "<redacted>", None),
    ("sk-test", "sk_" + "test_" + "a1B2c3D4e5F6", "<redacted>", None),
    ("stripe-restricted-live", "rk_" + "live_" + "a1B2c3D4e5F6", "<redacted>", None),
    ("stripe-restricted-test", "rk_" + "test_" + "a1B2c3D4e5F6", "<redacted>", None),
    ("stripe-webhook", "whsec_" + "aB3dE5gH7j" * 2, "<redacted>", None),
    (
        "sendgrid",
        "SG." + "a1B2c3D4e5F6g7H8" + "." + "i9J0k1L2m3N4o5P6",
        "<redacted>",
        None,
    ),
    (
        "slack-webhook",
        "https://hooks.slack.com/services/" + "T000/B000/" + "X" * 16,
        "https://<redacted>",
        "hooks.slack.com/services/" + "T000/B000/" + "X" * 16,
    ),
    (
        "url-userinfo-at-in-password",
        "postgres://user:p@ss@host/db",
        "postgres://<redacted>@host/db",
        "user:p@ss",
    ),
    ("flag-user-basic-auth", "-u alice:hunter2", "<redacted>", None),
    ("github_pat", "github_pat_" + "11AB" * 6, "<redacted>", None),
    ("gh-oauth", "gho_" + "q" * 24, "<redacted>", None),
    ("gh-pat", "ghp_" + "w" * 36, "<redacted>", None),
    ("glpat", "glpat-" + "aB3dE5gH7j" * 2, "<redacted>", None),
    ("npm", "npm_" + "aB3dE5gH7j" * 3, "<redacted>", None),
    ("google", "AIza" + "Sy" + "a1B2c3D4e" * 3 + "Z" * 6, "<redacted>", None),
    ("aws-id", "AKIA" + "IOSFODNN7EXAMPLE", "<redacted>", None),
    ("aws-sts-id", "ASIA" + "IOSFODNN7EXAMPLE", "<redacted>", None),
    ("slack", "xoxb-" + "1234567890-abcdef", "<redacted>", None),
    ("linear", "lin_api_" + "k" * 24, "<redacted>", None),
    (
        "url-userinfo",
        "https://deploy:hunter2@git.example.com/org/repo",
        "https://<redacted>@git.example.com/org/repo",
        "deploy:hunter2",
    ),
    (
        "pem",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nabc\n-----END RSA PRIVATE KEY-----",
        "<redacted>",
        None,
    ),
    (
        "jwt",
        "eyJ" + "hbGciOiJIUzI1" + ".eyJ" + "zdWIiOiIxMjM0" + ".sig" + "nature12345",
        "<redacted>",
        None,
    ),
    ("authorization-basic", "Authorization: Basic dXNlcjpwYXNz", "<redacted>", None),
    ("authorization-bearer", "Authorization: Bearer abc.def", "<redacted>", None),
    ("authorization-token", "Authorization: Token abc123", "<redacted>", None),
    ("keyword", "password: hunter2", "<redacted>", None),
    ("keyword-env", "DB_PASSWORD=hunter2", "<redacted>", None),
    ("keyword-pg", "PGPASSWORD=hunter2", "<redacted>", None),
    ("keyword-secret-key", "SECRET_KEY=hunter2", "<redacted>", None),
    ("keyword-api-key", "OPENAI_API_KEY=hunter2", "<redacted>", None),
    ("keyword-aws", "AWS_SECRET_ACCESS_KEY=hunter2/abc", "<redacted>", None),
    ("keyword-env-token", "GITHUB_TOKEN=hunter2", "<redacted>", None),
    ("keyword-key-suffix", "STRIPE_KEY=hunter2", "<redacted>", None),
    ("keyword-private-key", "PRIVATE_KEY=hunter2", "<redacted>", None),
    ("keyword-access-key", "ACCESS_KEY=hunter2", "<redacted>", None),
    ("keyword-dash-key", "deploy-key: hunter2", "<redacted>", None),
    ("cookie-quoted", 'cookie = "sid=abc123 theme=hunter2"', "<redacted>", None),
    ("json-cookie", '{"cookie": "sid=abc123"}', "{<redacted>}", None),
    ("json-api-key", '{"api_key": "hunter2hunter2"}', "{<redacted>}", None),
    ("json-password", '{"password": "hunter2"}', "{<redacted>}", None),
    ("json-token", '{"token": "hunter2"}', "{<redacted>}", None),
    (
        "quoted-multi-word",
        'password = "correct horse hunter2 staple"',
        "<redacted>",
        None,
    ),
    ("single-quoted-multi-word", "secret = 'hunter2 two'", "<redacted>", None),
    ("keyword-passphrase", "passphrase=hunter2", "<redacted>", None),
    ("keyword-env-passphrase", "GPG_PASSPHRASE=hunter2", "<redacted>", None),
    ("keyword-credential", "credential: hunter2", "<redacted>", None),
    ("keyword-bearer", "bearer=hunter2", "<redacted>", None),
    ("flag-passphrase-space", "--passphrase hunter2", "<redacted>", None),
    ("flag-password-space", "--password hunter2", "<redacted>", None),
    ("flag-token-space", "--token abc123", "<redacted>", None),
    ("flag-password-equals", "--password=hunter2", "<redacted>", None),
    (
        "flag-api-key-space-quoted",
        '--api-key "correct horse hunter2"',
        "<redacted>",
        None,
    ),
)
_LEAKED_FRAGMENTS = (
    "hunter2",
    "horse",
    "Ab1_",
    "11AB",
    "qqqq",
    "IOSFODNN7",
    "1234567890",
    "kkkk",
    "MIIEow",
    "hbGciOi",
    "dXNlcjpwYXNz",
    "abc123",
    "nature12345",
    "a1B2c3D4",
    "aB3dE5gH7j",
    "i9J0k1L2",
    "T000",
    "XXXXXXXX",
)


@pytest.mark.parametrize(
    ("name", "raw", "expected", "_span"),
    _EXTRA_SHAPES,
    ids=[shape[0] for shape in _EXTRA_SHAPES],
)
def test_extra_secret_shapes_are_redacted_whole(
    name: str, raw: str, expected: str, _span: str | None
) -> None:
    """Exact output: a pattern covering only a prefix leaves a tail and fails."""
    assert _redact(raw) == expected, name
    assert _redact(f"quoted: {raw} end") == f"quoted: {expected} end", name
    for fragment in _LEAKED_FRAGMENTS:
        assert fragment not in _redact(raw), (name, fragment)


def test_every_extra_pattern_covers_a_whole_shape() -> None:
    """A pattern must cover a whole shape, not just a prefix of it."""
    for pattern in _mod._EXTRA_SECRET_PATTERNS:
        covered = [
            match.group(0) == (span if span is not None else raw)
            for _, raw, _, span in _EXTRA_SHAPES
            if (match := pattern.search(raw))
        ]
        assert any(covered), pattern.pattern


def test_sk_proj_dash_key_is_redacted() -> None:
    raw = "sk-" + "proj-" + "Zy9-" * 8
    assert _redact(f"key {raw}") == "key <redacted>"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("sk-" + "A" * 24 + "-tailtailtail", "<redacted>"),
        ("x sk-" + "A" * 24 + "-tailtailtail y", "x <redacted> y"),
        ("ghp_" + "x" * 36 + "LEAKED", "<redacted>"),
        ("see ghp_" + "x" * 36 + "LEAKED.", "see <redacted>."),
    ],
)
def test_wide_shapes_win_over_the_narrow_mirrored_ones(
    text: str, expected: str
) -> None:
    """No secret tail survives a narrower mirrored match."""
    assert _redact(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("curl -u alice:hunter2 https://x", "curl <redacted> https://x"),
        ("curl --user alice:hunter2 https://x", "curl <redacted> https://x"),
        ("curl --user=alice:hunter2 https://x", "curl <redacted> https://x"),
        ('curl -u "alice:hunter 2" https://x', "curl <redacted> https://x"),
        ("curl -u 'alice:hunter2' https://x", "curl <redacted> https://x"),
        ("curl -u\talice:hunter2", "curl <redacted>"),
        # A quoted or backslash-escaped password after the colon goes whole.
        ('curl -u alice:"hun ter" https://x', "curl <redacted> https://x"),
        ("curl -u alice:'hun ter' https://x", "curl <redacted> https://x"),
        ("curl -u alice:pw\\ two https://x", "curl <redacted> https://x"),
        # An escaped quote inside the quoted password does not end it.
        ('curl -u alice:"pa\\"ss word" https://x', "curl <redacted> https://x"),
        ("curl -u alice:'it\\'s' https://x", "curl <redacted> https://x"),
        # The same holds for a whole quoted `user:pass` value.
        ('curl -u "alice:pa\\"ss word" https://x', "curl <redacted> https://x"),
        ("curl -u 'alice:it\\'s' https://x", "curl <redacted> https://x"),
        # An unterminated quote takes the rest of the line (a clipped password).
        ('curl -u alice:"hun ter', "curl <redacted>"),
        ("curl -u alice:'hun ter", "curl <redacted>"),
        ('curl -u "alice:hun ter', "curl <redacted>"),
        ("curl -u 'alice:hun ter", "curl <redacted>"),
        # The fallback stops at the line end.
        ('curl -u alice:"pw ss\nnext line', "curl <redacted>\nnext line"),
        # A closed quote still wins over the fallback.
        ('curl -u alice:"hun ter" tail', "curl <redacted> tail"),
    ],
)
def test_basic_auth_flag_value_is_redacted(text: str, expected: str) -> None:
    assert _redact(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "git log -u",
        "git log -u alice",
        "git push -u origin HEAD:main",
        "curl --user alice https://x",
        "ls -lu a:b",
        "foo-u alice:pw",
        "curl -user:alice",
    ],
)
def test_basic_auth_flag_leaves_lookalikes_alone(text: str) -> None:
    """`-u` alone, a plain-word value and a glued flag have no `user:pass` shape."""
    assert _redact(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("postgres://user:p@ss@host/db", "postgres://<redacted>@host/db"),
        ("postgres://u:p@ss@host:5432/db", "postgres://<redacted>@host:5432/db"),
        ("postgres://u:a@b@c@host", "postgres://<redacted>@host"),
        ("see postgres://u:p@ss@host.", "see postgres://<redacted>@host."),
        ("(https://u:p@ss@host?x=1)", "(https://<redacted>@host?x=1)"),
        # An empty user is the canonical Redis form: the password still goes.
        ("redis://:hunter2@cache:6379/0", "redis://<redacted>@cache:6379/0"),
        ("redis://:p@ss@cache", "redis://<redacted>@cache"),
        # Each URL keeps its own host: the password never spans a space or a "/".
        (
            "https://u:p@a.com/x https://v:q@ss@b.com",
            "https://<redacted>@a.com/x https://<redacted>@b.com",
        ),
    ],
)
def test_url_password_holding_an_at_sign_is_consumed_whole(
    text: str, expected: str
) -> None:
    assert _redact(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "https://user@host",
        "https://user@host/path",
        "http://host:8080/a@b",
        "see https://host:8080 and mail me@x.com",
        "https://b.com/x@y",
        "http://host:8080/x",
        "redis://cache:6379/0",
    ],
)
def test_url_credential_leaves_lookalikes_alone(text: str) -> None:
    """No `user:pass` before the "@", or the "/" ends the would-be password."""
    assert _redact(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "x-api-key abc123",
        "X-Api-Key abc123 and more",
    ],
)
def test_space_separated_header_form_is_a_documented_gap(text: str) -> None:
    """Pinned, not endorsed: the colon and equals forms are detected, this is not."""
    assert _redact(text) == text
    assert _redact("x-api-key: abc123") == "<redacted>"
    assert _redact("x-api-key=abc123") == "<redacted>"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "curl -H 'Authorization: Basic dXNlcjpwYXNz' url",
            "curl -H <redacted> url",
        ),
        ("Authorization: Token abc123 trailing", "<redacted> trailing"),
        ('token = "two words" after', "<redacted> after"),
        ("export DB_PASSWORD=hunter2 && run", "export <redacted> && run"),
        ("PGPASSWORD=hunter2 psql", "<redacted> psql"),
        ('{"token": "abcd1234efgh5678", "ok": 1}', '{<redacted>, "ok": 1}'),
        ("password = 'correct horse' next", "<redacted> next"),
        # A backslash-escaped quote does not end a quoted value.
        ('{"password": "ab\\"cdSECRETTAIL"}', "{<redacted>}"),
        ("password = 'it\\'s SECRETTAIL' next", "<redacted> next"),
        ('--password "esc\\" aped SECRETTAIL" next', "<redacted> next"),
        ('x --token "a\\\\" next', "x <redacted> next"),
        # A closed quoted value with spaces: nothing after the closing quote is eaten.
        ('password = "correct horse" and more text', "<redacted> and more text"),
        ("--api-key 'correct horse' --verbose", "<redacted> --verbose"),
    ],
)
def test_credential_assignments_are_consumed_whole(text: str, expected: str) -> None:
    assert _redact(text) == expected


_UNTERMINATED_FRAGMENTS = ("correct", "horse", "hunter2", "staple", "def")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('password = "correct horse hunter2 staple', "<redacted>"),
        ("secret: 'abc def", "<redacted>"),
        ("--api-key 'correct horse hunter2", "<redacted>"),
        ('{"password": "correct horse hunter2', "{<redacted>"),
        ("export API_KEY='correct horse hunter2 staple", "export <redacted>"),
        ("--password 'abc def", "<redacted>"),
    ],
)
def test_unterminated_quoted_value_is_redacted_to_the_end_of_the_line(
    text: str, expected: str
) -> None:
    """An opening quote with no closing quote takes the whole rest of the line."""
    result = _redact(text)
    assert result == expected
    assert _redact(result) == result
    for fragment in _UNTERMINATED_FRAGMENTS:
        assert fragment not in result


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("head", "redacted"),
    [
        ('password = "correct horse hunter2', "<redacted>"),
        ("secret: 'abc def", "<redacted>"),
        ("--api-key 'correct horse", "<redacted>"),
        ('{"password": "correct horse', "{<redacted>"),
    ],
)
def test_unterminated_quoted_value_stops_at_the_end_of_its_line(
    head: str, redacted: str, eol: str
) -> None:
    """The next line is kept intact: redaction stops at the line break."""
    result = _redact(f"x {head}{eol}next line stays{eol}")
    assert result == f"x {redacted}{eol}next line stays{eol}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nabcd\n\nnext paragraph",
            "<redacted>\n\nnext paragraph",
        ),
        (
            "-----BEGIN RSA PRIVATE KEY-----\r\nMIIEow\r\nabcd\r\n\r\nnext",
            "<redacted>\r\n\r\nnext",
        ),
        (
            "before\n-----BEGIN PRIVATE KEY-----\nMII\n-----END PRIVATE KEY-----\n"
            "after",
            "before\n<redacted>\nafter",
        ),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\nabcd", "<redacted>"),
        ("key: -----BEGIN PRIVATE KEY-----\nMII", "key: <redacted>"),
        # An armored PGP secret key closes its markers with ` BLOCK`.
        (
            "-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nlQOYBF\n=abcd\n"
            "-----END PGP PRIVATE KEY BLOCK-----\ntail",
            "<redacted>\ntail",
        ),
        (
            "-----BEGIN PGP PRIVATE KEY BLOCK-----\nlQOYBFabcd\n\nnext paragraph",
            "<redacted>\n\nnext paragraph",
        ),
        ("-----BEGIN PGP PRIVATE KEY BLOCK-----\nlQOYBFabcd", "<redacted>"),
    ],
)
def test_pem_block_ends_at_its_end_line_or_the_next_blank_line(
    text: str, expected: str
) -> None:
    assert _redact(text) == expected
    assert _redact(expected) == expected


# A header value runs to the end of its line (it holds spaces and `;`), so these
# cannot sit in `_EXTRA_SHAPES`, whose rows are re-checked mid-sentence.
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Cookie: session=abc123", "<redacted>"),
        ("Cookie: sid=abc123; theme=hunter2; csrf=horse", "<redacted>"),
        ("Set-Cookie: sid=abc123; Path=/; HttpOnly", "<redacted>"),
        (
            "> Cookie: session=abc123\nnext line stays\n",
            "> <redacted>\nnext line stays\n",
        ),
        ("Cookie: sid=abc123\r\nHost: x", "<redacted>\r\nHost: x"),
    ],
)
def test_cookie_header_is_redacted_to_the_end_of_its_line(
    text: str, expected: str
) -> None:
    result = _redact(text)
    assert result == expected
    assert _redact(result) == result
    for fragment in ("abc123", "hunter2", "horse"):
        assert fragment not in result


@pytest.mark.parametrize("keyword", ["password", "_key", "cookie"])
def test_long_keyword_run_redacts_in_bounded_time(keyword: str) -> None:
    """A run of keyword hits with no `:`/`=` must not go quadratic.

    Every hit used to scan to the end of the run and backtrack, so N hits cost
    O(N^2): 4-8 s at 48 KB, 6-11 s at this size. Capped, the same input takes
    well under 0.1 s of CPU. The bound is an absolute CPU-time ceiling. Wall
    time was rejected: it inflated 4-7x at a load average of 70-100 (#4045).
    A ratio was rejected too: two sub-0.1 s timings are noisy, and doubling the
    input costs the quadratic form 4x. The 2 s ceiling sits ~20x above the capped
    time and 3-5x below the quadratic one. No freezegun: it would freeze the
    clock.
    """
    text = keyword * (LONG_TARGET_CHARS // len(keyword))
    result = run_within_cpu_budget(
        lambda: _redact(text), ceiling_s=LONG_RUN_MAX_CPU_SECONDS
    )
    assert result == text


_ESCAPE_RUN_UNITS = LONG_TARGET_CHARS // 2
_ESCAPED_QUOTE_ADVERSARIAL = {
    # Unterminated quoted values: the quoted branch scans to the end of the text
    # once, then the bare-token fallback takes the run.
    "json-escaped-quote-run": 'password="' + '\\"' * _ESCAPE_RUN_UNITS,
    "json-backslash-run": 'password="' + "\\" * LONG_TARGET_CHARS,
    "flag-escaped-quote-run": '--password "' + '\\"' * _ESCAPE_RUN_UNITS,
    "flag-backslash-run": "--token '" + "\\" * LONG_TARGET_CHARS,
    "single-quote-escaped-run": "secret='" + "\\'" * _ESCAPE_RUN_UNITS,
}


@pytest.mark.parametrize("name", sorted(_ESCAPED_QUOTE_ADVERSARIAL))
def test_escaped_quote_runs_redact_in_bounded_time(name: str) -> None:
    """Escapes inside a quoted value must not reintroduce backtracking.

    Absolute CPU-time ceiling, as in the keyword-run test.
    """
    text = _ESCAPED_QUOTE_ADVERSARIAL[name]
    result = run_within_cpu_budget(
        lambda: _redact(text), ceiling_s=LONG_RUN_MAX_CPU_SECONDS
    )
    assert result == "<redacted>"


def test_repeated_escaped_quote_assignments_redact_in_bounded_time() -> None:
    """Many starts, each with escaped quotes before its closing quote."""
    text = 'password="\\"x ' * (LONG_TARGET_CHARS // 14)
    result = run_within_cpu_budget(
        lambda: _redact(text), ceiling_s=LONG_RUN_MAX_CPU_SECONDS
    )
    assert "password" not in result


@pytest.mark.parametrize(
    "unit",
    [
        'password="x y ',
        "--token 'x y ",
        "secret='x y ",
        "password=\"x y --token 'x y ",
        'password="x y\n',
    ],
)
def test_repeated_unterminated_quote_markers_redact_in_bounded_time(unit: str) -> None:
    """Many unterminated quoted values in one text must stay linear.

    Each closed-quote scan stops at the next quote of its kind and the fallback is
    one line scan; absolute CPU-time ceiling, as in the keyword-run test.
    """
    text = unit * (LONG_TARGET_CHARS // len(unit))
    result = run_within_cpu_budget(
        lambda: _redact(text), ceiling_s=LONG_RUN_MAX_CPU_SECONDS
    )
    # Markers pair up (one closes at the next), so the text between pairs is not
    # a value; what must be gone is every keyword.
    for keyword in ("password", "--token", "secret"):
        assert keyword not in result


_FLAG_NAMES = (
    "password",
    "passwd",
    "passphrase",
    "credential",
    "bearer",
    "secret",
    "client-secret",
    "api-key",
    "api_key",
    "apikey",
    "access-key",
    "token",
    "auth-token",
    "authorization",
)


@pytest.mark.parametrize("name", _FLAG_NAMES)
@pytest.mark.parametrize("dashes", ["--", "-"])
@pytest.mark.parametrize("separator", [" ", "=", "  ", "\t"])
def test_secret_flag_value_is_redacted_in_every_separator_form(
    name: str, dashes: str, separator: str
) -> None:
    """`--password VALUE` and `--password=VALUE` both drop the value."""
    text = f"run tool {dashes}{name}{separator}hunter2 --verbose"
    result = _redact(text)
    assert "hunter2" not in result, result
    assert result == "run tool <redacted> --verbose"
    assert _redact(result) == result


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('login --password "correct horse" now', "login <redacted> now"),
        ("login --password 'correct horse' now", "login <redacted> now"),
        ("x --token abc123\nnext line stays", "x <redacted>\nnext line stays"),
        ("x --token abc123\r\nnext", "x <redacted>\r\nnext"),
        ("--DB-PASSWORD hunter2", "<redacted>"),
        ("--password hunter2", "<redacted>"),
        # A value with ONE leading "-" is a credential (urlsafe base64 can begin
        # with "-"); only a long-option look-alike (`--verbose`) is kept.
        ("run --token -Xk3_abc now", "run <redacted> now"),
        ("--password -hunter2", "<redacted>"),
        ("--api-key -9fK2xQ", "<redacted>"),
        # A cookie header value runs to the end of its line (see the cookie
        # pattern), so the flag form takes one value and no more.
        ("curl --cookie sid=abc123 --verbose", "curl <redacted> --verbose"),
    ],
)
def test_secret_flag_value_boundaries(text: str, expected: str) -> None:
    assert _redact(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "pass --password --verbose next",
        "pass --token",
        "pass --token\nnext line",
        "the password reset flow needs a token before login",
        "set the api key in the settings page",
        "use --no-verify and --keep-going",
        "pass the test and check the credentials page",
        "pass --passphrase",
        "pass --passphrase --verbose next",
        "the bearer of the token passes through",
    ],
)
def test_secret_flag_form_leaves_prose_and_valueless_flags_alone(text: str) -> None:
    """Only a dash-led flag word followed by a value on the same line is redacted."""
    assert _redact(text) == text


@pytest.mark.parametrize(
    "keyword", ["--password", "--token", "--api-key", "-key", "--passphrase"]
)
def test_long_flag_keyword_run_redacts_in_bounded_time(keyword: str) -> None:
    """The flag form shares the identifier cap: a run of hits must stay linear."""
    text = keyword * (LONG_TARGET_CHARS // len(keyword))
    result = run_within_cpu_budget(
        lambda: _redact(text), ceiling_s=LONG_RUN_MAX_CPU_SECONDS
    )
    assert result == text


@pytest.mark.parametrize(
    "text",
    [
        "--user=" * 40000,
        "-u a " * 20000,
        "-u a:" * 20000,
        '--user=a:"' * 20000,
        '-u "' + "a:" * 40000,
        "-u '" + "a:" * 40000,
        "-u a:" + "\\ " * 40000,
        '-u a:"' + '\\"' * 40000,
        "-u a:'" + "\\'" * 40000,
        '-u "a:' * 20000,
        "-u 'a:" * 20000,
        '-u a:"' * 20000,
    ],
    ids=[
        "user-equals-run",
        "u-no-colon-run",
        "u-colon-run",
        "unterminated-quote-run",
        "unterminated-double-quote-colons",
        "unterminated-single-quote-colons",
        "escaped-space-run",
        "escaped-double-quote-run",
        "escaped-single-quote-run",
        "repeated-whole-double-quote-starts",
        "repeated-whole-single-quote-starts",
        "repeated-unterminated-post-colon-starts",
    ],
)
def test_basic_auth_flag_runs_redact_in_bounded_time(text: str) -> None:
    """The `-u`/`--user` pattern rescans nothing: every input stays linear.

    The user part is capped, because a whitespace-free run scanned to its end from
    each `--user=` start was quadratic (14.6 s at 40000 repeats). Absolute
    CPU-time ceiling, as in the keyword-run test.
    """
    run_within_cpu_budget(lambda: _redact(text), ceiling_s=LONG_RUN_MAX_CPU_SECONDS)


_PEM_BEGIN = "-----BEGIN PRIVATE KEY-----"
_PEM_END = "-----END PRIVATE KEY-----"
_PGP_BEGIN = "-----BEGIN PGP PRIVATE KEY BLOCK-----"
# The old pattern scanned from every BEGIN marker to the end of the text looking
# for an END line, so N unterminated markers cost O(N^2): 0.24 s at 49 KB, 22 s at
# 493 KB. The marker inputs are sized so the quadratic form crosses the bound.
_PEM_MARKER_CHARS = 420_000
_PEM_ADVERSARIAL = {
    "markers-blank-line-separated": (_PEM_BEGIN + "\n\n") * (_PEM_MARKER_CHARS // 28),
    "markers-newline-separated": (_PEM_BEGIN + "\n") * (_PEM_MARKER_CHARS // 27),
    "markers-same-line": (_PEM_BEGIN + " ") * (_PEM_MARKER_CHARS // 27),
    "pgp-markers-blank-line-separated": (_PGP_BEGIN + "\n\n")
    * (_PEM_MARKER_CHARS // 40),
    "pgp-markers-same-line": (_PGP_BEGIN + " ") * (_PEM_MARKER_CHARS // 39),
    # The clipped-block preamble (armor headers, then a blank line) is a loop; a
    # marker followed by header lines, or by a header run with no blank line,
    # must stay linear.
    "pgp-markers-newline-blank-line": (_PGP_BEGIN + "\n\n") * (_PEM_MARKER_CHARS // 40),
    "pgp-markers-with-header-lines": (_PGP_BEGIN + "\nVersion: GnuPG v1\n\n")
    * (_PEM_MARKER_CHARS // 60),
    "pgp-marker-then-header-run-no-blank": _PGP_BEGIN
    + "\n"
    + "Comment: x\n" * (LONG_TARGET_CHARS // 11),
    "pem-markers-with-dek-headers": (
        _PEM_BEGIN + "\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0123\n\n"
    )
    * (_PEM_MARKER_CHARS // 80),
    "unterminated-with-long-body": _PEM_BEGIN + "\n" + "A" * LONG_TARGET_CHARS * 4,
    "markers-then-long-body": (_PEM_BEGIN + "\n\n") * 200
    + _PEM_BEGIN
    + "\n"
    + "B" * LONG_TARGET_CHARS,
}


@pytest.mark.parametrize("name", sorted(_PEM_ADVERSARIAL))
def test_pem_marker_runs_redact_in_bounded_time(name: str) -> None:
    """Repeated or unterminated PEM markers must not go quadratic.

    Absolute CPU-time ceiling for the same reason as the keyword-run test.
    """
    text = _PEM_ADVERSARIAL[name]
    result = run_within_cpu_budget(
        lambda: _redact(text), ceiling_s=LONG_RUN_MAX_CPU_SECONDS
    )
    assert _PEM_BEGIN not in result
    assert _PGP_BEGIN not in result
    assert "AAAA" not in result
    assert "BBBB" not in result


_CLIPPED_PGP_BODY = "lQOYBFzzzzyyyy\nxxxxwwww\n=ab12"


@pytest.mark.parametrize(
    "text",
    [
        # Armored PGP: a blank line follows the marker (or its armor headers).
        f"{_PGP_BEGIN}\n\n{_CLIPPED_PGP_BODY}\n",
        f"{_PGP_BEGIN}\nVersion: GnuPG v1\n\n{_CLIPPED_PGP_BODY}\n",
        f"{_PGP_BEGIN}\nVersion: GnuPG v1\nComment: my key\n\n{_CLIPPED_PGP_BODY}",
        f"{_PGP_BEGIN}\r\nVersion: GnuPG v1\r\n\r\n{_CLIPPED_PGP_BODY}",
        # A blank line made of spaces still ends the armor headers.
        f"{_PGP_BEGIN}\nVersion: GnuPG v1\n \t\n{_CLIPPED_PGP_BODY}",
        # Legacy encrypted PEM: Proc-Type / DEK-Info headers, blank line, body.
        "-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n"
        f"DEK-Info: AES-128-CBC,0123\n\n{_CLIPPED_PGP_BODY}\n",
    ],
)
def test_clipped_key_block_with_a_header_preamble_leaks_no_body(text: str) -> None:
    """A clipped armored/encrypted key has a blank line before its body.

    The clipped-block scan used to stop at that blank line and redact only the
    marker, so the base64 body survived.
    """
    result = _redact(text)
    for fragment in ("lQOYBF", "zzzzyyyy", "xxxxwwww", "ab12"):
        assert fragment not in result, result
    assert _redact(result) == result


def test_clipped_key_block_preamble_stops_at_the_body_blank_line() -> None:
    """Only the one blank line after the headers is part of the key; the next
    blank line after the body still ends the clipped block."""
    text = f"{_PGP_BEGIN}\nVersion: GnuPG v1\n\nlQOYBFabcd\n\nnext paragraph"
    assert _redact(text) == "<redacted>\n\nnext paragraph"


def test_clipped_key_block_without_preamble_still_stops_at_its_blank_line() -> None:
    text = f"{_PGP_BEGIN}\nlQOYBFabcd\n\nnext paragraph"
    assert _redact(text) == "<redacted>\n\nnext paragraph"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A well-formed block is consumed whole, END line included, even with a
        # blank line inside its body.
        (f"{_PEM_BEGIN}\nMIIEow\n\nabcd\n{_PEM_END}\ntail", "<redacted>\ntail"),
        # The END line closes the block it belongs to; the second block is its own.
        (
            f"{_PEM_BEGIN}\nAAAA\n{_PEM_END}\nkeep\n{_PEM_BEGIN}\nBBBB\n{_PEM_END}",
            "<redacted>\nkeep\n<redacted>",
        ),
        # An unterminated block followed by a complete one: the first runs to its
        # blank line, the second is still consumed whole.
        (
            f"{_PEM_BEGIN}\nAAAA\n\n{_PEM_BEGIN}\nBBBB\n{_PEM_END}",
            "<redacted>\n\n<redacted>",
        ),
    ],
)
def test_pem_pattern_still_consumes_well_formed_blocks(
    text: str, expected: str
) -> None:
    assert _redact(text) == expected


def test_url_userinfo_keeps_the_host() -> None:
    result = _redact("clone https://deploy:hunter2@git.example.com/org/repo now")
    assert result == "clone https://<redacted>@git.example.com/org/repo now"


@pytest.mark.parametrize(
    "text",
    [
        "pip install sk-learn and ask-me",
        "ghx_short and gho_tiny",
        "https://git.example.com:8443/org/repo",
        "ssh://git@github.com/org/repo",
        "eyJ.only.two",
        "AKIA-not-an-id",
        "the secret sauce",
        "sort the monkey: banana and hotkey = f2",
        "bake a cookie jar without a colon",
    ],
)
def test_benign_text_is_untouched_by_the_extra_shapes(text: str) -> None:
    assert _redact(text) == text


def test_extra_shapes_are_idempotent() -> None:
    text = " ".join(raw for _, raw, _, _ in _EXTRA_SHAPES)
    once = _redact(text)
    assert _redact(once) == once
    for _, raw, expected, _ in _EXTRA_SHAPES:
        assert _redact(expected) == expected, raw


# ---------------------------------------------------------------------------
# Never truncates, idempotent, byte-identical when there is nothing to redact
# ---------------------------------------------------------------------------


def test_long_input_is_never_truncated() -> None:
    head = f"MUST_FIX at {WORKTREE}/src/cw/x.py\n"
    line = "MUST_FIX finding detail, quoted verbatim from the ship-it gate.\n"
    body = line * (LONG_TARGET_CHARS // len(line) + 1)
    text = head + body + "TAIL-MARKER"
    assert len(text) > LONG_TARGET_CHARS

    result = _redact(text)

    assert len(result) == len(text) - len(WORKTREE) + len("<worktree>")
    assert result.endswith(body + "TAIL-MARKER")
    assert "[truncated" not in result


def test_redaction_is_idempotent() -> None:
    text = f"{WORKTREE}/a {TRANSCRIPT} /home/bob/x {SK_SHAPE} {AUTH_SHAPE}"
    once = _redact(text)
    assert _redact(once) == once


@pytest.mark.parametrize(
    "text", ["plain text, no trailing newline", "a\r\nb\n", "", "\n\n"]
)
def test_text_without_paths_or_secrets_is_byte_identical(text: str) -> None:
    assert _redact(text) == text


@pytest.mark.parametrize("empty", ["", "   ", "/"])
def test_empty_values_insert_no_placeholder(empty: str) -> None:
    """F3: an empty value must never reach ``str.replace``."""
    assert _redact("abc", home=empty, worktrees=(empty,)) == "abc"
    assert _redact("abc /home/alice/x", home=empty, worktrees=(empty,)) == (
        "abc <home>/x"
    )


def test_redact_paths_leaves_secrets_alone() -> None:
    result = _mod.redact_paths(f"/home/alice/a {SK_SHAPE}", home=HOME, worktrees=[])
    assert result == f"<home>/a {SK_SHAPE}"


# ---------------------------------------------------------------------------
# resolve_home
# ---------------------------------------------------------------------------


def test_resolve_home_returns_the_home_value() -> None:
    assert _mod.resolve_home({"HOME": HOME}) == HOME


def test_resolve_home_keeps_an_empty_home_so_only_the_home_value_is_skipped() -> None:
    home = _mod.resolve_home({"HOME": ""})
    assert home == ""
    assert _redact("/home/alice/x /opt/y", home=home) == "<home>/x /opt/y"


def test_resolve_home_unset_falls_back_to_tilde_expansion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", "/opt/fallback-home")
    home = _mod.resolve_home({})
    assert home == "/opt/fallback-home"
    assert _redact("/opt/fallback-home/f", home=home) == "<home>/f"


def test_resolve_home_unresolvable_keeps_the_user_home_patterns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_home(_self: Path) -> Path:
        message = "Could not determine home directory."
        raise RuntimeError(message)

    monkeypatch.setattr(Path, "expanduser", _no_home)
    home = _mod.resolve_home({})
    assert home == ""
    assert _redact("/home/alice/x abc", home=home) == "<home>/x abc"


def test_crlf_is_kept() -> None:
    assert _redact(f"x\r\n{WORKTREE}/a\r\n") == "x\r\n<worktree>/a\r\n"


class TestRedactionAnchors:
    """``redaction_anchors``/``git_toplevel`` (#3041), moved from post-comment."""

    def test_collects_toplevel_context_client_and_extras(self, tmp_path: Path) -> None:
        cfg = ClientConfig(name="acme", workspace_path=tmp_path / "ws")
        anchors = _mod.redaction_anchors(
            cfg,
            "/repo/top",
            {"worktree_path": "/wt/ctx", "other": 1},
            ("/extra",),
        )
        assert anchors == ["/repo/top", "/wt/ctx", str(tmp_path / "ws"), "/extra"]

    def test_skips_missing_and_non_path_values(self, tmp_path: Path) -> None:
        cfg = ClientConfig(
            name="acme", workspace_path=tmp_path, repo_path=tmp_path / "repo"
        )
        anchors = _mod.redaction_anchors(cfg, None, {"worktree_path": 7}, ("",))
        assert anchors == [str(tmp_path), str(tmp_path / "repo")]

    def test_no_context_is_fine(self, tmp_path: Path) -> None:
        cfg = ClientConfig(name="acme", workspace_path=tmp_path)
        assert _mod.redaction_anchors(cfg, None, None) == [str(tmp_path)]

    def test_git_toplevel_of_a_repo(self, make_git_repo: Callable[..., Path]) -> None:
        repo = make_git_repo("repo")
        assert _mod.git_toplevel(repo) == str(repo.resolve())

    def test_git_toplevel_outside_a_repo_is_none(self, tmp_path: Path) -> None:
        assert _mod.git_toplevel(tmp_path) is None

    def test_git_that_cannot_run_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _no_git(*_a: object, **_k: object) -> object:
            msg = "no git"
            raise OSError(msg)

        monkeypatch.setattr("cw.redact_post_text.run_git", _no_git)
        assert _mod.git_toplevel() is None


class TestJwtScanIsLinear:
    """A long URL-safe run with no dots is scanned once (#4043 review, MUST_FIX)."""

    def test_long_dotless_run_of_jwt_prefixes_is_scanned_in_budget(self) -> None:
        run = "eyJ" * 32000  # 96 KB, no dot: each `eyJ` used to rescan the run.
        # CPU time, not wall clock (#4045, #4462).
        out = run_within_cpu_budget(
            lambda: _mod.redact_post_text(run, home="/nonexistent-home", worktrees=[]),
            ceiling_s=0.5,
        )
        assert out == run  # no JWT shape: nothing to redact

    def test_a_real_jwt_at_the_start_of_a_run_is_still_redacted(self) -> None:
        jwt = (
            "eyJ" + "hbGciOiJIUzI1" + ".eyJ" + "zdWIiOiIxMjM0" + ".sig" + "nature12345"
        )
        out = _mod.redact_post_text(
            f"token seen: {jwt} end", home="/nonexistent-home", worktrees=[]
        )
        assert jwt not in out
        assert "<redacted>" in out

    @pytest.mark.parametrize(
        "glued",
        ["\\n", "id-", "session_", "cookie%3D", "\x1b[32m"],
        ids=["escaped-newline", "dash", "underscore", "url-encoded", "ansi"],
    )
    def test_a_jwt_glued_to_preceding_run_characters_is_redacted(
        self, glued: str
    ) -> None:
        parts = [
            "eyJ" + "hbGciOiJIUzI1",
            "eyJ" + "zdWIiOiIxMjM0",
            "sig" + "nature12345",
        ]
        out = _mod.redact_secrets(f"seen {glued}{'.'.join(parts)} end")
        for part in parts:
            assert part not in out
        assert "<redacted>" in out

    @pytest.mark.parametrize(
        "text",
        [
            "eyJ" * 32000 + ".abcdefgh.x",
            "-eyJ" * 24000 + ".abcdefgh",
            ("eyJ" * 20 + ".") * 1600,
        ],
        ids=["short-third-segment", "short-second-dot", "many-dotted-runs"],
    )
    def test_many_jwt_prefixes_with_dots_are_scanned_in_budget(self, text: str) -> None:
        run_within_cpu_budget(
            lambda: _mod.redact_secrets(text), ceiling_s=LONG_RUN_MAX_CPU_SECONDS
        )
