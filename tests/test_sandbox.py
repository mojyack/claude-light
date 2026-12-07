"""Sandbox (Landlock) tests. Skipped where the kernel lacks Landlock."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from claude_light import cli, sessions, tools
from claude_light.providers import anthropic
from claude_light.sandbox import Sandbox
from test_providers import WireResponse

try:
    Sandbox([])
    LANDLOCK = True
except OSError:
    LANDLOCK = False


@unittest.skipUnless(LANDLOCK, "Landlock is not available")
class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for d in ("open", "closed"):
            (self.root / d).mkdir()
            (self.root / d / "file").write_text(d)
        (self.root / "single").write_text("single")
        sandbox_patch = patch.object(tools, "SANDBOX", None)
        sandbox_patch.start()
        self.addCleanup(sandbox_patch.stop)

    def run_in(self, sandbox, command):
        tools.SANDBOX = sandbox
        out, is_error, _ = tools.run_bash(f"cd {self.root} && {command}", 10)
        return out.strip(), is_error

    def test_writes_only_where_allowed(self):
        sandbox = Sandbox([str(self.root / "open"), str(self.root / "single")])
        for command in ("touch closed/new", "rm closed/file", "echo x > closed/file",
                        "truncate -s0 closed/file", "mkdir closed/d", "ln -s file closed/l",
                        "mv closed/file open/", "mv open/file closed/moved",
                        "touch new", "rm single", "echo x 2>/dev/null"):
            with self.subTest(command=command):
                out, is_error = self.run_in(sandbox, command)
                self.assertTrue(is_error)
                self.assertIn("Permission denied", out)
        self.assertEqual((self.root / "closed" / "file").read_text(), "closed")
        self.assertEqual(sorted(p.name for p in (self.root / "closed").iterdir()), ["file"])
        for command in ("cat closed/file", "cp closed/file open/copy", "echo x > open/new",
                        "mkdir open/d && mv open/new open/d/ && rm -r open/d",
                        "rm open/file", "echo changed > single"):
            with self.subTest(command=command):
                self.assertEqual(self.run_in(sandbox, command)[1], False)
        self.assertEqual(sorted(p.name for p in (self.root / "open").iterdir()), ["copy"])
        self.assertEqual((self.root / "single").read_text(), "changed\n")

    def test_background_jobs_are_sandboxed(self):
        tools.SANDBOX = Sandbox([])
        out, _, _ = tools.run_bash(f"touch {self.root}/closed/bg", None, background=True)
        job = tools.JOBS[-1]
        job.proc.wait(10)
        self.assertIn("Permission denied", tools.collect_events())
        self.assertFalse((self.root / "closed" / "bg").exists())

    def test_bad_path_is_rejected(self):
        with self.assertRaisesRegex(OSError, "missing: No such file"):
            Sandbox([str(self.root / "missing")])

    def test_describe(self):
        self.assertIn("whole filesystem is read-only", Sandbox([]).describe())
        self.assertIn("Not even /dev/null", Sandbox([]).describe())
        text = Sandbox([str(self.root / "open"), "/dev"]).describe()
        self.assertIn(f"except: {self.root / 'open'}, /dev.", text)
        self.assertNotIn("/dev/null", text)

    def test_cli_tells_the_model_and_sandboxes_commands(self):
        bodies = []
        outputs = iter([
            {"content": [{"type": "tool_use", "id": "t1", "name": "bash",
                          "input": {"command": f"touch {self.root}/closed/cli"}}],
             "stop_reason": "tool_use"},
            {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"}])
        def transport(request, **kwargs):
            bodies.append(json.loads(request.data))
            return WireResponse({**next(outputs), "usage": {"input_tokens": 1, "output_tokens": 1}}, sse=False)
        argv = ["claude-light", "--allow-write", str(self.root / "open"), "hi"]
        with patch("sys.argv", argv), patch.object(sessions, "SESSION_DIR", self.root / "sessions"), \
                patch.object(anthropic, "load_token", return_value="fake"), \
                patch.object(anthropic.urllib.request, "urlopen", side_effect=transport), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main()
        system = [b["text"] for b in bodies[0]["system"]]
        self.assertIn(f"Sandbox: commands cannot write to the filesystem except: {self.root / 'open'}."
                      " Not even /dev/null: redirecting to it fails.", system)
        self.assertFalse((self.root / "closed" / "cli").exists())
        self.assertIn("Permission denied", json.dumps(bodies[1]["messages"][-1]))


if __name__ == "__main__":
    unittest.main()
