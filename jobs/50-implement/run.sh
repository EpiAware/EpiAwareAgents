#!/usr/bin/env bash
# 50-implement — 23:00, Sonnet (mid tier), actor + a fresh-context reviewer.
# THE crown-jewel job and where the WRITE PATH turns on (DESIGN §5.7, §9 v2/v3).
#
# Throttle by REVIEW DEBT, not the clock (R13): do not dequeue while > 3 open
# agent PRs await human review. Select
#   ea:designed ∧ difficulty:<ALLOWED FOR THIS REPO> ∧ ¬ea:in-progress
#   ∧ ¬ea:waiting-on-human ∧ ¬ea:agent-stuck ∧ ¬ea:needs-human
#   ∧ no open PR for the issue,
# in an ordered carry-over queue; stop dequeuing at 01:00.
#
# The allowed difficulty:* set is a POLICY-CONTROLLED, OPT-IN RAMP (DESIGN §9
# v3 "widen implement caps/difficulty"), never a clock or a model decision:
# policy/repos.yaml `implement_difficulty:` defaults to ["easy"] fleet-wide;
# widening to ["easy","medium"] or ["easy","medium","hard"] is a reviewed edit
# to that file, per repo or fleet-wide. implement.py.allowed_difficulties()
# and effort_for() are the single place this is read; run.sh never decides it
# itself. Widening WHICH issues get worked NEVER widens the blast radius of any
# ONE PR — the 400-line diff cap and the declared-file-set push guard
# (bin-host/finish-job) are unchanged by this knob, and medium/hard only ever
# get a documented, CEILING-CLAMPED extra turns/timeout budget (below), never
# an unbounded one.
#
# Per issue, ONE deterministic container flow (the MODEL never decides selection,
# never pushes, never opens/merges a PR — the host does all of that in code):
#   1. prepare: re-validate difficulty is still in the repo's allowed set,
#      load+validate the schema-constrained design record, staleness/dedup
#      checks, claim ea:in-progress, stage the actor task + declared set, and
#      compute this issue's (ceiling-clamped) actor turns/timeout for its
#      difficulty.
#   2. actor container implements from the design, STAYING inside the declared
#      file set, and runs the package tests locally.
#      - first step re-validates difficulty; on disagreement we relabel + dequeue
#        WITHOUT burning an ea:attempts count.
#   3. a SEPARATE fresh reviewer container (role reviewer) applies the changeset,
#      runs the tests, and returns a verdict; the actor fixes findings — max 2
#      loops. The reviewer's own turns/timeout do NOT scale with difficulty
#      (DESIGN §7.2's single review row) — only the review-loop COUNT is capped.
#   4. only AFTER internal review passes: push the branch via bin-host/finish-job
#      (byte-level guard), open a DRAFT PR via gh-write, rewrite the body from the
#      final diff, flip to ready, label ea:waiting-on-human + raise an attention
#      item (severity=review). Failed attempts live on a pushed epiaware-agent/**
#      branch with NO PR (no public graveyard), linked from the attention item.
#      3 failed attempts → dequeue + ea:agent-stuck.
#
# All GitHub effects go through bin-host/gh-write; all pushes through
# bin-host/finish-job; all events through bin/log-event. Tokens are minted per
# repo, single-repo, 1h, and never touch argv.
set -euo pipefail

# Environment-preparation budget, separate from the model wall clock:
# harness/bin/run-job instantiates + precompiles the package BEFORE the model
# starts, so a cold Julia build can no longer eat the actor's working time and
# then present as the model running out of road (policy/caps.yaml per_job).
SETUP_TIMEOUT="${EA_SETUP_TIMEOUT:-1800}"

HERE="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")" && pwd)"
# shellcheck source=/dev/null
. "$HERE/../_lib.sh"

if ea_night_halted; then
  ea_warn "night-halt marker present (low disk) — skipping implement"
  exit 0
fi

# Circuit breaker (DESIGN §7.4, integration-review MAJOR-1): amber/red pause
# implementation. scripts/budget.sh sets actions.implementation_paused.
if [ "$(ea_breaker_action implementation_paused)" = "true" ]; then
  ea_warn "circuit breaker: implementation paused (state/budget.json) — skipping"
  exit 0
fi

IMPL_STATE="$EA_STATE/implement"
mkdir -p -- "$IMPL_STATE" "$EA_WORK"

# --- budgets / gates (DESIGN §5.7, §7.2) ------------------------------------
REVIEW_DEBT_LIMIT="${EA_IMPL_REVIEW_DEBT:-$EA_REVIEW_DEBT_GATE}"  # >N open agent PRs → do not dequeue (shared gate, MINOR-3)
MAX_ISSUES="${EA_IMPL_MAX_ISSUES:-8}"           # host safety bound on a single run
MAX_REVIEW_LOOPS="${EA_IMPL_REVIEW_LOOPS:-2}"   # ≤2 loops/PR (DESIGN §7.2)
# the "easy" baseline (DESIGN §7.2) AND the fallback if prepare's own
# difficulty-scaled figures are ever absent; implement.py's effort_for() reads
# these SAME two env vars for its "easy" entry, so this is the one place that
# number is set. medium/hard get their own (ceiling-clamped) values from
# policy/repos.yaml `implement_effort:`, computed per-issue by prepare.
ACTOR_MAX_TURNS="${EA_IMPL_ACTOR_TURNS:-80}"
ACTOR_TIMEOUT="${EA_IMPL_ACTOR_TIMEOUT:-3600}"  # 60 min
REVIEW_MAX_TURNS="${EA_IMPL_REVIEW_TURNS:-15}"
REVIEW_TIMEOUT="${EA_IMPL_REVIEW_TIMEOUT:-900}" # 15 min
WINDOW_START="${EA_IMPL_WINDOW_START:-2100}"
DEQUEUE_CUTOFF="${EA_IMPL_DEQUEUE_CUTOFF:-0100}"

# dequeue only inside the nightly window [WINDOW_START, 24:00) ∪ [00:00, cutoff).
dequeue_allowed() {
  [ "${EA_IMPL_IGNORE_WINDOW:-0}" = "1" ] && return 0
  local n; n="10#$(date +%H%M)"
  if [ "$n" -ge "10#$WINDOW_START" ] || [ "$n" -lt "10#$DEQUEUE_CUTOFF" ]; then
    return 0
  fi
  return 1
}

if ! dequeue_allowed; then
  ea_warn "outside the implement dequeue window (>= $DEQUEUE_CUTOFF) — not starting new work"
  exit 0
fi

# ---------------------------------------------------------------------------
# 1. Review-debt preflight (fleet-wide). Count open agent PRs awaiting a human
#    across every enabled repo; if the fleet is over the limit, do nothing.
# ---------------------------------------------------------------------------
review_debt=0
while IFS=$'\t' read -r repo _tier _poll; do
  [ -n "$repo" ] || continue
  job_id="$(ea_job_id "dbt-${repo#*/}")"
  tok="$(ea_mint_token "$repo" implement "$job_id")" \
    || { ea_warn "$repo: debt token mint failed; skipping"; continue; }
  n="$(EA_GH_TOKEN="$tok" python3 "$HERE/implement.py" review-debt --repo "$repo" \
        2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("open_agent_prs",0))')" \
    || n=0
  review_debt=$((review_debt + ${n:-0}))
done < <(ea_policy_repos)

ea_warn "review debt (open agent PRs awaiting review): $review_debt (limit $REVIEW_DEBT_LIMIT)"
if [ "$review_debt" -gt "$REVIEW_DEBT_LIMIT" ]; then
  ea_warn "review debt over limit — throttling: no implementation dequeued tonight"
  exit 0
fi

# how many NEW agent PRs we may bring to a human this run (keep total ≤ limit+1;
# gh-write's per_night prs_opened cap is the hard backstop).
pr_budget=$(( REVIEW_DEBT_LIMIT + 1 - review_debt ))
[ "$pr_budget" -ge 0 ] || pr_budget=0
opened=0
processed=0

# ---------------------------------------------------------------------------
# 2. Per repo, per issue: the one-container flow.
# ---------------------------------------------------------------------------
while IFS=$'\t' read -r repo _tier _poll; do
  [ -n "$repo" ] || continue
  [ "$processed" -lt "$MAX_ISSUES" ] || { ea_warn "run issue cap reached"; break; }
  [ "$opened" -lt "$pr_budget" ] || { ea_warn "PR budget spent ($opened) — stopping"; break; }
  dequeue_allowed || { ea_warn "past dequeue cutoff — stopping"; break; }

  sel_job="$(ea_job_id "sel-${repo#*/}")"
  seltok="$(ea_mint_token "$repo" implement "$sel_job")" \
    || { ea_warn "$repo: select token mint failed"; continue; }

  numbers="$(EA_GH_TOKEN="$seltok" python3 "$HERE/implement.py" select \
              --repo "$repo" --state-dir "$IMPL_STATE" --job-id "$sel_job" \
              --max "$MAX_ISSUES" \
              | python3 -c 'import json,sys; print(" ".join(str(n) for n in json.load(sys.stdin)["selected"]))')" \
    || { ea_warn "$repo: select failed"; continue; }
  [ -n "$numbers" ] || { ea_warn "$repo: nothing eligible"; continue; }

  for number in $numbers; do
    [ "$processed" -lt "$MAX_ISSUES" ] || break
    [ "$opened" -lt "$pr_budget" ] || break
    dequeue_allowed || break

    job_id="$(ea_job_id "imp-${repo#*/}-$number")"
    tok="$(ea_mint_token "$repo" implement "$job_id")" \
      || { ea_warn "$repo#$number: token mint failed"; continue; }
    rtok="$(ea_mint_token "$repo" reader "$job_id-rv")" || rtok="$tok"

    actortask="$EA_WORK/$job_id.actor.json"
    reviewtask="$EA_WORK/$job_id.review.json"
    designf="$EA_WORK/$job_id.design.json"
    declaredf="$EA_WORK/$job_id.declared.txt"
    bundlef="$EA_WORK/$job_id.bundle.json"
    verdictf="$EA_WORK/$job_id.verdict.json"

    # 2a. prepare: design record + claim ea:in-progress + task/declared files.
    prep="$(EA_GH_TOKEN="$tok" python3 "$HERE/implement.py" prepare \
              --repo "$repo" --number "$number" --state-dir "$IMPL_STATE" \
              --job-id "$job_id" --out-actor-task "$actortask" \
              --design-out "$designf" --declared-out "$declaredf")" \
      || { ea_warn "$repo#$number: prepare errored"; continue; }
    pstatus="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))')"
    if [ "$pstatus" != "proceed" ]; then
      ea_warn "$repo#$number: prepare -> $pstatus (dequeue)"
      python3 "$HERE/implement.py" mark-done --repo "$repo" --number "$number" \
        --state-dir "$IMPL_STATE" || true
      rm -f -- "$actortask" "$designf" "$declaredf"
      continue
    fi
    branch="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin)["branch"])')"
    base="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin)["base"])')"
    attempt="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin)["attempt"])')"
    large_ok="$(printf '%s' "$prep" | python3 -c 'import json,sys; print("1" if json.load(sys.stdin).get("large_change_ok") else "0")')"
    large_flag=(); [ "$large_ok" = "1" ] && large_flag=(--large-change-ok)
    # difficulty + its BOUNDED, ceiling-clamped actor turns/timeout (DESIGN §9
    # v3): computed host-side by implement.py's effort_for(), never by the
    # model. Falls back to the "easy" baseline if an older prepare omits them
    # (defence in depth; prepare always sets both today).
    difficulty="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("difficulty","easy"))')"
    actor_max_turns="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("actor_max_turns", '"$ACTOR_MAX_TURNS"'))')"
    actor_timeout="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("actor_timeout_s", '"$ACTOR_TIMEOUT"'))')"
    processed=$((processed + 1))
    log-event job_started job=implement "repo=$repo" "number=$number" "difficulty=$difficulty" >/dev/null 2>&1 || true

    # 2b. ACTOR container: implement from the design, run tests. Mid tier, actor.
    set +e
    aws="$(EA_GH_TOKEN="$tok" ea-spawn --job-id "$job_id-a" --job-kind implement \
            --repo "$repo" --ref "$base" --tier mid --role actor --effort medium \
            --task-file "$actortask" --max-turns "$actor_max_turns" \
            --unit-timeout "$actor_timeout" \
              --setup-timeout "$SETUP_TIMEOUT")"
    arc=$?
    set -e
    if [ "$arc" -ne 0 ] || [ -z "${aws:-}" ]; then
      ea_warn "$repo#$number: actor container failed (rc=$arc)"
      EA_GH_TOKEN="$tok" python3 "$HERE/implement.py" fail-attempt --repo "$repo" \
        --number "$number" --attempt "$attempt" --branch "$branch" --base "$base" \
        --job-id "$job_id" || true
      python3 "$HERE/implement.py" mark-done --repo "$repo" --number "$number" \
        --state-dir "$IMPL_STATE" || true
      rm -f -- "$actortask" "$designf" "$declaredf" "$bundlef"; continue
    fi

    coll="$(python3 "$HERE/implement.py" collect --repo "$repo" --number "$number" \
              --workdir "$aws" --declared "$declaredf" --out-bundle "$bundlef")"
    cstatus="$(printf '%s' "$coll" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))')"

    # difficulty disagreement: relabel + dequeue, NO attempt burned (DESIGN §5.7).
    if [ "$cstatus" = "difficulty_disagree" ]; then
      newdiff="$(printf '%s' "$coll" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("difficulty","medium"))')"
      ea_warn "$repo#$number: actor reassessed difficulty -> $newdiff (relabel, no attempt)"
      EA_GH_TOKEN="$tok" python3 "$HERE/implement.py" relabel-diff --repo "$repo" \
        --number "$number" --difficulty "$newdiff" --from-difficulty "$difficulty" \
        --job-id "$job_id" || true
      python3 "$HERE/implement.py" mark-done --repo "$repo" --number "$number" \
        --state-dir "$IMPL_STATE" || true
      rm -f -- "$actortask" "$designf" "$declaredf" "$bundlef"; continue
    fi

    if [ "$cstatus" != "ok" ]; then
      ea_warn "$repo#$number: actor produced no usable change ($cstatus)"
      EA_GH_TOKEN="$tok" python3 "$HERE/implement.py" fail-attempt --repo "$repo" \
        --number "$number" --attempt "$attempt" --branch "$branch" --base "$base" \
        --bundle "$bundlef" --declared "$declaredf" --job-id "$job_id" \
        "${large_flag[@]}" || true
      python3 "$HERE/implement.py" mark-done --repo "$repo" --number "$number" \
        --state-dir "$IMPL_STATE" || true
      rm -f -- "$actortask" "$designf" "$declaredf" "$bundlef"; continue
    fi

    # 2c. review loop (≤ MAX_REVIEW_LOOPS): fresh reviewer container -> fix actor.
    approved=0
    loop=1
    while [ "$loop" -le "$MAX_REVIEW_LOOPS" ]; do
      python3 "$HERE/implement.py" review-task --repo "$repo" --number "$number" \
        --bundle "$bundlef" --design-file "$designf" --out-task "$reviewtask"

      set +e
      rws="$(EA_GH_TOKEN="$rtok" ea-spawn --job-id "$job_id-r$loop" --job-kind implement \
              --repo "$repo" --ref "$base" --tier mid --role reviewer --effort medium \
              --task-file "$reviewtask" --max-turns "$REVIEW_MAX_TURNS" \
              --unit-timeout "$REVIEW_TIMEOUT" \
              --setup-timeout "$SETUP_TIMEOUT")"
      rrc=$?
      set -e
      if [ "$rrc" -ne 0 ] || [ -z "${rws:-}" ]; then
        ea_warn "$repo#$number: reviewer container failed (rc=$rrc) — treating as not approved"
        break
      fi

      vd="$(python3 "$HERE/implement.py" verdict --workdir "$rws" --out-verdict "$verdictf")"
      if [ "$(printf '%s' "$vd" | python3 -c 'import json,sys; print("1" if json.load(sys.stdin).get("approved") else "0")')" = "1" ]; then
        approved=1; break
      fi
      ea_warn "$repo#$number: review loop $loop -> changes requested"
      [ "$loop" -lt "$MAX_REVIEW_LOOPS" ] || break

      # 2d. FIX actor container: apply prior changeset + address findings.
      fixtask="$EA_WORK/$job_id.fix$loop.json"
      python3 "$HERE/implement.py" fix-task --repo "$repo" --number "$number" \
        --bundle "$bundlef" --design-file "$designf" --verdict "$verdictf" \
        --out-task "$fixtask"
      set +e
      fws="$(EA_GH_TOKEN="$tok" ea-spawn --job-id "$job_id-f$loop" --job-kind implement \
              --repo "$repo" --ref "$base" --tier mid --role actor --effort medium \
              --task-file "$fixtask" --max-turns "$actor_max_turns" \
              --unit-timeout "$actor_timeout" \
              --setup-timeout "$SETUP_TIMEOUT")"
      frc=$?
      set -e
      rm -f -- "$fixtask"
      if [ "$frc" -ne 0 ] || [ -z "${fws:-}" ]; then
        ea_warn "$repo#$number: fix actor failed (rc=$frc)"; break
      fi
      fcoll="$(python3 "$HERE/implement.py" collect --repo "$repo" --number "$number" \
                --workdir "$fws" --declared "$declaredf" --out-bundle "$bundlef")"
      if [ "$(printf '%s' "$fcoll" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))')" != "ok" ]; then
        ea_warn "$repo#$number: fix produced no usable change"; break
      fi
      loop=$((loop + 1))
    done

    # 2e. finalize on pass; otherwise record a failed attempt (branch, no PR).
    if [ "$approved" = "1" ]; then
      set +e
      fin="$(EA_GH_TOKEN="$tok" python3 "$HERE/implement.py" finalize --repo "$repo" \
              --number "$number" --bundle "$bundlef" --design-file "$designf" \
              --branch "$branch" --base "$base" --declared "$declaredf" \
              --job-id "$job_id" "${large_flag[@]}")"
      finrc=$?
      set -e
      if [ "$finrc" -eq 0 ]; then
        opened=$((opened + 1))
        pr="$(printf '%s' "$fin" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("pr",""))' 2>/dev/null || true)"
        ea_warn "$repo#$number: draft->ready PR #$pr opened; ea:waiting-on-human set"
        log-event job_finished job=implement "repo=$repo" "number=$number" >/dev/null 2>&1 || true
      elif [ "$finrc" -eq 12 ]; then
        # branch pushed but PR did not open: attempt branch with no PR.
        ea_warn "$repo#$number: pushed but PR open failed — recording failed attempt"
        EA_GH_TOKEN="$tok" python3 "$HERE/implement.py" fail-attempt --repo "$repo" \
          --number "$number" --attempt "$attempt" --branch "$branch" --base "$base" \
          --already-pushed --job-id "$job_id" || true
      else
        # nothing pushed (finish-job refused) — finish-job already raised its own
        # attention; record the failed attempt (no branch to link).
        ea_warn "$repo#$number: finish-job refused the push — failed attempt"
        EA_GH_TOKEN="$tok" python3 "$HERE/implement.py" fail-attempt --repo "$repo" \
          --number "$number" --attempt "$attempt" --branch "$branch" --base "$base" \
          --job-id "$job_id" || true
      fi
    else
      ea_warn "$repo#$number: internal review did not pass in $MAX_REVIEW_LOOPS loop(s)"
      EA_GH_TOKEN="$tok" python3 "$HERE/implement.py" fail-attempt --repo "$repo" \
        --number "$number" --attempt "$attempt" --branch "$branch" --base "$base" \
        --bundle "$bundlef" --declared "$declaredf" --job-id "$job_id" \
        "${large_flag[@]}" || true
    fi

    python3 "$HERE/implement.py" mark-done --repo "$repo" --number "$number" \
      --state-dir "$IMPL_STATE" || true
    rm -f -- "$actortask" "$reviewtask" "$designf" "$declaredf" "$bundlef" "$verdictf"
  done
done < <(ea_policy_repos)

ea_warn "implement run complete: $processed issue(s) attempted, $opened PR(s) opened, debt was $review_debt"
