# jobs/_lib.sh — shared helpers for the v1 job orchestrators (sourced, not run).
#
# The files under jobs/<NN>-<name>/run.sh are the HOST-SIDE orchestrators the
# scheduler reaches through bin/agentctl (DESIGN §2.1). They do the deterministic
# work — selection, idempotency, token minting, container spawn, applying
# mutations through the mediator, and event logging — and NEVER let a model make
# a security decision. This file is the small common toolbelt they share so each
# run.sh stays readable.
#
# It is NOT a job: agentctl only resolves jobs/[0-9][0-9]-*/run.sh, so the
# leading underscore keeps this out of the job namespace.
#
# Everything here obeys the repo's hard constraints (DESIGN §4.10):
#   * set -euo pipefail in every caller; we quote every expansion here;
#   * NO GitHub-sourced string is ever interpolated into a shell command — we
#     pass such values only as argv elements or over stdin/JSON;
#   * NO secrets are ever placed on argv or in a log; tokens live in env only;
#   * only ${EA_ROOT}-relative or documented install paths appear (DESIGN §4.2).

# --- locate the checkout ----------------------------------------------------
# REPO_ROOT is exported by agentctl; fall back to walking up from this file so
# a run.sh invoked directly (tests) still works.
if [ -z "${REPO_ROOT:-}" ]; then
  _ea_self="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
  REPO_ROOT="$_ea_self"
fi
export REPO_ROOT
EA_BIN="${EA_BIN:-$REPO_ROOT/bin}"
EA_HOST_BIN="${EA_HOST_BIN:-$REPO_ROOT/bin-host}"
export PATH="$EA_BIN:$PATH"

# --- required ephemeral-state layout (DESIGN §2.4) --------------------------
: "${EA_ROOT:?EA_ROOT must be set (ephemeral state root; see deploy/host.env.example)}"
EA_STATE="${EA_STATE:-$EA_ROOT/state}"
EA_WORK="${EA_WORK:-$EA_ROOT/work}"
EA_MIRRORS="${EA_MIRRORS:-$EA_ROOT/mirrors}"
export EA_STATE EA_WORK EA_MIRRORS

# --- host configuration (documented install defaults; overridable) ----------
# The broker is the sudo target installed in the ROOT-OWNED tree (DESIGN §3.3,
# R14). EA_SUDO is trusted host config (never GitHub text); word-splitting it is
# intentional so "sudo -n" works. Tests set EA_SUDO="" and point EA_TOKEN_BROKER
# at a local ./bin-host/ea-token.
EA_TOKEN_BROKER="${EA_TOKEN_BROKER:-/opt/epiaware-agent/EpiAwareAgents/bin-host/ea-token}"
EA_SUDO="${EA_SUDO-sudo -n}"
EA_GH_WRITE="${EA_GH_WRITE:-$EA_HOST_BIN/gh-write}"
EA_GH_API="${EA_GH_API:-$REPO_ROOT/lib/gh_api}"
EA_REPORTS_REPO="${EA_REPORTS_REPO:-EpiAware/EpiAwareAgentReports}"
EA_ORG="${EA_ORG:-EpiAware}"
EA_HANDLE="${EA_HANDLE:-epiaware-agent}"
# exported so the inline python helpers below (and the job Python files) see them
export EA_ORG EA_HANDLE EA_REPORTS_REPO EA_HOST_BIN EA_GH_WRITE EA_GH_API

# --- logging ----------------------------------------------------------------
ea_warn() { printf '%s: %s\n' "${EA_JOB:-job}" "$*" >&2; }
ea_die()  { ea_warn "$*"; exit "${2:-1}"; }

# ea_log TYPE key=value...  — the ONLY sanctioned reporter (DESIGN §6.1).
ea_log() { "$EA_BIN/log-event" "$@" || ea_warn "log-event failed: $1"; }

# --- token minting (broker; DESIGN §3.2) ------------------------------------
# Prints a 1-hour, single-repo, downscoped installation token to stdout. The
# token NEVER touches argv or a logfile; callers capture it into a variable and
# export it as EA_GH_TOKEN for the very next step only.
ea_mint_token() { # repo kind job_id
  [ "$#" -eq 3 ] || ea_die "ea_mint_token needs: repo kind job_id"
  if [ -n "$EA_SUDO" ]; then
    # shellcheck disable=SC2086  # EA_SUDO is trusted host config, split on purpose
    $EA_SUDO "$EA_TOKEN_BROKER" --repo "$1" --job-kind "$2" --job-id "$3"
  else
    "$EA_TOKEN_BROKER" --repo "$1" --job-kind "$2" --job-id "$3"
  fi
}

# --- a fresh, valid job-id (matches ea-token / ea-spawn strict patterns) -----
ea_job_id() { # suffix
  # capped at 58 so callers can append a short stage suffix (e.g. "-r"/"-a")
  # and still satisfy ea-spawn's <=64, [a-z0-9-], non-'-'-terminal id rule.
  printf '%s' "${EA_JOB:-job}-${1:-u}-$$-${RANDOM:-0}" \
    | tr 'A-Z' 'a-z' | tr -c 'a-z0-9-' '-' | cut -c1-58 | sed 's/-*$//'
}

# --- read-only GitHub GET via the shared wrapper (Retry-After aware) ---------
# EA_GH_TOKEN must be exported by the caller. Prints the JSON body to stdout;
# nonzero exit on HTTP >= 400 (so callers can branch on existence checks).
ea_ghget() { # path
  python3 "$EA_GH_API" GET "$1"
}

# --- mediated mutation (DESIGN §4.6). ALWAYS the path a model-driven change
# takes; enforces the verb allow-list and per-night/per-job caps in code. The
# JSON payload is passed over stdin, never argv, so no GitHub-sourced text is
# interpolated into the command line.
ea_ghwrite() { # verb repo [--job-id J] [--requester ID]  < json-on-stdin
  local verb="$1" repo="$2"; shift 2
  python3 "$EA_GH_WRITE" "$verb" --stdin-json --repo "$repo" "$@"
}

# --- policy: enabled repos + their tiers (DESIGN §2.2 policy/repos.yaml) -----
# Emits one TAB-separated line per enabled repo:  <repo>\t<tier>\t<poll_mentions>
# Parsed with the repo's own minimal YAML reader (bin/lib_mentions) so we take
# no third-party dependency. Falls back to the EA_REPOS env list (space or comma
# separated) when the policy file is absent (e.g. before the policy builder has
# landed it), so the job set is runnable in isolation.
ea_policy_repos() {
  local cfg="${EA_REPOS_CONFIG:-$REPO_ROOT/policy/repos.yaml}"
  if [ -r "$cfg" ]; then
    EA_REPOS_CONFIG="$cfg" python3 - "$cfg" <<'PY'
import os, re, sys
sys.path.insert(0, os.path.join(os.environ["REPO_ROOT"], "bin"))
import lib_mentions as lm
org = os.environ.get("EA_ORG", "EpiAware")
default_tier = "triage"

def emit(name, tier, poll):
    if name and str(name).startswith(org + "/"):
        print("%s\t%s\t%s" % (name, tier or default_tier, "1" if poll else "0"))

try:
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        text = fh.read()
    doc = lm.parse_yaml(text)
    if not isinstance(doc, dict):
        raise ValueError("repos.yaml is not a mapping")
    dflt = (doc.get("defaults") or {}).get("tier") if isinstance(doc.get("defaults"), dict) else None
    default_tier = dflt or default_tier
    for entry in (doc.get("repos") or []):
        if isinstance(entry, str):
            emit(entry, default_tier, True)
        elif isinstance(entry, dict):
            emit(entry.get("name") or entry.get("repo"),
                 entry.get("tier") or default_tier,
                 entry.get("poll_mentions", True))
except Exception as e:
    # Tolerant line-based fallback: the shared YAML reader currently rejects the
    # folded (`notes: >`) scalars in the real repos.yaml. Extract just the three
    # fields we need so the fleet is not inert while that is fixed upstream.
    sys.stderr.write("ea_policy_repos: structured parse failed (%s); "
                     "using line-based fallback\n" % e)
    name = tier = None; poll = True
    name_re = re.compile(r"^\s*-\s*(?:name|repo)\s*:\s*['\"]?([A-Za-z0-9._/-]+)")
    tier_re = re.compile(r"^\s+tier\s*:\s*['\"]?([A-Za-z]+)")
    poll_re = re.compile(r"^\s+poll_mentions\s*:\s*['\"]?(true|false)", re.I)
    in_repos = False
    for ln in text.splitlines():
        if re.match(r"^repos\s*:", ln):
            in_repos = True; continue
        if not in_repos:
            continue
        if re.match(r"^[A-Za-z]", ln):        # left the repos: block
            break
        m = name_re.match(ln)
        if m:
            if name:
                emit(name, tier, poll)
            name, tier, poll = m.group(1), None, True
            continue
        mt = tier_re.match(ln)
        if mt and name:
            tier = mt.group(1)
        mp = poll_re.match(ln)
        if mp and name:
            poll = mp.group(1).lower() == "true"
    if name:
        emit(name, tier, poll)
PY
  else
    ea_warn "policy/repos.yaml not found; using EA_REPOS fallback"
    local r
    for r in ${EA_REPOS//,/ }; do
      case "$r" in "$EA_ORG"/*) printf '%s\t%s\t%s\n' "$r" "${EA_REPO_TIER:-triage}" "1" ;; esac
    done
  fi
}

# --- envelope helper (DESIGN §4.7): wrap untrusted text as data --------------
# shellcheck source=/dev/null
[ -r "$REPO_ROOT/lib/envelope.sh" ] && . "$REPO_ROOT/lib/envelope.sh"

# --- the mandatory footer on every bot comment (CONTRIBUTING.md, product 3.2)
EA_FOOTER='epiaware-agent is EpiAware'"'"'s automated maintainer — problems? mention @Seabbs.'

# --- night-halt marker: 00-sync writes this when it hard-fails the night early
# (low disk); other jobs may honour it (DESIGN §5.2). Best-effort advisory.
EA_HALT_MARKER="${EA_HALT_MARKER:-$EA_STATE/night-halt}"
ea_night_halted() { [ -f "$EA_HALT_MARKER" ]; }

# --- circuit breaker (DESIGN §7.4) -----------------------------------------
# scripts/budget.sh (05:45) writes $EA_STATE/budget.json with a stable `level`
# (green|amber|red) and an `actions` block. Spend-y jobs consult it before
# working. FAIL SAFE: a missing/unreadable/garbled file yields empty (the caller
# treats that as "no restriction") — the breaker only ever REDUCES spend and its
# own absence must never halt the fleet.
EA_BUDGET_JSON="${EA_BUDGET_JSON:-$EA_STATE/budget.json}"
ea_breaker_action() {
  # $1 = action key (implementation_paused | design_max_per_night | ...).
  # Prints the value ("true"/"false"/number/string) or empty; never fails.
  [ -f "$EA_BUDGET_JSON" ] || { printf ''; return 0; }
  python3 - "$EA_BUDGET_JSON" "$1" 2>/dev/null <<'PY' || printf ''
import json, sys
try:
    v = (json.load(open(sys.argv[1])).get("actions") or {}).get(sys.argv[2])
    if isinstance(v, bool):
        sys.stdout.write("true" if v else "false")
    elif v is not None:
        sys.stdout.write(str(v))
except Exception:
    pass
PY
}

# Shared review-debt gate (integration-review MINOR-3): 50-implement's dequeue
# gate and 20-design's backlog coupling must not drift. Both read this one knob;
# a per-job override still wins if set.
EA_REVIEW_DEBT_GATE="${EA_REVIEW_DEBT_GATE:-3}"
