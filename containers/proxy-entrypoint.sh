#!/usr/bin/env sh
# containers/proxy-entrypoint.sh — launches mitmdump with proxy-addon.py
# inside containers/Dockerfile.proxy (DESIGN §4.4, §9 v3). POSIX sh (the image
# is python:3.12-slim; bash is not installed and is not needed for this).
#
# Modes (EA_PROXY_MODE, deploy/README.md):
#   transparent (default) — no client cooperation needed. Requires HOST-side
#     iptables to redirect intercepted traffic to EA_PROXY_PORT on this
#     container (deploy/README.md "Route traffic to the proxy transparently").
#   regular — explicit HTTP CONNECT proxy, for manual testing / doctor.sh's
#     probe (a throwaway container can set --proxy http://<this>:$EA_PROXY_PORT
#     without any host-side iptables work).
#
# The CA is never generated here and never baked into the image: it is a
# host-generated file pair bind-mounted read-only at
# /etc/epiaware-egress/ca/{cert,key}.pem (deploy/host.env.example
# EA_EGRESS_CA_DIR, deploy/README.md). mitmproxy's --set confdir points at a
# writable copy under $HOME so mitmproxy never needs to write into the
# read-only mount.
set -eu

CA_SRC_DIR="${EA_EGRESS_CA_DIR:-/etc/epiaware-egress/ca}"
CONFDIR="$HOME/.mitmproxy"

die() {
  printf 'proxy-entrypoint: %s\n' "$1" >&2
  exit 2
}

[ -r "$CA_SRC_DIR/cert.pem" ] || die "CA cert not found/readable at $CA_SRC_DIR/cert.pem (generate on the host first, deploy/README.md)"
[ -r "$CA_SRC_DIR/key.pem" ]  || die "CA key not found/readable at $CA_SRC_DIR/key.pem"

# mitmproxy expects its own combined PEM name (cert+key) in confdir.
mkdir -p "$CONFDIR"
cat "$CA_SRC_DIR/cert.pem" "$CA_SRC_DIR/key.pem" > "$CONFDIR/mitmproxy-ca.pem"
cp "$CA_SRC_DIR/cert.pem" "$CONFDIR/mitmproxy-ca-cert.pem"
chmod 0600 "$CONFDIR/mitmproxy-ca.pem" "$CONFDIR/mitmproxy-ca-cert.pem"

[ -d "${EA_EGRESS_ALLOWLIST_DIR:-/etc/epiaware-egress/egress}" ] \
  || die "allowlist dir not found: ${EA_EGRESS_ALLOWLIST_DIR:-/etc/epiaware-egress/egress} (mount policy/egress/ read-only)"

MODE="${EA_PROXY_MODE:-transparent}"
PORT="${EA_PROXY_PORT:-8443}"

case "$MODE" in
  transparent) MODE_ARG="transparent@${PORT}" ;;
  regular)     MODE_ARG="regular@${PORT}" ;;
  *)           die "invalid EA_PROXY_MODE: $MODE (expected transparent|regular)" ;;
esac

# argv array (sh has no arrays, so build with set -- and exec "$@")
set -- mitmdump \
  --mode "$MODE_ARG" \
  --set confdir="$CONFDIR" \
  --set connection_strategy=lazy \
  --set termlog_verbosity=info \
  --set flow_detail=0 \
  -s /opt/epiaware-egress/proxy-addon.py

exec "$@"
