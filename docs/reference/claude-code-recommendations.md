# Claude Code / Anthropic official recommendations (snapshot: 2026-07-26)

This is a research snapshot of the current official Anthropic / Claude Code
documentation, gathered to ground the EpiAwareAgents design in documented
mechanisms rather than folklore. Re-verify against the linked docs before
relying on any detail — this file records what the docs said on the snapshot
date.

## 1. Headless / programmatic invocation

- Headless mode: `claude -p` with `--output-format json|stream-json`,
  `--json-schema` for validated structured output.
- Key control flags: `--model`, `--effort`, `--fallback-model`,
  `--permission-mode`, `--max-turns`, `--max-budget-usd`, `--session-id`,
  `--resume`, `--no-session-persistence`.
- The **Claude Agent SDK** (Python `claude-agent-sdk`, TypeScript
  `@anthropic-ai/claude-agent-sdk`) is now the documented recommendation for
  *production* automation; the CLI is fine for one-off/shell-scripted jobs.
  The SDK is self-hosted (a library), not a managed service.
- Docs: <https://code.claude.com/docs/en/cli-reference.md>,
  <https://code.claude.com/docs/en/agent-sdk/overview.md>

## 2. Project-scoped configuration (everything-in-repo)

Current layout, all shareable via git:

```
CLAUDE.md                    # project memory, target < 200 lines, @path imports
.claude/settings.json        # checked-in settings (permissions, sandbox, hooks)
.claude/settings.local.json  # gitignored local overrides
.claude/rules/*.md           # path-scoped rules (YAML `paths:` frontmatter)
.claude/skills/<name>/SKILL.md   # on-demand skills (preferred over commands)
.claude/agents/<name>.md     # subagents: description, prompt, tools, model
.claude/workflows/*.js       # saved orchestration scripts
```

- Skills are the preferred mechanism (commands `.claude/commands/` still work
  but are legacy). Skills load on demand; `disable-model-invocation: true`
  restricts to explicit invocation.
- Subagents can pin `model:` per agent — the native mechanism for
  high/mid/low model tiering.
- Docs: <https://code.claude.com/docs/en/memory.md>,
  <https://code.claude.com/docs/en/skills.md>,
  <https://code.claude.com/docs/en/sub-agents.md>

## 3. Hooks (deterministic guardrails)

- Events include `PreToolUse`, `PostToolUse`, `UserPromptSubmit`,
  `SessionStart`/`SessionEnd`, `Stop`, subagent/task events, and more.
- Hook types: command (shell, JSON stdin/stdout), http, mcp_tool, prompt, agent.
- Documented guardrail pattern: `PreToolUse` with `matcher: "Bash"` to block
  dangerous commands (force-push, default-branch push, out-of-scope paths).
  Hooks are deterministic enforcement — not overridable by model text, unlike
  CLAUDE.md instructions.
- Docs: <https://code.claude.com/docs/en/hooks.md>,
  <https://code.claude.com/docs/en/hooks-guide.md>

## 4. Sandboxing

- Claude Code ships **native OS-level bash sandboxing**: Seatbelt on macOS,
  bubblewrap + socat on Linux. Enabled via `/sandbox` or
  `settings.json` (`sandbox.enabled`, `failIfUnavailable`,
  `allowUnsandboxedCommands: false`).
- Filesystem: writes confined to working dir + session tmp by default;
  `filesystem.allowWrite` / `denyRead` / `denyWrite` configurable.
- Network: default-deny with prompts; `network.allowedDomains` allowlist;
  `network.tlsTerminate` enables credential masking.
- Credentials: `credentials.files` (deny reads of `~/.ssh`, `~/.aws`, …) and
  `credentials.envVars` with `"mode": "mask"` — the real token is replaced by
  a sentinel in the command and injected only for allowed hosts.
- `--dangerously-skip-permissions` is documented as containers-only and not
  recommended for CI; sandbox + auto-allow is the safer documented pattern.
- No official devcontainer is currently pushed by the docs; native sandbox is
  the primary recommendation. Container + native sandbox = defence in depth.
- Docs: <https://code.claude.com/docs/en/sandboxing.md>

## 5. Auth & subscription plans for automation  ⚠️ load-bearing

- Documented automation auth: `ANTHROPIC_API_KEY` (recommended) or a
  long-lived OAuth token via `claude setup-token` (`CLAUDE_CODE_OAUTH_TOKEN`).
- Docs state subscription (Max) login is **not** the supported path for
  headless automation, and third parties may not offer claude.ai login/rate
  limits for products built on the Agent SDK.
- Subscription rate limits: rolling 5-hour window + weekly cap, shared with
  Claude chat usage.
- Consequence for this project: nightly automation should budget on **metered
  API keys with a monthly spend cap**, not assume Max-plan coverage. See
  PAIN-POINTS.md.
- Docs: <https://code.claude.com/docs/en/authentication.md>,
  <https://code.claude.com/docs/en/costs.md>

## 6. GitHub integration

- Official `anthropics/claude-code-action@v1` (GA): @claude mentions +
  automated triggers; **API-key auth only** (secrets: `ANTHROPIC_API_KEY`);
  installs via `/install-github-app`. Can invoke in-repo skills.
- `gh` CLI is leaner than the GitHub MCP server for automation (less tool
  overhead); MCP is an option when richer structured access is wanted.
- Docs: <https://code.claude.com/docs/en/github-actions.md>

## 7. Model lineup & pricing (snapshot)

| Tier | Model | ID | $/MTok in/out | Role here |
|---|---|---|---|---|
| Top | Claude Fable 5 | `claude-fable-5` | 10 / 50 | not needed (cost) |
| High | Claude Opus 5 | `claude-opus-5` | 5 / 25 | design pass, escalation |
| Mid | Claude Sonnet 5 | `claude-sonnet-5` | 3 / 15 (intro 2 / 10 to Aug 31 2026) | implementation, review |
| Low | Claude Haiku 4.5 | `claude-haiku-4-5-20251001` | 1 / 5 | triage, tag-jobs, reports |

- Prompt caching ≈ −90% on repeated input; Batch API −50% (not usable for
  interactive agent loops, fine for offline summarisation).
- Docs: <https://platform.claude.com/docs/en/about-claude/models/overview>

## 8. Fleet-automation features

- **Workflows**: JavaScript orchestration scripts (`.claude/workflows/*.js`),
  up to 16 concurrent agents, 1000/run cap; good for multi-repo sweeps.
- **Scheduled tasks**: `/loop` (session-scoped), desktop scheduled tasks
  (machine-local, survive restart, cron syntax), cloud Routines (Anthropic
  infra, hourly minimum). For this project the host's own cron/systemd timers
  remain the harness-agnostic choice; desktop scheduled tasks are the
  Claude-native alternative.
- **Agent teams**: experimental (env-gated), ~7× token cost — not for v1.
- **Monitoring**: OpenTelemetry export of per-session token counts and tool
  activity — the documented mechanism for the usage ledger / circuit breaker.
- Docs: <https://code.claude.com/docs/en/workflows.md>,
  <https://code.claude.com/docs/en/scheduled-tasks.md>,
  <https://code.claude.com/docs/en/monitoring-usage.md>
