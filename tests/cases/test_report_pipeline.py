"""aggregate.py -> build.py --validate produces a valid daily record
end-to-end (item 6). DESIGN §6.1, §6.3, §6.5.

Drives the REAL bin/log-event -> jobs/70-report/aggregate.py pipeline (exactly
as jobs/70-report/run.sh does, minus the one narrative model call, which is
substituted here with a fixed {headline, bullets} the same way the shipped
job's own fallback path does), then validates the resulting record with the
REAL deploy/reports-repo/site/build.py --validate against the REAL schemas —
no rendering, no network. `jsonschema` is an optional dependency of that one
subtree (deploy/reports-repo/site/requirements.txt); if it is not installed
here this test skips rather than fails, matching build.py's own explicit
ImportError message.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import testutil  # noqa: E402

AGGREGATE = os.path.join(testutil.JOBS, "70-report", "aggregate.py")
BUILD = os.path.join(testutil.REPO_ROOT, "deploy", "reports-repo", "site", "build.py")
REAL_SCHEMA_DIR = os.path.join(testutil.REPO_ROOT, "deploy", "reports-repo",
                               "data", "schema")
LOG_EVENT = os.path.join(testutil.BIN, "log-event")


def _require_jsonschema():
    try:
        import jsonschema  # noqa: F401
    except ImportError:
        raise unittest.SkipTest(
            "jsonschema not installed (optional dep of deploy/reports-repo/site; "
            "see requirements.txt) — build.py --validate cannot run without it")


class TestReportPipeline(testutil.TempDirCase):
    def setUp(self):
        super().setUp()
        _require_jsonschema()
        self.ea_root_dir = self.ea_root()
        self.date = "2026-07-26"

    def log_event(self, etype, *pairs):
        env = testutil.base_env(EA_ROOT=self.ea_root_dir)
        proc = testutil.run([sys.executable, LOG_EVENT, etype, *pairs], env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def data_dir(self):
        d = self.tmp("reports-data", "data")
        schema_dir = os.path.join(d, "schema")
        os.makedirs(schema_dir, exist_ok=True)
        for name in ("daily", "period", "attention", "observation"):
            src = os.path.join(REAL_SCHEMA_DIR, "%s.schema.json" % name)
            with open(src, encoding="utf-8") as fh:
                text = fh.read()
            with open(os.path.join(schema_dir, "%s.schema.json" % name), "w",
                      encoding="utf-8") as fh:
                fh.write(text)
        return d

    def build_and_validate(self, data_dir):
        return testutil.run([sys.executable, BUILD, "--data-dir", data_dir,
                             "--validate"], env=testutil.base_env())

    def test_a_realistic_night_produces_a_schema_valid_daily_record(self):
        self.log_event("job_started", "job=triage", "run_id=r1")
        self.log_event("job_finished", "job=triage", "run_id=r1")
        self.log_event("issue_triaged", "repo=EpiAware/CensoredDistributions.jl", "number=811")
        self.log_event("label_applied", "repo=EpiAware/CensoredDistributions.jl", "number=811",
                       "label=difficulty:easy")
        self.log_event("pr_ready", "repo=EpiAware/CensoredDistributions.jl", "number=42",
                       "url=https://github.com/EpiAware/CensoredDistributions.jl/pull/42",
                       "summary=Fix the smoothing window")
        self.log_event("usage_sample", "tier=mid", "api_equiv_usd=1.23", "run_id=r1")

        base = self.tmp("base.json")
        env = testutil.base_env()
        proc = testutil.run(
            [sys.executable, AGGREGATE,
             "--events-dir", os.path.join(self.ea_root_dir, "state", "events"),
             "--date", self.date, "--out", base],
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        record = testutil.read_json(base)
        self.assertTrue(record.pop("_needs_you"))   # a pr_ready is present
        record["narrative"] = {"headline": "1 PR ready for review.", "bullets": []}
        record["fallback_narrative"] = False

        data_dir = self.data_dir()
        daily_path = os.path.join(data_dir, "daily", "2026", "%s.json" % self.date)
        testutil.write_json(daily_path, record)

        proc = self.build_and_validate(data_dir)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("all records valid", proc.stderr)

    def test_a_quiet_night_is_also_a_valid_record(self):
        # no events at all: aggregate.py must still produce a complete,
        # publishable record (DESIGN §6.1 "the site always ships").
        base = self.tmp("base.json")
        proc = testutil.run(
            [sys.executable, AGGREGATE,
             "--events-dir", os.path.join(self.ea_root_dir, "state", "events"),
             "--date", self.date, "--out", base],
            env=testutil.base_env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        record = testutil.read_json(base)
        self.assertFalse(record.pop("_needs_you"))
        record["narrative"] = {"headline": "Nothing new needs you today.", "bullets": []}
        record["fallback_narrative"] = False

        data_dir = self.data_dir()
        testutil.write_json(
            os.path.join(data_dir, "daily", "2026", "%s.json" % self.date), record)
        proc = self.build_and_validate(data_dir)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_build_fails_loudly_on_a_non_org_url(self):
        # the renderer-as-security-boundary check (DESIGN §6.5): every url
        # must match ^https://github.com/EpiAware/ or the build fails.
        base = self.tmp("base.json")
        testutil.run(
            [sys.executable, AGGREGATE,
             "--events-dir", os.path.join(self.ea_root_dir, "state", "events"),
             "--date", self.date, "--out", base],
            env=testutil.base_env(),
        )
        record = testutil.read_json(base)
        record.pop("_needs_you", None)
        record["narrative"] = {"headline": "x", "bullets": []}
        record["fallback_narrative"] = False
        record["actions"] = [{"type": "pr_ready", "repo": "EpiAware/CensoredDistributions.jl",
                              "number": 1, "url": "https://evil.example/pwned",
                              "summary": "x"}]

        data_dir = self.data_dir()
        testutil.write_json(
            os.path.join(data_dir, "daily", "2026", "%s.json" % self.date), record)
        proc = self.build_and_validate(data_dir)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("non-EpiAware url", proc.stderr)


if __name__ == "__main__":
    unittest.main()
