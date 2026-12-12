#!/usr/bin/env bash
# Symlink cw slash commands, skill directories, and helper scripts, and copy
# subagents, into ~/.claude/
#
# SAFETY INVARIANT (manifest-scoped prune):
#   This script tracks every path it installs in ~/.claude/.cw-skills-manifest.
#   On subsequent runs it reads the PREVIOUS manifest and removes any entry
#   that is no longer in the current set — but ONLY if that entry was in the
#   previous manifest.  Paths not listed in the previous manifest are NEVER
#   touched.  This guarantees that foreign skills installed by other tools
#   (peon-ping-*, wiki-*, superpowers/*, etc.) are never deleted by cw.
#
# NOTE ON RELEASE INSTALLS (`cw skills install`):
#   The release path copies the same files into the same places and shares
#   the manifest above (same entry granularity) and the agent baseline store
#   below.  Its copies are real files and directories, possibly hand-edited,
#   and may include orphans it refused to delete.  Before this script replaces
#   a real command or skill directory that differs from the checkout's, or
#   prunes a command, skill or script entry that is not a link, it saves it
#   under ~/.claude/.cw-skills-backups/<stamp>/ and says so on stderr.  A
#   completed run removes the release receipt (.cw-skills-receipt.json).
#
# NOTE ON AGENTS (~/.claude/agents):
#   On a typical setup this path is a SYMLINK into the global-claude repo, so
#   installing agents writes through it and leaves that repo with uncommitted
#   changes.  That is expected: global-claude is the store of record for agents,
#   and the diff is meant to be reviewed and committed there.  The prune rule
#   above still holds — an agent that exists only in global-claude never enters
#   this manifest, so it is never removed by cw.
#
# NOTE ON SCRIPTS (~/.claude/scripts):
#   Same layout as agents on a typical setup — the path is global-claude's
#   scripts/ directory.  cw's .claude/scripts/ is the authoritative copy of the
#   scripts its own commands invoke (prep_pr_state.py, prep_pr_finalize.py,
#   review_monitor.py, ...), so each file is symlinked in individually — never
#   the directory, which would clobber scripts that exist only in global-claude.
#   A regular file already at the destination is a tracked duplicate that goes
#   stale (#2090: a prep_pr_state.py three versions behind silently stripped
#   /prep-pr's gate-timeout ladder); it is replaced with the symlink and named
#   in the summary so it can be `git rm --cached` from global-claude.  If its
#   bytes differ from what cw installs (hand-edits, a newer copy), they are
#   kept beside the link as <name>.pre-symlink.bak first — ln -sf unlinks the
#   old content, and a reversal path should be a file, not git archaeology.
#
#   Overwrite safety (#1784): a baseline shadow-copy store at
#   ~/.claude/.cw-agents-baseline/ records the exact content cw itself last
#   wrote for each installed agent.  On each run, before copying an agent
#   file: if the destination doesn't exist yet, or matches the source, or
#   matches the recorded baseline, the copy proceeds normally (this also
#   covers the ordinary "cw's source legitimately changed" case with zero
#   added friction).  Otherwise the destination has been hand-edited (or has
#   unknown provenance, e.g. no baseline was ever recorded) and the script
#   refuses to overwrite it, printing the source/destination paths and
#   exiting non-zero.  Pass --force to overwrite anyway.
#
# PORTABILITY:
#   Targets bash 3.2 (macOS /bin/bash) as well as modern bash on Linux.  Do not
#   introduce namerefs (`local -n`, bash 4.3+), associative arrays, or `readarray`.
#   Empty arrays are expanded via the "${arr[@]+"${arr[@]}"}" idiom because
#   `set -u` errors on a bare "${arr[@]}" when the array is empty under 3.2.
set -euo pipefail

# --force bypasses the agent overwrite-safety check below (#1784), matching
# the repo-wide --force convention (cli/sessions.py, cli/spawn.py,
# worktree_gc.py). No other flags are accepted.
FORCE=0
for arg in "$@"; do
    case "$arg" in
        --force) FORCE=1 ;;
        *)
            echo "Error: unknown argument: $arg" >&2
            exit 1
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

# _read_exclusions <file> — print the file's non-empty lines; nothing if absent.
_read_exclusions() {
    [ -f "$1" ] || return 0
    local line
    while IFS= read -r line || [ -n "$line" ]; do
        [ -n "$line" ] || continue
        printf '%s\n' "$line"
    done < "$1"
}

# Project-scoped commands and agents that must NEVER be installed globally are
# marked in their own frontmatter with `project-scope: true`.
#
# Why: /prep-pr resolves /ship-it against the *current project's*
# .claude/commands/ship-it.md and treats its absence as a BLOCK (see
# .claude/commands/auto-dev-finalize.md).  A global copy would make every other
# repo look like it has one, then ship it with claude-workspace's conventions —
# origin/main base, this repo's test plan, its finalize scripts.  A throwaway
# experiment agent (spike-isolated) would otherwise sit in every repo's agent
# picker forever.
#
# The same rule is read by cw doctor's skills-commands-drift check and by
# `cw skills install` (src/cw/skills_bundle.py, is_project_scoped): the first
# line is exactly `---`, and a line before the closing `---` is
# `project-scope: true`.  Line-based on purpose: command frontmatter is not
# always valid YAML.
#
# _is_project_scoped <file> — exit 0 when the file is project-scoped.
_is_project_scoped() {
    awk 'NR == 1 { if ($0 != "---") exit; next }
         $0 == "---" { exit }
         /^project-scope:[ \t]*true[ \t]*$/ { found = 1; exit }
         END { exit !found }' "$1"
}

# Repo-scoped scripts that must NEVER be installed into ~/.claude/scripts.
#
# Why: check_imports.py is this repo's CI smoke-import gate — it hard-codes
# repo-relative PYTHONPATH groups and means nothing outside this checkout.
# Entries are paths relative to .claude/scripts/ (e.g. `utils/foo.py`).
#
# scripts/excluded-scripts.txt is the single source of truth, read by this
# script, by cw doctor's skills-commands-drift check, and (packaged into the
# wheel) by `cw skills install`.
EXCLUDED_SCRIPTS_FILE="$SCRIPT_DIR/excluded-scripts.txt"
EXCLUDED_SCRIPTS=()
while IFS= read -r excluded_name; do
    EXCLUDED_SCRIPTS+=("$excluded_name")
done < <(_read_exclusions "$EXCLUDED_SCRIPTS_FILE")

# _is_excluded <candidate> [excluded...] — bash 3.2 safe (no namerefs).
# Call as: _is_excluded "$name" "${LIST[@]+"${LIST[@]}"}"
_is_excluded() {
    local candidate="$1"
    shift
    local excluded
    for excluded in "$@"; do
        if [ "$candidate" = "$excluded" ]; then
            return 0
        fi
    done
    return 1
}

COMMANDS_SRC="$PROJECT_DIR/.claude/commands"
SKILLS_SRC="$PROJECT_DIR/.claude/skills"
AGENTS_SRC="$PROJECT_DIR/.claude/agents"
SCRIPTS_SRC="$PROJECT_DIR/.claude/scripts"
CLAUDE_HOME="${HOME}/.claude"
COMMANDS_DST="$CLAUDE_HOME/commands"
SKILLS_DST="$CLAUDE_HOME/skills"
AGENTS_DST="$CLAUDE_HOME/agents"
SCRIPTS_DST="$CLAUDE_HOME/scripts"
MANIFEST="$CLAUDE_HOME/.cw-skills-manifest"

# Baseline shadow-copy store for agent overwrite-safety (#1784): one copy per
# installed agent file, holding the exact content cw itself last wrote there.
# This is what lets the agent-copy loop below tell "cw's own source legitimately
# changed" apart from "something else edited the destination directly" —
# mtime doesn't work (plain cp resets mtime to now on every write), and git
# status doesn't work either (a normal cw install intentionally leaves
# global-claude's copy uncommitted, per the NOTE ON AGENTS above).
AGENTS_BASELINE_DIR="$CLAUDE_HOME/.cw-agents-baseline"

# ---------------------------------------------------------------------------
# 1. Validate source directories
# ---------------------------------------------------------------------------
if [ ! -d "$COMMANDS_SRC" ]; then
    echo "Error: Commands source not found: $COMMANDS_SRC" >&2
    exit 1
fi

# -p is a no-op when the path is an existing dir OR a symlink to one, so this is
# safe for the agents symlink-into-global-claude layout described above.
mkdir -p "$COMMANDS_DST" "$SKILLS_DST" "$AGENTS_DST" "$AGENTS_BASELINE_DIR"

# _detect_mv_nofollow (#3662): set MV_NOFOLLOW to the mv flag that renames over
# a symlink-to-directory WITHOUT moving the source inside it: -T (GNU) or -h
# (BSD). Empty when neither works, and the skill-directory relink then falls
# back to rm -rf + ln -s. Probed functionally, not by platform name, because
# `mv -T` is GNU-only and `mv -h` is BSD-only.
_detect_mv_nofollow() {
    local scratch flag ok
    MV_NOFOLLOW=""
    scratch="$(mktemp -d)" || return 0
    for flag in -T -h; do
        mkdir "$scratch/dir"
        ln -s "$scratch/dir" "$scratch/link"
        : > "$scratch/src"
        ok=0
        if mv -f "$flag" "$scratch/src" "$scratch/link" 2>/dev/null \
            && [ ! -L "$scratch/link" ] && [ -f "$scratch/link" ] \
            && [ ! -e "$scratch/dir/src" ]; then
            ok=1
        fi
        rm -rf "$scratch/dir" "$scratch/link" "$scratch/src"
        if [ "$ok" -eq 1 ]; then
            MV_NOFOLLOW="$flag"
            break
        fi
    done
    rm -rf "$scratch"
}
_detect_mv_nofollow

# _link_atomic <target> <dst> (#3662): make dst a symlink to target with no
# window in which dst is absent. The link is built beside dst under a hidden
# temp name and renamed over dst, so readers see the old link or the new one,
# never nothing. Already-correct links are left untouched (no mtime change).
# Refuses a real directory at dst; a symlink-to-directory needs MV_NOFOLLOW
# and returns 1 without it, so the caller can fall back.
_link_atomic() {
    local target="$1" dst="$2" tmp rc
    if [ -L "$dst" ] && [ "$(readlink "$dst")" = "$target" ]; then
        return 0
    fi
    if [ -d "$dst" ] && [ ! -L "$dst" ]; then
        echo "install-skills: refusing to replace real directory $dst" >&2
        return 1
    fi
    if [ -d "$dst" ] && [ -z "$MV_NOFOLLOW" ]; then
        return 1
    fi
    tmp="$(dirname "$dst")/.$(basename "$dst").cw-tmp.$$"
    rm -f "$tmp"
    if ! ln -s "$target" "$tmp"; then
        rm -f "$tmp"
        return 1
    fi
    rc=0
    if [ -d "$dst" ]; then
        mv -f "$MV_NOFOLLOW" "$tmp" "$dst" || rc=$?
    else
        mv -f "$tmp" "$dst" || rc=$?
    fi
    if [ "$rc" -ne 0 ]; then
        rm -f "$tmp"
        return "$rc"
    fi
    return 0
}

# Real files and directories this run is about to replace with a link, or to
# prune, are saved here first.  After a release install (`cw skills install`)
# commands, skills and scripts are real copies that may carry hand edits or be
# orphans the release installer refused to delete; switching to this checkout
# install must not lose them.  The directory sits outside the loaded roots so
# a saved skill is never loaded.
BACKUP_ROOT="$CLAUDE_HOME/.cw-skills-backups"
BACKUP_DIR=""

# _backup_entry <entry> <cp|mv>: cp leaves the original for _link_atomic
# to rename over; mv takes it out of the way.
_backup_entry() {
    local entry="$1" how="$2" saved
    if [ -z "$BACKUP_DIR" ]; then
        mkdir -p "$BACKUP_ROOT"
        BACKUP_DIR="$(mktemp -d "$BACKUP_ROOT/$(date -u +%Y%m%dT%H%M%SZ).XXXXXX")"
    fi
    saved="$BACKUP_DIR/$entry"
    mkdir -p "$(dirname "$saved")"
    if [ "$how" = "cp" ]; then
        cp -p "$CLAUDE_HOME/$entry" "$saved"
    else
        mv "$CLAUDE_HOME/$entry" "$saved"
    fi
    echo "WARNING: kept a copy of $entry (backup: $saved)." >&2
}

# _agent_conflict_reason <src_file> <dst_file> <baseline_file>
# Echoes a reason and returns 0 if installing src_file over dst_file would
# clobber a change cw did not itself make. Returns 1 (safe to install) when
# dst_file doesn't exist yet, is byte-identical to src_file, or is
# byte-identical to the recorded baseline (i.e. nothing has touched it since
# cw last wrote it there).
_agent_conflict_reason() {
    local src_file="$1"
    local dst_file="$2"
    local baseline_file="$3"

    if [ ! -e "$dst_file" ]; then
        return 1
    fi
    if cmp -s "$src_file" "$dst_file"; then
        return 1
    fi
    if [ -f "$baseline_file" ] && cmp -s "$baseline_file" "$dst_file"; then
        return 1
    fi
    if [ ! -f "$baseline_file" ]; then
        echo "destination differs from cw's source and cw has no record of installing it (no baseline on file)"
        return 0
    fi
    echo "destination differs from cw's source and from the last copy cw installed — something other than cw modified it"
    return 0
}

# _warn_script_local_changes <rel> <dst_file> <backup>
_warn_script_local_changes() {
    local rel="$1"
    local dst_file="$2"
    local backup="$3"

    {
        echo "WARNING: replaced $rel with local changes (backup: $backup)."
        echo ""
        if [ "$rel" = "review_monitor.py" ]; then
            echo "  Machine-local review-monitor config (CANONICAL_REPO_PATHS) is not"
            echo "  preserved by symlinking. Reapply it via the CW_CANONICAL_REPO_PATHS"
            echo "  JSON env var (see docs/INSTALL.md) instead of re-editing $dst_file."
        else
            echo "  If $rel reads machine-local config, check"
            echo "  .claude/scripts/utils/runtime_paths.py for a supported env-var"
            echo "  override before reapplying changes by hand."
        fi
    } >&2
}

# _print_agent_conflict <name> <src_file> <dst_file> <reason>
_print_agent_conflict() {
    local name="$1"
    local src_file="$2"
    local dst_file="$3"
    local reason="$4"

    {
        echo "ERROR: refusing to overwrite a modified agent spec."
        echo ""
        echo "  agent:               $name"
        echo "  cw source:           $src_file"
        echo "  install destination: $dst_file"
        echo "  reason:              $reason"
        echo ""
        echo "  To keep those changes:  re-import them into claude-workspace, commit, and re-run."
        echo "  To discard and overwrite: ./scripts/install-skills.sh --force"
    } >&2
}

# _agent_prune_conflict_reason <baseline_file> <dst_file>
# Mirrors _agent_conflict_reason for the prune path: echoes a reason and
# returns 0 if deleting dst_file (whose source no longer exists in this run's
# scan) would discard a change cw did not itself make. Returns 1 (safe to
# prune) when dst_file is byte-identical to the recorded baseline (i.e.
# nothing has touched it since cw last wrote it there).
_agent_prune_conflict_reason() {
    local baseline_file="$1"
    local dst_file="$2"

    if [ -f "$baseline_file" ] && cmp -s "$baseline_file" "$dst_file"; then
        return 1
    fi
    if [ ! -f "$baseline_file" ]; then
        echo "source removed and cw has no record of installing it (no baseline on file)"
        return 0
    fi
    echo "source removed and destination diverges from cw's last-installed copy"
    return 0
}

# _print_agent_prune_conflict <name> <dst_file> <reason>
_print_agent_prune_conflict() {
    local name="$1"
    local dst_file="$2"
    local reason="$3"

    {
        echo "ERROR: refusing to prune a modified agent spec."
        echo ""
        echo "  agent:               $name"
        echo "  install destination: $dst_file"
        echo "  reason:              $reason"
        echo ""
        echo "  To keep those changes:    re-add the source file to claude-workspace's"
        echo "                            .claude/agents/, commit, and re-run."
        echo "  To discard and prune it:  ./scripts/install-skills.sh --force"
    } >&2
}

# ---------------------------------------------------------------------------
# 2. Build the NEW manifest (what this run will install)
# ---------------------------------------------------------------------------
new_entries=()

cmd_count=0
excluded_count=0
for src_file in "$COMMANDS_SRC"/*.md; do
    [ -f "$src_file" ] || continue
    name="$(basename "$src_file")"
    if _is_project_scoped "$src_file"; then
        excluded_count=$((excluded_count + 1))
        continue
    fi
    # A real copy (a release install's, possibly hand-edited) is saved
    # before the link is renamed over it; an identical one has nothing to keep.
    if [ -f "$COMMANDS_DST/$name" ] && [ ! -L "$COMMANDS_DST/$name" ] \
        && ! cmp -s "$src_file" "$COMMANDS_DST/$name"; then
        _backup_entry "commands/$name" cp
    fi
    _link_atomic "$src_file" "$COMMANDS_DST/$name"
    new_entries+=("commands/$name")
    cmd_count=$((cmd_count + 1))
done

agent_count=0
excluded_agent_count=0
agent_conflicts=()
if [ -d "$AGENTS_SRC" ]; then
    for src_file in "$AGENTS_SRC"/*.md; do
        [ -f "$src_file" ] || continue
        name="$(basename "$src_file")"
        if _is_project_scoped "$src_file"; then
            excluded_agent_count=$((excluded_agent_count + 1))
            continue
        fi

        dst_file="$AGENTS_DST/$name"
        baseline_file="$AGENTS_BASELINE_DIR/$name"

        # See _agent_conflict_reason above. Skipped entirely when --force is
        # passed. The `if` condition (rather than a plain `reason=$(...)`
        # assignment) is deliberate: under `set -e`, a bare assignment from a
        # command substitution that returns non-zero (the "safe" case here)
        # would abort the whole script.
        if [ "$FORCE" -eq 0 ] && reason="$(_agent_conflict_reason "$src_file" "$dst_file" "$baseline_file")"; then
            _print_agent_conflict "$name" "$src_file" "$dst_file" "$reason"
            agent_conflicts+=("$name")
            continue
        fi

        cp -p "$src_file" "$dst_file"
        cp -p "$src_file" "$baseline_file"
        new_entries+=("agents/$name")
        agent_count=$((agent_count + 1))
    done
fi

skill_count=0
if [ -d "$SKILLS_SRC" ]; then
    for src_dir in "$SKILLS_SRC"/*/; do
        [ -d "$src_dir" ] || continue
        skill_name="$(basename "$src_dir")"
        src_dir_abs="${src_dir%/}"
        dst_dir="$SKILLS_DST/$skill_name"

        # Steady-state correctness (not just migration): ln -sf alone silently
        # fails to replace a regular directory (places the link *inside* it) or
        # an existing symlink pointing at the wrong directory (follows it and
        # drops the new link inside THAT dir — readlink still shows the stale
        # target, nothing errors). -e alone also misses a *broken* existing
        # symlink (dangling because its old target vanished) — bare ln -s
        # would then refuse outright since the directory entry still exists.
        # -L catches that case too. Clear first, then link, every run.
        #
        # Already-correct is a THIRD state, not just "no clear needed": if
        # dst_dir is already a symlink resolving to src_dir_abs, `ln -s` must
        # be skipped entirely, not just the `rm -rf`. dst_dir still exists at
        # that point, and ln -s treats an existing destination that resolves
        # to a directory as "install inside that directory" rather than
        # replacing it — silently planting a self-referential symlink inside
        # the real source tree on every steady-state re-run (#1535 review).
        # #3662: a wrong link (or a dangling one) is replaced by rename, so
        # the path is never absent mid-install. rm -rf stays only for a real
        # directory (the migration case) and for hosts with no safe rename.
        #
        # A real directory that differs from the checkout's (a release
        # install's copy with hand edits or added files) is moved to the
        # backup directory first, so the rm -rf below has nothing to lose.
        if [ -e "$dst_dir" ] && [ ! -L "$dst_dir" ] \
            && ! diff -r -x __pycache__ -x '*.pyc' "$src_dir_abs" "$dst_dir" >/dev/null 2>&1; then
            _backup_entry "skills/$skill_name" mv
        fi
        if [ -L "$dst_dir" ] && [ "$(readlink "$dst_dir")" = "$src_dir_abs" ]; then
            : # already correctly linked — nothing to do
        elif [ -n "$MV_NOFOLLOW" ] && { [ ! -d "$dst_dir" ] || [ -L "$dst_dir" ]; }; then
            _link_atomic "$src_dir_abs" "$dst_dir"
        else
            if [ -e "$dst_dir" ] || [ -L "$dst_dir" ]; then
                rm -rf "$dst_dir"
            fi
            ln -s "$src_dir_abs" "$dst_dir"
        fi

        new_entries+=("skills/$skill_name")
        skill_count=$((skill_count + 1))
    done
fi

script_count=0
excluded_script_count=0
replaced_scripts=()
backed_up_scripts=()
if [ -d "$SCRIPTS_SRC" ]; then
    mkdir -p "$SCRIPTS_DST"
    # find, not a glob: the tree nests (utils/ is a package the top-level
    # scripts import via Path(__file__).parent, so it must land beside them),
    # and links are made per FILE — never per directory — so a scripts/ or
    # utils/ that already holds files cw did not install keeps them (see the
    # NOTE ON SCRIPTS header). Byte-code caches are never installed.
    while IFS= read -r src_file; do
        [ -n "$src_file" ] || continue
        rel="${src_file#"$SCRIPTS_SRC"/}"
        if _is_excluded "$rel" "${EXCLUDED_SCRIPTS[@]+"${EXCLUDED_SCRIPTS[@]}"}"; then
            excluded_script_count=$((excluded_script_count + 1))
            continue
        fi
        dst_file="$SCRIPTS_DST/$rel"
        mkdir -p "$(dirname "$dst_file")"
        # A regular file here is a pre-existing copy of a script cw owns —
        # on the usual layout, global-claude's own tracked duplicate, which
        # is exactly the copy that goes stale. Replacing it is the point, but
        # it needs a matching `git rm --cached` over there, so record it.
        if [ -f "$dst_file" ] && [ ! -L "$dst_file" ]; then
            replaced_scripts+=("$rel")
            # ln -sf unlinks the old bytes. When they are more than the same
            # bytes cw is installing, keep them beside the link (see the NOTE
            # ON SCRIPTS header); a byte-identical copy has nothing to keep.
            if ! cmp -s "$src_file" "$dst_file"; then
                # Never overwrite an earlier generation: until the hand-over
                # is done, a checkout in global-claude can restore the tracked
                # file over the link, so this branch can fire again for the
                # same name with different bytes.
                backup="$dst_file.pre-symlink.bak"
                n=1
                while [ -e "$backup" ]; do
                    backup="$dst_file.pre-symlink.$n.bak"
                    n=$((n + 1))
                done
                cp -p "$dst_file" "$backup"
                backed_up_scripts+=("$backup")
                _warn_script_local_changes "$rel" "$dst_file" "$backup"
            fi
        fi
        _link_atomic "$src_file" "$dst_file"
        new_entries+=("scripts/$rel")
        script_count=$((script_count + 1))
    done < <(find "$SCRIPTS_SRC" -type f ! -name '*.pyc' ! -path '*/__pycache__/*' | LC_ALL=C sort)
fi

# Deferred abort: must happen here, after the skills loop but before the
# manifest write and (critically) the prune step below. A conflicting agent
# is deliberately withheld from new_entries above so its destination is left
# untouched — but the prune step treats any old-manifest entry absent from
# new_entries as an orphan and deletes it. Continuing past this point with a
# conflict pending would make this run's own prune logic delete the very
# hand-edited file this feature exists to protect. Landing this check after
# the skills loop (rather than before it, as originally shipped) means a
# conflicting agent no longer prevents unrelated commands/skills from
# installing on the same run.
if [ "${#agent_conflicts[@]}" -gt 0 ]; then
    echo "" >&2
    echo "ERROR: ${#agent_conflicts[@]} agent(s) have hand-edited destinations and were not installed:" >&2
    for conflicted_name in "${agent_conflicts[@]}"; do
        echo "  - $conflicted_name" >&2
    done
    exit 1
fi

# ---------------------------------------------------------------------------
# 3. Manifest-scoped prune: remove OLD entries absent from NEW set
# ---------------------------------------------------------------------------
prune_count=0
pruned_names=()

# Agents whose source disappeared AND whose destination diverges from the
# recorded baseline (or has no baseline at all) — refused, not pruned (#1784
# round 3). agent_prune_conflicts holds bare names for the summary print;
# agent_prune_conflicts_entries holds the full "agents/<name>" manifest
# paths so refused entries are carried forward into the manifest this run
# writes, rather than becoming untracked orphans this same run's own prune
# logic just deleted the safety net for.
agent_prune_conflicts=()
agent_prune_conflicts_entries=()

if [ -f "$MANIFEST" ]; then
    while IFS= read -r old_entry || [ -n "$old_entry" ]; do
        [ -n "$old_entry" ] || continue

        # Is this old entry still in the new set?
        found=0
        for new_entry in "${new_entries[@]+"${new_entries[@]}"}"; do
            if [ "$new_entry" = "$old_entry" ]; then
                found=1
                break
            fi
        done

        if [ "$found" -eq 0 ]; then
            target="$CLAUDE_HOME/$old_entry"
            # -e alone misses a broken symlink: once a command/skill's source
            # is removed from the repo, its ~/.claude symlink from a prior
            # run still resolves to nothing, so -e (which follows the link)
            # reports false and the orphan would never be pruned. -L catches
            # that case. rm -rf then safely removes a plain file, a real
            # directory (a pre-symlink-era copy), a symlink-to-file, a
            # symlink-to-dir (unlinks only the link — see the SAFETY
            # INVARIANT header), or a broken symlink, so one branch covers
            # every shape a prior install could have left behind.
            if [ -e "$target" ] || [ -L "$target" ]; then
                skip_prune=0
                # Agents are plain files that can be hand-edited directly.
                # Mirror the install-time overwrite-safety check: refuse to
                # delete on divergence from the recorded baseline, unless
                # --force is passed.  A command, skill or script entry that is
                # not a link was written by a release install (`cw skills
                # install`) and may carry hand edits, so it is moved to the
                # backup directory instead of deleted; it still counts as
                # pruned.  Under `set -e` a failed save stops the run before
                # anything is removed.
                case "$old_entry" in
                    commands/*|skills/*|scripts/*)
                        if [ ! -L "$target" ]; then
                            _backup_entry "$old_entry" mv
                        fi
                        ;;
                    agents/*)
                        if [ "$FORCE" -eq 0 ]; then
                            baseline_file="$AGENTS_BASELINE_DIR/${old_entry#agents/}"
                            if reason="$(_agent_prune_conflict_reason "$baseline_file" "$target")"; then
                                _print_agent_prune_conflict "${old_entry#agents/}" "$target" "$reason"
                                agent_prune_conflicts+=("${old_entry#agents/}")
                                agent_prune_conflicts_entries+=("$old_entry")
                                skip_prune=1
                            fi
                        fi
                        ;;
                esac

                if [ "$skip_prune" -eq 0 ]; then
                    rm -rf "$target"
                    prune_count=$((prune_count + 1))
                    pruned_names+=("$old_entry")
                    # A pruned agent's baseline entry must go too, so a future
                    # re-add under the same filename doesn't inherit stale
                    # baseline state left over from before it was removed (#1784).
                    case "$old_entry" in
                        agents/*)
                            rm -f "$AGENTS_BASELINE_DIR/${old_entry#agents/}"
                            ;;
                    esac
                fi
            fi
        fi
    done < "$MANIFEST"
fi

# ---------------------------------------------------------------------------
# 4. Write the new manifest (overwrite)
# ---------------------------------------------------------------------------
printf '%s\n' "${new_entries[@]+"${new_entries[@]}"}" "${agent_prune_conflicts_entries[@]+"${agent_prune_conflicts_entries[@]}"}" > "$MANIFEST"

# Deferred abort, mirroring the agent_conflicts pattern above: the while
# loop must run to completion first (so every legitimately-orphaned entry
# elsewhere in $MANIFEST still prunes) and the manifest write above must
# execute (so the carried-forward agent_prune_conflicts_entries persist)
# before this exits non-zero.
if [ "${#agent_prune_conflicts[@]}" -gt 0 ]; then
    echo "" >&2
    echo "ERROR: ${#agent_prune_conflicts[@]} orphaned agent(s) have hand-edited destinations and were not pruned:" >&2
    for conflicted_name in "${agent_prune_conflicts[@]}"; do
        echo "  - $conflicted_name" >&2
    done
    exit 1
fi

# Links supersede a release install's receipt once the run has completed:
# the copies it hashed are gone or saved.  Either deferred abort above leaves
# it, because that run did not finish replacing them.
rm -f "$CLAUDE_HOME/.cw-skills-receipt.json"

# ---------------------------------------------------------------------------
# 5. Summary
# ---------------------------------------------------------------------------
echo "cw skills installed:"
echo "  commands synced : $cmd_count"
echo "  commands skipped: $excluded_count (project-scoped)"
echo "  skill dirs synced: $skill_count"
echo "  agents synced   : $agent_count"
echo "  agents skipped  : $excluded_agent_count (experiment-scoped)"
echo "  scripts synced  : $script_count"
echo "  scripts skipped : $excluded_script_count (repo-scoped)"
echo "  orphans pruned  : $prune_count"

if [ "${#replaced_scripts[@]}" -gt 0 ]; then
    echo "  scripts replaced (regular file -> symlink):"
    for p in "${replaced_scripts[@]}"; do
        echo "    - scripts/$p"
    done
    echo "  If ~/.claude/scripts is a git checkout (global-claude), untrack each one"
    echo "  there — \`git rm --cached scripts/<name>\` plus a .gitignore entry — so the"
    echo "  symlink cw now owns stops showing up as a modified tracked file."
    if [ "${#backed_up_scripts[@]}" -gt 0 ]; then
        echo "  replaced copies that differed from cw's source were kept beside the link:"
        for p in "${backed_up_scripts[@]}"; do
            echo "    - $p"
        done
    fi
fi

if [ "${#pruned_names[@]}" -gt 0 ]; then
    echo "  pruned paths:"
    for p in "${pruned_names[@]}"; do
        echo "    - $p"
    done
fi
