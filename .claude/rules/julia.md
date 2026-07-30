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

- **Never run `Pkg.update()`** outside the `45-deps` job. An implementation PR
  must not move dependency versions. Dependency bumps are a separate,
  `ea:deps`-labelled job, and in this org `dependabot` owns them for every
  package except `JuliaForIDM` (CompatHelper).
- **These packages do NOT track `Manifest.toml`.** Only `Project.toml` is
  committed, so `Pkg.instantiate()` resolves fresh every time. Never add a
  `Manifest.toml` to a PR — it pins the whole closure for every other
  contributor. (If you see one in a working tree it is a local artefact, and a
  stale one resolved by a different Julia minor will break the build outright.)
- **Build cost is shared, not free.** The container mounts a warm read-only
  depot, so `Pkg.instantiate()` is usually fast. If it is slow, that is a
  cold-depot signal worth reporting, not something to work around by skipping
  tests.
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
