#!/usr/bin/env python3
# rollup.py — v3 report rollups (DESIGN §6.5, §9 v3: "Rollups (weekly/monthly/
# quarterly/yearly), period narratives — v3 only"). INCREMENTAL: each period is
# built FROM the stored, already-published records ONE level finer than itself
# — weekly from data/daily/**/*.json (the finest grain that exists), monthly
# from stored data/weekly/**/*.json, quarterly from stored data/monthly/**/*.json,
# yearly from stored data/quarterly/**/*.json. A rollup NEVER re-reads raw daily
# history above the weekly level: building a year of quarters costs reading
# four small files, not 365 daily ones.
#
# Deterministic, no model call — near-free, matching scripts/budget.sh's
# "scripts report" posture. The narrative is a templated summary of the
# numbers, exactly like the daily fallback headline in jobs/70-report/run.sh;
# "nothing needed you this period" is an explicit deterministic case (rendered
# via templates/period_nothing.html.j2), never a prompt.
#
# Every record is validated against data/schema/period.schema.json — and its
# urls checked against the same org-public boundary as site/build.py — before
# it is written; a validation failure writes NOTHING (never a partial/invalid
# record). This file does NOT talk to GitHub: like jobs/70-report/aggregate.py
# it only produces the local JSON; a report-side publish step (or a human)
# commits it to the private repo.
#
# site/build.py is not yet wired to glob data/{weekly,monthly,quarterly,yearly}
# into the live site's nav/pages — that is a follow-up once a rollup job exists
# to run this on a schedule (v3). `--render` here gives a standalone preview of
# templates/period.html.j2 in the meantime, reusing build.py's own autoescaping
# jinja2 environment and its URL-boundary helpers so this file does not
# reimplement the renderer's security boundary.
#
# Usage:
#   rollup.py weekly    [--period-id 2026-W30]  [--data-dir DIR]
#   rollup.py monthly   [--period-id 2026-07]
#   rollup.py quarterly [--period-id 2026-Q3]
#   rollup.py yearly    [--period-id 2026]
#   rollup.py weekly --render /tmp/preview.html   # also render a preview page
#   rollup.py monthly --dry-run                   # build+validate, print, write nothing
#
# Omitting --period-id targets the most recently COMPLETED period as of today
# (UTC) — safe to call from cron any day of the following period.
#
# Exit: 0 written (or dry-run); 1 validation/build error; 2 usage error.

import argparse
import glob
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

SITE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SITE_DIR)

# site/build.py is a sibling module. Importing it (rather than re-implementing
# its jinja2 config / URL-boundary regex / iter_urls helper) keeps this file's
# notion of "safe to render" and "safe to link" identical to the live site's,
# with a single source of truth. build.py only acts on import when its own
# __main__ guard fires, so importing it here runs no side effects.
sys.path.insert(0, SITE_DIR)
import build as sitebuild  # noqa: E402

PERIOD_TYPES = ("weekly", "monthly", "quarterly", "yearly")
COUNT_KEYS = ("issues_triaged", "designs_posted", "prs_opened", "prs_ready",
              "prs_merged", "ci_fixed", "mentions_handled", "mentions_declined")
TIER_KEYS = ("low", "mid", "high")
# lower number = shown first among merged notable_actions
ACTION_PRIORITY = {"pr_merged": 0, "pr_ready": 1, "pr_opened": 2,
                    "design_posted": 3, "ci_fixed": 4}
# a finer record built without its own days_covered (older/foreign data)
# assumes this many days per level, purely for the coverage figure shown on
# the page — never used in any arithmetic that affects level/spend.
DAYS_FALLBACK = {"weekly": 1, "monthly": 7, "quarterly": 30, "yearly": 90}
# monthly/quarterly/yearly are built from the stored period ONE level down;
# this is that mapping (weekly has no period-level source — it reads daily).
CHILD_SUB = {"monthly": "weekly", "quarterly": "monthly", "yearly": "quarterly"}


class RollupError(Exception):
    """Validation or build failure — never write a bad or partial record."""


def _read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# --------------------------------------------------------------------------- #
# period-id <-> date-range arithmetic
# --------------------------------------------------------------------------- #
def iso_week_id_and_range(monday):
    """Given the Monday of an ISO week, return (period_id, monday, sunday).
    Uses the ISO week-year, which can differ from monday.year right at the
    turn of the year (e.g. 2027-01-01 is in ISO week 2026-W53)."""
    sunday = monday + timedelta(days=6)
    iso_year, iso_week, _ = monday.isocalendar()
    return "%04d-W%02d" % (iso_year, iso_week), monday, sunday


def month_range(year, month):
    start = date(year, month, 1)
    end = (date(year, month + 1, 1) - timedelta(days=1) if month < 12
           else date(year, 12, 31))
    return "%04d-%02d" % (year, month), start, end


def quarter_range(year, q):
    start_month = (q - 1) * 3 + 1
    start = date(year, start_month, 1)
    if start_month + 3 <= 12:
        end = date(year, start_month + 3, 1) - timedelta(days=1)
    else:
        end = date(year, 12, 31)
    return "%04d-Q%d" % (year, q), start, end


def year_range(year):
    return "%04d" % year, date(year, 1, 1), date(year, 12, 31)


def default_period_id(period_type, today):
    """The most recently COMPLETED period as of `today` — idempotent no matter
    which day of the next period the caller runs on."""
    if period_type == "weekly":
        this_monday = today - timedelta(days=today.isoweekday() - 1)
        last_monday = this_monday - timedelta(days=7)
        pid, _, _ = iso_week_id_and_range(last_monday)
        return pid
    if period_type == "monthly":
        last_month_end = today.replace(day=1) - timedelta(days=1)
        pid, _, _ = month_range(last_month_end.year, last_month_end.month)
        return pid
    if period_type == "quarterly":
        q = (today.month - 1) // 3 + 1
        this_q_start = date(today.year, (q - 1) * 3 + 1, 1)
        last_q_end = this_q_start - timedelta(days=1)
        last_q = (last_q_end.month - 1) // 3 + 1
        pid, _, _ = quarter_range(last_q_end.year, last_q)
        return pid
    if period_type == "yearly":
        return "%04d" % (today.year - 1)
    raise RollupError("unknown period_type: %s" % period_type)


def parse_period_id(period_type, period_id):
    try:
        if period_type == "weekly":
            y, w = period_id.split("-W")
            monday = date.fromisocalendar(int(y), int(w), 1)
            _, start, end = iso_week_id_and_range(monday)
            return start, end
        if period_type == "monthly":
            y, m = period_id.split("-")
            _, start, end = month_range(int(y), int(m))
            return start, end
        if period_type == "quarterly":
            y, q = period_id.split("-Q")
            _, start, end = quarter_range(int(y), int(q))
            return start, end
        if period_type == "yearly":
            _, start, end = year_range(int(period_id))
            return start, end
    except (ValueError, IndexError) as exc:
        raise RollupError("bad --period-id %r for %s: %s" % (period_id, period_type, exc))
    raise RollupError("unknown period_type: %s" % period_type)


# --------------------------------------------------------------------------- #
# loading the finer-grained sources (never above one level down)
# --------------------------------------------------------------------------- #
def load_daily_in_range(data_dir, start, end):
    records = []
    for path in glob.glob(os.path.join(data_dir, "daily", "**", "*.json"), recursive=True):
        if path.endswith(".example.json"):
            continue  # never a live record (deploy/reports-repo/README.md)
        try:
            rec = _read_json(path)
        except (OSError, ValueError):
            continue
        try:
            d = date.fromisoformat(rec.get("date", ""))
        except (TypeError, ValueError):
            continue
        if start <= d <= end:
            records.append(rec)
    records.sort(key=lambda r: r.get("date", ""))
    return records


def load_period_in_range(data_dir, sub, start, end):
    """Load already-built rollups one level down. A child period is assigned
    to the parent whose [start, end] contains the CHILD's own start_date — the
    documented convention that a week/month/quarter 'belongs' to whichever
    coarser period contains its first day. Applied uniformly at every level so
    a monthly rollup never needs to know about days, only about the weekly
    records already on disk."""
    records = []
    for path in glob.glob(os.path.join(data_dir, sub, "**", "*.json"), recursive=True):
        try:
            rec = _read_json(path)
        except (OSError, ValueError):
            continue
        try:
            sd = date.fromisoformat(rec.get("start_date", ""))
        except (TypeError, ValueError):
            continue
        if start <= sd <= end:
            records.append(rec)
    records.sort(key=lambda r: r.get("start_date", ""))
    return records


# --------------------------------------------------------------------------- #
# aggregation (pure functions over already-validated source records)
# --------------------------------------------------------------------------- #
def sum_counts(records, counts_key, actions_key=None):
    """Sum COUNT_KEYS across records. `prs_merged` is not on the daily record
    (jobs/70-report's daily.schema.json has no such count, only a pr_merged
    ACTION) — when actions_key is given and a source lacks prs_merged
    natively, derive it from that source's action list instead of silently
    reporting zero. Period-level sources (monthly+) carry prs_merged for real,
    so no derivation is needed once weekly has computed it once."""
    counts = {k: 0 for k in COUNT_KEYS}
    for rec in records:
        src = counts_key(rec) or {}
        for k in COUNT_KEYS:
            if k == "prs_merged" and k not in src and actions_key is not None:
                counts[k] += sum(1 for a in (actions_key(rec) or [])
                                  if isinstance(a, dict) and a.get("type") == "pr_merged")
            else:
                counts[k] += int(src.get(k, 0) or 0)
    return counts


def sum_usage(records, usage_key):
    usage = {"sessions": 0, "api_equiv_usd": 0.0,
              "by_tier": {k: 0.0 for k in TIER_KEYS}, "limit_errors": 0}
    for rec in records:
        u = usage_key(rec) or {}
        usage["sessions"] += int(u.get("sessions", 0) or 0)
        usage["api_equiv_usd"] += float(u.get("api_equiv_usd", 0) or 0)
        usage["limit_errors"] += int(u.get("limit_errors", 0) or 0)
        by_tier = u.get("by_tier") or {}
        for t in TIER_KEYS:
            usage["by_tier"][t] += float(by_tier.get(t, 0) or 0)
    usage["api_equiv_usd"] = round(usage["api_equiv_usd"], 2)
    usage["by_tier"] = {k: round(v, 2) for k, v in usage["by_tier"].items()}
    return usage


def merge_attention(records, attn_key):
    """`attn_key` returns the daily record's attention_delta (new/resolved/
    open_total/oldest_open_nights) or a period's attention_summary (raised/
    resolved/open_at_end/oldest_open_nights) — both field-name shapes are
    accepted so weekly (daily source) and monthly+ (period source) share one
    merge function. Returns None if no source carried any attention data."""
    raised = resolved = open_at_end = oldest = 0
    saw_any = False
    for rec in records:  # sorted oldest -> newest by the caller
        a = attn_key(rec) or {}
        if not a:
            continue
        saw_any = True
        raised += int(a.get("raised", a.get("new", 0)) or 0)
        resolved += int(a.get("resolved", 0) or 0)
        open_at_end = int(a.get("open_at_end", a.get("open_total", 0)) or 0)  # latest wins
        oldest = max(oldest, int(a.get("oldest_open_nights", 0) or 0))
    if not saw_any:
        return None
    return {"raised": raised, "resolved": resolved,
            "open_at_end": open_at_end, "oldest_open_nights": oldest}


def merge_actions(records, actions_key, cap=25):
    seen = {}
    for rec in records:
        for a in (actions_key(rec) or []):
            if not isinstance(a, dict):
                continue
            url = a.get("url") or ""
            if not sitebuild.ORG_URL_RE.match(url):
                continue  # renderer boundary: never carry a non-org url forward
            key = (a.get("type"), a.get("repo"), a.get("number"))
            seen[key] = {
                "type": a.get("type"), "repo": a.get("repo"),
                "number": a.get("number"), "url": url,
                "summary": str(a.get("summary", ""))[:300],
            }
    out = list(seen.values())
    out.sort(key=lambda a: (ACTION_PRIORITY.get(a["type"], 9),
                             a.get("repo") or "", a.get("number") or 0))
    return out[:cap]


def merge_patterns(records, cap=20):
    """Only period-level sources carry `patterns` today (the daily record
    doesn't); this is a no-op passthrough at the weekly level and starts
    doing real merging once a retro/observation job populates it (DESIGN
    §5.9, v2/v3), with no change needed here when that lands."""
    merged = {}
    order = []
    for rec in records:
        for p in (rec.get("patterns") or []):
            if not isinstance(p, dict) or not p.get("category"):
                continue
            key = (p["category"], tuple(sorted(p.get("repos") or [])))
            if key not in merged:
                merged[key] = {"category": p["category"],
                                "repos": sorted(set(p.get("repos") or [])),
                                "evidence_urls": [], "summary": str(p.get("summary", ""))[:300]}
                order.append(key)
            cur = merged[key]
            for u in (p.get("evidence_urls") or []):
                if sitebuild.ORG_URL_RE.match(u) and u not in cur["evidence_urls"]:
                    cur["evidence_urls"].append(u)
    out = []
    for key in order[:cap]:
        p = dict(merged[key])
        if not p["evidence_urls"]:
            p.pop("evidence_urls")
        out.append(p)
    return out


# --------------------------------------------------------------------------- #
# narrative — deterministic, no model call (see module docstring)
# --------------------------------------------------------------------------- #
PERIOD_NOUN = {"weekly": "week", "monthly": "month", "quarterly": "quarter", "yearly": "year"}


def build_narrative(period_type, period_id, counts, usage, attention, actions, days_covered):
    noun = PERIOD_NOUN.get(period_type, period_type)
    if days_covered == 0:
        headline = "No data recorded for %s %s." % (noun, period_id)
        return {"headline": headline[:140], "bullets": []}, True

    is_quiet = (sum(counts.values()) == 0 and not actions
                and not (attention and attention.get("raised")))
    if is_quiet:
        headline = "Nothing needed you this %s (%s)." % (noun, period_id)
        return {"headline": headline[:140], "bullets": []}, True

    bits = []
    if counts["prs_merged"]:
        bits.append("%d PR%s merged" % (counts["prs_merged"], "" if counts["prs_merged"] == 1 else "s"))
    if counts["prs_ready"]:
        bits.append("%d ready for review" % counts["prs_ready"])
    if counts["issues_triaged"]:
        bits.append("%d issues triaged" % counts["issues_triaged"])
    if counts["designs_posted"]:
        bits.append("%d designs posted" % counts["designs_posted"])
    if attention and attention.get("raised"):
        bits.append("%d attention item%s raised" % (
            attention["raised"], "" if attention["raised"] == 1 else "s"))
    summary = ", ".join(bits) if bits else "routine activity only"
    headline = "%s %s: %s." % (period_type.capitalize(), period_id, summary)

    bullets = []
    if actions:
        bullets.append("%d notable action%s recorded." % (len(actions), "" if len(actions) == 1 else "s"))
    if attention:
        bullets.append(
            "Attention: %d raised, %d resolved, %d open at period end (oldest %d nights)."
            % (attention["raised"], attention["resolved"],
               attention["open_at_end"], attention["oldest_open_nights"]))
    bullets.append("Usage: $%.2f API-equivalent across %d session%s, %d limit error%s."
                    % (usage["api_equiv_usd"], usage["sessions"],
                       "" if usage["sessions"] == 1 else "s",
                       usage["limit_errors"], "" if usage["limit_errors"] == 1 else "s"))
    return {"headline": headline[:140], "bullets": [b[:200] for b in bullets][:8]}, False


# --------------------------------------------------------------------------- #
# build one period record
# --------------------------------------------------------------------------- #
def build_record(period_type, data_dir, period_id):
    if period_type not in PERIOD_TYPES:
        raise RollupError("unknown period_type: %s" % period_type)
    start, end = parse_period_id(period_type, period_id)

    def field(name):
        return lambda r: r.get(name)

    if period_type == "weekly":
        sources = load_daily_in_range(data_dir, start, end)
        actions_field = "actions"
        attn_field = "attention_delta"
    else:
        sources = load_period_in_range(data_dir, CHILD_SUB[period_type], start, end)
        actions_field = "notable_actions"
        attn_field = "attention_summary"

    counts = sum_counts(sources, field("counts"), field(actions_field))
    usage = sum_usage(sources, field("usage"))
    attention = merge_attention(sources, field(attn_field))
    actions = merge_actions(sources, field(actions_field))
    patterns = merge_patterns(sources)
    fallback_days = DAYS_FALLBACK[period_type]
    days_covered = sum(int(r.get("days_covered", fallback_days) or 0) for r in sources)

    narrative, is_empty = build_narrative(period_type, period_id, counts, usage,
                                           attention, actions, days_covered)

    record = {
        "schema_version": 1,
        "period_type": period_type,
        "period_id": period_id,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days_covered": days_covered,
        "narrative": narrative,
        "counts": counts,
        "usage": usage,
    }
    if attention is not None:
        record["attention_summary"] = attention
    if actions:
        record["notable_actions"] = actions
    if patterns:
        record["patterns"] = patterns
    return record, is_empty, len(sources)


# --------------------------------------------------------------------------- #
# validation (schema + the same URL boundary site/build.py enforces)
# --------------------------------------------------------------------------- #
def validate_record(record, schema_path):
    try:
        import jsonschema
    except ImportError:
        raise RollupError("jsonschema is required — pip install -r requirements.txt")
    if not os.path.exists(schema_path):
        raise RollupError("missing schema: %s" % schema_path)
    schema = _read_json(schema_path)
    validator = jsonschema.Draft202012Validator(schema)
    errors = list(validator.iter_errors(record))
    if errors:
        msgs = ["%s: %s" % ("/".join(str(p) for p in e.absolute_path) or "<root>", e.message)
                for e in errors]
        raise RollupError("schema(period) violations:\n  - " + "\n  - ".join(msgs))

    url_errors = ["%s: non-EpiAware url: %r" % (jpath, url)
                  for jpath, url in sitebuild.iter_urls(record)
                  if not sitebuild.ORG_URL_RE.match(url)]
    if url_errors:
        raise RollupError("url boundary violations:\n  - " + "\n  - ".join(url_errors))


# --------------------------------------------------------------------------- #
# output
# --------------------------------------------------------------------------- #
def out_path_for(data_dir, period_type, period_id, start):
    if period_type == "weekly":
        year = start.isocalendar()[0]   # ISO week-year, not start.year
    elif period_type == "yearly":
        return os.path.join(data_dir, "yearly", "%s.json" % period_id)
    else:
        year = start.year
    return os.path.join(data_dir, period_type, str(year), "%s.json" % period_id)


def write_record(path, record):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def render_preview(record, is_empty, out_html, base_url=""):
    """Standalone preview using the same autoescaping env as the live site
    (sitebuild.make_env()) — see module docstring for why build.py isn't
    wired to serve these pages yet."""
    env = sitebuild.make_env()
    tmpl = env.get_template("period.html.j2")
    html = tmpl.render(
        page_title="%s %s" % (record["period_type"].capitalize(), record["period_id"]),
        record=record,
        is_empty=is_empty,
        now=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        base_url=base_url,
        snooze={"active": False},
        nav_pages=[("/index.html", "Needs you"), ("/attention.html", "Attention"),
                   ("/usage.html", "Usage"), ("/patterns.html", "Patterns")],
    )
    out_dir = os.path.dirname(os.path.abspath(out_html))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(out_html, "w", encoding="utf-8") as fh:
        fh.write(html)


# --------------------------------------------------------------------------- #
# entrypoint
# --------------------------------------------------------------------------- #
def main(argv):
    ap = argparse.ArgumentParser(prog="rollup.py", description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("period_type", choices=PERIOD_TYPES)
    ap.add_argument("--period-id",
                     help="e.g. 2026-W30 / 2026-07 / 2026-Q3 / 2026 "
                          "(default: most recently completed period)")
    ap.add_argument("--data-dir", default=os.path.join(REPO_ROOT, "data"),
                     help="reports-repo data/ directory (default: ../data)")
    ap.add_argument("--schema",
                     help="override data/schema/period.schema.json")
    ap.add_argument("--render", metavar="OUT.html",
                     help="also render a standalone preview page")
    ap.add_argument("--base-url", default="", help="absolute base for --render links")
    ap.add_argument("--dry-run", action="store_true",
                     help="build + validate, print the record, write nothing")
    args = ap.parse_args(argv)

    today = datetime.now(timezone.utc).date()
    period_id = args.period_id or default_period_id(args.period_type, today)

    try:
        record, is_empty, n_sources = build_record(args.period_type, args.data_dir, period_id)
        schema_path = args.schema or os.path.join(args.data_dir, "schema", "period.schema.json")
        validate_record(record, schema_path)
    except RollupError as exc:
        sys.stderr.write("rollup: %s\n" % exc)
        return 1

    if args.dry_run:
        print(json.dumps(record, ensure_ascii=False, indent=2))
    else:
        start = date.fromisoformat(record["start_date"])
        path = out_path_for(args.data_dir, args.period_type, period_id, start)
        write_record(path, record)
        sys.stderr.write(
            "rollup: wrote %s (%d source record%s, %s)\n"
            % (path, n_sources, "" if n_sources == 1 else "s",
               "nothing needed you" if is_empty else "narrated"))

    if args.render:
        render_preview(record, is_empty, args.render, args.base_url)
        sys.stderr.write("rollup: rendered preview to %s\n" % args.render)

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
