---
paths:
  - "**/*.jl"
  - "**/Project.toml"
  - "**/Manifest.toml"
  - "**/JuliaProject.toml"
---

# Julia conventions (org-authoritative for `.jl` work)

These rules are loaded only when the change touches Julia files. They are
authoritative for style; CLAUDE.md's summary is orientation only.

- **Never run `Pkg.update()`** outside the `45-deps` job. Respect the checked-in
  `Manifest.toml` exactly — an implementation PR must not move dependency
  versions. Dependency bumps are a separate, `ea:deps`-labelled job.
- **Formatting is config-owned.** Apply the repo's own formatter settings
  (`.JuliaFormatter.toml` if present). Do not reformat lines you did not change;
  no whole-file reflows.
- **Public API is a contract.** Do not rename or remove exported names,
  change method signatures, or drop docstrings without the design record
  explicitly calling for it. Keep docstrings in sync with any signature you do
  change.
- **Tests travel with code.** A behavioural change adds or updates a
  `test/`-tree test; run the package test suite locally before proposing the
  change (reviewer role executes tests, DESIGN §8).
- **Scope discipline.** Touch only the files the design record declares
  (CLAUDE.md hard rule 7 / DESIGN §4.5). No "while I'm here" edits.
