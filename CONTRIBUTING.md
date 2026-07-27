# Working with `@epiaware-agent`

`@epiaware-agent` is EpiAware's automated maintainer — a GitHub App that does
routine org upkeep (issue triage, design notes, small implementations, PR
unsticking, dependency bumps) on a schedule, under the identity
`epiaware-agent[bot]`. It is operated by [`@Seabbs`](https://github.com/Seabbs).

This document explains how to interact with it: the exact mention string, who
can direct it, how quickly it responds, what it will and won't do, and what a
refusal looks like. If the bot ever does something surprising, **mention
`@Seabbs`** — a human — in the thread.

---

## The exact mention string

To ask the bot to do something, mention it **exactly** as:

```
@epiaware-agent <what you want>
```

Notes that determine whether a mention is even seen:

- **Tag the bot in a comment, not the issue/PR body.** In v1 the bot acts only
  on mentions in **comments** (issue comments and PR review comments), which it
  can fully verify were not edited to launder a command. A mention in the
  original issue or PR *body* is not acted on. Open the issue, then add a
  comment that mentions the bot.
- The mention must be a **real mention** in the rendered comment. A mention
  inside a code span (`` `@epiaware-agent` ``), a fenced code block, or a
  blockquote is deliberately **ignored** — the bot parses Markdown and errs
  toward *not* firing.
- **Edited comments are ignored.** If a mention comment is edited after it was
  created, or its last editor is not its author, the bot will not act on it
  (this prevents laundering a command onto someone else's name). Post a fresh
  comment instead of editing an old one.
- Reactions (emoji) are acknowledgement only — they are never a command and
  never durable state.

Examples the bot recognises:

- `@epiaware-agent design` on an issue (by a code owner) — mark it for a design
  pass.
- `@epiaware-agent please take a look at the failing CI here` on an agent PR.

---

## Who is authorized

Authorization is decided **deterministically, before the bot runs**, from
**numeric GitHub user IDs** — not usernames (usernames can be renamed or
reused). You are authorized to direct the bot if **all** of these hold:

1. Your numeric ID is in `policy/authorized-users.yaml`, **or** you are a
   CODEOWNERS user / resolved member of an authorized team for the repo; and
2. you are **not** on the deny-list and **not** a `[bot]` account; and
3. your `author_association` on the **canonical org repo** (never a fork) is
   `OWNER` or `MEMBER`.

`@Seabbs` is always authorized. The effective set of authorized principals is
enumerated into the audit log and the daily report for review. Adding a
maintainer is a one-line PR to `policy/authorized-users.yaml` (numeric ID) or to
`CODEOWNERS`.

**Per-repo precondition:** the bot is only enabled on a repo once that repo has
CODEOWNERS **or** an explicit allowlist entry. On a repo with neither, the bot
stays silent by design (fail-closed) rather than guess who is in charge.

Authorization grants **scheduling** — the right to have the bot pick your
request up. It never grants elevated capability: an authorized request still runs
under the same tight tool profile, single-repo short-lived token, caps, push
guard, and hard rules as everything else.

---

## Latency: it polls, it doesn't stream

There is **no webhook**. The desktop *polls* GitHub on a schedule, so responses
are not instant:

- **07:00–23:00 (Europe/London):** mentions are discovered about every
  **15 minutes**.
- **Overnight (00:00–06:00):** discovery is hourly; **execution of substantive
  requests may be queued to the morning** so the heavy work packs into the
  overnight window.
- If the desktop is asleep or off, runs **catch up when it wakes** — a missed
  window means "later", not "never".

For an authorized substantive request the bot posts a **single status comment
that it edits in place**: first a claim (*"On it — result in ~30 min"*), or a
queue notice (*"Queued behind N; will run tonight"*), and finally either the
result or a one-line failure note flagged for `@Seabbs`'s morning report. Watch
that one comment rather than expecting several.

Throughput is capped to protect the human reviewer: a limited number of mention
jobs per day, a few per requester per day, and only a few substantive requests
per day (the rest queue with a status comment).

---

## What the bot will do

**Issues and design:**
- Triage new issues (apply `difficulty:easy|medium|hard` labels; flag
  `code-owner-review` or `ea:design-wanted` for issues needing design).
- Post structured **design records** (schema-constrained JSON + summary comment)
  on issues marked for design, confirming or overriding difficulty.

**Implementation:**
- Implement **small, already-designed changes** (`ea:designed ∧ difficulty:easy`);
  runs tests, submits for internal review, fixes issues, then opens a **draft PR
  only after its own internal review passes** — then marks it ready for a human
  to review.

**PR help:**
- Unstick its own and `@Seabbs`'s PRs with failing CI, merge conflicts, or
  unaddressed review feedback (>48h old, no recent edits). Also unsticks any PR
  a code owner explicitly labels **`ea:unstick`** — use this label to ask the
  bot to fix a PR you own.
- When reviewing, never rebuts a reviewer — fixes issues and posts one neutral
  summary; disagreement is flagged privately to `@Seabbs`.

**Maintenance:**
- Weekly dependency-bump PRs per repo (e.g., `Manifest.toml` or CompatHelper
  wrangling), labelled `ea:deps`.
- Weekly cross-package retrospective: clusters patterns seen in multiple repos,
  files issues on shared tooling/standards repos with evidence, suggests
  conventions fixes as PRs.
- Escalates stuck items (with persistent failures, merge conflicts that recur)
  by diagnosing and re-dispatching more focused attempts.

**Mentions:**
- Respond to authorized `@epiaware-agent` mentions within the limits above
  (cap on jobs/day, per-requester/day, substantive requests/day).

Everything it produces ends at a **pull request a human merges**.

## What the bot will *not* do

- **Never merge, approve, or auto-merge** a PR — yours or its own.
- **Never edit `.github/workflows/**`, `CODEOWNERS`, or CI trust.**
- **Never force-push** or delete branches outside `epiaware-agent/**`.
- **Never run or check out untrusted PR code** from outside authors (it may read
  and comment, never execute).
- **Never debate a reviewer.** In review it pushes fixes and posts one neutral
  summary; disagreement is escalated privately to `@Seabbs`, not argued in the
  thread.
- **Never act on commands from unauthorized users**, and **never** publicly
  accuse anyone of prompt injection.
- **Never post secrets or private host details.**

---

## What a refusal looks like

The bot never lectures and never accuses. Refusals are tiered by who you are:

- **Not an org member (outsider):** the mention is **silently ignored**. This is
  deliberate — it stops the bot being used as a privilege-probing oracle. If you
  are a legitimate contributor and got silence, mention `@Seabbs`; a human can
  add you to the allowlist in a one-line PR.
- **A verified org member who is not authorized:** you get **one polite canned
  reply**, rate-limited to **once per user per repo per 30 days**, pointing you
  at `@Seabbs`. You will not get a second reply within the window even if you ask
  again — that is the rate limit, not a fault.
- **An authorized request the bot cannot safely complete:** the status comment
  is edited to a **one-line, neutral reason**, and the item is flagged for
  `@Seabbs`'s morning report. No stack traces, no blame, no argument.

If you think a refusal is wrong, the right move is always the same: **mention
`@Seabbs`**. A human decides; the bot does not adjudicate its own authorization.

---

*Every comment from the bot carries the footer: "epiaware-agent is EpiAware's
automated maintainer — problems? mention @Seabbs." Seeing that footer is how you
know a comment really came from the App and not from someone quoting it.*
