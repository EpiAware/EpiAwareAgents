#!/usr/bin/env bash
# scripts/warm-depot.sh — build and refresh the fleet's SHARED Julia depot.
#
# WHY THIS EXISTS
#
# ea-spawn gives every job a fresh container with a fresh workspace, so without a
# shared package cache each job starts from an empty Julia depot. Measured on the
# smallest package in the org (CensoredDistributions.jl, 135 deps): 3m13s of
# download + precompile, per container, every night. The Turing-based packages are
# far worse. That cost is pure waste — it is the same public registry content
# every time.
#
# So the host keeps ONE warm depot and every container mounts it READ-ONLY with a
# small per-job writable depot layered in front (bin/ea-spawn):
#
#     JULIA_DEPOT_PATH=/workspace/.julia:/opt/julia-depot-shared
#
# Julia writes only to the first entry and reads from all of them. Measured on
# the same package: 3m13s -> 52s.
#
# DELIBERATELY NOT A DOCKER VOLUME, NOT AN IMAGE LAYER
#
# A plain host directory: it must outlive image rebuilds, be warmable by the
# host's own Julia without docker, and be inspectable with `du` and `ls`. Baking
# packages into the image instead would rebuild ~GB of layers on every version
# bump and still go cold whenever the resolved dependency set moved.
#
# WHAT SHARING IS AND IS NOT VERSION-SENSITIVE
#
#   * `packages/`, `artifacts/`, `registries/`, `clones/` are version-INDEPENDENT
#     source and artifact content. Sharing these removes the DOWNLOADS for any
#     Julia version.
#   * `compiled/` is keyed by Julia version (`compiled/vX.Y/`). Sharing it removes
#     the PRECOMPILATION, but only for a container running that same X.Y.
#
# So a version mismatch between this depot and containers/Dockerfile.agent's
# JULIA_VERSION degrades rather than breaks: downloads are still reused,
# precompilation is not. `scripts/doctor.sh --check depot` reports the mismatch
# because the difference is minutes per job and is otherwise invisible.
#
# SECURITY POSTURE
#
# This depot holds only public registry content — no secrets, nothing
# job-specific, nothing an untrusted input chose. It is mounted `ro` AND is only
# ever the second depot entry, so a compromised job cannot poison it for the next
# job (two independent reasons, per DESIGN §4.1 "assume every injection
# succeeds"). It is world-READABLE by design, because containers run as uid 1500
# while this script runs as the operator or `epiagent`; it is never
# world-writable. Nothing here is on the model's path: no job invokes this script.
#
# USAGE
#   scripts/warm-depot.sh                 # warm from every fleet repo's mirror
#   scripts/warm-depot.sh --repo NAME     # just one (repo name, no owner)
#   scripts/warm-depot.sh --update        # also refresh the registry first
#   scripts/warm-depot.sh --check         # report state, change nothing
#   scripts/warm-depot.sh --prune         # drop content no fleet repo resolves
#
# Exit: 0 ok; 1 one or more repos failed to resolve; 2 usage/setup error.
set -euo pipefail

HERE="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")" && pwd)"
REPO_ROOT="$(cd -- "$HERE/.." && pwd)"

die() { printf 'warm-depot: %s\n' "$*" >&2; exit 2; }
say() { printf 'warm-depot: %s\n' "$*"; }

: "${EA_ROOT:?EA_ROOT must be set (see deploy/host.env.example)}"
EA_MIRRORS="${EA_MIRRORS:-$EA_ROOT/mirrors}"
EA_JULIA_DEPOT="${EA_JULIA_DEPOT:-$EA_ROOT/cache/julia-depot}"
EA_JULIA_WARM_TIMEOUT_S="${EA_JULIA_WARM_TIMEOUT_S:-3600}"

ONLY_REPO=""
DO_UPDATE=0
DO_CHECK=0
DO_PRUNE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --repo)    ONLY_REPO="${2:-}"; shift 2 || die "--repo needs a value" ;;
    --update)  DO_UPDATE=1; shift ;;
    --check)   DO_CHECK=1; shift ;;
    --prune)   DO_PRUNE=1; shift ;;
    -h|--help) sed -n '2,60p' "$0"; exit 0 ;;
    *)         die "unknown arg: $1" ;;
  esac
done
if [ -n "$ONLY_REPO" ]; then
  case "$ONLY_REPO" in
    *[!A-Za-z0-9._-]*) die "invalid --repo (allowed: A-Za-z0-9._-)" ;;
  esac
fi

command -v julia >/dev/null 2>&1 || die "julia not found on PATH"
JULIA_VER="$(julia --version | awk '{print $NF}')"
JULIA_MINOR="${JULIA_VER%.*}"

# --- report-only ------------------------------------------------------------
if [ "$DO_CHECK" -eq 1 ]; then
  say "depot      : $EA_JULIA_DEPOT"
  if [ -d "$EA_JULIA_DEPOT" ]; then
    say "size       : $(du -sh -- "$EA_JULIA_DEPOT" 2>/dev/null | cut -f1)"
    say "host julia : $JULIA_VER"
    for d in "$EA_JULIA_DEPOT"/compiled/v*; do
      [ -d "$d" ] && say "compiled   : $(basename -- "$d")"
    done
    if find "$EA_JULIA_DEPOT" -maxdepth 0 -perm -o=rx >/dev/null 2>&1; then
      say "uid 1500   : readable (ok)"
    else
      say "uid 1500   : NOT readable — containers will fall back to cold builds"
    fi
  else
    say "state      : absent (nothing warmed yet)"
  fi
  exit 0
fi

# --- which package environments to resolve ----------------------------------
# Source of truth is the fleet list, so the depot warms exactly what the fleet
# actually builds. Mirrors are what 00-sync already maintains; we never clone
# from the network here.
mapfile -t FLEET < <(python3 - "$REPO_ROOT/policy/repos.yaml" <<'PY'
import re, sys
text = open(sys.argv[1]).read()
# Deliberately a narrow scan, not a YAML dependency: this file is ours and flat.
for name in re.findall(r'^\s*-\s*name:\s*EpiAware/(\S+)\s*$', text, re.M):
    print(name)
PY
)
[ "${#FLEET[@]}" -gt 0 ] || die "no repos parsed from policy/repos.yaml"

TARGETS=()
for name in "${FLEET[@]}"; do
  [ -n "$ONLY_REPO" ] && [ "$name" != "$ONLY_REPO" ] && continue
  case "$name" in *.jl) : ;; *) continue ;; esac   # Julia packages only
  TARGETS+=( "$name" )
done
if [ "${#TARGETS[@]}" -eq 0 ]; then
  die "no Julia package targets${ONLY_REPO:+ matching --repo $ONLY_REPO}"
fi

# --- prepare the depot ------------------------------------------------------
mkdir -p -- "$EA_JULIA_DEPOT"
export JULIA_DEPOT_PATH="$EA_JULIA_DEPOT"
# Resolve through the PkgServer only, so warming uses the same path as the
# containers do and never depends on GitHub release assets — the host the v3
# egress proxy blocks unconditionally (policy/egress/README.md).
export JULIA_PKG_SERVER="${JULIA_PKG_SERVER:-https://pkg.julialang.org}"

if [ "$DO_UPDATE" -eq 1 ]; then
  say "refreshing registry"
  julia -e 'using Pkg; Pkg.Registry.update()' || die "registry update failed"
fi

# --- resolve + precompile each package into the shared depot ----------------
# Each package is resolved in a THROWAWAY copy of its mirror checkout: we want
# its dependency closure in the depot, and we must not leave a Manifest.toml
# behind anywhere (the fleet's repos do not track one, and 45-deps owns bumps).
failed=0
warmed=0
SCRATCH="$(mktemp -d)"
cleanup() { rm -rf -- "$SCRATCH"; }
trap cleanup EXIT

for name in "${TARGETS[@]}"; do
  mirror="$EA_MIRRORS/$name.git"
  if [ ! -d "$mirror" ]; then
    say "skip $name (no mirror at \$EA_MIRRORS — run 00-sync first)"
    continue
  fi
  work="$SCRATCH/$name"
  if ! git -c core.hooksPath=/dev/null -c protocol.ext.allow=never \
        clone --quiet --depth 1 "file://$mirror" "$work" 2>/dev/null; then
    say "skip $name (clone from mirror failed)"
    failed=$((failed + 1))
    continue
  fi
  [ -f "$work/Project.toml" ] || { say "skip $name (no Project.toml)"; continue; }

  say "warming $name"
  if timeout --signal=INT --kill-after=60 "${EA_JULIA_WARM_TIMEOUT_S}s" \
      julia --project="$work" -e '
        using Pkg
        Pkg.instantiate()
        Pkg.precompile()
      ' >/dev/null 2>&1; then
    warmed=$((warmed + 1))
  else
    say "FAILED to warm $name (left cold; jobs on it will precompile themselves)"
    failed=$((failed + 1))
  fi
done

# --- prune content nothing resolves any more ---------------------------------
if [ "$DO_PRUNE" -eq 1 ]; then
  say "pruning orphaned depot content"
  julia -e 'using Pkg, Dates; Pkg.gc(; collect_delay=Day(0))' >/dev/null 2>&1 \
    || say "Pkg.gc() failed (non-fatal)"
fi

# --- make it readable by the container uid (1500) ---------------------------
# Julia creates package trees mode 0500/0400 and, depending on the operator's
# umask, parent dirs without group/other execute. uid 1500 inside the container
# then gets EACCES on stat() and the whole benefit silently disappears behind a
# confusing Pkg error. Add read+traverse for everyone; add write for no one.
chmod -R a+rX -- "$EA_JULIA_DEPOT"
find "$EA_JULIA_DEPOT" -type d -exec chmod a+rx {} + 2>/dev/null || true

say "warmed $warmed/${#TARGETS[@]} package(s); julia $JULIA_VER (compiled/v$JULIA_MINOR)"
say "size $(du -sh -- "$EA_JULIA_DEPOT" 2>/dev/null | cut -f1) at $EA_JULIA_DEPOT"
if [ "$failed" -gt 0 ]; then
  say "$failed package(s) did not warm — see above"
  exit 1
fi
exit 0
