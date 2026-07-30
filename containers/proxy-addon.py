#!/usr/bin/env python3
# containers/proxy-addon.py — the mitmproxy allowlist addon for the v3 egress
# proxy (DESIGN §4.4, §9 v3; PAIN-POINTS P11/P16; redteam M3). Loaded by
# `mitmdump -s proxy-addon.py` inside containers/Dockerfile.proxy.
#
# WHAT THIS ENFORCES (in order, on every request):
#   1. UNCONDITIONAL forbidden-host block. *.github.io,
#      raw.githubusercontent.com, gist.githubusercontent.com and
#      objects.githubusercontent.com are refused no matter what any allowlist
#      file says. These are "user content" hosts: a compromised job can make
#      GitHub itself serve attacker-chosen bytes back from a path anyone can
#      write to (a gist, a Pages site, a raw blob), and a host-only HTTPS
#      CONNECT allowlist that merely permits "github.com-family" traffic cannot
#      see this — it is a path-based exfil/inbound channel that needs a
#      TLS-terminating proxy to even observe (redteam M3). This is the
#      load-bearing v3 control; everything else here is least-privilege on top.
#   2. Host+path allowlist, read from policy/egress/<jobkind>.txt (mounted
#      read-only). See "JOB-KIND SCOPING" below for what "<jobkind>" means in
#      practice today.
#
# Every request is logged (method, host, path, decision, reason) as one JSON
# line to stdout (docker logs) and, best-effort, to a log file — this is the
# "every request logged with full URL; a denial is a hard block + an event
# line" requirement (DESIGN §4.4).
#
# JOB-KIND SCOPING (read before assuming per-job-kind isolation is enforced):
# `ea-spawn` puts every container of every job-kind on the SAME `EA_NETWORK`
# (DESIGN §4.3) — there is exactly one proxy instance for the whole fleet, and
# nothing in this builder's subtree (containers/, deploy/) can hand each
# job-kind its own network or proxy credential without editing `ea-spawn` or
# `harness/bin/run-job`, which are out of scope here. And a credential
# self-reported by the very container the threat model assumes is compromised
# (DESIGN §4.1) is not a control anyway. So: by default this addon enforces
# the UNION of every policy/egress/*.txt file, which still gives real
# protection (unconditional forbidden-host block + a small, fixed, auditable
# host+path set instead of the open internet). If a request carries an
# `X-EA-Job-Kind` header naming a file that exists, THAT file's rules are used
# instead of the union — this is forward-compatible with a future harness
# change that sets the header from a trusted, host-controlled place; it is
# inert today because nothing sends the header yet, and MUST NOT be treated as
# a security boundary until whatever sets it is itself proof against a
# compromised container (see policy/egress/README.md).
#
# WHY MITMPROXY: it is a single, boring, widely-used, actively maintained
# MITM/TLS-terminating proxy with a first-class Python addon API — exactly the
# two things this job needs (terminate TLS to see the path, run a small
# allowlist function per request) — instead of hand-rolling TLS termination
# and HTTP parsing. No exotic dependencies: this file is stdlib + the
# `mitmproxy` package already pinned in containers/Dockerfile.proxy.

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Dict, List, Tuple

from mitmproxy import http

# ---------------------------------------------------------------------------
# Forbidden hosts (DESIGN §4.4 / redteam M3) — NEVER overridable by a file in
# policy/egress/. Suffix entries match the host itself and any subdomain.
# ---------------------------------------------------------------------------
FORBIDDEN_EXACT = {
    "raw.githubusercontent.com",
    "gist.githubusercontent.com",
    "objects.githubusercontent.com",
}
FORBIDDEN_SUFFIXES = (
    ".github.io",
    "github.io",  # the bare apex (rare, but a suffix check alone misses it)
)

# ---------------------------------------------------------------------------
# Julia artifact fetches vs the forbidden-host block (the one real functional
# collision in this policy).
#
# Julia resolves binary artifacts (`*_jll` packages) through the PkgServer, but
# falls back to the ORIGINAL upstream URL when the PkgServer does not have them.
# For JuliaBinaryWrappers that URL is a GitHub release asset, which redirects to
# objects.githubusercontent.com — a host blocked UNCONDITIONALLY above as the
# exfil channel redteam M3 describes.
#
# The block stays. It is the load-bearing v3 control, and path-scoping it is not
# possible: release-asset paths are opaque ids, so "allow only Julia artifacts"
# is not expressible and would reopen the channel wholesale.
#
# Instead the collision is removed upstream and made diagnosable here:
#   * containers/Dockerfile.agent sets JULIA_PKG_SERVER, so resolution prefers
#     the PkgServer (an allowlisted host) rather than upstream URLs;
#   * scripts/depot.sh pre-fetches artifacts ON THE HOST, which has
#     unrestricted egress, so a job normally downloads nothing at all;
#   * and when a fetch does slip through to a blocked host, the denial below is
#     ANNOTATED (never reclassified — the path is attacker-controlled) so the
#     operator is not left staring at a generic network failure.
#
# That last part matters more than it looks: an untagged block here presents to
# the agent as "the network is down" and to the operator as a red job with no
# cause, which is exactly the shape of failure that burns a night. A tagged
# denial names the fix (re-warm the depot).
JULIA_ARTIFACT_HINTS = (
    "/juliabinarywrappers/",
    "_jll.jl/releases/download/",
)


def _looks_like_julia_artifact(path: str) -> bool:
    p = path.lower()
    return any(h in p for h in JULIA_ARTIFACT_HINTS)

ALLOWLIST_DIR = Path(os.environ.get("EA_EGRESS_ALLOWLIST_DIR", "/etc/epiaware-egress/egress"))
LOG_FILE = os.environ.get("EA_EGRESS_LOG_FILE", "/var/log/epiaware-egress/access.jsonl")
JOB_KIND_HEADER = "X-EA-Job-Kind"

# host -> list of path-prefixes (each already normalised to start with "/")
AllowMap = Dict[str, List[str]]


def _is_forbidden(host: str) -> bool:
    host = host.lower().rstrip(".")
    if host in FORBIDDEN_EXACT:
        return True
    return any(host == s.lstrip(".") or host.endswith(s if s.startswith(".") else "." + s)
               for s in FORBIDDEN_SUFFIXES)


def _parse_file(path: Path) -> AllowMap:
    """Parse one policy/egress/<jobkind>.txt into {host: [path-prefix, ...]}."""
    rules: AllowMap = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(f"proxy-addon: cannot read {path}: {exc}\n")
        return rules
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        host = parts[0].strip().lower().rstrip(".")
        prefix = parts[1].strip() if len(parts) > 1 else "/"
        if not prefix.startswith("/"):
            prefix = "/" + prefix
        if not host:
            sys.stderr.write(f"proxy-addon: {path}:{lineno}: empty host, skipping\n")
            continue
        rules.setdefault(host, []).append(prefix)
    return rules


def _merge(*maps: AllowMap) -> AllowMap:
    out: AllowMap = {}
    for m in maps:
        for host, prefixes in m.items():
            out.setdefault(host, [])
            for p in prefixes:
                if p not in out[host]:
                    out[host].append(p)
    return out


class EgressAllowlist:
    """mitmproxy addon: hard-blocks forbidden hosts, else enforces the
    per-job-kind (or union) host+path allowlist loaded from policy/egress/."""

    def __init__(self) -> None:
        self.per_kind: Dict[str, AllowMap] = {}
        self.union: AllowMap = {}
        self._load()

    # -- loading --------------------------------------------------------
    def _load(self) -> None:
        self.per_kind = {}
        if ALLOWLIST_DIR.is_dir():
            for f in sorted(ALLOWLIST_DIR.glob("*.txt")):
                self.per_kind[f.stem] = _parse_file(f)
        else:
            sys.stderr.write(
                f"proxy-addon: allowlist dir not found: {ALLOWLIST_DIR} "
                "(fail-closed: nothing but forbidden-host checks will run)\n"
            )
        self.union = _merge(*self.per_kind.values()) if self.per_kind else {}

    def load(self, loader) -> None:  # mitmproxy addon lifecycle hook
        # no CLI options of our own; env vars are read at import/init time.
        pass

    def running(self) -> None:  # mitmproxy addon lifecycle hook
        self._load()
        sys.stderr.write(
            f"proxy-addon: loaded {len(self.per_kind)} job-kind file(s) from "
            f"{ALLOWLIST_DIR}; union covers {len(self.union)} host(s)\n"
        )

    # -- decision ---------------------------------------------------------
    def _rules_for(self, flow: http.HTTPFlow) -> AllowMap:
        kind = flow.request.headers.get(JOB_KIND_HEADER, "")
        if kind and kind in self.per_kind:
            return self.per_kind[kind]
        return self.union

    def _decide(self, host: str, path: str, rules: AllowMap) -> Tuple[bool, str]:
        if _is_forbidden(host):
            # Same refusal, distinct reason: a Julia artifact that reached a
            # forbidden host means the warm depot is missing content, not that
            # someone is exfiltrating. Naming it turns an inscrutable red job
            # into "run scripts/depot.sh".
            # The path is ATTACKER-CONTROLLED, so this only ever ANNOTATES the
            # reason — it never replaces it. Any request can put
            # "/juliabinarywrappers/" in its path, and a denial that read purely
            # as "re-warm the depot" would let a real exfil attempt relabel
            # itself as routine maintenance in the one field the operator is
            # told to act on. "forbidden-host" stays the leading token so
            # anything grepping or alerting on it still fires.
            if _looks_like_julia_artifact(path):
                return False, ("forbidden-host (path resembles a julia "
                               "artifact; if this job is legitimate, "
                               "re-warm the depot)")
            return False, "forbidden-host"
        prefixes = rules.get(host)
        if prefixes is None:
            return False, "host-not-allowlisted"
        if any(path.startswith(p) for p in prefixes):
            return True, "ok"
        return False, "path-not-allowlisted"

    # -- logging ----------------------------------------------------------
    def _log(self, **fields) -> None:
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        rec.update(fields)
        line = json.dumps(rec, sort_keys=True)
        print(line, flush=True)
        try:
            p = Path(LOG_FILE)
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass  # stdout (docker logs) is the guaranteed sink; the file is a bonus

    def _deny(self, flow: http.HTTPFlow, host: str, path: str, reason: str) -> None:
        self._log(event="egress_denied", host=host, path=path,
                   method=getattr(flow.request, "method", "CONNECT"), reason=reason)
        flow.response = http.Response.make(
            403,
            json.dumps({"error": "egress denied by epiaware-agent proxy",
                        "reason": reason}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )

    # -- mitmproxy hooks ----------------------------------------------------
    def http_connect(self, flow: http.HTTPFlow) -> None:
        """Fast-path block for explicit-proxy CONNECT (regular mode): refuse
        before ever generating a TLS certificate or terminating the handshake
        for a host we already know is forbidden or entirely unlisted. This is
        an optimisation, not the only enforcement point — transparent mode
        (no CONNECT verb) and any host that IS allowed both still go through
        `request()` below, which is where the path check happens."""
        host = flow.request.host
        rules = self._rules_for(flow)
        if _is_forbidden(host):
            self._deny(flow, host, "*", "forbidden-host")
            return
        if host not in rules:
            self._deny(flow, host, "*", "host-not-allowlisted")
            return
        # else: allow the TLS handshake to proceed; request() does the rest.

    def request(self, flow: http.HTTPFlow) -> None:
        if flow.response is not None:
            return  # already answered (e.g. denied at CONNECT)
        host = flow.request.pretty_host
        path = flow.request.path.split("?", 1)[0] or "/"
        rules = self._rules_for(flow)
        allowed, reason = self._decide(host, path, rules)
        if not allowed:
            self._deny(flow, host, flow.request.path, reason)
            return
        self._log(event="egress_allowed", host=host, path=flow.request.path,
                   method=flow.request.method)


addons = [EgressAllowlist()]
