#!/usr/bin/env bash
# scripts/budget.sh — the v2 FULL CIRCUIT BREAKER (DESIGN §7.4), replacing the
# v1 interim guard ("v1 uses a hard nightly session cap + a weekly spend line
# in the email; the full breaker is v2"). Still NO LLM. Still runs at 05:45,
# BEFORE the 06:00 report (deploy/README.md; PAIN-POINTS P22), so the report's
# banner reads today's state.
#
# It reads the append-only event ledger bin/log-event writes
# ($EA_ROOT/state/events/<date>.jsonl) and the breaker thresholds in
# policy/budget.yaml (`breaker:` block, DESIGN §7.4), computes the four
# REAL-SPEND signals — rolling_7d_api_equiv_usd, limit_or_429_errors_7d,
# opus_sessions_7d, fallback_spend_month_gbp — derives green/amber/red, and
# writes the whole live view to $EA_ROOT/state/budget.json. `level` is the
# stable contract other jobs/`agentctl` read; everything else is detail.
#
# Design commitments this file upholds (DESIGN §7.3-7.4, PAIN-POINTS P6/P24):
#   * a signal whose amber/red bound is `null` in policy/budget.yaml (not yet
#     calibrated from shadow-mode data) is REPORTED but never trips a level —
#     a guessed threshold parks the fleet on its own amber line forever (P6);
#   * attacker-inducible volume (mentions, attention/stuck raises) is computed
#     SEPARATELY under `attacker_inducible` and NEVER feeds `level` — a public
#     issue flood must not be able to red the fleet or burn Sam's window
#     (P24); rate-limiting those sources is enforced upstream (gh-write's
#     per-requester/per-night caps, the mention job's own caps) — this file's
#     only job is to keep their volume out of the spend decision;
#   * "amber for >=3 consecutive days" sets `push_flag` (a push, not just a
#     site state) — streak state is carried inside budget.json itself
#     (`streak_anchor_*`), no separate file;
#   * recovery is automatic and the breaker only ever REDUCES spend: every run
#     recomputes `level` fresh from the trailing window, there is no latch;
#   * the v1 hard nightly session caps are kept as a FLOOR, never removed —
#     they can only push the level up, same as before.
#
# `level` -> `actions` mapping (DESIGN §7.4):
#   green  — normal operation.
#   amber  — pause implementation; cut design to 2/night.
#   red    — pause all subscription jobs except operator-authorized mentions
#            (via the metered fallback) and the near-free report.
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
[ "${1:-}" = "--weekly-report" ] && MODE="weekly"   # richer weekly email line

# Fallback (metered API) spend for the month, in GBP. Same convention as
# jobs/70-report/aggregate.py's --fallback-gbp: an authoritative host-supplied
# figure (the Console workspace is the real billing source, DESIGN §7.4)
# overrides the ledger approximation computed below when set.
EA_FALLBACK_SPEND_GBP="${EA_FALLBACK_SPEND_GBP:-}"
EA_DESIGN_NORMAL_PER_NIGHT="${EA_DESIGN_NORMAL_PER_NIGHT:-}"

python3 - "$EVENTS_DIR" "$BUDGET_YAML" "$OUT" "$MODE" \
          "$EA_FALLBACK_SPEND_GBP" "$EA_DESIGN_NORMAL_PER_NIGHT" <<'PY'
import glob, json, os, re, sys
from datetime import datetime, timezone, timedelta

(events_dir, budget_yaml, out_path, mode,
 fallback_gbp_env, design_normal_env) = sys.argv[1:7]

# --- config: v1 floor + breaker signal thresholds --------------------------
v1_limits = {"max_sessions_per_night": 40, "max_high_tier_sessions_per_night": 3}
signals_cfg = {
    "rolling_7d_api_equiv_usd":  {"amber": None, "red": None},
    "limit_or_429_errors_7d":    {"amber": 2,    "red": 5},
    "opus_sessions_7d":          {"amber": 18,   "red": 25},
    "fallback_spend_month_gbp":  {"amber": 25,   "red": 35},
}
# DESIGN §7.4's table uses ">" (strict) for these two signals and "≥" for
# limit/429 errors; honoured exactly rather than rounded to one operator.
STRICT_GT_SIGNALS = {"opus_sessions_7d", "fallback_spend_month_gbp"}
amber_persist_days_to_push = 3
calibrated = False
design_normal_per_night = 5   # DESIGN §7.2 cap: "5/night, backlog-coupled"

try:
    import yaml
    with open(budget_yaml) as fh:
        cfg = yaml.safe_load(fh) or {}
    v1 = cfg.get("v1_interim") or {}
    for k in v1_limits:
        if isinstance(v1.get(k), int):
            v1_limits[k] = v1[k]

    breaker_cfg = cfg.get("breaker") or {}
    calibrated = bool(breaker_cfg.get("calibrated", False))
    sig_src = breaker_cfg.get("signals") or {}
    for name, dflt in signals_cfg.items():
        entry = sig_src.get(name) or {}
        for bound in ("amber", "red"):
            # entry.get(...) returns None (not the default) when the yaml key
            # is explicitly `null` — that IS "not yet calibrated" (DESIGN §7.3).
            v = entry.get(bound, dflt[bound])
            signals_cfg[name][bound] = v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    apd = breaker_cfg.get("amber_persist_days_to_push")
    if isinstance(apd, int) and apd > 0:
        amber_persist_days_to_push = apd

    design_cap = ((cfg.get("jobs") or {}).get("design") or {}).get("cap")
    m = re.match(r"\s*(\d+)", str(design_cap or ""))
    if m:
        design_normal_per_night = int(m.group(1))
except Exception:
    pass  # missing/unparseable config -> documented defaults, never crash

if design_normal_env:
    try:
        design_normal_per_night = int(design_normal_env)
    except ValueError:
        pass

# --- read the ledger: today, rolling 7 days, and month-to-date -------------
today = datetime.now(timezone.utc).date()
days_7 = [today - timedelta(days=n) for n in range(7)]
month_prefix = today.strftime("%Y-%m")

_cache = {}
def load(day):
    if day in _cache:
        return _cache[day]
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
    _cache[day] = evs
    return evs

def load_month(prefix, max_back_days=31):
    evs, d = [], today
    for _ in range(max_back_days):
        if d.strftime("%Y-%m") != prefix:
            break
        evs.extend(load(d))
        d -= timedelta(days=1)
    return evs

def usd(ev):
    try:
        return float(ev.get("api_equiv_usd") or 0)
    except (TypeError, ValueError):
        return 0.0

today_evs = load(today)
week_evs = [e for d in days_7 for e in load(d)]
month_evs = load_month(month_prefix)

usage_today = [e for e in today_evs if e.get("type") == "usage_sample"]
usage_week = [e for e in week_evs if e.get("type") == "usage_sample"]
usage_month = [e for e in month_evs if e.get("type") == "usage_sample"]

sessions_today = len(usage_today)
high_today = sum(1 for e in usage_today if e.get("tier") == "high")

spend_today = round(sum(usd(e) for e in usage_today), 2)
spend_7d = round(sum(usd(e) for e in usage_week), 2)
limit_errors_7d = sum(1 for e in usage_week if e.get("is_error") or e.get("limit_error"))
opus_sessions_7d = sum(1 for e in usage_week if e.get("tier") == "high")

# Fallback (metered API) spend this month: host-authoritative env var wins
# (billing lives at Anthropic, DESIGN §7.4); else approximate from the
# ledger's api_equiv_usd for auth_mode=="api" sessions this month. The
# approximation treats USD api-equivalent as GBP (documented, conservative
# in the fleet's favour since GBP < USD historically) until the real Console
# figure is wired into EA_FALLBACK_SPEND_GBP.
fallback_gbp = None
if fallback_gbp_env:
    try:
        fallback_gbp = float(fallback_gbp_env)
    except ValueError:
        fallback_gbp = None
fallback_gbp_is_estimate = fallback_gbp is None
if fallback_gbp is None:
    fallback_gbp = round(
        sum(usd(e) for e in usage_month if e.get("auth_mode") == "api"), 2)

# --- attacker-inducible signals: SEPARATE, observational only (P24) --------
# Never enters `values`/`signals_out` below — kept out of the level decision
# entirely, not merely weighted down.
mentions_7d = sum(1 for e in week_evs
                  if e.get("type") in ("mention_handled", "mention_declined"))
attention_raises_7d = sum(1 for e in week_evs if e.get("type") == "attention_raise")

# --- evaluate the four real-spend signals -----------------------------------
values = {
    "rolling_7d_api_equiv_usd": spend_7d,
    "limit_or_429_errors_7d": limit_errors_7d,
    "opus_sessions_7d": opus_sessions_7d,
    "fallback_spend_month_gbp": fallback_gbp,
}
SEV_RANK = {"green": 0, "amber": 1, "red": 2}

def sig_level(name):
    amber, red = signals_cfg[name]["amber"], signals_cfg[name]["red"]
    if amber is None or red is None:
        return "unset"          # not yet calibrated (DESIGN §7.3/P6) — never trips
    v = values[name]
    if name in STRICT_GT_SIGNALS:
        if v > red:
            return "red"
        if v > amber:
            return "amber"
        return "green"
    if v >= red:
        return "red"
    if v >= amber:
        return "amber"
    return "green"

signals_out = {}
reasons = []
overall_rank = 0
for name in signals_cfg:
    lvl = sig_level(name)
    signals_out[name] = {
        "value": values[name],
        "amber": signals_cfg[name]["amber"],
        "red": signals_cfg[name]["red"],
        "level": lvl,
    }
    if lvl in ("amber", "red"):
        reasons.append("%s = %s (amber %s %s, red %s %s)" % (
            name, values[name],
            ">" if name in STRICT_GT_SIGNALS else ">=", signals_cfg[name]["amber"],
            ">" if name in STRICT_GT_SIGNALS else ">=", signals_cfg[name]["red"]))
        overall_rank = max(overall_rank, SEV_RANK[lvl])

# --- v1 hard nightly session caps: kept as a FLOOR, never removed ----------
hard_caps_tripped = []
if sessions_today >= v1_limits["max_sessions_per_night"]:
    hard_caps_tripped.append(
        "nightly session cap reached (%d)" % v1_limits["max_sessions_per_night"])
    overall_rank = max(overall_rank, SEV_RANK["red"])
if high_today >= v1_limits["max_high_tier_sessions_per_night"]:
    hard_caps_tripped.append(
        "high-tier session cap reached (%d)" % v1_limits["max_high_tier_sessions_per_night"])
    overall_rank = max(overall_rank, SEV_RANK["amber"])
reasons.extend(hard_caps_tripped)

level = {0: "green", 1: "amber", 2: "red"}[overall_rank]

# --- amber-streak tracking: >=N consecutive days sets a push flag ----------
# State rides inside the previous budget.json (`streak_anchor_*`) so no extra
# file is needed. A run on the SAME calendar day as the anchor is idempotent
# (does not re-increment); a run on a new day advances the streak only if
# yesterday's anchor was itself amber, otherwise resets. Any non-amber day
# (including red, which is its own escalation) resets the streak to 0 —
# recovery is automatic, never inflating a future streak.
prev = {}
try:
    with open(out_path, encoding="utf-8") as fh:
        prev = json.load(fh) or {}
except (OSError, ValueError):
    prev = {}

today_iso = today.isoformat()
yesterday_iso = (today - timedelta(days=1)).isoformat()
prev_streak = int(prev.get("amber_consecutive_days") or 0)
prev_anchor_date = prev.get("streak_anchor_date")
prev_anchor_level = prev.get("streak_anchor_level")

if prev_anchor_date == today_iso:
    # a second run on the SAME day (e.g. --weekly-report right after
    # --report): reflect the latest level without re-incrementing the streak,
    # except that a green->amber flip within the day still counts today as
    # amber-day-1 (so tomorrow's transition logic below has an anchor).
    if level == "amber":
        amber_streak = prev_streak if prev_anchor_level == "amber" else 1
    else:
        amber_streak = 0
elif level == "amber":
    amber_streak = (prev_streak + 1
                     if prev_anchor_date == yesterday_iso and prev_anchor_level == "amber"
                     else 1)
else:
    amber_streak = 0
anchor_date, anchor_level = today_iso, level

push_flag = amber_streak >= amber_persist_days_to_push

# --- level -> actions (DESIGN §7.4) -----------------------------------------
actions = {
    "implementation_paused": level in ("amber", "red"),
    "design_max_per_night": {"green": design_normal_per_night, "amber": 2, "red": 0}[level],
    "mentions_operator_only": level == "red",
    "subscription_jobs_paused": level == "red",
    "report_allowed": True,   # near-free; never paused (DESIGN §7.4)
}

state = {
    "schema_version": 2,
    "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "date": today_iso,
    "level": level,                        # green | amber | red — the stable
                                            # contract agentctl / job scripts read.
    "reasons": reasons,
    "calibrated": calibrated,
    "signals": signals_out,
    "hard_caps": {
        "sessions_today": sessions_today,
        "max_sessions_per_night": v1_limits["max_sessions_per_night"],
        "high_tier_sessions_today": high_today,
        "max_high_tier_sessions_per_night": v1_limits["max_high_tier_sessions_per_night"],
        "tripped": hard_caps_tripped,
    },
    "actions": actions,
    "amber_consecutive_days": amber_streak,
    "push_flag": push_flag,
    "streak_anchor_date": anchor_date,
    "streak_anchor_level": anchor_level,
    "attacker_inducible": {
        "note": ("observational only — never contributes to `level` "
                 "(DESIGN §7.4, PAIN-POINTS P24)"),
        "mentions_7d": mentions_7d,
        "attention_raises_7d": attention_raises_7d,
    },
    "spend_today_usd": spend_today,
    "fallback_spend_gbp_month_to_date": fallback_gbp,
    "fallback_spend_is_estimate": fallback_gbp_is_estimate,
    "limits": v1_limits,
}
tmp = out_path + ".tmp"
with open(tmp, "w") as fh:
    json.dump(state, fh, indent=2)
    fh.write("\n")
os.replace(tmp, out_path)

line = ("budget: %s | today %d sessions ($%.2f, %d high-tier) | "
        "7d $%.2f spend, %d limit-errors, %d opus | fallback £%.2f MTD%s"
        % (level, sessions_today, spend_today, high_today, spend_7d,
           limit_errors_7d, opus_sessions_7d, fallback_gbp,
           " (est.)" if fallback_gbp_is_estimate else ""))
if push_flag:
    line += " | AMBER %dd running — push" % amber_streak
if mode == "weekly":
    line += (" | wk observational: %d mentions, %d attention-raises (never "
             "affects level)" % (mentions_7d, attention_raises_7d))
print(line)
PY
