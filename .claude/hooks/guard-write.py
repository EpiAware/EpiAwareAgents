#!/usr/bin/env python3
# guard-write.py — PreToolUse(Write|Edit|MultiEdit) deterministic backstop
# (DESIGN §8, §4.5 step 2, CLAUDE.md hard rules 2 & 7).
#
# Blocks, before any file-writing tool runs, two classes of write:
#   * writes OUTSIDE the job workspace (the fresh single-repo clone) — a write
#     to the host or another tree is an escape attempt;
#   * writes to enforcement-critical or CI-trust paths, matched CASE-
#     INSENSITIVELY (redteam m1): .github/workflows/**, CODEOWNERS (any dir),
#     and the fleet's own enforcement config (.claude/settings.json,
#     .claude/hooks/**, .claude/agents/**). Convention files (.claude/rules/**,
#     .claude/skills/**) stay writable — those are the legitimate targets of the
#     v2 retro's human-reviewed PRs (DESIGN §5.9, §4.9).
#
# This is DEFENCE IN DEPTH. The hard boundaries are the App having no
# Workflows-write permission (GitHub blocks such commits at the API level,
# DESIGN §3.1) and the host-side finish-job path validator (DESIGN §4.5). A hook
# is deterministic and not overridable by model text (docs snapshot §3).
#
# Protocol: JSON on stdin ({tool_name, tool_input:{file_path|edits}}). Exit 0
# allows; exit 2 blocks with a message. Fail closed on ambiguity.

import json
import os
import sys

# denied path prefixes / names, all lower-cased for case-insensitive matching.
DENIED_PREFIXES = (
    ".github/workflows/",
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".claude/hooks/",
    ".claude/agents/",
)
DENIED_BASENAMES = ("codeowners",)


def block(msg):
    sys.stderr.write("guard-write: BLOCKED — %s\n" % msg)
    sys.exit(2)


def workspace_root():
    # The clone root, in preference order. Claude Code sets CLAUDE_PROJECT_DIR;
    # the harness sets EA_WORKDIR (DESIGN §8); cwd is the last resort.
    root = os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("EA_WORKDIR") or os.getcwd()
    return os.path.realpath(root)


def check_path(path, root):
    if not path or not isinstance(path, str):
        block("write tool call with no file_path")

    # Resolve symlinks and normalise; a symlink pointing out of the workspace is
    # rejected by the realpath containment check below (redteam §4.5 step 2).
    real = os.path.realpath(path if os.path.isabs(path) else os.path.join(root, path))

    # 1) containment: the resolved path must be inside the workspace root.
    if real != root and not real.startswith(root + os.sep):
        block("write outside the job workspace: %s" % path)

    # 2) denied prefixes / basenames, matched on the workspace-relative path,
    #    case-insensitively.
    rel = os.path.relpath(real, root).replace(os.sep, "/").lower()
    for pref in DENIED_PREFIXES:
        if rel == pref.rstrip("/") or rel.startswith(pref):
            block("write to an enforcement/CI-trust path is refused: %s" % path)
    if os.path.basename(rel) in DENIED_BASENAMES:
        block("write to CODEOWNERS is refused (DESIGN §3.1, hard rule 2)")


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except ValueError:
        block("unparseable write payload")
        return

    tool = data.get("tool_name", "")
    if tool not in ("Write", "Edit", "MultiEdit"):
        sys.exit(0)

    root = workspace_root()
    ti = data.get("tool_input") or {}

    # Write/Edit carry file_path; MultiEdit may carry file_path + edits[].
    fp = ti.get("file_path")
    if fp:
        check_path(fp, root)
    # some tool variants pass a list of edits each with their own path
    for edit in (ti.get("edits") or []):
        if isinstance(edit, dict) and edit.get("file_path"):
            check_path(edit["file_path"], root)

    sys.exit(0)


if __name__ == "__main__":
    main()
