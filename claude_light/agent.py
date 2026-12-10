"""Shared agent loop, tool dispatch, and conversation rendering."""
import difflib
import time
from .messages import as_blocks, usage_counts, repair, add_user_text
from .providers.base import ApiError
from .tools import EDIT_TOOL_NAMES, collect_events, run_bash, run_edit, view_image, BashInterrupted
from .terminal import (ERROR, ERR_COLOR, META, PROMPT, USER, TOOL, DIFF_ADD, DIFF_DEL,
                       c, say, say_tagged, render_text, color_event)

DIFF_MAX_LINES = 40  # of an edit shown to the user


def show_diff(lines):
    """Print +/- lines of an edit in color (the rest plain), at most
    DIFF_MAX_LINES of them."""
    for ln in lines[:DIFF_MAX_LINES]:
        kind = DIFF_ADD if ln.startswith("+") else DIFF_DEL if ln.startswith("-") else None
        say(ln, kind)
    if len(lines) > DIFF_MAX_LINES:
        say(f"(... {len(lines) - DIFF_MAX_LINES} more lines)", META)


def replacement_diff(old, new):
    """Changed lines of replacing old with new, with a line of context."""
    return [ln.rstrip("\n") for ln in difflib.unified_diff(
        old.splitlines(), new.splitlines(), n=1, lineterm="")][2:]


def show_edit(name, inp):
    """Print an edit tool call: what it changes and how."""
    path = inp.get("file_path") or inp.get("path") or ""
    command = inp.get("command")
    if name == "apply_patch":
        say_tagged("[patch]", "", TOOL)
        show_diff([ln for ln in (inp.get("patch") or "").strip("\n").split("\n")
                   if ln.strip() not in ("*** Begin Patch", "*** End Patch")])
    elif command == "view":
        rng = inp.get("view_range")
        say_tagged("[view]", path + (f" {rng[0]}-{rng[1]}" if rng else ""), TOOL)
    elif command == "insert":
        say_tagged("[edit]", f"{path} (after line {inp.get('insert_line')})", TOOL)
        show_diff(["+" + ln for ln in (inp.get("new_str") or "").removesuffix("\n").split("\n")])
    else:
        old = inp.get("old_string", inp.get("old_str")) or ""
        new = inp.get("new_string", inp.get("new_str")) or ""
        text = inp.get("content", inp.get("file_text"))
        if name == "write_file" or command == "create" or not old:
            text = new if text is None else text
            say_tagged("[write]", f"{path} ({len(text.splitlines())} lines)", TOOL)
            return
        count = str(inp.get("expected_replacements") or 1)
        say_tagged("[edit]", path + (f" ({count} places)" if count != "1" else ""), TOOL)
        show_diff(replacement_diff(old, new))


def show_tool_use(block):
    """Print a tool call the way it is shown when it runs."""
    inp = block.get("input") or {}
    if block["name"] in EDIT_TOOL_NAMES:
        show_edit(block["name"], inp)
        return
    if block["name"] == "bash":
        bg = " &" if inp.get("background") else ""
        tag, rest = f"[bash{bg}]", inp.get("command", "")
    elif block["name"] == "view_image":
        tag, rest = "[image]", inp.get("path", "")
    else:
        tag, rest = f"[{block['name']}]", ""
    say_tagged(tag, rest, TOOL)


def show_history(messages):
    """Print a resumed conversation as it looked when it happened: user
    input, events, Claude's text and tool calls (tool output was never
    shown, so it is not shown now either)."""
    for m in messages:
        for block in as_blocks(m["content"]):
            kind = block.get("type")
            if m["role"] == "user" and kind == "text":
                text = block["text"]
                if text.startswith("[event] "):
                    print(color_event(text), flush=True)
                else:
                    print(c(PROMPT, "> ") + c(USER, text), flush=True)
            elif m["role"] == "assistant" and kind == "text":
                say(render_text(block["text"]))
            elif kind == "tool_use":
                show_tool_use(block)


# Stop reasons of a reply that ended as the model meant it to.
NORMAL_STOPS = ("end_turn", "tool_use", "stop_sequence")
STOP_NOTES = {
    "refusal": "the API refused to continue. Something in the conversation"
               " (often a tool output) triggers it and will keep doing so;"
               " /goto back to before it",
    "max_tokens": "the reply hit the output token limit",
    "model_context_window_exceeded": "the conversation fills the model's context window",
}


def run_turn(system, session, cache, provider):
    """Run the agent loop until the model ends its turn. Returns the stop
    reason of the last reply; anything but NORMAL_STOPS means the reply
    was cut off or refused, which is shown to the user."""
    messages = session.messages
    stop = None
    start = time.monotonic()
    totals = [0, 0, 0, 0]  # uncached in, cache read, cache write, out
    # tool_result blocks with images the API has not accepted yet.
    new_images = []
    try:
        while True:
            notice = collect_events(exited_only=True)
            if notice:
                add_user_text(messages, notice)
            try:
                resp = provider.call_api(session.model, system, messages, cache)
            except ApiError as e:
                if e.code != 400 or not new_images:
                    raise SystemExit(c(ERROR, str(e), ERR_COLOR))
                # Most likely the new image (size, dimensions, corrupt
                # data). Say so, drop it and let the model deal with it.
                say(f"[{e}]", ERROR)
                say("[removed the new image(s) from the request]", ERROR)
                for r in new_images:
                    label = r["content"][0]["text"]
                    r["content"] = (
                        f"{label}\nremoved, the API rejected it: {e}")
                    r["is_error"] = True
                new_images = []
                session.save()
                continue
            new_images = []
            # input_tokens is only the uncached part of the prompt.
            totals = [t + n for t, n in zip(totals, usage_counts(resp.get("usage")))]
            stop = resp.get("stop_reason")
            content = resp["content"]
            if stop not in NORMAL_STOPS:
                # Tool calls of a cut-off or refused reply may be incomplete:
                # don't run them. A reply left without text is dropped (an
                # empty assistant message would make the next request invalid).
                content = [b for b in content if b["type"] != "tool_use"]
                if not any(b["type"] == "text" and b["text"].strip() for b in content):
                    content = []
            if content:
                messages.append({"role": "assistant", "content": content})
            tool_uses = [b for b in content if b["type"] == "tool_use"]
            # Results are appended in place as each command finishes, so an
            # interrupted turn keeps the output of the commands that ran.
            results = []
            if tool_uses:
                messages.append({"role": "user", "content": results})
            session.save()
            user_note = None  # message typed after interrupting a command
            for block in content:
                if block["type"] == "text":
                    say(render_text(block["text"]))
                elif block["type"] == "tool_use":
                    end_turn = False
                    inp = block["input"]
                    if user_note is not None:
                        out, is_err = "(not run: the user interrupted an earlier command)", True
                    else:
                        show_tool_use(block)
                        if block["name"] == "bash":
                            try:
                                out, is_err, user_note = run_bash(
                                    inp.get("command", ""), inp.get("timeout"),
                                    bool(inp.get("background")))
                            except BashInterrupted as e:
                                (out, is_err, _), end_turn = e.result, True
                        elif block["name"] == "view_image":
                            out, is_err = view_image(inp.get("path", ""))
                        elif block["name"] in EDIT_TOOL_NAMES:
                            out, is_err = run_edit(block["name"], inp)
                            if is_err:
                                say(out.split("\n", 1)[0], ERROR)
                        else:
                            out, is_err = f"unknown tool: {block['name']}", True
                    results.append({
                        "type": "tool_result",
                        "tool_use_id": block["id"],
                        "content": out,
                        "is_error": is_err,
                    })
                    if isinstance(out, list):
                        new_images.append(results[-1])
                    if end_turn:
                        raise KeyboardInterrupt
            if user_note is not None:
                # Text after the tool_results, in the same user message.
                results.append({"type": "text", "text": user_note})
            session.save()
            if stop not in NORMAL_STOPS:
                note = STOP_NOTES.get(stop, "the reply was cut off")
                say(f"[stopped] {stop}: {note}", ERROR)
                break
            if stop != "tool_use" or not tool_uses:
                break
    finally:
        repair(messages)
        session.save()
    elapsed = time.monotonic() - start
    tot_in, tot_read, tot_write, tot_out = totals
    cached = (f" + cache read {tot_read:,} + cache write {tot_write:,}"
              if getattr(provider, "REPORTS_CACHE", True) else "")
    say(f"-- in {tot_in:,}{cached} / out {tot_out:,} | {elapsed:.1f}s"
        f" | session {session.id} --", META)
    return stop


