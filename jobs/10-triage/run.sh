#!/usr/bin/env bash
# 10-triage — 21:15, Haiku (low tier), reader role. Label open issues with a
# difficulty and (host-gated) design-wanted, SILENTLY, cap 30/night across ≤12
# repos, ea:triaged written LAST (DESIGN §5.3, §7.2). The model only classifies;
# selection, the code-owner gate, and every write are deterministic host code
# (jobs/10-triage/triage.py). No comments are ever posted by this job.
set -euo pipefail

HERE="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")" && pwd)"
# shellcheck source=/dev/null
. "$HERE/../_lib.sh"

if ea_night_halted; then
  ea_warn "night-halt marker present (low disk) — skipping triage"
  exit 0
fi

TRIAGE_STATE="$EA_STATE/triage"
mkdir -p -- "$TRIAGE_STATE/seen"

NIGHT_CAP="${EA_TRIAGE_NIGHT_CAP:-30}"     # issues/night (DESIGN §5.3)
REPO_CAP="${EA_TRIAGE_REPO_CAP:-12}"       # repos/night (DESIGN §7.2)
remaining="$NIGHT_CAP"
repos_done=0

while IFS=$'\t' read -r repo _tier _poll; do
  [ -n "$repo" ] || continue
  [ "$repos_done" -lt "$REPO_CAP" ] || { ea_warn "repo cap reached"; break; }
  [ "$remaining" -gt 0 ] || { ea_warn "night issue cap reached"; break; }

  job_id="$(ea_job_id "${repo#*/}")"
  taskfile="$EA_WORK/$job_id.task.json"
  mkdir -p -- "$EA_WORK"

  # 1. deterministic selection (+ re-triage clearing) needs an issues:write token
  tok="$(ea_mint_token "$repo" triage "$job_id")" \
    || { ea_warn "$repo: token mint failed; skipping"; continue; }

  sel="$(EA_GH_TOKEN="$tok" python3 "$HERE/triage.py" select \
          --repo "$repo" --out-task "$taskfile" --state-dir "$TRIAGE_STATE" \
          --job-id "$job_id" --max "$remaining")" \
    || { ea_warn "$repo: select failed"; rm -f -- "$taskfile"; continue; }

  n_selected="$(printf '%s' "$sel" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["selected"]))')"
  if [ "${n_selected:-0}" -eq 0 ]; then
    ea_warn "$repo: nothing to triage"
    rm -f -- "$taskfile"
    repos_done=$((repos_done + 1))
    continue
  fi

  # 2. the model classifies difficulty in a fresh, disposable container: reader
  #    role (NO write credential), low tier, tight turn/time budget (§7.2). The
  #    task file is staged into the workspace as DATA (bodies are enveloped).
  set +e
  workspace="$(EA_GH_TOKEN="$tok" ea-spawn \
      --job-id "$job_id" --job-kind triage --repo "$repo" \
      --tier low --role reader --effort low \
      --task-file "$taskfile" --max-turns 15 --unit-timeout 600)"
  spawn_rc=$?
  set -e
  if [ "$spawn_rc" -ne 0 ] || [ -z "${workspace:-}" ]; then
    ea_warn "$repo: triage container failed (rc=$spawn_rc); no labels applied"
    rm -f -- "$taskfile"
    continue
  fi

  # 3. apply difficulty:* / code-owner-review / ea:design-wanted (gated) via the
  #    mediator, then ea:triaged LAST; emit events. Reads the reader's structured
  #    output, falling back to result events.
  EA_GH_TOKEN="$tok" python3 "$HERE/triage.py" apply \
      --repo "$repo" --task "$taskfile" --workdir "$workspace" \
      --state-dir "$TRIAGE_STATE" --job-id "$job_id" \
    || ea_warn "$repo: apply reported problems"

  rm -f -- "$taskfile"
  remaining=$((remaining - n_selected))
  repos_done=$((repos_done + 1))
done < <(ea_policy_repos)

ea_warn "triage complete: $repos_done repo(s), $((NIGHT_CAP - remaining)) issue(s) triaged"
