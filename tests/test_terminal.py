"""tmux window naming, with tmux itself mocked."""
import os
import subprocess
import unittest
from unittest.mock import patch

from claude_light import terminal

TMUX_ENV = {"TMUX": "/tmp/tmux-1000/default,1,0", "TMUX_PANE": "%7"}


class TmuxWindowNameTests(unittest.TestCase):
    def run_it(self, env, tty=True, auto=""):
        calls, exits = [], []

        def run(args, **kw):
            calls.append(args[1:])
            out = {"display-message": "old name\n", "show-options": auto}.get(args[1], "")
            return subprocess.CompletedProcess(args, 0, out, "")

        with patch.dict(os.environ, env, clear=True), \
                patch("sys.stdin.isatty", return_value=tty), \
                patch("subprocess.run", run), \
                patch("atexit.register", exits.append):
            terminal.tmux_window_name("codex")
            for f in exits:
                f()
        return calls

    def test_renames_and_restores(self):
        calls = self.run_it(TMUX_ENV)
        self.assertIn(["rename-window", "-t", "%7", "codex"], calls)
        self.assertEqual(calls[-2:], [["rename-window", "-t", "%7", "old name"],
                                      ["set-option", "-wu", "-t", "%7", "automatic-rename"]])

    def test_restores_window_local_automatic_rename(self):
        calls = self.run_it(TMUX_ENV, auto="off\n")
        self.assertEqual(calls[-1], ["set-option", "-w", "-t", "%7", "automatic-rename", "off"])

    def test_outside_tmux(self):
        self.assertEqual(self.run_it({}), [])

    def test_not_from_a_terminal(self):
        # e.g. run by another claude-light's bash tool
        self.assertEqual(self.run_it(TMUX_ENV, tty=False), [])

    def test_no_tmux_binary(self):
        with patch.dict(os.environ, TMUX_ENV, clear=True), \
                patch("sys.stdin.isatty", return_value=True), \
                patch("subprocess.run", side_effect=FileNotFoundError), \
                patch("atexit.register") as register:
            terminal.tmux_window_name("codex")
        register.assert_not_called()


if __name__ == "__main__":
    unittest.main()
