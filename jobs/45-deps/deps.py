#!/usr/bin/env python3
# jobs/45-deps/deps.py — the deterministic HOST half of 45-deps (DESIGN §5.8).
#
# One dep-bump PR per repo per week, ALWAYS ending at a human-merged PR
# (product 7.2). Per-repo policy (`policy/repos.yaml`, the `deps:` field) picks
# ONE of three modes; run.sh dispatches on the value this file returns:
#
#   fleet        — this job drives the bump itself: an actor container runs
#                  Pkg.update() (Julia, ONLY here per .claude/rules/julia.md)
#                  or the repo's own R dependency mechanism, inside a declared
#                  file set the host computes from the repo's `lang`; the host
#                  then pushes (bin-host/finish-job) and opens a READY, ea:deps
#                  labelled PR (bin-host/gh-write). No model ever pushes or
#                  opens anything itself.
#   compathelper /
#   dependabot   — that tool owns bumps here; this job only UNSTICKS its
#                  existing PRs (a stuck check == failing CI or a merge
#                  conflict) with ONE neutral, idempotent nudge comment + an
#                  attention item. No code change, no push, no PR of our own.
#   none         — skip the repo entirely.
#
# The model never decides selection, dedup, or mode: all of that is here, in
# code. The design record equivalent for this job is the declared-files list
# THIS FILE computes from `lang` — never the model's word — reconciled again
# at the byte level by finish-job. Reads use lib/gh_api; writes go through
# bin-host/gh-write; pushes through bin-host/finish-job; events through
# bin/log-event. The token is read from EA_GH_TOKEN in the environment, never
# argv (CLAUDE.md hard rule: no secrets on argv or in a log).
#
# Subcommands:
#   mode        — per-repo {mode, lang, tier} from policy/repos.yaml (no token).
#   precheck    — fleet mode only: already bumped this ISO week, or an agent
#                 deps PR already open and awaiting a human? -> skip.
#   prepare     — fleet mode: compute branch/declared files, stage the actor
#                 task file.
#   collect     — fleet mode: reconcile one actor container's result against
#                 the declared set; build the proposed-changes bundle.
#   finalize    — fleet mode: push (finish-job) -> open READY PR (ea:deps) ->
#                 record the week done -> events.
#   unstick     — compathelper/dependabot mode: scan that tool's open PRs for
#                 a stuck check; post one nudge (idempotent) + attention item.

import argparse
import json
import os
import re
import subprocess
import sys
import time

REPO_ROOT = os.environ.get("REPO_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "bin"))

# load lib/gh_api by path (no .py extension, DESIGN §2.2)
import importlib.machinery
import importlib.util
_loader = importlib.machinery.SourceFileLoader(
    "gh_api", os.path.join(REPO_ROOT, "lib", "gh_api"))
_spec = importlib.util.spec_from_loader("gh_api", _loader)
gh_api = importlib.util.module_from_spec(_spec)
_loader.exec_module(gh_api)

# the shared, dependency-free YAML reader (bin/lib_mentions.py, a normal
# module — unlike lib/gh_api it DOES carry the .py extension).
import lib_mentions as lm

GH_WRITE = os.path.join(REPO_ROOT, "bin-host", "gh-write")
FINISH_JOB = os.path.join(REPO_ROOT, "bin-host", "finish-job")
LOG_EVENT = os.path.join(REPO_ROOT, "bin", "log-event")
REPOS_YAML = os.environ.get("EA_REPOS_CONFIG") or os.path.join(REPO_ROOT, "policy", "repos.yaml")

FOOTER = ("epiaware-agent is EpiAware's automated maintainer — problems? "
          "mention @Seabbs.")
MARKER = "<!-- ea:m job=deps unit=%s v=1 -->"
DELIM_RE = re.compile(r"<(/?)untrusted-content", re.I)
BRANCH_RE = re.compile(r"^epiaware-agent/[a-z0-9-]+/[0-9]+(-[a-z0-9-]+)?$")

MODES = {"fleet", "compathelper", "dependabot", "none"}
L_DEPS = "ea:deps"
L_WAITING = "ea:waiting-on-human"

# declared file set by language — the ONLY paths a fleet-mode actor may touch.
# Best-effort: a repo need not use every listed mechanism; the actor only
# writes what its dep tool actually changes, and every path is re-validated by
# finish-job at the byte level regardless.
DECLARED_BY_LANG = {
    "julia": ["Project.toml", "Manifest.toml"],
    "r": ["DESCRIPTION", "renv.lock"],
}


def die(msg, code=2):
    sys.stderr.write("deps.py: %s\n" % msg)
    sys.exit(code)


def token():
    tok = os.environ.get("EA_GH_TOKEN")
    if not tok:
        die("EA_GH_TOKEN not set")
    return tok


def _attr(v):
    return re.sub(r'[<>"\r\n]', "", str(v))[:200]


def envelope(source, author, body):
    esc = DELIM_RE.sub(r"&lt;\1untrusted-content", body or "")
    return ('<untrusted-content source="%s" author="%s">\n%s\n</untrusted-content>'
            % (_attr(source), _attr(author), esc))


def one_line(text, limit=160):
    """Collapse untrusted free text to a single safe line (no marker injection)."""
    s = re.sub(r"<!--.*?-->", "", str(text or ""), flags=re.S)
    s = re.sub(r"[\r\n\t]+", " ", s).strip()
    return s[:limit]


def gh_write(verb, repo, payload, job_id=None):
    args = [GH_WRITE, verb, "--stdin-json", "--repo", repo]
    if job_id:
        args += ["--job-id", job_id]
    proc = subprocess.run(args, input=json.dumps(payload).encode("utf-8"),
                          capture_output=True)
    out = proc.stdout.decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        sys.stderr.write("deps.py: gh-write %s rc=%d: %s\n" % (
            verb, proc.returncode, proc.stderr.decode("utf-8", "replace").strip()))
        return proc.returncode, None
    try:
        return 0, (json.loads(out) if out else None)
    except ValueError:
        return 0, None


def log_event(etype, *pairs):
    subprocess.run([LOG_EVENT, etype, *pairs], check=False, stdout=subprocess.DEVNULL)


# --- policy/repos.yaml lookup (trusted host file; no token needed) ----------

_NAME_RE = re.compile(r"^\s*-\s*(?:name|repo)\s*:\s*['\"]?([A-Za-z0-9._/-]+)")
_FIELD_RE = {
    "tier": re.compile(r"^\s+tier\s*:\s*['\"]?([A-Za-z]+)"),
    "deps": re.compile(r"^\s+deps\s*:\s*['\"]?([A-Za-z]+)"),
    "lang": re.compile(r"^\s+lang\s*:\s*['\"]?([A-Za-z]+)"),
}


def _fallback_scan(text, want_repo):
    """Line-based fallback (mirrors jobs/_lib.sh's ea_policy_repos): the shared
    YAML reader currently rejects the folded (`notes: >`) scalars in the real
    repos.yaml. Extract just the fields this job needs for ONE repo."""
    defaults = {"tier": "triage", "deps": "none", "lang": "unknown"}
    in_defaults = False
    in_repos = False
    cur_name = None
    cur = dict(defaults)
    for ln in text.splitlines():
        if re.match(r"^defaults\s*:", ln):
            in_defaults, in_repos = True, False
            continue
        if re.match(r"^repos\s*:", ln):
            in_defaults, in_repos = False, True
            continue
        if re.match(r"^[A-Za-z]", ln):
            in_defaults = in_repos = False
            continue
        if in_defaults:
            for k, rx in _FIELD_RE.items():
                m = rx.match(ln)
                if m:
                    defaults[k] = m.group(1)
            continue
        if not in_repos:
            continue
        m = _NAME_RE.match(ln)
        if m:
            if cur_name == want_repo:
                return cur
            cur_name, cur = m.group(1), dict(defaults)
            continue
        if cur_name:
            for k, rx in _FIELD_RE.items():
                fm = rx.match(ln)
                if fm:
                    cur[k] = fm.group(1)
    if cur_name == want_repo:
        return cur
    return None


def repo_policy(repo):
    """Return {"mode": str, "lang": str, "tier": str} for `repo`, defaulting to
    the safest posture (mode=none) if the repo is absent or the file
    unreadable — a repo not listed here is not touched (DESIGN §2.2)."""
    try:
        with open(REPOS_YAML, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as e:
        sys.stderr.write("deps.py: cannot read %s: %s\n" % (REPOS_YAML, e))
        return {"mode": "none", "lang": "unknown", "tier": "triage"}

    try:
        doc = lm.parse_yaml(text)
        if not isinstance(doc, dict):
            raise ValueError("repos.yaml is not a mapping")
        defaults = doc.get("defaults") if isinstance(doc.get("defaults"), dict) else {}
        found = None
        for entry in (doc.get("repos") or []):
            if isinstance(entry, dict) and (entry.get("name") or entry.get("repo")) == repo:
                found = entry
                break
        if found is None:
            return {"mode": "none", "lang": "unknown", "tier": "triage"}
        mode = found.get("deps", defaults.get("deps", "none"))
        lang = found.get("lang", defaults.get("lang", "unknown"))
        tier = found.get("tier", defaults.get("tier", "triage"))
    except Exception as e:
        sys.stderr.write("deps.py: structured parse failed (%s); using line-based "
                         "fallback\n" % e)
        got = _fallback_scan(text, repo)
        if not got:
            return {"mode": "none", "lang": "unknown", "tier": "triage"}
        mode, lang, tier = got["deps"], got["lang"], got["tier"]

    if mode not in MODES:
        sys.stderr.write("deps.py: unknown deps mode %r for %s; treating as none\n"
                         % (mode, repo))
        mode = "none"
    return {"mode": mode, "lang": str(lang).lower(), "tier": str(tier).lower()}


def cmd_mode(args):
    json.dump(repo_policy(args.repo), sys.stdout)
    sys.stdout.write("\n")
    return 0


# --- reads --------------------------------------------------------------

def list_open_prs(repo, tok):
    owner, name = repo.split("/", 1)
    out = []
    for page in range(1, 6):
        st, _, data = gh_api.request(
            "GET", "/repos/%s/%s/pulls?state=open&per_page=100&page=%d"
            % (owner, name, page), token=tok)
        if st != 200 or not data:
            break
        out.extend(data)
        if len(data) < 100:
            break
    return out


def get_pr(repo, number, tok):
    owner, name = repo.split("/", 1)
    st, _, data = gh_api.request(
        "GET", "/repos/%s/%s/pulls/%d" % (owner, name, number), token=tok)
    return data if st == 200 and isinstance(data, dict) else None


def list_issue_comments(repo, number, tok):
    owner, name = repo.split("/", 1)
    out = []
    for page in range(1, 6):
        st, _, data = gh_api.request(
            "GET", "/repos/%s/%s/issues/%d/comments?per_page=100&page=%d"
            % (owner, name, number, page), token=tok)
        if st != 200 or not data:
            break
        out.extend(data)
        if len(data) < 100:
            break
    return out


def combined_status_failing(repo, sha, tok):
    owner, name = repo.split("/", 1)
    st, _, data = gh_api.request(
        "GET", "/repos/%s/%s/commits/%s/status" % (owner, name, sha), token=tok)
    if st == 200 and isinstance(data, dict) and data.get("state") in ("failure", "error"):
        return True
    st2, _, data2 = gh_api.request(
        "GET", "/repos/%s/%s/commits/%s/check-runs" % (owner, name, sha), token=tok)
    if st2 == 200 and isinstance(data2, dict):
        for run in (data2.get("check_runs") or []):
            if run.get("conclusion") in ("failure", "timed_out", "cancelled"):
                return True
    return False


def repo_slug(repo):
    return re.sub(r"[^a-z0-9-]+", "-", repo.split("/", 1)[1].lower()).strip("-")


def iso_week():
    return time.strftime("%G-W%V", time.gmtime())


def week_number():
    """A numeric ISO year*100+week for the branch's required [0-9]+ segment."""
    return int(time.strftime("%G", time.gmtime())) * 100 + int(time.strftime("%V", time.gmtime()))


# --- fleet mode: precheck (weekly dedup) ------------------------------------

def state_path(state_dir, repo):
    return os.path.join(state_dir, "week-%s.json" % repo_slug(repo))


def cmd_precheck(args):
    tok = token()
    week = iso_week()

    try:
        with open(state_path(args.state_dir, args.repo), encoding="utf-8") as fh:
            done = json.load(fh)
        if done.get("week") == week:
            json.dump({"status": "skip", "reason": "already_bumped_this_week"}, sys.stdout)
            sys.stdout.write("\n")
            return 0
    except (OSError, ValueError):
        pass

    prefix = "epiaware-agent/deps/"
    for pr in list_open_prs(args.repo, tok):
        head = ((pr.get("head") or {}).get("ref") or "")
        if head.startswith(prefix):
            json.dump({"status": "skip", "reason": "pr_already_open",
                       "pr": pr.get("number")}, sys.stdout)
            sys.stdout.write("\n")
            return 0

    json.dump({"status": "proceed", "week": week}, sys.stdout)
    sys.stdout.write("\n")
    return 0


# --- fleet mode: prepare -----------------------------------------------------

def cmd_prepare(args):
    pol = repo_policy(args.repo)
    if pol["mode"] != "fleet":
        die("prepare: %s is not deps:fleet (mode=%s)" % (args.repo, pol["mode"]), 2)
    declared = DECLARED_BY_LANG.get(pol["lang"])
    if not declared:
        json.dump({"status": "skip", "reason": "unsupported_lang:%s" % pol["lang"]},
                  sys.stdout)
        sys.stdout.write("\n")
        return 0

    branch = "epiaware-agent/deps/%d-%s" % (week_number(), repo_slug(args.repo))
    if not BRANCH_RE.match(branch):
        die("computed invalid branch %r" % branch, 2)

    with open(args.declared_out, "w", encoding="utf-8") as fh:
        for p in declared:
            fh.write(p + "\n")

    if pol["lang"] == "julia":
        instruction = (
            "Run Pkg.update() for this package's Project.toml/Manifest.toml — "
            "the ONE job in the fleet allowed to (.claude/rules/julia.md). Stay "
            "within declared_files; do not touch source, docs, or .JuliaFormatter.toml."
        )
    elif pol["lang"] == "r":
        instruction = (
            "Bump this package's declared dependency constraints using its own "
            "mechanism (e.g. renv::update()/renv::snapshot() if the repo uses "
            "renv, otherwise tightening/loosening version bounds in DESCRIPTION "
            "per CRAN conventions). Stay within declared_files."
        )
    else:  # pragma: no cover — guarded by the DECLARED_BY_LANG.get() above
        instruction = "Bump dependencies for this package. Stay within declared_files."

    task = {
        "schema_version": 1,
        "repo": args.repo,
        "base": args.base,
        "lang": pol["lang"],
        "declared_files": declared,
        "instruction": instruction + (
            " Then run the package's own test suite; a failing suite is an "
            "honest 'test_status: failed', not a reason to fudge the update."
        ),
        "proposed_changes": [],
    }
    with open(args.out_actor_task, "w", encoding="utf-8") as fh:
        json.dump(task, fh, ensure_ascii=False, indent=2)

    json.dump({"status": "proceed", "branch": branch, "base": args.base,
              "lang": pol["lang"]}, sys.stdout)
    sys.stdout.write("\n")
    return 0


# --- fleet mode: collect (reconcile one actor container's result) ----------

def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def cmd_collect(args):
    result = _read_json(os.path.join(args.workdir, ".ea-result.json")) or {}
    output = _read_json(os.path.join(args.workdir, ".ea-output.json")) or {}

    status = result.get("status")
    if status not in ("ok", None):
        json.dump({"status": "fail", "reason": "actor_status_%s" % status}, sys.stdout)
        sys.stdout.write("\n")
        return 0

    declared = set()
    with open(args.declared, encoding="utf-8") as fh:
        for ln in fh:
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                declared.add(os.path.normpath(ln))

    # authoritative changed set = harness git-status, never the model's word.
    raw_changed = result.get("changed_files") or []
    paths = []
    for entry in raw_changed:
        p = entry.get("path") if isinstance(entry, dict) else entry
        if isinstance(p, str) and p:
            paths.append(os.path.normpath(p))
    paths = sorted(set(paths))

    if not paths:
        json.dump({"status": "empty", "reason": "no_changed_files"}, sys.stdout)
        sys.stdout.write("\n")
        return 0

    out_of_set = [p for p in paths if p not in declared]
    if out_of_set:
        json.dump({"status": "out_of_set", "paths": out_of_set[:20]}, sys.stdout)
        sys.stdout.write("\n")
        return 0

    changes = []
    for p in paths:
        full = os.path.join(args.workdir, p)
        if os.path.islink(full):
            json.dump({"status": "fail", "reason": "symlink:%s" % p}, sys.stdout)
            sys.stdout.write("\n")
            return 0
        if not os.path.exists(full):
            changes.append({"path": p, "op": "delete"})
            continue
        try:
            with open(full, "r", encoding="utf-8") as fh:
                content = fh.read()
        except (OSError, UnicodeDecodeError) as e:
            json.dump({"status": "fail", "reason": "unreadable:%s:%s" % (p, e)},
                      sys.stdout)
            sys.stdout.write("\n")
            return 0
        changes.append({"path": p, "op": "upsert", "content": content})

    bundle = {
        "schema_version": 1,
        "repo": args.repo,
        "changed_files": changes,
        "test_status": output.get("test_status", "not_run"),
        "test_command": one_line(output.get("test_command", ""), 200),
        "commit_message": one_line(output.get("commit_message", ""), 120),
        "summary": one_line(output.get("summary", ""), 500),
    }
    with open(args.out_bundle, "w", encoding="utf-8") as fh:
        json.dump(bundle, fh, ensure_ascii=False)

    json.dump({"status": "ok", "changed": len(changes),
               "test_status": bundle["test_status"]}, sys.stdout)
    sys.stdout.write("\n")
    return 0


# --- fleet mode: push (finish-job) ------------------------------------------

def push_branch(repo, branch, base, bundle, declared_file):
    import tempfile
    commit_msg = bundle.get("commit_message") or ("epiaware-agent: weekly dependency bump")
    manifest = {
        "schema_version": 1,
        "branch": branch,
        "base": base,
        "commit_message": commit_msg,
        "summary": bundle.get("summary", ""),
        "changed_files": bundle.get("changed_files", []),
    }
    staging = tempfile.mkdtemp(prefix="ea-deps-push-", dir=os.environ.get("EA_WORK") or None)
    try:
        with open(os.path.join(staging, ".ea-result.json"), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False)
        cmd = [FINISH_JOB, "--workspace", staging, "--repo", repo,
               "--declared-files", declared_file]
        proc = subprocess.run(cmd, capture_output=True)
        detail = proc.stdout.decode("utf-8", "replace").strip() or \
            proc.stderr.decode("utf-8", "replace").strip()
        return proc.returncode == 0, detail
    finally:
        subprocess.run(["rm", "-rf", "--", staging], check=False)


def build_pr_body(repo, branch, bundle, test_status):
    changed = bundle.get("changed_files", [])
    lines = [MARKER % branch, ""]
    lines.append("Weekly dependency bump for `%s`." % repo)
    lines.append("")
    lines.append("**Changed files** (%d):" % len(changed))
    for c in changed:
        op = c.get("op", "upsert")
        tag = "deleted" if op == "delete" else "modified"
        lines.append("- `%s` (%s)" % (one_line(c.get("path", ""), 200), tag))
    lines.append("")
    lines.append("**Tests:** %s%s" % (
        test_status,
        (" — `%s`" % one_line(bundle.get("test_command"), 120))
        if bundle.get("test_command") else ""))
    lines.append("")
    lines.append("_Prepared by the fleet's weekly dependency job "
                 "(DESIGN §5.8). A human reviews and merges — the agent "
                 "never merges._")
    lines.append("")
    lines.append("---")
    lines.append("_%s_" % FOOTER)
    return "\n".join(lines)


def cmd_finalize(args):
    bundle = _read_json(args.bundle)
    if not isinstance(bundle, dict) or not bundle.get("changed_files"):
        die("finalize: empty/invalid bundle", 2)

    ok, detail = push_branch(args.repo, args.branch, args.base, bundle, args.declared)
    if not ok:
        sys.stderr.write("deps.py: finish-job refused/failed: %s\n" % detail)
        json.dump({"state": "not_pushed", "detail": one_line(detail, 200)}, sys.stdout)
        sys.stdout.write("\n")
        return 10

    title = "deps: weekly dependency bump (%s)" % args.repo.split("/", 1)[1]
    body = build_pr_body(args.repo, args.branch, bundle, bundle.get("test_status", "not_run"))
    rc, pr = gh_write("pr.open", args.repo,
                      {"head": args.branch, "base": args.base, "title": title,
                       "body": body, "draft": False}, job_id=args.job_id)
    if rc != 0 or not pr or not pr.get("number"):
        # branch is pushed but the PR did not open: no public graveyard — the
        # branch stays, linked from an attention item; a human (or next week's
        # precheck, once the branch is gone) can retry.
        log_event("attention_raise", "id=deps:%s" % args.repo, "severity=blocked",
                  "next_action_code=deps_pr_open_failed", "repo=%s" % args.repo,
                  "url=https://github.com/%s/tree/%s" % (args.repo, args.branch))
        json.dump({"state": "pushed_no_pr", "branch": args.branch}, sys.stdout)
        sys.stdout.write("\n")
        return 12
    pr_number = int(pr["number"])
    log_event("pr_opened", "repo=%s" % args.repo, "number=%d" % pr_number)

    gh_write("label.add", args.repo, {"number": pr_number, "labels": [L_DEPS, L_WAITING]},
             job_id=args.job_id)

    with open(state_path(args.state_dir, args.repo), "w", encoding="utf-8") as fh:
        json.dump({"week": iso_week(), "pr": pr_number}, fh)

    pr_url = "https://github.com/%s/pull/%d" % (args.repo, pr_number)
    log_event("attention_raise", "id=deps:%s" % args.repo, "severity=review",
              "next_action_code=review_pr", "repo=%s" % args.repo,
              "number=%d" % pr_number, "url=%s" % pr_url)
    json.dump({"state": "ready", "pr": pr_number, "url": pr_url}, sys.stdout)
    sys.stdout.write("\n")
    return 0


# --- compathelper/dependabot mode: unstick (no code change, no push) -------

BOT_HEAD_RE = {
    "dependabot": re.compile(r"^dependabot/"),
    "compathelper": re.compile(r"^compathelper/"),
}


def cmd_unstick(args):
    tok = token()
    pol = repo_policy(args.repo)
    if pol["mode"] not in ("compathelper", "dependabot"):
        die("unstick: %s is not deps:compathelper|dependabot (mode=%s)"
           % (args.repo, pol["mode"]), 2)
    head_re = BOT_HEAD_RE[pol["mode"]]

    nudged = 0
    scanned = 0
    for pr in list_open_prs(args.repo, tok):
        head = pr.get("head") or {}
        ref = head.get("ref") or ""
        if not head_re.match(ref):
            continue
        scanned += 1
        number = int(pr["number"])
        # `mergeable_state` is only reliably populated on the single-PR GET,
        # not the list endpoint (GitHub computes it asynchronously).
        full = get_pr(args.repo, number, tok) or pr
        sha = ((full.get("head") or {}).get("sha")) or head.get("sha") or ""
        stuck_conflict = full.get("mergeable_state") == "dirty"
        stuck_ci = bool(sha) and combined_status_failing(args.repo, sha, tok)
        if not (stuck_conflict or stuck_ci):
            continue

        marker = MARKER % ("pr%d" % number)
        already = any(marker in (c.get("body") or "")
                     for c in list_issue_comments(args.repo, number, tok))
        if already:
            continue

        reason = "a merge conflict" if stuck_conflict else "failing checks"
        body = "\n".join([
            marker,
            "This %s PR from `%s` looks stuck (%s). Flagging for a human look "
            "— the fleet does not modify another tool's dependency PRs, only "
            "%s's own bumps." % (pol["mode"], ref, reason, "this job"),
            "",
            "---",
            "_%s_" % FOOTER,
        ])
        rc, _ = gh_write("comment.create", args.repo, {"number": number, "body": body},
                         job_id=args.job_id)
        if rc != 0:
            continue
        nudged += 1
        log_event("attention_raise", "id=deps:%s:%d" % (args.repo, number),
                  "severity=fyi", "next_action_code=unstick_deps",
                  "repo=%s" % args.repo, "number=%d" % number)

    json.dump({"scanned": scanned, "nudged": nudged}, sys.stdout)
    sys.stdout.write("\n")
    return 0


# --- argparse ----------------------------------------------------------------

def main(argv):
    ap = argparse.ArgumentParser(prog="deps.py")
    sub = ap.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("mode")
    m.add_argument("--repo", required=True)
    m.set_defaults(fn=cmd_mode)

    pc = sub.add_parser("precheck")
    pc.add_argument("--repo", required=True)
    pc.add_argument("--state-dir", required=True)
    pc.set_defaults(fn=cmd_precheck)

    p = sub.add_parser("prepare")
    p.add_argument("--repo", required=True)
    p.add_argument("--base", default="main")
    p.add_argument("--out-actor-task", required=True)
    p.add_argument("--declared-out", required=True)
    p.set_defaults(fn=cmd_prepare)

    c = sub.add_parser("collect")
    c.add_argument("--repo", required=True)
    c.add_argument("--workdir", required=True)
    c.add_argument("--declared", required=True)
    c.add_argument("--out-bundle", required=True)
    c.set_defaults(fn=cmd_collect)

    f = sub.add_parser("finalize")
    f.add_argument("--repo", required=True)
    f.add_argument("--bundle", required=True)
    f.add_argument("--branch", required=True)
    f.add_argument("--base", required=True)
    f.add_argument("--declared", required=True)
    f.add_argument("--state-dir", required=True)
    f.add_argument("--job-id", required=True)
    f.set_defaults(fn=cmd_finalize)

    u = sub.add_parser("unstick")
    u.add_argument("--repo", required=True)
    u.add_argument("--job-id", required=True)
    u.set_defaults(fn=cmd_unstick)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
