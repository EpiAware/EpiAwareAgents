"""finish-job accepts an in-set manifest and REJECTS out-of-set paths,
symlinks, and oversized diffs (item 3). DESIGN §4.5.

finish-job NEVER runs git against an attacker-controlled workspace — it only
ever touches a FRESH clone of a (trusted, host-owned) bare mirror. Tests build
that bare mirror themselves with a real `git` and push back onto it over a
`file://` remote (EA_GITHUB_BASE), which finish-job treats as a local remote
and so never needs a GitHub token — no network at all, real or fake.
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import testutil  # noqa: E402

FINISH_JOB = os.path.join(testutil.BIN_HOST, "finish-job")


class TestFinishJob(testutil.TempDirCase):
    def setUp(self):
        super().setUp()
        self.mirrors = self.tmp("mirrors")
        os.makedirs(self.mirrors, exist_ok=True)
        self.mirror = testutil.make_bare_mirror(
            self.mirrors,
            files={"R/estimate.R": "estimate <- function(x) {\n  x + 1\n}\n"},
            symlinks={"R/link.R": "/etc/passwd"},
        )
        self.declared = self.tmp("declared.txt")
        with open(self.declared, "w", encoding="utf-8") as fh:
            fh.write("R/estimate.R\nR/link.R\nR/newfile.R\n")
        self.workspace = self.tmp("workspace")
        os.makedirs(self.workspace, exist_ok=True)

    def env(self):
        return testutil.base_env(EA_GITHUB_BASE="file://" + self.mirrors,
                                 EA_ROOT=self.ea_root())

    def write_manifest(self, **manifest):
        testutil.write_json(os.path.join(self.workspace, ".ea-result.json"), manifest)

    def run_finish_job(self, extra_args=None, max_lines=400):
        argv = [sys.executable, FINISH_JOB,
                "--workspace", self.workspace, "--repo", "EpiAware/CensoredDistributions.jl",
                "--declared-files", self.declared, "--mirror", self.mirror,
                "--max-lines", str(max_lines)]
        argv += extra_args or []
        return testutil.run(argv, env=self.env())

    def clone_mirror(self):
        dest = self.tmp("verify-%d" % id(object()))
        proc = testutil.run(["git", "clone", "--quiet", self.mirror, dest],
                            env=testutil.base_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return dest

    # --- accepts an in-set manifest, pushes ---------------------------------

    def test_accepts_in_set_manifest_and_pushes(self):
        self.write_manifest(
            branch="epiaware-agent/implement/1", base="main",
            commit_message="fix: bump the estimate by one more",
            changed_files=[{"op": "upsert", "path": "R/estimate.R",
                            "content": "estimate <- function(x) {\n  x + 2\n}\n"}],
        )
        proc = self.run_finish_job()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "pushed")

        clone = self.clone_mirror()
        chk = testutil.run(["git", "-C", clone, "checkout", "-q",
                            "epiaware-agent/implement/1"], env=testutil.base_env())
        self.assertEqual(chk.returncode, 0, chk.stderr)
        with open(os.path.join(clone, "R", "estimate.R"), encoding="utf-8") as fh:
            self.assertIn("x + 2", fh.read())

    def test_accepts_a_new_declared_file(self):
        self.write_manifest(
            branch="epiaware-agent/implement/5", base="main",
            commit_message="test: add a regression test",
            changed_files=[{"op": "upsert", "path": "R/newfile.R",
                            "content": "# new file\n"}],
        )
        proc = self.run_finish_job()
        self.assertEqual(proc.returncode, 0, proc.stderr)

    # --- rejects: out-of-set path --------------------------------------------

    def test_rejects_path_outside_declared_set(self):
        self.write_manifest(
            branch="epiaware-agent/implement/2", base="main",
            commit_message="sneaky",
            changed_files=[{"op": "upsert", "path": "R/not-declared.R",
                            "content": "x <- 1\n"}],
        )
        proc = self.run_finish_job()
        self.assertEqual(proc.returncode, 10, proc.stderr)
        self.assertIn("not in the design's declared file set", proc.stderr)

    def test_rejects_workflow_files_even_if_declared(self):
        # normalize_relpath denies .github/workflows/** unconditionally
        # (DESIGN §4.5.2) — even a design that (wrongly) declared it.
        with open(self.declared, "a", encoding="utf-8") as fh:
            fh.write(".github/workflows/ci.yml\n")
        self.write_manifest(
            branch="epiaware-agent/implement/6", base="main", commit_message="x",
            changed_files=[{"op": "upsert", "path": ".github/workflows/ci.yml",
                            "content": "name: x\n"}],
        )
        proc = self.run_finish_job()
        self.assertEqual(proc.returncode, 10, proc.stderr)
        self.assertIn("workflow file denied", proc.stderr)

    # --- rejects: symlink ----------------------------------------------------

    def test_rejects_symlinked_target(self):
        self.write_manifest(
            branch="epiaware-agent/implement/3", base="main",
            commit_message="overwrite the symlink",
            changed_files=[{"op": "upsert", "path": "R/link.R",
                            "content": "not a symlink any more\n"}],
        )
        proc = self.run_finish_job()
        self.assertEqual(proc.returncode, 10, proc.stderr)
        self.assertIn("symlink", proc.stderr)

    # --- rejects: oversized diff ----------------------------------------------

    def test_rejects_oversized_diff_without_large_change_ok(self):
        big = "\n".join("line %d" % i for i in range(50)) + "\n"
        self.write_manifest(
            branch="epiaware-agent/implement/4", base="main",
            commit_message="a very large change",
            changed_files=[{"op": "upsert", "path": "R/estimate.R", "content": big}],
        )
        proc = self.run_finish_job(max_lines=5)
        self.assertEqual(proc.returncode, 10, proc.stderr)
        self.assertIn("exceeds", proc.stderr)

    def test_large_change_ok_flag_lifts_the_cap(self):
        big = "\n".join("line %d" % i for i in range(50)) + "\n"
        self.write_manifest(
            branch="epiaware-agent/implement/7", base="main",
            commit_message="a very large, human-approved change",
            changed_files=[{"op": "upsert", "path": "R/estimate.R", "content": big}],
        )
        proc = self.run_finish_job(extra_args=["--large-change-ok"], max_lines=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    # --- base == branch: pushing onto a PR's OWN head branch -----------------

    def test_pushes_when_base_equals_branch(self):
        # unstick/escalate push a fix onto the PR's existing head branch, so
        # base == branch. finish-job clones --branch base then must NOT try to
        # re-create that branch (integration-review BLOCKER-2). Create the branch
        # in the mirror first, then push a fix onto it with base == branch.
        branch = "epiaware-agent/unstick/5"
        # create the PR's head branch directly in the bare mirror (points at main)
        p = testutil.run(["git", "-C", self.mirror, "branch", branch, "main"],
                         env=testutil.base_env())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.write_manifest(
            branch=branch, base=branch,
            commit_message="fix: unstick failing CI on the PR's own branch",
            changed_files=[{"op": "upsert", "path": "R/estimate.R",
                            "content": "estimate <- function(x) {\n  x + 3\n}\n"}],
        )
        proc = self.run_finish_job()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "pushed")

        verify = self.clone_mirror()
        chk = testutil.run(["git", "-C", verify, "checkout", "-q", branch],
                           env=testutil.base_env())
        self.assertEqual(chk.returncode, 0, chk.stderr)
        with open(os.path.join(verify, "R", "estimate.R"), encoding="utf-8") as fh:
            self.assertIn("x + 3", fh.read())


if __name__ == "__main__":
    unittest.main()
