"""run-job resolves the right prompt/schema per kind+role (item 5).

bin/run-job's whole responsibility is: given JOB_KIND + EA_ROLE, find
jobs/[0-9][0-9]-<kind>/ by glob, pick the role-specific prompt file (falling
back to the generic prompt.md), export EA_SYSTEM_PROMPT/EA_OUTPUT_SCHEMA, and
exec harness/run (DESIGN §8, harness/INTERFACE.md). We test that resolution in
ISOLATION: point EA_HARNESS_ROOT at a scratch tree carrying a copy of each real
job dir's prompt/schema files plus a stub `harness/run` that just dumps the env
it received — no model call, no mock-adapter dependency, no network.
"""

import json
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import testutil  # noqa: E402

RUN_JOB = os.path.join(testutil.BIN, "run-job")

STUB_HARNESS_RUN = """#!/usr/bin/env bash
# Test stub for harness/run: run-job execs this with NO arguments (it only
# ever validates env and hands off, DESIGN §8), so the dump target travels via
# EA_TEST_DUMP rather than argv.
set -euo pipefail
python3 - <<'PY'
import json, os
json.dump({"EA_SYSTEM_PROMPT": os.environ.get("EA_SYSTEM_PROMPT", ""),
           "EA_OUTPUT_SCHEMA": os.environ.get("EA_OUTPUT_SCHEMA", "")},
          open(os.environ["EA_TEST_DUMP"], "w"))
PY
"""


class TestRunJobResolution(testutil.TempDirCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp("harness-root")
        os.makedirs(os.path.join(self.root, "harness"), exist_ok=True)
        # copy every real job dir's prompt*.md / schema.json (never the
        # run.sh/*.py — this test only exercises run-job's OWN resolution).
        for entry in sorted(os.listdir(testutil.JOBS)):
            src = os.path.join(testutil.JOBS, entry)
            if not os.path.isdir(src) or not entry[:2].isdigit():
                continue
            dst = os.path.join(self.root, "jobs", entry)
            os.makedirs(dst, exist_ok=True)
            for fn in os.listdir(src):
                if fn.endswith(".md") or fn == "schema.json":
                    shutil.copy(os.path.join(src, fn), os.path.join(dst, fn))
        stub = os.path.join(self.root, "harness", "run")
        with open(stub, "w", encoding="utf-8") as fh:
            fh.write(STUB_HARNESS_RUN)
        os.chmod(stub, 0o755)

    def run_job(self, kind, role):
        out = self.tmp("out-%s-%s.json" % (kind, role))
        env = testutil.base_env(EA_HARNESS_ROOT=self.root, EA_ROLE=role,
                                JOB_KIND=kind, EA_TIER="mid", EA_TEST_DUMP=out)
        return testutil.run([RUN_JOB, kind], env=env), out

    def assertResolved(self, kind, role, expect_prompt_suffix, expect_schema=True):
        proc, out = self.run_job(kind, role)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        dump = testutil.read_json(out)
        self.assertTrue(dump["EA_SYSTEM_PROMPT"].endswith(expect_prompt_suffix),
                        dump["EA_SYSTEM_PROMPT"])
        self.assertTrue(os.path.exists(dump["EA_SYSTEM_PROMPT"]))
        if expect_schema:
            self.assertTrue(dump["EA_OUTPUT_SCHEMA"].endswith("schema.json"))
            self.assertTrue(os.path.exists(dump["EA_OUTPUT_SCHEMA"]))
        else:
            self.assertEqual(dump["EA_OUTPUT_SCHEMA"], "")

    def test_triage_reader(self):
        self.assertResolved("triage", "reader", "10-triage/prompt.md")

    def test_design_reader_uses_reader_prompt(self):
        self.assertResolved("design", "reader", "20-design/reader-prompt.md")

    def test_mentions_reader_and_actor_pick_distinct_prompts(self):
        self.assertResolved("mentions", "reader", "30-mentions/reader-prompt.md")
        self.assertResolved("mentions", "actor", "30-mentions/actor-prompt.md")

    def test_unstick_actor_falls_back_to_generic_prompt(self):
        # 40-unstick ships only prompt.md (no actor-prompt.md) — actor must
        # fall back to the generic file, per run-job's candidate list.
        self.assertResolved("unstick", "actor", "40-unstick/prompt.md")

    def test_implement_actor_and_reviewer_pick_distinct_prompts(self):
        self.assertResolved("implement", "actor", "50-implement/actor-prompt.md")
        self.assertResolved("implement", "reviewer", "50-implement/review-prompt.md")

    def test_deps_actor(self):
        self.assertResolved("deps", "actor", "45-deps/actor-prompt.md")

    def test_retro_reader_falls_back_to_generic_prompt(self):
        self.assertResolved("retro", "reader", "55-retro/prompt.md")

    def test_escalate_actor(self):
        self.assertResolved("escalate", "actor", "60-escalate/actor-prompt.md")

    # --- error paths: harness-error (exit 20), never a silent no-op --------

    def test_unknown_job_kind_is_a_harness_error(self):
        env = testutil.base_env(EA_HARNESS_ROOT=self.root, EA_ROLE="reader",
                                JOB_KIND="doesnotexist", EA_TIER="mid")
        proc = testutil.run([RUN_JOB, "doesnotexist"], env=env)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("no job dir", proc.stderr)

    def test_invalid_role_is_a_harness_error(self):
        env = testutil.base_env(EA_HARNESS_ROOT=self.root, EA_ROLE="superuser",
                                JOB_KIND="triage", EA_TIER="mid")
        proc = testutil.run([RUN_JOB, "triage"], env=env)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("invalid EA_ROLE", proc.stderr)

    def test_role_with_no_matching_prompt_is_a_harness_error(self):
        # 70-report ships only narrative-prompt.md (no prompt.md / role
        # variants) — any run-job role must fail closed, not silently pick an
        # unrelated file.
        env = testutil.base_env(EA_HARNESS_ROOT=self.root, EA_ROLE="reader",
                                JOB_KIND="report", EA_TIER="mid")
        proc = testutil.run([RUN_JOB, "report"], env=env)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("no prompt file", proc.stderr)


if __name__ == "__main__":
    unittest.main()
