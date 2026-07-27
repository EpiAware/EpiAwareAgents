#!/usr/bin/env python3
# aggregate.py — deterministically turn a day's event stream into the daily JSON
# record (the schema contract, DESIGN §6.3). "Scripts report, the model narrates"
# (DESIGN §6.1): this file does ALL the counting; the single Haiku narrative call
# (run by run.sh) only writes {headline, bullets} on top of these numbers. If the
# model call never happens or fails, this record is still a complete, publishable
# document — the site always ships.
#
# Input is the append-only JSONL written by bin/log-event (closed vocabulary,
# DESIGN §6.1). Optional side inputs (attention store, audit log, mentions
# principals) enrich the record when present; their absence degrades to zeros,
# never an error.
#
# NO tokens, NO issue-body text, NO host paths ever enter the record — only
# counts, org-public github.com/EpiAware URLs, and templated one-liners
# (DESIGN §6.3, §6.5).

import argparse
import glob
import json
import os
import re
from datetime import datetime, timezone

ORG_URL_RE = re.compile(r"^https://github\.com/EpiAware/")
TIER_KEYS = ("low", "mid", "high")

# job label -> which log-event 'job' values roll into it
COUNT_EVENTS = {
    "issues_triaged": "issue_triaged",
    "designs_posted": "design_posted",
    "prs_opened": "pr_opened",
    "prs_ready": "pr_ready",
    "ci_fixed": "ci_fixed",
    "mentions_handled": "mention_handled",
    "mentions_declined": "mention_declined",
    "labels_applied": "label_applied",
}
ACTION_EVENTS = {
    "pr_ready": "pr_ready", "pr_opened": "pr_opened", "pr_merged": "pr_merged",
    "pr_updated": "pr_updated", "comment_posted": "comment_posted",
    "design_posted": "design_posted", "ci_fixed": "ci_fixed",
}


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def load_events(events_dir, date):
    path = os.path.join(events_dir, "%s.jsonl" % date)
    events = []
    try:
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    events.append(json.loads(ln))
                except ValueError:
                    continue
    except OSError:
        pass
    return events


def aggregate_jobs(events):
    runs = {}    # run_id -> {job, start, end, status}
    tier_by_run = {}
    for ev in events:
        t = ev.get("type")
        rid = ev.get("run_id")
        if t == "job_started" and rid:
            runs.setdefault(rid, {}).update(
                {"job": ev.get("job"), "start": parse_ts(ev.get("ts"))})
        elif t == "job_finished" and rid:
            r = runs.setdefault(rid, {"job": ev.get("job")})
            r["end"] = parse_ts(ev.get("ts")); r["status"] = "ok"
        elif t == "job_failed" and rid:
            r = runs.setdefault(rid, {"job": ev.get("job")})
            r["end"] = parse_ts(ev.get("ts"))
            r["status"] = "stuck" if ev.get("reason") == "timeout" else "fail"
        elif t == "usage_sample" and rid:
            tier_by_run[rid] = ev.get("tier")

    jobs = {}
    for rid, r in runs.items():
        job = r.get("job") or "unknown"
        j = jobs.setdefault(job, {"job": job, "runs": 0, "ok": 0, "fail": 0,
                                  "stuck": 0, "wallclock_s": 0, "model": None})
        j["runs"] += 1
        st = r.get("status")
        if st == "ok":
            j["ok"] += 1
        elif st == "stuck":
            j["stuck"] += 1
        elif st == "fail":
            j["fail"] += 1
        if r.get("start") and r.get("end"):
            j["wallclock_s"] += max(0, int((r["end"] - r["start"]).total_seconds()))
        if tier_by_run.get(rid):
            j["model"] = tier_by_run[rid]
    return sorted(jobs.values(), key=lambda x: x["job"])


def aggregate_counts(events):
    counts = {k: 0 for k in COUNT_EVENTS}
    inv = {v: k for k, v in COUNT_EVENTS.items()}
    for ev in events:
        key = inv.get(ev.get("type"))
        if key:
            counts[key] += 1
    return counts


def aggregate_actions(events):
    actions = []
    for ev in events:
        atype = ACTION_EVENTS.get(ev.get("type"))
        if not atype:
            continue
        url = ev.get("url") or ""
        if not ORG_URL_RE.match(url):
            continue                       # renderer boundary: every listed
                                           # action needs a valid org URL. Drop
                                           # empty/non-org urls here rather than
                                           # emit url:"" and fail build.py
                                           # --validate (daily.schema.json). url
                                           # is optional in log-event for these
                                           # types, so this input is permitted.
        actions.append({
            "type": atype,
            "repo": ev.get("repo"),
            "number": ev.get("number"),
            "url": url,
            "summary": str(ev.get("summary", ""))[:200],
        })
    # de-dup on (type, repo, number), keep last
    seen = {}
    for a in actions:
        seen[(a["type"], a["repo"], a["number"])] = a
    return list(seen.values())


def aggregate_usage(events, auth_mode, fallback_gbp):
    by_tier = {k: 0.0 for k in TIER_KEYS}
    sessions = 0
    total = 0.0
    limit_errors = 0
    for ev in events:
        if ev.get("type") != "usage_sample":
            continue
        sessions += 1
        usd = ev.get("api_equiv_usd") or 0
        try:
            usd = float(usd)
        except (TypeError, ValueError):
            usd = 0.0
        total += usd
        tier = ev.get("tier")
        if tier in by_tier:
            by_tier[tier] += usd
        if ev.get("is_error") or ev.get("limit_error"):
            limit_errors += 1
    return {
        "sessions": sessions,
        "api_equiv_usd": round(total, 2),
        "by_tier": {k: round(v, 2) for k, v in by_tier.items()},
        "limit_errors": limit_errors,
        "auth_mode": auth_mode,
        "fallback_spend_gbp_month_to_date": round(float(fallback_gbp or 0.0), 2),
    }


def attention_delta(events, open_path):
    new = sum(1 for e in events if e.get("type") == "attention_raise")
    resolved = sum(1 for e in events if e.get("type") == "attention_resolve")
    open_total, oldest = new, 0
    if open_path and os.path.exists(open_path):
        try:
            with open(open_path, encoding="utf-8") as fh:
                items = json.load(fh)
            if isinstance(items, dict):
                items = items.get("items", [])
            open_total = len(items)
            oldest = max((int(i.get("nights_open", 0)) for i in items), default=0)
        except (OSError, ValueError):
            pass
    return {"new": new, "resolved": resolved, "open_total": open_total,
            "oldest_open_nights": oldest}


def authorized_principals(mentions_dir):
    ids = set()
    if not mentions_dir:
        return []
    for p in glob.glob(os.path.join(mentions_dir, "principals-*.json")):
        try:
            with open(p, encoding="utf-8") as fh:
                doc = json.load(fh)
            for pid in (doc.get("principal_ids") or []):
                if isinstance(pid, int):
                    ids.add(pid)
        except (OSError, ValueError):
            continue
    return sorted(str(i) for i in ids)


def security_events(audit_path, date, event_cap_hits=0):
    ev = {"guard_refusals": 0, "egress_denials": 0, "injection_flags": 0,
          "cap_hits": event_cap_hits}
    if not audit_path or not os.path.exists(audit_path):
        return ev
    try:
        with open(audit_path, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln or date not in ln:
                    continue
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                if (rec.get("ts") or "")[:10] != date:
                    continue
                kind = rec.get("kind")
                if kind == "guard_refusal":
                    ev["guard_refusals"] += 1
                elif kind == "egress_denial":
                    ev["egress_denials"] += 1
                elif kind == "injection_flag":
                    ev["injection_flags"] += 1
                elif kind == "mediator_refusal" and rec.get("refusal") == "cap_hit":
                    ev["cap_hits"] += 1
    except OSError:
        pass
    return ev


def build_record(args):
    events = load_events(args.events_dir, args.date)
    counts = aggregate_counts(events)
    delta = attention_delta(events, args.attention_open)
    record = {
        "schema_version": 3,
        "date": args.date,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fallback_narrative": False,
        # narrative is filled by the single Haiku call in run.sh; a deterministic
        # placeholder keeps the record valid+publishable if that call is skipped.
        "narrative": {"headline": "", "bullets": []},
        "jobs": aggregate_jobs(events),
        "counts": counts,
        "actions": aggregate_actions(events),
        "attention_delta": delta,
        "authorized_principals": authorized_principals(args.mentions_dir),
        "usage": aggregate_usage(events, args.auth_mode, args.fallback_gbp),
        "security_events": security_events(args.audit, args.date),
    }
    # convenience flag for run.sh's "nothing new needs you today" template
    # (DESIGN §6.1) — not part of the schema, stripped before publish.
    record["_needs_you"] = bool(
        delta["new"] or delta["resolved"] or counts["prs_ready"]
        or delta["open_total"])
    return record


def main(argv):
    ap = argparse.ArgumentParser(prog="aggregate.py")
    ap.add_argument("--events-dir", required=True)
    ap.add_argument("--date", required=True, help="YYYY-MM-DD")
    ap.add_argument("--out", help="write the record here (default: stdout)")
    ap.add_argument("--attention-open", help="reports-repo data/attention/open.json")
    ap.add_argument("--audit", help="host audit-YYYY-MM.jsonl for security_events")
    ap.add_argument("--mentions-dir", help="state/mentions for authorized_principals")
    ap.add_argument("--auth-mode", default=os.environ.get("EA_AUTH_MODE", "subscription"))
    ap.add_argument("--fallback-gbp", type=float,
                    default=float(os.environ.get("EA_FALLBACK_SPEND_GBP", "0") or 0))
    args = ap.parse_args(argv)
    record = build_record(args)
    text = json.dumps(record, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv[1:]))
