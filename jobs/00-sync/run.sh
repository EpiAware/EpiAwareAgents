#!/usr/bin/env bash
# 00-sync — 21:00, NO LLM: refresh mirrors, reconcile ea:* labels, ACT on
# housekeeping, run doctor, emit health (DESIGN §5.2). A clean "did nothing"
# beats five half-written jobs, so this job fails the night EARLY and loudly on
# low disk rather than letting later jobs start on a full filesystem.
set -euo pipefail

HERE="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")" && pwd)"
# shellcheck source=/dev/null
. "$HERE/../_lib.sh"

# ---------------------------------------------------------------------------
# 0. Housekeeping that must run even if everything else is skipped: prune docker
#    images/build cache and delete crashed-job work dirs older than 24h. These
#    are unconditional (DESIGN §5.2, P18) so the box does not silently fill.
# ---------------------------------------------------------------------------
housekeeping() {
  if command -v docker >/dev/null 2>&1; then
    docker system prune -f >/dev/null 2>&1 \
      || ea_warn "docker prune failed (continuing)"
  fi
  if [ -d "$EA_WORK" ]; then
    # -mmin +1440 == older than 24h; depth 1 so we only remove per-job dirs.
    find "$EA_WORK" -mindepth 1 -maxdepth 1 -mmin +1440 -exec rm -rf -- {} + \
      2>/dev/null || ea_warn "work/ cleanup incomplete"
  fi
  # stale credential copies / env-files left by a killed ea-spawn
  [ -d /run/ea ] && find /run/ea -mindepth 1 -maxdepth 2 -mmin +180 \
      -exec rm -rf -- {} + 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# 1. Disk gate: below the threshold we HARD-FAIL the night early — write a halt
#    marker later jobs may honour, raise a blocked attention item, exit nonzero
#    (agentctl records job_failed). DESIGN §5.2 / P18.
# ---------------------------------------------------------------------------
disk_gate() {
  local min_gb="${EA_MIN_FREE_GB:-10}" free_gb
  # KiB available on the state filesystem -> whole GiB, integer math only.
  free_gb="$(df -Pk "$EA_ROOT" 2>/dev/null | awk 'NR==2 {print int($4/1048576)}')"
  [ -n "$free_gb" ] || { ea_warn "cannot read free disk; skipping gate"; return 0; }
  if [ "$free_gb" -lt "$min_gb" ]; then
    printf 'low-disk: %sGiB free < %sGiB threshold at %s\n' \
      "$free_gb" "$min_gb" "$(date -u +%FT%TZ)" > "$EA_HALT_MARKER"
    ea_log attention_raise "id=host:disk:$EA_ORG" severity=blocked \
      next_action_code=free_disk_space "nights_open=1"
    ea_die "HARD-FAIL: only ${free_gb}GiB free (< ${min_gb}GiB). Night halted." 1
  fi
  # disk is fine again — clear a prior halt and resolve the attention item.
  if [ -f "$EA_HALT_MARKER" ]; then
    rm -f -- "$EA_HALT_MARKER"
    ea_log attention_resolve "id=host:disk:$EA_ORG" reason=disk_recovered
  fi
}

# ---------------------------------------------------------------------------
# 2. Mirror refresh. Bare mirror per fleet repo, fetched with hooks/ext-protocol
#    disabled and the token fed via a credential helper (NEVER in the URL). A
#    contents:read token is minted per repo just for the fetch (DESIGN §3.2).
#    The private reports repo is NOT mirrored here (its tokens are report-scoped
#    only, DESIGN §3.3/ea-token) — the report job talks to it directly.
# ---------------------------------------------------------------------------
GIT_RO=(git -c core.hooksPath=/dev/null -c protocol.ext.allow=never
        -c credential.helper= )
git_base="${EA_GITHUB_BASE:-https://github.com}"

fetch_mirror() {
  local repo="$1" name mirror tok helper
  name="${repo#*/}"
  mirror="$EA_MIRRORS/$name.git"
  tok="$(ea_mint_token "$repo" mirror "$(ea_job_id "fetch-$name")")" \
    || { ea_warn "$repo: token mint failed; skipping fetch"; return 1; }
  # env-reading credential helper: the token is read from EA_GH_TOKEN at git
  # runtime, so it is never on argv and never in the remote URL (DESIGN §3.3.4).
  helper='!f() { printf "username=x-access-token\npassword=%s\n" "$EA_GH_TOKEN"; }; f'
  mkdir -p -- "$EA_MIRRORS"
  if [ -d "$mirror" ]; then
    EA_GH_TOKEN="$tok" "${GIT_RO[@]}" -c "credential.helper=$helper" \
      -C "$mirror" fetch --prune --quiet origin '+refs/*:refs/*' \
      || { ea_warn "$repo: fetch failed"; return 1; }
  else
    EA_GH_TOKEN="$tok" "${GIT_RO[@]}" -c "credential.helper=$helper" \
      clone --mirror --quiet "$git_base/$repo.git" "$mirror" \
      || { ea_warn "$repo: initial mirror clone failed"; return 1; }
  fi
  return 0
}

# ---------------------------------------------------------------------------
# 3. Label reconciliation, ea:* NAMESPACE ONLY (DESIGN §5.2, R15, P21).
#    * ea:* labels: created if absent, RE-COLOURED to the canonical colour.
#    * human-facing labels: created if absent, NEVER re-coloured, per-repo
#      overrides honoured.
#    This is deterministic host code driven by the TRUSTED policy/labels.yaml, so
#    it calls the audited gh_api directly (gh-write mediates MODEL-driven,
#    per-issue mutations; it has no repo-label verb). An issues:write token is
#    required for the labels API, which ea-token's read-only 'mirror'/'sync'
#    ceiling does not include — so the reconcile step borrows the narrowest fixed
#    ceiling that grants issues:write, the 'triage' kind (still single-repo, 1h).
# ---------------------------------------------------------------------------
reconcile_labels() {
  local repo="$1" tok
  tok="$(ea_mint_token "$repo" triage "$(ea_job_id "labels-${repo#*/}")")" \
    || { ea_warn "$repo: label token mint failed"; return 1; }
  local cfg="${EA_LABELS_CONFIG:-$REPO_ROOT/policy/labels.yaml}"
  EA_GH_TOKEN="$tok" REPO="$repo" EA_LABELS_CONFIG="$cfg" python3 - "$cfg" <<'PY'
import json, os, sys
sys.path.insert(0, os.path.join(os.environ["REPO_ROOT"], "bin"))
import lib_mentions as lm
sys.path.insert(0, os.path.join(os.environ["REPO_ROOT"], "lib"))
import importlib.machinery, importlib.util
loader = importlib.machinery.SourceFileLoader(
    "gh_api", os.path.join(os.environ["REPO_ROOT"], "lib", "gh_api"))
spec = importlib.util.spec_from_loader("gh_api", loader)
gh = importlib.util.module_from_spec(spec); loader.exec_module(gh)

repo = os.environ["REPO"]; owner, name = repo.split("/", 1)
tok = os.environ["EA_GH_TOKEN"]

# DESIGN §5.1 baseline used only if policy/labels.yaml is missing/unreadable.
FALLBACK_EA = [
    ("ea:triaged", "5319e7"), ("ea:design-wanted", "1d76db"),
    ("ea:designed", "0e8a16"), ("ea:in-progress", "fbca04"),
    ("ea:waiting-on-human", "d4c5f9"), ("ea:agent-stuck", "e99695"),
    ("ea:needs-human", "b60205"), ("ea:needs-human-review", "c2e0c6"),
    ("ea:attempts:1", "ededed"), ("ea:attempts:2", "d0d0d0"),
    ("ea:attempts:3", "a0a0a0"), ("ea:unstick", "0052cc"),
    ("ea:deps", "cfd3d7"), ("ea:large-change-ok", "fef2c0"),
]

def norm(entries):
    out = []
    for lb in (entries or []):
        if isinstance(lb, dict) and lb.get("name"):
            out.append({"name": str(lb["name"]),
                        "color": str(lb.get("color") or "ededed"),
                        "description": str(lb.get("description") or "")})
    return out

ea_labels, human_labels, skip = [], [], set()
try:
    doc = lm.parse_yaml(open(sys.argv[1], encoding="utf-8").read())
    if not isinstance(doc, dict):
        raise ValueError("labels.yaml is not a mapping")
    ea_labels = norm(doc.get("ea_machine"))
    human_labels = norm(doc.get("human_facing"))
    # per-repo overrides: skip:true (or a map: remap) means "do not create/touch
    # our canonical here" — human-facing only (DESIGN §5.2). TODO(v2): honour
    # map: by reconciling the repo's NATIVE label instead of merely skipping.
    for ov in ((doc.get("overrides") or {}).get(repo) or []):
        if isinstance(ov, dict) and ov.get("name") and (ov.get("skip") or ov.get("map")):
            skip.add(str(ov["name"]).lower())
except Exception as e:
    sys.stderr.write("reconcile_labels: %s (using DESIGN §5.1 fallback)\n" % e)
    ea_labels = [{"name": n, "color": c, "description": ""} for n, c in FALLBACK_EA]

# existing labels (paginate defensively)
existing = {}
for page in range(1, 6):
    st, _, data = gh.request(
        "GET", "/repos/%s/%s/labels?per_page=100&page=%d" % (owner, name, page),
        token=tok)
    if st != 200 or not data:
        break
    for lb in data:
        existing[lb["name"].lower()] = lb
    if len(data) < 100:
        break

def create(lb):
    st, _, _ = gh.request("POST", "/repos/%s/%s/labels" % (owner, name),
                          token=tok, body={"name": lb["name"], "color": lb["color"],
                                           "description": lb["description"]})
    return 200 <= st < 300

applied = 0
# ea:* — create if absent, RE-COLOUR to canonical if drifted (fleet owns these)
for lb in ea_labels:
    cur = existing.get(lb["name"].lower())
    if cur is None:
        if create(lb):
            applied += 1; print("created %s (ea)" % lb["name"], file=sys.stderr)
    elif cur.get("color", "").lower() != lb["color"].lower():
        enc = lb["name"].replace("#", "%23")
        gh.request("PATCH", "/repos/%s/%s/labels/%s" % (owner, name, enc),
                   token=tok, body={"new_name": lb["name"], "color": lb["color"],
                                    "description": lb["description"] or cur.get("description") or ""})
        applied += 1; print("recoloured %s" % lb["name"], file=sys.stderr)

# human-facing — create if absent, NEVER re-colour, honour per-repo skips
for lb in human_labels:
    if lb["name"].lower() in skip:
        continue
    if lb["name"].lower() not in existing:
        if create(lb):
            applied += 1; print("created %s (human)" % lb["name"], file=sys.stderr)

print(applied)
PY
}

# ---------------------------------------------------------------------------
# 4. Orphan-branch detection (DESIGN §5.2, realism 4.4): an epiaware-agent/*
#    branch on the remote with NO associated PR is the fingerprint of a crash
#    between push and label. Report it (fyi attention) for the morning; do not
#    delete anything here (weekly cleanup owns deletion, v2).
# ---------------------------------------------------------------------------
detect_orphan_branches() {
  local repo="$1" tok
  tok="$(ea_mint_token "$repo" mirror "$(ea_job_id "orphan-${repo#*/}")")" \
    || return 0
  EA_GH_TOKEN="$tok" REPO="$repo" python3 - <<'PY' || true
import os, sys
sys.path.insert(0, os.path.join(os.environ["REPO_ROOT"], "lib"))
import importlib.machinery, importlib.util
loader = importlib.machinery.SourceFileLoader(
    "gh_api", os.path.join(os.environ["REPO_ROOT"], "lib", "gh_api"))
spec = importlib.util.spec_from_loader("gh_api", loader)
gh = importlib.util.module_from_spec(spec); loader.exec_module(gh)
repo = os.environ["REPO"]; owner, name = repo.split("/", 1); tok = os.environ["EA_GH_TOKEN"]

# agent branches on the remote
branches = set()
for page in range(1, 6):
    st, _, data = gh.request(
        "GET", "/repos/%s/%s/branches?per_page=100&page=%d" % (owner, name, page),
        token=tok)
    if st != 200 or not data:
        break
    for b in data:
        if b.get("name", "").startswith("epiaware-agent/"):
            branches.add(b["name"])
    if len(data) < 100:
        break
# branches that ARE a PR head (any state)
with_pr = set()
for state in ("open", "closed"):
    for page in range(1, 6):
        st, _, data = gh.request(
            "GET", "/repos/%s/%s/pulls?state=%s&per_page=100&page=%d"
            % (owner, name, state, page), token=tok)
        if st != 200 or not data:
            break
        for pr in data:
            with_pr.add((pr.get("head") or {}).get("ref", ""))
        if len(data) < 100:
            break
orphans = sorted(branches - with_pr)
for ref in orphans:
    sys.stderr.write("orphan branch (no PR): %s/%s\n" % (repo, ref))
print(len(orphans))
PY
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
main() {
  housekeeping
  disk_gate     # may exit nonzero (hard-fail the night early)

  local processed=0 fetch_fail=0
  while IFS=$'\t' read -r repo tier _poll; do
    [ -n "$repo" ] || continue
    fetch_mirror "$repo"          || fetch_fail=$((fetch_fail + 1))
    reconcile_labels "$repo"      || ea_warn "$repo: label reconcile issue"
    detect_orphan_branches "$repo" >/dev/null || true
    processed=$((processed + 1))
  done < <(ea_policy_repos)

  # doctor: disk/docker/token-mint smoke test/stale journals/Funnel check live in
  # scripts/doctor.sh (another subtree). Run it best-effort if installed.
  if [ -x "$REPO_ROOT/scripts/doctor.sh" ]; then
    "$REPO_ROOT/scripts/doctor.sh" || ea_warn "doctor reported problems"
  else
    ea_warn "scripts/doctor.sh not present yet — skipping health probe"
  fi

  ea_warn "sync complete: $processed repo(s), $fetch_fail fetch failure(s)"
  [ "$fetch_fail" -eq 0 ] || exit 1
}

main "$@"
