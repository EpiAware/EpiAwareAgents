# Serving the reports site — tailnet-only via Tailscale

DESIGN §6.5 / D1 / PAIN-POINTS P26.

The reports site is **private**. Data and the markdown mirror live in the
private `EpiAware/EpiAwareAgentReports` repo (readable by org members on
github.com from anywhere, including a phone). The rendered HTML site is a *skin*
built on the host and served **only on Sam's tailnet** via `tailscale serve`.
There is no public Pages deployment and no site build in CI (DESIGN §2.3).

> The single most dangerous mistake here is enabling **Funnel**, which silently
> republishes the entire private dashboard to the public internet — recreating
> exactly the exfil-sink / recon channel the private-repo decision closed
> (P26). **Funnel is never enabled.** `doctor.sh` checks for it on every run.

---

## The rule: `serve` yes, `funnel` NEVER

| Command | Exposure | Allowed? |
|---|---|---|
| `tailscale serve` | tailnet devices only (Sam's nodes + invited code owners) | **Yes** |
| `tailscale funnel` | the public internet | **NEVER** |

If you ever need to check what is exposed:

```sh
tailscale serve status      # what the tailnet sees
tailscale funnel status     # MUST be empty / "No serve config" — doctor enforces
```

## One-time setup

1. Install Tailscale on the desktop and join Sam's tailnet (`tailscale up`).
2. Restrict the tailnet ACL so this node is reachable **only** by Sam's own
   devices plus any explicitly invited code owners (P26 residual: confirm the
   audience). Everyone else reads the same content as markdown/JSON in the
   private repo on github.com — the site is never the only copy.
3. Serve the **static build directory only** — no dynamic handler, no reverse
   proxy to a live process (a dynamic handler would run report-derived,
   attacker-influenced content as code; the renderer-as-boundary rule in
   DESIGN §6.5 assumes a static skin):

   ```sh
   # ${EA_ROOT} is host-local (see host.env.example); the site build lands under
   # the ephemeral state tree. Serve the built static directory, nothing else.
   tailscale serve --bg --https=443 "${EA_ROOT}/site/public"
   ```

   Use a directory target (static file server), not `--set-path` to a port —
   keep it a plain static mount so there is no dynamic surface.

4. The report job (06:00) writes data + markdown to the private repo, then the
   host runs `site/build.py --validate` and refreshes the files under
   `${EA_ROOT}/site/public`. `tailscale serve` picks up the new files with no
   re-run needed. Same-day `blocked`/`decision` attention raises trigger a
   rate-limited local rebuild (DESIGN §6.2) so the page updates within seconds.

## Availability & the always-on fallback

The tailnet site dies with the desktop — which is *why* the off-host
dead-man's-switch Action and the daily headline email are load-bearing
(DESIGN §6.4). When the desktop is off or a viewer is off-tailnet, the fallback
is always available: browse the private repo on github.com, including the
human-readable mirror at `reports/daily/*.md`. Desktop-off means "less pretty,"
never "blind" (P26).

## The doctor check (DESIGN §6.5, enforced)

`scripts/doctor.sh` runs on every scheduled `doctor`/`sync` pass and:

- runs `tailscale funnel status`; if Funnel is active for this node it raises a
  **`severity=blocked`** attention item and (with `--notify`) sends an
  out-of-band alert — Funnel-on is treated as a security incident, not a warning;
- confirms `tailscale serve` targets a static directory (no dynamic handler);
- confirms the served path is under `${EA_ROOT}` and readable.

Run it manually any time you touch the serve config:

```sh
scripts/doctor.sh --check tailscale --notify
```
