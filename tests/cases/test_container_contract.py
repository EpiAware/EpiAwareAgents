"""tests/cases/test_container_contract.py — pin the container contract that makes
Julia work: the shared depot, the writable-config redirects, and the separate
setup budget.

All of these are things that "work" in a permissive `docker run` and fail only in
production, or — worse — quietly degrade. The shared depot in particular is a pure
performance mechanism: when it silently stops applying, nothing errors, every job
just gets three minutes slower. So its wiring is asserted here rather than left to
be noticed.

Hermetic: `ea-spawn --dry-run` and `run-job` are exercised as subprocesses against
scratch dirs. No docker, no network, no model call.
"""

import os
import re
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "lib"))

from testutil import REPO_ROOT, TempDirCase  # noqa: E402

EA_SPAWN = os.path.join(REPO_ROOT, "bin", "ea-spawn")
RUN_JOB = os.path.join(REPO_ROOT, "bin", "run-job")
DOCKERFILE = os.path.join(REPO_ROOT, "containers", "Dockerfile.agent")
CAPS = os.path.join(REPO_ROOT, "policy", "caps.yaml")
SERVICE = os.path.join(REPO_ROOT, "deploy", "epiaware-agent@.service")
AGENTCTL = os.path.join(REPO_ROOT, "bin", "agentctl")

DEPOT_MOUNT = "/opt/julia-depot-shared"


class SpawnDryRunCase(TempDirCase):
    def _spawn(self, *extra, depot="warm", env_extra=None):
        """Run ea-spawn --dry-run. depot: 'warm' | 'absent' | 'unwarmed'."""
        root = self.ea_root()
        code_root = os.path.join(root, "code")
        os.makedirs(os.path.join(code_root, "EpiAwareAgents"), exist_ok=True)

        depot_dir = os.path.join(root, "cache", "julia-depot")
        if depot in ("warm", "unwarmed"):
            os.makedirs(depot_dir, exist_ok=True)
        if depot == "warm":
            os.makedirs(os.path.join(depot_dir, "registries"), exist_ok=True)
            os.makedirs(os.path.join(depot_dir, "compiled", "v1.12"),
                        exist_ok=True)

        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": root,
            "EA_ROOT": root,
            "EA_CODE_ROOT": code_root,
            "EA_IMAGE": "example/runner@sha256:" + "0" * 64,
            "EA_GH_TOKEN": "dummy-not-a-real-token",
        }
        env.update(env_extra or {})
        argv = [EA_SPAWN, "--dry-run", "--job-id", "j1",
                "--job-kind", "implement",
                "--repo", "EpiAware/CensoredDistributions.jl",
                "--tier", "mid", "--role", "actor"] + list(extra)
        return subprocess.run(argv, env=env, capture_output=True, text=True,
                              timeout=120)


class TestSharedDepotWiring(SpawnDryRunCase):
    def test_warm_depot_is_mounted_read_only_at_the_expected_path(self):
        proc = self._spawn(depot="warm")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        line = [l for l in proc.stdout.splitlines() if "depot" in l]
        self.assertTrue(line, proc.stdout)
        self.assertIn(DEPOT_MOUNT, line[0])
        self.assertIn("ro", line[0])
        self.assertIn("shared", line[0])

    def test_absent_depot_degrades_and_says_why(self):
        """A missing depot must never be fatal — jobs run cold but correct."""
        proc = self._spawn(depot="absent")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("cold", proc.stdout)
        self.assertIn("depot.sh", proc.stderr + proc.stdout,
                      "the warning must name the fix, not just the symptom")

    def test_unwarmed_directory_is_not_treated_as_a_depot(self):
        """A bare mkdir is not a depot; mounting it would mask the real problem."""
        proc = self._spawn(depot="unwarmed")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("cold", proc.stdout)

    def test_sharing_can_be_switched_off_explicitly(self):
        proc = self._spawn(depot="warm", env_extra={"EA_JULIA_DEPOT": ""})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("cold", proc.stdout)


class TestImageAndDepotAgree(unittest.TestCase):
    """The image's Julia and the depot's layout must be talked about
    consistently, since a mismatch costs minutes per job and errors nowhere."""

    def _dockerfile(self):
        with open(DOCKERFILE) as fh:
            return fh.read()

    def test_image_pins_a_real_julia_and_cli_version(self):
        t = self._dockerfile()
        julia = re.search(r"^ARG JULIA_VERSION=(\S+)", t, re.M)
        cli = re.search(r"^ARG CLAUDE_CLI_VERSION=(\S+)", t, re.M)
        self.assertIsNotNone(julia)
        self.assertIsNotNone(cli)
        # 0.0.0 was a placeholder that made `docker build` impossible.
        self.assertNotEqual(cli.group(1), "0.0.0",
                            "placeholder CLI version: the image cannot build")
        self.assertRegex(julia.group(1), r"^\d+\.\d+\.\d+$")
        major = re.search(r"^ARG JULIA_MAJOR=(\S+)", t, re.M).group(1)
        self.assertTrue(julia.group(1).startswith(major + "."),
                        "JULIA_MAJOR must match JULIA_VERSION or the tarball "
                        "URL 404s at build time")

    def test_image_installs_gh(self):
        """Every role's tool profile grants Bash(gh ...); it was missing."""
        self.assertRegex(self._dockerfile(), r"ARG GH_VERSION=")
        self.assertIn("/usr/local/bin/gh", self._dockerfile())

    def test_config_dirs_are_redirected_off_the_read_only_home(self):
        t = self._dockerfile()
        for var in ("CLAUDE_CONFIG_DIR", "XDG_CACHE_HOME", "GH_CONFIG_DIR"):
            m = re.search(r"^\s*%s=(\S+)" % var, t, re.M)
            self.assertIsNotNone(m, "%s not set in the image" % var)
            self.assertTrue(m.group(1).startswith("/workspace"),
                            "%s must live on the writable workspace, not the "
                            "read-only rootfs" % var)

    def test_pkg_server_is_pinned(self):
        """Otherwise Julia falls back to GitHub release assets, which the v3
        egress proxy blocks unconditionally."""
        self.assertRegex(self._dockerfile(),
                         r"JULIA_PKG_SERVER=https://pkg\.julialang\.org")

    def test_no_r_toolchain_remains(self):
        t = self._dockerfile()
        for pkg in ("r-base", "r-base-dev"):
            self.assertNotRegex(
                t, r"^\s+%s \\" % re.escape(pkg),
                "%s is installed but no repo in the org uses R" % pkg)


class TestSetupBudgetIsSeparate(unittest.TestCase):
    def _read(self, path):
        with open(path) as fh:
            return fh.read()

    def test_run_job_prepares_the_environment_before_the_model(self):
        t = self._read(RUN_JOB)
        self.assertIn("EA_SETUP_TIMEOUT_S", t)
        self.assertIn("Pkg.instantiate()", t)
        # setup must come BEFORE the exec into the harness
        setup_at = t.index("prepare_julia_env")
        exec_at = t.rindex("exec ")
        self.assertLess(setup_at, exec_at,
                        "setup must run before the model, or its cost lands on "
                        "the model's clock")

    def test_readers_do_not_build_anything(self):
        t = self._read(RUN_JOB)
        self.assertRegex(t, r"actor\|reviewer\)\s*prepare_julia_env")

    def test_no_artifact_is_written_into_the_model_workspace(self):
        """A stray file in $EA_WORKDIR gets swept in by the actor's `git add -A`
        and then rejected by finish-job as an out-of-set path, losing the unit's
        work. (One did get committed to this repo before it was caught.)"""
        t = self._read(RUN_JOB)
        self.assertNotIn(".ea-setup.json", t,
                         "setup outcome travels in the environment, not a file "
                         "in the model-writable workspace")

    def test_setup_failure_is_not_job_failure(self):
        """A package that will not resolve should still get a reasoning pass."""
        t = self._read(RUN_JOB)
        self.assertIn("EA_SETUP_STATUS", t)
        self.assertIn("continuing", t)

    def test_spawn_watchdog_covers_setup_plus_model(self):
        t = self._read(EA_SPAWN)
        self.assertRegex(t, r"outer=\$\(\(UNIT_TIMEOUT \+ SETUP_TIMEOUT \+ 90\)\)")

    def test_caps_declares_both_budgets(self):
        t = self._read(CAPS)
        self.assertIn("setup_minutes", t)
        self.assertIn("model_minutes", t)
        self.assertNotIn("wallclock_minutes", t,
                         "the single combined budget is what conflated Julia "
                         "build time with model time")

    def test_model_cap_does_not_undercut_the_difficulty_ramp(self):
        """If per_job.model_minutes sits below implement.py's own ceiling, then
        widening implement_difficulty has no effect on timeouts — ea-spawn's
        clamp silently undoes it."""
        caps = self._read(CAPS)
        model_s = int(re.search(r"model_minutes:\s*(\d+)", caps).group(1)) * 60
        impl = self._read(os.path.join(REPO_ROOT, "jobs", "50-implement",
                                       "implement.py"))
        ramp_ceiling = int(re.search(r"EFFORT_TIMEOUT_CEILING_S\s*=\s*(\d+)",
                                     impl).group(1))
        self.assertGreaterEqual(model_s, ramp_ceiling)


class TestJobTimeoutsArePolicyDriven(TempDirCase):
    """agentctl must actually READ policy/caps.yaml, not just happen to agree
    with it. Every shipped policy value equals its built-in fallback, so a test
    that only checks the shipped numbers passes even if the parser is broken —
    it has to run against a policy that DIFFERS from the built-ins.

    Also holds the ceiling-vs-units invariant, since both sides of it live here.
    """

    @staticmethod
    def _read(path):
        with open(path) as fh:
            return fh.read()

    def _timeout_for(self, job, repo_root=None):
        root = self.ea_root()
        env = {"PATH": "/usr/bin:/bin", "HOME": root, "EA_ROOT": root}
        agentctl = AGENTCTL if repo_root is None else os.path.join(
            repo_root, "bin", "agentctl")
        proc = subprocess.run([agentctl, "--dry-run", job], env=env,
                              capture_output=True, text=True, timeout=120)
        m = re.search(r"timeout\s*:\s*(\d+)s", proc.stdout)
        return (int(m.group(1)) if m else None), proc

    def _fake_repo(self, caps_body):
        """A scratch repo root with our own caps.yaml and a real agentctl."""
        repo = self.tmp("fakerepo")
        os.makedirs(os.path.join(repo, "bin"), exist_ok=True)
        os.makedirs(os.path.join(repo, "policy"), exist_ok=True)
        os.makedirs(os.path.join(repo, "scripts"), exist_ok=True)
        with open(AGENTCTL) as src, open(os.path.join(repo, "bin", "agentctl"),
                                        "w") as dst:
            dst.write(src.read())
        os.chmod(os.path.join(repo, "bin", "agentctl"), 0o755)
        # agentctl resolves scripts/<job>.sh; a stub is enough for --dry-run.
        stub = os.path.join(repo, "scripts", "doctor.sh")
        with open(stub, "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(stub, 0o755)
        # ea-lock/log-event are on PATH via bin/, but --dry-run needs neither.
        with open(os.path.join(repo, "policy", "caps.yaml"), "w") as fh:
            fh.write(caps_body)
        return repo

    def test_shipped_policy_value_is_used(self):
        with open(CAPS) as fh:
            caps = fh.read()
        block = caps[caps.index("job_timeouts_minutes:"):]
        want = int(re.search(r"^  implement:\s*(\d+)\s*$", block, re.M).group(1))
        got, proc = self._timeout_for("implement")
        self.assertEqual(got, want * 60, proc.stdout + proc.stderr)

    def test_a_policy_value_differing_from_the_builtin_wins(self):
        """The real assertion: 7 minutes is nothing like doctor's built-in 900s,
        so this only passes if policy_timeout_for() genuinely parsed the file."""
        repo = self._fake_repo("job_timeouts_minutes:\n  doctor: 7\n")
        got, proc = self._timeout_for("doctor", repo_root=repo)
        self.assertEqual(got, 7 * 60, proc.stdout + proc.stderr)

    def test_a_missing_policy_block_falls_back_to_the_builtin(self):
        repo = self._fake_repo("per_job: {comments: 5}\n")
        got, _ = self._timeout_for("doctor", repo_root=repo)
        self.assertEqual(got, 900)

    def test_an_out_of_bounds_policy_value_falls_back_and_warns(self):
        repo = self._fake_repo("job_timeouts_minutes:\n  doctor: 99999\n")
        got, proc = self._timeout_for("doctor", repo_root=repo)
        self.assertEqual(got, 900)
        self.assertIn("out of bounds", proc.stderr)

    def test_each_job_ceiling_covers_the_units_it_actually_spawns(self):
        """A job's wall-clock ceiling must exceed the sum of the per-unit budgets
        it can spend in one run — and a per-unit budget now INCLUDES the setup
        allowance, because ea-spawn grants every actor/reviewer `setup_minutes` on
        top of its model budget.

        This is the invariant that broke when setup was budgeted separately:
        `mentions` at 60 min stopped fitting its own 73-min worst case, so a cold
        depot would have had agentctl SIGINT the job mid-actor and report a job
        timeout — the same misattribution the setup split exists to remove, one
        layer out. Nothing noticed, because per-unit budgets live in
        jobs/*/run.sh and job ceilings live in policy/caps.yaml.
        """
        caps = self._read(CAPS)
        setup_s = int(re.search(r"setup_minutes:\s*(\d+)", caps).group(1)) * 60
        ceilings = {}
        block = caps[caps.index("job_timeouts_minutes:"):]
        for m in re.finditer(r"^  ([a-z][a-z0-9-]*):\s*(\d+)\s*$", block, re.M):
            ceilings[m.group(1)] = int(m.group(2)) * 60

        for jobdir in sorted(os.listdir(os.path.join(REPO_ROOT, "jobs"))):
            run = os.path.join(REPO_ROOT, "jobs", jobdir, "run.sh")
            if not os.path.exists(run):
                continue
            job = jobdir.split("-", 1)[1]
            if job not in ceilings:
                continue
            body = self._read(run)
            # Literal --unit-timeout values only; variable ones (implement's
            # difficulty ramp) are bounded by implement.py's own ceiling instead.
            literals = [int(x) for x in
                        re.findall(r"--unit-timeout (\d+)", body)]
            roles = re.findall(r"--role (\w+)", body)
            builds = sum(1 for r in roles if r in ("actor", "reviewer"))
            if not literals:
                continue
            worst = sum(literals) + builds * setup_s

            self.assertGreaterEqual(
                ceilings[job], worst,
                "job_timeouts_minutes[%s] = %ss but its units can spend %ss "
                "(%s model + %d building unit(s) x %ss setup). agentctl would "
                "SIGINT the job mid-unit and report a job timeout."
                % (job, ceilings[job], worst, literals, builds, setup_s))

    def test_systemd_ceiling_exceeds_what_agentctl_can_choose(self):
        """Otherwise systemd kills the job first and the fleet's own clean stop,
        event and attention item never happen — a slow job looks like a crash."""
        with open(SERVICE) as fh:
            svc = fh.read()
        systemd_s = int(re.search(r"^TimeoutStartSec=(\d+)", svc, re.M).group(1))
        with open(AGENTCTL) as fh:
            ctl = fh.read()
        ctl_max = int(re.search(r"^TIMEOUT_MAX_S=(\d+)", ctl, re.M).group(1))
        self.assertGreater(systemd_s, ctl_max,
                           "TimeoutStartSec (%s) must exceed agentctl's ceiling "
                           "(%s)" % (systemd_s, ctl_max))


if __name__ == "__main__":
    unittest.main()
