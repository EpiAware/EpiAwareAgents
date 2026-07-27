#!/usr/bin/env bash
# deploy.sh — the compliant one-command harness bump (DESIGN R7 / PAIN-POINTS P2).
#
# The fleet's runtime code lives in a ROOT-OWNED tree the agent cannot write
# (/opt/epiaware-agent/EpiAwareAgents). Self-update is therefore a deliberate,
# root-run, SIGNED, PINNED-TAG operation — never something a job does. This
# script makes the compliant path the EASY path so a busy maintainer never
# routes around it "just this once" (P2 residual). It:
#   1. runs as root, into the root-owned tree;
#   2. fetches tags only, verifies the target tag's GPG/SSH signature;
#   3. checks out the exact tag (detached), leaving the tree root-owned;
#   4. re-asserts ownership/permissions so the agent still cannot write it;
#   5. reminds the operator to rebuild the pinned image + run the mock smoke
#      test BEFORE promoting a new EA_IMAGE (DESIGN §4.3, §7.4).
#
# Usage:
#   sudo scripts/deploy.sh <signed-tag>        # e.g. sudo scripts/deploy.sh v1.2.0
#   sudo scripts/deploy.sh --current           # show the deployed tag/commit
# Env:
#   EA_CODE_ROOT   parent of EpiAwareAgents (default /opt/epiaware-agent)
#   EA_REMOTE      git remote to fetch (default: the tree's 'origin')
#   EA_GPG_HOME    optional GNUPGHOME holding the trusted signing key(s)
set -euo pipefail

say()  { printf 'deploy: %s\n' "$*"; }
die()  { printf 'deploy: ERROR: %s\n' "$*" >&2; exit 1; }

CODE_ROOT="${EA_CODE_ROOT:-/opt/epiaware-agent}"
TREE="$CODE_ROOT/EpiAwareAgents"
AGENT_GID=1500

[ "$(id -u)" -eq 0 ] || die "must run as root (writes the root-owned code tree)"

# --- git wrapper: hooks/ext-protocol disabled, no ambient config ------------
# The tree is our own, but we still run git defensively so a tampered checkout
# can never execute hooks on the host (mirrors the finish-job discipline, §4.5).
git_safe() {
  GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null \
  git -c core.hooksPath=/dev/null -c core.fsmonitor=false \
      -c protocol.ext.allow=never -C "$TREE" "$@"
}

show_current() {
  [ -d "$TREE/.git" ] || die "no checkout at $TREE — run scripts/install.sh then deploy a tag"
  local tag commit
  commit="$(git_safe rev-parse --short HEAD 2>/dev/null || echo unknown)"
  tag="$(git_safe describe --tags --exact-match 2>/dev/null || echo '(not on a tag)')"
  say "deployed: tag=$tag commit=$commit at $TREE"
}

# --- args -------------------------------------------------------------------
[ $# -ge 1 ] || die "usage: sudo scripts/deploy.sh <signed-tag> | --current"
if [ "$1" = "--current" ]; then show_current; exit 0; fi
TAG="$1"
case "$TAG" in
  *[!A-Za-z0-9._/-]*|-*|'') die "refusing unsafe tag name: $TAG" ;;
esac

[ -d "$TREE/.git" ] || die "no git checkout at $TREE — clone it once as root first:
  git clone https://github.com/EpiAware/EpiAwareAgents \"$TREE\"
then re-run this script with a signed tag."

REMOTE="${EA_REMOTE:-origin}"
export GNUPGHOME="${EA_GPG_HOME:-${GNUPGHOME:-/root/.gnupg}}"

# --- 1. fetch tags only (no arbitrary refs), then verify the signature ------
say "fetching tags from $REMOTE ..."
git_safe fetch --tags --force "$REMOTE" >/dev/null 2>&1 \
  || die "git fetch failed for remote $REMOTE"

git_safe rev-parse -q --verify "refs/tags/$TAG" >/dev/null 2>&1 \
  || die "tag not found after fetch: $TAG"

# The tag MUST be signed and MUST verify against a trusted key. `git tag -v`
# exits nonzero on a missing or bad signature — fail closed (R7).
say "verifying signature on tag $TAG ..."
if ! git_safe tag -v "$TAG" >/tmp/ea-deploy-verify.$$ 2>&1; then
  cat /tmp/ea-deploy-verify.$$ >&2 || true
  rm -f /tmp/ea-deploy-verify.$$
  die "signature verification FAILED for $TAG — refusing to deploy.
Import the trusted signing key into $GNUPGHOME (or set EA_GPG_HOME) and retry."
fi
rm -f /tmp/ea-deploy-verify.$$
say "signature OK"

# --- 2. check out the exact tag (detached), clean, leaving no local edits ---
say "checking out $TAG ..."
git_safe checkout -q --force --detach "refs/tags/$TAG"
# Do NOT run submodule or clean hooks; a plain checkout is enough for this repo.
git_safe rev-parse --short HEAD >/dev/null 2>&1 || die "checkout left the tree in a bad state"

# --- 3. re-assert the security boundary (agent must still have NO write) ----
# Ownership root:root; group read/traverse so the agent can execute the code but
# never modify it (DESIGN §2.4, P2).
chown -R root:root "$TREE"
chmod -R u=rwX,go=rX "$TREE"
# Host-only binaries stay executable (they run as root under sudo / as helpers).
[ -d "$TREE/bin-host" ] && chmod -R u=rwx,go=rx "$TREE/bin-host" || true
[ -d "$TREE/bin" ]      && find "$TREE/bin" -type f -exec chmod 0755 {} + || true
[ -d "$TREE/scripts" ]  && find "$TREE/scripts" -name '*.sh' -exec chmod 0755 {} + || true

say "deployed tag $TAG (root-owned, agent-unwritable)"
show_current

# --- 4. reconcile systemd unit symlinks (idempotent) ------------------------
if command -v systemctl >/dev/null 2>&1; then
  for u in epiaware-agent@.service epiaware-agent@.timer; do
    if [ -e "$TREE/deploy/$u" ]; then
      ln -sf "$TREE/deploy/$u" "/etc/systemd/system/$u"
    fi
  done
  systemctl daemon-reload || say "warning: systemctl daemon-reload failed"
  say "systemd units re-linked + reloaded"
fi

# --- 5. the promotion reminder (image + smoke test) -------------------------
cat <<'EOF'
deploy: code is updated. If this bump includes a NEW runner image or CLI pin:
  1. build containers/Dockerfile.agent with the new pinned versions;
  2. run the mock-adapter smoke test against the new image BEFORE promoting it
     (DESIGN §4.3, §7.4) — a CLI JSON/error-format change must not red-fail the
     fleet at 3am;
  3. only then set EA_IMAGE=<new @sha256 digest> in /etc/epiaware-agent/host.env.
deploy: run  scripts/doctor.sh --notify  to confirm health after the bump.
EOF
