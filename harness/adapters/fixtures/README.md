# Mock adapter fixtures

Canned `.ea-result.json` records replayed by `harness/adapters/mock` so the
whole pipeline runs in CI and local dry-runs with **zero model calls**
(DESIGN §8, `harness/INTERFACE.md` §5).

## How one is chosen

`adapters/mock` resolves a fixture in this order (first hit wins):

1. `$EA_MOCK_FIXTURE` — an explicit path.
2. `$EA_MOCK_FIXTURES/<JOB_KIND>.<EA_ROLE>.json`
3. `$EA_MOCK_FIXTURES/<JOB_KIND>.json`
4. `$EA_MOCK_FIXTURES/default.json`
5. a synthesized `status: ok` result if none of the above exist.

`$EA_MOCK_FIXTURES` defaults to this directory.

## Fixture format

A fixture is a `.ea-result.json` document (schema in `INTERFACE.md` §2). Three
conveniences for tests:

- An optional top-level integer `"_exit"` **forces** the adapter's exit code
  (use it to exercise the `fail` / `stuck` / harness-error paths). It is
  stripped before the file is written, so the emitted result stays schema-clean.
- If `"_exit"` is absent, the exit code is derived from `status`
  (`ok` → 0, `fail`/`stuck` → 10).
- An optional top-level object `"_output"` seeds `.ea-output.json` — the
  schema-constrained reader record (INTERFACE.md §1 `EA_OUTPUT_SCHEMA`) that
  `jobs/10-triage/triage.py`, `jobs/20-design/design.py`, and
  `jobs/30-mentions/mentions.py` (reader stage) read their decisions from. It is
  **only** written when the run set `$EA_OUTPUT_SCHEMA` to a readable schema
  file; the adapter validates `"_output"` against that schema first (a small
  stdlib-only JSON-Schema subset — type/enum/required/properties/
  additionalProperties/items/min-maxLength/min-maxItems/pattern/minimum/
  maximum/oneOf, which is everything the `jobs/*/schema.json` files use) and
  **fails loudly** (nonzero exit, nothing written) if it does not validate — a
  broken fixture must never be silently swallowed. `"_output"` is always
  stripped before `.ea-result.json` is written, whether or not it was used.
  A fixture with **no** `"_output"` key writes no `.ea-output.json` at all —
  the existing, still-supported shape where a job's host half falls back to
  reading `label_applied`/`mention_handled`-style events out of
  `.ea-result.json` instead (see `triage.py`'s `decisions_from_result`).

The adapter also stamps `usage.tier` / `usage.auth_mode` from the run's env so a
static fixture stays consistent with how it was dispatched; this never changes
the job outcome.

## Files here

| File | Purpose |
|---|---|
| `default.json` | generic `ok` result — the last-resort fallback |
| `triage.reader.json` | a triage reader run, `_output` drives real label decisions end-to-end |
| `design.reader.json` | a design reader run, `_output` is a full design record |
| `mentions.reader.json` | a mentions reader run, `_output` is a request-classification record |
| `mentions.actor.json` | an authorized mention posting a status comment (events-only, no `_output`) |

Add more as `<job_kind>.<role>.json` (or `<job_kind>.json`) to cover new
pipeline paths. Include a `fail`/`stuck` variant with `"_exit"` when a test
needs the unhappy path. `tests/fixtures/` holds separate, test-only fixtures
(a fake GitHub-state document, `finish-job` manifests, …) — this directory is
for the mock **adapter** itself and is read by real job `run.sh` scripts too
when `EA_HARNESS=mock`.
