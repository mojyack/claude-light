"""Command-line options, slash commands, and interactive event loop."""
import argparse
import os
import select
import sys
from .agent import NORMAL_STOPS, run_turn, show_history
from .cache import CacheState, AutoCacheState
from .messages import add_input, repair
from .providers import agy, anthropic, codex, muse_chat
from .providers.base import ApiError
from .sessions import Session, is_turn_start, next_input, turn_tree, turns_after
from .terminal import ASK, LineReader, PENDING, PROMPT, META, ERROR, ask, say, color_event, tmux_window_name
from .sandbox import Sandbox
from . import tools, tweaks
from .tools import JOBS, poll_jobs

PROVIDERS = {"claude": anthropic, "codex": codex, "agy": agy, "muse-chat": muse_chat}
AUTO_CACHE_LABELS = {"codex": "Codex", "agy": "Antigravity", "muse-chat": "Muse"}

SLASH_HELP = """\
/keepalive [on|off]  keep Claude prompt cache warm while idle (default on)
/status              show cache, keep-alive, context and job status
/tree                show the turns of this session as a tree
/goto N              go back (or forward) to just after turn N of /tree
                     (0: the start); typing there starts a new branch,
                     the input of the turn that followed is pre-typed
/goto -N             go back N turns from here (-1: before this turn)
/goto +N             go forward N turns from here (not past a fork)
/delete N            delete turn N of /tree and every turn after it
                     (not one leading to where you are)
/help                this help
Ctrl-G               edit the prompt in $VISUAL/$EDITOR
Anything else is sent to the model."""


def goto(session, node):
    """Move to the end of a turn (None: the empty start) and show the
    conversation up to there. Returns the input of the turn that came
    next (see next_input()) to put at the prompt."""
    old_path = list(session.path_ids)
    session.move(node)
    repair(session.messages)  # e.g. a branch that ended in a crash
    session.save()
    say("-" * 20, META)
    show_history(session.messages)
    say(f"-- moved ({len(session.messages)} messages) --", META)
    return next_input(session, node, old_path)


def go_ahead(session, count, targets, starts):
    """/goto +N: go forward `count` turns from here, to the end of the
    turn as /goto N would; refuses (without moving) at a fork."""
    node = session.path_ids[-1] if session.path_ids else None
    for done in range(count):
        nexts = turns_after(session, node)
        if len(nexts) != 1:
            break
        node = targets[starts.index(nexts[0])]
    else:
        return goto(session, node) or True
    if not nexts:
        say(f"[cannot go forward {plural(count, 'turn')}: {done} ahead of here]", ERROR)
    else:
        where = f"after {plural(done, 'turn')}" if done else "right here"
        choices = " or ".join(f"/goto {starts.index(t)}" for t in nexts)
        say(f"[the way forks {where}: {choices} (see /tree)]", ERROR)
    return True


def plural(n, word):
    return f"{n} {word}{'s' * (n != 1)}"


def delete(session, start, number):
    """Delete turn `number` (first node `start`) and everything after it,
    after asking; with Muse, also the side chats only they referred to."""
    ids = set(session.subtree(start))
    gone = [n["message"] for i, n in enumerate(session.nodes) if i in ids]
    kept = [n["message"] for i, n in enumerate(session.nodes) if i not in ids]
    chats = []
    if session.provider == "muse-chat":
        chats = sorted(muse_chat.side_chats(gone) - muse_chat.side_chats(kept))
    after = sum(map(is_turn_start, gone)) - 1
    counts = [plural(len(gone), "message")] + ([plural(len(chats), "Muse side chat")] if chats else [])
    what = (f"turn {number}" + (f" and the {plural(after, 'turn')} after it" if after else "")
            + f" ({', '.join(counts)})")
    try:
        answer = ask(f"delete {what}? [y/N] ", ASK).strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
        print()
    if answer not in ("y", "yes"):
        say("[not deleted]", META)
        return
    session.delete(start)
    for sid in chats:
        try:
            muse_chat.delete_side_chat(sid)
        except ApiError as e:
            say(f"[could not delete Muse side chat {sid}: {e}]", ERROR)
    say(f"[deleted {what}]", META)
    say("\n".join(turn_tree(session)[0]))  # the numbers have changed


def slash_command(line, cache, session):
    """Handle a claude-light command; returns False if `line` is not one
    (then it goes to Claude, so paths like /etc/hosts still work), else
    True or the text to put at the next prompt (non-empty)."""
    words = line.split()
    if not words:
        return False
    cmd, args = words[0], words[1:]
    if cmd == "/keepalive" and len(args) <= 1:
        if isinstance(cache, AutoCacheState):
            say(f"[{cache.label} manages caching automatically;"
                " keep-alive is unavailable]", META)
            return True
        if not args:
            cache.keepalive = not cache.keepalive
        elif args[0] in ("on", "off"):
            cache.keepalive = args[0] == "on"
        else:
            say("usage: /keepalive [on|off]", ERROR)
            return True
        if cache.ttl is None:
            say("[prompt caching is off (--cache-ttl off);"
                " keep-alive has no effect]", META)
        return True
    if cmd == "/status" and not args:
        return True  # the status line is printed before every prompt
    if cmd == "/help" and not args:
        say(SLASH_HELP, META)
        return True
    if cmd in ("/tree", "/goto", "/delete") and len(args) <= 1:
        session.sync()
        lines, targets, starts = turn_tree(session)
        n = int(args[0]) if args and args[0].isdigit() else None
        # The turns on the way to here, for /goto -N.
        path = [i for i in session.path_ids if is_turn_start(session.nodes[i]["message"])]
        sign = args[0][:1] if args and args[0][1:].isdigit() else None
        back = int(args[0][1:]) if sign == "-" else None
        ahead = int(args[0][1:]) if sign == "+" else None
        if cmd == "/tree" and not args:
            say("\n".join(lines))
        elif cmd == "/goto" and n is not None and n < len(targets):
            return goto(session, targets[n]) or True
        elif cmd == "/goto" and back is not None and 0 < back <= len(path):
            # Just before the back-th turn from the end of the path.
            return goto(session, session.nodes[path[-back]]["parent"]) or True
        elif cmd == "/goto" and back is not None:
            say(f"[cannot go back {plural(back, 'turn')}: {len(path)} on the way to here]"
                if back else "usage: /goto -N (N >= 1)", ERROR)
        elif cmd == "/goto" and ahead:
            return go_ahead(session, ahead, targets, starts)
        elif cmd == "/goto" and ahead is not None:
            say("usage: /goto +N (N >= 1)", ERROR)
        elif cmd == "/goto":
            say(f"usage: /goto N (0-{len(targets) - 1}, see /tree), /goto -N or /goto +N", ERROR)
        elif n is not None and 0 < n < len(starts) and starts[n] not in session.path_ids:
            delete(session, starts[n], n)
        elif n is not None and 0 < n < len(starts):
            say(f"[turn {n} leads to where you are; /goto another turn first]", ERROR)
        elif len(starts) == 1:
            say("[no turns to delete]", ERROR)
        else:
            say(f"usage: /delete N (1-{len(starts) - 1}, see /tree)", ERROR)
        return True
    return False


def wait_idle(lr, cache):
    """Show the prompt and wait for, whichever comes first: a line of
    input, a background job event, or (meanwhile) keep-alive times.

    Returns (kind, text, typed): ("line", text, ""), ("eof", None, "") or
    ("event", text, typed) where typed is the partially typed input to put
    back afterwards.
    """
    poller = select.poll()
    poller.register(sys.stdin.fileno(), select.POLLIN)
    while True:
        timeouts = [t for t in (0.5 if JOBS else None, cache.keepalive_in())
                    if t is not None]
        timeout_ms = int(min(timeouts) * 1000) if timeouts else None
        try:
            ready = poller.poll(timeout_ms)
        except KeyboardInterrupt:
            lr.hide()  # Ctrl-C at the prompt discards the line
            lr.reshow()
            continue
        if ready:
            line = lr.feed()
            if line is None:
                return "eof", None, ""
            if line is not PENDING:
                return "line", line, ""
            continue
        event = poll_jobs()
        if event:
            return "event", event, lr.hide()
        if cache.keepalive_in() == 0:
            typed = lr.hide()
            anthropic.keep_cache_alive(cache)
            say(cache.status(), META)
            lr.reshow(typed)


def main():
    ap = argparse.ArgumentParser(prog="claude-light", description="Ultra-light Claude / Codex / Antigravity / Muse coding CLI")
    ap.add_argument("prompt", nargs="?", help="one-shot task; omit for interactive mode")
    ap.add_argument("-p", "--provider", choices=list(PROVIDERS), help="backend: claude, codex, agy (Antigravity) or muse-chat (muse.ai side chats) (default: claude, or resumed session provider)")
    ap.add_argument("-m", "--model", help="model+effort id, as listed by --models (default: provider default, or resumed session model)")
    ap.add_argument("-l", "--models", action="store_true",
                    help="list the provider's model+effort ids and exit")
    ap.add_argument("-t", "--cache-ttl", choices=["1h", "5m", "off"], default="1h",
                    help="Claude prompt cache lifetime (default: 1h; off disables caching)")
    ap.add_argument("-a", "--append-system-prompt", metavar="TEXT",
                    help="text appended to the system prompt (not saved with the session)")
    ap.add_argument("-s", "--sandbox", action="store_true",
                    help="run the model's commands with a read-only filesystem (Linux Landlock); open paths with --allow-write")
    ap.add_argument("-w", "--allow-write", action="append", default=[], metavar="PATH",
                    help="let sandboxed commands write under PATH (a directory, or a single file such as /dev/null); repeatable; implies --sandbox")
    ap.add_argument("-T", "--tweaks", metavar="LIST",
                    help="change how the model's commands behave: comma-separated tweaks, some with =VALUE"
                         " (known: " + ", ".join(tweaks.TWEAKS) + "); overrides $CLAUDE_LIGHT_TWEAKS")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("-c", "--continue", dest="cont", action="store_true",
                   help="resume the most recent session of this directory")
    g.add_argument("-r", "--resume", metavar="SESSION",
                   help="resume a specific session (id or path)")
    args = ap.parse_args()

    def models_or_error(provider):
        try:
            return provider.model_ids()
        except (OSError, ValueError, KeyError, ApiError) as e:
            ap.error(str(e))

    sandbox = None
    if args.sandbox or args.allow_write:
        try:
            sandbox = Sandbox(args.allow_write)
        except OSError as e:
            ap.error(f"sandbox: {e}")

    try:
        tweak_values = tweaks.parse(os.environ.get("CLAUDE_LIGHT_TWEAKS", "")
                                    if args.tweaks is None else args.tweaks)
    except ValueError as e:
        ap.error(f"tweaks: {e}")

    if args.models and not (args.cont or args.resume):
        for model_id in models_or_error(PROVIDERS[args.provider or "claude"]):
            print(model_id)
        return

    if args.cont or args.resume:
        session = Session.load(args.resume)
        show_history(session.messages)
        say(f"-- resumed session {session.id} ({len(session.messages)} messages) --", META)
    else:
        session = Session.new()
    if (args.cont or args.resume) and args.provider and args.provider != session.provider:
        ap.error("cannot change provider when resuming a session; start a new session")
    session.provider = args.provider or session.provider
    provider = PROVIDERS[session.provider]
    if args.models:  # of the resumed session's provider
        for model_id in models_or_error(provider):
            print(model_id)
        return
    session.model = args.model or session.model or provider.DEFAULT_MODEL
    cache = CacheState(None if args.cache_ttl == "off" else args.cache_ttl) \
        if provider is anthropic else AutoCacheState(AUTO_CACHE_LABELS[session.provider])

    try:
        provider.authenticate()  # fail early if not logged in
        provider.resolve(session.model)  # and if the model+effort id is unknown
    except (OSError, ValueError, KeyError, ApiError) as e:
        ap.error(str(e))
    tmux_window_name(session.provider)
    # Without it the model sometimes guesses (cd ~) and goes looking for
    # the files it was asked about.
    system = [{"type": "text", "text": provider.IDENTITY},
              {"type": "text", "text": f"Working directory: {os.getcwd()}"}]
    if sandbox:
        tools.SANDBOX = sandbox
        system.append({"type": "text", "text": sandbox.describe()})
        say("[sandbox: commands can write to "
            + (", ".join(sandbox.paths) if sandbox.paths else "nothing") + "]", META)
    tools.EDIT_TOOL_ON = "enable-edit-tool" in tweak_values
    tools.WEB_SEARCH_ON = "enable-web-search" in tweak_values
    tools.install_shims(tweak_values, tools.EDIT_TOOL_ON and getattr(provider, "EDIT_COMMAND", False))
    if tweak_values:
        say(f"[tweaks: {tweaks.describe(tweak_values)}]", META)
    extra = (args.append_system_prompt or "").strip()
    if extra:  # the API rejects empty text blocks
        system.append({"type": "text", "text": extra})

    def turn():
        try:
            return run_turn(system, session, cache, provider)
        except KeyboardInterrupt:
            say("[interrupted]", META)

    if args.prompt:
        add_input(session.messages, args.prompt)
        # A refused or cut-off reply fails a one-shot run.
        if turn() not in NORMAL_STOPS:
            sys.exit(1)
        return
    lr = LineReader()
    typed = ""
    while True:
        say(cache.status(), META)
        lr.show("> ", PROMPT, typed)
        kind, text, typed = wait_idle(lr, cache)
        if kind == "eof":
            return
        if kind == "event":
            print(color_event(text), flush=True)
        elif not text.strip():
            continue
        elif done := slash_command(text.strip(), cache, session):
            if isinstance(done, str):  # e.g. /goto: the input to redo
                typed = done
            continue
        add_input(session.messages, text)
        turn()


if __name__ == "__main__":
    main()

