# `deploy/reports-repo/` — template for the private `EpiAware/EpiAwareAgentReports`

This directory is **not** part of the public `EpiAwareAgents` runtime. It is a
**scaffold**: the files here are copied/pushed into a **separate GitHub repo,
`EpiAware/EpiAwareAgentReports`, which is PRIVATE** (org-members readable),
unlike this repo (`EpiAwareAgents`), which is public (DESIGN §2.3, D1).

The public/private line is deliberate (DESIGN §4.2): *how* the fleet works is
public and auditable; *what it saw and did in detail* — the daily records,
attention items, usage, and cross-package observations — lives in the private
reports repo. Serving it privately (never public Pages, never Tailscale Funnel)
removes the reports channel as both an exfil sink and a recon feed.

## What lives in the real reports repo

```
EpiAware/EpiAwareAgentReports/           # PRIVATE
├── data/
│   ├── schema/{daily,period,attention,observation}.schema.json   # the contract
│   ├── daily/<year>/<date>.json         # produced by jobs/70-report (this repo)
│   ├── attention/{open.json, resolved/<year>.json}
│   ├── observations/<year>.jsonl        # cross-package ledger (DESIGN §5.9)
│   └── control/snooze.json              # vacation toggle
├── reports/daily/<date>.md              # human-readable markdown mirror
├── site/{build.py, templates/, static/, requirements.txt}
└── .github/workflows/deadmans-switch.yml
```

Everything except `reports/…` and `data/daily/<year>/…` live records ships from
this template; the fleet writes the live records at runtime.

## The three things this scaffold guarantees

1. **The schemas are the contract.** `data/schema/*.schema.json` define the daily
   record (DESIGN §6.3), the attention item (§6.2), the observation event (§5.9),
   and the v3 period rollup. `jobs/70-report/aggregate.py` in the public repo
   produces daily records to match; `site/build.py --validate` rejects any record
   that does not. Change a schema here and in the aggregator together.

2. **The renderer is a security boundary** (DESIGN §6.5). Report data still
   summarises attacker-authored issue activity, so `site/build.py`:
   - renders with Jinja2 **autoescape ON** — record text is data, never HTML;
   - **fails the build** if *any* `url` in *any* record is not
     `^https://github.com/EpiAware/…`;
   - validates every record against the schemas before rendering;
   - templates `next_action` from a fixed enum, never agent free text.

3. **The site cannot die silently** (DESIGN §6.4). Because the HTML site is
   served tailnet-only from the desktop, a dead desktop takes the dashboard down
   with it — so the alarm must run **off-host**. `deadmans-switch.yml` is a
   scheduled GitHub Action (runs on GitHub, zero repo secrets) that opens/updates
   a pinned issue **and fails the run** — which emails Sam — whenever the newest
   `data/daily/*.json` is more than 36h old.

## Local build / validate

From inside the (real or copied) reports repo:

```sh
cd site
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python build.py --validate         # schema + URL boundary only
.venv/bin/python build.py --out ../_site      # render the static site
```

The host runs `build.py --validate` then `build.py` after the 06:00 report push,
and `tailscale serve` exposes `../_site` tailnet-only (never Funnel — checked by
`doctor.sh`; see `deploy/tailscale-serve.md` in this repo).

## Pushing the scaffold into the private repo

The reports repo is created and seeded once, by a human, out of band (it is
private and holds no secrets of its own). Copy this directory's contents to the
root of `EpiAware/EpiAwareAgentReports` and push. Thereafter the fleet pushes
only `data/` and `reports/` updates with a `contents:write` token scoped to that
one repo (DESIGN §3.2); `site/` and the workflow are human-maintained.

> Note: `data/daily/2026/2026-07-26.example.json` is a schema-valid **sample** so
> `build.py` renders a demo and `--validate` has something to check. The
> dead-man's switch ignores `*.example.json`. Delete or keep it in the real repo;
> it never counts as a live report.
