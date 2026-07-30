# EpiAwareAgents — System Design

*Lead-architect final. Supersedes the five specialist drafts and all patch notes. Conflicts resolved inline; every accepted red-team, operational, and product critique is folded into the body rather than appended.*

---

> ## ERRATA — read before trusting any repo or language reference below
>
> This document was written against an inaccurate picture of the EpiAware org and
> has **not** been rewritten (it is the design record; the corrections landed in
> the code and policy instead). Where the body and this box disagree, this box is
> right. Verified against the live org on 2026-07-30.
>
> 1. **The four repos this document names do not exist.** There is no
>    `EpiAware.jl`, `EpiNow2`, `epinowcast`, or `primarycensored` in the org, and
>    no `epiaware-templates` or `epiaware-tooling`. The real fleet is eleven
>    small Julia packages (`CensoredDistributions.jl`,
>    `ComposedDistributions.jl`, `ComposableTuringIDModels.jl`, …) plus docs
>    repos. `policy/repos.yaml` is the authority; `tests/cases/test_repos_policy.py`
>    enforces it.
> 2. **There is no R in the org.** Every reference to R packages, `R CMD check`,
>    CRAN mirrors, roxygen2 or testthat describes work the fleet will never do.
>    The R toolchain, R rules file, CRAN egress hosts and the EpiNow2 release
>    skill have all been removed.
> 3. **No repo has a CODEOWNERS file except `EpiAwareAgents` itself.** So the
>    `authz: codeowners` posture §5.4 assumes is unavailable: mention authority
>    comes from `policy/authorized-users.yaml` alone.
> 4. **§7.2's fixed per-job wall-clock budgets do not survive contact with
>    Julia.** A cold Julia depot costs ~3 minutes for the org's *smallest*
>    package. Environment setup is now budgeted separately from model time — see
>    `policy/caps.yaml` and `scripts/warm-depot.sh`.
> 5. **§4.4's unconditional block on `objects.githubusercontent.com` collides
>    with Julia artifact fetches.** The block stays; the collision is removed by
>    pinning `JULIA_PKG_SERVER` and pre-warming artifacts on the host.
>
> Also unmodelled by this document: every fleet package already runs its own
> `claude.yml` / `claude-code-review.yml` Actions and is template-synced, so the
> fleet is the *third* automated writer in those repos.

---

## 1. Executive summary

EpiAwareAgents is a single public repo (`EpiAware/EpiAwareAgents`) that defines an agent fleet running on a schedule on Sam Abbott's 16-core desktop, doing routine EpiAware-org maintenance under a dedicated GitHub App identity. It is designed to be **operated by one busy academic**, to **fail visibly rather than silently**, and to keep its **security guarantees true even when every prompt injection succeeds**. The load-bearing decisions:

1. **GitHub App, not a bot account.** All actions run as `epiaware-agent[bot]` via per-job, per-repo, 1-hour installation tokens minted by a host-side broker whose key and code both live in a root-owned tree the agent user cannot write. A dormant machine account exists only to prevent mention-name squatting. Seabbs-bot is structurally unreachable from the fleet.
2. **Security lives in the harness, and the two host-side trust points are hardened.** One fresh container per work unit, no host mounts of the credential store, egress control, single-repo short-lived tokens, and server-side rulesets. Critically, the two places the design leaves the container — the **push guard** and the **token broker** — are rebuilt so an injected container cannot escape to the host (see §4.5, §3.3): the push guard treats the workspace as a *bag of bytes*, never as a git repo, and the broker code is root-owned.
3. **GitHub is the database.** Durable job state is labels, marker comments, deterministic branch names, and a private reports repo (`EpiAware/EpiAwareAgentReports`). Host disk holds only ephemeral, reconstructible state. Every external write is guarded by a deterministic existence check.
4. **Three model tiers, config-pinned** (`high`=Opus, `mid`=Sonnet, `low`=Haiku in `policy/models.yaml`). Thresholds and caps are **calibrated from two weeks of shadow-mode measurement, never assumed a priori.** A metered-API limp-home mode is capped and *actually exercised monthly*.
5. **Scripts report, the model narrates, and silence is alarmed off-host.** Deterministic scripts aggregate structured events into a daily JSON record in the **private** reports repo; one small Haiku call writes the human narrative; the rendered site is served **tailnet-only via Tailscale** (never public Pages — the reports channel is not an exfil sink or recon feed); a **GitHub-hosted dead-man's-switch Action** in the reports repo emails Sam if the report goes stale, so the single most likely failure — the desktop quietly stops — cannot go unnoticed.
6. **The pipeline self-throttles to the human, not to a clock.** Implementation dequeues are gated on *outstanding review debt*, not a per-night PR count, so the fleet never manufactures a backlog Sam cannot review.

### 1.1 Rulings on specialist and critique conflicts

| # | Conflict | Ruling |
|---|---|---|
| R1 | Non-authorized mentions: silent ignore vs polite decline | **Tiered (revised from earlier silent-ignore).** True outsiders → silent ignore (oracle/spam defence). Verified org members (`author_association ∈ {OWNER,MEMBER}`, resolved by numeric ID) who are not authorized → **one canned reply, rate-limited to once per user per repo per 30 days**, pointing them at `@Seabbs`. Restores "politely decline" for exactly the people the brief meant, without turning the bot into a privilege-probing oracle for anonymous accounts. |
| R2 | Mention job model tier | **Sonnet** for substantive requests, Haiku for label/comment-only. Injection risk handled by the *tightest tool profile*, not a weaker model. |
| R3 | Design tier | ~~Sonnet default; Opus by exception~~ **Revised by D5: Opus default; Sonnet only for `difficulty:easy` designs.** |
| R4 | Unstick tier | **Sonnet** (git surgery is where Haiku fails). |
| R5 | Mention discovery | **REST `since`-polling with ETags**, real Markdown parsing (§5.4). |
| R6 | Push location | **Host-side, byte-level.** LLM proposes; `bin/finish-job` applies a validated *patch* onto a fresh host clone with git hooks/config disabled (§4.5). All GitHub *mutations* (not just pushes) go through a host-side write mediator (§4.6). |
| R7 | Harness self-update | **Pinned, signed tag; root-owned code tree**; `scripts/deploy.sh` makes the compliant bump a one-command path. |
| R8 | Report stack | **Python/Jinja2; data + site in private `EpiAware/EpiAwareAgentReports`**, JSON schema is the contract; site served tailnet-only via Tailscale (§6.5). |
| R9 | Stuck tracking | **Attention store canonical** + `ea:agent-stuck` label on the item. |
| R10 | Escalation | ~~Deferred to v3, off by default~~ **Revised by D5: ships in v2, nightly** (v1 stays read-mostly with Monday-morning human unsticking). Opus, ≤3 items/night, terminal-state enforced, `severity=review` excluded (§5.10). |
| R11 | Cron placement | **Two windows** (evening 21:00–01:30, early-morning 03:00–06:30), via **systemd timers with `Persistent=true`** (not plain cron), so a sleeping desktop catches up on wake (§5.11). |
| R12 | Branch names | **`epiaware-agent/<job>/<n>[-slug]`**, slug through a strict allowlist transform (§4.10). |
| R13 | Implementation throttle | **Gated on outstanding review debt (≤3 open agent PRs awaiting human review), not a per-night count** (§5.7). Easy-only for the first month. |
| R14 | App key custody & broker location | **Key `/etc/epiaware-agent/app-key.pem` root:root 0400; broker code in a root-owned `/opt/epiaware-agent/` tree the agent cannot write** (fixes the writable-sudo-target privesc). Sudoers targets an absolute path with no wildcard. |
| R15 | Label naming | **`ea:` prefix for machine-state labels**; human-facing labels plain. Only the `ea:*` namespace is auto-reconciled (§5.2). |
| R16 | Attention semantics | **Two contracts:** a "Needs you" queue (human-only `next_action`, severity ≥ review, plus genuinely anomalous security events) and a collapsed "ops log" for routine events. `waiting-on-human` and `agent-stuck` are **separate states**; only `agent-stuck` escalates (§6.2). |

### 1.2 Decisions taken by the org lead during design review (these supersede anything else in this document)

| # | Decision | Effect |
|---|---|---|
| D1 | **Reports are private, not public Pages.** Data + site live in private `EpiAware/EpiAwareAgentReports` (readable by org members on github.com); the HTML site is built on the host and served **tailnet-only** via `tailscale serve` — Funnel never enabled. | §2.3, §6 rewritten accordingly. Removes the public exfil-sink/recon channel entirely; reports may carry richer internal detail. |
| D2 | **Cross-package feedback loop.** All jobs emit cheap structured `observation` events; a weekly Opus **retrospective** clusters them and feeds findings back into shared org tooling/standards repos (issues) and this repo's own conventions (human-reviewed PRs). | New job `55-retro`, §5.9. |
| D3 | **Ground every mechanism in current official Anthropic/Claude Code docs.** A dated snapshot lives at `docs/reference/claude-code-recommendations.md`; notable consequences: Claude Code's **native OS-level sandbox** (network domain allowlist + credential masking) is enabled inside containers from v1 (§4.4), **hooks** provide an extra deterministic guardrail layer (§8), and the docs' explicit "API keys, not subscription auth, for automation" position is cited in the budget honesty section (§7.3). |
| D4 | **Auth posture: subscription (Max) it is.** The org lead ratified running on Max-plan auth with the documented-path caveat understood (P17): the fleet uses the Max credential, keeps volume plausibly-one-developer's, and retains the capped metered fallback + monthly fallback exercise + pre-written posture-switch trigger. | §7.3–7.4 stand as written; §12 Q8 resolved. |
| D5 | **Nightly high-power restored.** £200 Max 20x is judged sufficient for Opus nightly. The design pass runs **Opus by default** (Sonnet only for `difficulty:easy`), and the **escalation agent moves from v3-off-by-default to v2, nightly**, with its caps and terminal-state enforcement intact. Shadow-mode calibration still sets the exact caps. | R3, R10 revised; §5.5, §5.10, §7 updated. |
| D6 | **Coexists with the operator's personal Claude Code on the same box.** The desktop already runs Sam's interactive Claude Code. Docker isolates the filesystem cleanly; the account does not isolate itself, so the fleet uses a **dedicated `claude setup-token` OAuth credential** (still subscription auth), never the interactive login's token — no refresh-rotation collision. Also forces an install-time ruling on running bubblewrap inside the hardened container. | §3.3.9, §4.3 nesting note, P28. |

---

## 2. System overview and directory layout

### 2.1 Data flow

```
                    ┌──────────────────────────── GitHub (EpiAware org) ───────────────────────────┐
                    │  issues/PRs/comments      labels & markers      private reports repo (data)    │
                    │  dead-man's-switch Action (reports repo) ── emails Sam if report stale         │
                    └──────▲──────────┬─────────────────▲──────────────────────▲───────────────────┘
                           │          │ poll (REST,ETag)│ mutations (mediated)  │ push data JSON
                    ┌──────┴──────────▼─────────────────┴──────────────────────┴───────────────────┐
 systemd (epiagent)→│ bin/agentctl → deterministic selectors → bin/ea-spawn                          │
   Persistent=true  │        │                                            │                          │
                    │  /opt/epiaware-agent (root-owned code)      one container per work unit         │
                    │   └ bin/ea-token (broker, sudo)             fresh clone from local mirror       │
                    │  /etc/epiaware-agent/app-key.pem            NO host-cred mount; creds copied in  │
                    │  bin/gh-write (mutation mediator) ← proposals ← harness/run (tier+role from env) │
                    │  bin/finish-job (byte-level push guard)                                          │
                    │  bin/log-event → state/events/*.jsonl → 70-report → reports repo + email       │
                    │  site build (host) → static HTML → tailscale serve (tailnet-only, no Funnel)   │
                    └────────────────────────────────────────────────────────────────────────────────┘
```

Two-stage untrusted-input pattern **for mentions only** (see §2.5 on why not everywhere): a **reader** role (read-only tools, no write credential) emits a schema-validated task record whose actionable fields are **enums, IDs, and path-allowlist entries only**; a separate **actor** works from that record. Free text may become *output*, never *instruction*.

### 2.2 Repository layout (`main`, public)

```
EpiAware/EpiAwareAgents/
├── README.md
├── CLAUDE.md                      # agent constitution: org conventions, hard rules, no-debate rule
├── CONTRIBUTING.md                # "Working with @epiaware-agent": exact mention string, latency, reactions
├── CODEOWNERS                     # governs this repo; adding a maintainer is a one-line PR
├── bin/
│   ├── agentctl                   # single entrypoint; the scheduler calls only this
│   ├── ea-lock                    # flock wrapper (job + repo granularity)
│   ├── ea-spawn                   # one container per work unit; passes token via --env-file (0600)
│   ├── log-event                  # append one JSONL event (only sanctioned reporter)
│   ├── poll-mentions              # deterministic discovery + authz (§5.4)
│   └── redact-outbound            # secret-pattern + high-entropy filter on every outbound body
├── bin-host/                      # host-only; INSTALLED into /opt (root-owned), never run in-container
│   ├── ea-token                   # broker client: 1h downscoped installation token
│   ├── gh-write                   # deterministic GitHub mutation mediator (verb allowlist + caps)
│   └── finish-job                 # byte-level pre-push guard + push (§4.5)
├── lib/
│   ├── envelope.sh                # untrusted-content wrapping, delimiter entity-escaped
│   └── gh_api                     # shared read wrapper: Retry-After, mutation serialisation
├── harness/
│   ├── INTERFACE.md               # the adapter contract (§8)
│   ├── run                        # dispatcher on $EA_HARNESS
│   └── adapters/{claude-code,mock}
├── jobs/                          # number = pipeline order
│   ├── 00-sync/     run.sh
│   ├── 10-triage/   run.sh  prompt.md  schema.json
│   ├── 20-design/   run.sh  prompt.md  schema.json
│   ├── 30-mentions/ run.sh  reader-prompt.md  actor-prompt.md  schema.json
│   ├── 40-unstick/  run.sh  prompt.md
│   ├── 45-deps/     run.sh                                # weekly dep-bump / CompatHelper wrangling
│   ├── 50-implement/run.sh  implement-prompt.md  review-prompt.md
│   ├── 55-retro/    run.sh  prompt.md  schema.json        # weekly cross-package retrospective (v2)
│   ├── 60-escalate/ run.sh  prompt.md                     # v3, off by default
│   └── 70-report/   run.sh  aggregate.py
├── policy/
│   ├── repos.yaml                 # fleet repos, tiers, maintainers block
│   ├── models.yaml                # tier → model id (ONLY place model ids appear)
│   ├── labels.yaml                # canonical ea:* labels + per-repo human-label overrides
│   ├── budget.yaml                # per-job caps, breaker thresholds (set from shadow data)
│   ├── caps.yaml                  # per-night/per-job/per-verb write caps (§4.6)
│   ├── prices.yaml               # API-equivalent price table for accounting
│   ├── authorized-users.yaml      # numeric user IDs (not handles); always includes seabbs
│   └── egress/<jobkind>.txt       # per-job-kind proxy allowlists (v3)
├── containers/
│   ├── Dockerfile.agent           # Julia+R toolchain, PINNED claude CLI version; no secrets baked
│   ├── Dockerfile.proxy           # egress-filtering proxy (v3)
│   └── seccomp.json               # custom profile (v3; v1 uses default)
├── .claude/                       # per-role profiles; layout per current official docs (D3)
│   ├── settings.json              # tool profiles per role + native sandbox config (§4.4) + PreToolUse hooks (§8)
│   ├── rules/                     # path-scoped org conventions (julia style, R style, docs style)
│   ├── agents/                    # role subagents with pinned model tier (reader/actor/reviewer)
│   └── skills/                    # julia-pkg-conventions, epinow2-release, …
├── docs/reference/                # dated snapshots of official Anthropic/Claude Code guidance (D3)
├── deploy/
│   ├── epiaware-agent@.service  epiaware-agent@.timer   # systemd units, Persistent=true
│   ├── tailscale-serve.md         # serve setup + "Funnel never" check in doctor.sh (§6.5)
│   └── host.env.example
├── scripts/{install.sh, deploy.sh, doctor.sh, handover.md, setup-app.md}
└── tests/                         # bats tests against the mock adapter (v2+); v1 tests selectors/guards
```

Pre-commit `gitleaks` + push protection on this repo. `main` requires code-owner review (CODEOWNERS, not a named person). The agent may open PRs against its own harness but can never merge them.

### 2.3 Reports repo (private `EpiAware/EpiAwareAgentReports`) — decision D1

Private, org-members readable. GitHub is the durable store (survives desktop rebuilds; browsable as markdown/JSON on github.com from anywhere, including a phone); the HTML site is a host-built skin served only on the tailnet.

```
EpiAware/EpiAwareAgentReports/           # PRIVATE
├── data/
│   ├── schema/{daily,period,attention,observation}.schema.json
│   ├── daily/2026/2026-07-26.json
│   ├── weekly/2026/2026-W30.json   monthly/  (rollups: v3 only)
│   ├── attention/{open.json, resolved/2026.json}
│   ├── observations/2026.jsonl      # cross-package observation ledger (§5.9)
│   └── control/snooze.json          # vacation toggle; freezes nights_open accrual (§6.2)
├── reports/daily/2026-07-26.md      # human-readable mirror, so github.com is a full fallback reader
├── site/{build.py, templates/*.html.j2, static/style.css, requirements.txt}
└── .github/workflows/deadmans-switch.yml   # scheduled, zero secrets, checks its own checkout (§6.4)
```

There is **no** Pages workflow and no site build in CI: after the 06:00 report push, the host runs `site/build.py --validate` and `tailscale serve` exposes the static output tailnet-only (§6.5). The audit mirror (§4.9) may live in this repo under `audit/` instead of a separate `agent-audit` repo — one private repo, not two, for a solo maintainer (final call in §12).

### 2.4 Host layout

```
/opt/epiaware-agent/               # ROOT-OWNED, mode 755, agent has NO write. Runtime code lives here.
├── EpiAwareAgents/                # checkout, at signed pinned tag; bin-host/ used by broker & guard
└── (bumped only by scripts/deploy.sh as root)
/etc/epiaware-agent/app-key.pem    # root:root 0400 — the only long-lived GitHub secret
/srv/epiaware-agent/               # owner: epiagent (uid 1500), mode 700 — EPHEMERAL STATE ONLY
├── mirrors/                       # bare mirrors: EpiNow2.git, EpiAware.jl.git, …
├── work/                          # per-job clones, wiped unconditionally after 24h
├── state/{events,queue,mentions,usage,budget.json,locks,journal}/
├── logs/{audit-YYYY-MM.jsonl, transcripts/<job-id>/}   # 90-day retention, host-only
├── secrets/anthropic/            # Max credential store; copied (not mounted) into containers (§3.3)
└── home/                          # epiagent $HOME
```

The **code/state split is a security boundary** (§3.3, redteam C2): the agent user owns only ephemeral state; it can never rewrite the broker, the push guard, or the pinned checkout.

### 2.5 Why two-stage is mentions-only

The reader/actor split doubles sessions and schemas per job. Its value is proportional to input hostility. Triage reads public issue text but its worst outcome is a wrong label on a public issue — cheap, visible, reversible. Mentions carry an *authority claim* plus attacker-adjacent free text, so they get the full split. Everywhere else, envelope + tool-profile + token-scoping is the control (defence-in-depth without the indirection tax an over-stretched solo maintainer must debug through).

---

## 3. Identity and permissions

### 3.1 GitHub App `epiaware-agent`

Org-owned App; **no PAT-based machine account runs anything.** Rationale: 1-hour installation tokens down-scopable per mint to a single repo and minimal permissions; unspoofable `[bot]` attribution; installation rate limit separate from any human; one-click revocation.

- **Webhook disabled.** The desktop polls; no inbound network surface.
- Installed on **"Only select repositories"** — the explicit fleet list mirrored in `policy/repos.yaml`.
- **Anti-squat:** register a dormant `epiaware-agent` user account (strong password + 2FA in Sam's personal manager, never on the desktop, no PATs). Authorization keys off comment author identity, so a squatter cannot trigger jobs; the account only stops handle theft.

**App permissions (repository):** Contents R/W, Pull requests R/W, Issues R/W, Checks R, Actions R, Metadata R. **Org:** Members R. **Explicitly absent:** Workflows write (GitHub then blocks any commit touching `.github/workflows/**` at the API level), Administration, Secrets, Environments, Pages admin.

**Commit identity:** `epiaware-agent[bot]` / `<BOT_USER_ID>+epiaware-agent[bot]@users.noreply.github.com`.

### 3.2 Per-repo, per-job token downscoping

The broker mints the **intersection** of the repo tier and the job ceiling:

| Job kind | Token permissions | Scope |
|---|---|---|
| triage / design | `issues:write, contents:read` | one repo |
| mentions (actor) | per task type, max `contents:write, pull_requests:write, issues:write` | one repo |
| implement / unstick / deps | `contents:write, pull_requests:write, issues:write, checks:read, actions:read` | one repo |
| report publish | `contents:write` | EpiAwareAgentReports only |
| retro (weekly) | `issues:write, contents:read` per issue filed (via `gh-write`) | one target repo per mint |
| mirror fetch / reader role | `contents:read` or none | one repo |

### 3.3 Credential separation on one machine (redteam C2, C3; realism 1.4)

1. **Broker code is root-owned.** `bin-host/ea-token` is installed to `/opt/epiaware-agent/…` (root:root, agent-unwritable). Sudoers grants `epiagent` exactly one absolute-path command, **no wildcard**, `secure_path` set. The broker builds a 10-min App JWT, mints the downscoped token to stdout (never a logfile), logs the mint (repo, perms, job-id), and refuses any repo not matching `^EpiAware/`. Because the agent cannot rewrite the broker, the classic writable-sudo-target privesc is closed.
2. **App key** at `/etc/epiaware-agent/app-key.pem`, root:root 0400 — readable only by the broker under sudo.
3. **No Seabbs-bot code path exists.** Its `gh` auth lives in Sam's login account (mode-700 home); `epiagent` cannot read it. Anything the App cannot do becomes an attention item.
4. **Tokens never hit process args.** `ea-spawn` passes `GH_TOKEN` via a `--env-file` (mode 600, deleted after container start), never `-e GH_TOKEN=<value>` (redteam m2). Never in a remote URL. `GH_CONFIG_DIR`/`GIT_CONFIG_GLOBAL` point inside the workspace with an env-echo credential helper.
5. **Anthropic Max credential is copied, not mounted (redteam C3, realism 1.4 — the concrete auth-refresh bug).** The mounted-read-only store both (a) breaks OAuth token refresh, since Claude Code must *write* its store, and (b) exposes a reusable long-lived secret to every injectable container. Instead: at spawn, the host **copies** the credential into the container's writable tmpfs under a host-side lock, and on clean exit **syncs the refreshed token back** (last-writer-wins guarded by the lock; concurrency is capped at 2 so races are rare and idempotent). The container never sees the host store path. Residual: an injected actor can still read the *copied* credential for its lifetime — so the covert-channel controls below matter.
6. **Shrinking the exfil channel (redteam C3).** Regex/entropy redaction cannot bound a determined encoder, so it is a tripwire, not a wall. The real bounds: implement diffs must **match the design's declared file set** (`finish-job` rejects out-of-set paths); default diff size cap is **400 changed lines** (not 3,000) unless a human sets `ea:large-change-ok`; base64/high-entropy blobs in a diff raise an attention item and block the push; egress is host-restricted (§4.4) so a hijacked agent can at most *spend* the credential at `api.anthropic.com`. When the egress proxy lands (v3) it TLS-terminates and injects the Anthropic credential itself, removing it from the container entirely.
7. **Rotation** is monthly and **calendared with a push reminder**; "auth failed" is a top-severity attention item *and* an out-of-band push (realism 1.4), because auth expiry is the likeliest cause of a silent multi-day stall.
8. **Tripwire:** a scheduled workflow in private `EpiAware/agent-audit` alerts if anything authored by `Seabbs-bot` appears during agent windows.
9. **Coexistence with the operator's own interactive Claude Code on the same box (D6).** The desktop already runs Sam's personal Claude Code. Docker isolates the *filesystem*: the fleet's containers get their own `$HOME`/`~/.claude` and the container contract mounts no host home or personal config (§4.3), so the two never read or clobber each other's stores. Docker does **not** isolate the *Anthropic account*, and that is the real collision: if the fleet copied Sam's **interactive-login** OAuth token, the personal CLI and the fleet would each refresh the same token, rotate each other's refresh token, and both eventually fail closed — P5 escalated onto the machine Sam actually works on. **Resolution: the fleet authenticates with a dedicated long-lived OAuth token minted by `claude setup-token`** (docs snapshot §5; ~1-year, subscription-plan token, so D4/subscription-auth still holds), stored in the fleet user's own credential path and never shared with the interactive login. Both still draw on the same Max weekly pool (the accepted shared-quota cost, P8), but there is **no shared mutable credential**, so no refresh-rotation collision. The copy-in/sync-back mechanism in item 5 then guards only *fleet-internal* concurrency, as intended. Clean-but-paid alternative, if P8's shared pool proves too tight or the gray zone (P17) wants full separation: a distinct Anthropic seat for the fleet, isolating the rate pool too — mirroring the GitHub-identity separation at the model layer.

### 3.4 Branch and merge policy (server-side)

- Namespace `epiaware-agent/<job>/<n>[-slug]`; org ruleset restricts the App's pushes to `epiaware-agent/**`.
- Org ruleset on all fleet default branches: PR required, 1 approval, **code-owner review required**, force-push/deletion blocked for everyone including apps, **bypass list empty**.
- **The agent never merges**, three ways: ruleset (can't approve own PR), harness deny-list (`gh pr merge`, merge REST endpoint, auto-merge tools denied in every role), and `gh-write` refuses merge/auto-merge verbs.
- Weekly cleanup deletes merged/closed `epiaware-agent/*` branches and closes stale abandoned drafts (§5.7, product 3.1).
- Seabbs-bot loses org write access after 4 clean weeks (Q10).

---

## 4. Security model

### 4.1 Threat model in one paragraph

Top assets: the host desktop, the App key + Max credential, and org repo integrity (epi-modelling code feeds public-health decisions — a real supply-chain target). Top attacker: any GitHub user injecting prompts via public issues/comments/PRs, possibly timed using the public schedule. **Design principle: assume every injection succeeds; all real security is harness-layer, and the two host-side trust points (push guard, broker) are the boundary — so they are hardened first (redteam cross-cutting note).** Prompt hygiene only reduces frequency.

### 4.2 Public repo ruling

Keep the **config repo** public (Kerckhoffs; auditability is a feature for an OSS org). Never in the repo: keys, tokens, credential stores, transcripts/audit logs (they quote attacker text), host specifics beyond `$EA_ROOT`, and exact schedule minute offsets (template public, installed offsets jittered). The **outputs** split the other way (D1): reports and the audit mirror are private — the public/private line is "how the fleet works" public, "what the fleet saw and did in detail" private, which removes the reports channel as both exfil sink and recon feed.

### 4.3 Container contract (one fresh container per work unit)

```bash
docker run --rm --name "job-${JOB_ID}" --user 1500:1500 \
  --read-only --tmpfs /tmp:size=2g --tmpfs /run/creds:size=16m,mode=700 \
  --cap-drop ALL --security-opt no-new-privileges \
  --security-opt seccomp=containers/seccomp.json \   # v1: default profile
  --pids-limit 512 --memory 8g --cpus 4 \
  --network <bridge (v1) | epiaware-egress (v3)> \
  -v /opt/epiaware-agent/EpiAwareAgents:/harness:ro \        # root-owned code
  -v /srv/epiaware-agent/work/${JOB_ID}:/workspace:rw \      # fresh clone of ONE repo from mirror
  --env-file /run/ea/${JOB_ID}.env \                          # GH_TOKEN, JOB_*, deleted after start
  epiaware-agent-runner:pinned-digest  /harness/bin/run-job "${JOB_KIND}"
# Anthropic credential is COPIED into /run/creds at start, synced back on clean exit (§3.3)
```

Hard rules: no docker socket; no host `$HOME`, gh/git config, mirrors dir, or broker key inside; **no mount of the persistent credential store**; pinned-digest base rebuilt monthly with the package diff logged and the mock smoke-test run *before* promotion (realism 1.5). Containers are cattle.

**Isolation is the container + a full local clone, not a worktree or a hardlink (decision, this review).** Each work unit gets its own fresh clone of the one repo, made with `git clone --no-hardlinks "file://<mirror>"` — a *full* independent copy of the object store, not a shared one. This is deliberate over the two cheaper options: a **worktree** shares the parent's `.git` (object store, hooks, config) live, so it cannot be safely mounted into a container and a compromised task could corrupt the shared repo; a **hardlinked** clone shares object *inodes* with the mirror, so a compromised task could corrupt the mirror that feeds every other task. A full copy is cheap in absolute terms for these small Julia/R packages, is transient (wiped within 24h), and is the only option that gives each task an independent `.git` that composes with one-container-per-task. We are never re-downloading — the source is the on-disk bare mirror. (If a genuinely large repo ever makes per-task copies hurt, the optimization is hardlinks with the mirror's object files owned root and read-only to the agent uid — deferred until measured.) **Jobs are cron-triggered single passes and never poll** (no `sleep`-loops, no waiting on CI/merge): anything not finished this run is picked up by the next scheduled pass. GitHub is the state; the schedule is the clock.

**Nesting tension: the container hardening vs. Claude Code's own bubblewrap sandbox (D6, P28).** §4.4 enables Claude Code's native sandbox *inside* the container, but bubblewrap needs unprivileged user namespaces, and `--cap-drop ALL` + `--security-opt no-new-privileges` + a restrictive seccomp profile can block the `clone`/`unshare` it relies on — with `failIfUnavailable: true` then failing every job closed. The ruling: **Docker is the primary isolation boundary; the native sandbox is defence-in-depth that must be allowed to run, not the thing that makes the job fail.** Concretely — establish at install time (`doctor.sh` probes this) which of two configurations the host kernel supports, and pin one: (a) permit user namespaces in the container (keep `cap-drop ALL` but do **not** set `no-new-privileges`, and use a seccomp profile that allows `unshare`/`clone` with `CLONE_NEWUSER`) so bubblewrap runs and `failIfUnavailable: true` is honestly enforceable; or (b) if the host forbids nested userns, set the native sandbox to **degrade** (`failIfUnavailable: false`) and rely on Docker + the network allowlist enforced at the Docker/proxy layer instead of inside the container. Do not ship the contradictory combination (max container lockdown **and** `failIfUnavailable: true`), which silently red-fails the fleet. This is a v1 install-time decision, recorded in `deploy/host.env` and surfaced by `doctor.sh`.

### 4.4 Network egress

- **v1:** default bridge network at the Docker layer, **plus Claude Code's native OS-level sandbox enabled inside the container** (D3; bubblewrap on Linux, configured in the checked-in `.claude/settings.json`): `sandbox.network.allowedDomains` restricted to `api.anthropic.com`, `api.github.com`, and per-job registry hosts; `sandbox.network.tlsTerminate` with `credentials.envVars mode: "mask"` so the GitHub token is a sentinel in commands and is injected only for allowed hosts; `credentials.files` denies `~/.ssh`/`~/.aws`-style paths; `allowUnsandboxedCommands: false`, `failIfUnavailable: true`. This is documented, maintained upstream, and near-zero marginal cost — it narrows the open-egress window (P11) from v1 rather than waiting for the v3 proxy. Blast radius is further bounded by single-repo 1-hour tokens, no host mounts, the byte-level push guard, and write caps. The v3 proxy remains hardening, not foundation (realism §2) — but it now hardens a channel that is already allowlisted, not open.
- **v3:** Docker network routed only through a host-side **TLS-terminating** filtering proxy (private CA in the image). It allowlists **specific hosts *and paths*** — `api.anthropic.com`, `api.github.com`, `codeload.github.com`, plus per-job registry hosts — and **forbids user-content hosts** (`*.github.io`, `raw.githubusercontent.com`, `gist.githubusercontent.com`, `objects.githubusercontent.com`), which are otherwise a clean path-based exfil channel HTTPS `CONNECT` allowlists cannot see or log (redteam M3). Repo content comes from local mirrors + `api.github.com`. Every request logged with full URL; denials are attention items.

### 4.5 Byte-level push guard — `bin/finish-job` (redteam C1)

The workspace `.git` is attacker-controlled; running any `git` command against it executes `.git/hooks/*`, `core.hooksPath`, `core.fsmonitor`, aliases, and pager directives **on the host as `epiagent`, outside the jail** — a full escape of the "no host mounts" model. Therefore `finish-job` **never treats the workspace as a git repo**:

1. Extract the proposed change as a **file-path + content list** (a plain patch/manifest the container writes to `.ea-result.json`), not a git object.
2. Validate: every path canonicalised via `realpath`, **symlinks rejected**, no normalized path hitting a denied prefix (`.github/workflows/`, `CODEOWNERS`, target `.claude/`) case-insensitively (redteam m1); every path within the **design's declared file set**; total ≤ 400 changed lines unless `ea:large-change-ok`; no high-entropy/base64 blob; commit author is the bot; `redact-outbound` passes.
3. **Apply onto a fresh host-side clone of the bare mirror**, running every git invocation with `-c core.hooksPath=/dev/null -c core.fsmonitor=false -c protocol.ext.allow=never`, empty `GIT_CONFIG_GLOBAL`/`GIT_CONFIG_SYSTEM`, then push.
4. Refusal → no push, `ea:agent-stuck` + attention item.

### 4.6 Mutation mediator and rate caps — `bin/gh-write` (redteam M7)

All GitHub *mutations* (not only pushes) flow through a deterministic host-side mediator with a **verb allowlist** and **caps** (`policy/caps.yaml`), enforced by code, never the model. In-container `issues:write` otherwise permits closing issues, locking threads, and **editing/deleting other users' comments** — none of which `finish-job` sees. The mediator:

- **Denies** `issue.close`, `issue.lock`, `comment.delete`, editing comments not authored by the bot (matched by marker), and all merge/auto-merge verbs.
- **Allows** label apply/remove within the `ea:*`+configured set, bot-own-comment create/edit, reaction add, PR open/update.

```yaml
per_night:  {prs_opened: 4, issues_commented: 20, labels_applied: 100, issue_state_changes: 0}
per_repo_per_night: {prs_opened: 2}
per_job:    {comments: 5, api_writes: 50, wallclock_minutes: 45}
mentions:   {jobs_per_day: 10, per_requester_per_day: 3}
```

Cap hit → clean stop + event, never silent overflow.

### 4.7 Untrusted-data envelope and output hygiene (redteam M4, M5)

- Every external text reaches a model wrapped in `<untrusted-content source=… author=… association=…>` with any literal closing-tag sequence entity-escaped (**the load-bearing step** — otherwise anyone reading this public repo can spoof the delimiter).
- **All free text is enveloped regardless of author, including the bot's own prior comments and its own design output.** A code owner's mention is enveloped too (authorized ≠ trusted transport). This closes the "laundering through bot-authored artifacts" path: the design record the implement job consumes is a **schema-constrained JSON record** (enums/IDs/paths), and any free-text field within it is treated as data, never instruction.
- `redact-outbound` runs on every comment body, PR description, and report file (`ghs_`, `ghp_`, `github_pat_`, `sk-ant-`, AWS keys, PEM headers, entropy check) → match blocks + flags. Understood to be a tripwire, not a bound (§3.3).
- Defence ordering: envelope (soft) → per-role tool deny-lists (mention actors: git+file tools, no arbitrary Bash) → tokens/sandbox/mediator/rulesets (hard). Never rely on the first layer.

### 4.8 External PRs: analyse, don't execute

The unstick selector (deterministic) restricts execution to PRs whose head commits are authored by epiaware-agent/Seabbs-bot/code owners. Others may be read/commented, never checked out and run. A code-owner `ea:unstick` on an external PR runs in a further-restricted container (v3): **no GitHub token during build/test**, registry-only egress — reducing "malicious test payload" to "burns CPU."

### 4.9 Supply chain and audit

- Julia jobs respect `Manifest.toml`; `Pkg.update()` only in `45-deps`, whose PRs carry `ea:deps`.
- No secret-bearing Actions triggered by fork PRs; all Actions SHA-pinned; the dead-man's-switch workflow needs zero secrets.
- Append-only audit JSONL: token mints, job start/end, every GitHub mutation, guard/mediator refusals, egress denials, authorization declines, injection flags, cap hits. Full transcripts host-only, 90 days. Nightly summary mirrored to private `EpiAware/agent-audit`.
- **Escalation (if built) may write ephemeral task briefs, but any persistent prompt/config change is a PR against EpiAwareAgents requiring human review.**

### 4.10 Input-to-shell hardening (redteam M8, m3)

- Slugs derived through a strict transform: `[a-z0-9]` + single hyphens, length-capped, empty rejected. Branch names validated against `^epiaware-agent/[a-z0-9-]+/[0-9]+(-[a-z0-9-]+)?$` before use.
- **No GitHub-sourced string is ever interpolated into a shell command** — argv arrays / env only, everything quoted.
- Mention discovery uses a **real Markdown parser**, never treats quoted or code-span/code-block content as a trigger, and errs toward not firing.

---

## 5. Job pipeline

### 5.1 Canonical labels (reconciled nightly by 00-sync, `ea:*` namespace only)

Machine state: `ea:triaged`, `ea:design-wanted`, `ea:designed`, `ea:in-progress`, `ea:waiting-on-human`, `ea:agent-stuck`, `ea:needs-human` (terminal — removed from all selectors until a human relabels), `ea:attempts:1|2|3`, `ea:unstick` (human opt-in), `ea:deps`, `ea:large-change-ok`, `ea:needs-human-review` (neutral; replaces any public injection label — redteam/product: injection suspicion goes to the host stream only, never a public accusation), `design:deep`. Human-facing: `code-owner-review`, `difficulty:easy|medium|hard`.

**Idempotency:** every external write is guarded by a deterministic existence check (comment → `<!-- ea:m job=… unit=… v=… -->` marker search; PR → head-branch query; branch → `ls-remote`; labels → idempotent). The state-advancing label is written **last**, so a crash re-queues cleanly. `flock` per job and per repo. Every container runs under `timeout`, SIGINT-first with 60s wind-down.

**Claim/dedup uses the bot-authored marker comment, not reactions** (redteam M6): reactions are attacker-writable, so they are UX ack only; the durable idempotency token is the hidden marker (only the bot can write it) plus host-side `seen_ids`.

### 5.2 00-sync — 21:00, no LLM

Update bare mirrors; reconcile **only `ea:*` labels** org-wide (create/re-colour; human-facing labels created if absent but **never re-coloured**, per-repo overrides honoured — redteam/product 5.2); **act on housekeeping** (realism §5): `docker system prune`, unconditionally delete `work/*` older than 24h, and **hard-fail the night early with an attention item if free disk < threshold** (a clean "did nothing" beats five half-written jobs); run `doctor.sh` (disk, docker, token-mint smoke test, stale journals, **orphan-branch detection** — branches with no PR from a crash between push and label, realism 4.4); emit health events.

### 5.3 10-triage — 21:15, Haiku, reader role

Open issues without `ea:triaged`, cap 30/night, read-only token + `issues:write`. Apply `difficulty:*` and optionally `code-owner-review`; apply `ea:design-wanted` only if the author is a code owner or a code owner commented `@epiaware-agent design`. **Silent** (no comments). `ea:triaged` last. **Re-triage trigger** (product 5.1): >N new comments or an edited body since triage clears `ea:triaged` so stale mislabels get refreshed.

### 5.4 30-mentions — hourly overnight, every 15 min 07:00–23:00; Sonnet execution

**Discovery (deterministic, no LLM):** per repo, REST `since`-polling of issue comments, review comments, and bodies with ETags. Real Markdown parse; match `@epiaware-agent` outside code/quote spans only. Cursor + 500-entry `seen_ids` ring buffer; edits never retrigger.

**Authorization (deterministic, author from API metadata; all principals resolved to numeric IDs — redteam M2):**
- Authorized iff `author_id ∈ (allowlist IDs ∪ CODEOWNERS-user IDs ∪ resolved team-member IDs) − deny-list`, author is not a `[bot]`, and `author_association ∈ {OWNER, MEMBER}` **computed against the canonical org repo, never a fork context** (redteam m6).
- **Reject any mention comment whose last editor ≠ author, or edited after creation** (redteam M1): third-party write-access members can edit a code owner's benign comment to launder a command onto the trusted author field. `userContentEdits` is checked; edited triggers are ignored entirely.
- **Team expansion is bounded** (redteam M9): nested teams resolved per explicit policy; the **effective principal set is enumerated into the audit log and the daily report** for review; `authorized-users.yaml` (explicit IDs) is preferred over CODEOWNERS-team expansion for command authority.
- CODEOWNERS fetched **from the default branch via API only** (never a PR head/fork/worktree). No CODEOWNERS → static allowlist only (fail closed). **CODEOWNERS-or-allowlist coverage is a hard per-repo install precondition** (product 2.1) — not an open question.

**Execution:** claim via the bot marker comment (dedup); record `(comment_id, body_sha256)` and re-fetch at execution start, aborting on mismatch; reader emits schema-validated task JSON (enums/IDs/paths only); actor executes in a per-repo container under the tightest tool profile with a task-type-scoped token. Authorization grants *scheduling*, never elevated capability. **Mandatory single edited-in-place status comment** for authorized substantive mentions (product 2.3): claim ("On it — result in ~30 min"), queue ("Queued behind N; will run tonight"), failure ("one-line reason; flagged for Sam's morning report"). **Every bot comment carries a one-line footer** (product 3.2): "epiaware-agent is EpiAware's automated maintainer — problems? mention @Seabbs." **Refusals tiered** (R1): outsiders silent + `mention_declined` event; verified org members not authorized → one canned reply, rate-limited 1/user/repo/30d. Caps: 10 jobs/day, 3/requester/day, 5 substantive Sonnet/day (excess queued with a status comment).

### 5.5 20-design — 22:00, Opus (Sonnet for `difficulty:easy`) — D5

Select `ea:design-wanted ∧ ¬ea:designed`, **coupled cap** (product 4.1 / realism 4.1): do not dequeue design while `designed ∧ unimplemented > 2 ×` the implement gate; hard cap 5/night. Read-only checkout, no push token, `issues:write` only. **Output is a schema-constrained design record** (structured JSON committed to the reports repo + a human-readable summary comment marked `ea:m job=design`) so the implement job consumes structure, not free text (redteam M5). **The design pass confirms or overrides `difficulty:*`** as part of its output (product 5.1). Human decisions flagged as `attention_raise severity=decision`. Then `ea:designed`. A design whose base branch has moved past M commits in touched files, or older than N days, is re-queued for design rather than implemented (realism 4.1).

### 5.6 40-unstick — 03:00, Sonnet

Select (deterministic) open PRs authored by epiaware-agent/Seabbs-bot, or any PR a code owner labelled `ea:unstick`, with failing CI ∨ merge conflict ∨ unaddressed review > 48h, ∧ not updated in 24h; cap 5/night. **Never touches `ea:waiting-on-human` PRs except for genuinely broken CI** (realism 4.2). **No-debate rule** (product 3.3, also in CLAUDE.md and the reviewer checklist): review-response mode may only push fixes + one neutral summary ("Pushed changes addressing X and Y; please re-review"); it never rebuts a reviewer — disagreement becomes an attention item. `ea:attempts:N` counts consecutive failures; at 3 → `ea:agent-stuck` + attention item. External-author rules per §4.8.

### 5.7 50-implement — 23:00, Sonnet (reviewer also Sonnet, fresh session)

**Throttle by review debt, not by clock** (R13, realism 4.2): do not dequeue while **> 3 open agent PRs await human review**; also `ea:designed ∧ difficulty:easy ∧ ¬ea:in-progress ∧ no branch epiaware-agent/impl/<n>`, stop dequeuing at 01:00, ordered carry-over queue. **First step re-validates difficulty**; on disagreement it relabels and dequeues **without** burning an `ea:attempts` count (product 5.1). Per issue, one container: implement from the design record → run tests → **internal review by a separate fresh-context Sonnet session** → fix; max 2 loops. **Open the draft PR only *after* internal review passes** (product 3.1); failed attempts live on a pushed `epiaware-agent/**` branch with **no PR**, linked from the attention item — no public graveyard of half-finished PRs. On pass, **rewrite the PR body from the final diff**, flip ready, label `ea:waiting-on-human` + attention item `severity=review`. 3 failed attempts → dequeue + `ea:agent-stuck`. Weekly cleanup closes stuck drafts untouched 14 days with a neutral comment.

### 5.8 45-deps — weekly, Sonnet

One dep-bump PR per repo per week (Manifest/CompatHelper-style), `ea:deps` labelled, always ending at a human-merged PR (product 7.2). Where CompatHelper/Dependabot already run, this job only unsticks their PRs — stated per-repo in `repos.yaml`.

### 5.9 55-retro — Mon 06:30, Opus, v2 (decision D2)

The cross-package feedback loop. Two halves:

**Observations (continuous, free).** Any job that notices something bigger than its repo — a convention two packages disagree on, a CI failure pattern it has seen elsewhere, a docs-template gap, an API inconsistency between packages, a shared-tooling bug — does not act on it (out of scope, wrong tier); it emits an `observation` event via `bin/log-event`: `{category ∈ {convention-divergence, recurring-ci-failure, doc-gap, api-inconsistency, tooling-gap}, repos[], evidence_urls[], note}` (`note` is free text and is enveloped as data wherever it is later read). 70-report appends these to `data/observations/2026.jsonl` in the reports repo. Marginal cost ≈ zero: agents are noting what they already saw.

**Retrospective (weekly, the one scheduled Opus session alongside hard designs).** Reads the accumulated observations plus the week's stats, clusters them, and for each pattern with support from **≥ 2 repos**:

- files **one issue** on the appropriate shared target — the org `.github` repo, shared tooling packages, or template repos, enumerated in a `standards_targets:` block in `policy/repos.yaml` — with the cross-repo evidence linked, via `gh-write`, **cap ≤ 2 pattern-issues/week** (pattern-mining models love finding patterns; the cap and the support threshold are the noise gate);
- where the correct fix is to **our own conventions**, opens a PR against EpiAwareAgents itself (`.claude/rules/`, `.claude/skills/`, prompts) — human-reviewed and human-merged like every agent PR, never self-merged. This is the compounding loop: the fleet's standards live in this repo, so lessons become one-line config diffs Sam reviews;
- writes a **"patterns & cross-package findings"** section into the weekly report; anything needing a human judgement call becomes an attention item (`severity=decision`).

Observations that never reach the support threshold age out after 90 days. The retro never pushes to standards repos directly — issues and human-merged PRs only.

### 5.10 60-escalate — 04:30 nightly, Opus, v2 (R10 revised by D5)

The high-power problem-picker from the original brief: it reads the stuck queue (`ea:agent-stuck` + failed-job events), diagnoses with full local-repo context, then **re-dispatches a Sonnet agent with a better-scoped prompt** rather than doing the work itself at Opus prices; on resolution it emits the events that clear the attention item so the morning report shows it fixed. Ships in **v2** (v1 stays read-mostly; until then `ea:agent-stuck` items appear on the Monday "Needs you" list for ~20 min of human unsticking — which also generates the ground truth to judge the agent against). Caps and guardrails survive the schedule promotion: ≤3 items/night, one diagnosis + one re-dispatch per item per night; **severity=review items are excluded from the selector** (product 1.2 — Opus must not chew on Sam's own review backlog); **terminal state enforced** (realism 4.3): after one failed escalation cycle an item becomes `ea:needs-human` and leaves all agent selectors until a human relabels — no zombies. Persistent prompt improvements → human-merged PR only.

### 5.11 Schedule (systemd timers, `Persistent=true`, Europe/London)

Timers, not cron, so a sleeping/off desktop **catches up missed runs on wake** — the largest single reliability hole otherwise (realism §5). Offsets jittered per host (not public). Fleet-wide **max 2 concurrent containers** in v1 (raise later). Every unit lock-guarded; ordering is label-predicated, so a missed run means "less done tonight," never corruption. DST note in the unit files: London vs Anthropic's UTC-anchored windows shifts packing by an hour twice a year — budgets carry slack for it.

```
*/15 07-23  mentions            # daytime, breaker green/amber only
@hourly 00-06 mentions          # overnight discovery; execution may queue to 07:00 (product 2.4)
21:00 sync                      # no LLM; disk + orphan-branch housekeeping ACTS
21:15 triage                    # Haiku
22:00 design                    # Opus (Sonnet for easy) — D5
23:00 implement                 # Sonnet, review-debt gated
03:00 unstick                   # Sonnet
04:30 escalate                  # Opus, v2, ≤3 items/night — D5
05:45 budget --daily            # no LLM; BEFORE the report so the banner is fresh (product 4.2)
06:00 report daily              # scripts + one Haiku call; push reports repo; rebuild site; SEND EMAIL
12:00 doctor --notify           # out-of-band channel (email/ntfy), not just an event (product 4.3)
Mon 06:30 retro                 # Opus, v2; ≤2 pattern-issues/week (§5.9)
Mon 07:00 report weekly ; Mon 08:00 budget --weekly-report ; weekly 45-deps + branch cleanup
```

---

## 6. Reporting site

### 6.1 Principle: scripts report, the model narrates

`bin/log-event` is a side effect of the only sanctioned way to act. Closed event vocabulary: `job_started/finished/failed`, `issue_triaged`, `label_applied`, `design_posted`, `pr_opened/updated/ready/merged`, `ci_fixed`, `comment_posted`, `mention_handled/declined`, `attention_raise/resolve`, `observation` (§5.9), `usage_sample`. The 06:00 reporter deterministically aggregates the day, then makes **one Haiku call** for a schema-validated **delta** narrative (product 1.3) — `{headline ≤140, bullets 1–6 ×≤200}` describing *what changed* ("2 new, 1 resolved, oldest blocked item now 9 nights"). One retry, then `fallback:true` with an auto-generated headline — the site always publishes. "Nothing new needs you today" is an explicit deterministic template, the highest-value headline the page can show. Push data + markdown mirror to the private reports repo (App token), then the host runs `site/build.py --validate` and refreshes the tailnet-served static site (§6.5).

### 6.2 Attention store — the "needs a human" system (redteam/product core)

`data/attention/open.json`, stable ID `kind:repo:number`, severity `blocked(100) > decision(70) > review(40) > fyi(10)`, imperative `next_action` **templated from a fixed enum + IDs, not free text** (redteam m4, product 1.3). **Two contracts** (product 1.1):

- **"Needs you"** admits only items with a human-only `next_action` (severity ≥ review) plus **genuinely anomalous** security events. Routine, expected events (declined mentions, cap hits) do **not** enter here.
- **Collapsed "ops log"** (below the fold) holds routine events, **aggregated** ("7 declined mentions from @x this week" as one item, raised only past a threshold).

**Two states, not one staleness mechanism** (product 1.2): `waiting-on-human` ages visibly, **never escalates, never counts as stuck**; `agent-stuck` escalates. `severity=review` is excluded from any escalation selector. A **snooze/vacation toggle** (`data/control/snooze.json`) freezes `nights_open` accrual so the page doesn't turn red while Sam is on leave.

Re-raising an ID bumps `last_seen`/`nights_open` (cross-day dedup) and sets a **"new/changed since last build" marker**; ranking is severity, then new-first, then `nights_open` desc. Resolution via `attention_resolve` events or a cheap non-model liveness pass (auto-resolve on PR merge / issue close); resolved items archive with reason. **Backpressure** (product 1.4): stuck backlog > N pauses implement (the main stuck-generator) until it drains, surfaced as one item.

**Same-day freshness** (product 4.1): an `attention_raise` at severity `blocked`/`decision` triggers an immediate **data-only** commit plus a local site rebuild (rate-limited ≤4/day); the tailnet page and Atom feed update within seconds, so a 10:30 failure no longer waits until tomorrow's 06:00 page.

### 6.3 Daily record schema (the contract)

```json
{
  "schema_version": 3,
  "date": "2026-07-26",
  "generated_at": "2026-07-27T05:00:12Z",
  "fallback_narrative": false,
  "narrative": { "headline": "…", "bullets": ["…"] },
  "jobs": [
    { "job": "implement", "runs": 2, "ok": 1, "fail": 1, "stuck": 0,
      "wallclock_s": 5123, "model": "mid" }
  ],
  "counts": { "issues_triaged": 6, "designs_posted": 3, "prs_opened": 1,
              "prs_ready": 1, "ci_fixed": 2, "mentions_handled": 4,
              "mentions_declined": 2, "labels_applied": 41 },
  "actions": [
    { "type": "pr_ready", "repo": "EpiAware/EpiNow2", "number": 812,
      "url": "https://github.com/EpiAware/EpiNow2/pull/812", "summary": "…" }
  ],
  "attention_delta": { "new": 2, "resolved": 1, "open_total": 11,
                       "oldest_open_nights": 9 },
  "authorized_principals": ["<id>", "<id>"],           // enumerated for review (redteam M9)
  "usage": { "sessions": 27, "api_equiv_usd": 24.80,
             "by_tier": { "low": 3.10, "mid": 20.70, "high": 1.00 },
             "limit_errors": 0, "auth_mode": "subscription",
             "fallback_spend_gbp_month_to_date": 0.0 },
  "security_events": { "guard_refusals": 0, "egress_denials": 0,
                       "injection_flags": 0, "cap_hits": 1 }
}
```

`attention/open.json` items: `{id, kind, repo, number, url, severity, state, next_action_code, next_action_args, nights_open, first_seen, last_seen, changed_since_last_build, history[]}`. **No issue-body text, no host paths, no tokens ever** — only org-public URLs and templated one-liners.

### 6.4 Off-host silence alarm — the dead-man's switch (realism §6, mandatory v1)

Pull-based dashboards hide their own death; `doctor` runs on the machine whose death must be detected — and with a tailnet-served site (D1), a dead desktop takes the dashboard down with it, which makes the off-host alarm *more* load-bearing, not less. So a **scheduled Action on the private reports repo's default branch** (scheduled workflows only run from default; it reads its own checkout, zero secrets, well inside the private-repo free Actions allowance) checks the newest `data/daily/*.json` timestamp; if stale > 36h it opens/updates a pinned issue **and fails the workflow** — GitHub emails Sam on scheduled-workflow failure for free. ~20 lines. Additionally the 06:00 report **emails the daily headline** (inboxes get read; dashboards get forgotten). Together these convert every silent-death mode — including "the Tailscale site is unreachable because the desktop died" — into a next-morning email, and the github.com view of the reports repo remains readable even while the machine is off.

### 6.5 Private serving via Tailscale, renderer as security boundary, rollups (decision D1)

The desktop serves the static build with `tailscale serve` at `https://<desktop>.<tailnet>.ts.net/`. Rules, enforced by `doctor.sh` and documented in `deploy/tailscale-serve.md`: **Funnel is never enabled** (the one config mistake that silently republishes everything — doctor checks `tailscale serve status` for a funnel flag and raises `severity=blocked` if found); the serve target is a **static directory only**, no dynamic handlers; tailnet ACLs limit the node to Sam's devices plus explicitly invited code owners (phone access via the Tailscale app keeps the morning-coffee read). Org members who aren't on the tailnet read the same content as markdown/JSON in the private repo on github.com — the site is a skin, never the only copy.

URLs: `/` (Needs-you queue + latest daily), `/day/…`, `/attention/` (+resolved archive), `/usage/`, `/patterns/` (retro findings, §5.9), `/feed.xml` (Atom of attention raises/resolves + daily headline). **Rollups (weekly/monthly/quarterly/yearly), period narratives — v3 only** (realism §2: nobody reads the quarterly page until someone asks). Page order: Needs-you first, delta narrative second, numbers third, expandable detail last, ops log collapsed.

**Renderer as boundary** (the page Sam clicks unthinkingly — private serving does not relax this, since report data still summarises attacker-authored issue activity): Jinja2 autoescape on; record text never rendered as HTML/Markdown; every `url` must match `^https://github\.com/EpiAware/` or the build fails; unknown schema fields dropped; `next_action` is enum-templated, not agent free text; validation failure fails the build loudly and raises an attention item; `redact-outbound` runs over report files as a tripwire. What privacy *does* buy (D1): reports may now include richer internal detail — usage stats, candid repo-health notes, private-repo events — without a public-sanitisation burden, and a partial leak into a report is contained to the tailnet + org members instead of being indexed by the world.

---

## 7. Budget and capacity plan

### 7.1 Tier policy (`policy/models.yaml`)

`high: claude-opus-5`, `mid: claude-sonnet-5`, `low: claude-haiku-4-5` (ids and prices per the dated snapshot in `docs/reference/claude-code-recommendations.md` §7; re-verify at each image rebuild). Assignment: triage + report narrative → low; easy designs, implement, review, unstick, deps, substantive mentions → mid; design (default, D5), nightly escalation (v2, D5), weekly retro → high. Effort: triage/report `low`, mentions/unstick `medium`, design/implement/review `high`, retro/escalation `xhigh`. **No model id appears outside the adapter and `models.yaml`.**

### 7.2 Per-job budgets (`--max-turns` + `timeout`)

| Job | Model | Max turns | Timeout | Cap |
|---|---|---|---|---|
| Triage (per repo) | Haiku | 15 | 10 min | 12 repos/night |
| Design (per issue) | Opus (Sonnet for easy) | 25 | 20 min | 5/night, backlog-coupled |
| Implement (incl. loop) | Sonnet | 80 | 60 min | review-debt gated (≤3 open) |
| Internal review | Sonnet | 15 | 15 min | ≤2 loops/PR |
| Unstick (per PR) | Sonnet | 30 | 25 min | 5/night |
| Deps (per repo) | Sonnet | 30 | 25 min | 1/repo/week |
| Mention job | Sonnet | 40 | 30 min | 5/day |
| Report narrative | Haiku | 5 | 5 min | 1/day |
| Retro (v2) | Opus | 30 | 30 min | 1 session/week, ≤2 issues filed |
| Escalation (v2, D5) | Opus | 40 | 45 min | nightly, ≤3 items/night |

### 7.3 Max-plan reality — the honest section (realism §1, §3)

Headless `claude -p` draws from the **same Max 20x quota** as Sam's interactive use: 5-hour rolling windows **plus a shared weekly cap**, with a smaller separate Opus allowance; Anthropic publishes no token numbers and adjusts them. **Never hard-code assumed quotas — measure and back off.** And be clear-eyed about the paperwork (D3): the current official docs name `ANTHROPIC_API_KEY` (or a `claude setup-token` OAuth token) as the supported auth for headless/CI automation and do **not** support subscription login for that use (`docs/reference/claude-code-recommendations.md` §5). So subscription-powered nightly automation is not merely quota-risky, it is outside the documented path — which is why the posture question was a real decision, not a formality, and why the metered fallback below is mandatory rather than nice-to-have. **The org lead has taken that decision (D4): run on Max.** Consequences accepted: keep fleet volume plausibly one developer's own use, keep the fallback exercised monthly, keep the pre-written posture-switch trigger, and treat any enforcement signal as the trigger firing — not something to argue with.

- **The fleet and Sam share one weekly pool** (realism 1.2). Sam's interactive use is the **protected class**: the fleet is budgeted at **≤30–40% of *observed* weekly capacity** (not 50%), yields first, and its breaker inputs include Sam's own usage. Mention *execution* is packed into the evening window save a small daytime allowance, so "clean daytime" is real.
- **This is a tolerated-not-guaranteed gray zone.** Weekly caps were introduced specifically to curb continuous background automation; a nightly org-maintenance robot is exactly the squeezed pattern. Realistic failure sequence: silent tightening → more limit errors → breaker amber/red → fleet degrades; account action is the tail risk, not the base case. Responses: keep volume plausibly one developer's own use (hence the small v1); **exercise the fallback monthly** (one job/week deliberately `AUTH_MODE=api`) so it is real; and write the posture-switch trigger down now — **"two red weeks in a month → metered-first at reduced scope"** — a pre-made decision, not a 3am improvisation.
- **Fit estimate is calibration, not a guarantee** (realism §3). The earlier "$25/night" assumed ~$1/session; **implement jobs are realistically $5–20 API-equivalent each**, so implementation nights may be $40–80, and cross-session prompt-cache reuse is mostly forfeited by the container-per-unit structure. Therefore **thresholds and caps are set from two weeks of shadow-mode data (triage+design, no PRs), not a priori** — otherwise the design sits permanently on its own amber line and the marquee feature never ships (realism 1.1). The largest unpriced cost is **Sam's review + maintenance time, ~2–5 h/week steady state**, which the review-debt gate (§5.7) exists to bound.

### 7.4 Fallback and circuit breaker

- **Mandatory fallback:** dedicated Console workspace `epiaware-agents`, one key, **£40/month server-side cap**, **co-owned from day one** (the only shareable auth path for a second maintainer — product §6). The wrapper selects `AUTH_MODE=subscription|api` per job. Limp-home = Sam's mention jobs + a reduced queue, exercised monthly.
- **CLI is a moving dependency** (realism 1.5): the `claude` CLI version is **pinned in the container image**; the monthly rebuild is the deliberate upgrade point, with the mock smoke test run **before** promotion so a JSON/error-format change can't break every job at 3am.
- **Breaker** (`state/budget.json`), thresholds *filled in after shadow-mode*:

| Signal | → Amber | → Red |
|---|---|---|
| Rolling 7-day API-equiv spend | (from data) | (from data) |
| Limit/429 errors in 7 days | ≥ 2 | ≥ 5 |
| Opus sessions in 7 days (D5 sanctions ~1–2/night + weekly retro) | > 18 | > 25 |
| Fallback spend this month | > £25 | > £35 |

Amber: pause implementation, cut design to 2/night. Red: pause all subscription jobs except Sam-authored mentions (via fallback) + the near-free report; open an issue + site banner. **"Amber for ≥3 consecutive days" is a push notification, not just a site state** (realism 1.1). **Breaker inputs are hardened against adversarial inflation** (redteam m5): attacker-inducible signals (stuck-item volume, mention volume) are rate-limited per source and separated from real-spend signals, so a public-issue flood cannot shut the fleet down or exhaust Sam's interactive window. Recovery automatic; the breaker only ever reduces spend.

**GitHub rate budget:** installation limit 5,000–12,500/hr vs ~40 polling req/hr (ETag 304s free) + 500–1,500 nightly. `lib/gh_api` honours `Retry-After`, serialises mutations ≥2s apart, and logs `x-ratelimit-remaining`.

---

## 8. Harness abstraction

The entire contract is `harness/INTERFACE.md`:

```
harness/run
  env in:  EA_TIER (low|mid|high)          # resolved via policy/models.yaml
           EA_ROLE (reader|actor|reviewer) # selects tool profile
           EA_EFFORT, EA_SYSTEM_PROMPT, EA_TASK_FILE
           EA_WORKDIR, EA_MAX_TURNS, EA_TIMEOUT_S, EA_AUTH_MODE
  out:     $EA_WORKDIR/.ea-result.json  {status: ok|fail|stuck, summary, artifacts[],
                                          changed_files[], events[], usage{}}
  exit:    0 ok / 10 task-fail / 20 harness-error / 30 timeout
```

`adapters/claude-code` maps this onto the pinned `claude -p --output-format json …` with role tool profiles (reader: Read/Grep/Glob + read-only gh; actor: + Edit/Write/allowlisted Bash/git; reviewer: reader + local test execution; **all roles deny merge/auto-merge and destructive issue verbs**). Per current docs (D3) the adapter also carries two native enforcement layers inside the container: the OS-level sandbox config (§4.4) and **`PreToolUse` hooks** in the checked-in `.claude/settings.json` that deterministically block force-push, pushes outside `epiaware-agent/**`, and writes outside the workspace — a harness-level backstop that no injected text can override, duplicating (not replacing) the host-side guards. Role profiles map naturally onto `.claude/agents/` subagent definitions with pinned model tiers. If the CLI is later swapped for the Agent SDK (the docs' recommended production path), only this adapter changes. Job scripts and prompts reference only tiers, roles, and the result schema. This is a **thin seam, deliberately kept even though there is one harness** (rejecting the "delete it, extract later" advice — see PAIN-POINTS): it is what lets the pinned-CLI-in-image upgrade path and the `mock` adapter's CI exist, and it costs one dispatcher file. The `mock` adapter (replays canned transcripts so the whole pipeline runs in CI with zero model calls) and `tests/` are **built in v2**, not v1. Equally swappable seams: the report renderer (JSON schema is the contract) and the git surface (`lib/gh_api` + `gh-write`).

---

## 9. Phased implementation plan

**The v1 test:** *if Sam ignores it for three weeks, does anything bad happen, and does he find out?* v1 is deliberately small so the Max gray-zone posture stays defensible and one academic can keep it alive.

### v1 — ships in a weekend, read-mostly (weeks 0–6)

**Build:** GitHub App + single-repo 1-hour tokens (the strongest idea in the design); **root-owned code tree + hardened broker (C2) and byte-level push guard scaffold (C1) from day one** — these are cheap and are the whole security premise; fresh container per job, **no credential mount** (creds copied in/out, fixing the auth-refresh bug — C3/1.4), default seccomp, default bridge network; **systemd timers `Persistent=true`**; jobs **sync, triage (Haiku), mentions (Sonnet, comment/label actions only — no pushes), daily report**; the private `EpiAwareAgentReports` repo + one-page site served via `tailscale serve` (Funnel-check in doctor) + Needs-you list + **daily email**; the **dead-man's-switch Action** (in the reports repo); native sandbox + `PreToolUse` hook config in `.claude/settings.json` (D3); disk auto-prune + orphan-branch check in sync; tiered mention refusals; `ea:needs-human` terminal label; the one-time CONTRIBUTING PR to each fleet repo; per-repo CODEOWNERS-or-allowlist precondition enforced. **v1 is also the calibration run** — log per-session cost and real limit-error behaviour to set every threshold before any PR job exists.

**Deliberately absent:** implementation, design, unstick, deps, retro, escalation; egress proxy; custom seccomp; mock adapter + full test suite; attention rollups, rich tailnet site, Atom (a single page + email suffices); the full breaker (v1 uses a hard nightly session cap + a weekly spend line in the email); audit mirror + tripwire.

### v2 — the PR loop, sized by measured capacity (months 2–4)

Add: design (backlog-coupled, difficulty re-validation); implement + fresh-session review (**review-debt gated**, easy-only, draft only after review passes); `finish-job` full byte-level guard + `gh-write` mediator + branch ruleset (these arrive *with* the first write capability, not before); unstick for the bot's own PRs only (never `ea:waiting-on-human`, no-debate rule); `45-deps`; `55-retro` + the observations ledger (D2); nightly `60-escalate` (D5 — capped, terminal-state enforced); the full tailnet site with the two-contract attention store and snooze toggle; simplified breaker with thresholds from v1 data; mock adapter + `tests/`; monthly API-fallback smoke test; audit mirror + Seabbs-bot tripwire; `handover.md` and co-owned Console workspace.

### v3 — hardening and luxuries, each only if v2 data earns it

Egress TLS-terminating proxy (M3) + custom seccomp; reader/actor everywhere (currently mentions-only); external-PR unstick (`ea:unstick`); rollups + period narratives + Atom; widen implement caps/difficulty; second harness adapter iff one genuinely exists. (Escalation moved to v2 by D5.)

---

## 10. Requirements traceability (product 7.1)

| Req | Where | Status |
|---|---|---|
| 1 Single repo | §2.2 config repo + §2.3 private reports repo | Met (config); reports split out by D1 |
| 2 New identity | §3 GitHub App | Improved (App > bot+PAT) |
| 3 Reporting site | §6 scripts-narrate + email + dead-man's switch; private + Tailscale (D1) | Improved |
| 4 Public repo | §4.2 config public, outputs private | Met / consciously split (D1) |
| 5 Tag-triggered, decline others | §5.4 Sonnet + tiered refusal | Improved / consciously deviated (tiered, not blanket) |
| 6 Isolation | §4.3 container-per-unit, byte-level guard | Improved |
| 7 Routine maintenance | §5.6–5.8 unstick + `45-deps` | Met |
| 8 Difficulty triage / escalation of easy work | §5.3/§5.5/§5.7 difficulty + re-validation | Met |
| 9 Design pass | §5.5 Sonnet default, Opus by exception | Improved |
| 10 Stuck handling | §6.2 attention store, split states, terminal label | Improved |
| 11 No self-modification | §4.9, R7 root-owned pinned tag | Improved |
| 12 Budget honesty | §7 shadow calibration + capped fallback + docs-cited auth posture | Improved |
| 13 Cross-package feedback into shared tooling | §5.9 observations + weekly retro | Added (D2) |
| 14 Latest official recs | D3; `docs/reference/`; §4.4, §7.1, §8 | Added (D3) |

---

## 11. Explicit improvements over the org lead's original suggestions

1. **GitHub App, not bot+PAT:** 1-hour single-repo tokens, unspoofable `[bot]`, API-level inability to touch workflows, one-click revocation.
2. **Tiered mention refusal, not blanket "politely decline":** verified org members get one rate-limited reply; anonymous outsiders get silence — no privilege-probing oracle, no lost colleague.
3. **Sonnet (tightest tool profile), not a weaker model, for tag jobs:** injection risk is handled structurally.
4. **Tier-matched design pass:** Opus by default per the brief (ratified in D5), but Sonnet for `difficulty:easy` designs — high power where it earns its cost, not everywhere.
5. **One fresh container per work unit, no credential mount:** persistence is how an injection survives overnight; the reusable secret is never mounted.
6. **Scripts report, the model only narrates, and silence is alarmed off-host:** near-free, reproducible, publishable even when the model fails, and it cannot die silently.
7. **"Needs you" as a two-contract store** with split `waiting-on-human`/`agent-stuck` states, delta signalling, and a vacation toggle — not a prose section that rots.
8. **The agent never merges and never edits workflows** — rulesets + absent permissions, not prompts.
9. **The pipeline self-throttles to the human** (review-debt gate) rather than manufacturing a backlog against a clock.
10. **The two host-side trust points are hardened** (byte-level push guard, root-owned broker) — making the design's blast-radius claims actually true.
11. **Budget honesty with a real, monthly-exercised fallback** and shadow-mode-calibrated thresholds — never silent degradation.
12. **Public-by-design config, private-by-design outputs** (D1): the repo that shows *how* the fleet works stays auditable; the reports that show *what it saw* live in a private repo served tailnet-only — closing the exfil-sink and recon channels a public dashboard would open, while the security-boundary renderer is retained as defence in depth.
13. **A compounding standards loop** (D2): every job cheaply logs cross-package observations; one weekly Opus retrospective turns real patterns into issues on shared tooling repos and human-reviewed PRs against this repo's own conventions — so lessons learned become permanent config, not tribal memory.
14. **Official-mechanism-first** (D3): native sandbox, `PreToolUse` hooks, in-repo skills/agents/rules, and OTEL usage export are used wherever the docs provide the mechanism, with a dated snapshot in `docs/reference/` so drift is detectable — less bespoke code for a solo maintainer to keep alive.

## 12. Open questions for the org lead

1. **Fleet list and tiers** (`write` vs `triage`) — sets the App installation and `policy/repos.yaml`.
2. **CODEOWNERS coverage per repo** — now a hard install precondition; confirm which repos need a CODEOWNERS file added vs entries in `authorized-users.yaml`.
3. **Difficulty taxonomy** vs existing per-repo label conventions (EpiNow2 has its own) — resolve *before* first `00-sync`.
4. **Implementation ramp** — confirm easy-only + review-debt ≤3 for month one; who besides you may set `ea:large-change-ok` / `design:deep` (the `maintainers:` block).
5. **Fallback cap** — is £40/month right, and does the £200 target include your interactive Max use if enforcement forces a metered split?
6. **agent-audit location** — separate private repo, or an `audit/` tree inside `EpiAwareAgentReports` (one private repo, not two — §2.3)?
7. ~~Report privacy~~ — **resolved (D1):** private `EpiAwareAgentReports` + Tailscale Serve; Pages rejected. Remaining sub-question: which devices/people go in the tailnet ACL beyond your own (any code owners)?
8. ~~Anthropic posture~~ — **resolved (D4):** subscription (Max) auth, gray zone accepted; fallback + monthly exercise + posture-switch trigger retained.
9. **Second-maintainer intent** — should we co-own the Console workspace and grant `agent-audit` access now (handover path)?
10. **Seabbs-bot write-access retirement** — after 4 clean weeks?
11. **Retro targets** (D2) — enumerate the `standards_targets:` list (org `.github`, which shared tooling/template repos?), and confirm the ≤2 pattern-issues/week cap.
