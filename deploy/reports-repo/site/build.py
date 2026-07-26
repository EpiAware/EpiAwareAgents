#!/usr/bin/env python3
# build.py — render the private EpiAwareAgentReports data into a static, tailnet-
# served site (DESIGN §6.5), and act as the renderer-as-security-boundary. The
# reports still summarise attacker-authored issue activity, so serving privately
# does NOT relax these rules:
#
#   * Jinja2 autoescape is ON for every template — record text is DATA, never
#     HTML/Markdown. Nothing is ever marked |safe.
#   * EVERY url in EVERY record must match ^https://github.com/EpiAware/ or the
#     build FAILS loudly (the caller then raises an attention item).
#   * ALL records are validated against data/schema/*.schema.json before any
#     rendering; a validation failure fails the build.
#   * Unknown fields are dropped at render; next_action is enum-templated from a
#     fixed map, never agent free text.
#
# Modes:
#   build.py               validate everything, then render the static site
#   build.py --validate    validate only (schemas + URL boundary), no rendering;
#                           exits nonzero on any failure (used by the 06:00 push)
#
# Stdlib + jinja2 + jsonschema only (see requirements.txt). No network, no host
# paths in output — only counts, templated one-liners, and org-public URLs.

import argparse
import glob
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone

ORG_URL_RE = re.compile(r"^https://github\.com/EpiAware/")

SITE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SITE_DIR)
TEMPLATES_DIR = os.path.join(SITE_DIR, "templates")
STATIC_DIR = os.path.join(SITE_DIR, "static")

SEV_RANK = {"blocked": 100, "decision": 70, "review": 40, "fyi": 10}
NEEDS_YOU_SEVERITIES = {"blocked", "decision", "review"}

# Templated one-liners for the attention "next_action" — a FIXED enum keyed by
# next_action_code, never agent free text (DESIGN §6.2 redteam m4). Args are IDs
# and numbers substituted in; repo/number come from the item itself.
NEXT_ACTION_TEMPLATES = {
    "review_pr": "Review pull request {repo}#{number}.",
    "unstick_pr": "The agent could not unstick {repo}#{number}; take a look.",
    "resolve_conflict": "Resolve the merge conflict on {repo}#{number}.",
    "decision_needed": "A design decision is needed on {repo}#{number}.",
    "stuck_manual": "Manually unstick {repo}#{number}.",
    "security_review": "Review flagged activity on {repo}#{number}.",
    "auth_expired": "Re-authenticate the fleet — the Anthropic credential has expired.",
    "rotate_credential": "Rotate the fleet credential (monthly rotation is due).",
    "disk_low": "Free disk space on the host — the night stopped early.",
    "funnel_active": "Disable Tailscale Funnel immediately — the private site is exposed.",
    "budget_red": "Budget breaker is RED — review usage before re-enabling jobs.",
}


class BuildError(Exception):
    """Any renderer-boundary or validation failure. Fails the build."""


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
def _read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def load_schemas(data_dir):
    schema_dir = os.path.join(data_dir, "schema")
    schemas = {}
    for name in ("daily", "period", "attention", "observation"):
        path = os.path.join(schema_dir, "%s.schema.json" % name)
        if not os.path.exists(path):
            raise BuildError("missing schema: %s" % path)
        schemas[name] = _read_json(path)
    return schemas


def load_daily_records(data_dir):
    """Every data/daily/**/*.json, newest date first. Includes the shipped
    .example.json so a fresh template still renders a demo."""
    records = []
    pattern = os.path.join(data_dir, "daily", "**", "*.json")
    for path in glob.glob(pattern, recursive=True):
        try:
            rec = _read_json(path)
        except (OSError, ValueError) as exc:
            raise BuildError("unreadable daily record %s: %s" % (path, exc))
        records.append((path, rec))
    records.sort(key=lambda pr: pr[1].get("date", ""), reverse=True)
    return records


def load_attention(data_dir):
    """Normalise data/attention/open.json (array OR {items:[...]}) to a list;
    absent store degrades to []."""
    path = os.path.join(data_dir, "attention", "open.json")
    if not os.path.exists(path):
        return []
    doc = _read_json(path)
    if isinstance(doc, dict):
        return list(doc.get("items", []))
    if isinstance(doc, list):
        return doc
    raise BuildError("attention/open.json must be an array or an object")


def load_resolved(data_dir):
    items = []
    for path in sorted(glob.glob(os.path.join(data_dir, "attention", "resolved", "*.json"))):
        doc = _read_json(path)
        items.extend(doc.get("items", []) if isinstance(doc, dict) else doc)
    return items


def load_observations(data_dir):
    obs = []
    for path in sorted(glob.glob(os.path.join(data_dir, "observations", "*.jsonl"))):
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    obs.append(json.loads(ln))
                except ValueError as exc:
                    raise BuildError("bad observation line in %s: %s" % (path, exc))
    return obs


def load_period_records(data_dir):
    records = []
    for sub in ("weekly", "monthly", "quarterly", "yearly"):
        for path in glob.glob(os.path.join(data_dir, sub, "**", "*.json"), recursive=True):
            records.append((path, _read_json(path)))
    return records


def load_snooze(data_dir):
    path = os.path.join(data_dir, "control", "snooze.json")
    if not os.path.exists(path):
        return {"active": False}
    doc = _read_json(path)
    return {
        "active": bool(doc.get("active") or doc.get("snoozed")),
        "until": doc.get("until"),
        "reason": doc.get("reason"),
    }


# --------------------------------------------------------------------------- #
# validation + URL boundary (the security seam)
# --------------------------------------------------------------------------- #
def iter_urls(obj, path="$"):
    """Yield (json_path, url_string) for every 'url' scalar and every entry of
    an 'evidence_urls' list, anywhere in the record."""
    if isinstance(obj, dict):
        for key, val in obj.items():
            here = "%s.%s" % (path, key)
            if key == "url" and isinstance(val, str):
                yield here, val
            elif key == "evidence_urls" and isinstance(val, list):
                for idx, url in enumerate(val):
                    if isinstance(url, str):
                        yield "%s[%d]" % (here, idx), url
            else:
                yield from iter_urls(val, here)
    elif isinstance(obj, list):
        for idx, val in enumerate(obj):
            yield from iter_urls(val, "%s[%d]" % (path, idx))


def check_url_boundary(label, record, errors):
    for jpath, url in iter_urls(record):
        if not ORG_URL_RE.match(url):
            errors.append("%s: non-EpiAware url at %s: %r" % (label, jpath, url))


def validate_all(data_dir, schemas):
    """Validate every record against its schema and enforce the URL boundary.
    Returns a list of human-readable error strings (empty == clean)."""
    try:
        import jsonschema
    except ImportError:
        raise BuildError(
            "jsonschema is required for validation — pip install -r requirements.txt")

    validators = {
        name: jsonschema.Draft202012Validator(schema)
        for name, schema in schemas.items()
    }
    errors = []

    def _validate(label, record, schema_name):
        for err in validators[schema_name].iter_errors(record):
            loc = "/".join(str(p) for p in err.absolute_path) or "<root>"
            errors.append("%s: schema(%s) at %s: %s" % (label, schema_name, loc, err.message))
        check_url_boundary(label, record, errors)

    for path, rec in load_daily_records(data_dir):
        _validate(os.path.relpath(path, data_dir), rec, "daily")

    for path, rec in load_period_records(data_dir):
        _validate(os.path.relpath(path, data_dir), rec, "period")

    open_path = os.path.join(data_dir, "attention", "open.json")
    if os.path.exists(open_path):
        _validate("attention/open.json", _read_json(open_path), "attention")
    for path in sorted(glob.glob(os.path.join(data_dir, "attention", "resolved", "*.json"))):
        _validate(os.path.relpath(path, data_dir), _read_json(path), "attention")

    for idx, obs in enumerate(load_observations(data_dir)):
        _validate("observations[%d]" % idx, obs, "observation")

    return errors


# --------------------------------------------------------------------------- #
# view helpers
# --------------------------------------------------------------------------- #
def render_next_action(item):
    code = item.get("next_action_code", "")
    tmpl = NEXT_ACTION_TEMPLATES.get(code)
    if not tmpl:
        return code.replace("_", " ").strip() or "Needs a human."
    args = dict(item.get("next_action_args") or {})
    args.setdefault("repo", item.get("repo", ""))
    args.setdefault("number", item.get("number", ""))
    try:
        return tmpl.format(**args)
    except (KeyError, IndexError, ValueError):
        return tmpl  # unfilled template still reads as a sane instruction


def attention_sort_key(item):
    # severity band, then new/changed first, then oldest first
    return (
        -SEV_RANK.get(item.get("severity"), 0),
        0 if item.get("changed_since_last_build") else 1,
        -int(item.get("nights_open") or 0),
    )


def is_needs_you(item):
    if item.get("state") == "resolved":
        return False
    sev = item.get("severity")
    if sev in NEEDS_YOU_SEVERITIES:
        return True
    # genuinely anomalous security events are admitted even at fyi (DESIGN §6.2)
    return item.get("kind") == "security"


def decorate_attention(items):
    out = []
    for item in items:
        view = dict(item)
        view["next_action_text"] = render_next_action(item)
        view["severity_rank"] = SEV_RANK.get(item.get("severity"), 0)
        out.append(view)
    return out


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def make_env():
    import jinja2
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES_DIR),
        autoescape=True,               # ON for every template — the boundary
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=jinja2.StrictUndefined,
    )
    return env


def day_href(date, base_url):
    return "%s/day/%s.html" % (base_url.rstrip("/"), date) if base_url else "/day/%s.html" % date


def write_page(out_dir, rel_path, html):
    dest = os.path.join(out_dir, rel_path)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "w", encoding="utf-8") as fh:
        fh.write(html)


def build_site(data_dir, out_dir, base_url):
    env = make_env()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    dailies = load_daily_records(data_dir)
    latest = dailies[0][1] if dailies else None
    attention_open = decorate_attention(load_attention(data_dir))
    attention_open.sort(key=attention_sort_key)
    resolved = decorate_attention(load_resolved(data_dir))
    observations = load_observations(data_dir)
    snooze = load_snooze(data_dir)

    needs_you = [i for i in attention_open if is_needs_you(i)]
    ops_log = [i for i in attention_open if not is_needs_you(i)]

    common = {
        "now": now_iso,
        "base_url": base_url,
        "snooze": snooze,
        "nav_pages": [
            ("/index.html", "Needs you"),
            ("/attention.html", "Attention"),
            ("/usage.html", "Usage"),
            ("/patterns.html", "Patterns"),
        ],
    }

    # reset output dir (static site is disposable; source of truth is the repo)
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)
    if os.path.isdir(STATIC_DIR):
        shutil.copytree(STATIC_DIR, os.path.join(out_dir, "static"))

    # index — Needs-you FIRST, delta narrative SECOND, numbers THIRD, ops log collapsed
    write_page(out_dir, "index.html", env.get_template("index.html.j2").render(
        page_title="Needs you",
        needs_you=needs_you,
        ops_log=ops_log,
        latest=latest,
        recent_days=[r for _, r in dailies[:14]],
        **common,
    ))

    # per-day pages
    for _, rec in dailies:
        write_page(out_dir, "day/%s.html" % rec["date"],
                   env.get_template("day.html.j2").render(
                       page_title="Day %s" % rec["date"],
                       record=rec,
                       **common,
                   ))

    # attention (open + resolved archive)
    write_page(out_dir, "attention.html", env.get_template("attention.html.j2").render(
        page_title="Attention",
        needs_you=needs_you,
        ops_log=ops_log,
        resolved=resolved,
        **common,
    ))

    # usage
    write_page(out_dir, "usage.html", env.get_template("usage.html.j2").render(
        page_title="Usage",
        days=[r for _, r in dailies],
        totals=usage_totals(dailies),
        **common,
    ))

    # patterns (retro findings + observation ledger; retro itself is v2)
    write_page(out_dir, "patterns.html", env.get_template("patterns.html.j2").render(
        page_title="Patterns",
        observations=observations,
        by_category=group_observations(observations),
        **common,
    ))

    # Atom feed
    write_page(out_dir, "feed.xml", env.get_template("feed.xml.j2").render(
        entries=feed_entries(dailies, attention_open, base_url),
        **common,
    ))


def usage_totals(dailies):
    total = 0.0
    by_tier = {"low": 0.0, "mid": 0.0, "high": 0.0}
    sessions = 0
    limit_errors = 0
    for _, rec in dailies:
        usage = rec.get("usage", {})
        total += float(usage.get("api_equiv_usd") or 0)
        sessions += int(usage.get("sessions") or 0)
        limit_errors += int(usage.get("limit_errors") or 0)
        for tier, val in (usage.get("by_tier") or {}).items():
            if tier in by_tier:
                by_tier[tier] += float(val or 0)
    return {
        "api_equiv_usd": round(total, 2),
        "by_tier": {k: round(v, 2) for k, v in by_tier.items()},
        "sessions": sessions,
        "limit_errors": limit_errors,
    }


def group_observations(observations):
    groups = {}
    for obs in observations:
        groups.setdefault(obs.get("category", "uncategorised"), []).append(obs)
    return groups


def feed_entries(dailies, attention_open, base_url):
    entries = []
    for _, rec in dailies[:20]:
        date = rec.get("date")
        headline = (rec.get("narrative") or {}).get("headline") or "Daily report"
        entries.append({
            "id": "tag:epiaware-agent,2026:daily:%s" % date,
            "title": "Daily report %s" % date,
            "updated": rec.get("generated_at"),
            "summary": headline,
            "link": day_href(date, base_url),
        })
    for item in sorted(attention_open, key=attention_sort_key):
        if item.get("state") == "resolved":
            continue
        entries.append({
            "id": "tag:epiaware-agent,2026:attention:%s" % item.get("id"),
            "title": "[%s] %s" % (item.get("severity"), render_next_action(item)),
            "updated": item.get("last_seen"),
            "summary": render_next_action(item),
            # item url already passed the boundary in validate_all
            "link": item.get("url") or "",
        })
    entries.sort(key=lambda e: e.get("updated") or "", reverse=True)
    return entries


# --------------------------------------------------------------------------- #
# entrypoint
# --------------------------------------------------------------------------- #
def main(argv):
    ap = argparse.ArgumentParser(prog="build.py", description=__doc__)
    ap.add_argument("--data-dir", default=os.path.join(REPO_ROOT, "data"),
                    help="reports-repo data/ directory (default: ../data)")
    ap.add_argument("--out", default=os.path.join(REPO_ROOT, "_site"),
                    help="static output directory (default: ../_site)")
    ap.add_argument("--base-url", default="",
                    help="absolute site base for feed links; empty => root-relative")
    ap.add_argument("--validate", action="store_true",
                    help="validate records + URL boundary only, then exit")
    args = ap.parse_args(argv)

    try:
        schemas = load_schemas(args.data_dir)
        errors = validate_all(args.data_dir, schemas)
        if errors:
            sys.stderr.write("VALIDATION FAILED (%d):\n" % len(errors))
            for err in errors:
                sys.stderr.write("  - %s\n" % err)
            return 1
        if args.validate:
            sys.stderr.write("OK: all records valid; every url is org-public.\n")
            return 0
        build_site(args.data_dir, args.out, args.base_url)
        sys.stderr.write("OK: site built to %s\n" % args.out)
        return 0
    except BuildError as exc:
        sys.stderr.write("BUILD ERROR: %s\n" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
