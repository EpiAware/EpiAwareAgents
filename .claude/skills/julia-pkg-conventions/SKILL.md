---
name: julia-pkg-conventions
description: >
  EpiAware Julia package conventions and the routine mechanics of working in a
  Julia package (environments, Manifest discipline, formatting, tests, docs).
  Use when a task touches Julia (.jl) code, Project.toml/Manifest.toml, or a
  Julia package's tests or docs.
---

# Julia package conventions (EpiAware)

A skill loaded on demand for Julia work. It complements — does not replace — the
path-scoped rules in `.claude/rules/julia.md`, which are authoritative for
style. This skill is the "how to actually do it" companion.

## The non-negotiables (these are also hard rules)

- **`Manifest.toml` is frozen** except in the `45-deps` job. Never `Pkg.update()`
  during triage, design, implement, unstick, or a mention job. If a task seems
  to need a version bump, that is an `ea:deps` concern — raise it, do not do it.
- **Public API is a contract.** Exported names, method signatures, and
  docstrings change only when the design record says so.
- **Stay inside the declared file set** (CLAUDE.md hard rule 7).

## Working in the environment

- Activate the package environment before doing anything:
  `julia --project=. -e 'using Pkg; Pkg.instantiate()'`.
- Instantiate from the **existing** Manifest — never regenerate it.

## Formatting

- If `.JuliaFormatter.toml` exists, it is authoritative:
  `julia -e 'using JuliaFormatter; format(".")'` — but only over files you
  changed; do not reflow untouched files into the diff.

## Tests

- Run the suite before proposing a change:
  `julia --project=. -e 'using Pkg; Pkg.test()'`.
- A behavioural change adds/updates a test under `test/`. The reviewer role runs
  the suite independently before any PR opens (DESIGN §5.7).

## Docs

- Docstrings live above the method. If the package uses Documenter.jl, keep the
  docs building; do not introduce a new docs toolchain.

## When you are unsure

Do less. Emit an `observation` event (DESIGN §5.9) if you notice a cross-package
convention divergence — the weekly retro, not this job, acts on it.

<!-- TODO(v2): expand with per-package specifics (the composable-distributions module layout,
     preferred test tags) once the first designs surface concrete patterns. -->
