#!/usr/bin/env bash
# 45-deps — weekly, Sonnet (mid tier), actor role (DESIGN §5.8). One dep-bump
# PR per repo per week, ea:deps labelled, ALWAYS ending at a human-merged PR.
#
# Dispatches per repo on policy/repos.yaml's `deps:` field (jobs/45-deps/deps.py
# `mode`, which is the trusted host reader for that field — the model never
# sees or decides it):
#
#   fleet        — THIS job drives the bump. One deterministic container flow,
#                  same shape as 50-implement's write path: prepare (declared
#                  file set from the repo's `lang`) -> actor container runs
#                  Pkg.update()/the repo's R mechanism, staying inside that
#                  set, and tests -> collect (reconcile against the declared
#                  set; the model's word is never authoritative) -> push via
#                  bin-host/finish-job -> open a READY, ea:deps + ea:waiting-
#                  on-human labelled PR via bin-host/gh-write. No PR at all if
#                  nothing changed or the actor produced no usable diff.
#   compathelper /
#   dependabot   — that tool owns bumps here. No model, no container: a
#                  deterministic scan (deps.py unstick) finds ITS OWN open PRs
#                  stuck on failing CI or a merge conflict and posts ONE
#                  idempotent neutral nudge comment + an attention item. This
#                  job never opens its own PR in this mode, never pushes.
#   none         — skip the repo entirely.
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
  ea_warn "night-halt marker present (low disk) — skipping deps"
  exit 0
fi

DEPS_STATE="$EA_STATE/deps"
mkdir -p -- "$DEPS_STATE" "$EA_WORK"

MAX_REPOS="${EA_DEPS_MAX_REPOS:-12}"          # host safety bound on a single run
ACTOR_MAX_TURNS="${EA_DEPS_ACTOR_TURNS:-40}"
ACTOR_TIMEOUT="${EA_DEPS_ACTOR_TIMEOUT:-2400}" # 40 min (Pkg.update()/renv can be slow)

processed=0
opened=0

while IFS=$'\t' read -r repo _tier _poll; do
  [ -n "$repo" ] || continue
  [ "$processed" -lt "$MAX_REPOS" ] || { ea_warn "repo cap reached"; break; }

  pol="$(python3 "$HERE/deps.py" mode --repo "$repo")"
  mode="$(printf '%s' "$pol" | python3 -c 'import json,sys; print(json.load(sys.stdin)["mode"])')"

  case "$mode" in
    none)
      continue
      ;;
    compathelper|dependabot)
      job_id="$(ea_job_id "unstick-${repo#*/}")"
      tok="$(ea_mint_token "$repo" deps "$job_id")" \
        || { ea_warn "$repo: unstick token mint failed"; continue; }
      out="$(EA_GH_TOKEN="$tok" python3 "$HERE/deps.py" unstick --repo "$repo" \
              --job-id "$job_id")" \
        || { ea_warn "$repo: unstick scan failed"; continue; }
      ea_warn "$repo: deps unstick ($mode) — $out"
      ;;
    fleet)
      processed=$((processed + 1))
      job_id="$(ea_job_id "deps-${repo#*/}")"

      # 1. weekly dedup: already bumped this ISO week, or a prior bump PR is
      #    still open awaiting a human? Skip — never a second PR the same week.
      seltok="$(ea_mint_token "$repo" deps "$job_id-pc")" \
        || { ea_warn "$repo: precheck token mint failed"; continue; }
      pre="$(EA_GH_TOKEN="$seltok" python3 "$HERE/deps.py" precheck --repo "$repo" \
              --state-dir "$DEPS_STATE")" \
        || { ea_warn "$repo: precheck failed"; continue; }
      pstatus="$(printf '%s' "$pre" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))')"
      if [ "$pstatus" != "proceed" ]; then
        ea_warn "$repo: deps precheck -> $pstatus"
        continue
      fi

      actortask="$EA_WORK/$job_id.actor.json"
      declaredf="$EA_WORK/$job_id.declared.txt"
      bundlef="$EA_WORK/$job_id.bundle.json"

      # 2. prepare: declared file set from `lang`, stage the actor task.
      prep="$(python3 "$HERE/deps.py" prepare --repo "$repo" --base main \
                --out-actor-task "$actortask" --declared-out "$declaredf")" \
        || { ea_warn "$repo: prepare errored"; continue; }
      prepstatus="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))')"
      if [ "$prepstatus" != "proceed" ]; then
        ea_warn "$repo: deps prepare -> $prepstatus"
        rm -f -- "$actortask" "$declaredf"
        continue
      fi
      branch="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin)["branch"])')"
      base="$(printf '%s' "$prep" | python3 -c 'import json,sys; print(json.load(sys.stdin)["base"])')"

      tok="$(ea_mint_token "$repo" deps "$job_id")" \
        || { ea_warn "$repo: token mint failed"; rm -f -- "$actortask" "$declaredf"; continue; }
      log-event job_started job=deps "repo=$repo" >/dev/null 2>&1 || true

      # 3. ACTOR container: bump deps, run tests. Mid tier (Sonnet), actor role.
      set +e
      aws="$(EA_GH_TOKEN="$tok" ea-spawn --job-id "$job_id-a" --job-kind deps \
              --repo "$repo" --ref "$base" --tier mid --role actor --effort medium \
              --task-file "$actortask" --max-turns "$ACTOR_MAX_TURNS" \
              --unit-timeout "$ACTOR_TIMEOUT" \
              --setup-timeout "$SETUP_TIMEOUT")"
      arc=$?
      set -e
      if [ "$arc" -ne 0 ] || [ -z "${aws:-}" ]; then
        ea_warn "$repo: actor container failed (rc=$arc)"
        log-event job_failed job=deps "repo=$repo" >/dev/null 2>&1 || true
        rm -f -- "$actortask" "$declaredf"; continue
      fi

      # 4. reconcile against the declared set (never the model's word).
      coll="$(python3 "$HERE/deps.py" collect --repo "$repo" --workdir "$aws" \
                --declared "$declaredf" --out-bundle "$bundlef")"
      cstatus="$(printf '%s' "$coll" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))')"
      if [ "$cstatus" != "ok" ]; then
        ea_warn "$repo: deps actor produced no usable change ($cstatus)"
        log-event job_failed job=deps "repo=$repo" >/dev/null 2>&1 || true
        rm -f -- "$actortask" "$declaredf" "$bundlef"; continue
      fi

      # 5. push -> open READY, ea:deps labelled PR -> record the week done.
      set +e
      fin="$(EA_GH_TOKEN="$tok" python3 "$HERE/deps.py" finalize --repo "$repo" \
              --bundle "$bundlef" --branch "$branch" --base "$base" \
              --declared "$declaredf" --state-dir "$DEPS_STATE" --job-id "$job_id")"
      finrc=$?
      set -e
      if [ "$finrc" -eq 0 ]; then
        opened=$((opened + 1))
        pr="$(printf '%s' "$fin" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("pr",""))' 2>/dev/null || true)"
        ea_warn "$repo: deps PR #$pr opened; ea:waiting-on-human set"
        log-event job_finished job=deps "repo=$repo" >/dev/null 2>&1 || true
      else
        ea_warn "$repo: deps finalize did not complete (rc=$finrc) — no PR this week"
        log-event job_failed job=deps "repo=$repo" >/dev/null 2>&1 || true
      fi

      rm -f -- "$actortask" "$declaredf" "$bundlef"
      ;;
    *)
      ea_warn "$repo: unknown deps mode $mode — skipping"
      ;;
  esac
done < <(ea_policy_repos)

ea_warn "deps run complete: $processed fleet-mode repo(s) attempted, $opened PR(s) opened"
