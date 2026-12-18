"""Muse (muse.ai) chat as the model, through a side chat per session.

Muse is not a stateless completion API but an agent with its own VM and
tools that keeps each conversation on the server: a side chat holds the
history, Muse adds its own system prompt, tools and memory (~70k tokens),
caches and compacts it. So each request sends only what the side chat
has not seen yet: the messages after the last Muse reply. Every reply is
stored with a `muse_ref` block (side chat id and message seq); when the
side chat has moved on from that point (/goto, another branch, a resumed
older session), the conversation is replayed into a new side chat,
since turns cannot really be taken back on the server.

Muse cannot call client tools, so bash and view_image are a text
protocol: Muse writes tags, claude-light runs them and sends <result>s.
With the enable-edit-tool tweak, edits go through the edit command
(edit.main) in bash; with enable-web-search, Muse may use its own tools
to search the web.
"""
import itertools
import os
import re
import time
import uuid

from . import muse_gateway
from .base import ApiError, combined, split_effort
from .. import tools
from ..messages import as_blocks
from ..terminal import Activity, ERROR, META, say

# Muse sets the effort itself (GET /config: llm.reasoning.*.effort
# is "high"); the suffix only records it, it cannot be changed here.
EFFORTS = ("high",)
DEFAULT_MODEL = "auto/auto-high"


def resolve(model):
    """model+effort id -> (Muse model, effort); format only,
    check_model() verifies the model against Muse itself."""
    base, effort = split_effort(model, EFFORTS)
    if base is None:
        raise ApiError(404, f"unknown model {model}; available: {DEFAULT_MODEL}")
    return base, effort
IDENTITY = "You are a coding agent."
CAPS = ["hotel_results", "chat_cancel", "delta_stream", "custom_reactions",
        "custom_reactions_facebook_thumbs_up_v1"]
TURN_TIMEOUT = 3600  # seconds; Ctrl-C cancels sooner
LOCAL_ID = "muse-"  # tool_use ids: muse-<seq>-<n>
REPORTS_CACHE = False  # Muse's [usage] has no cache figures
EDIT_COMMAND = True  # edit tool: the edit command (EDIT_HELP), not a client tool

PROTOCOL = """\
[claude-light]
This side chat is driven by claude-light, a coding agent CLI on the user's \
computer, and you are its model. Every message here comes from it: user \
input, tool results and [event] notices."""

TOOLS = """\
You work on the user's computer through the tools below, which claude-light \
runs there. Your own tools (muse.exec, files, browser, memory, subagents, ...) \
run on your VM, not on the user's computer: do not use them unless the user \
asks you to.{web}

<bash timeout="SECONDS" background="true|false">
COMMAND
</bash>
Runs COMMAND with bash in the user's working directory. timeout: default 120, \
max 600. background="true" returns at once; later output and the exit arrive \
as [event] messages.

<view_image path="PATH"/>
Shows you the image at PATH.

{edit}To call tools, write their tags as plain text (not in a code block) and end \
your message there. The reply brings the results as \
<result tool="NAME" error="true|false">...</result>, in order. A message with \
no tags ends your turn and is shown to the user."""

# In TOOLS with the enable-web-search tweak: Muse cannot get a client
# search tool, but has its own (which claude-light does not see run).
WEB_HELP = """ The exception is the web: search it and read web pages with your own \
tools whenever that helps."""

# The edit command (edit.main), in TOOLS with the enable-edit-tool tweak.
EDIT_HELP = """\
To change part of a file, use the edit command (better than sed -i or a \
script: it fails, changing nothing, unless each SEARCH matches exactly once):
<bash>
edit FILE <<'END_EDIT'
<<<<<<< SEARCH
exact current lines
=======
new lines
>>>>>>> REPLACE
END_EDIT
</bash>
Several blocks apply in order; an empty SEARCH on a missing FILE creates it.

"""

TAG_RE = re.compile(r"<bash\b([^>]*)>(.*?)</bash>"
                    r"|<view_image\b([^>]*?)/?>(?:\s*</view_image>)?", re.S)
ATTR_RE = re.compile(r'(\w+)\s*=\s*"([^"]*)"')
USAGE_RE = re.compile(r"\n*\[usage\]([^\n]*)\s*$")
WIDGET_RE = re.compile(r"\[\[hatch_widget:[^\]]*\]\]")
EMPTY_FENCE_RE = re.compile(r"```[\w+-]*\s*```")
# A <bash> tag at the start of a line: one that TAG_RE does not match, or
# one inside the command of a match, was not closed by </bash>.
OPEN_BASH_RE = re.compile(r"^[ \t]*<bash\b[^>\n]*>", re.M)
UNCLOSED_NOTE = """\
[claude-light] Nothing was run: a <bash> tag in your last message is not \
closed by </bash> (a command cannot contain a line starting with <bash>). \
Write the tool calls again, each closed by </bash>."""
MAX_RESENDS = 2  # unclosed replies in a row sent back before giving up

_gw = None          # open gateway connection
_node = None        # this client's node id
_sub = None         # (side chat id, stream id) of the open subscription
_model_ok = None    # model id checked against Muse's model setting
_heads = {}         # side chat -> seq of its newest message, as last seen
_interrupted = {}   # side chat -> (ref seq, messages sent, their text, user messages)
_reprime = set()    # side chats that compacted: send the protocol again


def timezone():
    tz = os.environ.get("TZ", "").lstrip(":")
    if "/" in tz and not tz.startswith("/"):
        return tz
    path = os.path.realpath("/etc/localtime")
    return path.split("zoneinfo/", 1)[1] if "zoneinfo/" in path else "UTC"


# ---------------------------------------------------------------- connection
def gateway():
    global _gw, _node
    if _gw is None:
        _gw, _node = muse_gateway.connect()
    return _gw


def disconnect():
    global _gw, _sub
    if _gw is not None:
        _gw.close()
    _gw = _sub = None


def authenticate():
    gateway()


def model_ids():
    info = gateway().call("GET", "/model")
    return combined([m.get("id") for m in info.get("available_models") or []], EFFORTS)


def check_model(model):
    global _model_ok
    if _model_ok == model:
        return
    info = gateway().call("GET", "/model")
    ids = [m.get("id") for m in info.get("available_models") or []]
    base, effort = split_effort(model, EFFORTS)
    if effort is None or base not in ids:
        raise ApiError(404, f"unknown model {model}; available: {', '.join(combined(ids, EFFORTS))}")
    if base != info.get("selected_model"):
        raise ApiError(400, f"Muse is set to {info.get('selected_model')}-high; select {model}"
                            " in Muse's settings or pass that --model")
    _model_ok = model


def subscribe(gw, body):
    """Open a chat subscription. Returns (stream id, seq of the first event
    after the acknowledgement or None, events received meanwhile)."""
    sub = gw.request("POST", "/chat/subscribe", {"capabilities": CAPS, **body})
    start, acked, pending = time.monotonic(), None, []
    while True:
        for ev in gw.lines(sub):
            if (ev.get("payload") or {}).get("subscribed"):
                acked = time.monotonic()
            elif acked:
                pending.append(ev)
                if ev.get("seq"):
                    return sub, ev["seq"], pending
        if gw.streams[sub].done:
            muse_gateway.result("/chat/subscribe", gw.streams[sub])
            raise ApiError(502, "Muse closed the chat subscription")
        if acked and time.monotonic() - acked > 5:
            return sub, None, pending  # no event with a seq came
        if time.monotonic() - start > 30:
            raise ApiError(504, "Muse did not answer the chat subscription")
        try:
            gw.pump(timeout=1)
        except TimeoutError:
            pass


def drop_subscription(gw):
    global _sub
    if _sub and _sub[1] in gw.streams:
        if gw.streams[_sub[1]].done:
            del gw.streams[_sub[1]]
        else:
            gw.reset(_sub[1])
    _sub = None


def session_subscription(gw, sid):
    """The subscription to side chat `sid`, kept open between turns; events
    left over from earlier turns are dropped."""
    global _sub
    if _sub and _sub[0] == sid and _sub[1] in gw.streams:
        try:
            while True:  # whatever arrived while idle
                gw.pump(timeout=0)
        except TimeoutError:
            pass
        if not gw.streams[_sub[1]].done:
            list(gw.lines(_sub[1]))
            return _sub[1]
    drop_subscription(gw)
    _sub = (sid, subscribe(gw, {"session_id": sid})[0])
    return _sub[1]


def history_after(sid, seq):
    """Messages of side chat `sid` after `seq` (chat commands, which stay
    out of Muse's context, left out), or None if unknown or too many."""
    try:
        data = gateway().call("GET", f"/chat/history?session_id={sid}&after_seq={seq}&limit=50")
    except ApiError:
        return None
    if data.get("has_more"):
        return None
    return [e for e in data.get("chat_events") or []
            if e.get("event_name") in ("message.user", "message.assistant")
            and not ((e.get("payload") or {}).get("metadata") or {}).get("exclude_from_context_window")]


def newest_seq(sid):
    data = gateway().call("GET", f"/chat/history?session_id={sid}&limit=5")
    seqs = [e.get("seq") or 0 for e in data.get("chat_events") or []]
    return max(seqs, default=0)


class Progress:
    """How far a turn got, for an interruption."""
    session_id = None
    delivered = False


def exchange(sid, text, images, progress):
    """Send one message to side chat `sid` (None: a new one) and wait for
    Muse's turn to end. Returns a dict: session_id, texts (Muse's messages
    in order), seq (of the newest message), compacted."""
    for attempt in range(2):
        try:
            return _exchange(sid, text, images, progress)
        except Exception as e:
            if progress.delivered or attempt or not muse_gateway.connection_error(e):
                if muse_gateway.connection_error(e):
                    disconnect()
                    raise ApiError(502, f"lost the Muse connection: {e}") from e
                raise
            disconnect()  # e.g. closed while idle; nothing was sent yet


def _exchange(sid, text, images, progress):
    global _sub
    gw = gateway()
    created = sid is None
    sid = sid or str(uuid.uuid4())
    progress.session_id = sid
    items = [{"type": "text", "text": text}] + [
        {"type": "image", "mime_type": src["media_type"], "data_base64": src["data"],
         "filename": f"image{i + 1}.{src['media_type'].split('/')[-1]}"}
        for i, src in enumerate(images)]
    payload = {"items": items, "node_id": _node, "capabilities": CAPS,
               "session_id": sid, "timezone": timezone()}
    stream = None
    if not created:
        sub = session_subscription(gw, sid)
        stream = gw.request("POST", "/chat/stream", payload)
        pending = []
    else:
        # A side chat that does not exist yet cannot be subscribed to: take
        # the event seq from a global subscription, create the chat by
        # sending, then subscribe to it from that seq on.
        drop_subscription(gw)
        everything, base, _ = subscribe(gw, {})
        ack = gw.call("POST", "/chat/stream", payload)
        if not (isinstance(ack, dict) and ack.get("session_id") == sid):
            raise ApiError(502, f"Muse did not create the side chat: {str(ack)[:200]}")
        progress.delivered = True
        gw.reset(everything)
        body = {"session_id": sid}
        if base is not None:
            body.update(after_stream_seq=base - 1, after_chat_event_seq=0)
        sub, _, pending = subscribe(gw, body)
        _sub = (sid, sub)

    texts, seq, running, compacted, locked = {}, None, False, False, False
    done, finished = set(), None  # messages with their final text; when the turn ended
    deadline = time.monotonic() + TURN_TIMEOUT
    events = itertools.chain(pending, gw.lines(sub))
    while True:
        for ev in events:
            name, p = ev.get("event"), ev.get("payload") or {}
            if p.get("session_id") not in (None, sid):
                continue
            mid = p.get("message_id")
            if name == "delta.message_start":
                texts.setdefault(mid, "")
            elif name == "delta.text_append":
                texts[mid] = texts.get(mid, "") + (p.get("text") or "")
            elif name == "delta.message_done":
                done.add(mid)
                for m in (p.get("transcript") or {}).get("messages") or []:
                    if m.get("role") == "assistant":
                        texts[mid] = "".join(c.get("text") or "" for c in m.get("content") or []
                                             if c.get("type") == "text")
            elif name == "message.user":
                progress.delivered = True
            elif name == "agent.status" and p.get("activity_code") == "compacting":
                compacted = True
            elif name == "model_lock.updated":
                locked = bool(p.get("locked"))
            elif name == "task.status" and p.get("task_id") == p.get("root_agent_id"):
                status = p.get("status")
                if status == "running":
                    running = True
                elif running and status in ("completed", "failed", "cancelled", "canceled", "error"):
                    if status != "completed" and not any(texts.values()):
                        hint = " (Muse's model access is locked)" if locked else ""
                        raise ApiError(502, f"Muse's turn {status}{hint}")
                    finished = time.monotonic()
            if (name or "").startswith("delta.message") and p.get("message_seq"):
                seq = max(seq or 0, p["message_seq"])
        # The final text of a message (with its [usage] line) can come just
        # after the end of the turn; wait a little for it.
        if finished is not None and (set(texts) <= done or time.monotonic() - finished > 3):
            if seq is None:
                seq = newest_seq(sid)
            return {"session_id": sid, "texts": list(texts.values()),
                    "seq": seq, "compacted": compacted}
        left = deadline - time.monotonic()
        if left <= 0:
            raise ApiError(504, "Muse's turn did not end in time")
        try:
            gw.pump(timeout=min(left, 30) if finished is None else 0.5)
        except TimeoutError:
            pass
        if stream is not None and gw.streams.get(stream) and gw.streams[stream].done:
            muse_gateway.result("/chat/stream", gw.streams.pop(stream))
            progress.delivered = True
        if gw.streams[sub].done:
            raise ApiError(502, "Muse closed the chat subscription")
        events = gw.lines(sub)


def cancel(sid):
    """Stop Muse's turn in `sid` after an interruption (best effort, on a
    fresh connection: the old one may have been cut mid-frame)."""
    disconnect()
    try:
        gateway().call("POST", "/chat/cancel", {"session_id": sid}, timeout=10)
    except Exception:
        disconnect()


def rename(sid):
    """Name a new side chat after the project (once Muse's own automatic
    title, which would overwrite it, has been given)."""
    try:
        gateway().call("POST", "/session/rename", {
            "session_id": sid, "title": f"claude-light: {os.path.basename(os.getcwd()) or '/'}"})
    except Exception:
        pass


def side_chats(messages):
    """The side chats `messages` refer to."""
    return {b["session_id"] for m in messages if m["role"] == "assistant"
            for b in as_blocks(m["content"]) if b.get("type") == "muse_ref"}


def delete_side_chat(sid):
    """Delete side chat `sid` on the server (when /delete has removed the
    last turns that referred to it); raises ApiError."""
    if _sub and _sub[0] == sid and _gw is not None:
        drop_subscription(_gw)
    try:
        gateway().call("POST", "/session/delete",
                       {"session_id": sid, "method": "/api/session/delete"})
    except ApiError:
        raise
    except Exception as e:  # e.g. a connection that died while idle
        disconnect()
        raise ApiError(502, str(e)) from e
    _heads.pop(sid, None)
    _interrupted.pop(sid, None)
    _reprime.discard(sid)


# ---------------------------------------------------------------- protocol
def tool_names(messages):
    return {b["id"]: b["name"] for m in messages if m["role"] == "assistant"
            for b in as_blocks(m["content"]) if b.get("type") == "tool_use"}


def assistant_text(message):
    """A Muse reply as Muse wrote it (tags included)."""
    blocks = as_blocks(message["content"])
    for b in blocks:
        if b.get("type") == "muse_ref":
            return b.get("text", "")
    out = []
    for b in blocks:
        if b.get("type") == "text":
            out.append(b["text"])
        elif b.get("type") == "tool_use" and b["name"] == "bash":
            inp = b["input"]
            attrs = "".join(f' {k}="{str(inp[k]).lower() if k == "background" else inp[k]}"'
                            for k in ("timeout", "background") if k in inp)
            out.append(f"<bash{attrs}>\n{inp.get('command', '')}\n</bash>")
        elif b.get("type") == "tool_use":
            out.append(f'<{b["name"]} path="{b["input"].get("path", "")}"/>')
    return "\n\n".join(out)


def render(messages, names, keep_images=True):
    """The text (and images) that tells Muse about `messages`: user input
    and events as they are, tool results as <result> tags."""
    chunks, images = [], []
    for m in messages:
        if m["role"] == "assistant":
            chunks.append(assistant_text(m))
            continue
        for b in as_blocks(m["content"]):
            if b.get("type") == "text":
                chunks.append(b["text"])
            elif b.get("type") == "tool_result":
                content = b["content"]
                if not isinstance(content, str):
                    parts = []
                    for x in content:
                        if x["type"] == "text":
                            parts.append(x["text"])
                        elif keep_images:
                            images.append(x["source"])
                            parts.append(f"(attached as image {len(images)})")
                        else:
                            parts.append("(image not shown again)")
                    content = "\n".join(parts)
                error = "true" if b.get("is_error") else "false"
                name = names.get(b["tool_use_id"], "unknown")
                content = content.rstrip("\n")
                chunks.append(f'<result tool="{name}" error="{error}">\n{content}\n</result>')
    return "\n\n".join(chunks), images


def replay(history, names):
    out = []
    for i, m in enumerate(history):
        if m["role"] == "assistant":
            out.append(f"<assistant>\n{assistant_text(m)}\n</assistant>")
            if i + 1 < len(history) and history[i + 1]["role"] == "assistant" and malformed(m):
                out.append(f"<user>\n{UNCLOSED_NOTE}\n</user>")
        else:
            out.append(f"<user>\n{render([m], names, keep_images=False)[0]}\n</user>")
    return ("The conversation so far, moved here from another side chat"
            " (<assistant> is you):\n\n" + "\n\n".join(out))


def protocol(system):
    tools_text = TOOLS.format(edit=EDIT_HELP if tools.EDIT_TOOL_ON else "",
                              web=WEB_HELP if tools.WEB_SEARCH_ON else "")
    return "\n\n".join([PROTOCOL] + [b["text"] for b in system] + [tools_text])


def unclosed(raw):
    """Offset of the first <bash> tag in Muse's text that is not closed
    by </bash>, or None. Muse sometimes ends one with a wrong tag."""
    pos = 0
    for m in TAG_RE.finditer(raw):
        o = OPEN_BASH_RE.search(raw, pos, m.start())
        if o:
            return o.start()
        if m.group(2) is not None and OPEN_BASH_RE.search(m.group(2)):
            return m.start()
        pos = m.end()
    o = OPEN_BASH_RE.search(raw, pos)
    return o.start() if o else None


def malformed(message):
    """Whether `message` is a Muse reply with an unclosed <bash> tag."""
    return any(b.get("type") == "muse_ref" and unclosed(b.get("text", "")) is not None
               for b in as_blocks(message["content"]))


def parse(raw, seq):
    """Muse's text -> claude-light blocks: what is shown, and tool calls."""
    blocks, counter = [], 0
    for m in TAG_RE.finditer(raw):
        if m.group(1) is not None or m.group(2) is not None:
            attrs = dict(ATTR_RE.findall(m.group(1) or ""))
            inp = {"command": re.sub(r"^\n|\n$", "", m.group(2))}
            if attrs.get("timeout", "").strip().isdigit():
                inp["timeout"] = int(attrs["timeout"])
            if attrs.get("background", "").strip().lower() == "true":
                inp["background"] = True
            name = "bash"
        else:
            name, inp = "view_image", {"path": dict(ATTR_RE.findall(m.group(3) or "")).get("path", "")}
        blocks.append({"type": "tool_use", "id": f"{LOCAL_ID}{seq}-{counter}", "name": name, "input": inp})
        counter += 1
    shown = EMPTY_FENCE_RE.sub("", TAG_RE.sub("", raw))
    shown = re.sub(r"\n{3,}", "\n\n", shown).strip()
    return ([{"type": "text", "text": shown}] if shown else []) + blocks


def clean(text):
    """Strip the [usage] line and widget markers; returns (text, usage)."""
    usage = {}
    m = USAGE_RE.search(text)
    if m:
        usage = dict(kv.split("=", 1) for kv in m.group(1).split() if "=" in kv)
        text = text[:m.start()]
    return WIDGET_RE.sub("", text).strip(), usage


# ---------------------------------------------------------------- requests
def last_ref(messages):
    for i in range(len(messages) - 1, -1, -1):
        if messages[i]["role"] == "assistant":
            for b in as_blocks(messages[i]["content"]):
                if b.get("type") == "muse_ref":
                    return i, b
    return None, None


def in_sync(sid, seq, tail, names):
    """How many messages of `tail` side chat `sid` already has (after its
    message `seq`), or None if it has moved on elsewhere."""
    if _heads.get(sid) == seq:
        return 0
    events = history_after(sid, seq)
    if events is None:
        return None
    users = [e for e in events if e["event_name"] == "message.user"]
    if not users:
        return 0  # (Muse may have added messages of its own)
    pending = _interrupted.get(sid)
    if pending and pending[0] == seq and pending[3] == len(users) and pending[1] <= len(tail) \
            and render(tail[:pending[1]], names)[0] == pending[2]:
        return pending[1]
    return None


def build(system, messages):
    """(side chat or None for a new one, text, images, tail, ref seq)."""
    names = tool_names(messages)
    k, ref = last_ref(messages)
    tail = messages if k is None else messages[k + 1:]
    sid, skip = None, 0
    if ref:
        skip = in_sync(ref["session_id"], ref["seq"], tail, names)
        if skip is not None:
            sid = ref["session_id"]
        else:
            skip = 0
    text, images = render(tail[skip:], names)
    if not text and k is not None and malformed(messages[k]):
        text = UNCLOSED_NOTE  # the reply came back as pause_turn
    text = text or "(continue)"
    if sid is None:
        parts = [protocol(system)]
        if k is not None:
            parts += [replay(messages[:k + 1], names), "New messages:"]
        text = "\n\n".join(parts + [text])
    elif sid in _reprime:
        text = protocol(system) + "\n\n" + text
    return sid, text, images, tail, ref and ref["seq"]


def call_api(model, system, messages, cache):
    started = time.monotonic()
    progress = Progress()
    with Activity("waiting for Muse", META):
        check_model(model)
        sid, text, images, tail, ref_seq = build(system, messages)
        created = sid is None
        try:
            turn = exchange(sid, text, images, progress)
        except KeyboardInterrupt:
            if progress.delivered and sid is not None:
                names = tool_names(messages)
                old = _interrupted.get(sid)
                users = (old[3] if old and old[0] == ref_seq else 0) + 1
                _interrupted[sid] = (ref_seq, len(tail), render(tail, names)[0], users)
                _heads.pop(sid, None)
            if progress.session_id and progress.delivered:
                cancel(progress.session_id)
            raise
    sid = turn["session_id"]
    _heads[sid] = turn["seq"]
    _interrupted.pop(sid, None)
    (_reprime.add if turn["compacted"] else _reprime.discard)(sid)
    raws, context, output = [], 0, 0
    for t in turn["texts"]:
        t, usage = clean(t)
        context += int(usage.get("context_tokens", 0) or 0)
        output += int(usage.get("response_tokens", 0) or 0)
        if t:
            raws.append(t)
    raw = "\n\n".join(raws)
    if created:
        rename(sid)
    blocks = [{"type": "muse_ref", "session_id": sid, "seq": turn["seq"], "text": raw}]
    usage = {"input_tokens": context, "output_tokens": output}
    cache.record({}, started, usage)
    off = unclosed(raw)
    if off is None:
        blocks += parse(raw, turn["seq"])
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        return {"content": blocks, "stop_reason": stop, "usage": usage}
    # Run none of its tool calls; as pause_turn the reply goes back at
    # once, and build() sends UNCLOSED_NOTE with it.
    blocks += [b for b in parse(raw[:off], turn["seq"]) if b["type"] == "text"]
    blocks.append({"type": "text", "text": "(an unclosed <bash> tag and the rest of the reply)"})
    resends = 0
    for m in reversed(messages):
        if m["role"] != "assistant" or not malformed(m):
            break
        resends += 1
    if resends < MAX_RESENDS:
        say("[Muse left a <bash> tag unclosed; nothing was run, asking it to resend]", ERROR)
        stop = "pause_turn"
    else:
        say(f"[Muse left a <bash> tag unclosed {resends + 1} times in a row; nothing was run]", ERROR)
        stop = "end_turn"
    return {"content": blocks, "stop_reason": stop, "usage": usage}
