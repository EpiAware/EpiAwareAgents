# Harness adapter contract (`harness/INTERFACE.md`)

*The entire model-invocation seam for EpiAwareAgents. Authoritative for
DESIGN §7.1 and §8.*

Job scripts (`jobs/*/run.sh`), selectors and prompts never name a model, a CLI
flag, or a JSON output quirk. They speak only three nouns — a **tier**, a
**role**, and the **result schema** below — and call one program:

```
harness/run
```

`run` is a thin dispatcher: it reads `$EA_HARNESS` and execs the matching
adapter in `harness/adapters/`. Every adapter maps the identical env-in →
`.ea-result.json` → exit-code contract onto some concrete backend. Today there
are two:

| `$EA_HARNESS` | Adapter | Backend | Ships |
|---|---|---|---|
| `claude-code` (default) | `adapters/claude-code` | pinned `claude -p --output-format json` | v1 |
| `mock` | `adapters/mock` | replays a canned `.ea-result.json` from a fixtures dir, **zero model calls** | scaffolded v1, wired into `tests/` in v2 |

This seam is deliberately kept even though there is only one real harness
(DESIGN §8, PAIN-POINTS R-a). It is one dispatcher file, and it is exactly what
makes two things possible: **pinning the CLI version inside the image with a
pre-promotion smoke test**, and the **`mock` adapter** that runs the whole
pipeline in CI without spending a token. If the CLI is ever swapped for the
Agent SDK, only `adapters/claude-code` changes.

---

## 1. Environment in

All inputs arrive as environment variables. The caller (`bin/ea-spawn` writes
these into the container `--env-file`; on the host `bin/run-job` /
`jobs/*/run.sh` set them) owns their values. The harness **reads** them, never
mints them.

| Var | Values / type | Req. | Meaning |
|---|---|---|---|
| `EA_HARNESS` | `claude-code` \| `mock` | no (default `claude-code`) | selects the adapter. Allowlisted — any other value is a harness error (exit 20). |
| `EA_TIER` | `low` \| `mid` \| `high` | **yes** | model tier. Resolved to a concrete model id **only** inside the adapter, via `policy/models.yaml` (DESIGN §7.1). No job script and no other file names a model. |
| `EA_ROLE` | `reader` \| `actor` \| `reviewer` | **yes** | selects the tool profile (§4). `reader` = read-only, no write credential; `actor` = edits + allowlisted write tools; `reviewer` = reader + local test execution. |
| `EA_EFFORT` | `low` \| `medium` \| `high` \| `xhigh` | no | reasoning-effort hint → `--effort`. Per-job values in DESIGN §7.1. |
| `EA_SYSTEM_PROMPT` | path **or** literal | no | the job's instruction prompt (e.g. `jobs/10-triage/prompt.md`). If the value is a readable file it is read; otherwise it is treated as a literal string. Appended as system prompt — **it is trusted job authorship, never GitHub-sourced text.** |
| `EA_TASK_FILE` | path | yes for `claude-code` | file holding the **task record** — the enveloped untrusted content or the reader's schema JSON. Its bytes become the user turn (fed on **stdin**, never argv). Treated as data, never instruction (DESIGN §4.7). |
| `EA_WORKDIR` | path | no (default `$PWD`, container sets `/workspace`) | the working directory the model runs in — the fresh single-repo clone. `.ea-result.json` is written here. |
| `EA_MAX_TURNS` | integer | no | hard agentic-turn ceiling → `--max-turns`. Per-job values in DESIGN §7.2. |
| `EA_TIMEOUT_S` | integer seconds | no | wall-clock ceiling for the model call. The adapter enforces it SIGINT-first with a 60 s wind-down; `ea-spawn` applies a second, outer watchdog (defence in depth). |
| `EA_AUTH_MODE` | `subscription` \| `api` | no (default `subscription`) | which credential posture (DESIGN §7.4). `subscription` uses the copied Max credential in `$EA_CREDS_DIR`; `api` uses `ANTHROPIC_API_KEY` from the env-file (metered fallback, exercised monthly). |

**Consumed but not part of the portable contract** (set by `ea-spawn`, used by
the `claude-code` adapter as plumbing): `EA_CREDS_DIR` (`/run/creds`, the
per-job credential copy — the persistent store is never mounted, DESIGN §3.3.5),
`GH_TOKEN`, `GH_CONFIG_DIR`, `GIT_CONFIG_GLOBAL`, `JOB_ID`, `JOB_KIND`,
`EA_REPO`.

**Adapter-local tuning** (optional, documented so the seam stays the only place
these appear): `EA_PERMISSION_MODE` (default `default` — relies on
`.claude/settings.json` allow-rules + native sandbox for non-interactive
auto-allow; unlisted tools auto-deny in `-p` mode, they never hang),
`EA_OUTPUT_SCHEMA` (path to the job's `schema.json`; the adapter reads it,
strips the `$schema`/`$id` annotations the CLI cannot resolve, and passes the
remainder INLINE to `--json-schema` — that flag takes a schema, not a path),
`EA_FALLBACK_TIER` (tier resolved and passed to `--fallback-model`),
`EA_SYSTEM_PROMPT_SUFFIX` (harness-authored addendum appended to the system
prompt — set by `bin/run-job` to tell the model the environment failed to build;
trusted job authorship, never GitHub-sourced text),
`EA_MOCK_FIXTURES` / `EA_MOCK_FIXTURE` (mock adapter only, §5).

---

## 2. Output: `$EA_WORKDIR/.ea-result.json`

Every adapter writes exactly this file, and nothing else is the contract.
Callers (`agentctl`, `jobs/*/run.sh`, and on the host `bin/finish-job` /
`bin/gh-write`) read it; they never parse adapter stdout.

```json
{
  "schema_version": 1,
  "status": "ok",
  "summary": "Triaged 6 issues; applied difficulty labels. No writes needed.",
  "artifacts": [
    { "kind": "comment", "url": "https://github.com/EpiAware/CensoredDistributions.jl/issues/812#issuecomment-…", "note": "status comment" }
  ],
  "changed_files": [ "src/censored.jl", "test/censored_tests.jl" ],
  "events": [
    { "type": "issue_triaged", "repo": "EpiAware/CensoredDistributions.jl", "number": 812 }
  ],
  "usage": {
    "tier": "mid",
    "model": "<mid-tier id, resolved from policy/models.yaml>",
    "auth_mode": "subscription",
    "input_tokens": 41233,
    "output_tokens": 2104,
    "cache_read_tokens": 38000,
    "cache_creation_tokens": 40404,
    "setup_status": "ok",
    "setup_seconds": 16,
    "num_turns": 7,
    "duration_s": 96.4,
    "api_equiv_usd": 0.42,
    "is_error": false,
    "session_id": "…"
  }
}
```

### Field reference

- **`schema_version`** *(int)* — currently `1`. Bump on breaking change.
- **`status`** *(enum `ok` | `fail` | `stuck`)* — the **job-semantic** outcome,
  distinct from the process exit code (§3):
  - `ok` — the job did what it set out to do (which may be "nothing needed").
  - `fail` — the model errored or could not complete the task.
  - `stuck` — the task is blocked in a way a human/`unstick`/`escalate` must
    resolve (e.g. wall-clock timeout, unresolvable merge conflict). Downstream
    this is what raises `ea:agent-stuck` + an attention item.
- **`summary`** *(string, ≤ 280 chars recommended)* — one-line human narration
  of what happened. Rendered nowhere as HTML/Markdown without escaping
  (DESIGN §6.5); treat as data.
- **`artifacts`** *(array)* — job outputs worth surfacing. Each:
  `{ "kind": string, "path"?: string, "url"?: string, "note"?: string }`.
  `url` values that reach the report must match `^https://github\.com/EpiAware/`
  (enforced downstream, DESIGN §6.5). In v1 (read-mostly) this is mostly
  comment URLs.
- **`changed_files`** *(array of strings)* — workspace-relative paths the run
  touched. **Authoritative source is the harness, not the model**: the
  `claude-code` adapter computes it from `git status` (hooks/fsmonitor
  disabled) so the model cannot understate it. This is the list
  `bin/finish-job` reconciles against the design's declared file set in v2
  (DESIGN §4.5). Empty in v1 no-write jobs.
- **`events`** *(array)* — structured events the job wants recorded. Each object
  must be a valid `bin/log-event` payload (closed vocabulary, DESIGN §6.1). The
  **host** feeds these to `log-event` after the run; the adapter only carries
  them — it never logs directly (`log-event` stays the single sanctioned
  reporter).
- **`usage`** *(object)* — always populated by the adapter from the backend, so
  it cannot be faked by model text:
  - `tier`, `model`, `auth_mode` — echoed from the resolved run.
  - `input_tokens`, `output_tokens`, `cache_read_tokens`,
    `cache_creation_tokens` — token counts. Report cache creation as well as
    cache reads: writing a large pinned system prompt to cache dominates the
    token count of a short job, so omitting it under-reports badly.
  - `num_turns`, `duration_s` — run size. `duration_s` is the MODEL's time only.
  - `setup_status` (`ok`|`failed`|`timeout`|`skipped`) and `setup_seconds` —
    environment preparation, which `bin/run-job` performs under its own budget
    before the model starts. Reported separately so a slow package build is
    legible as a slow build rather than as a slow model.
  - `api_equiv_usd` — API-equivalent cost the backend reports (real spend in
    `api` mode; the CLI's equivalent estimate in `subscription` mode). Feeds the
    usage ledger and circuit breaker (DESIGN §7.4).
  - `is_error`, `session_id` — backend diagnostics.

If a run produces no usable result the adapter still writes a **valid**
`.ea-result.json` with `status: "fail"` (or `"stuck"` on timeout) and an
explanatory `summary`, so no downstream consumer ever meets a missing or
malformed file.

---

## 3. Exit codes

The exit code is coarse — "did the harness run?" — and is **independent of**
`status`, which is the fine-grained job outcome inside the JSON.

| Code | Name | Meaning | `status` written |
|---|---|---|---|
| `0` | ok | ran to completion, task succeeded | `ok` |
| `10` | task-fail | ran, but the task failed or is stuck | `fail` or `stuck` |
| `20` | harness-error | mis-configuration or backend crash: bad tier/role, unknown `EA_HARNESS`, unresolvable model, adapter missing, `claude` not on PATH, unparseable backend output | best-effort `fail` |
| `30` | timeout | wall-clock ceiling (`EA_TIMEOUT_S`) hit | `stuck` (best-effort, may be partial) |

Callers distinguish `fail` from `stuck` by reading `status`; both share exit
`10`. Exit `20` vs `10` is the load-bearing split: `20` means *the harness is
broken* (page the operator / mark the night), `10` means *the model tried and
did not succeed* (retry / unstick / escalate per the job).

---

## 4. Role tool profiles (enforced in `adapters/claude-code`)

The adapter sets the tool surface from `EA_ROLE`. This is one of several
overlapping layers — the **hard** controls are the single-repo 1-hour token,
the native OS-level sandbox and `PreToolUse` hooks in `.claude/settings.json`,
the `bin/gh-write` mediator, and server-side rulesets (DESIGN §4). The tool
profile is the model-facing layer; never rely on it alone.

| Role | Allowed (coarse) | Write credential |
|---|---|---|
| `reader` | `Read`, `Grep`, `Glob`, read-only `gh`/`git` (view/list/log/diff) | none / `contents:read` |
| `actor` | reader **＋** `Edit`, `Write`, allowlisted `Bash`/`git`, PR-open/update, comment/label via `gh-write` | task-scoped write token |
| `reviewer` | reader **＋** local test execution (`Bash` for the repo's test runner) | none |

**All three roles deny, unconditionally** (belt-and-braces with the ruleset,
the `gh-write` verb allowlist, and the App's absent Workflows-write permission):

- **merge / auto-merge** — `Bash(gh pr merge:*)`, `mcp__github__merge_pull_request`,
  `mcp__github__enable_pr_auto_merge`, `mcp__github__disable_pr_auto_merge`.
  The agent never merges (DESIGN §3.4).
- **destructive issue/tracker verbs** — `Bash(gh issue delete:*)`,
  `Bash(gh issue close:*)`, `Bash(gh issue lock:*)`,
  `Bash(gh api -X DELETE:*)`, `Bash(gh api --method DELETE:*)`. Legitimate
  state changes go through `bin/gh-write`, which caps `issue_state_changes: 0`
  (DESIGN §4.6). No comment editing/deleting of other users' comments.
- **workflow files** — writes under `.github/workflows/**` (also blocked at the
  API level by the missing Workflows-write permission, and by `finish-job`).
- **force / out-of-namespace push** — `Bash(git push --force:*)`,
  `Bash(git push -f:*)`; pushes outside `epiaware-agent/**` are blocked by the
  `PreToolUse` hook and, on the host, by `bin/finish-job`.

These map declaratively onto the `.claude/agents/{reader,actor,reviewer}.md`
subagent profiles (which also pin the model tier); the adapter expresses the
same allow/deny sets as `--allowed-tools` / `--disallowed-tools` so the profile
holds even when a job runs the main agent headlessly.

---

## 5. The `mock` adapter (CI seam)

`adapters/mock` makes zero model calls. It resolves a canned result and copies
it verbatim to `$EA_WORKDIR/.ea-result.json`, so `tests/` (v2) and any local
dry-run can exercise the whole pipeline — selectors, locks, `gh-write`,
`finish-job`, reporting — deterministically and for free.

**Fixture resolution** (first hit wins):

1. `$EA_MOCK_FIXTURE` — an explicit path to a fixture file.
2. `$EA_MOCK_FIXTURES/${JOB_KIND}.${EA_ROLE}.json`
3. `$EA_MOCK_FIXTURES/${JOB_KIND}.json`
4. `$EA_MOCK_FIXTURES/default.json`
5. built-in synthesized `status: ok` result (so the pipeline never breaks even
   with no fixtures present).

`$EA_MOCK_FIXTURES` defaults to `harness/adapters/fixtures/`. A fixture may
carry a top-level `"_exit"` integer to force a specific exit code (to test the
`fail`/`stuck`/harness-error paths); otherwise the exit code is derived from
`status` per §3 (`ok`→0, `fail`/`stuck`→10). The `"_exit"` key is stripped
before the file is written, so the emitted `.ea-result.json` stays schema-clean.

---

## 6. Adding an adapter

1. Add `harness/adapters/<name>` (executable), reading the env in §1 and writing
   the file in §2 with the exit codes in §3.
2. Add `<name>` to the allowlist in `harness/run`.
3. Document it in the table at the top of this file.

Nothing else in the repo needs to change — that is the point of the seam.
