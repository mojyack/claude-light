"""Edits (the enable-edit-tool tweak): the trained tool formats and the edit command."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from claude_light import agent, cli, sessions, tools, tweaks
from claude_light.sandbox import Sandbox


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(os.path.realpath(tmp.name))
        cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, cwd)

    def file(self, text, name="f.py"):
        (self.dir / name).write_text(text)
        return name

    def tool(self, name, **inp):
        return tools.run_edit(name, inp)

    def text(self, name="f.py"):
        return (self.dir / name).read_text()


class ReplaceTests(Base):
    def test_replace_once(self):
        f = self.file("a = 1\nb = 2\nc = 3\n")
        out, err = self.tool("replace", file_path=f, old_string="b = 2\n", new_string="b = 20\nb2 = 0\n")
        self.assertFalse(err, out)
        self.assertEqual(self.text(), "a = 1\nb = 20\nb2 = 0\nc = 3\n")
        self.assertIn("line 2", out)

    def test_not_unique(self):
        f = self.file("x = 1\ny\nx = 1\n")
        out, err = self.tool("replace", file_path=f, old_string="x = 1", new_string="x = 2")
        self.assertTrue(err)
        self.assertIn("found 2 times (at lines 1, 3)", out)
        self.assertEqual(self.text(), "x = 1\ny\nx = 1\n")
        out, err = self.tool("replace", file_path=f, old_string="x = 1", new_string="x = 2",
                             expected_replacements=3)
        self.assertIn("found 2 times (at lines 1, 3); expected 3", out)
        out, err = self.tool("replace", file_path=f, old_string="x = 1", new_string="x = 2",
                             expected_replacements=2)
        self.assertFalse(err, out)
        self.assertIn("(2 places)", out)
        self.assertEqual(self.text(), "x = 2\ny\nx = 2\n")

    def test_not_found_hints(self):
        f = self.file("def f():\n    if x:\n        return 1\n    return 2\n")
        out, err = self.tool("replace", file_path=f, old_string="if x:\n    return 1", new_string="")
        self.assertTrue(err)
        self.assertIn("at line 2 with different whitespace", out)
        self.assertIn("     2\t    if x:", out)
        out, err = self.tool("replace", file_path=f, old_string="def f():\n    if y:\n        return 1",
                             new_string="z")
        self.assertIn("closest text, lines 1-3", out)
        out, err = self.tool("replace", file_path=f, old_string="nothing like it", new_string="z")
        self.assertTrue(err)
        self.assertTrue(out.endswith("old_string not found.\nNothing was changed."), out)

    def test_create_and_missing(self):
        out, err = self.tool("replace", file_path="new/dir/g.txt", old_string="", new_string="hi\n")
        self.assertFalse(err, out)
        self.assertEqual(self.text("new/dir/g.txt"), "hi\n")
        out, err = self.tool("replace", file_path="missing", old_string="a", new_string="b")
        self.assertTrue(err)
        self.assertIn("no such file", out)
        out, err = self.tool("replace", file_path="new/dir/g.txt", old_string="", new_string="x")
        self.assertTrue(err)  # an empty old_string does not overwrite
        out, err = self.tool("write_file", file_path="new/dir/g.txt", content="over\n")
        self.assertEqual((out, err, self.text("new/dir/g.txt")), ("overwrote new/dir/g.txt", False, "over\n"))

    def test_same_text_and_binary(self):
        f = self.file("a\n")
        self.assertTrue(self.tool("replace", file_path=f, old_string="a", new_string="a")[1])
        (self.dir / "b").write_bytes(b"a\0b")
        self.assertIn("binary", self.tool("replace", file_path="b", old_string="a", new_string="c")[0])

    def test_crlf_and_mode_kept(self):
        (self.dir / "w.txt").write_bytes(b"one\r\ntwo\r\n")
        os.chmod(self.dir / "w.txt", 0o741)
        out, err = self.tool("replace", file_path="w.txt", old_string="one\ntwo", new_string="1\n2")
        self.assertFalse(err, out)
        self.assertEqual((self.dir / "w.txt").read_bytes(), b"1\r\n2\r\n")
        self.assertEqual(os.stat(self.dir / "w.txt").st_mode & 0o777, 0o741)


class TextEditorTests(Base):
    def editor(self, **inp):
        return self.tool("str_replace_based_edit_tool", **inp)

    def test_commands(self):
        f = self.file("".join(f"line {i}\n" for i in range(1, 6)))
        self.assertEqual(self.editor(command="view", path=f, view_range=[2, 3]),
                         ("     2\tline 2\n     3\tline 3", False))
        self.assertFalse(self.editor(command="str_replace", path=f, old_str="line 4", new_str="LINE 4")[1])
        self.assertFalse(self.editor(command="insert", path=f, insert_line=0, new_str="top")[1])
        self.assertTrue(self.text().startswith("top\nline 1\n"))
        self.assertIn("LINE 4", self.text())
        out, err = self.editor(command="str_replace", path=f, old_str="nope", new_str="x")
        self.assertIn("old_str not found", out)
        self.assertEqual(self.editor(command="create", path="n.txt", file_text="n\n"), ("created n.txt", False))
        self.assertEqual(self.text("n.txt"), "n\n")
        self.assertIn("f.py", self.editor(command="view", path=".")[0])
        self.assertTrue(self.editor(command="frob", path=f)[1])


class PatchTests(Base):
    def patch(self, text):
        return self.tool("apply_patch", patch=text)

    def test_update_add_delete_move(self):
        self.file("def a():\n    return 1\n\ndef b():\n    return 1\n")
        self.file("gone\n", "old.txt")
        self.file("keep\n", "m1.txt")
        out, err = self.patch(
            "*** Begin Patch\n*** Update File: f.py\n@@ def b():\n-    return 1\n+    return 2\n"
            "*** Add File: sub/n.txt\n+new\n*** Delete File: old.txt\n"
            "*** Update File: m1.txt\n*** Move to: m2.txt\n-keep\n+kept\n*** End Patch\n")
        self.assertFalse(err, out)
        self.assertEqual(self.text(), "def a():\n    return 1\n\ndef b():\n    return 2\n")
        self.assertEqual(self.text("sub/n.txt"), "new\n")
        self.assertFalse((self.dir / "old.txt").exists())
        self.assertEqual(self.text("m2.txt"), "kept\n")
        self.assertFalse((self.dir / "m1.txt").exists())
        self.assertIn("M f.py", out)

    def test_whitespace_fuzz_and_failure_changes_nothing(self):
        self.file("x = 1   \ny = 2\n")
        out, err = self.patch("*** Begin Patch\n*** Update File: f.py\n x = 1\n-y = 2\n+y = 3\n*** End Patch")
        self.assertFalse(err, out)
        self.assertEqual(self.text(), "x = 1   \ny = 3\n")
        self.file("unchanged\n", "u.txt")
        out, err = self.patch("*** Begin Patch\n*** Update File: u.txt\n-unchanged\n+changed\n"
                              "*** Update File: f.py\n-not there\n+z\n*** End Patch")
        self.assertTrue(err)
        self.assertIn("not found", out)
        self.assertEqual(self.text("u.txt"), "unchanged\n")

    def test_bad_patch(self):
        self.assertIn("Begin Patch", self.patch("--- a\n+++ b\n")[0])
        self.assertTrue(self.patch("*** Begin Patch\n*** Frob File: x\n*** End Patch")[1])


class CommandTests(Base):
    def run_edit_command(self, args, stdin):
        bin_dir = self.dir / "bin"
        tweaks.write_script(bin_dir, "edit", "from claude_light.edit import main\nmain()\n")
        return subprocess.run([bin_dir / "edit"] + args, input=stdin, capture_output=True, text=True)

    def test_blocks(self):
        f = self.file("a\nb\nc\n")
        p = self.run_edit_command([f], "<<<<<<< SEARCH\na\n=======\nA\n>>>>>>> REPLACE\n"
                                       "<<<<<<< SEARCH\nc\n=======\n>>>>>>> REPLACE\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.text(), "A\nb\n")
        p = self.run_edit_command([f], "<<<<<<< SEARCH\nb\n=======\nB\n>>>>>>> REPLACE\n"
                                       "<<<<<<< SEARCH\nzzz\n=======\nB\n>>>>>>> REPLACE\n")
        self.assertEqual(p.returncode, 1)
        self.assertIn("edit 2 of 2: f.py: SEARCH text not found", p.stderr)
        self.assertEqual(self.text(), "A\nb\n")

    def test_usage_and_unclosed(self):
        p = self.run_edit_command([], "")
        self.assertEqual(p.returncode, 2)
        self.assertIn("usage: edit FILE", p.stderr)
        p = self.run_edit_command(["f"], "<<<<<<< SEARCH\na\n")
        self.assertIn("not closed", p.stderr)

    def test_installed_in_path(self):
        f = self.file("old\n")
        with patch.object(tools, "SHIM_DIR", None), patch.object(tools, "_log_dir", None):
            self.addCleanup(lambda: tools._log_dir and __import__("shutil").rmtree(tools._log_dir))
            tools.install_shims({})
            self.assertIsNone(tools.SHIM_DIR)  # only for providers that ask for it
            tools.install_shims({}, edit_command=True)
            out, err, _ = tools.run_bash(
                f"cd {self.dir} && edit {f} <<'END_EDIT'\n<<<<<<< SEARCH\nold\n=======\nnew\n"
                ">>>>>>> REPLACE\nEND_EDIT", 10)
        self.assertFalse(err, out)
        self.assertEqual(out, "edited f.py: line 1, now 1 line\n")
        self.assertEqual(self.text(), "new\n")

    def test_cut_short_by_the_heredoc_delimiter(self):
        # The text has a line "EOF", which ends an <<'EOF' here-document early.
        f = self.file("cat <<'EOF'\nhi\nEOF\n", "s.sh")
        p = self.run_edit_command([f], "<<<<<<< SEARCH\ncat <<'EOF'\nhi\n")
        self.assertEqual(p.returncode, 1)
        self.assertIn("not closed", p.stderr)
        self.assertIn("delimiter the text does not contain", p.stderr)
        self.assertEqual(self.text(f), "cat <<'EOF'\nhi\nEOF\n")


class SandboxTests(Base):
    def test_edit_tool_obeys_the_sandbox(self):
        try:
            sandbox = Sandbox([str(self.dir / "ok")]) if (self.dir / "ok").mkdir() is None else None
        except OSError as e:
            self.skipTest(str(e))
        self.file("x\n", "ok/a")
        self.file("x\n", "b")
        with patch.object(tools, "SANDBOX", sandbox):
            self.assertFalse(self.tool("replace", file_path="ok/a", old_string="x", new_string="y")[1])
            out, err = self.tool("replace", file_path="b", old_string="x", new_string="y")
        self.assertTrue(err)
        self.assertIn("cannot write", out)
        self.assertEqual((self.text("ok/a"), self.text("b")), ("y\n", "x\n"))


class DisplayTests(unittest.TestCase):
    def shown(self, name, **inp):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            agent.show_tool_use({"name": name, "input": inp})
        return buf.getvalue()

    def test_display(self):
        self.assertEqual(self.shown("replace", file_path="f", old_string="a\nb\n", new_string="a\nc\n"),
                         "[edit] f\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n")
        self.assertEqual(self.shown("replace", file_path="f", old_string="a", new_string="b",
                                    expected_replacements=2),
                         "[edit] f (2 places)\n@@ -1 +1 @@\n-a\n+b\n")
        self.assertEqual(self.shown("write_file", file_path="f", content="1\n2\n"), "[write] f (2 lines)\n")
        self.assertEqual(self.shown("str_replace_based_edit_tool", command="str_replace", path="f",
                                    old_str="a", new_str="b"), "[edit] f\n@@ -1 +1 @@\n-a\n+b\n")
        self.assertEqual(self.shown("str_replace_based_edit_tool", command="view", path="f", view_range=[1, 9]),
                         "[view] f 1-9\n")
        self.assertEqual(self.shown("apply_patch", patch="*** Begin Patch\n*** Update File: f\n-a\n+b\n*** End Patch\n"),
                         "[patch]\n*** Update File: f\n-a\n+b\n")


class TweakTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sessions = Path(tmp.name)

    def test_tools_only_with_the_tweak(self):
        names = lambda: [t["name"] for t in tools.model_tools([tools.TEXT_EDITOR_TOOL])]
        with patch.object(tools, "EDIT_TOOL_ON", False):
            self.assertEqual(names(), ["bash", "view_image"])
        with patch.object(tools, "EDIT_TOOL_ON", True):
            self.assertEqual(names(), ["bash", "view_image", "str_replace_based_edit_tool"])

    def test_cli_turns_it_on(self):
        for spec, on in (("", False), ("enable-edit-tool", True)):
            with self.subTest(spec=spec), patch("sys.argv", ["claude-light", "-T", spec, "x"]), \
                    patch.object(tools, "EDIT_TOOL_ON", None), \
                    patch.object(tools, "install_shims") as install, \
                    patch.object(cli.PROVIDERS["claude"], "authenticate"), \
                    patch.object(cli, "run_turn", return_value="end_turn"), \
                    patch.object(sessions, "SESSION_DIR", self.sessions), \
                    contextlib.redirect_stdout(io.StringIO()):
                cli.main()
                self.assertIs(tools.EDIT_TOOL_ON, on)
                self.assertFalse(install.call_args.args[1])  # the edit command is for Muse

    def test_muse_gets_the_edit_command(self):
        from claude_light.providers import muse_chat
        for spec, on in (("", False), ("enable-edit-tool", True)):
            with self.subTest(spec=spec), patch("sys.argv", ["claude-light", "-p", "muse-chat", "-T", spec, "x"]), \
                    patch.object(tools, "EDIT_TOOL_ON", None), \
                    patch.object(tools, "install_shims") as install, \
                    patch.object(muse_chat, "authenticate"), patch.object(muse_chat, "resolve"), \
                    patch.object(cli, "run_turn", return_value="end_turn"), \
                    patch.object(sessions, "SESSION_DIR", self.sessions), \
                    contextlib.redirect_stdout(io.StringIO()):
                cli.main()
                self.assertIs(install.call_args.args[1], on)
                self.assertEqual("edit FILE <<'END_EDIT'" in muse_chat.protocol([]), on)


if __name__ == "__main__":
    unittest.main()
