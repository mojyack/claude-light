"""Tool schemas, file edits, image loading, and foreground/background shell jobs."""
import atexit
import base64
import itertools
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from .terminal import ASK, META, TOOL, Activity, ask, say

BASH_TOOL = {
    "name": "bash",
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "timeout": {"type": "integer", "description": "Seconds; default 120, max 600."},
            "background": {
                "type": "boolean",
                "description": "Return at once; later output and the exit arrive as [event] messages.",
            },
        },
        "required": ["command"],
    },
}

VIEW_IMAGE_TOOL = {
    "name": "view_image",
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
        },
        "required": ["path"],
    },
}

# Whether the model gets a file edit tool (the enable-edit-tool tweak),
# in the format its provider's models were trained on: Anthropic's text
# editor, Codex's apply_patch, the Gemini CLI's replace and write_file,
# or for Muse an edit command (edit.main).
EDIT_TOOL_ON = False


def model_tools(edit_tools=(), search_tools=()):
    """The tools given to the model, in the common (Anthropic) schema;
    edit_tools / search_tools: the provider's trained ones, given with
    EDIT_TOOL_ON / WEB_SEARCH_ON (a search tool a provider's server runs
    has a type of its own and no input_schema)."""
    return ([BASH_TOOL, VIEW_IMAGE_TOOL] + (list(edit_tools) if EDIT_TOOL_ON else [])
            + (list(search_tools) if WEB_SEARCH_ON else []))


TEXT_EDITOR_TOOL = {"type": "text_editor_20250728", "name": "str_replace_based_edit_tool"}

# Whether the model gets a web search tool (the enable-web-search tweak),
# in the form its provider's models were trained on:
# - Claude: Anthropic's server-side search, run by the API within a reply.
#   Its calls and results come back as server_tool_use and
#   web_search_tool_result blocks, kept in the history as they are (the
#   results are encrypted; the model reads them back on later requests).
# - Codex: the Responses API's built-in web_search, also run by the
#   server; its web_search_call items are replayed with the rest.
# - Antigravity: the Gemini CLI's google_web_search, a function tool that
#   claude-light runs as a request of its own with Google Search
#   grounding (agy.web_search).
# - Muse: its own search tools on its server (allowed in the protocol).
# Searches run by a server are shown from "web_search" display blocks
# (agent.show_server_block), which no provider sends back.
WEB_SEARCH_ON = False
# max_uses: searches per request, so a reply cannot run away with them.
WEB_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 5}
CODEX_WEB_SEARCH_TOOL = {"type": "web_search"}
GEMINI_WEB_SEARCH_TOOL = {
    "name": "google_web_search",
    "description": ("Performs a web search using Google Search (via the Gemini API) and"
                    " returns the results. This tool is useful for finding information on"
                    " the internet based on a query."),
    "input_schema": {"type": "object", "properties": {
        "query": {"type": "string",
                  "description": "The search query to find information on the web."},
    }, "required": ["query"]},
}
# Search tools claude-light runs itself (by provider.web_search).
WEB_SEARCH_TOOL_NAMES = ("google_web_search",)

# apply_patch is a freeform tool (not JSON) with this grammar, as in the
# Codex CLI.
APPLY_PATCH_GRAMMAR = r'''start: begin_patch hunk+ end_patch
begin_patch: "*** Begin Patch" LF
end_patch: "*** End Patch" LF?

hunk: add_hunk | delete_hunk | update_hunk
add_hunk: "*** Add File: " filename LF add_line+
delete_hunk: "*** Delete File: " filename LF
update_hunk: "*** Update File: " filename LF change_move? change?

filename: /(.+)/
add_line: "+" /(.*)/ LF -> line

change_move: "*** Move to: " filename LF
change: (change_context | change_line)+ eof_line?
change_context: ("@@" | "@@ " /(.+)/) LF
change_line: ("+" | "-" | " ") /(.*)/ LF
eof_line: "*** End of File" LF

%import common.LF
'''
APPLY_PATCH_TOOL = {
    "type": "custom", "name": "apply_patch",
    "description": "Use the `apply_patch` tool to edit files. This is a FREEFORM tool, so do not wrap the patch in JSON.",
    "format": {"type": "grammar", "syntax": "lark", "definition": APPLY_PATCH_GRAMMAR},
}
GEMINI_EDIT_TOOLS = [
    {"name": "replace",
     "description": ("Replaces text within a file. By default, replaces a single occurrence,"
                     " but can replace multiple occurrences when expected_replacements is"
                     " specified. old_string must match the file exactly, including all"
                     " whitespace and indentation, with enough context to be unique."),
     "input_schema": {"type": "object", "properties": {
         "file_path": {"type": "string"},
         "old_string": {"type": "string"},
         "new_string": {"type": "string"},
         "expected_replacements": {"type": "integer",
                                   "description": "Number of replacements expected; default 1."},
     }, "required": ["file_path", "old_string", "new_string"]}},
    {"name": "write_file",
     "description": "Writes content to a file, creating it (and its directories) or overwriting it.",
     "input_schema": {"type": "object", "properties": {
         "file_path": {"type": "string"}, "content": {"type": "string"},
     }, "required": ["file_path", "content"]}},
]
EDIT_TOOL_NAMES = ("str_replace_based_edit_tool", "apply_patch", "replace", "write_file")


def edit_request(name, inp):
    """A call of one of EDIT_TOOL_NAMES -> an edit.run() request."""
    if name == "apply_patch":
        return {"op": "patch", "patch": inp.get("patch") or ""}
    if name == "replace":
        count = inp.get("expected_replacements")
        return {"op": "replace", "path": inp.get("file_path"),
                "edits": [(inp.get("old_string") or "", inp.get("new_string") or "",
                           1 if count in (None, "") else int(count))]}
    if name == "write_file":
        return {"op": "create", "path": inp.get("file_path"), "text": inp.get("content") or ""}
    command, path = inp.get("command"), inp.get("path")
    if command == "str_replace":
        return {"op": "replace", "path": path, "name": "old_str",
                "edits": [(inp.get("old_str") or "", inp.get("new_str") or "", 1)]}
    if command == "create":
        return {"op": "create", "path": path, "text": inp.get("file_text") or ""}
    if command == "insert":
        return {"op": "insert", "path": path, "line": inp.get("insert_line"),
                "text": inp.get("new_str", inp.get("insert_text")) or ""}
    if command == "view":
        return {"op": "view", "path": path, "view_range": inp.get("view_range")}
    return {"op": command}


def run_edit(name, inp):
    """Run an edit tool call; returns (output, is_error). With a sandbox,
    a change runs in a child process entered into it."""
    from . import edit
    try:
        req = edit_request(name, inp)
    except (TypeError, ValueError) as e:
        return f"invalid arguments: {e}", True
    if SANDBOX and req["op"] != "view":
        return edit.run_child(req, SANDBOX.enter)
    return edit.run(req)


def sniff_image(data):
    """Media type of an image the API accepts, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def view_image(path):
    """Returns (tool_result content, is_error)."""
    try:
        data = Path(path).expanduser().read_bytes()
    except OSError as e:
        return f"cannot read {path}: {e}", True
    media_type = sniff_image(data)
    if media_type is None:
        return f"{path}: not PNG, JPEG, GIF or WebP", True
    return [
        {"type": "text", "text": f"{path} ({media_type}, {len(data):,} bytes)"},
        {"type": "image", "source": {
            "type": "base64", "media_type": media_type,
            "data": base64.b64encode(data).decode("ascii"),
        }},
    ], False


class Job:
    """A command running in the background, started by the model
    (bash with background=true) or by the user (Ctrl-C, then b).

    Its output goes straight to a log file (never a pipe, which would
    stall the command while claude-light is busy waiting for the API).
    New output and the exit are reported to the model as events.
    """

    def __init__(self, proc, log, command):
        self.id = next(_job_ids)
        self.proc = proc
        self.log = log
        self.command = command
        self.reported = 0           # log bytes already shown to the model
        self.size = 0               # log size at the last check
        self.changed_at = None      # when new output was last seen
        self.pending_since = None   # first unreported change
        self.truncated = False      # some output was left out; keep the log
        JOBS.append(self)


JOBS = []  # running background jobs
_job_ids = itertools.count(1)
EVENT_QUIET = 2.0          # wait for output to pause this long before waking
EVENT_MAX_DELAY = 10.0     # ...but no longer than this after the first change
EVENT_MIN_INTERVAL = 30.0  # at most one wake-up per this many seconds
EVENT_MAX_BYTES = 4000     # new output shown per job per event (the tail)
OUTPUT_MAX_CHARS = 8000    # output shown of a foreground command (the tail)
_last_wake = -EVENT_MIN_INTERVAL


# Per-process directory for command output, under $TMPDIR or /tmp. A log
# whose output was shown only in part is kept (the model was told where it
# is) until the directory is removed at exit. The shims live in it too.
_log_dir = None


# The sandbox.Sandbox the model's commands run in (--sandbox), or None.
SANDBOX = None

# Directory of the shims put first in the commands' PATH (see tweaks.py),
# or None.
SHIM_DIR = None


def tmp_dir():
    global _log_dir
    if _log_dir is None:
        _log_dir = Path(tempfile.mkdtemp(prefix="claude-light-"))
    return _log_dir


def new_log():
    return tmp_dir() / f"{time.strftime('%Y%m%d-%H%M%S')}-{time.monotonic_ns()}.log"


def install_shims(tweaks, edit_command=False):
    """Set up the shims for all commands from now on: those enforcing the
    tweaks (tweaks.parse), and the edit command (edit.main) if asked for
    (for a provider without client tools)."""
    global SHIM_DIR
    from . import tweaks as tweaks_mod
    bin_dir = tmp_dir() / "bin"
    installed = tweaks_mod.install(tweaks, bin_dir)
    if edit_command:
        tweaks_mod.write_script(bin_dir, "edit", "from claude_light.edit import main\nmain()\n")
        installed = True
    SHIM_DIR = str(bin_dir.resolve()) if installed else None


# The command goes to bash in the environment, not in its arguments: there
# it would be in the command line of the shell (and of its subshells), and
# "pgrep -f pattern" or "pkill -f pattern" would match the shell running
# it. The variable is unset before the command runs.
BASH_ARGS = ["bash", "-c", 'eval "unset CLAUDE_LIGHT_COMMAND;$CLAUDE_LIGHT_COMMAND"']


def command_env(command):
    env = dict(os.environ, CLAUDE_LIGHT_COMMAND=command)
    env.pop("CLAUDE_LIGHT_TWEAKS", None)
    if SHIM_DIR:
        # Added to, not replaced: when claude-light runs under another
        # one, that one's shims are in PATH too and must be skipped.
        outer = env.get("CLAUDE_LIGHT_SHIMS")
        env["CLAUDE_LIGHT_SHIMS"] = SHIM_DIR + (os.pathsep + outer if outer else "")
        env["PATH"] = SHIM_DIR + os.pathsep + env.get("PATH", "")
    return env


def start_command(command):
    """Start a command detached from the terminal (in SANDBOX if set);
    returns (proc, log). The log is deleted once the output has been read
    (foreground) or the job has exited and its last output been reported
    (background), unless the output was shown only in part. The log and
    /dev/null are opened here, outside the sandbox, so they work whatever
    it allows."""
    log = new_log()
    with open(log, "wb") as f:
        p = subprocess.Popen(
            BASH_ARGS, env=command_env(command), stdin=subprocess.DEVNULL,
            stdout=f, stderr=subprocess.STDOUT, start_new_session=True,
            preexec_fn=SANDBOX.enter if SANDBOX else None,
        )
    return p, log


def job_new_output(j):
    """Unreported output of a job (its tail if long); marks it reported."""
    try:
        size = j.log.stat().st_size
    except OSError:
        return None
    if size <= j.reported:
        return None
    with open(j.log, "rb") as f:
        start = max(j.reported, size - EVENT_MAX_BYTES)
        f.seek(start)
        data = f.read(size - start)
    skipped = start - j.reported
    j.reported = j.size = size
    j.pending_since = None
    text = data.decode("utf-8", "replace")
    if skipped:
        j.truncated = True
        text = f"(... {skipped:,} earlier bytes omitted; full output in {j.log} ...)\n" + text
    return text


def job_event_text(j, exited):
    out = job_new_output(j)
    if exited and not j.truncated:
        j.log.unlink(missing_ok=True)
    head = f"[event] job {j.id} (`{j.command}`)"
    parts = []
    if out:
        parts.append(f"{head} new output:\n{out.rstrip(chr(10))}")
    if exited:
        parts.append(f"{head} exited with status {j.proc.returncode}.")
    return "\n".join(parts) or None


def collect_events(exited_only=False):
    """Event text for all jobs (or only those that have exited, as checked
    before every API call); exited jobs are dropped. None if nothing new."""
    texts = []
    for j in JOBS[:]:
        exited = j.proc.poll() is not None
        if exited:
            JOBS.remove(j)
        if exited or not exited_only:
            texts.append(job_event_text(j, exited))
    return "\n".join(t for t in texts if t) or None


def poll_jobs():
    """Check background jobs while idle; returns the event text to wake
    the model with, or None. New output is batched (EVENT_QUIET /
    EVENT_MAX_DELAY) and wake-ups are rate-limited (EVENT_MIN_INTERVAL)."""
    global _last_wake
    now = time.monotonic()
    ready = False
    for j in JOBS:
        try:
            size = j.log.stat().st_size
        except OSError:
            continue
        if size != j.size:
            j.size, j.changed_at = size, now
            if j.pending_since is None:
                j.pending_since = now
        if j.proc.poll() is not None:
            ready = True
        elif j.pending_since is not None and (
                now - j.changed_at >= EVENT_QUIET
                or now - j.pending_since >= EVENT_MAX_DELAY):
            ready = True
    if not ready or now - _last_wake < EVENT_MIN_INTERVAL:
        return None
    _last_wake = now
    return collect_events()


def run_bash(command, timeout, background=False):
    """Run a command; returns (output, is_error, user_note).

    user_note is None normally, or the message the user typed after
    interrupting the command with Ctrl-C. If the user chose to end the
    turn instead, the command is killed and KeyboardInterrupt is raised.

    The command runs in its own session with stdin at /dev/null: it cannot
    read from or grab the terminal (no hanging on a password prompt or an
    editor), and the terminal's Ctrl-C reaches only claude-light, which
    then decides what happens to the command's process group.
    """
    p, log = start_command(command)
    if background:
        job = Job(p, log, command)
        return f"(job {job.id}: pgid {p.pid}, log {log})", False, None
    timeout = max(1, min(int(timeout or 120), 600))
    start = time.monotonic()
    note = user_note = job = None
    end_turn = False
    while True:
        try:
            # The deadline counts from the start, prompts included.
            with Activity("running command", TOOL, start):
                p.wait(timeout=max(0, start + timeout - time.monotonic()))
            break
        except subprocess.TimeoutExpired:
            note = f"(timed out after {timeout}s)"
            kill_group(p)
            break
        except KeyboardInterrupt:
            elapsed = time.monotonic() - start
            action, user_note = ask_after_interrupt()
            if action == "cancel":
                if p.poll() is not None:
                    break  # finished while the prompt was open
                say("[still waiting]", META)
                continue
            if action == "bg":
                job = Job(p, log, command)
                note = (f"(moved to background by the user after"
                        f" {elapsed:.0f}s: job {job.id}, pgid {p.pid},"
                        f" log {log})")
            else:
                kill_group(p)
                note = f"(killed by the user after {elapsed:.0f}s)"
                end_turn = user_note is None
            break
    data = log.read_bytes()
    out = data.decode("utf-8", "replace")
    omitted = len(out) - OUTPUT_MAX_CHARS
    if omitted > 0:
        out = (f"(... {omitted:,} earlier chars omitted; full output in {log} ...)\n"
               + out[-OUTPUT_MAX_CHARS:])
    if job:
        # Output so far goes into this tool result; events report only
        # what comes after.
        job.reported = job.size = len(data)
        job.truncated = omitted > 0
    elif omitted <= 0:
        log.unlink(missing_ok=True)
    if note:
        out = (out.rstrip("\n") + "\n" if out else "") + note
    result = (out or "(no output)", bool(note) or p.returncode != 0, user_note)
    if end_turn:
        raise BashInterrupted(result)
    return result


class BashInterrupted(KeyboardInterrupt):
    """The user killed a command and chose to end the turn."""

    def __init__(self, result):
        super().__init__()
        self.result = result


def kill_group(p):
    """SIGTERM the command's process group, SIGKILL it if still alive."""
    for sig, grace in ((signal.SIGTERM, 2), (signal.SIGKILL, 5)):
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            return
        try:
            p.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            pass


@atexit.register
def kill_jobs():
    for j in JOBS:
        if j.proc.poll() is None:
            say(f"[killing background job {j.id} (pid {j.proc.pid}): {j.command}]", META)
            kill_group(j.proc)
    if _log_dir is not None:
        shutil.rmtree(_log_dir, ignore_errors=True)


CHECK_ON_IT = ("The command looks stuck. It is still running; check on its state"
               " (output so far, processes) before deciding what to do.")


def ask_after_interrupt():
    """Ask what to do with an interrupted, still running command.

    Returns (action, message): action is "kill", "bg" or "cancel" (keep
    waiting as if Ctrl-C had not been pressed); message is the text for
    the model, or None to end the turn (only with "kill").
    """
    say("[command interrupted] k: kill it / b: keep it running in the"
        " background so the model can check on it / c: cancel, keep waiting", ASK)
    try:
        choice = ask("[K/b/c] ", ASK).strip().lower()
        if choice.startswith("c"):
            return "cancel", None
        bg = choice.startswith("b")
        say("message for the model (empty: "
            + ("ask it to check on the command" if bg else "end the turn")
            + "):", ASK)
        line = ask(">> ", ASK)
    except (EOFError, KeyboardInterrupt):
        print()
        return "kill", None
    if bg:
        return "bg", line if line.strip() else CHECK_ON_IT
    return "kill", line if line.strip() else None


