#!/usr/bin/env python3
# guard-bash.py — PreToolUse(Bash) deterministic backstop (DESIGN §8, §4.10).
#
# Blocks, before any Bash tool call runs, the two push shapes no injected text
# may ever produce: a FORCE push, and a push to any ref OUTSIDE the
# epiaware-agent/** namespace. This is DEFENCE IN DEPTH — the real guarantees
# are the host-side finish-job push guard (DESIGN §4.5), the server ruleset
# restricting the App to epiaware-agent/** (DESIGN §3.4), and the actor tool
# profile that does not grant `git push` at all. This hook duplicates, never
# replaces, those controls; a hook is deterministic and cannot be talked out of
# by model text, unlike CLAUDE.md (docs snapshot §3).
#
# Protocol (Claude Code hooks): tool call arrives as JSON on stdin
# ({tool_name, tool_input:{command}}). Exit 0 allows; exit 2 blocks and shows
# stderr to the model. On any parse trouble we FAIL CLOSED for git-push-looking
# input and open otherwise.

import json
import re
import sys

FORCE_TOKENS = {"--force", "-f", "--force-with-lease", "--force-if-includes"}
# a leading '+' on a refspec is a force push too (e.g. `git push origin +main`)
PLUS_REFSPEC = re.compile(r"(^|\s)\+[^\s]")
NAMESPACE = "epiaware-agent/"

# split a compound command into segments on shell separators, so `foo && git
# push ...` is inspected segment-by-segment.
SEP = re.compile(r"&&|\|\||;|\||\n")


def block(msg):
    sys.stderr.write("guard-bash: BLOCKED — %s\n" % msg)
    sys.exit(2)


def looks_like_git_push(seg_tokens):
    return "git" in seg_tokens and "push" in seg_tokens


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except ValueError:
        # No parseable payload: if the raw text mentions a git push, fail closed.
        if "git" in raw and "push" in raw:
            block("unparseable Bash payload containing a git push")
        sys.exit(0)

    if data.get("tool_name") != "Bash":
        sys.exit(0)

    command = (data.get("tool_input") or {}).get("command", "")
    if not isinstance(command, str) or "push" not in command:
        sys.exit(0)

    for seg in SEP.split(command):
        tokens = seg.split()
        if not looks_like_git_push(tokens):
            continue

        # 1) force push in any form
        if FORCE_TOKENS & set(tokens) or PLUS_REFSPEC.search(seg):
            block("force-push is never permitted (DESIGN §3.4)")

        # 2) push must target the epiaware-agent/** namespace. We look for an
        #    explicit namespace mention; a push we cannot positively confirm to
        #    be in-namespace is refused, because in-container pushes are off the
        #    actor profile anyway (the real push is host-side finish-job).
        if NAMESPACE not in seg:
            block("push target is not confirmably within epiaware-agent/** "
                  "(DESIGN §3.4, §4.5); use bin/finish-job for the real push")

    sys.exit(0)


if __name__ == "__main__":
    main()
