"""Selectors pick the right items from fixture GitHub state (item 1).

Runs the REAL jobs/10-triage/triage.py select+apply flow, and jobs/_lib.sh's
ea_policy_repos helper, against a fake GitHub server (tests/lib/fakegh.py)
seeded from tests/fixtures/github-state.json. Zero network beyond loopback,
zero model calls (the reader's decision comes from the shipped mock fixture
harness/adapters/fixtures/triage.reader.json, replayed by the mock adapter).
"""

import hashlib
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import testutil  # noqa: E402
from fakegh import FakeGitHub  # noqa: E402

TRIAGE_PY = os.path.join(testutil.JOBS, "10-triage", "triage.py")
MOCK_ADAPTER = os.path.join(testutil.HARNESS, "adapters", "mock")
TRIAGE_SCHEMA = os.path.join(testutil.JOBS, "10-triage", "schema.json")


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TestTriageSelectors(testutil.TempDirCase):
    def setUp(self):
        super().setUp()
        self.state = testutil.load_fixture("github-state.json")
        self.gh = FakeGitHub(self.state)
        self.gh.__enter__()
        self.ea_root = self.ea_root()
        self.state_dir = self.tmp("triage-state")
        os.makedirs(os.path.join(self.state_dir, "seen"), exist_ok=True)

    def tearDown(self):
        self.gh.__exit__(None, None, None)
        super().tearDown()

    def env(self):
        return testutil.gh_write_env(
            self.ea_root, api_base=self.gh.base_url,
            REPO_ROOT=testutil.REPO_ROOT,
        )

    def seed_prior_triage_state(self, number, comments, body):
        """Pre-seed triage.py's own durable per-issue state (see
        jobs/10-triage/triage.py state_path/save_state) so issue `number` looks
        previously-triaged-but-now-stale, exercising the RE-TRIAGE selector
        path (DESIGN §5.3)."""
        tok = "EpiAware_CensoredDistributions.jl-%d" % number
        path = os.path.join(self.state_dir, "seen", tok + ".json")
        testutil.write_json(path, {"comments": comments, "body_sha256": sha(body)})

    def test_select_skips_terminal_and_retriggers_stale(self):
        # 812 was previously triaged with far fewer comments than it now has
        # (fixture: comments=6) -> stale -> re-triage clears ea:triaged and
        # re-selects it (RETRIGGER_NEW_COMMENTS default is 5).
        body_812 = self.state["repos"]["EpiAware/CensoredDistributions.jl"]["issues"][1]["body"]
        self.seed_prior_triage_state(812, comments=0, body=body_812)

        taskfile = self.tmp("task.json")
        proc = testutil.run(
            [sys.executable, TRIAGE_PY, "select",
             "--repo", "EpiAware/CensoredDistributions.jl", "--out-task", taskfile,
             "--state-dir", self.state_dir, "--job-id", "t1", "--max", "30"],
            env=self.env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sel = json.loads(proc.stdout)

        # 813 (ea:needs-human, terminal) must NEVER be selected.
        self.assertNotIn(813, sel["selected"])
        # 811 is fresh; 812 is stale-and-retriggered.
        self.assertEqual(sorted(sel["selected"]), [811, 812])
        self.assertEqual(sel["retriggered"], [812])

        task = testutil.read_json(taskfile)
        by_number = {it["number"]: it for it in task["issues"]}
        self.assertEqual(set(by_number), {811, 812})
        # code-ownership is host-computed from CODEOWNERS ("*  @seabbs"):
        # alice (811's author) is not a code owner; seabbs (812's author) is.
        self.assertFalse(by_number[811]["author_is_code_owner"])
        self.assertTrue(by_number[812]["author_is_code_owner"])
        # bodies reach the model only inside the untrusted-content envelope.
        self.assertIn("<untrusted-content", by_number[811]["enveloped"])
        self.assertIn("</untrusted-content>", by_number[811]["enveloped"])

        # the retrigger's label.remove already happened as a real (fake)
        # mutation, deterministically, before any model ran.
        removes = [m for m in self.gh.mutations if m["method"] == "DELETE"]
        self.assertEqual(len(removes), 1)
        self.assertIn("/issues/812/labels/", removes[0]["path"])

    def test_apply_applies_decisions_from_mock_reader_output(self):
        # 812 already carries ea:triaged in the fixture; without a prior-state
        # seed it reads as "nothing to compare against" and select() skips it
        # (DESIGN §5.3 only re-triages a KNOWN-stale issue). Seed a prior state
        # with far fewer comments so it is selected as stale, same as above.
        body_812 = self.state["repos"]["EpiAware/CensoredDistributions.jl"]["issues"][1]["body"]
        self.seed_prior_triage_state(812, comments=0, body=body_812)

        # 1. select
        taskfile = self.tmp("task.json")
        proc = testutil.run(
            [sys.executable, TRIAGE_PY, "select",
             "--repo", "EpiAware/CensoredDistributions.jl", "--out-task", taskfile,
             "--state-dir", self.state_dir, "--job-id", "t2", "--max", "30"],
            env=self.env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # 2. replay the SHIPPED mock fixture (no model call) to produce a real
        #    .ea-output.json the way run-job + the mock adapter would.
        workdir = self.tmp("workdir")
        os.makedirs(workdir, exist_ok=True)
        proc = testutil.run(
            [MOCK_ADAPTER],
            env=testutil.base_env(
                EA_WORKDIR=workdir, JOB_KIND="triage", EA_ROLE="reader",
                EA_OUTPUT_SCHEMA=TRIAGE_SCHEMA,
            ),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.exists(os.path.join(workdir, ".ea-output.json")))

        # 3. apply: every GitHub effect is host-code, gated on host-computed
        #    code-ownership, ea:triaged written LAST.
        proc = testutil.run(
            [sys.executable, TRIAGE_PY, "apply",
             "--repo", "EpiAware/CensoredDistributions.jl", "--task", taskfile,
             "--workdir", workdir, "--state-dir", self.state_dir,
             "--job-id", "t2"],
            env=self.env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        label_calls = [m for m in self.gh.mutations
                      if m["method"] == "POST" and m["path"].endswith("/labels")]

        def labels_for(number):
            prefix = "/repos/EpiAware/CensoredDistributions.jl/issues/%d/labels" % number
            return [m["body"]["labels"][0] for m in label_calls if m["path"] == prefix]

        # 811: difficulty:easy from the fixture, no design_wanted requested.
        self.assertEqual(labels_for(811), ["difficulty:easy", "ea:triaged"])
        # 812: difficulty:medium + design_wanted=true AND author IS a code
        # owner (seabbs) -> ea:design-wanted is granted; ea:triaged is last.
        self.assertEqual(labels_for(812),
                         ["difficulty:medium", "ea:design-wanted", "ea:triaged"])


class TestPolicyRepoSelector(testutil.TempDirCase):
    """ea_policy_repos() (jobs/_lib.sh) parses the fleet list deterministically
    — a repo not listed is never touched (DESIGN §2.2)."""

    def test_parses_repos_and_tiers(self):
        repos_yaml = self.tmp("repos.yaml")
        with open(repos_yaml, "w", encoding="utf-8") as fh:
            fh.write(
                "defaults:\n  tier: triage\n"
                "repos:\n"
                "  - name: EpiAware/CensoredDistributions.jl\n    tier: write\n"
                "  - name: EpiAware/ComposedDistributions.jl\n"
                "  - name: NotEpiAware/other\n"   # must be dropped (wrong org)
            )
        script = (
            "set -euo pipefail\n"
            "EA_ROOT=%s\n"
            "REPO_ROOT=%s\n"
            "EA_REPOS_CONFIG=%s\n"
            "export EA_ROOT REPO_ROOT EA_REPOS_CONFIG\n"
            ". %s\n"
            "ea_policy_repos\n"
        ) % (self.ea_root(), testutil.REPO_ROOT, repos_yaml,
             os.path.join(testutil.JOBS, "_lib.sh"))
        scriptfile = self.tmp("run.sh")
        with open(scriptfile, "w", encoding="utf-8") as fh:
            fh.write(script)
        proc = testutil.run(["bash", scriptfile], env=testutil.base_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        rows = {ln.split("\t")[0]: ln.split("\t")[1] for ln in lines}
        self.assertEqual(rows.get("EpiAware/CensoredDistributions.jl"), "write")
        self.assertEqual(rows.get("EpiAware/ComposedDistributions.jl"), "triage")
        self.assertNotIn("NotEpiAware/other", rows)


if __name__ == "__main__":
    unittest.main()
