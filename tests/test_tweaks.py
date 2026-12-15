"""Tweaks (shims) and how commands are started."""
import contextlib
import io
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from claude_light import cli, shim, tools, tweaks


class CommandTests(unittest.TestCase):
    def test_pgrep_does_not_match_the_shell(self):
        # -s 0: only this command's session, not other processes that
        # happen to mention the marker.
        out, is_error, _ = tools.run_bash(
            "while pgrep -s 0 -f claude-light-test-marker >/dev/null; do echo matched; exit 1; done;"
            " pkill -s 0 -f claude-light-test-marker; echo alive", 10)
        self.assertEqual((out, is_error), ("alive\n", False))

    def test_command_is_not_in_the_environment(self):
        out, _, _ = tools.run_bash(
            "echo ${CLAUDE_LIGHT_COMMAND-unset}; bash -c 'echo ${CLAUDE_LIGHT_COMMAND-unset}'", 10)
        self.assertEqual(out, "unset\nunset\n")

    def test_exit_status_and_syntax(self):
        self.assertEqual(tools.run_bash("echo a; exit 3", 10)[:2], ("a\n", True))
        out, _, _ = tools.run_bash("cat <<'X'\n$HOME\nX\nf() { echo \"$1\"; }; f 'b c'", 10)
        self.assertEqual(out, "$HOME\nb c\n")

    def test_tweaks_variable_is_not_passed_on(self):
        with patch.dict(os.environ, {"CLAUDE_LIGHT_TWEAKS": "forbid-big-search"}):
            out, _, _ = tools.run_bash("echo ${CLAUDE_LIGHT_TWEAKS-unset}", 10)
        self.assertEqual(out, "unset\n")


class ParseTests(unittest.TestCase):
    def test_default_and_value(self):
        self.assertEqual(tweaks.parse(""), {})
        self.assertEqual(tweaks.parse(" , "), {})
        default = tweaks.parse("forbid-big-search")["forbid-big-search"]
        self.assertIn("/", default)
        self.assertIn(os.path.realpath(os.path.expanduser("~")), default)
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "link"
            link.symlink_to(tmp)
            value = tweaks.parse(f"forbid-big-search=/:{link}:{tmp}/missing,")
            self.assertEqual(value, {"forbid-big-search": ["/", os.path.realpath(tmp)]})

    def test_without_value(self):
        self.assertEqual(tweaks.parse("enable-edit-tool"), {"enable-edit-tool": True})
        self.assertEqual(tweaks.describe(tweaks.parse("enable-edit-tool,forbid-big-search=/")),
                         "enable-edit-tool, forbid-big-search (/)")

    def test_errors(self):
        for spec, message in (("nope", "unknown tweak 'nope'"),
                              ("enable-edit-tool=1", "takes no value"),
                              ("forbid-big-search,forbid-big-search", "given twice"),
                              ("forbid-big-search=", "empty value"),
                              ("forbid-big-search=usr", "not an absolute path")):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, message):
                tweaks.parse(spec)


class ArgumentTests(unittest.TestCase):
    def test_find(self):
        for args, starts, bounded in (
                ([], ["."], False), (["/", "-name", "x"], ["/"], False),
                (["-L", "-O3", "-D", "stat", "a", "b", "!", "-name", "x"], ["a", "b"], False),
                (["a", "(", "-maxdepth", "2", ")"], ["a"], True),
                (["--", "a"], ["a"], False)):
            with self.subTest(args=args):
                self.assertEqual(shim.find_starts(args), (starts, bounded))

    def test_grep(self):
        for args, starts in (
                (["x", "/"], []), (["-d", "skip", "-r", "x"], ["."]),
                (["-rn", "x", "a", "b"], ["a", "b"]), (["-r", "-e", "x", "a"], ["a"]),
                (["-rf", "pats", "a"], ["a"]), (["-ref", "a"], ["a"]), (["-rA", "3", "x", "a"], ["a"]),
                (["-rA3", "x", "a"], ["a"]), (["-r", "--context", "3", "x", "a"], ["a"]),
                (["-r", "--colour", "x", "a"], ["a"]), (["--recur", "x", "a"], ["a"]),
                (["--directories=recurse", "x"], ["."]), (["-r", "-d", "read", "x", "a"], []),
                (["-r", "--", "-x", "-"], []), (["x", "a", "-R"], ["a"]),
                (["-r", "--regexp=x"], ["."])):
            with self.subTest(args=args):
                self.assertEqual(shim.grep_starts(args), starts)


class ShimTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        (self.root / "big" / "sub").mkdir(parents=True)
        (self.root / "big" / "sub" / "file").write_text("needle\n")
        for name in ("SHIM_DIR", "_log_dir"):
            p = patch.object(tools, name, None)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: tools._log_dir and __import__("shutil").rmtree(tools._log_dir))
        tools.install_shims(tweaks.parse(f"forbid-big-search={self.root}/big"))

    def run_in(self, command):
        out, is_error, _ = tools.run_bash(f"cd {self.root} && {command}", 10)
        return out, is_error

    def test_refused(self):
        for command in ("find big", "find big/sub/.. -name file", "cd big && find",
                        "find -L big", "grep -r needle big", "cd big && grep -rl needle",
                        "grep -R needle big/sub/..", "echo big | xargs find"):
            with self.subTest(command=command):
                out, is_error = self.run_in(command)
                self.assertTrue(is_error)
                self.assertIn("refusing to search", out)
                self.assertIn(f"Refused directories (subdirectories are fine): {self.root}/big\n", out)
        self.assertIn("add -maxdepth", self.run_in("find big")[0])
        self.assertNotIn("add -maxdepth", self.run_in("grep -r x big")[0])

    def test_allowed(self):
        for command, expected in (("find big/sub -name file", "big/sub/file\n"),
                                  ("find big -maxdepth 1 -name sub", "big/sub\n"),
                                  ("grep -r needle big/sub", "big/sub/file:needle\n"),
                                  ("grep needle big/sub/file", "needle\n"),
                                  ("grep -c x big", "0\n")):
            with self.subTest(command=command):
                out, _ = self.run_in(command + " 2>&1")
                self.assertTrue(out.endswith(expected), out)

    def test_with_a_tweak_without_value(self):
        # Its value (True) is embedded in the shims with the rest.
        for name in ("enable-edit-tool", "enable-web-search"):
            with self.subTest(tweak=name):
                tools.install_shims(tweaks.parse(f"forbid-big-search={self.root}/big,{name}"))
                out, is_error = self.run_in("grep -r needle big 2>&1")
                self.assertTrue(is_error)
                self.assertIn("refusing to search", out)
                self.assertNotIn("Error", out)
                self.assertTrue(self.run_in("grep -r needle big/sub")[0].endswith("needle\n"))

    def test_under_another_claude_light(self):
        # The outer claude-light's shims are in PATH too; each shim used to
        # find the other's as the real command and exec it, forever.
        outer = self.root / "outer"
        tweaks.install(tweaks.parse(f"forbid-big-search={self.root}/big"), outer)
        with patch.dict(os.environ, {"PATH": f"{outer}{os.pathsep}{os.environ['PATH']}"}):
            out, is_error = self.run_in("find big/sub -name file")
        self.assertEqual((out, is_error), ("big/sub/file\n", False))

    def test_environment_dropped(self):
        # doas or sudo may keep PATH (shims first) but drop the rest of the
        # environment; a shim used to exec itself, forever.
        outer = self.root / "outer"
        tweaks.install(tweaks.parse(f"forbid-big-search={self.root}/big"), outer)
        path = os.pathsep.join([tools.SHIM_DIR, str(outer), os.environ["PATH"]])
        for command in ("grep", "find"):
            with self.subTest(command=command):
                args = ["needle", "big/sub/file"] if command == "grep" else ["big/sub", "-name", "file"]
                result = subprocess.run([command] + args, cwd=self.root, env={"PATH": path},
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.endswith(("needle\n", "big/sub/file\n")))

    def test_cli_installs_the_shims(self):
        argv = ["claude-light", "-T", f"forbid-big-search={self.root}/big", "--models"]
        with patch("sys.argv", argv), patch.dict(os.environ, {"CLAUDE_LIGHT_TWEAKS": "nope"}), \
                patch.object(tools, "install_shims") as install, \
                patch.object(cli.PROVIDERS["claude"], "model_ids", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main()
        install.assert_not_called()  # --models exits before
        argv = ["claude-light", "--models"]
        with patch("sys.argv", argv), patch.dict(os.environ, {"CLAUDE_LIGHT_TWEAKS": "nope"}), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(SystemExit):
            cli.main()
        self.assertIn("tweaks: unknown tweak 'nope'", err.getvalue())


if __name__ == "__main__":
    unittest.main()
