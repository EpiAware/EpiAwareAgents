#!/usr/bin/env bash
# install.sh — one-time, idempotent host bootstrap for the EpiAwareAgents fleet.
#
# Creates the security boundary the whole design rests on (DESIGN §2.4, §3.3 /
# PAIN-POINTS P2): a root-owned CODE tree the agent cannot write, a root-owned
# App-key directory, an epiagent-owned EPHEMERAL STATE tree, and exactly ONE
# sudo grant — the token broker, by absolute path, with NO wildcard.
#
# Run as root once per host:  sudo scripts/install.sh
# Safe to re-run: every step checks-then-acts. It NEVER writes a real secret; it
# only creates directories, a user, and a sudoers line, all with safe
# placeholders. The App key and credentials are placed by hand afterwards
# (scripts/setup-app.md).
set -euo pipefail

say()  { printf 'install: %s\n' "$*"; }
die()  { printf 'install: ERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "must run as root (creates a user, /opt tree, sudoers)"

# --- fixed, documented install locations (DESIGN §2.4) ----------------------
# These are the design's canonical paths, not host-specific choices. Everything
# host-specific stays in /etc/epiaware-agent/host.env (gitignored).
AGENT_USER=epiagent
AGENT_UID=1500                       # matches the container --user 1500 (§4.3)
AGENT_GID=1500
CODE_ROOT=/opt/epiaware-agent        # ROOT-OWNED code tree (agent no write)
KEY_DIR=/etc/epiaware-agent          # ROOT-OWNED key + host env
STATE_ROOT=/srv/epiaware-agent       # epiagent-owned EPHEMERAL state
BROKER=/opt/epiaware-agent/EpiAwareAgents/bin-host/ea-token   # the sudo target
SUDOERS_FILE=/etc/sudoers.d/epiaware-agent

# --- 1. the epiagent service user (no login shell, no home clutter) ---------
if getent group "$AGENT_GID" >/dev/null 2>&1 || getent group "$AGENT_USER" >/dev/null 2>&1; then
  say "group $AGENT_USER already exists — leaving it"
else
  groupadd --gid "$AGENT_GID" "$AGENT_USER"
  say "created group $AGENT_USER (gid $AGENT_GID)"
fi

if id "$AGENT_USER" >/dev/null 2>&1; then
  say "user $AGENT_USER already exists — leaving it"
else
  # System user, no password login. HOME lives under the ephemeral state tree.
  useradd --uid "$AGENT_UID" --gid "$AGENT_GID" --system \
          --home-dir "$STATE_ROOT/home" --shell /usr/sbin/nologin \
          --comment "EpiAwareAgents fleet" "$AGENT_USER"
  say "created user $AGENT_USER (uid $AGENT_UID)"
fi

# The agent must be able to talk to the Docker daemon (spawn containers). Prefer
# adding it to the docker group over broad privileges. NOTE: docker-group
# membership is root-equivalent on most hosts — accepted here because the box is
# single-purpose; a rootless-docker or a socket-proxy hardening is a TODO(v2).
if getent group docker >/dev/null 2>&1; then
  if id -nG "$AGENT_USER" | tr ' ' '\n' | grep -qx docker; then
    say "$AGENT_USER already in docker group"
  else
    usermod -aG docker "$AGENT_USER"
    say "added $AGENT_USER to docker group (TODO(v2): socket-proxy / rootless)"
  fi
else
  say "WARNING: no docker group found — install Docker before enabling timers"
fi

# --- 1b. host Python prerequisites ------------------------------------------
# Host-side deterministic code (bin/poll-mentions via bin/lib_mentions.py,
# jobs/70-report/aggregate.py, scripts/budget.sh) reads the policy/*.yaml files
# with PyYAML. It is the parser of record for those files (the stdlib subset
# fallback does not accept their folded block scalars). Ensure it is present.
if python3 -c 'import yaml' 2>/dev/null; then
  say "python3 PyYAML present"
else
  say "WARNING: python3 PyYAML missing — install it (apt: python3-yaml, or"
  say "         pip install pyyaml) before enabling timers; poll-mentions needs it"
fi

# --- 2. root-owned code tree (agent has NO write) ---------------------------
# The checkout itself is placed by scripts/deploy.sh (as root, at a signed
# pinned tag). Here we only create and lock down the parent.
install -d -o root -g root -m 0755 "$CODE_ROOT"
say "code tree $CODE_ROOT (root:root 0755) — populate with scripts/deploy.sh"
if [ ! -d "$CODE_ROOT/EpiAwareAgents" ]; then
  say "  note: $CODE_ROOT/EpiAwareAgents not present yet; run scripts/deploy.sh next"
fi

# --- 3. root-owned key + host-env directory ---------------------------------
install -d -o root -g root -m 0750 "$KEY_DIR"
say "key dir $KEY_DIR (root:root 0750)"
# Placeholder host.env so the units start; the operator fills it in. We never
# overwrite an existing filled-in file.
EXAMPLE_ENV="$CODE_ROOT/EpiAwareAgents/deploy/host.env.example"
if [ ! -e "$KEY_DIR/host.env" ]; then
  if [ -r "$EXAMPLE_ENV" ]; then
    install -o root -g "$AGENT_GID" -m 0640 "$EXAMPLE_ENV" "$KEY_DIR/host.env"
    say "seeded $KEY_DIR/host.env from the template — EDIT IT (App id, EA_IMAGE, ...)"
  else
    say "  note: $EXAMPLE_ENV not found yet; copy it to $KEY_DIR/host.env after deploy.sh"
  fi
else
  say "$KEY_DIR/host.env already present — leaving it"
fi
# The App key is placed by hand (scripts/setup-app.md). We only assert its
# intended mode if it is already there; we NEVER create key material.
if [ -e "$KEY_DIR/app-key.pem" ]; then
  chown root:root "$KEY_DIR/app-key.pem"
  chmod 0400 "$KEY_DIR/app-key.pem"
  say "app-key.pem present — enforced root:root 0400"
else
  say "app-key.pem NOT present — place it per scripts/setup-app.md (root:root 0400)"
fi

# --- 4. epiagent-owned ephemeral state tree (DESIGN §2.4) -------------------
install -d -o "$AGENT_UID" -g "$AGENT_GID" -m 0700 "$STATE_ROOT"
for d in home mirrors work \
         state state/events state/queue state/mentions state/usage \
         state/locks state/journal \
         logs logs/transcripts \
         secrets secrets/anthropic \
         site site/public; do
  install -d -o "$AGENT_UID" -g "$AGENT_GID" -m 0700 "$STATE_ROOT/$d"
done
say "state tree $STATE_ROOT (epiagent:epiagent 0700) with mirrors/ work/ state/ logs/ secrets/ site/"

# --- 5. the ONE sudo grant: the token broker, absolute path, no wildcard -----
# PAIN-POINTS P2 / DESIGN §3.3.1, R14. The classic writable-sudo-target privesc
# is closed because BROKER lives in the root-owned tree the agent cannot write.
# The grant is a single absolute path with NO wildcard and NO argument glob.
#
# Environment discipline (security-critical):
#   * env_reset (the default) scrubs the agent-controlled environment.
#   * We KEEP only variables that CANNOT widen a mint: EA_APP_ID (wrong id just
#     fails the JWT), EA_ROOT/EA_AUDIT_LOG (audit destination), EA_REPORTS_REPO
#     (only narrows the report-scope check).
#   * We DELIBERATELY DO NOT keep EA_CODE_ROOT. The broker reads the repo TIER
#     from $EA_CODE_ROOT/.../policy/repos.yaml; if the agent could set it, it
#     could point at a writable spoofed repos.yaml claiming tier:write and widen
#     the token (privesc). With EA_CODE_ROOT unset the broker fails CLOSED to the
#     'triage' ceiling (contents:read + issues:write) — exactly right for the v1
#     read-mostly fleet.
#     TODO(v2): when write-tier tokens are needed, give the broker a TRUSTED
#     EA_CODE_ROOT from a root-owned broker config it reads itself — never via
#     sudo env_keep (which the agent controls). Do not add EA_CODE_ROOT here.
if [ ! -x "$BROKER" ]; then
  say "  note: broker not present yet at $BROKER (arrives with scripts/deploy.sh)"
fi
umask 077
cat > "$SUDOERS_FILE.tmp" <<EOF
# Managed by scripts/install.sh — EpiAwareAgents token broker (DESIGN §3.3, P2).
# Exactly one command, absolute path, no wildcard. Do not edit by hand.
Defaults!$BROKER secure_path="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
Defaults!$BROKER env_reset
Defaults!$BROKER env_keep += "EA_APP_ID EA_ROOT EA_AUDIT_LOG EA_REPORTS_REPO"
Defaults:$AGENT_USER !requiretty
$AGENT_USER ALL=(root) NOPASSWD: $BROKER
EOF
# Validate BEFORE installing — a broken sudoers file can lock out sudo entirely.
if visudo -cf "$SUDOERS_FILE.tmp" >/dev/null 2>&1; then
  install -o root -g root -m 0440 "$SUDOERS_FILE.tmp" "$SUDOERS_FILE"
  rm -f "$SUDOERS_FILE.tmp"
  say "installed sudoers grant $SUDOERS_FILE (broker only, no wildcard)"
else
  rm -f "$SUDOERS_FILE.tmp"
  die "generated sudoers failed visudo validation — NOT installed"
fi

# --- done -------------------------------------------------------------------
cat <<EOF
install: bootstrap complete. Next steps:
  1. scripts/deploy.sh            # populate $CODE_ROOT/EpiAwareAgents at a
                                  #   signed pinned tag (run as root)
  2. scripts/setup-app.md         # create the GitHub App, place app-key.pem
                                  #   (root:root 0400) at $KEY_DIR/app-key.pem
  3. edit $KEY_DIR/host.env       # App id, EA_IMAGE digest, EA_SANDBOX_MODE
  4. place the dedicated Anthropic 'claude setup-token' credential under
     $STATE_ROOT/secrets/anthropic  (owner $AGENT_USER, DESIGN §3.3.9)
  5. build the runner image (containers/Dockerfile.agent), pin its digest
  6. deploy/README.md             # install units + host-local jittered timers
  7. scripts/doctor.sh --notify   # verify disk/docker/token-mint/Funnel/userns
EOF
