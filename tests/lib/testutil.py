"""tests/lib/testutil.py — small shared helpers for the EpiAwareAgents test
suite (DESIGN §8, harness/INTERFACE.md §5, PAIN-POINTS R-a).

Every test in tests/cases/ exercises REAL repo scripts (bin/, bin-host/,
jobs/*.py, harness/adapters/mock, deploy/reports-repo/site/build.py) as
subprocesses against a hermetic, explicit environment: no network beyond
loopback (tests/lib/fakegh.py), no model calls (EA_HARNESS=mock), and a fresh
temp EA_ROOT per test so nothing here ever touches a real host install or the
repo's own working tree.

Stdlib only — no third-party test dependency (bats may not be installed; see
tests/run-tests.sh).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest

# tests/lib/testutil.py -> tests/lib -> tests -> REPO ROOT
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BIN = os.path.join(REPO_ROOT, "bin")
BIN_HOST = os.path.join(REPO_ROOT, "bin-host")
JOBS = os.path.join(REPO_ROOT, "jobs")
HARNESS = os.path.join(REPO_ROOT, "harness")
POLICY = os.path.join(REPO_ROOT, "policy")
TESTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES_DIR = os.path.join(TESTS_DIR, "fixtures")


def base_env(**overrides):
    """A minimal, explicit environment for subprocess calls.

    Deliberately does NOT inherit the ambient process environment: this repo's
    scripts are security-sensitive (tokens/paths must come from exactly where
    the design says), and several CI/dev sandboxes pre-seed placeholder
    GH_TOKEN/GITHUB_TOKEN/proxy variables that must never leak into a test's
    idea of "what the fleet configured". Callers add exactly what a given
    script needs on top of this floor.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        # loopback only; never route test traffic through any configured proxy
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    env.update(overrides)
    return env


def run(argv, env=None, cwd=None, input_text=None, timeout=60):
    """subprocess.run wrapper: text mode, captured, never raises on nonzero.

    Returns the CompletedProcess; callers assert on .returncode/.stdout/.stderr.
    """
    return subprocess.run(
        argv,
        env=env if env is not None else base_env(),
        cwd=cwd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2)
        fh.write("\n")


def read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def load_fixture(*parts):
    return read_json(os.path.join(FIXTURES_DIR, *parts))


class TempDirCase(unittest.TestCase):
    """A TestCase that hands out a scratch temp dir, cleaned up on teardown."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="ea-test-")

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def tmp(self, *parts):
        path = os.path.join(self._tmp, *parts)
        return path

    def ea_root(self):
        """A fresh EA_ROOT skeleton (state/work/mirrors), per DESIGN §2.4."""
        root = self.tmp("ea-root")
        for sub in ("state/events", "state/caps", "state/locks", "state/gh_api",
                    "work", "mirrors", "logs"):
            os.makedirs(os.path.join(root, sub), exist_ok=True)
        return root


def make_bare_mirror(parent_dir, repo="EpiAware/CensoredDistributions.jl", files=None, symlinks=None):
    """Build a bare git mirror at <parent_dir>/<repo>.git with an initial
    commit on `main`, for bin-host/finish-job tests (DESIGN §4.5).

    `files`: {relpath: content}. `symlinks`: {relpath: target} — committed as
    real git symlinks (mode 120000), the shape finish-job's tree_symlinks()
    must detect regardless of the host's checkout behaviour.

    Returns the bare mirror's filesystem path. finish-job never touches an
    attacker workspace's .git (DESIGN §4.5) — this mirror stands in for the
    host's own bare mirror of the real upstream repo, which IS trusted.
    """
    owner, name = repo.split("/", 1)
    bare = os.path.join(parent_dir, owner, name + ".git")
    os.makedirs(os.path.dirname(bare), exist_ok=True)
    run(["git", "init", "--quiet", "--bare", bare], env=base_env())

    work = os.path.join(parent_dir, "_seed-clone")
    run(["git", "clone", "--quiet", bare, work], env=base_env())
    git_env = base_env(GIT_AUTHOR_NAME="seed", GIT_AUTHOR_EMAIL="seed@example.com",
                       GIT_COMMITTER_NAME="seed", GIT_COMMITTER_EMAIL="seed@example.com")
    for rel, content in (files or {}).items():
        full = os.path.join(work, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
        run(["git", "-C", work, "add", "--", rel], env=git_env)
    for rel, target in (symlinks or {}).items():
        full = os.path.join(work, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        os.symlink(target, full)
        run(["git", "-C", work, "add", "--", rel], env=git_env)
    run(["git", "-C", work, "commit", "--quiet", "-m", "seed"], env=git_env)
    run(["git", "-C", work, "branch", "--quiet", "-M", "main"], env=git_env)
    proc = run(["git", "-C", work, "push", "--quiet", "origin", "main"], env=git_env)
    assert proc.returncode == 0, proc.stderr
    shutil.rmtree(work, ignore_errors=True)
    return bare


def gh_write_env(ea_root, gh_token="dummy-token", api_base=None, **overrides):
    """Env for bin-host/gh-write (and anything importing lib/gh_api).

    Defaults EA_GH_API_BASE to an unroutable LOOPBACK address (nothing ever
    listens on port 1) rather than the real api.github.com default, so a test
    that accidentally reaches gh_api.request() fails fast with a connection
    error instead of making a real outbound call — "zero network" stays true
    even for tests that only care about denial/cap-hit paths that should never
    get that far. Pass api_base=<fake server url> to actually exercise a call.
    """
    env = base_env(EA_ROOT=ea_root, EA_GH_TOKEN=gh_token, GH_TOKEN=gh_token,
                   EA_GH_API_BASE=api_base or "http://127.0.0.1:1")
    env.update(overrides)
    return env
