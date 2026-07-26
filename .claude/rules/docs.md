---
paths:
  - "**/*.md"
  - "**/*.qmd"
  - "**/*.Rmd"
  - "docs/**"
  - "**/vignettes/**"
---

# Documentation conventions

Loaded when the change touches docs/prose files.

- **Match the existing framework and tone.** Whatever the repo uses —
  Documenter.jl, pkgdown, Quarto, plain Markdown — keep to it. Do not introduce
  a new docs toolchain or restructure the site.
- **Small, focused edits.** Fix the thing the issue/design asks for; do not
  rewrite surrounding sections or "improve" unrelated prose.
- **Keep code examples runnable.** If you change an API, update every example
  and vignette that calls it so the docs still build and run.
- **Links stay internal-or-canonical.** Prefer links to `github.com/EpiAware/…`
  and the project's own docs; do not add tracking or third-party content links.
- **No secrets, no host paths.** Documentation is public; paths are
  `${EA_ROOT}`-relative placeholders only (CLAUDE.md hard rule 6).
