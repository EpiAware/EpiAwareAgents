"""harness/adapters/mock: the mock adapter enhancement itself (DESIGN §8,
harness/INTERFACE.md §5, PAIN-POINTS R-a).

Covers: fixture resolution order, the "_exit" override, the synthesized
fallback when no fixture matches, and the NEW ".ea-output.json" behaviour —
schema validation of a fixture's "_output", the loud failure on a bad fixture,
and backward compatibility (no "_output" -> no .ea-output.json even when
EA_OUTPUT_SCHEMA is set).
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import testutil  # noqa: E402

MOCK_ADAPTER = os.path.join(testutil.HARNESS, "adapters", "mock")
TRIAGE_SCHEMA = os.path.join(testutil.JOBS, "10-triage", "schema.json")
DESIGN_SCHEMA = os.path.join(testutil.JOBS, "20-design", "schema.json")
MENTIONS_SCHEMA = os.path.join(testutil.JOBS, "30-mentions", "schema.json")
SHIPPED_FIXTURES = os.path.join(testutil.HARNESS, "adapters", "fixtures")


class TestMockAdapter(testutil.TempDirCase):
    def run_adapter(self, env):
        full_env = testutil.base_env(**env)
        return testutil.run([MOCK_ADAPTER], env=full_env)

    def result_path(self, workdir):
        return os.path.join(workdir, ".ea-result.json")

    def output_path(self, workdir):
        return os.path.join(workdir, ".ea-output.json")

    # --- fixture resolution (INTERFACE.md §5) -------------------------------

    def test_no_fixture_anywhere_synthesizes_ok(self):
        workdir = self.tmp("wd1")
        os.makedirs(workdir)
        proc = self.run_adapter({
            "EA_WORKDIR": workdir, "EA_MOCK_FIXTURES": self.tmp("empty-fixtures"),
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = testutil.read_json(self.result_path(workdir))
        self.assertEqual(result["status"], "ok")
        self.assertFalse(os.path.exists(self.output_path(workdir)))

    def test_explicit_fixture_wins_over_kind_role_lookup(self):
        workdir = self.tmp("wd2")
        os.makedirs(workdir)
        fixdir = self.tmp("fixtures2")
        os.makedirs(fixdir)
        testutil.write_json(os.path.join(fixdir, "triage.reader.json"),
                            {"status": "ok", "summary": "kind.role match"})
        explicit = self.tmp("explicit.json")
        testutil.write_json(explicit, {"status": "ok", "summary": "explicit wins"})
        proc = self.run_adapter({
            "EA_WORKDIR": workdir, "EA_MOCK_FIXTURES": fixdir,
            "EA_MOCK_FIXTURE": explicit, "JOB_KIND": "triage", "EA_ROLE": "reader",
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = testutil.read_json(self.result_path(workdir))
        self.assertEqual(result["summary"], "explicit wins")

    def test_kind_role_beats_kind_only_beats_default(self):
        workdir = self.tmp("wd3")
        os.makedirs(workdir)
        fixdir = self.tmp("fixtures3")
        os.makedirs(fixdir)
        testutil.write_json(os.path.join(fixdir, "default.json"),
                            {"status": "ok", "summary": "default"})
        testutil.write_json(os.path.join(fixdir, "triage.json"),
                            {"status": "ok", "summary": "kind-only"})
        testutil.write_json(os.path.join(fixdir, "triage.reader.json"),
                            {"status": "ok", "summary": "kind-and-role"})
        proc = self.run_adapter({
            "EA_WORKDIR": workdir, "EA_MOCK_FIXTURES": fixdir,
            "JOB_KIND": "triage", "EA_ROLE": "reader",
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(testutil.read_json(self.result_path(workdir))["summary"],
                         "kind-and-role")

    # --- "_exit" override (unhappy-path testing, INTERFACE.md §5) ----------

    def test_exit_override_forces_the_process_exit_code(self):
        workdir = self.tmp("wd4")
        os.makedirs(workdir)
        fixdir = self.tmp("fixtures4")
        os.makedirs(fixdir)
        testutil.write_json(os.path.join(fixdir, "unstick.actor.json"),
                            {"status": "ok", "summary": "forced stuck", "_exit": 30})
        proc = self.run_adapter({
            "EA_WORKDIR": workdir, "EA_MOCK_FIXTURES": fixdir,
            "JOB_KIND": "unstick", "EA_ROLE": "actor",
        })
        self.assertEqual(proc.returncode, 30, proc.stderr)
        result = testutil.read_json(self.result_path(workdir))
        self.assertNotIn("_exit", result)   # stripped before writing

    def test_fail_status_without_override_maps_to_exit_10(self):
        workdir = self.tmp("wd5")
        os.makedirs(workdir)
        fixture = self.tmp("f.json")
        testutil.write_json(fixture, {"status": "fail", "summary": "nope"})
        proc = self.run_adapter({"EA_WORKDIR": workdir, "EA_MOCK_FIXTURE": fixture})
        self.assertEqual(proc.returncode, 10, proc.stderr)

    # --- .ea-output.json: the reader-drives-real-jobs-end-to-end seam -------

    def test_output_written_and_validated_when_schema_set(self):
        workdir = self.tmp("wd6")
        os.makedirs(workdir)
        fixture = self.tmp("f.json")
        testutil.write_json(fixture, {
            "status": "ok", "summary": "classified",
            "_output": {"decisions": [{"number": 1, "difficulty": "easy"}]},
        })
        proc = self.run_adapter({
            "EA_WORKDIR": workdir, "EA_MOCK_FIXTURE": fixture,
            "EA_OUTPUT_SCHEMA": TRIAGE_SCHEMA,
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = testutil.read_json(self.output_path(workdir))
        self.assertEqual(output, {"decisions": [{"number": 1, "difficulty": "easy"}]})
        result = testutil.read_json(self.result_path(workdir))
        self.assertNotIn("_output", result)   # stripped from .ea-result.json too

    def test_invalid_output_fails_loudly_and_writes_nothing(self):
        workdir = self.tmp("wd7")
        os.makedirs(workdir)
        fixture = self.tmp("f.json")
        testutil.write_json(fixture, {
            "status": "ok", "summary": "bad decision",
            # "difficulty" must be easy|medium|hard — "invalid" violates the enum
            "_output": {"decisions": [{"number": 1, "difficulty": "invalid"}]},
        })
        proc = self.run_adapter({
            "EA_WORKDIR": workdir, "EA_MOCK_FIXTURE": fixture,
            "EA_OUTPUT_SCHEMA": TRIAGE_SCHEMA,
        })
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("fails EA_OUTPUT_SCHEMA", proc.stderr)
        self.assertFalse(os.path.exists(self.output_path(workdir)))
        self.assertFalse(os.path.exists(self.result_path(workdir)))

    def test_missing_required_field_fails_loudly(self):
        workdir = self.tmp("wd8")
        os.makedirs(workdir)
        fixture = self.tmp("f.json")
        # design schema requires problem/approach/declared_file_set/test_plan/difficulty
        testutil.write_json(fixture, {
            "status": "ok", "summary": "incomplete design",
            "_output": {"problem": "x"},
        })
        proc = self.run_adapter({
            "EA_WORKDIR": workdir, "EA_MOCK_FIXTURE": fixture,
            "EA_OUTPUT_SCHEMA": DESIGN_SCHEMA,
        })
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("missing required property", proc.stderr)

    def test_no_output_key_writes_no_ea_output_even_with_schema_set(self):
        # backward compatibility: a fixture that predates "_output" (or one
        # that only carries .ea-result.json events, like mentions.actor.json)
        # must keep working unchanged.
        workdir = self.tmp("wd9")
        os.makedirs(workdir)
        fixture = self.tmp("f.json")
        testutil.write_json(fixture, {
            "status": "ok", "summary": "events only",
            "events": [{"type": "label_applied", "number": 1, "label": "difficulty:easy"}],
        })
        proc = self.run_adapter({
            "EA_WORKDIR": workdir, "EA_MOCK_FIXTURE": fixture,
            "EA_OUTPUT_SCHEMA": TRIAGE_SCHEMA,
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(os.path.exists(self.output_path(workdir)))

    def test_output_without_schema_set_is_stripped_silently(self):
        workdir = self.tmp("wd10")
        os.makedirs(workdir)
        fixture = self.tmp("f.json")
        testutil.write_json(fixture, {
            "status": "ok", "summary": "has _output but no schema this run",
            "_output": {"decisions": []},
        })
        proc = self.run_adapter({"EA_WORKDIR": workdir, "EA_MOCK_FIXTURE": fixture})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(os.path.exists(self.output_path(workdir)))
        result = testutil.read_json(self.result_path(workdir))
        self.assertNotIn("_output", result)

    # --- the shipped fixtures themselves validate cleanly -------------------

    def test_shipped_reader_fixtures_validate_against_their_real_schemas(self):
        cases = [
            ("triage", "reader", TRIAGE_SCHEMA),
            ("design", "reader", DESIGN_SCHEMA),
            ("mentions", "reader", MENTIONS_SCHEMA),
        ]
        for kind, role, schema in cases:
            with self.subTest(kind=kind, role=role):
                workdir = self.tmp("wd-%s-%s" % (kind, role))
                os.makedirs(workdir)
                proc = self.run_adapter({
                    "EA_WORKDIR": workdir, "EA_MOCK_FIXTURES": SHIPPED_FIXTURES,
                    "JOB_KIND": kind, "EA_ROLE": role, "EA_OUTPUT_SCHEMA": schema,
                })
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(os.path.exists(self.output_path(workdir)))


if __name__ == "__main__":
    unittest.main()
