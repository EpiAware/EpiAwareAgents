# `deploy/` — systemd units, schedule map, and tailnet serving

Host-side deployment for the fleet. Everything here is public and generic; the
real, host-specific values (App id, image digest, `EA_ROOT`, and the **jittered
schedule offsets**) live only on the host — see `host.env.example` and the
drop-in note below.

Files:

| File | Purpose |
|---|---|
| `epiaware-agent@.service` | Templated launcher; runs `bin/agentctl %i` as `epiagent`. |
| `epiaware-agent@.timer` | Templated timer; `Persistent=true`, host-local jittered `OnCalendar`. |
| `tailscale-serve.md` | Serve the reports site tailnet-only; the **Funnel-never** rule. |
| `host.env.example` | Placeholder env; the real `host.env` is host-local + gitignored. |

Prerequisites: `scripts/install.sh` has run (creates `epiagent`, the root-owned
`/opt` code tree, `/etc/epiaware-agent`, and `/srv/epiaware-agent` state), the
GitHub App key is in place (`scripts/setup-app.md`), and `/etc/epiaware-agent/
host.env` exists (copied from `host.env.example` and filled in).

---

## 1. Install the units

The templated units live in this repo (root-owned `/opt` tree). Symlink them
into systemd rather than copying, so `scripts/deploy.sh` bumps them with the
rest of the code:

```sh
sudo ln -sf /opt/epiaware-agent/EpiAwareAgents/deploy/epiaware-agent@.service \
            /etc/systemd/system/epiaware-agent@.service
sudo ln -sf /opt/epiaware-agent/EpiAwareAgents/deploy/epiaware-agent@.timer \
            /etc/systemd/system/epiaware-agent@.timer
sudo systemctl daemon-reload
```

## 2. Map the DESIGN §5.11 schedule to timer instances

Each row is one job = one `epiaware-agent@<job>` instance. The **window** is the
Europe/London time from DESIGN §5.11; the **installed** `OnCalendar` is that
window plus a per-host random minute offset (§3 below) and MUST NOT be committed
(DESIGN §4.2 — a public schedule tells an attacker when to time an injection).

| Job (`%i`) | Window (Europe/London) | `OnCalendar` shape | Phase | Notes |
|---|---|---|---|---|
| `mentions` | every 15 min, 07:00–23:00 | `*-*-* 07..23:00/15` | v1 | daytime; breaker green/amber only |
| `mentions` (overnight) | hourly, 00:00–06:00 | `*-*-* 00..06:00` | v1 | discovery; execution may queue to 07:00 |
| `sync` | 21:00 | `*-*-* 21:00` | v1 | no LLM; disk + orphan-branch housekeeping ACTS |
| `triage` | 21:15 | `*-*-* 21:15` | v1 | Haiku |
| `design` | 22:00 | `*-*-* 22:00` | v2 | Opus (Sonnet for easy) |
| `implement` | 23:00 | `*-*-* 23:00` | v2 | Sonnet, review-debt gated |
| `unstick` | 03:00 | `*-*-* 03:00` | v2 | Sonnet |
| `escalate` | 04:30 | `*-*-* 04:30` | v2 | Opus, ≤3 items/night |
| `budget` | 05:45 | `*-*-* 05:45` | v1 | no LLM; BEFORE the report |
| `report` | 06:00 | `*-*-* 06:00` | v1 | scripts + one Haiku call; push + rebuild + email |
| `doctor` | 12:00 | `*-*-* 12:00` | v1 | `--notify` out-of-band |
| `retro` | Mon 06:30 | `Mon *-*-* 06:30` | v2 | Opus, ≤2 pattern-issues/week |
| `report` (weekly) | Mon 07:00 | `Mon *-*-* 07:00` | v2 | weekly rollup |
| `budget` (weekly) | Mon 08:00 | `Mon *-*-* 08:00` | v2 | `--weekly-report` |
| `deps` | weekly | `Mon *-*-* 04:00` | v2 | dep-bump / CompatHelper wrangling |
| `depot` | Sun 02:00 | `Sun *-*-* 02:00` | v1 | no LLM; warms the shared Julia cache — **install this one first** |

Install `depot` **before** any job that builds a package. Without a warm shared
cache every container pays a full cold Julia precompile — measured 3m13s for the
org's smallest package versus 16s warm, per container, every night — so the first
nights are needlessly slow and `implement` may not finish inside its budget at
all. It takes no model call and no GitHub token; run it once by hand first
(`sudo systemctl start epiaware-agent@depot.service`, or `agentctl depot`) and
check `scripts/doctor.sh --check depot` before enabling the rest.

The `mentions` job needs two schedules (daytime `/15` + overnight hourly). Give
each its own drop-in file under the same instance's `.timer.d/` directory —
systemd unions multiple `OnCalendar=` lines.

**Build phases:** the v1 rows (depot, sync, triage, mentions, budget, report, doctor)
are always active. The v2 rows (design, implement, unstick, escalate, deps, retro
at their scheduled times) are now built and wired (DESIGN §9). Enable them by
installing their jittered drop-ins (§3 below) when ready to activate.

## 3. Generate the host-local, jittered drop-ins (NOT committed)

Pick a small per-host offset (e.g. 0–7 min) so this desktop's real times differ
from the public windows and from any other host. Example for the `sync` job:

```sh
job=sync
offset=$(( RANDOM % 8 ))                      # per-host jitter, 0..7 minutes
sudo mkdir -p "/etc/systemd/system/epiaware-agent@${job}.timer.d"
sudo tee "/etc/systemd/system/epiaware-agent@${job}.timer.d/schedule.conf" >/dev/null <<EOF
# HOST-LOCAL — do not commit (DESIGN §4.2). Real jittered schedule.
[Timer]
OnCalendar=*-*-* 21:$(printf '%02d' "$offset"):00 Europe/London
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now "epiaware-agent@${job}.timer"
```

`/etc/systemd/system/**` is outside this repo, so the offsets never enter git.
The committed `epiaware-agent@.timer` carries `Persistent=true` and a small
`RandomizedDelaySec` but **no** `OnCalendar`, so a host with no drop-in fires
nothing (fail-safe).

## 4. Verify

```sh
systemctl list-timers 'epiaware-agent@*'      # next elapse per job
systemctl status epiaware-agent@sync.timer
sudo systemctl start epiaware-agent@doctor.service   # run one job now
journalctl -u epiaware-agent@sync.service --since today
```

`Persistent=true` means a run missed while the box slept fires shortly after
wake — expect a burst of catch-up runs after a laptop lid or a reboot. Ordering
is label-predicated (DESIGN §5.11), so a missed run means "less done tonight,"
never corruption.

## 5. Desktop hygiene (P18)

- Disable system suspend during the fleet windows, or the night is skipped
  (`Persistent=true` catches up, but late). See `doctor.sh` output.
- Enable BIOS "restore on power loss / auto power-on" so a power blip doesn't
  leave the box dark.
- Ensure ≥32 GB RAM (fleet caps at 2 concurrent 8 GB containers in v1).

## 6. v3 egress proxy (optional hardening — DESIGN §4.4, §9 v3)

Everything below is **HOST-ONLY**: it needs a real docker daemon, real
network privileges, and produces a real CA key that must never leave this
box. Nothing here belongs in the repo (CLAUDE.md hard rule 6). The pieces
that ARE checkable off-host — the addon's allow/deny logic
(`containers/proxy-addon.py`) and the seccomp profile's JSON validity
(`containers/seccomp.json`) — are exercised by `scripts/doctor.sh --check
egress`'s first sub-check even without any of this; the rest of that check
is skipped until you do the following.

v1/v2 already narrow egress a lot (Claude Code's native sandbox domain
allowlist, DESIGN §4.4 first bullet). v3 adds a second, host-enforced layer
that does not trust anything running inside the container to police itself —
it TLS-terminates so it can see the **path**, not just the host, which is
what closes the user-content exfil channel (redteam M3, `containers/
proxy-addon.py`'s file header has the full reasoning).

### 6.1 Generate the private CA (once, host-only)

```sh
sudo install -d -m 700 -o root -g root /srv/epiaware-agent/secrets/egress-ca
sudo openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 \
  -days 825 -nodes -keyout /srv/epiaware-agent/secrets/egress-ca/key.pem \
  -out    /srv/epiaware-agent/secrets/egress-ca/cert.pem \
  -subj "/O=epiaware-agent (local only)/CN=epiaware-agent egress proxy CA"
sudo chmod 0600 /srv/epiaware-agent/secrets/egress-ca/key.pem
sudo chmod 0644 /srv/epiaware-agent/secrets/egress-ca/cert.pem
```

This CA signs on-the-fly leaf certs for the handful of allowlisted hosts the
proxy will ever terminate — it is not a general-purpose trust root. The CA
**private key** never leaves the proxy container. But the CA **public
certificate MUST be trusted by every job container** (integration-review M1):
a TLS-*terminating* proxy presents the job container's clients (`curl`, `gh`,
`julia`, `R`, the `claude` CLI) with leaf certs signed by this CA, and those
clients validate against their own bundles — which do not contain it. So
without distributing the public cert, turning on `EA_NETWORK=epiaware-egress`
makes **every** TLS handshake to an *allowed* host fail cert-verification and
every job fail closed — a failure that masquerades as "the network is down."

**Required, before turning v3 on (a step for whoever owns `containers/Dockerfile.agent`
and `bin/ea-spawn`):** mount the CA **public cert only** into each job container
(read-only) and make its clients trust it — install it into the image trust
store (`/usr/local/share/ca-certificates/epiaware-egress-ca.crt` +
`update-ca-certificates`) and/or export `CURL_CA_BUNDLE` / `SSL_CERT_FILE` /
`NODE_EXTRA_CA_CERTS` to point at it. Note the compounding interaction with the
v1 native-sandbox `tlsTerminate` layer (§4.4): two stacked TLS-terminators both
need to trust this CA. Rotate by regenerating, restarting the proxy, and
re-distributing the public cert to the job image.

### 6.2 Bring up the network + proxy container

```sh
# an INTERNAL network: containers on it have NO default route to the
# internet at all — the proxy container is the only way out (§6.3).
docker network create --internal --subnet 172.30.0.0/24 --gateway 172.30.0.1 \
  epiaware-egress

docker run -d --name epiaware-egress-proxy --restart unless-stopped \
  --network epiaware-egress --ip 172.30.0.2 \
  --user 1600:1600 --read-only \
  --tmpfs /home/egress/.mitmproxy:size=8m,mode=700 --tmpfs /tmp:size=64m \
  --cap-drop ALL --cap-add NET_ADMIN --security-opt no-new-privileges \
  -v /srv/epiaware-agent/secrets/egress-ca:/etc/epiaware-egress/ca:ro \
  -v /opt/epiaware-agent/EpiAwareAgents/policy/egress:/etc/epiaware-egress/egress:ro \
  -v /srv/epiaware-agent/logs/egress:/var/log/epiaware-egress:rw \
  epiaware-egress-proxy@sha256:REPLACE_WITH_PINNED_PROXY_IMAGE_DIGEST

# dual-home the proxy onto the normal WAN-reaching bridge too, so it can
# actually reach api.anthropic.com / api.github.com / the registries.
docker network connect bridge epiaware-egress-proxy
```

`--cap-add NET_ADMIN` is granted **only to this one infrastructure
container** (not to job containers — `bin/ea-spawn` is untouched and still
runs every job container with `--cap-drop ALL`, no additions) so it can
enable IP forwarding and NAT its own traffic out through the bridge
interface it was just connected to:

```sh
docker exec epiaware-egress-proxy sh -c \
  'sysctl -w net.ipv4.ip_forward=1' 2>/dev/null || \
  sudo sysctl -w net.ipv4.ip_forward=1   # if the container can't, do it on the host
```

### 6.3 Route job-container traffic to the proxy

**Recommended primary wiring: explicit `HTTPS_PROXY` (integration-review S2).**
Once the CA-trust step (§6.1) is being done anyway, the simplest, most
debuggable wiring is the explicit-proxy mode: run the proxy as
`EA_PROXY_MODE=regular` and set `HTTPS_PROXY=http://172.30.0.2:8443` in the job
containers (via `containers/Dockerfile.agent` / `harness/bin/run-job`). This
removes the transparent-mode complexity entirely — no host `iptables`
PREROUTING/DNAT, no `SO_ORIGINAL_DST`, no NAT surface — and its failure mode is
a clear "proxy refused" rather than a silent "all traffic vanished." Prefer this
once someone owns the small Dockerfile/run-job change.

The transparent (`iptables` DNAT) mode below is the **fallback** for when you
cannot yet touch the runner image / harness; it needs zero changes to
`ea-spawn`, but its DNAT/`SO_ORIGINAL_DST` machinery is harder to reason about
and to probe, so it is not the recommended default.

#### 6.3 (fallback) Transparent routing via iptables

Job containers are never given `HTTP_PROXY`/`HTTPS_PROXY` — `bin/ea-spawn`
and `containers/Dockerfile.agent` are untouched by this build (out of this
subtree) and neither sets one. Instead, `epiaware-egress` being `--internal`
already means job containers cannot reach the internet directly; the
following **host-side** `iptables` rule redirects their outbound TLS traffic
to the proxy container **on the same bridge**, which Docker's internal-network
policy always permits (only cross-network/WAN traffic is blocked):

```sh
# find the bridge iptables uses for the epiaware-egress network
BR=$(docker network inspect epiaware-egress -f '{{.Id}}' | cut -c1-12)
BR="br-$BR"

sudo iptables -t nat -A PREROUTING -i "$BR" -p tcp --dport 443 \
  -j DNAT --to-destination 172.30.0.2:8443
```

The proxy (`EA_PROXY_MODE=transparent`, the image default —
`containers/proxy-entrypoint.sh`) recovers the original destination via
`SO_ORIGINAL_DST` and TLS-terminates using the CA from §6.1. No client inside
a job container needs to know a proxy exists at all.

**If your kernel/Docker version makes the `--internal` + `PREROUTING` combo
awkward**, the fallback is `EA_PROXY_MODE=regular` (an explicit HTTP CONNECT
proxy) plus threading `HTTPS_PROXY=http://172.30.0.2:8443` through
`containers/Dockerfile.agent` and/or `harness/bin/run-job` — both outside
this subtree, so that change belongs to whoever owns those files. Until
then, transparent mode is the only wiring this builder can offer that needs
zero changes to `ea-spawn`, the harness, or the runner image.

### 6.4 Known limitation to weigh before turning it on

**The per-job-kind allowlists are enforced as a UNION today (integration-review
m2).** `containers/proxy-addon.py` loads every `policy/egress/*.txt` and permits
their union, so a `mentions` container — the highest-input-hostility job kind
(DESIGN §2.5) — can currently reach the Julia/R registries even though
`mentions.txt` lists only core hosts. The per-kind split is documentation-grade
until the proxy can key the allowlist to the requesting job (which needs the job
identity to reach the proxy). The load-bearing control — the outright block of
user-content exfil hosts (`*.github.io`, `raw/gist/objects.githubusercontent.com`)
— still holds for every kind. Accept this consciously or narrow it before v3;
it is a real (if bounded) widening of the sink for the one kind the design most
wants tight.

### 6.4b Turn it on

Edit `/etc/epiaware-agent/host.env` (copied from `host.env.example`):

```sh
EA_NETWORK=epiaware-egress
EA_SECCOMP=/opt/epiaware-agent/EpiAwareAgents/containers/seccomp.json
```

`bin/ea-spawn` reads both as-is (defaults `bridge` / empty) — nothing else
changes. Restart the timers so the next job picks up the new env:

```sh
sudo systemctl daemon-reload
```

### 6.5 Verify

```sh
scripts/doctor.sh --check egress
```

checks, in order: the seccomp profile parses (works anywhere); the CA is
present at `EA_EGRESS_CA_DIR`; the `epiaware-egress` docker network and the
`epiaware-egress-proxy` container both exist and are running; and — the live
enforcement test — a throwaway probe container on `epiaware-egress` using the
already-pinned `EA_IMAGE` confirms a known-forbidden host
(`raw.githubusercontent.com` by default) is blocked and a known-allowed host
(`api.github.com`) is reachable. A `[BLOCKED]` result here means v3 is either
mis-wired or not actually enforcing — treat it exactly like any other
blocked doctor finding (fix before relying on it, DESIGN §4.4 "denials are
attention items" applies to the whole channel being open, too).
