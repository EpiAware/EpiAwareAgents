"""50-implement's difficulty ramp is POLICY-CONTROLLED and opt-in (DESIGN §9 v3
"widen implement caps/difficulty").

Three things must hold:
  (a) the default policy/repos.yaml (no `implement_difficulty:` override, or an
      explicit `[easy]`) selects ONLY difficulty:easy issues — today's exact
      behaviour, unchanged;
  (b) a repo (or fleet-wide default) widened to `[easy, medium]` also selects
      difficulty:medium issues, but never difficulty:hard;
  (c) widening the difficulty set does NOT widen what the review-debt gate or
      the circuit breaker allow through — both still stop the run before a
      single container would ever be spawned, regardless of how far the
      difficulty ramp has been turned up.

(a)/(b) exercise jobs/50-implement/implement.py's `select` against a fake
GitHub (tests/lib/fakegh.py), matching tests/cases/test_selectors.py's style.
(c) runs the REAL jobs/50-implement/run.sh far enough to hit the breaker check
and the review-debt preflight, with a stub token broker standing in for
bin-host/ea-token (the documented test seam: EA_SUDO="" + EA_TOKEN_BROKER,
see jobs/_lib.sh's ea_mint_token) — it never reaches ea-spawn, so no
model/network/Docker is ever touched.
"""

import importlib.util
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import testutil  # noqa: E402
from fakegh import FakeGitHub  # noqa: E402

IMPLEMENT_PY = os.path.join(testutil.JOBS, "50-implement", "implement.py")
RUN_SH = os.path.join(testutil.JOBS, "50-implement", "run.sh")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


IMPLEMENT = _load("implement_difficulty_mod", IMPLEMENT_PY)


# ---------------------------------------------------------------------------
# (a)/(b), unit level: allowed_difficulties()/effort_for() read policy/
# repos.yaml directly (same EA_REPOS_CONFIG env var jobs/_lib.sh honours), so
# they can be exercised in-process with no subprocess/network at all.
# ---------------------------------------------------------------------------

class TestAllowedDifficultyPolicy(testutil.TempDirCase):
    def setUp(self):
        super().setUp()
        self._prior = os.environ.get("EA_REPOS_CONFIG")

    def tearDown(self):
        if self._prior is None:
            os.environ.pop("EA_REPOS_CONFIG", None)
        else:
            os.environ["EA_REPOS_CONFIG"] = self._prior
        super().tearDown()

    def write_policy(self, text):
        path = self.tmp("repos.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.environ["EA_REPOS_CONFIG"] = path
        return path

    def test_default_policy_is_easy_only(self):
        # (a) no implement_difficulty key at all -> today's exact behaviour.
        self.write_policy("defaults:\n  tier: triage\nrepos:\n  - name: EpiAware/CensoredDistributions.jl\n")
        self.assertEqual(IMPLEMENT.allowed_difficulties("EpiAware/CensoredDistributions.jl"), {"easy"})

    def test_missing_policy_file_fails_closed_to_easy(self):
        os.environ["EA_REPOS_CONFIG"] = self.tmp("does-not-exist.yaml")
        self.assertEqual(IMPLEMENT.allowed_difficulties("EpiAware/CensoredDistributions.jl"), {"easy"})

    def test_fleet_wide_widen_applies_to_every_repo(self):
        # (b) a fleet-wide widen is visible to every repo that does not override it.
        self.write_policy(
            "defaults:\n  tier: triage\n  implement_difficulty: [easy, medium]\n"
            "repos:\n  - name: EpiAware/CensoredDistributions.jl\n  - name: EpiAware/ScoringRules.jl\n")
        self.assertEqual(IMPLEMENT.allowed_difficulties("EpiAware/CensoredDistributions.jl"),
                         {"easy", "medium"})
        self.assertEqual(IMPLEMENT.allowed_difficulties("EpiAware/ScoringRules.jl"),
                         {"easy", "medium"})

    def test_per_repo_override_replaces_not_merges(self):
        self.write_policy(
            "defaults:\n  tier: triage\n  implement_difficulty: [easy]\n"
            "repos:\n"
            "  - name: EpiAware/CensoredDistributions.jl\n    implement_difficulty: [easy, medium, hard]\n"
            "  - name: EpiAware/ScoringRules.jl\n")
        self.assertEqual(IMPLEMENT.allowed_difficulties("EpiAware/CensoredDistributions.jl"),
                         {"easy", "medium", "hard"})
        # widening ONE repo must not leak to a repo that did not opt in.
        self.assertEqual(IMPLEMENT.allowed_difficulties("EpiAware/ScoringRules.jl"),
                         {"easy"})

    def test_invalid_values_fail_closed_to_easy(self):
        self.write_policy(
            "defaults:\n  tier: triage\n  implement_difficulty: [nonsense, 42]\n"
            "repos:\n  - name: EpiAware/CensoredDistributions.jl\n")
        self.assertEqual(IMPLEMENT.allowed_difficulties("EpiAware/CensoredDistributions.jl"), {"easy"})

    def test_effort_scales_with_difficulty_and_stays_bounded(self):
        # medium/hard get bounded headroom; a bad edit is CLAMPED, not honoured.
        self.write_policy(
            "defaults:\n  tier: triage\n  implement_difficulty: [easy, medium, hard]\n"
            "  implement_effort:\n"
            "    medium: {max_turns: 120, timeout_s: 6000}\n"
            "    hard: {max_turns: 999999, timeout_s: 999999}\n"
            "repos:\n  - name: EpiAware/CensoredDistributions.jl\n")
        self.assertEqual(IMPLEMENT.effort_for("EpiAware/CensoredDistributions.jl", "easy"), (80, 3600))
        self.assertEqual(IMPLEMENT.effort_for("EpiAware/CensoredDistributions.jl", "medium"), (120, 6000))
        turns, timeout_s = IMPLEMENT.effort_for("EpiAware/CensoredDistributions.jl", "hard")
        self.assertEqual(turns, IMPLEMENT.EFFORT_MAX_TURNS_CEILING)
        self.assertEqual(timeout_s, IMPLEMENT.EFFORT_TIMEOUT_CEILING_S)


# ---------------------------------------------------------------------------
# (a)/(b), selector level: the REAL `implement.py select` against fakegh.
# ---------------------------------------------------------------------------

def _issue(number, labels):
    return {"number": number, "labels": [{"name": lb} for lb in labels],
            "user": {"login": "alice"}, "title": "issue %d" % number}


FIXTURE_ISSUES = [
    _issue(101, ["ea:designed", "difficulty:easy"]),
    _issue(102, ["ea:designed", "difficulty:medium"]),
    _issue(103, ["ea:designed", "difficulty:hard"]),
    # in-progress: never selected, whatever the difficulty ramp allows.
    _issue(104, ["ea:designed", "difficulty:easy", "ea:in-progress"]),
]


class TestSelectHonoursDifficultyRamp(testutil.TempDirCase):
    def setUp(self):
        super().setUp()
        state = {"users": {}, "repos": {"EpiAware/CensoredDistributions.jl": {
            "id": 1, "default_branch": "main", "contents": {},
            "issues": FIXTURE_ISSUES, "issue_comments": [], "pulls": [],
        }}}
        self.gh = FakeGitHub(state)
        self.gh.__enter__()
        self.ea_root_dir = self.ea_root()

    def tearDown(self):
        self.gh.__exit__(None, None, None)
        super().tearDown()

    def write_policy(self, implement_difficulty):
        path = self.tmp("repos.yaml")
        body = "defaults:\n  tier: triage\n"
        if implement_difficulty is not None:
            body += "  implement_difficulty: [%s]\n" % ", ".join(implement_difficulty)
        body += "repos:\n  - name: EpiAware/CensoredDistributions.jl\n"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        return path

    def select(self, repos_yaml):
        state_dir = self.tmp("impl-state")
        os.makedirs(state_dir, exist_ok=True)
        env = testutil.gh_write_env(
            self.ea_root_dir, api_base=self.gh.base_url,
            REPO_ROOT=testutil.REPO_ROOT, EA_REPOS_CONFIG=repos_yaml)
        proc = testutil.run(
            [sys.executable, IMPLEMENT_PY, "select", "--repo", "EpiAware/CensoredDistributions.jl",
             "--state-dir", state_dir, "--job-id", "t1", "--max", "10"],
            env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_default_config_selects_only_easy(self):
        out = self.select(self.write_policy(None))
        self.assertEqual(out["selected"], [101])
        self.assertEqual(out["allowed_difficulty"], ["easy"])

    def test_widened_config_also_selects_medium_never_hard(self):
        out = self.select(self.write_policy(["easy", "medium"]))
        self.assertEqual(sorted(out["selected"]), [101, 102])
        self.assertNotIn(103, out["selected"])
        self.assertEqual(out["allowed_difficulty"], ["easy", "medium"])

    def test_fully_ramped_config_selects_all_three(self):
        out = self.select(self.write_policy(["easy", "medium", "hard"]))
        self.assertEqual(sorted(out["selected"]), [101, 102, 103])

    def test_in_progress_issue_excluded_regardless_of_difficulty(self):
        out = self.select(self.write_policy(["easy", "medium", "hard"]))
        self.assertNotIn(104, out["selected"])


# ---------------------------------------------------------------------------
# (c): the review-debt gate and the circuit breaker still stop the run BEFORE
# any container is spawned, even with the difficulty ramp fully turned up.
# ---------------------------------------------------------------------------

TOKEN_BROKER_STUB = """#!/usr/bin/env bash
# Test stand-in for bin-host/ea-token (DESIGN §3.3): ignores its args and
# prints a fixed, obviously-fake token. jobs/_lib.sh's ea_mint_token calls
# this directly when EA_SUDO="" (the documented test seam).
set -euo pipefail
echo "test-dummy-token"
"""


class TestGatesRegardlessOfDifficulty(testutil.TempDirCase):
    def setUp(self):
        super().setUp()
        self.root = self.ea_root()
        broker = self.tmp("token-broker.sh")
        with open(broker, "w", encoding="utf-8") as fh:
            fh.write(TOKEN_BROKER_STUB)
        os.chmod(broker, 0o755)
        self.broker = broker

    def fully_ramped_policy(self):
        path = self.tmp("repos.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "defaults:\n  tier: triage\n"
                "  implement_difficulty: [easy, medium, hard]\n"
                "repos:\n  - name: EpiAware/CensoredDistributions.jl\n")
        return path

    def run_env(self, **over):
        env = testutil.base_env(
            EA_ROOT=self.root, REPO_ROOT=testutil.REPO_ROOT,
            EA_REPOS_CONFIG=self.fully_ramped_policy(),
            EA_SUDO="", EA_TOKEN_BROKER=self.broker,
            EA_IMPL_IGNORE_WINDOW="1",
        )
        env.update(over)
        return env

    def test_breaker_paused_skips_before_selecting_anything(self):
        testutil.write_json(os.path.join(self.root, "state", "budget.json"),
                            {"actions": {"implementation_paused": True}})
        proc = testutil.run(["bash", RUN_SH], env=self.run_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("circuit breaker: implementation paused", proc.stderr)
        # never even got to computing review debt -- the breaker fires first,
        # regardless of how widely difficulty is configured.
        self.assertNotIn("review debt", proc.stderr)

    def test_review_debt_over_limit_skips_before_any_container_spawns(self):
        # 4 open agent PRs, default gate is 3 -> throttled, whatever difficulty
        # the fully-ramped policy above would otherwise allow.
        state = {"users": {}, "repos": {"EpiAware/CensoredDistributions.jl": {
            "id": 1, "default_branch": "main", "contents": {}, "issues": [],
            "issue_comments": [],
            "pulls": [
                {"number": n, "draft": False,
                 "head": {"ref": "epiaware-agent/implement/%d" % n}, "labels": []}
                for n in (1, 2, 3, 4)
            ],
        }}}
        with FakeGitHub(state) as gh:
            proc = testutil.run(
                ["bash", RUN_SH], env=self.run_env(EA_GH_API_BASE=gh.base_url))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("review debt", proc.stderr)
        self.assertIn("over limit", proc.stderr)
        # the throttle fired before ea-spawn would ever have been invoked.
        self.assertNotIn("ea-spawn", proc.stderr)


if __name__ == "__main__":
    unittest.main()
