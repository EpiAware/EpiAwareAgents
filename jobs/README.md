# `jobs/` — the pipeline

Each directory is one pipeline stage; the **numeric prefix is the pipeline
order** (DESIGN §2.2). The scheduler never runs these directly — it calls
`bin/agentctl <name>`, which resolves `jobs/[0-9][0-9]-<name>/run.sh`, takes the
per-job lock, and runs it under a wall-clock timeout (DESIGN §5.11).

Every `run.sh` here is the **host-side orchestrator**: it does the deterministic
work — selection, idempotency, minting a 1-hour single-repo token
(`bin-host/ea-token`), spawning one fresh container per unit
(`bin/ea-spawn` → the model), applying **every** GitHub effect through the
mutation mediator (`bin-host/gh-write`), and recording events via the one
sanctioned reporter (`bin/log-event`). **A model never makes a security
decision** — the reader/actor split, the verb allow-list, the caps, and the
token scope decide what can happen; the model only decides content within that
envelope (CLAUDE.md, DESIGN §4).

## v1 job set (this build — read-mostly, DESIGN §9)

| Dir | Model | Role | What it does |
|---|---|---|---|
| `00-sync/` | none | — | Refresh bare mirrors; reconcile `ea:*` labels org-wide; ACT on housekeeping (docker prune, delete `work/*` >24h, **hard-fail the night on low disk**, orphan-branch detection); run doctor. |
| `10-triage/` | low (Haiku) | reader | Silently label open issues `difficulty:*` (+ host-gated `ea:design-wanted` / `code-owner-review`), cap 30/night, `ea:triaged` written **last**, re-triage on edits/new comments. |
| `30-mentions/` | low + mid (Sonnet) | reader → actor | Handle authorized `@epiaware-agent` mentions via the two-stage split. **v1: comment + label actions only, no pushes.** Mandatory single edited-in-place status comment, one-line footer, tiered refusals. |
| `70-report/` | low (Haiku) | reader | Aggregate the day's events into the daily JSON record, one narrative call, markdown mirror, push to the private reports repo, trigger the tailnet rebuild + daily email. |

Shared helpers live in `jobs/_lib.sh` (sourced, not a job). The per-job Python
helpers (`triage.py`, `mentions.py`, `aggregate.py`) hold the JSON-heavy
deterministic logic so each `run.sh` stays readable.

### Prompts and schemas

Jobs that call a model carry a `prompt.md` (or role-specific `*-prompt.md`) and a
`schema.json`. The **container entrypoint** (`bin/run-job`, invoked as
`/harness/bin/run-job <kind>` per DESIGN §4.3) is expected to resolve these from
the job directory by `JOB_KIND` and `EA_ROLE` — pointing `EA_SYSTEM_PROMPT` at
the prompt and `EA_OUTPUT_SCHEMA` at `schema.json` — then call `harness/run`. A
reader/actor structured answer is read back from `$EA_WORKDIR/.ea-output.json`;
the fixed harness result stays in `.ea-result.json` (harness/INTERFACE.md).

## Later (NOT in this build)

These ship in v2/v3 (DESIGN §9) and are intentionally **absent** here:

- `20-design/` — Opus (Sonnet for easy), backlog-coupled (v2).
- `40-unstick/` — Sonnet, the bot's own PRs only (v2).
- `45-deps/` — weekly dependency bumps (v2).
- `50-implement/` — Sonnet + fresh-session review, review-debt gated, the first
  write-capable job; arrives *with* `finish-job`'s full byte-level guard (v2).
- `55-retro/` — weekly Opus cross-package retrospective + observations ledger (v2).
- `60-escalate/` — nightly Opus problem-picker, capped, terminal-state enforced (v2).

The v1 security scaffolding they will depend on — the root-owned token broker,
the byte-level push guard, and the `gh-write` mediator — already ships (DESIGN
§9), so those jobs slot onto an already-hardened base rather than introducing the
boundary later.
