#!/usr/bin/env python3
"""tests/runner.py — the pure-Python test entrypoint (used when `bats` is not
on PATH; see tests/run-tests.sh). Stdlib `unittest` only.

Discovers every tests/cases/test_*.py module and runs it. Each test module
exercises real repo scripts as subprocesses against a hermetic, explicit
environment (tests/lib/testutil.py, tests/lib/fakegh.py) — no network beyond
loopback, no model calls, no host state touched.
"""

import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))


def main(argv):
    # tests/lib on sys.path so `import testutil` / `import fakegh` resolve the
    # same way whether a case module is run standalone or via this runner.
    sys.path.insert(0, os.path.join(TESTS_DIR, "lib"))
    sys.path.insert(0, TESTS_DIR)

    pattern = "test_*.py"
    only = None
    for a in argv:
        if a.startswith("--pattern="):
            pattern = a.split("=", 1)[1]
        elif not a.startswith("-"):
            only = a  # a dotted test name / module, passed straight to unittest

    loader = unittest.TestLoader()
    if only:
        suite = loader.loadTestsFromName(only)
    else:
        suite = loader.discover(os.path.join(TESTS_DIR, "cases"),
                                pattern=pattern, top_level_dir=TESTS_DIR)

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
