#!/usr/bin/env bash
# 20-design — 22:00, Opus by default / Sonnet for difficulty:easy (D5), reader
# role. Turns an ea:design-wanted issue into a schema-constrained DESIGN RECORD
# (DESIGN §5.5): the reader reads the ONE repo's local clone and proposes
# {problem, approach, declared_file_set, test_plan, difficulty, human_decisions};
# every GitHub effect (label ops, the summary comment, the record commit to the
# private reports repo) is applied host-side by jobs/20-design/design.py, the
# model never writes anything itself. ea:designed is written LAST so a crash
# re-queues cleanly (DESIGN §5.1).
#
# Selection is per repo (jobs/10-triage/run.sh's shape) but the container spawn
# is per ISSUE (jobs/30-mentions/run.sh's shape) — DESIGN §7.2 caps design "per
# issue", unlike triage's per-repo batch, because a design record is heavy
# enough to want its own container, turn budget, and (Opus/Sonnet) tier choice.
set -euo pipefail

HERE="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")" && pwd)"
# shellcheck source=/dev/null
. "$HERE/../_lib.sh"

if ea_night_halted; then
  ea_warn "night-halt marker present (low disk) — skipping design"
  exit 0
fi

DESIGN_STATE="$EA_STATE/design"
mkdir -p -- "$DESIGN_STATE" "$EA_WORK"

NIGHT_CAP="${EA_DESIGN_NIGHT_CAP:-5}"                    # DESIGN §5.5 hard cap
# The backlog-coupled cap (DESIGN §5.5 / product 4.1): do not dequeue design
# while `ea:designed AND NOT ea:in-progress` exceeds 2x the 50-implement
# review-debt gate (R13's <=3 open-agent-PRs gate). 50-implement does not exist
# yet in this checkout; EA_DESIGN_IMPLEMENT_GATE is this job's OWN knob, kept in
# sync with that gate by convention until 50-implement lands its own policy
# value — a future builder changing the review-debt gate must update this too
# (or export EA_DESIGN_IMPLEMENT_GATE to match) or the coupling silently drifts.
IMPLEMENT_GATE="${EA_DESIGN_IMPLEMENT_GATE:-$EA_REVIEW_DEBT_GATE}"  # shared gate (MINOR-3): stays in sync with 50-implement's REVIEW_DEBT_LIMIT
BACKLOG_CAP=$((IMPLEMENT_GATE * 2))
# Re-queue thresholds (DESIGN §5.5 "a design whose base branch has moved past M
# commits in touched files, or older than N days, is re-queued"). Calibration
# values, like every other un-measured threshold in this fleet (DESIGN §7.3) —
# defaults are a reasonable starting point, not measured.
REQUEUE_DAYS="${EA_DESIGN_REQUEUE_DAYS:-21}"
REQUEUE_COMMITS="${EA_DESIGN_REQUEUE_COMMITS:-20}"

# Circuit breaker (DESIGN §7.4, integration-review MAJOR-1): amber cuts design to
# a lower nightly cap. scripts/budget.sh sets actions.design_max_per_night.
_bmax="$(ea_breaker_action design_max_per_night)"
if [ -n "$_bmax" ] && [ "$_bmax" -lt "$NIGHT_CAP" ] 2>/dev/null; then
  ea_warn "circuit breaker: design capped to $_bmax/night (was $NIGHT_CAP)"
  NIGHT_CAP="$_bmax"
fi

remaining="$NIGHT_CAP"

while IFS=$'\t' read -r repo _tier _poll; do
  [ -n "$repo" ] || continue
  [ "$remaining" -gt 0 ] || { ea_warn "night design cap reached"; break; }

  job_id="$(ea_job_id "${repo#*/}")"

  # Two single-repo tokens for this repo's whole design run tonight (DESIGN
  # §3.2): `tok` (design kind: issues:write, contents:read, NO push) covers
  # reading issues and every gh-write mutation on the SOURCE repo; `rtok`
  # (report kind) is the ONLY kind ea-token will mint against the private
  # reports repo (bin-host/ea-token refuses every other kind against it) and is
  # used ONLY for reading/publishing this repo's design records there — mirrors
  # jobs/70-report/run.sh's own token split.
  tok="$(ea_mint_token "$repo" design "$job_id")" \
    || { ea_warn "$repo: token mint failed; skipping"; continue; }
  rtok="$(ea_mint_token "$EA_REPORTS_REPO" report "$job_id-rep")" \
    || { ea_warn "$repo: reports token mint failed; re-queue detection and "\
"publishing degraded for this repo tonight"; rtok=""; }

  sel="$(EA_GH_TOKEN="$tok" EA_REPORTS_GH_TOKEN="$rtok" python3 "$HERE/design.py" select \
          --repo "$repo" --reports-repo "$EA_REPORTS_REPO" \
          --mirror "$EA_MIRRORS/${repo#*/}.git" --job-id "$job_id" \
          --max "$remaining" --backlog-cap "$BACKLOG_CAP" \
          --requeue-days "$REQUEUE_DAYS" --requeue-commits "$REQUEUE_COMMITS")" \
    || { ea_warn "$repo: select failed"; continue; }

  n_selected="$(printf '%s' "$sel" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["selected"]))')"
  if [ "${n_selected:-0}" -eq 0 ]; then
    ea_warn "$repo: nothing to design (backlog-coupled or empty queue)"
    continue
  fi

  while IFS=$'\t' read -r number difficulty deep; do
    [ -n "$number" ] || continue
    [ "$remaining" -gt 0 ] || break

    issue_job_id="$(ea_job_id "${repo#*/}-$number")"
    taskfile="$EA_WORK/$issue_job_id.task.json"

    EA_GH_TOKEN="$tok" python3 "$HERE/design.py" stage \
        --repo "$repo" --number "$number" --out-task "$taskfile" \
        --job-id "$issue_job_id" >/dev/null \
      || { ea_warn "$repo#$number: stage failed"; rm -f -- "$taskfile"; continue; }

    # Opus by default; Sonnet ONLY for difficulty:easy AND no design:deep human
    # override (DESIGN §5.5, D5; policy/repos.yaml maintainers "design:deep").
    tier=high
    if [ "$difficulty" = "easy" ] && [ "$deep" != "1" ]; then
      tier=mid
    fi

    set +e
    workspace="$(EA_GH_TOKEN="$tok" ea-spawn \
        --job-id "$issue_job_id" --job-kind design --repo "$repo" \
        --tier "$tier" --role reader --effort high \
        --task-file "$taskfile" --max-turns 25 --unit-timeout 1200)"
    spawn_rc=$?
    set -e
    if [ "$spawn_rc" -ne 0 ] || [ -z "${workspace:-}" ]; then
      ea_warn "$repo#$number: design container failed (rc=$spawn_rc); no design posted"
      EA_GH_TOKEN="$tok" python3 "$HERE/design.py" fail \
          --repo "$repo" --number "$number" --job-id "$issue_job_id" \
          --reason "container_rc_$spawn_rc" || true
      rm -f -- "$taskfile"
      remaining=$((remaining - 1))
      continue
    fi

    EA_GH_TOKEN="$tok" EA_REPORTS_GH_TOKEN="$rtok" python3 "$HERE/design.py" apply \
        --repo "$repo" --number "$number" --reports-repo "$EA_REPORTS_REPO" \
        --workdir "$workspace" --job-id "$issue_job_id" \
      || ea_warn "$repo#$number: apply reported problems"

    rm -f -- "$taskfile"
    remaining=$((remaining - 1))
  done < <(printf '%s' "$sel" | python3 -c '
import json, sys
d = json.load(sys.stdin)
for it in d.get("selected", []):
    print("%d\t%s\t%s" % (it["number"], it.get("difficulty") or "",
                          "1" if it.get("deep") else "0"))
')
done < <(ea_policy_repos)

ea_warn "design complete: $((NIGHT_CAP - remaining)) design(s) posted"
