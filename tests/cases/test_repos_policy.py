"""tests/cases/test_repos_policy.py — keep policy/repos.yaml honest.

policy/repos.yaml previously named four repositories that do not exist in the
EpiAware org (EpiAware.jl, EpiNow2, epinowcast, primarycensored) and described
the org as shipping R packages. Because bin/ea-spawn hard-refuses any repo
outside `EpiAware/*`, and every selector reads this file, the practical effect
was a fleet aimed at zero real repositories — while every test still passed.

Nothing here touches the network (the suite is hermetic, tests/README.md), so
"does this repo exist?" is checked against a COMMITTED snapshot of the org that a
human refreshes with:

    gh repo list EpiAware --limit 60 --json name --jq '.[].name'

The point is not to prove the org unchanged; it is to make a name that nobody
verified fail loudly instead of silently disabling a job.
"""

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "lib"))

from testutil import REPO_ROOT  # noqa: E402

REPOS_YAML = os.path.join(REPO_ROOT, "policy", "repos.yaml")
AUTHZ_YAML = os.path.join(REPO_ROOT, "policy", "authorized-users.yaml")

# Snapshot of `gh repo list EpiAware`, verified 2026-07-30. Refresh deliberately.
ORG_REPOS = {
    "CensoredDistributions.jl", "ComposableTuringIDModels.jl",
    "ComposedDistributions.jl", "ConvolvedDistributions.jl",
    "DistributionsInference.jl", "EpiAwareADTools.jl",
    "EpiAwarePackageTools.jl", "LoweredDistributions.jl",
    "ModifiedDistributions.jl", "ReparameterisedDistributions.jl",
    "ScoringRules.jl", "JuliaForIDM",
    ".github", "EpiAwareAgents", "EpiAwareAgentReports",
    "ComposableProbabilisticIDModels", "tutorials", "epiaware.github.io",
    "talks", "ProjectProposals",
    # present but EMPTY (no default branch) — must never be a fleet target
    "GenerationTime.jl", "ReproductionNumber.jl",
}
EMPTY_REPOS = {"GenerationTime.jl", "ReproductionNumber.jl", "ProjectProposals"}

# The specific names that were wrong. Named explicitly so a copy-paste from the
# old design docs (which still reference them) cannot quietly come back.
NEVER = {"EpiAware.jl", "EpiNow2", "epinowcast", "primarycensored",
         "epiaware-templates", "epiaware-tooling"}

NAME_RE = re.compile(r"^\s*-\s*name:\s*(\S+)\s*$", re.M)
AUTHZ_RE = re.compile(r"^\s+(EpiAware/\S+):\s*(codeowners|allowlist|both)\s*$",
                      re.M)


def _read(path):
    with open(path) as fh:
        return fh.read()


def _fleet_entries():
    """(name, block) for each `- name:` entry under `repos:`."""
    text = _read(REPOS_YAML)
    start = text.index("\nrepos:")
    end = text.index("\nreports_repo:", start)
    body = text[start:end]
    out = []
    parts = re.split(r"(?=^\s*-\s*name:)", body, flags=re.M)
    for part in parts:
        m = NAME_RE.search(part)
        if m:
            out.append((m.group(1), part))
    return out


class TestFleetRepoList(unittest.TestCase):
    def test_every_fleet_repo_exists_in_the_org(self):
        for name, _ in _fleet_entries():
            self.assertTrue(name.startswith("EpiAware/"),
                            "%s is not in the EpiAware org; ea-spawn refuses it"
                            % name)
            short = name.split("/", 1)[1]
            self.assertIn(short, ORG_REPOS,
                          "policy/repos.yaml targets %s, which is not in the "
                          "verified org snapshot. Re-run `gh repo list "
                          "EpiAware` and fix one or the other." % name)

    def test_no_known_nonexistent_repo_returns(self):
        text = _read(REPOS_YAML)
        for bad in NEVER:
            self.assertNotRegex(
                text, r"name:\s*EpiAware/%s\s*$" % re.escape(bad),
                "%s does not exist in the org (it was in the original design "
                "docs, which are wrong about this)" % bad)

    def test_empty_repos_are_not_fleet_targets(self):
        names = {n.split("/", 1)[1] for n, _ in _fleet_entries()}
        for empty in EMPTY_REPOS:
            self.assertNotIn(empty, names,
                             "%s has no default branch; there is nothing to "
                             "triage or build" % empty)

    def test_the_fleet_is_not_empty(self):
        """The failure this whole file exists to catch: a list that parses fine
        and selects nothing."""
        self.assertGreaterEqual(len(_fleet_entries()), 5)

    def test_reports_repo_and_standards_targets_exist(self):
        text = _read(REPOS_YAML)
        m = re.search(r"^reports_repo:\s*(\S+)\s*$", text, re.M)
        self.assertIsNotNone(m, "reports_repo missing")
        self.assertIn(m.group(1).split("/", 1)[1], ORG_REPOS)

        block = text[text.index("standards_targets:"):]
        block = block[:block.index("\nmaintainers:")]
        targets = NAME_RE.findall(block)
        self.assertTrue(targets, "standards_targets is empty")
        for t in targets:
            self.assertTrue(t.startswith("EpiAware/"), t)
            self.assertIn(t.split("/", 1)[1], ORG_REPOS,
                          "retro would file issues against %s, which does not "
                          "exist" % t)


class TestAuthzCoverage(unittest.TestCase):
    """Mention authority must actually resolve for every fleet repo.

    A repo marked `codeowners` with no CODEOWNERS file on its default branch is a
    repo where NO command can ever be authorized (DESIGN §5.4 / P14) — the fleet
    fails closed and the operator sees silence, not an error. Verified
    2026-07-30: EpiAwareAgents is the only repo in the org with a CODEOWNERS
    file, so everything else must be allowlist-backed.
    """

    HAS_CODEOWNERS = {"EpiAware/EpiAwareAgents"}

    def test_repos_without_codeowners_do_not_rely_on_codeowners(self):
        for name, block in _fleet_entries():
            m = re.search(r"^\s+authz:\s*(\S+)", block, re.M)
            authz = m.group(1) if m else "allowlist"  # the defaults: value
            if name not in self.HAS_CODEOWNERS:
                self.assertNotEqual(
                    authz, "codeowners",
                    "%s has no CODEOWNERS file, so `authz: codeowners` means no "
                    "command can ever be authorized there" % name)

    def test_per_repo_authz_table_agrees_with_repos_yaml(self):
        table = dict(AUTHZ_RE.findall(_read(AUTHZ_YAML)))
        default = re.search(r"^\s+authz:\s*(\S+)", _read(REPOS_YAML), re.M)
        default_authz = default.group(1) if default else "allowlist"
        for name, block in _fleet_entries():
            m = re.search(r"^\s+authz:\s*(\S+)", block, re.M)
            expected = m.group(1) if m else default_authz
            self.assertIn(name, table,
                          "%s is a fleet target but has no per_repo entry in "
                          "policy/authorized-users.yaml, so it is UNCOVERED"
                          % name)
            self.assertEqual(table[name], expected,
                             "authz for %s disagrees between repos.yaml (%s) "
                             "and authorized-users.yaml (%s)"
                             % (name, expected, table[name]))

    def test_operator_id_is_a_real_numeric_id_not_a_placeholder(self):
        text = _read(AUTHZ_YAML)
        ids = [int(x) for x in re.findall(r"^\s+-\s*id:\s*(\d+)", text, re.M)]
        self.assertTrue(ids, "no authorized ids at all")
        for i in ids:
            self.assertGreater(i, 0,
                               "id 0 / 0000000 is the placeholder: with no "
                               "CODEOWNERS anywhere, the effective principal "
                               "set would be empty and every mention declined")


if __name__ == "__main__":
    unittest.main()
