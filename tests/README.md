# tests/ — the EpiAwareAgents integration test suite

*DESIGN §8, `harness/INTERFACE.md` §5, PAIN-POINTS R-a.*

This is how the fleet's pipeline is trusted **without spending a token**: every
test here runs real repo scripts (`bin/`, `bin-host/`, `jobs/*.py`,
`harness/adapters/mock`, `deploy/reports-repo/site/build.py`) as subprocesses
against a hermetic, explicit environment.

- **Zero model calls.** Anything that would otherwise invoke the `claude` CLI
  goes through `harness/adapters/mock` (`EA_HARNESS=mock`), which replays a
  canned `.ea-result.json` (and, for reader jobs, `.ea-output.json`) from
  `harness/adapters/fixtures/`.
- **Zero real network.** The one thing that looks like "the internet" —
  `tests/lib/fakegh.py` — is a stdlib `http.server` bound to `127.0.0.1:0`
  (a random loopback port). Nothing here ever calls `api.github.com`,
  `anthropic.com`, or anything else off-box.
- **Zero host state touched.** Every test gets its own scratch `EA_ROOT`
  (`tests/lib/testutil.py`'s `TempDirCase.ea_root()`), its own scratch git
  mirrors, and an explicit subprocess environment that does **not** inherit
  the ambient process environment (so a dev sandbox's placeholder
  `GH_TOKEN`/proxy variables can never leak into what a test thinks the fleet
  configured).

## Running

```
tests/run-tests.sh                       # everything
tests/run-tests.sh cases.test_gh_write   # one module (python runner only)
```

`run-tests.sh` **detects** which runner to use: if `bats` is on `PATH` *and*
`tests/*.bats` files exist, it execs `bats` against them; otherwise it falls
back to `tests/runner.py`, a stdlib-only `unittest` runner. This repo's
dev/CI environment does not ship `bats`, so today that always means the Python
runner — see "Adding bats coverage later" below for the seam that keeps the
`bats` path real rather than aspirational.

Exit code: `0` all passed, `1` one or more failures, `2` usage/setup error
(same convention as the rest of the fleet's tooling).

## Layout

```
tests/
├── run-tests.sh          entrypoint (detects bats, else uses runner.py)
├── runner.py             stdlib unittest discovery + runner
├── lib/
│   ├── testutil.py       env/subprocess helpers, TempDirCase, bare-mirror builder
│   └── fakegh.py         a tiny fake GitHub REST server (loopback only)
├── fixtures/
│   └── github-state.json  example fake-GitHub-state document (users/repos/
│                          issues/comments) consumed by tests/lib/fakegh.py
└── cases/
    ├── test_mock_adapter.py       harness/adapters/mock itself (fixture
    │                              resolution, _exit, .ea-output.json + its
    │                              schema validation and loud-failure path)
    ├── test_selectors.py          jobs/10-triage/triage.py select+apply
    │                              against a fake GitHub, + ea_policy_repos()
    ├── test_gh_write.py           bin-host/gh-write: deny-list, fail-closed
    │                              unknown verbs, cap hits, label allow-list
    ├── test_finish_job.py         bin-host/finish-job: accepts an in-set
    │                              manifest, rejects out-of-set paths /
    │                              symlinks / oversized diffs / workflow files
    ├── test_redact_outbound.py    bin/redact-outbound blocks known secret
    │                              shapes and never echoes them
    ├── test_run_job.py            bin/run-job resolves the right prompt file
    │                              + schema.json per job-kind × role
    ├── test_report_pipeline.py    jobs/70-report/aggregate.py ->
    │                              deploy/reports-repo/site/build.py --validate
    ├── test_mentions_selftest.py  reuses bin/lib_mentions.py's own
    │                              authorization-table self-tests
    ├── test_claude_adapter_schema.py
    │                              how the REAL CLI is invoked — the one seam
    │                              the mock cannot see (see below)
    ├── test_repos_policy.py       policy/repos.yaml names repos that exist,
    │                              and authz actually resolves for each
    └── test_container_contract.py shared Julia depot wiring, writable-config
                                   redirects, and the separate setup budget
```

## The blind spot this suite had

Running every job through `harness/adapters/mock` is what makes the pipeline
testable for free, but it means **nothing here exercises how the real `claude`
CLI is invoked**. Three faults shipped in that one seam simultaneously — a
`--json-schema` given a path instead of inline JSON, a `$schema` ref the CLI
cannot resolve, and a `sed` expression that discarded the only error output — and
the suite was green throughout. Every reader-role job would have failed on its
first live run.

`test_claude_adapter_schema.py` closes that gap by putting a **fake `claude` on
PATH that records its own argv**, so the adapter's real argument shape is asserted
without a model call. When you add a flag to the adapter, assert it there.

The same reasoning drives `test_repos_policy.py` and
`test_container_contract.py`: both cover things that fail *silently* rather than
loudly. A repo list full of names that do not exist parses fine and selects
nothing; a shared depot that stops applying errors nowhere and just makes every
job three minutes slower.

`harness/adapters/fixtures/` (sibling to this directory, **not** under
`tests/`) is the mock **adapter's own** fixture set — it is what a real job's
`run.sh` reads when `EA_HARNESS=mock`, and `test_mock_adapter.py` /
`test_selectors.py` exercise it directly rather than duplicating it under
`tests/fixtures/`. `tests/fixtures/` holds test-only fixtures that have no
other home (right now: the fake GitHub state document).

## What each numbered requirement maps to

1. **Selectors pick the right items from fixture GitHub state** —
   `test_selectors.py` (real `triage.py` against `fakegh.py`) and its
   `ea_policy_repos()` sub-test.
2. **`gh-write` denies merge/close and unknown verbs (fail-closed); honours
   caps** — `test_gh_write.py`.
3. **`finish-job` accepts an in-set manifest and REJECTS out-of-set paths,
   symlinks, oversized diffs** — `test_finish_job.py` (also covers the
   `.github/workflows/**` denial and the `ea:large-change-ok` override).
4. **`redact-outbound` blocks a token** — `test_redact_outbound.py`.
5. **`run-job` resolves the right prompt/schema per kind+role** —
   `test_run_job.py`, including the harness-error paths (unknown kind,
   invalid role, no matching prompt file).
6. **`aggregate.py` → `build.py --validate` produces a valid daily record
   end-to-end** — `test_report_pipeline.py` (skips gracefully if the
   `jsonschema` package — an optional dependency of
   `deploy/reports-repo/site/`, not of the fleet's own jobs — is not
   installed).
7. **`poll-mentions` authorization table** — `test_mentions_selftest.py`,
   which runs `bin/lib_mentions.py`'s own `_selftest()` rather than
   re-deriving the authorization matrix, so there is exactly one place that
   table can drift.

## The mock adapter's `.ea-output.json` support (the main build item here)

`harness/adapters/mock` now writes **both** `.ea-result.json` and, when the
job asked for structured output (`$EA_OUTPUT_SCHEMA` set) *and* the resolved
fixture carries a top-level `"_output"` object, `.ea-output.json` — validated
against that schema with a small stdlib-only JSON-Schema-subset validator
before being written verbatim. See `harness/adapters/fixtures/README.md` for
the exact fixture format and `test_mock_adapter.py` for the full contract
(including the loud-failure path on a fixture that doesn't validate, and the
backward-compatible "no `_output`, no `.ea-output.json`" case for older
fixtures / event-only jobs like `mentions.actor.json`). This is what lets
`test_selectors.py` drive `triage.py`'s real `apply` step from a genuinely
schema-validated reader record instead of hand-writing one.

## Adding bats coverage later

Nothing here is bats-shaped on purpose: `run-tests.sh` already looks for
`tests/*.bats` and prefers `bats` when both it and at least one `.bats` file
are present. To add it, write `tests/*.bats` files against the same
`tests/lib/testutil.py`-style conventions (hermetic env, scratch `EA_ROOT`,
`tests/lib/fakegh.py` for anything GitHub-shaped) — no changes to
`run-tests.sh` are needed.

## Extending

- New job kind/role: add a case to `test_run_job.py`'s resolution table.
- New mutation verb in `gh-write`: add an allow/deny case to `test_gh_write.py`.
- New mock-driven reader job: add a `<kind>.<role>.json` fixture under
  `harness/adapters/fixtures/` (with an `"_output"` matching that job's
  `schema.json`) and a case in `test_mock_adapter.py`'s
  `test_shipped_reader_fixtures_validate_against_their_real_schemas`.
- New fake-GitHub route: extend `tests/lib/fakegh.py`'s `_Handler` — it is
  deliberately literal (regex-dispatched), not a general emulator.
