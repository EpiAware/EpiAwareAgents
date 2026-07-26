---
name: epinow2-release
description: >
  The EpiNow2 release-preparation checklist, run ONLY when a code owner mentions
  the bot to prepare a release (e.g. "@epiaware-agent prepare release"). Prepares
  a release PR for a human to review and merge; never publishes and never merges.
  Use only for an authorized, code-owner release request on EpiNow2.
---

# EpiNow2 release preparation

A code-owner-triggered, human-merged release path (DESIGN §10 / PAIN-POINTS
P23). This skill prepares a **release PR** and stops; a human reviews and merges,
and publishing to CRAN is a human action outside the fleet.

## Preconditions (all must hold — else decline and raise an attention item)

- The request is an **authorized mention** from a **code owner** of
  `EpiAware/EpiNow2` (authorization decided deterministically upstream,
  DESIGN §5.4). Authorization grants scheduling, not elevated capability.
- The working tree is clean and CI is green on the base branch.

## What this skill prepares (in a fresh `epiaware-agent/release/<n>` branch)

1. **Version bump** in `DESCRIPTION` (`Version:`), following the requested
   semver level.
2. **NEWS.md** — move items from the development section under a new versioned
   heading; do not invent entries, summarise merged PRs since the last release.
3. **Roxygen docs** regenerated if code changed (`devtools::document()`), so
   `man/` and `NAMESPACE` are consistent.
4. **Checks** — run `R CMD check` (aim for 0/0/0) and record the result in the
   PR body. If checks are not clean, do NOT open the PR: leave the branch, link
   it from an attention item.

## Hard limits (this skill never crosses them)

- **Never** submit to CRAN, tag a release, create a GitHub release, or merge the
  PR. Every path ends at a PR a human merges (CLAUDE.md hard rule 1).
- **Never** edit `.github/workflows/**` or `CODEOWNERS`.
- Post exactly one neutral status comment; no debate (DESIGN §5.6).

## Output

Open a **draft** PR only after the internal review passes (DESIGN §5.7), labelled
`ea:waiting-on-human`, with the check summary in the body, and raise an
attention item `severity=review`.

<!-- TODO(v2): wire this to the mention actor's task-type schema and a
     release-scoped token once the write pipeline ships; v1 is read-mostly and
     will decline write actions. -->
