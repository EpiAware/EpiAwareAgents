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

A fixture is a `.ea-result.json` document (schema in `INTERFACE.md` §2). Two
conveniences for tests:

- An optional top-level integer `"_exit"` **forces** the adapter's exit code
  (use it to exercise the `fail` / `stuck` / harness-error paths). It is
  stripped before the file is written, so the emitted result stays schema-clean.
- If `"_exit"` is absent, the exit code is derived from `status`
  (`ok` → 0, `fail`/`stuck` → 10).

The adapter also stamps `usage.tier` / `usage.auth_mode` from the run's env so a
static fixture stays consistent with how it was dispatched; this never changes
the job outcome.

## Files here

| File | Purpose |
|---|---|
| `default.json` | generic `ok` result — the last-resort fallback |
| `triage.reader.json` | a silent triage run applying difficulty labels |
| `mentions.actor.json` | an authorized mention posting a status comment |

Add more as `<job_kind>.<role>.json` (or `<job_kind>.json`) to cover new
pipeline paths. Include a `fail`/`stuck` variant with `"_exit"` when a test
needs the unhappy path.
