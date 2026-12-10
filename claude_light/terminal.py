"""Terminal rendering, activity indicator, and readline input."""
import atexit
import ctypes
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

try:
    # Importing readline makes input() use it for line editing. Without it
    # the tty's cooked mode erases byte-by-byte / column-by-column, which
    # garbles multibyte, double-width input (e.g. Japanese) on backspace.
    import readline  # noqa: F401
except ImportError:
    pass


def _color_ok(stream):
    return (stream.isatty() and not os.environ.get("NO_COLOR")
            and os.environ.get("TERM") != "dumb")


COLOR = _color_ok(sys.stdout)
ERR_COLOR = _color_ok(sys.stderr)
# SGR codes per kind of text. The model's own text stays uncolored.
USER, TOOL, META, ASK, ERROR, EVENT = "1", "36", "2", "33", "31", "35"
DIFF_ADD, DIFF_DEL = "32", "31"  # lines an edit adds / removes
TAG = "1;34"  # the [bash] / [image] / ... tag in front of a tool call
PROMPT = "1;32"


def c(kind, text, enabled=None):
    """Wrap text in an ANSI color for its kind (if color is enabled)."""
    if not (COLOR if enabled is None else enabled):
        return text
    return f"\033[{kind}m{text}\033[0m"


def say(text, kind=None):
    """Print a line (in the color for `kind`, if given) and flush."""
    print(c(kind, text) if kind else text, flush=True)


def tagged(tag, rest, kind):
    """A "[tag] rest" line: the tag in the common TAG color, the rest in
    the color for `kind`."""
    return c(TAG, tag) + (" " + c(kind, rest) if rest else "")


def say_tagged(tag, rest, kind):
    print(tagged(tag, rest, kind), flush=True)


def color_event(text):
    """Event text in the EVENT color, with each line's leading [event] tag
    in the TAG color."""
    out = []
    for ln in text.split("\n"):
        if ln.startswith("[event] "):
            out.append(tagged("[event]", ln[len("[event] "):], EVENT))
        else:
            out.append(c(EVENT, ln))
    return "\n".join(out)


_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")


def render_text(text):
    """The model's text with markdown **strong** shown in bold (markers
    dropped), leaving fenced code blocks and `inline code` untouched."""
    if not COLOR:
        return text
    out, fenced = [], False
    for ln in text.split("\n"):
        if ln.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced:
            parts = ln.split("`")
            for i in range(0, len(parts), 2):  # even: outside inline code
                parts[i] = _BOLD_RE.sub("\033[1m\\1\033[22m", parts[i])
            ln = "`".join(parts)
        out.append(ln)
    return "\n".join(out)


def rl_prompt(prompt, kind):
    """A readline prompt in the color for `kind`, leaving user text bold.

    Escape sequences in a readline prompt must be wrapped in \\001/\\002
    so readline does not count them as visible columns.
    """
    if not COLOR:
        return prompt
    return f"\001\033[{kind}m\002{prompt}\001\033[0;{USER}m\002"


def ask(prompt, prompt_kind):
    """input() with a colored prompt and bold user text."""
    if not COLOR:
        return input(prompt)
    try:
        return input(rl_prompt(prompt, prompt_kind))
    finally:
        sys.stdout.write("\033[0m")
        sys.stdout.flush()


class Activity:
    """A transient status line saying what claude-light is waiting for
    (the API or a command) and for how long, redrawn by SIGALRM (no
    threads: blocking calls are retried after the handler, PEP 475).
    Only on a terminal; erased again before anything else is printed.
    """

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, label, kind, start=None):
        self.label, self.kind = label, kind
        self.start = time.monotonic() if start is None else start
        self.frame = 0
        self.on = False

    def _draw(self, *_):
        if not self.on:
            return
        spin = self.FRAMES[self.frame % len(self.FRAMES)]
        self.frame += 1
        secs = time.monotonic() - self.start
        sys.stdout.write(f"\r\033[K{c(self.kind, f'{spin} {self.label} {secs:.0f}s')}")
        sys.stdout.flush()

    def __enter__(self):
        if COLOR:
            self.on = True
            signal.signal(signal.SIGALRM, self._draw)
            self._draw()
            signal.setitimer(signal.ITIMER_REAL, 0.1, 0.1)
        return self

    def __exit__(self, *_):
        if self.on:
            signal.setitimer(signal.ITIMER_REAL, 0)
            self.on = False
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()


PENDING = object()  # LineReader.feed(): no complete line yet


class LineReader:
    """Prompt input that can be multiplexed with poll().

    input() blocks, so the idle prompt uses GNU readline's callback API
    (through ctypes, on the library the readline module is linked to):
    poll() waits on stdin together with timeouts, and each readable byte
    is handed to rl_callback_read_char(). The prompt can be taken down
    and put back with the partially typed text intact, so events can be
    printed (and turns run) while the user is typing. Falls back to plain
    line reads when stdin is not a terminal or readline is unavailable.

    Ctrl-G opens the typed text in $VISUAL/$EDITOR and puts the saved
    result (possibly several lines) back at the prompt.
    """

    def __init__(self):
        self.rl = None
        self.prompt = None
        self.active = False
        self.lines = []
        self.edit_requested = False
        if not sys.stdin.isatty() or "readline" not in sys.modules:
            return
        try:
            rl = ctypes.CDLL(readline.__file__)
            libc = ctypes.CDLL(None)
            libc.free.argtypes = [ctypes.c_void_p]
            handler_t = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
            rl.rl_callback_handler_install.argtypes = [ctypes.c_char_p, handler_t]
            command_t = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_int)
            rl.rl_bind_key.argtypes = [ctypes.c_int, command_t]
            rl.rl_ding.restype = ctypes.c_int
            # Let Ctrl-C reach Python (KeyboardInterrupt out of poll())
            # instead of readline's own handler.
            ctypes.c_int.in_dll(rl, "rl_catch_signals").value = 0
        except (OSError, AttributeError, ValueError):
            return

        def on_line(ptr):
            if ptr is None:
                self.lines.append(None)  # EOF (Ctrl-D on an empty line)
            else:
                self.lines.append(ctypes.string_at(ptr).decode("utf-8", "replace"))
                libc.free(ptr)
            rl.rl_callback_handler_remove()
            self.active = False

        def on_ctrl_g(count, key):
            # Only flag it: the editor runs from feed(), once readline
            # has returned and the terminal can be handed over.
            if self.active:
                self.edit_requested = True
            else:
                rl.rl_ding()  # e.g. input() in ask()
            return 0

        self._on_line = handler_t(on_line)  # keep references
        self._on_ctrl_g = command_t(on_ctrl_g)
        rl.rl_bind_key(ord("G") & 0x1f, self._on_ctrl_g)
        self.rl = rl
        atexit.register(self.hide)

    def show(self, prompt, kind, text=""):
        """Display the prompt (with `text` already typed)."""
        self.prompt = (prompt, kind)
        self.edit_requested = False
        if self.rl is None:
            sys.stdout.write(c(kind, prompt))
            sys.stdout.flush()
        else:
            self.rl.rl_callback_handler_install(
                rl_prompt(prompt, kind).encode(), self._on_line)
            if text:
                readline.insert_text(text)
                readline.redisplay()
        self.active = True

    def hide(self):
        """Take the prompt off the screen; returns the partially typed text."""
        if not self.active:
            return ""
        self.active = False
        if self.rl is None:
            sys.stdout.write("\n")
            sys.stdout.flush()
            return ""
        text = readline.get_line_buffer()
        # Erases every screen line of the prompt (the text can span
        # several, wrapped or edited in with Ctrl-G) and leaves the
        # cursor at the start of the first.
        self.rl.rl_clear_visible_line()
        self.rl.rl_callback_handler_remove()
        sys.stdout.write("\r\033[0m\033[K")
        sys.stdout.flush()
        return text

    def reshow(self, text=""):
        self.show(*self.prompt, text)

    def feed(self):
        """stdin is readable: returns a complete line, None on EOF, or
        PENDING if the line is not finished yet."""
        if self.rl is None:
            line = sys.stdin.readline()
            self.active = False
            return line.rstrip("\n") if line else None
        self.rl.rl_callback_read_char()
        if self.edit_requested and not self.lines:
            self.edit()
        if not self.lines:
            return PENDING
        line = self.lines.pop(0)
        if COLOR:
            sys.stdout.write("\033[0m")
        if line is None:
            sys.stdout.write("\n")
        elif line.strip():
            readline.add_history(line)
        sys.stdout.flush()
        return line

    def edit(self):
        """Edit the typed text in $VISUAL/$EDITOR (Ctrl-G) and put the
        result back at the prompt (unchanged if the editor failed)."""
        self.edit_requested = False
        typed = self.hide()  # also gives the terminal back to cooked mode
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        fd, path = tempfile.mkstemp(prefix="claude-light-", suffix=".md")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(typed)
            # Ctrl-C belongs to the editor; keep Python from dying on it
            # but give the editor the default disposition back.
            old = signal.signal(signal.SIGINT, signal.SIG_IGN)
            try:
                rc = subprocess.call(
                    ["sh", "-c", editor + ' "$1"', "sh", path],
                    preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
            finally:
                signal.signal(signal.SIGINT, old)
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read().rstrip()
        except OSError as e:
            rc, text = None, ""
            say_tagged("[editor]", str(e), ERROR)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        if rc:
            say_tagged("[editor]", f"exited with {rc}", ERROR)
        self.reshow(text if rc == 0 else typed)




def tmux_window_name(name):
    """Name the tmux window this runs in `name`, until exit.

    Only from a terminal: a claude-light run by another's bash tool
    (stdin at /dev/null) leaves the user's window alone. The old name and
    automatic-rename setting are put back at exit."""
    pane = os.environ.get("TMUX_PANE")
    if not pane or not os.environ.get("TMUX") or not sys.stdin.isatty():
        return

    def tmux(*args):
        return subprocess.run(["tmux", *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True)

    try:
        old = tmux("display-message", "-p", "-t", pane, "#{window_name}")
        # Window-local value only: empty when it is inherited.
        auto = tmux("show-options", "-wqv", "-t", pane, "automatic-rename")
        if old.returncode or tmux("rename-window", "-t", pane, name).returncode:
            return
    except OSError:  # no tmux binary
        return
    old_name, old_auto = old.stdout.rstrip("\n"), auto.stdout.strip()

    def restore():
        try:
            tmux("rename-window", "-t", pane, old_name)
            # rename-window turned automatic-rename off for the window.
            if old_auto:
                tmux("set-option", "-w", "-t", pane, "automatic-rename", old_auto)
            else:
                tmux("set-option", "-wu", "-t", pane, "automatic-rename")
        except OSError:
            pass

    atexit.register(restore)
