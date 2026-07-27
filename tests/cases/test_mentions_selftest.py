"""poll-mentions authorization table (item 7): reuse bin/lib_mentions.py's own
self-tests rather than re-deriving the authorization matrix here.

lib_mentions._selftest() already covers the Markdown mention matcher (incl.
code/quote-span suppression), the full authorize() decision table (allowlist,
CODEOWNERS id, team id, member-but-unknown-id canned reply, outsider silence,
bot rejection, edited-comment rejection, denylist precedence, CODEOWNERS
fail-closed), CODEOWNERS parsing, the seen-id ring buffer, the org-URL guard,
and the minimal YAML subset — see DESIGN §5.4. Running it here (rather than
copy-pasting assertions) means the fleet's real authorization table is what
gets exercised, and it can never silently drift out of sync with a duplicate.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import testutil  # noqa: E402

LIB_MENTIONS = os.path.join(testutil.BIN, "lib_mentions.py")


class TestMentionsSelftest(unittest.TestCase):
    def test_lib_mentions_selftest_passes(self):
        proc = testutil.run([sys.executable, LIB_MENTIONS], env=testutil.base_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("self-tests: OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
