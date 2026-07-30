#!/usr/bin/env bash
# doctor.sh — host health probe for the fleet (DESIGN §5.2, §6.5 / PAIN-POINTS
# P18, P22, P26, P28). Run on every 00-sync, at 12:00 with --notify, and by hand
# any time. It reports; it does not fix. Checks:
#   disk           free space vs EA_MIN_FREE_GB
#   docker         daemon reachable + the pinned runner image present
#   depot          shared Julia depot present, readable by uid 1500, and
#                  warmed for the Julia the image pins (else every job runs
#                  cold: 3m13s vs 16s per container for the smallest package)
#   token          broker token-mint SMOKE TEST (ea-token --dry-run, no network)
#   journals       stale events / failed systemd units / suspend hygiene
#   orphans        local agent branches with no obvious owner (full check: sync)
#   tailscale      Funnel MUST be OFF (P26); serve target is a static dir
#   sandbox        nested-userns / bubblewrap support vs EA_SANDBOX_MODE (P28)
#   egress         v3 only (DESIGN §4.4, §9 v3): seccomp profile parses (always
#                  checkable); CA present + proxy reachable/enforcing when
#                  EA_NETWORK names the egress network (HOST-ONLY — needs a
#                  live docker + the real network; see check_egress below)
#
# A blocked-severity finding (low disk, Funnel ON) makes doctor exit nonzero and,
# with --notify, sends an OUT-OF-BAND alert via EA_NOTIFY_CMD (a dashboard cannot
# report its own machine being down — DESIGN §6.4).
#
# Usage:
#   scripts/doctor.sh [--notify] [--check <name>] [--quiet]
#     --notify           push the summary off-host via $EA_NOTIFY_CMD
#     --check <name>     run only one check (disk|docker|depot|token|journals|
#                        orphans|tailscale|sandbox|egress); repeatable
#     --quiet            print only problems + the final summary
set -euo pipefail

PROG=doctor
say()  { [ "$QUIET" -eq 1 ] || printf '%s: %s\n' "$PROG" "$*"; }
warn() { printf '%s: WARN: %s\n' "$PROG" "$*" >&2; }

# --- load host config if not already in the environment ---------------------
# When run standalone (not via the systemd unit) pull in the host-local env so
# EA_ROOT / EA_IMAGE / thresholds are available. Never fatal if absent.
if [ -z "${EA_ROOT:-}" ] && [ -r /etc/epiaware-agent/host.env ]; then
  set -a; . /etc/epiaware-agent/host.env; set +a
fi

EA_ROOT="${EA_ROOT:-/srv/epiaware-agent}"
EA_CODE_ROOT="${EA_CODE_ROOT:-/opt/epiaware-agent}"
EA_MIN_FREE_GB="${EA_MIN_FREE_GB:-10}"
EA_IMAGE="${EA_IMAGE:-}"
EA_SANDBOX_MODE="${EA_SANDBOX_MODE:-degrade}"
EA_MIRRORS="${EA_MIRRORS:-$EA_ROOT/mirrors}"
EA_STATE="${EA_STATE:-$EA_ROOT/state}"
EA_SITE_DIR="${EA_SITE_DIR:-$EA_ROOT/site/public}"
EA_TOKEN_BROKER="${EA_TOKEN_BROKER:-$EA_CODE_ROOT/EpiAwareAgents/bin-host/ea-token}"
EA_SUDO="${EA_SUDO-sudo -n}"
EA_ORG="${EA_ORG:-EpiAware}"
EA_HANDLE="${EA_HANDLE:-epiaware-agent}"
EA_NOTIFY_CMD="${EA_NOTIFY_CMD:-}"
# v3 egress proxy (DESIGN §4.4, §9 v3; deploy/host.env.example, deploy/README.md).
EA_NETWORK="${EA_NETWORK:-bridge}"
EA_SECCOMP="${EA_SECCOMP:-$EA_CODE_ROOT/EpiAwareAgents/containers/seccomp.json}"
EA_EGRESS_CA_DIR="${EA_EGRESS_CA_DIR:-$EA_ROOT/secrets/egress-ca}"
EA_EGRESS_PROXY_NAME="${EA_EGRESS_PROXY_NAME:-epiaware-egress-proxy}"
EA_EGRESS_PROBE_HOST="${EA_EGRESS_PROBE_HOST:-raw.githubusercontent.com}"  # MUST be blocked

# --- args -------------------------------------------------------------------
NOTIFY=0 QUIET=0
CHECKS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --notify) NOTIFY=1; shift ;;
    --quiet)  QUIET=1; shift ;;
    --check)  CHECKS="$CHECKS ${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
    *) warn "unknown arg: $1"; exit 2 ;;
  esac
done
[ -n "$CHECKS" ] || CHECKS="disk docker depot token journals orphans tailscale sandbox egress"

# --- findings accumulation --------------------------------------------------
# Each finding: "<severity>\t<check>\t<message>". Severity: blocked > warn > ok.
FINDINGS_FILE="$(mktemp "${TMPDIR:-/tmp}/ea-doctor.XXXXXX")"
trap 'rm -f "$FINDINGS_FILE"' EXIT
WORST=0   # 0 ok, 1 warn, 2 blocked

record() { # severity check message
  local sev="$1" chk="$2" msg="$3" n=0
  case "$sev" in ok) n=0 ;; warn) n=1 ;; blocked) n=2 ;; esac
  [ "$n" -gt "$WORST" ] && WORST="$n"
  printf '%s\t%s\t%s\n' "$sev" "$chk" "$msg" >> "$FINDINGS_FILE"
  case "$sev" in
    ok)      say "[ok]      $chk: $msg" ;;
    warn)    printf '%s: [warn]    %s: %s\n' "$PROG" "$chk" "$msg" >&2 ;;
    blocked) printf '%s: [BLOCKED] %s: %s\n' "$PROG" "$chk" "$msg" >&2 ;;
  esac
}

want() { case " $CHECKS " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

# --- 1. disk ----------------------------------------------------------------
check_disk() {
  local free_gb
  free_gb="$(df -Pk "$EA_ROOT" 2>/dev/null | awk 'NR==2 {print int($4/1048576)}')"
  if [ -z "$free_gb" ]; then
    record warn disk "cannot read free space on $EA_ROOT"; return
  fi
  if [ "$free_gb" -lt "$EA_MIN_FREE_GB" ]; then
    record blocked disk "only ${free_gb}GiB free (< ${EA_MIN_FREE_GB}GiB) — night will hard-fail"
  else
    record ok disk "${free_gb}GiB free (>= ${EA_MIN_FREE_GB}GiB)"
  fi
}

# --- 2. docker + pinned image -----------------------------------------------
check_docker() {
  if ! command -v docker >/dev/null 2>&1; then
    record blocked docker "docker not on PATH"; return
  fi
  if ! docker info >/dev/null 2>&1; then
    record blocked docker "docker daemon not reachable by $(id -un)"; return
  fi
  record ok docker "daemon reachable"
  if [ -n "$EA_IMAGE" ]; then
    if docker image inspect "$EA_IMAGE" >/dev/null 2>&1; then
      record ok docker "pinned image present: ${EA_IMAGE%%@*}@…"
    else
      record warn docker "pinned EA_IMAGE not pulled/built yet"
    fi
  else
    record warn docker "EA_IMAGE unset in host.env"
  fi
}

# --- 2b. shared Julia depot -------------------------------------------------
# A missing or mis-warmed depot does not break jobs, it just makes every one of
# them pay a full cold precompile — measured at 3m13s for the org's SMALLEST
# package versus 16s warm, per container, every night. That is invisible from the
# outside, which is exactly why it needs a check.
#
# The two failure modes that produce a silently useless depot, both hit here
# during development:
#   * NOT READABLE by uid 1500 (the job uid) -> jobs fall back to cold;
#   * warmed for a DIFFERENT Julia than the image pins, or warmed at a different
#     path, so the version-keyed precompile caches never match.
check_depot() {
  local depot="${EA_JULIA_DEPOT-$EA_ROOT/cache/julia-depot}"
  if [ -z "$depot" ]; then
    record warn depot "depot sharing switched off (EA_JULIA_DEPOT empty) — every job precompiles cold, deliberately"
    return
  fi
  if [ ! -d "$depot" ]; then
    record warn depot "no shared depot at \$EA_JULIA_DEPOT — every job precompiles cold (run scripts/warm-depot.sh)"
    return
  fi
  if [ ! -d "$depot/registries" ]; then
    record warn depot "depot exists but was never warmed (no registries/) — run scripts/warm-depot.sh"
    return
  fi
  if ! find "$depot" -maxdepth 0 -perm -o=rx >/dev/null 2>&1; then
    record blocked depot "depot not readable by uid 1500 — jobs silently run cold (chmod -R a+rX)"
    return
  fi

  local size; size="$(du -sh -- "$depot" 2>/dev/null | cut -f1)"
  # Compare the image's pinned Julia against the depot's compiled/ dirs.
  local image_julia="" want_dir=""
  if [ -n "$EA_IMAGE" ] && command -v docker >/dev/null 2>&1 \
     && docker image inspect "$EA_IMAGE" >/dev/null 2>&1; then
    image_julia="$(docker run --rm "$EA_IMAGE" cat /etc/julia-version 2>/dev/null || true)"
  fi
  if [ -n "$image_julia" ]; then
    want_dir="v${image_julia%.*}"
    if [ -d "$depot/compiled/$want_dir" ]; then
      record ok depot "warmed for julia $image_julia ($want_dir), $size, readable by uid 1500"
    else
      local have; have="$(cd "$depot/compiled" 2>/dev/null && echo v* || echo none)"
      record warn depot "depot has compiled/$have but the image pins julia $image_julia ($want_dir) — no precompile reuse; re-run scripts/warm-depot.sh"
    fi
  else
    record warn depot "depot present ($size) but EA_IMAGE unavailable, so its julia version could not be compared"
  fi
}

# --- 3. token-mint smoke test (no network; validates broker + policy) -------
check_token() {
  if [ ! -x "$EA_TOKEN_BROKER" ]; then
    record warn token "broker not found at $EA_TOKEN_BROKER (deploy not run?)"; return
  fi
  # --dry-run computes the downscoped permission set WITHOUT the App key or a
  # network call: it exercises the sudo grant, arg validation, and the
  # policy/tier intersection. A clean 'triage' dry-run is the v1 smoke test.
  local jid out rc
  jid="doctor-$$-${RANDOM:-0}"
  set +e
  if [ -n "$EA_SUDO" ]; then
    # shellcheck disable=SC2086  # EA_SUDO is trusted host config, split on purpose
    out="$($EA_SUDO "$EA_TOKEN_BROKER" --repo "$EA_ORG/EpiAwareAgents" \
             --job-kind triage --job-id "$jid" --dry-run 2>&1)"
  else
    out="$("$EA_TOKEN_BROKER" --repo "$EA_ORG/EpiAwareAgents" \
             --job-kind triage --job-id "$jid" --dry-run 2>&1)"
  fi
  rc=$?
  set -e
  if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -q '"permissions"'; then
    record ok token "broker dry-run mint OK (sudo grant + policy intersection)"
  else
    record blocked token "broker dry-run FAILED (rc=$rc): $(printf '%s' "$out" | head -1)"
  fi
}

# --- 4. stale journals / failed units / suspend hygiene ---------------------
check_journals() {
  # newest event JSONL under state/events (proxy for "the fleet is emitting")
  local newest age_h
  if [ -d "$EA_STATE/events" ]; then
    newest="$(find "$EA_STATE/events" -type f -name '*.jsonl' -printf '%T@\n' 2>/dev/null \
              | sort -nr | head -1)"
    if [ -n "$newest" ]; then
      age_h=$(( ( $(date +%s) - ${newest%.*} ) / 3600 ))
      if [ "$age_h" -gt 36 ]; then
        record warn journals "newest event is ${age_h}h old (>36h) — fleet may be idle/stuck"
      else
        record ok journals "newest event ${age_h}h old"
      fi
    else
      record warn journals "no event files yet under state/events"
    fi
  else
    record warn journals "state/events dir missing"
  fi
  # failed systemd units in our namespace
  if command -v systemctl >/dev/null 2>&1; then
    local failed
    failed="$(systemctl --no-legend --failed list-units 'epiaware-agent@*' 2>/dev/null | wc -l | tr -d ' ')"
    if [ "${failed:-0}" -gt 0 ]; then
      record warn journals "$failed failed epiaware-agent unit(s) — see: systemctl --failed"
    fi
    # suspend hygiene (P18): a sleeping desktop silently skips a night.
    if systemctl is-enabled suspend.target >/dev/null 2>&1; then
      : # target existence is normal; we only hint at the operational rule.
    fi
    if [ -e /sys/power/state ] && grep -q mem /sys/power/state 2>/dev/null; then
      say "hint: ensure system suspend is disabled during fleet windows (P18)"
    fi
  fi
}

# --- 5. orphan branches (local, best-effort) --------------------------------
# The AUTHORITATIVE no-PR orphan check needs the API and runs in 00-sync
# (DESIGN §5.2). Here we do a cheap local pass: count epiaware-agent/* refs in
# the bare mirrors so a growing pile is visible even between syncs.
check_orphans() {
  if [ ! -d "$EA_MIRRORS" ]; then
    record ok orphans "no mirrors dir yet (nothing to check)"; return
  fi
  local total=0 m n
  for m in "$EA_MIRRORS"/*.git; do
    [ -d "$m" ] || continue
    n="$(git -c core.hooksPath=/dev/null -C "$m" for-each-ref \
           --format='%(refname:short)' 'refs/heads/epiaware-agent/*' 2>/dev/null | wc -l | tr -d ' ')"
    total=$(( total + ${n:-0} ))
  done
  if [ "$total" -gt 20 ]; then
    record warn orphans "$total local agent branches across mirrors — check 00-sync orphan report"
  else
    record ok orphans "$total local agent branch(es) (authoritative no-PR check runs in sync)"
  fi
}

# --- 6. tailscale: Funnel MUST be OFF (P26) ---------------------------------
check_tailscale() {
  if ! command -v tailscale >/dev/null 2>&1; then
    record warn tailscale "tailscale not installed — reports site not served (github.com fallback only)"
    return
  fi
  # Funnel must be OFF. `tailscale funnel status` prints an active config when on;
  # empty / "No serve config" / error-when-off all mean OFF. We treat ANY sign of
  # an active funnel as a security incident (severity=blocked).
  local fstatus
  fstatus="$(tailscale funnel status 2>/dev/null || true)"
  if printf '%s' "$fstatus" | grep -qiE 'https://|funnel on|:443 .*(on|Funnel)'; then
    record blocked tailscale "FUNNEL IS ACTIVE — the private dashboard may be public. Disable: tailscale funnel reset"
  else
    record ok tailscale "Funnel OFF (private serving only)"
  fi
  # serve target should be a static directory, not a dynamic handler/proxy
  local sstatus
  sstatus="$(tailscale serve status 2>/dev/null || true)"
  if printf '%s' "$sstatus" | grep -qiE 'proxy|127.0.0.1:|localhost:'; then
    record warn tailscale "serve appears to proxy a dynamic handler — should be a static dir ($EA_SITE_DIR)"
  fi
}

# --- 7. sandbox nesting probe (P28) -----------------------------------------
# Decide/confirm whether nested unprivileged user namespaces are available, so
# the native Claude Code sandbox can run inside the hardened container. Records
# whether EA_SANDBOX_MODE matches what the kernel supports.
check_sandbox() {
  local userns=unknown
  if [ -e /proc/sys/kernel/unprivileged_userns_clone ]; then
    userns="$(cat /proc/sys/kernel/unprivileged_userns_clone 2>/dev/null || echo unknown)"
  elif [ -e /proc/sys/user/max_user_namespaces ]; then
    local maxns; maxns="$(cat /proc/sys/user/max_user_namespaces 2>/dev/null || echo 0)"
    [ "${maxns:-0}" -gt 0 ] && userns=1 || userns=0
  fi
  local have_bwrap=no
  command -v bwrap >/dev/null 2>&1 && have_bwrap=yes
  case "$EA_SANDBOX_MODE" in
    userns)
      if [ "$userns" = "1" ]; then
        record ok sandbox "userns mode: nested user namespaces available"
      else
        record blocked sandbox "EA_SANDBOX_MODE=userns but kernel forbids nested userns — switch to 'degrade' or enable userns (P28)"
      fi ;;
    degrade)
      record ok sandbox "degrade mode: native sandbox may failIfUnavailable:false; Docker + egress allowlist carry isolation (userns=$userns, bwrap=$have_bwrap)"
      if [ "$userns" = "1" ]; then
        say "hint: kernel supports nested userns — you may set EA_SANDBOX_MODE=userns for defence-in-depth"
      fi ;;
    *)
      record warn sandbox "EA_SANDBOX_MODE='$EA_SANDBOX_MODE' unrecognised (expected userns|degrade)" ;;
  esac
}

# --- 8. v3 egress proxy (DESIGN §4.4, §9 v3; PAIN-POINTS P11/P16) -----------
# (c) seccomp file parses — CHECKABLE ANYWHERE (just needs python3 + the repo
#     checkout; no docker, no host wiring). Runs regardless of EA_NETWORK so a
#     broken profile is caught before anyone flips EA_SECCOMP on.
# (b) CA present + (a) proxy reachable/enforcing — HOST-ONLY: (b) needs the
#     install-time-generated CA on THIS host; (a) needs a live docker daemon
#     and the real epiaware-egress network/proxy container running. Both are
#     skipped (not failed) when EA_NETWORK is still the v1/v2 default
#     ("bridge"), since v3 simply isn't turned on yet.
check_egress() {
  if [ -r "$EA_SECCOMP" ]; then
    if python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$EA_SECCOMP" >/dev/null 2>&1; then
      record ok egress "seccomp profile parses: $EA_SECCOMP"
    else
      record blocked egress "seccomp profile is not valid JSON: $EA_SECCOMP"
    fi
  else
    record warn egress "seccomp profile not found/readable at $EA_SECCOMP (EA_SECCOMP unset in host.env -> v1/v2 default profile is in effect)"
  fi

  if [ "$EA_NETWORK" = "bridge" ]; then
    record ok egress "EA_NETWORK=bridge (v1/v2 posture) — proxy/CA checks skipped, not applicable yet"
    return
  fi

  # --- (b) CA present (HOST-ONLY: generated at install, never in the repo) --
  if [ -r "$EA_EGRESS_CA_DIR/cert.pem" ] && [ -r "$EA_EGRESS_CA_DIR/key.pem" ]; then
    record ok egress "egress proxy CA present: $EA_EGRESS_CA_DIR"
  else
    record blocked egress "egress proxy CA missing/unreadable under $EA_EGRESS_CA_DIR — generate it at install (deploy/README.md 'Generate the private CA') before EA_NETWORK=$EA_NETWORK can work"
  fi

  # --- (a) proxy reachable + enforcing (HOST-ONLY: needs docker + the live
  #     network). Runs a THROWAWAY probe container, on the SAME network, using
  #     the already-required pinned runner image (it already has curl —
  #     containers/Dockerfile.agent), attempting one known-FORBIDDEN host
  #     (must be blocked) and one known-ALLOWED host (must be reachable).
  if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    record warn egress "docker not reachable — cannot probe the live egress proxy from here"
    return
  fi
  if ! docker network inspect "$EA_NETWORK" >/dev/null 2>&1; then
    record blocked egress "EA_NETWORK=$EA_NETWORK set but that docker network does not exist — bring it up per deploy/README.md"
    return
  fi
  if ! docker ps --filter "name=^/${EA_EGRESS_PROXY_NAME}\$" --filter status=running -q 2>/dev/null | grep -q .; then
    record blocked egress "egress proxy container '$EA_EGRESS_PROXY_NAME' is not running on $EA_NETWORK"
    return
  fi
  if [ -z "$EA_IMAGE" ]; then
    record warn egress "EA_IMAGE unset — cannot run the live-enforcement probe (needs curl from the pinned runner image)"
    return
  fi

  local probe_forbidden probe_allowed pfrc parc
  set +e
  probe_forbidden="$(docker run --rm --network "$EA_NETWORK" --user 1500:1500 \
      "$EA_IMAGE" curl -m 8 -sS -o /dev/null -w '%{http_code}' \
      "https://${EA_EGRESS_PROBE_HOST}/" 2>/dev/null)"
  pfrc=$?
  probe_allowed="$(docker run --rm --network "$EA_NETWORK" --user 1500:1500 \
      "$EA_IMAGE" curl -m 8 -sS -o /dev/null -w '%{http_code}' \
      "https://api.github.com/zen" 2>/dev/null)"
  parc=$?
  set -e

  # blocked = curl failed outright (TLS/connect refused by the proxy) OR the
  # proxy answered with its own 403. Either counts as "denied" here.
  if [ "$pfrc" -ne 0 ] || [ "$probe_forbidden" = "403" ]; then
    record ok egress "forbidden host ($EA_EGRESS_PROBE_HOST) is blocked, as required"
  else
    record blocked egress "forbidden host ($EA_EGRESS_PROBE_HOST) was REACHABLE (http $probe_forbidden) through $EA_NETWORK — proxy is not enforcing (redteam M3)"
  fi
  if [ "$parc" -eq 0 ] && [ "$probe_allowed" = "200" ]; then
    record ok egress "allowed host (api.github.com) reachable through the proxy"
  else
    record warn egress "allowed host (api.github.com) not reachable through the proxy (rc=$parc, http=${probe_allowed:-<none>}) — jobs may fail closed"
  fi
}

# --- run selected checks ----------------------------------------------------
want disk      && check_disk      || true
want docker    && check_docker    || true
want depot     && check_depot     || true
want token     && check_token     || true
want journals  && check_journals  || true
want orphans   && check_orphans   || true
want tailscale && check_tailscale || true
want sandbox   && check_sandbox   || true
want egress    && check_egress    || true

# --- summarise --------------------------------------------------------------
# awk (not grep -c) so an empty section yields a clean "0" with no stray newline.
count_sev() { awk -v s="$1" 'index($0, s"\t")==1 {n++} END {print n+0}' "$FINDINGS_FILE"; }
n_blocked="$(count_sev blocked)"
n_warn="$(count_sev warn)"
n_ok="$(count_sev ok)"
SUMMARY="doctor@$(hostname 2>/dev/null || echo host) $(date -u +%FT%TZ): ${n_blocked} blocked, ${n_warn} warn, ${n_ok} ok"
say "$SUMMARY"

# --- out-of-band notify (only when there is something to say, or forced) -----
if [ "$NOTIFY" -eq 1 ] && [ "$WORST" -ge 1 ]; then
  msg="$SUMMARY
$(grep -vE '^ok' "$FINDINGS_FILE" | sed 's/\t/ /g')"
  if [ -n "$EA_NOTIFY_CMD" ]; then
    # EA_NOTIFY_CMD is TRUSTED host config (never GitHub text); word-split on
    # purpose so a command with args works. Message goes on stdin, never argv.
    # shellcheck disable=SC2086
    printf '%s\n' "$msg" | $EA_NOTIFY_CMD \
      || warn "notify command failed (EA_NOTIFY_CMD)"
  else
    warn "no EA_NOTIFY_CMD set — cannot push off-host; problems above are on-host only"
  fi
fi

# blocked findings fail the process so agentctl records job_failed and the
# systemd unit shows failed (which the dead-man's switch / doctor timer surface).
[ "$WORST" -ge 2 ] && exit 1 || exit 0
