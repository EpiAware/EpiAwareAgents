#!/usr/bin/env bash
# scripts/budget.sh — the v1 interim spend guard (DESIGN §9 v1: "the full
# breaker is v2; v1 uses a hard nightly session cap + a weekly spend line in the
# email"). NO LLM. Runs at 05:45, BEFORE the 06:00 report, so the report's
# banner reads today's state (deploy/README.md; PAIN-POINTS P22).
#
# It reads the append-only event ledger bin/log-event writes
# ($EA_ROOT/state/events/<date>.jsonl), sums usage_sample api_equiv_usd and
# counts sessions over today and the rolling 7 days, compares against the
# v1_interim limits in policy/budget.yaml, and writes the live breaker view to
# $EA_ROOT/state/budget.json. It only ever *reduces* spend and never posts to
# GitHub — a red state pauses jobs via the marker agentctl reads next run.
#
# Resolved via `agentctl budget` -> scripts/budget.sh (bin/agentctl §74).
set -euo pipefail

HERE="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")" && pwd)"
REPO_ROOT="$(cd -- "$HERE/.." && pwd)"

: "${EA_ROOT:?EA_ROOT must be set (see deploy/host.env.example)}"
EVENTS_DIR="${EA_EVENTS:-$EA_ROOT/state/events}"
STATE_DIR="${EA_STATE:-$EA_ROOT/state}"
BUDGET_YAML="${EA_BUDGET_YAML:-$REPO_ROOT/policy/budget.yaml}"
OUT="$STATE_DIR/budget.json"
mkdir -p -- "$STATE_DIR"

MODE="report"
[ "${1:-}" = "--weekly-report" ] && MODE="weekly"   # v2: richer weekly email line

python3 - "$EVENTS_DIR" "$BUDGET_YAML" "$OUT" "$MODE" <<'PY'
import glob, json, os, sys
from datetime import datetime, timezone, timedelta

events_dir, budget_yaml, out_path, mode = sys.argv[1:5]

# --- config: v1_interim limits (fall back to documented defaults) -----------
limits = {"max_sessions_per_night": 40, "max_high_tier_sessions_per_night": 3}
try:
    import yaml
    with open(budget_yaml) as fh:
        cfg = yaml.safe_load(fh) or {}
    v1 = cfg.get("v1_interim") or {}
    for k in limits:
        if isinstance(v1.get(k), int):
            limits[k] = v1[k]
except Exception:
    pass  # missing/unparseable config -> documented defaults, never crash

# --- read the ledger: today + rolling 7 days --------------------------------
today = datetime.now(timezone.utc).date()
days = [today - timedelta(days=n) for n in range(7)]

def load(day):
    p = os.path.join(events_dir, "%s.jsonl" % day.isoformat())
    evs = []
    try:
        with open(p, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    evs.append(json.loads(ln))
                except ValueError:
                    continue
    except OSError:
        pass
    return evs

def usd(ev):
    try:
        return float(ev.get("api_equiv_usd") or 0)
    except (TypeError, ValueError):
        return 0.0

today_evs = load(today)
sessions_today = sum(1 for e in today_evs if e.get("type") == "usage_sample")
high_today = sum(1 for e in today_evs
                 if e.get("type") == "usage_sample" and e.get("tier") == "high")
spend_7d = round(sum(usd(e) for d in days for e in load(d)
                     if e.get("type") == "usage_sample"), 2)
spend_today = round(sum(usd(e) for e in today_evs
                        if e.get("type") == "usage_sample"), 2)
limit_errors_7d = sum(1 for d in days for e in load(d)
                      if e.get("type") == "usage_sample"
                      and (e.get("is_error") or e.get("limit_error")))

# --- v1 interim breaker: session caps only (spend is reported, not auto-cut) -
level = "green"
reasons = []
if sessions_today >= limits["max_sessions_per_night"]:
    level = "red"
    reasons.append("nightly session cap reached (%d)" % limits["max_sessions_per_night"])
if high_today >= limits["max_high_tier_sessions_per_night"]:
    if level != "red":
        level = "amber"
    reasons.append("high-tier session cap reached (%d)" % limits["max_high_tier_sessions_per_night"])

state = {
    "schema_version": 1,
    "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "level": level,                       # green | amber | red (agentctl reads this)
    "reasons": reasons,
    "sessions_today": sessions_today,
    "high_tier_sessions_today": high_today,
    "spend_today_usd": spend_today,
    "rolling_7d_api_equiv_usd": spend_7d,
    "limit_errors_7d": limit_errors_7d,
    "limits": limits,
}
tmp = out_path + ".tmp"
with open(tmp, "w") as fh:
    json.dump(state, fh, indent=2)
    fh.write("\n")
os.replace(tmp, out_path)

# one-line spend line for the daily email / report banner (stdout)
print("budget: %s | today %d sessions ($%.2f, %d high-tier) | 7d $%.2f, %d limit-errors"
      % (level, sessions_today, spend_today, high_today, spend_7d, limit_errors_7d))
PY
