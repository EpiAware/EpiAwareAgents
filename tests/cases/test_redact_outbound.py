"""redact-outbound blocks a token (item 4). DESIGN §4.7.

A tripwire, not a wall (per its own header) — these tests only pin the
observable contract: a credential-shaped string blocks with a nonzero exit and
the secret itself never reaches stdout/stderr; clean text passes through
unchanged.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import testutil  # noqa: E402

REDACT = os.path.join(testutil.BIN, "redact-outbound")


class TestRedactOutbound(testutil.TempDirCase):
    def redact(self, text, args=None):
        return testutil.run([sys.executable, REDACT, *(args or [])],
                            env=testutil.base_env(), input_text=text)

    def test_blocks_a_github_token(self):
        secret = "ghp_" + "a" * 36
        proc = self.redact("here is a token: %s\n" % secret)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("BLOCKED", proc.stderr)
        self.assertIn("github_token", proc.stderr)
        # the secret itself must never be echoed anywhere in the output
        self.assertNotIn(secret, proc.stdout)
        self.assertNotIn(secret, proc.stderr)
        self.assertEqual(proc.stdout, "")   # blocked text is withheld entirely

    def test_blocks_an_anthropic_key(self):
        secret = "sk-ant-" + "b" * 20
        proc = self.redact("ANTHROPIC_API_KEY=%s" % secret)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("anthropic_key", proc.stderr)

    def test_blocks_a_pem_private_key(self):
        proc = self.redact("-----BEGIN RSA PRIVATE KEY-----\nMIIB...\n")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("pem_private_key", proc.stderr)

    def test_clean_text_passes_through_unchanged(self):
        text = "Pushed changes addressing review comments; please re-review.\n"
        proc = self.redact(text)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, text)

    def test_allows_a_git_sha_and_long_prose(self):
        # a git SHA is high-entropy-looking but explicitly exempted (hex<=64).
        text = "Fixes commit 4b825dc642cb6eb9a060e54bf8d69288fbee4904 in main.\n"
        proc = self.redact(text)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, text)

    def test_file_mode_check_only_never_echoes(self):
        secret = "ghp_" + "c" * 36
        path = self.tmp("body.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(secret)
        proc = self.redact("", args=["--file", path, "--check"])
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")


if __name__ == "__main__":
    unittest.main()
