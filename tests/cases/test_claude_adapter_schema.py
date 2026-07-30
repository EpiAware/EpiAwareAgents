"""tests/cases/test_claude_adapter_schema.py — guard the ONE seam the mock
adapter structurally cannot cover: how harness/adapters/claude-code hands the
real `claude` CLI its flags.

harness/adapters/mock reads $EA_OUTPUT_SCHEMA itself, so a malformed
`--json-schema` argument produces a perfectly green mock run and a hard failure
on the first live call. Two such faults shipped together:

  * the schema was passed as a PATH, but `--json-schema` takes the schema
    INLINE as a JSON string ("not valid JSON: Unrecognized token '/'");
  * every jobs/*/schema.json carries `"$schema": ".../2020-12/schema"`, which
    the CLI cannot resolve ("no schema with key or ref …").

These tests run the adapter against a FAKE `claude` on PATH that records its own
argv, so they assert the real argument shape without a model call or a network
call. They also pin the stderr-passthrough fix (an unescaped `sed` expression
used to discard the only diagnostic a red job leaves behind).
"""

import json
import os
import stat
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "lib"))

from testutil import REPO_ROOT, TempDirCase  # noqa: E402

ADAPTER = os.path.join(REPO_ROOT, "harness", "adapters", "claude-code")

# A fake `claude` that dumps its argv where the test can read it, then emits a
# minimal but realistic --output-format json wrapper on stdout.
FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_CLAUDE_ARGV"], "w") as fh:
    json.dump(sys.argv[1:], fh)
sys.stdin.read()
if os.environ.get("FAKE_CLAUDE_STDERR"):
    sys.stderr.write(os.environ["FAKE_CLAUDE_STDERR"])
json.dump({
    "is_error": False,
    "num_turns": 1,
    "duration_ms": 1200,
    "total_cost_usd": 0.01,
    "session_id": "fake-session",
    "usage": {
        "input_tokens": 4,
        "output_tokens": 20,
        "cache_read_input_tokens": 11,
        "cache_creation_input_tokens": 40404,
    },
    "result": os.environ.get("FAKE_CLAUDE_RESULT", "done"),
}, sys.stdout)
"""


class AdapterArgvCase(TempDirCase):
    """Run the real adapter with a fake `claude` first on PATH."""

    def _run_adapter(self, *, schema=None, result=None, stderr=None,
                     role="reader", tier="mid"):
        root = self.ea_root()
        workdir = os.path.join(root, "workspace")
        bindir = os.path.join(root, "bin")
        # exist_ok: one test walks every shipped schema, reusing this EA_ROOT.
        os.makedirs(workdir, exist_ok=True)
        os.makedirs(bindir, exist_ok=True)

        fake = os.path.join(bindir, "claude")
        with open(fake, "w") as fh:
            fh.write(FAKE_CLAUDE)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR | stat.S_IXGRP)

        task_file = os.path.join(root, "task.json")
        with open(task_file, "w") as fh:
            json.dump({"issues": []}, fh)

        argv_dump = os.path.join(root, "argv.json")
        env = {
            "PATH": bindir + os.pathsep + "/usr/bin" + os.pathsep + "/bin",
            "HOME": root,
            "EA_TIER": tier,
            "EA_ROLE": role,
            "EA_WORKDIR": workdir,
            "EA_TASK_FILE": task_file,
            "FAKE_CLAUDE_ARGV": argv_dump,
        }
        if schema is not None:
            schema_path = os.path.join(root, "schema.json")
            with open(schema_path, "w") as fh:
                json.dump(schema, fh)
            env["EA_OUTPUT_SCHEMA"] = schema_path
        if result is not None:
            env["FAKE_CLAUDE_RESULT"] = result
        if stderr is not None:
            env["FAKE_CLAUDE_STDERR"] = stderr

        proc = subprocess.run([ADAPTER], env=env, capture_output=True,
                              text=True, timeout=120)
        argv = None
        if os.path.exists(argv_dump):
            with open(argv_dump) as fh:
                argv = json.load(fh)
        result_json = None
        result_path = os.path.join(workdir, ".ea-result.json")
        if os.path.exists(result_path):
            with open(result_path) as fh:
                result_json = json.load(fh)
        output_json = None
        output_path = os.path.join(workdir, ".ea-output.json")
        if os.path.exists(output_path):
            with open(output_path) as fh:
                output_json = json.load(fh)
        return proc, argv, result_json, output_json

    @staticmethod
    def _flag_value(argv, flag):
        return argv[argv.index(flag) + 1]


class TestJsonSchemaFlag(AdapterArgvCase):
    def test_schema_is_passed_inline_as_json_not_as_a_path(self):
        """The regression: a path here makes the CLI exit 1 on every real run."""
        schema = {"type": "object", "properties": {"a": {"type": "string"}}}
        proc, argv, _, _ = self._run_adapter(schema=schema)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        value = self._flag_value(argv, "--json-schema")
        self.assertFalse(os.path.sep in value and os.path.exists(value),
                         "--json-schema was given a path, not inline JSON")
        self.assertEqual(json.loads(value), schema)

    def test_schema_and_id_annotations_are_stripped(self):
        """The CLI cannot resolve the 2020-12 meta-schema ref, so it must go."""
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://example.invalid/s.json",
            "type": "object",
            "required": ["decisions"],
            "properties": {"decisions": {"type": "array"}},
        }
        proc, argv, _, _ = self._run_adapter(schema=schema)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sent = json.loads(self._flag_value(argv, "--json-schema"))
        self.assertNotIn("$schema", sent)
        self.assertNotIn("$id", sent)
        # everything load-bearing survives
        self.assertEqual(sent["required"], ["decisions"])
        self.assertEqual(sent["type"], "object")

    def test_every_shipped_job_schema_survives_the_transform(self):
        """Each real jobs/*/schema.json must still be a usable schema after
        stripping, and must not rely on $id-relative $ref resolution."""
        jobs_dir = os.path.join(REPO_ROOT, "jobs")
        found = 0
        for entry in sorted(os.listdir(jobs_dir)):
            path = os.path.join(jobs_dir, entry, "schema.json")
            if not os.path.exists(path):
                continue
            found += 1
            with open(path) as fh:
                schema = json.load(fh)
            proc, argv, _, _ = self._run_adapter(schema=schema)
            self.assertEqual(proc.returncode, 0,
                             "%s: %s" % (entry, proc.stderr))
            sent = json.loads(self._flag_value(argv, "--json-schema"))
            self.assertNotIn("$schema", sent, entry)
            self.assertNotIn("$id", sent, entry)
            self.assertEqual(sent.get("type"), "object", entry)
            # A $ref that resolved via the stripped $id would now dangle.
            self.assertNotIn('"$ref"', json.dumps(sent),
                             "%s uses $ref, which $id-stripping would break"
                             % entry)
        self.assertGreater(found, 0, "no jobs/*/schema.json found")

    def test_no_schema_means_no_flag(self):
        proc, argv, _, _ = self._run_adapter()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("--json-schema", argv)


class TestResultTranslation(AdapterArgvCase):
    def test_structured_record_is_persisted_and_summary_is_not_a_json_blob(self):
        """A reader returns its record AS the result and defines no `summary`;
        the blob must not end up in the report's summary line."""
        record = {"decisions": [{"number": 1, "difficulty": "easy"}]}
        proc, _, result, output = self._run_adapter(
            schema={"type": "object"}, result=json.dumps(record))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(output, record)
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["summary"].lstrip().startswith("{"),
                         "raw JSON leaked into the summary line")
        self.assertIn("decisions", result["summary"])

    def test_explicit_summary_field_still_wins(self):
        payload = {"status": "ok", "summary": "Did the thing."}
        _, _, result, _ = self._run_adapter(
            schema={"type": "object"}, result=json.dumps(payload))
        self.assertEqual(result["summary"], "Did the thing.")

    def test_cache_creation_tokens_are_recorded(self):
        """Cache creation dominates a short job's token count; dropping it
        under-reported the usage page by an order of magnitude."""
        _, _, result, _ = self._run_adapter()
        self.assertEqual(result["usage"]["cache_creation_tokens"], 40404)
        self.assertEqual(result["usage"]["cache_read_tokens"], 11)

    def test_backend_stderr_is_relayed_not_swallowed(self):
        """An unescaped sed expression used to discard this entirely, which is
        how a hard CLI failure presented as 'no parseable result' and nothing
        else."""
        proc, _, _, _ = self._run_adapter(stderr="Error: something specific\n")
        self.assertIn("something specific", proc.stderr)
        self.assertNotIn("unknown option to", proc.stderr)


if __name__ == "__main__":
    unittest.main()
