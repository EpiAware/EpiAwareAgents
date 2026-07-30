"""design -> implement contract round-trip (integration-review BLOCKER-1).

20-design must embed a machine-readable `<!-- ea:design-record {json} -->` block
in its issue comment, in the exact field shape 50-implement.validate_design
consumes, so the declared file set flows design -> implement. The two builders
originally shipped mutually contradictory formats (design wrote reports-repo JSON
with declared_file_set/base_ref; implement read a comment block with
declared_files/base), which made every implement run a no-op. This test locks
the contract at the boundary and would have caught the mismatch.
"""

import importlib.util
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import testutil  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DESIGN = _load("design_mod", os.path.join(testutil.JOBS, "20-design", "design.py"))
IMPLEMENT = _load("implement_mod", os.path.join(testutil.JOBS, "50-implement", "implement.py"))


class TestDesignImplementHandoff(unittest.TestCase):
    def _record(self, **over):
        rec = {
            "difficulty": "easy",
            "base_ref": "main",
            "base_sha": "a" * 40,
            "declared_file_set": ["R/estimate.R", "tests/testthat/test-estimate.R"],
            "problem": "The forecast horizon default is off by one.",
            "approach": "Adjust the default and add a regression test.",
            "test_plan": "Run testthat.\nAssert horizon == n.",
            "human_decisions": [],
            "_record_path": "data/design-records/EpiAware/CensoredDistributions.jl/812.json",
        }
        rec.update(over)
        return rec

    def _extract(self, comment_body):
        m = IMPLEMENT.DESIGN_RE.search(comment_body)
        self.assertIsNotNone(m, "implement.DESIGN_RE did not find design's block")
        return json.loads(m.group(1))

    def test_declared_set_flows_design_to_implement(self):
        body = DESIGN.render_summary(self._record())
        raw = self._extract(body)
        rec = IMPLEMENT.validate_design(raw, "EpiAware/CensoredDistributions.jl", 812)
        self.assertIsNotNone(rec, "implement.validate_design rejected design's block")
        self.assertEqual(rec["difficulty"], "easy")
        self.assertEqual(rec["base"], "main")
        self.assertEqual(
            rec["declared_files"],
            sorted({"R/estimate.R", "tests/testthat/test-estimate.R"}))
        self.assertTrue(rec["commit_message"])   # synthesised, non-empty

    def test_comment_delimiters_and_braces_in_free_text_do_not_break_the_block(self):
        # Free text containing --> / <!-- / stray braces must not terminate the
        # HTML comment or break the greedy regex (design scrubs the delimiters;
        # implement's regex is greedy to the JSON's true closing brace).
        body = DESIGN.render_summary(self._record(
            problem="Fix the loop --> here <!-- and there",
            approach="Handle a }brace{ in prose too."))
        raw = self._extract(body)
        rec = IMPLEMENT.validate_design(raw, "EpiAware/CensoredDistributions.jl", 812)
        self.assertIsNotNone(rec)
        self.assertEqual(
            rec["declared_files"],
            sorted({"R/estimate.R", "tests/testthat/test-estimate.R"}))
        self.assertNotIn("-->", rec["summary"])   # scrubbed


if __name__ == "__main__":
    unittest.main()
