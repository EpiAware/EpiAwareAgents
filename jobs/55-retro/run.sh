#!/usr/bin/env bash
# 55-retro — Mon 06:30, Opus (high tier), reader role, weekly (DESIGN §5.9, D2).
# The cross-package feedback loop's SECOND half: other jobs already emit cheap
# `observation` events continuously (bin/log-event's closed vocabulary), and
# 70-report appends them to the reports repo's observations ledger
# (data/observations/<year>.jsonl). This job does NOT generate observations —
# it reads that accumulated ledger, has ONE weekly Opus session cluster it,
# and turns every pattern with real support from >=2 repos into either a
# shared-tooling issue or a small, human-reviewed PR against our own
# conventions. Cap <=2 pattern-issues/week (the noise gate, PAIN-POINTS P27);
# observations older than 90 days age out and are simply never fetched again.
#
# Exactly like triage.py/design.py/implement.py: the MODEL only clusters and
# drafts; every trust decision — recomputing support from the raw ledger,
# enforcing the cap, choosing the target repo from policy/repos.yaml, and
# every GitHub effect — is made HOST-SIDE by jobs/55-retro/retro.py. All
# GitHub mutations go through bin-host/gh-write; the one self-conventions push
# goes through bin-host/finish-job; every event through bin/log-event. Tokens
# are minted per repo, single-repo, 1h, and never touch argv.
#
# Two known cross-file gaps this job structurally cannot paper over (see
# retro.py's module docstring for the full detail and the call sites that
# handle them without crashing):
#   1. bin-host/gh-write's verb allow-list has no "issue.open" yet — every
#      other job only ever acts on an EXISTING issue or opens a PR. Filing a
#      pattern-issue is attempted exactly as DESIGN §5.9 specifies; today
#      that call is denied by policy, so it degrades to a decision-severity
#      attention item with the draft parked in this week's patterns report.
#   2. bin-host/finish-job denies any path containing a '.claude' segment,
#      for every repo, unconditionally — so a proposed .claude/rules or
#      .claude/skills fix cannot be pushed today; it also degrades to a
#      decision-severity attention item instead of a doomed push attempt.
#      Only job *prompt.md fixes (never under .claude/) actually land as PRs.
set -euo pipefail

HERE="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")" && pwd)"
# shellcheck source=/dev/null
. "$HERE/../_lib.sh"

if ea_night_halted; then
  ea_warn "night-halt marker present (low disk) — skipping retro"
  exit 0
fi

RETRO_STATE="$EA_STATE/retro"
mkdir -p -- "$RETRO_STATE" "$EA_WORK"

# --- policy (DESIGN §5.9, §7.2) ---------------------------------------------
FLEET_REPO="${EA_RETRO_FLEET_REPO:-EpiAware/EpiAwareAgents}"
MAX_AGE_DAYS="${EA_RETRO_MAX_AGE_DAYS:-90}"          # observations age out (§5.9)
MAX_ENTRIES="${EA_RETRO_MAX_ENTRIES:-400}"           # bound the task-file size
MAX_ISSUES="${EA_RETRO_MAX_ISSUES:-2}"               # <=2 pattern-issues/week (P27)
MAX_SELF_PRS="${EA_RETRO_MAX_SELF_PRS:-1}"           # my own default; see retro.py

job_id="$(ea_job_id retro)"
ledgerfile="$EA_WORK/$job_id.ledger.json"
taskfile="$EA_WORK/$job_id.task.json"
planfile="$RETRO_STATE/$job_id.plan.json"
declaredfile="$EA_WORK/$job_id.declared.txt"

# ---------------------------------------------------------------------------
# 1. Read the observations ledger from the private reports repo (Contents
#    API, read-only use of the report-kind token — DESIGN §3.2's "report"
#    ceiling is contents:write on the reports repo alone, which subsumes
#    read; mirrors jobs/20-design/design.py's own reuse of this exact kind
#    for reading design records back out of the same repo).
# ---------------------------------------------------------------------------
rtok="$(ea_mint_token "$EA_REPORTS_REPO" report "$job_id-ledger")" \
  || ea_die "reports token mint failed; cannot read the observations ledger"

led="$(EA_GH_TOKEN="$rtok" python3 "$HERE/retro.py" read-ledger \
        --reports-repo "$EA_REPORTS_REPO" --max-age-days "$MAX_AGE_DAYS" \
        --max-entries "$MAX_ENTRIES" --out-ledger "$ledgerfile")" \
  || ea_die "reading the observations ledger failed"

n_obs="$(printf '%s' "$led" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("count",0))')"
if [ "${n_obs:-0}" -eq 0 ]; then
  ea_warn "no observations in the ${MAX_AGE_DAYS}-day window — nothing to retro this week"
  rm -f -- "$ledgerfile"
  exit 0
fi
ea_warn "ledger window: $n_obs observation(s)"

# ---------------------------------------------------------------------------
# 2. Stage the reader's task file: the numbered, enveloped observation list
#    plus trusted counts and the standards_targets kinds actually configured.
# ---------------------------------------------------------------------------
python3 "$HERE/retro.py" stage --ledger "$ledgerfile" --out-task "$taskfile" \
    --repos-policy "$REPO_ROOT/policy/repos.yaml" \
    --max-age-days "$MAX_AGE_DAYS" --cap-pattern-issues "$MAX_ISSUES" \
  || ea_die "staging the retro task failed"

# ---------------------------------------------------------------------------
# 3. ONE weekly Opus session, reader role (no write credential), checked out
#    against our OWN repo so it can ground any self-convention fix in the
#    real current .claude/rules, .claude/skills, and jobs/*/prompt.md content
#    (DESIGN §7.1/§7.2: high tier, xhigh effort, <=30 turns, <=30 min).
# ---------------------------------------------------------------------------
tok="$(ea_mint_token "$FLEET_REPO" reader "$job_id-rd")" \
  || ea_die "reader token mint failed"

set +e
workspace="$(EA_GH_TOKEN="$tok" ea-spawn \
    --job-id "$job_id" --job-kind retro --repo "$FLEET_REPO" \
    --tier high --role reader --effort xhigh \
    --task-file "$taskfile" --max-turns 30 --unit-timeout 1800)"
spawn_rc=$?
set -e
if [ "$spawn_rc" -ne 0 ] || [ -z "${workspace:-}" ]; then
  ea_warn "retro container failed (rc=$spawn_rc); no findings applied this week"
  python3 "$HERE/retro.py" fail --job-id "$job_id" --reason "container_rc_$spawn_rc"
  rm -f -- "$taskfile" "$ledgerfile"
  exit 0
fi

# ---------------------------------------------------------------------------
# 4. Plan: recompute support from the RAW ledger for every finding, drop
#    anything unsupported, resolve routing via policy/repos.yaml, enforce the
#    pattern-issue and self-PR caps. Pure host logic — no GitHub write here.
# ---------------------------------------------------------------------------
python3 "$HERE/retro.py" plan \
    --workdir "$workspace" --ledger "$ledgerfile" \
    --repos-policy "$REPO_ROOT/policy/repos.yaml" \
    --max-issues "$MAX_ISSUES" --max-self-prs "$MAX_SELF_PRS" \
    --out-plan "$planfile" \
  || ea_die "planning failed"

# ---------------------------------------------------------------------------
# 5. File at most MAX_ISSUES pattern-issues, ONE target repo per mint (DESIGN
#    §3.2). Each attempt degrades to a decision attention item if gh-write
#    denies issue.open (known gap #1, see retro.py) rather than failing loudly.
# ---------------------------------------------------------------------------
idx=0
while IFS=$'\t' read -r target_repo; do
  [ -n "$target_repo" ] || continue
  itok="$(ea_mint_token "$target_repo" retro "$job_id-iss$idx")" \
    || { ea_warn "$target_repo: retro token mint failed; skipping this pattern-issue"
         idx=$((idx + 1)); continue; }
  EA_GH_TOKEN="$itok" python3 "$HERE/retro.py" file-issue \
      --plan "$planfile" --index "$idx" --repo "$target_repo" --job-id "$job_id" \
    || ea_warn "file-issue index $idx reported problems"
  idx=$((idx + 1))
done < <(python3 -c '
import json, sys
plan = json.load(open(sys.argv[1]))
for a in plan.get("actions", []):
    if a.get("kind") == "file_issue":
        print(a.get("target_repo", ""))
' "$planfile")

# ---------------------------------------------------------------------------
# 6. At most one self-conventions PR against EpiAwareAgents itself. Borrows
#    the "implement" job-kind ceiling (DESIGN §3.2's own retro row is
#    contents:READ only — filing issues, never pushing code — so the one
#    write-capable action retro can take borrows the SAME ceiling
#    50-implement uses, exactly as 30-mentions borrows "triage" for discovery
#    and 20-design borrows "report" for the reports repo; no ea-token change
#    needed). Never a direct push to a standards repo — always via
#    bin-host/finish-job, always a human-reviewed PR (DESIGN §5.9).
# ---------------------------------------------------------------------------
has_self_pr="$(python3 -c '
import json, sys
plan = json.load(open(sys.argv[1]))
print("1" if any(a.get("kind") == "self_pr" for a in plan.get("actions", [])) else "0")
' "$planfile")"
if [ "$has_self_pr" = "1" ]; then
  ptok="$(ea_mint_token "$FLEET_REPO" implement "$job_id-selfpr")" \
    || ea_die "self-PR token mint failed"
  EA_GH_TOKEN="$ptok" python3 "$HERE/retro.py" self-pr \
      --plan "$planfile" --repo "$FLEET_REPO" --job-id "$job_id" \
      --state-dir "$RETRO_STATE" --declared-out "$declaredfile" \
    || ea_warn "self-pr reported problems"
fi

# ---------------------------------------------------------------------------
# 7. Decision/attention items for needs_human_decision findings, guard-
#    blocked self-fixes, denied issue-filings, and capped-out patterns. No
#    GitHub token needed — log-event is host-local.
# ---------------------------------------------------------------------------
python3 "$HERE/retro.py" attention-only --plan "$planfile" \
  || ea_warn "attention-only reported problems"

# ---------------------------------------------------------------------------
# 8. Publish the structured record + the human-readable "patterns &
#    cross-package findings" section straight to the private reports repo
#    (direct Contents API, same "our own private store" exception
#    jobs/20-design/design.py and jobs/70-report/run.sh already take —
#    neither a gh-write-mediated mutation on a fleet target repo nor a git
#    push finish-job would guard).
# ---------------------------------------------------------------------------
ptok2="$(ea_mint_token "$EA_REPORTS_REPO" report "$job_id-pub")" \
  || ea_die "reports publish token mint failed"
EA_GH_TOKEN="$ptok2" python3 "$HERE/retro.py" publish-report \
    --plan "$planfile" --reports-repo "$EA_REPORTS_REPO" \
  || ea_warn "publish-report reported problems"

rm -f -- "$taskfile" "$ledgerfile"
ea_warn "retro complete: plan at $planfile"
