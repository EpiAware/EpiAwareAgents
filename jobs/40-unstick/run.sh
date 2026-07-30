#!/usr/bin/env bash
# 40-unstick — 03:00, Sonnet, actor role (DESIGN §5.6). Deterministically pick
# open PRs the fleet should try to unblock — its own (or the dormant legacy
# account's) PRs, or any PR a code owner opted in with ea:unstick — that have
# failing CI, a merge conflict, or an unaddressed review >48h, and have sat
# untouched for 24h; cap 5/night. Selection, the ea:waiting-on-human guard, the
# internal/external authorship split (DESIGN §4.8), the push (finish-job), the
# PR comment (gh-write), and every label are decided and applied HOST-SIDE by
# jobs/40-unstick/unstick.py — the model only diagnoses-and-fixes ONE PR inside
# its own disposable container and never picks its own work, pushes, or posts
# free text back to GitHub itself.
#
# NO-DEBATE RULE (CLAUDE.md, DESIGN §5.6): when the stuck reason is an
# unaddressed review, the actor may EITHER produce a fix OR flag disagreement —
# there is no third option where it argues with the reviewer. A fix ships as
# push + exactly one HOST-COMPOSED neutral summary (unstick.py's
# `_SUCCESS_TEXT`, never the model's own words); a disagreement ships as
# silence + an attention item (`unstick.py decision`). This is enforced in
# code, not by asking the model nicely.
#
# EXTERNAL PRs (DESIGN §4.8): a PR is only ever checked out and run when its
# head commit is authored by epiaware-agent[bot], the dormant legacy account
# (a bare login-string comparison — no credential, no "Seabbs-bot code path"
# in the sense DESIGN §3.1/§3.3 forbid; see unstick.py's BOT_LOGIN/
# LEGACY_BOT_LOGIN comment), or a resolved CODEOWNERS user, AND the branch
# lives in our own mirror on an `epiaware-agent/**` name the App's ruleset can
# actually push to. Everything else — including an external contributor's fork
# PR a code owner labelled ea:unstick — gets `unstick.py diagnose`: a host-only,
# deterministic comment + attention item, with NO container spawned at all.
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
  ea_warn "night-halt marker present (low disk) — skipping unstick"
  exit 0
fi

UNSTICK_STATE="$EA_STATE/unstick"
mkdir -p -- "$UNSTICK_STATE" "$EA_WORK"

NIGHT_CAP="${EA_UNSTICK_NIGHT_CAP:-5}"     # DESIGN §5.6 hard cap
remaining="$NIGHT_CAP"

while IFS=$'\t' read -r repo _tier _poll; do
  [ -n "$repo" ] || continue
  [ "$remaining" -gt 0 ] || { ea_warn "night unstick cap reached"; break; }

  job_id="$(ea_job_id "${repo#*/}")"

  # One unstick-scoped token for this repo's whole run tonight (DESIGN §3.2):
  # contents:write, pull_requests:write, issues:write, checks:read,
  # actions:read, narrowed by the repo's own tier ceiling. A triage-tier repo
  # naturally gets no contents:write here; the push simply fails closed later
  # (finish-job/finalize handle that as an ordinary "not_pushed" outcome).
  tok="$(ea_mint_token "$repo" unstick "$job_id")" \
    || { ea_warn "$repo: token mint failed; skipping"; continue; }

  sel="$(EA_GH_TOKEN="$tok" python3 "$HERE/unstick.py" select \
          --repo "$repo" --max "$remaining")" \
    || { ea_warn "$repo: select failed"; continue; }

  n_selected="$(printf '%s' "$sel" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["selected"]))')"
  if [ "${n_selected:-0}" -eq 0 ]; then
    ea_warn "$repo: nothing stuck"
    continue
  fi

  while IFS=$'\t' read -r number problem_kind mode; do
    [ -n "$number" ] || continue
    [ "$remaining" -gt 0 ] || break

    item_job_id="$(ea_job_id "${repo#*/}-$number")"

    if [ "$mode" = "diagnose" ]; then
      # DESIGN §4.8: read/comment only. No container, no checkout, no model.
      EA_GH_TOKEN="$tok" python3 "$HERE/unstick.py" diagnose \
          --repo "$repo" --number "$number" --problem-kind "$problem_kind" \
          --job-id "$item_job_id" \
        || ea_warn "$repo#$number: diagnose reported problems"
      remaining=$((remaining - 1))
      continue
    fi

    # mode = fix: re-validate fresh (TOCTOU guard, same pattern as
    # mentions.py's re-check-at-claim), fetch the PR's own file set as the
    # declared set finish-job will hold the actor to, stage the actor task.
    taskfile="$EA_WORK/$item_job_id.task.json"
    declaredfile="$EA_WORK/$item_job_id.declared.txt"

    prep="$(EA_GH_TOKEN="$tok" python3 "$HERE/unstick.py" prepare \
             --repo "$repo" --number "$number" \
             --out-task "$taskfile" --declared-out "$declaredfile")" \
      || { ea_warn "$repo#$number: prepare failed"; rm -f -- "$taskfile" "$declaredfile"; continue; }

    pstatus="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')"
    if [ "$pstatus" != "proceed" ]; then
      ea_warn "$repo#$number: no longer eligible ($pstatus)"
      rm -f -- "$taskfile" "$declaredfile"
      continue
    fi
    branch="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin)["branch"])')"
    attempt="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin)["attempt"])')"
    large_ok="$(printf '%s' "$prep" | python3 -c 'import json,sys; print("1" if json.load(sys.stdin).get("large_change_ok") else "0")')"

    # Sonnet (mid tier), actor role, tightest write profile (DESIGN §7.1/§7.2):
    # checked out at the PR's OWN branch so the actor can diagnose+fix+test in
    # place; it never pushes or opens anything itself.
    set +e
    workspace="$(EA_GH_TOKEN="$tok" ea-spawn \
        --job-id "$item_job_id" --job-kind unstick --repo "$repo" \
        --tier mid --role actor --effort medium --ref "$branch" \
        --task-file "$taskfile" --max-turns 30 --unit-timeout 1500 \
              --setup-timeout "$SETUP_TIMEOUT")"
    spawn_rc=$?
    set -e
    if [ "$spawn_rc" -ne 0 ] || [ -z "${workspace:-}" ]; then
      ea_warn "$repo#$number: unstick container failed (rc=$spawn_rc)"
      EA_GH_TOKEN="$tok" python3 "$HERE/unstick.py" fail-attempt \
          --repo "$repo" --number "$number" --attempt "$attempt" --job-id "$item_job_id"
      rm -f -- "$taskfile" "$declaredfile"
      remaining=$((remaining - 1))
      continue
    fi

    bundlefile="$EA_WORK/$item_job_id.bundle.json"
    coll="$(python3 "$HERE/unstick.py" collect \
             --repo "$repo" --number "$number" --workdir "$workspace" \
             --declared "$declaredfile" --out-bundle "$bundlefile")"
    cstatus="$(printf '%s' "$coll" | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')"

    case "$cstatus" in
      ok)
        large_flag=()
        [ "$large_ok" = "1" ] && large_flag=(--large-change-ok)
        fin="$(EA_GH_TOKEN="$tok" python3 "$HERE/unstick.py" finalize \
                --repo "$repo" --number "$number" --bundle "$bundlefile" \
                --branch "$branch" --declared "$declaredfile" \
                --problem-kind "$problem_kind" --job-id "$item_job_id" \
                "${large_flag[@]}")"
        finstatus="$(printf '%s' "$fin" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))')"
        if [ "$finstatus" = "ready" ]; then
          ea_warn "$repo#$number: unstuck ($problem_kind)"
        else
          ea_warn "$repo#$number: push refused/failed ($finstatus)"
          EA_GH_TOKEN="$tok" python3 "$HERE/unstick.py" fail-attempt \
              --repo "$repo" --number "$number" --attempt "$attempt" --job-id "$item_job_id"
        fi
        ;;
      decision)
        # No-debate rule: no comment, no rebuttal — just an attention item.
        EA_GH_TOKEN="$tok" python3 "$HERE/unstick.py" decision \
            --repo "$repo" --number "$number" --job-id "$item_job_id"
        ;;
      *)
        ea_warn "$repo#$number: collect=$cstatus"
        EA_GH_TOKEN="$tok" python3 "$HERE/unstick.py" fail-attempt \
            --repo "$repo" --number "$number" --attempt "$attempt" --job-id "$item_job_id"
        ;;
    esac

    rm -f -- "$taskfile" "$declaredfile" "$bundlefile"
    remaining=$((remaining - 1))
  done < <(printf '%s' "$sel" | python3 -c '
import json, sys
d = json.load(sys.stdin)
for it in d.get("selected", []):
    print("%d\t%s\t%s" % (it["number"], it["problem_kind"], it["mode"]))
')
done < <(ea_policy_repos)

ea_warn "unstick complete: $((NIGHT_CAP - remaining)) PR(s) processed"
