#!/usr/bin/env bash
# 60-escalate — 04:30 nightly, Opus (high tier), v2 (DESIGN §5.10, D5). The
# fleet's high-power problem-picker: read the stuck queue (ea:agent-stuck items,
# enriched by the reports-repo attention store — itself materialised from the
# job_failed/attention_raise event stream, DESIGN §6.2), DIAGNOSE the top items
# at the high tier with full local-repo context, then RE-DISPATCH a cheaper
# Sonnet agent with a better-scoped brief to actually do the fix — never fixing
# it directly at Opus prices. On resolution, emit the events that clear the
# attention item so the morning report shows it fixed.
#
# EVERYTHING that matters is decided HOST-SIDE by jobs/60-escalate/escalate.py:
# selection, the caps, the terminal state, the declared file set the re-dispatch
# is held to, the push (finish-job), the ONE neutral comment (gh-write), and
# every label. The two model containers only diagnose (reader, high) and fix
# (actor, mid) inside their own disposable checkouts.
#
# CAPS / GUARDRAILS (DESIGN §5.10 — intact across the v3->v2 promotion):
#   * <= 3 items / night (EA_ESCALATE_NIGHT_CAP), across all repos.
#   * ONE diagnosis + ONE re-dispatch per item per night (escalate.py marks a
#     dated per-night attempt at prepare time; select skips anything marked).
#   * severity=review items are EXCLUDED from the selector (Opus must not chew on
#     the operator's own review backlog); ea:waiting-on-human never escalates.
#   * TERMINAL STATE: after ONE failed escalation cycle an item gets
#     ea:needs-human and leaves every agent selector until a human relabels — no
#     zombies. Resolution instead clears ea:agent-stuck + emits attention_resolve.
#   * Persistent prompt/config improvements are NEVER self-applied — the model's
#     suggestion is surfaced for a human-merged PR only (escalate.py / report).
#
# TOKENS: the broker has no dedicated `escalate` job-kind, so we borrow the
# `unstick` kind for host writes + the re-dispatch actor (identical scope needs:
# contents:write, pull_requests:write, issues:write, checks:read) and the
# read-only `reader` kind for the diagnosis container (honouring "reader = no
# write credential", CLAUDE.md). Both are single-repo, 1h, tier-ceilinged
# (DESIGN §3.2); a triage-tier repo gets no contents:write and the push simply
# fails closed as an ordinary not_pushed outcome. (A future broker `escalate`
# kind would make the audit trail read `escalate` rather than `unstick`.)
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
  ea_warn "night-halt marker present (low disk) — skipping escalate"
  exit 0
fi

ESCALATE_STATE="$EA_STATE/escalate"
mkdir -p -- "$ESCALATE_STATE" "$EA_WORK"

NIGHT_CAP="${EA_ESCALATE_NIGHT_CAP:-3}"    # DESIGN §5.10 hard cap
remaining="$NIGHT_CAP"

# small helpers to pull one field out of a JSON object printed by escalate.py
jget()  { python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1],"") or "")' "$1"; }

while IFS=$'\t' read -r repo _tier _poll; do
  [ -n "$repo" ] || continue
  [ "$remaining" -gt 0 ] || { ea_warn "night escalate cap reached"; break; }

  job_id="$(ea_job_id "${repo#*/}")"

  # write token (borrowed unstick kind) for all host escalate.py steps + the
  # re-dispatch actor container; read-only token for the diagnosis container.
  wtok="$(ea_mint_token "$repo" unstick "$job_id")" \
    || { ea_warn "$repo: write token mint failed; skipping"; continue; }
  rtok="$(ea_mint_token "$repo" reader "$job_id-rd")" || rtok="$wtok"

  sel="$(EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" select \
          --repo "$repo" --max "$remaining" --state-dir "$ESCALATE_STATE")" \
    || { ea_warn "$repo: select failed"; continue; }

  n_selected="$(printf '%s' "$sel" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["selected"]))')"
  if [ "${n_selected:-0}" -eq 0 ]; then
    ea_warn "$repo: nothing stuck to escalate"
    continue
  fi

  while IFS=$'\t' read -r number mode target is_pr branch base attn_id; do
    [ -n "$number" ] || continue
    [ "$remaining" -gt 0 ] || break

    item_job_id="$(ea_job_id "${repo#*/}-$number")"
    pr_flag=(); [ "$is_pr" = "True" ] && pr_flag=(--is-pr)
    attn_flag=(); [ -n "$attn_id" ] && attn_flag=(--attention-id "$attn_id")

    # ------------------------------------------------------------------
    # mode=terminal (from selection): nothing safely re-dispatchable ->
    # hand straight to a human. No container, no model spend. No zombies.
    # ------------------------------------------------------------------
    if [ "$mode" = "terminal" ]; then
      EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" terminal \
          --repo "$repo" --number "$number" --target "$target" \
          --reason "not_redispatchable" --job-id "$item_job_id" \
          "${pr_flag[@]}" "${attn_flag[@]}" \
        || ea_warn "$repo#$number: terminal reported problems"
      remaining=$((remaining - 1))
      continue
    fi

    # ------------------------------------------------------------------
    # mode=redispatch. prepare re-validates (TOCTOU), marks the nightly
    # attempt, and stages the high-tier diagnosis task.
    # ------------------------------------------------------------------
    taskfile="$EA_WORK/$item_job_id.diag.json"
    declaredfile="$EA_WORK/$item_job_id.declared.txt"

    prep="$(EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" prepare \
             --repo "$repo" --number "$number" --out-task "$taskfile" \
             --declared-out "$declaredfile" --state-dir "$ESCALATE_STATE")" \
      || { ea_warn "$repo#$number: prepare failed"; rm -f -- "$taskfile" "$declaredfile"; continue; }
    pstatus="$(printf '%s' "$prep" | jget status)"

    if [ "$pstatus" = "skip" ]; then
      ea_warn "$repo#$number: no longer eligible ($(printf '%s' "$prep" | jget reason))"
      rm -f -- "$taskfile" "$declaredfile"
      continue
    fi
    if [ "$pstatus" = "terminal" ]; then
      EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" terminal \
          --repo "$repo" --number "$number" --target "$target" \
          --reason "$(printf '%s' "$prep" | jget reason)" --job-id "$item_job_id" \
          "${pr_flag[@]}" "${attn_flag[@]}" || ea_warn "$repo#$number: terminal problems"
      rm -f -- "$taskfile" "$declaredfile"
      remaining=$((remaining - 1))
      continue
    fi
    branch="$(printf '%s' "$prep" | jget branch)"
    base="$(printf '%s' "$prep" | jget base)"

    # 1. DIAGNOSIS container: reviewer role — read + local test execution, but
    #    NO write credential (INTERFACE.md §4) — so the Opus pass can reproduce
    #    the failing tests/CI to nail the root cause yet can never write. HIGH
    #    tier, xhigh effort, checked out on the item's branch (DESIGN §7.1/§7.2).
    #    run-job resolves reviewer -> review-prompt.md|prompt.md, so it uses
    #    prompt.md (the diagnosis prompt). The read-only token matches.
    set +e
    dws="$(EA_GH_TOKEN="$rtok" ea-spawn \
        --job-id "$item_job_id-d" --job-kind escalate --repo "$repo" \
        --tier high --role reviewer --effort xhigh --ref "$branch" \
        --task-file "$taskfile" --max-turns 40 --unit-timeout 2700)"
    drc=$?
    set -e
    if [ "$drc" -ne 0 ] || [ -z "${dws:-}" ]; then
      ea_warn "$repo#$number: diagnosis container failed (rc=$drc)"
      EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" terminal \
          --repo "$repo" --number "$number" --target "$target" \
          --reason "diagnosis_failed" --job-id "$item_job_id" \
          "${pr_flag[@]}" "${attn_flag[@]}"
      rm -f -- "$taskfile" "$declaredfile"
      remaining=$((remaining - 1))
      continue
    fi

    # 2. plan: read the diagnosis, decide terminal vs re-dispatch, and (on
    #    re-dispatch) stage the cheaper actor's better-scoped brief.
    actortask="$EA_WORK/$item_job_id.actor.json"
    plan="$(EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" plan \
             --repo "$repo" --number "$number" --workdir "$dws" \
             --declared "$declaredfile" --branch "$branch" --base "$base" \
             --out-task "$actortask")"
    plstatus="$(printf '%s' "$plan" | jget status)"
    pi="$(printf '%s' "$plan" | jget prompt_improvement)"
    [ -n "$pi" ] && ea_warn "$repo#$number: prompt-improvement suggestion (human-merged PR only): $pi"

    if [ "$plstatus" != "redispatch" ]; then
      ea_warn "$repo#$number: diagnosis routed to a human ($(printf '%s' "$plan" | jget reason))"
      EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" terminal \
          --repo "$repo" --number "$number" --target "$target" \
          --reason "diagnosis_declined" --job-id "$item_job_id" \
          "${pr_flag[@]}" "${attn_flag[@]}"
      rm -f -- "$taskfile" "$declaredfile" "$actortask"
      remaining=$((remaining - 1))
      continue
    fi
    problem_kind="$(printf '%s' "$plan" | jget problem_kind)"

    # 3. RE-DISPATCH container: the cheaper Sonnet ACTOR (mid tier, actor role,
    #    task-scoped write token), checked out on the item's branch, works the
    #    better-scoped brief. It does NOT push or comment; the host does.
    set +e
    aws="$(EA_GH_TOKEN="$wtok" ea-spawn \
        --job-id "$item_job_id-a" --job-kind escalate --repo "$repo" \
        --tier mid --role actor --effort medium --ref "$branch" \
        --task-file "$actortask" --max-turns 30 --unit-timeout 1500 \
              --setup-timeout "$SETUP_TIMEOUT")"
    arc=$?
    set -e
    if [ "$arc" -ne 0 ] || [ -z "${aws:-}" ]; then
      ea_warn "$repo#$number: re-dispatch container failed (rc=$arc)"
      EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" terminal \
          --repo "$repo" --number "$number" --target "$target" \
          --reason "redispatch_failed" --job-id "$item_job_id" \
          "${pr_flag[@]}" "${attn_flag[@]}"
      rm -f -- "$taskfile" "$declaredfile" "$actortask"
      remaining=$((remaining - 1))
      continue
    fi

    # 4. collect + finalize (push onto the branch) OR terminal.
    bundlefile="$EA_WORK/$item_job_id.bundle.json"
    coll="$(python3 "$HERE/escalate.py" collect \
             --repo "$repo" --number "$number" --workdir "$aws" \
             --declared "$declaredfile" --out-bundle "$bundlefile")"
    cstatus="$(printf '%s' "$coll" | jget status)"

    if [ "$cstatus" = "ok" ]; then
      fin="$(EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" finalize \
              --repo "$repo" --number "$number" --bundle "$bundlefile" \
              --branch "$branch" --declared "$declaredfile" \
              --problem-kind "$problem_kind" --target "$target" \
              --job-id "$item_job_id" "${pr_flag[@]}" "${attn_flag[@]}")"
      finstatus="$(printf '%s' "$fin" | jget status)"
      if [ "$finstatus" = "ready" ]; then
        ea_warn "$repo#$number: escalated + fixed ($problem_kind)"
      else
        ea_warn "$repo#$number: push refused/failed ($finstatus) — going terminal"
        EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" terminal \
            --repo "$repo" --number "$number" --target "$target" \
            --reason "push_$finstatus" --job-id "$item_job_id" \
            "${pr_flag[@]}" "${attn_flag[@]}"
      fi
    else
      ea_warn "$repo#$number: collect=$cstatus — going terminal"
      EA_GH_TOKEN="$wtok" python3 "$HERE/escalate.py" terminal \
          --repo "$repo" --number "$number" --target "$target" \
          --reason "collect_$cstatus" --job-id "$item_job_id" \
          "${pr_flag[@]}" "${attn_flag[@]}"
    fi

    rm -f -- "$taskfile" "$declaredfile" "$actortask" "$bundlefile"
    remaining=$((remaining - 1))
  done < <(printf '%s' "$sel" | python3 -c '
import json, sys
d = json.load(sys.stdin)
for it in d.get("selected", []):
    print("%d\t%s\t%s\t%s\t%s\t%s\t%s" % (
        it["number"], it["mode"], it["target"], it.get("is_pr"),
        it.get("branch", ""), it.get("base", ""), it.get("attention_id", "")))
')
done < <(ea_policy_repos)

ea_warn "escalate complete: $((NIGHT_CAP - remaining)) item(s) processed"
