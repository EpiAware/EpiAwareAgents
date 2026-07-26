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

The `mentions` job needs two schedules (daytime `/15` + overnight hourly). Give
each its own drop-in file under the same instance's `.timer.d/` directory —
systemd unions multiple `OnCalendar=` lines.

**Build phases:** the v1 rows (sync, triage, mentions, budget, report, doctor)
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
