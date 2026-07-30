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
# A plain host directory: it must outlive image rebuilds, be inspectable with
# `du` and `ls`, and be prunable without docker's storage layer in the way. Baking
# packages into the image instead would rebuild ~GB of layers on every version
# bump and still go cold whenever the resolved dependency set moved.
#
# WHY THE WARMING RUNS INSIDE THE RUNNER IMAGE
#
# This script warms the depot by running Julia IN A CONTAINER from the same
# EA_IMAGE the jobs use, with the depot bind-mounted read-WRITE at exactly the
# path jobs see it read-only (/opt/julia-depot-shared). Warming with the host's
# own Julia instead looks simpler and measurably does not work:
#
#   * Julia's precompile caches record the ABSOLUTE PATHS of the sources they
#     were built from. A depot warmed at ${EA_ROOT}/cache/julia-depot but mounted
#     at /opt/julia-depot-shared is a different path, so the caches miss.
#     Measured: warming on the host gave 60/141 packages reused; warming in the
#     image at the mount path gives near-complete reuse.
#   * Precompile caches are also keyed by Julia VERSION, so the host's juliaup
#     release and the image's pinned JULIA_VERSION must agree. Running inside the
#     image makes them agree by construction rather than by convention.
#
# What is and is not version-sensitive, for reference: `packages/`, `artifacts/`,
# `registries/` and `clones/` are version-independent source content, so those
# downloads are reused regardless; only `compiled/vX.Y/` is version-keyed.
#
# SECURITY POSTURE
#
# This depot holds only public registry content — no secrets, nothing
# job-specific, nothing an untrusted input chose. It is mounted `ro` AND is only
# ever the second depot entry, so a compromised job cannot poison it for the next
# job (two independent reasons, per DESIGN §4.1 "assume every injection
# succeeds"). It is world-READABLE by design, because jobs run as uid 1500
# while this script runs as the operator or `epiagent`; it is never
# world-writable, and it is owned by the host user rather than the job uid.
# Nothing here is on the model's path: no job invokes this script.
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
EA_JULIA_DEPOT="${EA_JULIA_DEPOT-$EA_ROOT/cache/julia-depot}"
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

# Warming happens INSIDE the runner image, so docker + EA_IMAGE are what we
# need; the host's own Julia is irrelevant and deliberately unused (its version
# and its paths both differ from what jobs will see).
[ -n "$EA_JULIA_DEPOT" ] || die "EA_JULIA_DEPOT is empty — depot sharing is switched off; nothing to warm"
command -v docker >/dev/null 2>&1 || die "docker not found on PATH"
: "${EA_IMAGE:?EA_IMAGE must be set (the pinned runner image; see deploy/host.env.example)}"

# --- report-only ------------------------------------------------------------
if [ "$DO_CHECK" -eq 1 ]; then
  say "depot      : $EA_JULIA_DEPOT"
  if [ -d "$EA_JULIA_DEPOT" ]; then
    say "size       : $(du -sh -- "$EA_JULIA_DEPOT" 2>/dev/null | cut -f1)"
    say "image julia: $(docker run --rm "$EA_IMAGE" cat /etc/julia-version 2>/dev/null || echo '<image unavailable>')"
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

# Warm inside the runner image, at the SAME mount path jobs will see (see "WHY
# THE WARMING RUNS INSIDE THE RUNNER IMAGE" above).
#
# The warm containers run as the HOST user, not as the job uid 1500: the depot is
# a host-owned directory, and a container running as 1500 simply cannot write into
# it (which is what "FAILED to warm" meant on the first attempt here). Jobs only
# ever READ the depot, so host ownership plus world-read is all they need — and it
# is strictly better than making the directory writable by the job uid.
DEPOT_MOUNT=/opt/julia-depot-shared
WARM_USER="$(id -u):$(id -g)"
# Depot-only Julia call (registry refresh, gc): no project involved.
depot_julia() {
  docker run --rm --user "$WARM_USER" \
    --cap-drop ALL --security-opt no-new-privileges \
    --pids-limit 512 --memory 8g --cpus "${EA_WARM_CPUS:-4}" \
    --network "${EA_WARM_NETWORK:-bridge}" --tmpfs /tmp:size=2g \
    -e "JULIA_DEPOT_PATH=$DEPOT_MOUNT" \
    -e "JULIA_PKG_SERVER=${JULIA_PKG_SERVER:-https://pkg.julialang.org}" \
    -e HOME=/tmp \
    -v "$EA_JULIA_DEPOT:$DEPOT_MOUNT:rw" \
    "$EA_IMAGE" julia -e "$1"
}

if [ "$DO_UPDATE" -eq 1 ]; then
  say "refreshing registry (in $EA_IMAGE)"
  depot_julia 'using Pkg; Pkg.Registry.update()' \
    || die "registry update failed"
fi

# --- resolve + precompile each package into the shared depot ----------------
# Each package is resolved from a THROWAWAY copy of its mirror checkout: we want
# its dependency closure in the depot, and we must not leave a Manifest.toml
# behind anywhere (the fleet's repos do not track one, and 45-deps owns bumps).
failed=0
warmed=0
SCRATCH="$(mktemp -d)"
cleanup() { rm -rf -- "$SCRATCH" 2>/dev/null || true; }
trap cleanup EXIT
chmod 0755 -- "$SCRATCH"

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
  # The container needs to WRITE a resolved Manifest into the project dir, so it
  # gets its own writable copy; the checkout itself stays untouched.
  chmod -R a+rwX -- "$work"

  say "warming $name"
  if timeout --signal=INT --kill-after=60 "${EA_JULIA_WARM_TIMEOUT_S}s" \
      docker run --rm --user "$WARM_USER" \
        --cap-drop ALL --security-opt no-new-privileges \
        --pids-limit 512 --memory 8g --cpus "${EA_WARM_CPUS:-4}" \
        --network "${EA_WARM_NETWORK:-bridge}" --tmpfs /tmp:size=2g \
        -e "JULIA_DEPOT_PATH=$DEPOT_MOUNT" \
        -e "JULIA_PKG_SERVER=${JULIA_PKG_SERVER:-https://pkg.julialang.org}" \
        -e HOME=/tmp \
        -v "$EA_JULIA_DEPOT:$DEPOT_MOUNT:rw" \
        -v "$work:/warm-rw:rw" \
        "$EA_IMAGE" julia --project=/warm-rw -e '
          using Pkg
          Pkg.instantiate()
          Pkg.precompile()
        ' >"$SCRATCH/$name.warmlog" 2>&1; then
    warmed=$((warmed + 1))
  else
    say "FAILED to warm $name (left cold; jobs on it will precompile themselves)"
    # Show why. Swallowing this made a uid/permission problem look like a Julia
    # resolution problem, which cost an hour the first time.
    tail -n 5 -- "$SCRATCH/$name.warmlog" 2>/dev/null | sed 's/^/  warm: /' >&2 || true
    failed=$((failed + 1))
  fi
done

# --- prune content nothing resolves any more ---------------------------------
if [ "$DO_PRUNE" -eq 1 ]; then
  say "pruning orphaned depot content"
  depot_julia 'using Pkg, Dates; Pkg.gc(; collect_delay=Day(0))' \
    >/dev/null 2>&1 || say "Pkg.gc() failed (non-fatal)"
fi

# --- make it readable by the container uid (1500) ---------------------------
# The warm containers already run as 1500, so ownership is right; this only
# guarantees the TRAVERSE bits on every directory, since a missing o+x anywhere
# on the path makes the whole depot invisible to a job and the benefit silently
# disappears behind a confusing Pkg error.
chmod -R a+rX -- "$EA_JULIA_DEPOT" 2>/dev/null || true
find "$EA_JULIA_DEPOT" -type d -exec chmod a+rx {} + 2>/dev/null || true

IMAGE_JULIA="$(docker run --rm "$EA_IMAGE" cat /etc/julia-version 2>/dev/null || echo unknown)"
say "warmed $warmed/${#TARGETS[@]} package(s); image julia $IMAGE_JULIA"
say "size $(du -sh -- "$EA_JULIA_DEPOT" 2>/dev/null | cut -f1) at $EA_JULIA_DEPOT"
if [ "$failed" -gt 0 ]; then
  say "$failed package(s) did not warm — see above"
  exit 1
fi
exit 0
