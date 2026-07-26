#!/usr/bin/env bash
# 30-mentions — hourly overnight / every 15m 07:00-23:00. Handle authorized
# @epiaware-agent mentions via the two-stage reader/actor split (DESIGN §2.5,
# §5.4). Discovery + authorization are deterministic (bin/poll-mentions, no LLM);
# the reader classifies the request into enums; the actor drafts the response
# under the tightest tool profile; and EVERY GitHub effect is applied host-side
# through the mediator. In v1 the actions are COMMENT and LABEL only — no pushes.
#
# TODO(v2): push-capable mention work. When a mention asks for a small change,
# the actor would emit a byte-level manifest and the host would run
# bin-host/finish-job to validate + push an epiaware-agent/** branch (DESIGN
# §4.5, §9 v2). That path is deliberately absent in v1 (read-mostly).
set -euo pipefail

HERE="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")" && pwd)"
# shellcheck source=/dev/null
. "$HERE/../_lib.sh"

if ea_night_halted; then
  ea_warn "night-halt marker present — skipping mentions"
  exit 0
fi

MENTIONS_STATE="$EA_STATE/mentions"
mkdir -p -- "$MENTIONS_STATE" "$EA_WORK"

# Caps (DESIGN §5.4). gh-write also enforces jobs/requester caps when we pass
# --requester; these local counters gate SCHEDULING (and the substantive/day
# queueing).
JOBS_PER_DAY="${EA_MENTIONS_JOBS_PER_DAY:-10}"
SUBSTANTIVE_PER_DAY="${EA_MENTIONS_SUBSTANTIVE_PER_DAY:-5}"
today="$(date -u +%F)"
sched_file="$MENTIONS_STATE/sched-$today.json"
[ -f "$sched_file" ] || printf '{"jobs":0,"substantive":0}\n' > "$sched_file"

sched_get() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2],0))' "$sched_file" "$1"; }
sched_inc() { python3 - "$sched_file" "$1" <<'PY'
import json, sys
p, key = sys.argv[1], sys.argv[2]
d = json.load(open(p)); d[key] = d.get(key, 0) + 1
json.dump(d, open(p, "w"))
PY
}

# ---------------------------------------------------------------------------
# 1. Discovery. poll-mentions emits one JSON record per line: authorized tasks
#    (kind=mention_task), member declines (kind=mention_decline, decision=
#    declined_member), and per-repo principal sets (kind=principals). It needs a
#    read token; we mint one contents:read token per repo it will poll.
#    poll-mentions manages its own per-repo cursors/ETags, so this is cheap.
# ---------------------------------------------------------------------------
records="$EA_WORK/$(ea_job_id disc).records.jsonl"
: > "$records"

while IFS=$'\t' read -r repo _tier poll; do
  [ -n "$repo" ] || continue
  [ "${poll:-1}" = "1" ] || continue
  # discovery reads issue/PR comments + CODEOWNERS: needs issue-read scope. The
  # broker's read-only kinds grant only contents:read, so poll borrows the
  # narrowest kind that includes issue read (triage: issues:write+contents:read);
  # poll-mentions is deterministic and never writes.
  tok="$(ea_mint_token "$repo" triage "$(ea_job_id "poll-${repo#*/}")")" \
    || { ea_warn "$repo: poll token mint failed"; continue; }
  EA_GH_TOKEN="$tok" GH_TOKEN="$tok" "$EA_BIN/poll-mentions" \
      --repo "$repo" --log-events >> "$records" 2>>"$records.err" \
    || ea_warn "$repo: poll-mentions returned nonzero (partial ok)"
done < <(ea_policy_repos)

# ---------------------------------------------------------------------------
# 2. Member declines (R1): one canned, rate-limited reply. Outsiders are silent
#    (poll-mentions already logged the mention_declined event) — nothing here.
# ---------------------------------------------------------------------------
python3 -c '
import json,sys
for ln in open(sys.argv[1]):
    ln=ln.strip()
    if not ln: continue
    try: r=json.loads(ln)
    except ValueError: continue
    if r.get("kind")=="mention_decline" and r.get("decision")=="declined_member" \
       and r.get("comment_id") and r.get("issue_number"):
        print("%s\t%d\t%d\t%d" % (r["repo"], r["issue_number"], r["comment_id"], r["author_id"]))
' "$records" | while IFS=$'\t' read -r repo issue cid aid; do
  [ -n "$repo" ] || continue
  job_id="$(ea_job_id "decl-${repo#*/}")"
  tok="$(ea_mint_token "$repo" mentions "$job_id")" || continue
  EA_GH_TOKEN="$tok" python3 "$HERE/mentions.py" decline \
      --repo "$repo" --issue "$issue" --comment-id "$cid" --author-id "$aid" \
      --state-dir "$MENTIONS_STATE" --job-id "$job_id" \
    || ea_warn "$repo: decline reply failed"
done

# ---------------------------------------------------------------------------
# 3. Authorized tasks: reader -> (host validates) -> actor -> (host finalizes).
# ---------------------------------------------------------------------------
python3 -c '
import json,sys
for ln in open(sys.argv[1]):
    ln=ln.strip()
    if not ln: continue
    try: r=json.loads(ln)
    except ValueError: continue
    if r.get("kind")=="mention_task" and r.get("comment_id") and r.get("issue_number"):
        print("%s\t%d\t%d\t%d\t%s" % (r["repo"], r["issue_number"], r["comment_id"], r["author_id"], r["body_sha256"]))
' "$records" | while IFS=$'\t' read -r repo issue cid aid bsha; do
  [ -n "$repo" ] || continue

  jobs_done="$(sched_get jobs)"
  if [ "$jobs_done" -ge "$JOBS_PER_DAY" ]; then
    ea_warn "daily mention job cap ($JOBS_PER_DAY) reached — stopping"
    break
  fi

  job_id="$(ea_job_id "men-${repo#*/}")"
  taskfile="$EA_WORK/$job_id.reader.json"
  # Two tokens: the reader container gets a READ-ONLY token (honouring "reader =
  # no write credential", CLAUDE.md) — it classifies from the staged task file
  # and needs no write scope; claim/actor/finalize + all host writes use a
  # mentions-scoped token. Both are single-repo, 1h (DESIGN §3.2).
  mtok="$(ea_mint_token "$repo" mentions "$job_id")" \
    || { ea_warn "$repo: token mint failed"; continue; }
  rtok="$(ea_mint_token "$repo" reader "$job_id-rd")" || rtok="$mtok"

  # over the substantive/day cap -> post a queue status comment and move on
  # (durable task record persists under state/mentions/tasks for a later run).
  # TODO(v2): robust queue carry-over + 07:00 drain (DESIGN §5.4 "excess queued").
  sub_done="$(sched_get substantive)"
  queued_flag=()
  if [ "$sub_done" -ge "$SUBSTANTIVE_PER_DAY" ]; then
    queued_flag=(--queued --queued-behind "$((sub_done - SUBSTANTIVE_PER_DAY + 1))")
  fi

  claim="$(EA_GH_TOKEN="$mtok" python3 "$HERE/mentions.py" claim \
            --repo "$repo" --issue "$issue" --comment-id "$cid" \
            --author-id "$aid" --body-sha256 "$bsha" --out-task "$taskfile" \
            --job-id "$job_id" "${queued_flag[@]}")" \
    || { ea_warn "$repo#$issue: claim failed"; continue; }

  status="$(printf '%s' "$claim" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))')"
  status_cid="$(printf '%s' "$claim" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status_comment_id") or "")')"
  if [ "$status" = "abort" ]; then
    ea_warn "$repo#$issue: trigger comment edited since discovery — not acting"
    rm -f -- "$taskfile"
    continue
  fi
  sched_inc jobs
  if [ "${#queued_flag[@]}" -gt 0 ]; then
    ea_warn "$repo#$issue: queued (substantive cap) — status comment posted"
    rm -f -- "$taskfile"
    continue
  fi

  # 3a. READER container: role reader (NO write credential), low tier, tight
  #     budget. Emits the schema-validated intent to .ea-output.json.
  set +e
  rws="$(EA_GH_TOKEN="$rtok" ea-spawn --job-id "$job_id-r" --job-kind mentions \
          --repo "$repo" --tier low --role reader --effort low \
          --task-file "$taskfile" --max-turns 12 --unit-timeout 600)"
  rrc=$?
  set -e
  if [ "$rrc" -ne 0 ] || [ -z "${rws:-}" ]; then
    EA_GH_TOKEN="$mtok" python3 "$HERE/mentions.py" fail --repo "$repo" \
      --issue "$issue" --comment-id "$cid" --status-comment-id "$status_cid" \
      --severity review --job-id "$job_id"
    rm -f -- "$taskfile"; continue
  fi

  actortask="$EA_WORK/$job_id.actor.json"
  intent="$(EA_GH_TOKEN="$mtok" python3 "$HERE/mentions.py" intent --repo "$repo" \
             --issue "$issue" --workdir "$rws" --out-task "$actortask")"
  proceed="$(printf '%s' "$intent" | python3 -c 'import json,sys; print("1" if json.load(sys.stdin).get("proceed") else "0")')"
  if [ "$proceed" != "1" ]; then
    ea_warn "$repo#$issue: reader routed to a human (unsafe/needs-human)"
    EA_GH_TOKEN="$mtok" python3 "$HERE/mentions.py" fail --repo "$repo" \
      --issue "$issue" --comment-id "$cid" --status-comment-id "$status_cid" \
      --severity decision --job-id "$job_id"
    rm -f -- "$taskfile" "$actortask"; continue
  fi

  # 3b. ACTOR container: role actor, mid tier (Sonnet), task-scoped token. Reads
  #     the repo, drafts the reply + label ops to .ea-output.json. It does NOT
  #     write GitHub itself; the host applies everything through the mediator.
  sched_inc substantive
  set +e
  aws="$(EA_GH_TOKEN="$mtok" ea-spawn --job-id "$job_id-a" --job-kind mentions \
          --repo "$repo" --tier mid --role actor --effort medium \
          --task-file "$actortask" --max-turns 40 --unit-timeout 1800)"
  arc=$?
  set -e
  if [ "$arc" -ne 0 ] || [ -z "${aws:-}" ]; then
    EA_GH_TOKEN="$mtok" python3 "$HERE/mentions.py" fail --repo "$repo" \
      --issue "$issue" --comment-id "$cid" --status-comment-id "$status_cid" \
      --severity review --job-id "$job_id"
    rm -f -- "$taskfile" "$actortask"; continue
  fi

  # 3c. finalize: apply labels + edit the single status comment to the result.
  EA_GH_TOKEN="$mtok" python3 "$HERE/mentions.py" finalize --repo "$repo" \
    --issue "$issue" --comment-id "$cid" --status-comment-id "$status_cid" \
    --workdir "$aws" --job-id "$job_id" \
    || ea_warn "$repo#$issue: finalize reported problems"

  rm -f -- "$taskfile" "$actortask"
done

ea_warn "mentions run complete: $(sched_get jobs) job(s), $(sched_get substantive) substantive today"
rm -f -- "$records" "$records.err" 2>/dev/null || true
