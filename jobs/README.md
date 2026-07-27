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

## Job set (DESIGN §9)

### v1 (read-mostly)

| Dir | Model | Role | What it does |
|---|---|---|---|
| `00-sync/` | none | — | Refresh bare mirrors; reconcile `ea:*` labels org-wide; ACT on housekeeping (docker prune, delete `work/*` >24h, **hard-fail the night on low disk**, orphan-branch detection); run doctor. |
| `10-triage/` | low (Haiku) | reader | Silently label open issues `difficulty:*` (+ host-gated `ea:design-wanted` / `code-owner-review`), cap 30/night, `ea:triaged` written **last**, re-triage on edits/new comments. |
| `30-mentions/` | low + mid (Sonnet) | reader → actor | Handle authorized `@epiaware-agent` mentions via the two-stage split. Comment + label actions only, no pushes. Mandatory single edited-in-place status comment, one-line footer, tiered refusals. |
| `70-report/` | low (Haiku) | reader | Aggregate the day's events into the daily JSON record, one narrative call, markdown mirror, push to the private reports repo, trigger the tailnet rebuild + daily email. |

### v2 (now built)

| Dir | Model | Role | What it does |
|---|---|---|---|
| `20-design/` | high (Opus for hard; Sonnet for easy) | reader | Read `ea:design-wanted` issues; post structured design records (JSON + summary comment); confirm or override `difficulty:*`; write `ea:designed`. Backlog-coupled cap (DESIGN §5.5). |
| `40-unstick/` | mid (Sonnet) | actor | Select PRs with failing CI ∨ merge conflict ∨ unaddressed review; fix or comment with one neutral summary (no rebuttal per no-debate rule). Cap 5/night; skip `ea:waiting-on-human`; track attempts. |
| `45-deps/` | mid (Sonnet) | actor | Weekly: one dep-bump PR per repo (Manifest/CompatHelper-style), labelled `ea:deps`, always ending at human merge. Unstick CompatHelper PRs where they already run. |
| `50-implement/` | mid (Sonnet) + review (fresh Sonnet) | actor | Dequeue `ea:designed, difficulty:easy` issues; implement from design record → run tests → internal Sonnet review (fresh session) → fix loop (max 2 rounds). Open draft PR **only after review passes**; flip ready + `ea:waiting-on-human`. Review-debt throttle (≤3 open agent PRs awaiting human). Stop dequeuing at 01:00. |
| `55-retro/` | high (Opus) | reader | Weekly Mon 06:30: read accumulated `observation` events + stats; cluster patterns with ≥2-repo support; file cross-repo issues or PRs to standards repos; write weekly report section. Cap ≤2 pattern-issues/week (DESIGN §5.9). |
| `60-escalate/` | high (Opus) + dispatch (Sonnet) | actor | Nightly 04:30: pick `ea:agent-stuck` items; diagnose with full context; re-dispatch a scoped Sonnet agent. Cap ≤3/night; severity=review excluded; terminal state on second failure (DESIGN §5.10). |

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

All GitHub *mutations* (label apply/remove, PR open/update, comment create/edit)
flow through the host-side `bin-host/gh-write` mediator with a verb allowlist and
caps (policy/caps.yaml), enforced in code, never by the model. Pushes flow through
`bin-host/finish-job`, the byte-level push guard that validates path + content +
design file-set declarations before applying to a fresh host-side clone.
