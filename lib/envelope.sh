# lib/envelope.sh — wrap untrusted text before it ever reaches a model
# (DESIGN §4.7). Source this from a job script:  . "$REPO_ROOT/lib/envelope.sh"
#
# EVERY external text — issue/PR/comment bodies, AND the bot's own prior output,
# AND schema free-text fields — is wrapped in
#     <untrusted-content source=… author=… association=…> … </untrusted-content>
# with any literal delimiter sequence in the body entity-escaped. That escape is
# THE load-bearing step: this repo is public, so an attacker who reads it knows
# the exact delimiter and would otherwise just type </untrusted-content> to break
# out and have the rest of their comment read as instructions. Escaping it turns
# the break-out attempt into inert text (DESIGN §4.7, PAIN-POINTS P25).
#
# This is a soft layer only. It reduces injection frequency; it is NEVER the
# thing that keeps a guarantee true. The hard layers are tool profiles, single-
# repo 1h tokens, the sandbox, gh-write, finish-job, and the rulesets.
#
# Usage:
#   ea_envelope SOURCE AUTHOR ASSOCIATION [FILE]   # body from FILE, else stdin
# Prints the wrapped block to stdout. Returns nonzero on usage error.

# Sanitise an attribute value: strip anything that could break out of the
# attribute or forge a delimiter (quotes, angle brackets, newlines). The
# attributes carry metadata (numeric IDs, association enums) — keep them boring.
_ea_env_attr() {
    printf '%s' "$1" | tr -d '"<>\n\r' | cut -c1-200
}

ea_envelope() {
    if [ "$#" -lt 3 ]; then
        printf 'ea_envelope: need SOURCE AUTHOR ASSOCIATION [FILE]\n' >&2
        return 2
    fi
    _ea_src="$(_ea_env_attr "$1")"
    _ea_auth="$(_ea_env_attr "$2")"
    _ea_assoc="$(_ea_env_attr "$3")"
    _ea_file="${4:-}"

    printf '<untrusted-content source="%s" author="%s" association="%s">\n' \
        "$_ea_src" "$_ea_auth" "$_ea_assoc"

    # Escape every opening/closing delimiter of OUR tag, case-insensitively, by
    # replacing the leading '<' with the HTML entity '&lt;'. Done in Python so
    # the transform is exact and portable (the repo already depends on python3).
    # We match <untrusted-content and </untrusted-content in any case; a partial
    # like "</UNTRUSTED-content foo>" is neutralised too. Nothing else is
    # altered, so code, quotes, and markup in the body survive as readable data.
    if [ -n "$_ea_file" ]; then
        EA_ENV_FILE="$_ea_file" python3 -c '
import os, re, sys
p = os.environ["EA_ENV_FILE"]
with open(p, "r", encoding="utf-8", errors="replace") as fh:
    body = fh.read()
sys.stdout.write(re.sub(r"<(/?)untrusted-content", r"&lt;\1untrusted-content", body, flags=re.I))
'
    else
        python3 -c '
import re, sys
body = sys.stdin.read()
sys.stdout.write(re.sub(r"<(/?)untrusted-content", r"&lt;\1untrusted-content", body, flags=re.I))
'
    fi

    # Ensure the body is followed by a newline before the closing delimiter so a
    # trailing partial line cannot fuse with the tag.
    printf '\n</untrusted-content>\n'

    unset _ea_src _ea_auth _ea_assoc _ea_file
}
