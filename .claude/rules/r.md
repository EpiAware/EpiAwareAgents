---
paths:
  - "**/*.R"
  - "**/*.r"
  - "**/DESCRIPTION"
  - "**/NAMESPACE"
  - "**/man/**"
  - "**/tests/**"
---

# R package conventions (org-authoritative for R work)

Loaded only when the change touches R files. Authoritative for style.

- **Follow the package's existing style.** Most org packages use the tidyverse
  style guide; match what the repo already does rather than imposing a new one.
  Do not reformat unrelated code.
- **Documentation is roxygen2.** Edit the roxygen block above a function, not
  `man/*.Rd` by hand; regenerated docs come from `devtools::document()`. Keep
  `@param`/`@return`/`@examples` accurate for any signature you change.
- **`NAMESPACE` and `DESCRIPTION` are generated / curated.** Do not hand-edit
  `NAMESPACE`; let roxygen manage exports. Add a dependency to `DESCRIPTION`
  only when the design record calls for it.
- **Tests are `testthat`.** Add or update tests under `tests/testthat/` with any
  behavioural change; the goal is an `R CMD check` that stays clean (0 errors,
  0 warnings, no new notes).
- **Scope discipline.** Only the files the design record declares (CLAUDE.md
  hard rule 7). No incidental refactors.
