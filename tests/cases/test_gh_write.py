"""gh-write denies merge/close and unknown verbs (fail-closed); honours caps
(item 2). DESIGN §4.6.

Most cases here need ZERO network: policy denials and cap hits are both
decided (and, for caps, applied) BEFORE gh-write ever calls the GitHub API
(bin-host/gh-write's plan_verb / check_and_apply), so the real mediator binary
is exercised without a fake server for those. The one case that must reach a
real api() call uses tests/lib/fakegh.py's deliberate "issue number 404 means
not-found" sentinel so even that stays on loopback and fails fast (no retry
backoff — 404 is not one of lib/gh_api's retryable statuses).
"""

import datetime
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import testutil  # noqa: E402
from fakegh import FakeGitHub  # noqa: E402
import yaml  # noqa: E402  (PyYAML — already a fleet-wide dependency, DESIGN)

GH_WRITE = os.path.join(testutil.BIN_HOST, "gh-write")


def real_caps():
    with open(os.path.join(testutil.POLICY, "caps.yaml"), encoding="utf-8") as fh:
        return yaml.safe_load(fh)


class TestGhWriteDenyAndCaps(testutil.TempDirCase):
    def gh_write(self, verb, payload, extra_args=None, env=None):
        argv = [sys.executable, GH_WRITE, verb, "--stdin-json",
                "--repo", "EpiAware/CensoredDistributions.jl", "--job-id", "gw-test"]
        argv += extra_args or []
        return testutil.run(argv, env=env or testutil.gh_write_env(self.ea_root()),
                            input_text=json.dumps(payload))

    # --- denies (DESIGN §4.6: merge/close/lock/etc are ALWAYS refused) -----

    def test_denies_pr_merge(self):
        proc = self.gh_write("pr.merge", {"number": 1})
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertIn("DENIED", proc.stderr)

    def test_denies_issue_close(self):
        proc = self.gh_write("issue.close", {"number": 1})
        self.assertEqual(proc.returncode, 4, proc.stderr)

    def test_denies_issue_lock(self):
        proc = self.gh_write("issue.lock", {"number": 1})
        self.assertEqual(proc.returncode, 4, proc.stderr)

    def test_denies_comment_delete(self):
        proc = self.gh_write("comment.delete", {"comment_id": 1})
        self.assertEqual(proc.returncode, 4, proc.stderr)

    def test_fails_closed_on_unknown_verb(self):
        # NOT in DENY_VERBS either — the point of "fail closed": anything not
        # explicitly on the allow-list is refused, not merely anything denied.
        proc = self.gh_write("issue.transmogrify", {"number": 1})
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertIn("not in the allow-list", proc.stderr)

    # --- caps (DESIGN §4.6 policy/caps.yaml; a cap hit is a clean stop) -----

    def test_labels_applied_per_night_cap_hit_is_clean_stop(self):
        cap = real_caps()["per_night"]["labels_applied"]
        # one label.add call whose labels[] alone exceeds the whole night's
        # cap: charges are computed and checked BEFORE any mutation, so this
        # needs no fake server and burns no real cap headroom elsewhere.
        labels = ["ea:x%d" % i for i in range(cap + 1)]
        proc = self.gh_write("label.add", {"number": 1, "labels": labels})
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("cap hit", proc.stderr)

    def test_a_preseeded_counter_is_honoured_immediately(self):
        # Simulates "earlier tonight the fleet already applied `cap` labels":
        # the very next call, however small, must be a clean cap-hit stop —
        # never a silent overflow (DESIGN §4.6) — with NO mutation attempted.
        cap = real_caps()["per_night"]["labels_applied"]
        root = self.ea_root()
        day = datetime.date.today().isoformat()
        counters_path = os.path.join(root, "state", "caps", "%s.json" % day)
        testutil.write_json(counters_path, {"night:labels_applied": cap})
        proc = self.gh_write("label.add", {"number": 1, "labels": ["ea:x"]},
                             env=testutil.gh_write_env(root))
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("cap hit", proc.stderr)

    def test_within_cap_reaches_the_real_api_call(self):
        # A within-cap label.add DOES get past planning and cap-checking to a
        # real api() call. Point it at issue 404 — fakegh's deliberate
        # not-found sentinel — so that call fails fast and non-retryably
        # (5, "API error"), proving it was neither denied (4) nor cap-hit (3),
        # entirely over loopback.
        with FakeGitHub(testutil.load_fixture("github-state.json")) as gh:
            proc = self.gh_write(
                "label.add", {"number": 404, "labels": ["ea:x"]},
                env=testutil.gh_write_env(self.ea_root(), api_base=gh.base_url))
        self.assertEqual(proc.returncode, 5, proc.stderr)
        self.assertIn("API error", proc.stderr)

    # --- label allow-list (ea:* always allowed; else the configured set) ----

    def test_rejects_a_label_outside_the_allowed_set(self):
        proc = self.gh_write("label.add", {"number": 1, "labels": ["totally-made-up"]})
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertIn("not in ea:* namespace", proc.stderr)

    # --- dry-run: plans without ever mutating or hitting the network -------

    def test_dry_run_plans_without_network(self):
        proc = self.gh_write("label.add", {"number": 1, "labels": ["ea:triaged"]},
                             extra_args=["--dry-run"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plan = json.loads(proc.stdout)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["verb"], "label.add")


if __name__ == "__main__":
    unittest.main()
