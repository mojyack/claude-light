"""Persistent conversation trees, branching, and legacy session loading."""
import json
import os
import shutil
import time
import unicodedata
import urllib.parse
from pathlib import Path
from .messages import as_blocks, repair
from .terminal import c, ERROR, ERR_COLOR, META, PROMPT, USER, color_event

# Sessions are kept outside the project, one directory per working
# directory (its path percent-encoded), so the model never comes across
# its own transcripts in the files it works on: reading one back into
# the conversation can make the API refuse to answer.
def session_dir(cwd):
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "claude-light" / "sessions" / urllib.parse.quote(str(cwd), safe="")


SESSION_DIR = session_dir(Path.cwd())

class Session:
    """Conversation tree persisted to SESSION_DIR/<id>.json.

    Every message is a node {"parent": id, "message": ...} (id = index in
    `nodes`, renumbered only by delete()); `head` is the current position.
    `messages` is the plain list of messages from the root to the head,
    which the agent loop appends to and edits in place as before; save()
    turns whatever differs from the stored path into new nodes, so
    continuing from an earlier position simply grows a new branch.

    The file is rewritten after every API round trip, so at most the
    in-flight request is lost on a crash.
    """

    def __init__(self, path, model, nodes=None, head=None, provider="claude"):
        self.provider = provider
        self.path = path
        self.model = model
        self.nodes = nodes if nodes is not None else []
        self.move(head)

    @property
    def id(self):
        return self.path.stem

    @classmethod
    def new(cls):
        return cls(SESSION_DIR / (time.strftime("%Y%m%d-%H%M%S") + ".json"), None)

    @classmethod
    def load(cls, name=None):
        """Load session `name` (id, file name or path); latest if None."""
        if name is None:
            files = sorted(SESSION_DIR.glob("*.json"))
            if not files:
                raise SystemExit(c(ERROR, f"no saved sessions for {Path.cwd()}", ERR_COLOR))
            path = files[-1]
        else:
            path = Path(name)
            if not path.exists():
                path = SESSION_DIR / (name if name.endswith(".json") else name + ".json")
            if not path.exists():
                raise SystemExit(c(ERROR, f"session not found: {name}", ERR_COLOR))
        data = json.loads(path.read_text(encoding="utf-8"))
        if "nodes" in data:
            nodes, head = data["nodes"], data.get("head")
        else:  # version 1: a plain message list
            nodes = [{"parent": i - 1 if i else None, "message": m}
                     for i, m in enumerate(data["messages"])]
            head = len(nodes) - 1 if nodes else None
        session = cls(path, data.get("model"), nodes, head, data.get("provider", "claude"))
        repair(session.messages)
        return session

    def move(self, head):
        """Make node `head` (None: before the first message) current."""
        ids = []
        while head is not None:
            ids.append(head)
            head = self.nodes[head]["parent"]
        self.path_ids = ids[::-1]
        self.messages = [self.nodes[i]["message"] for i in self.path_ids]

    def sync(self):
        """Store messages that are not nodes yet (new or replaced ones)
        as new nodes, branching off where they differ from the path."""
        ids, n = self.path_ids, 0
        while (n < len(ids) and n < len(self.messages)
               and self.nodes[ids[n]]["message"] is self.messages[n]):
            n += 1
        del ids[n:]
        for m in self.messages[n:]:
            self.nodes.append({"parent": ids[-1] if ids else None, "message": m})
            ids.append(len(self.nodes) - 1)

    def subtree(self, top):
        """Node `top` and every node below it."""
        children = [[] for _ in self.nodes]
        for i, n in enumerate(self.nodes):
            if n["parent"] is not None:
                children[n["parent"]].append(i)
        out, stack = [], [top]
        while stack:
            i = stack.pop()
            out.append(i)
            stack.extend(children[i])
        return sorted(out)

    def delete(self, top):
        """Remove node `top` and everything below it (not the current
        path) for good and renumber the remaining nodes."""
        self.sync()
        gone = set(self.subtree(top))
        if gone & set(self.path_ids):
            raise ValueError("cannot delete the current path")
        renum, nodes = {}, []
        for i, n in enumerate(self.nodes):
            if i not in gone:
                renum[i] = len(nodes)
                nodes.append(n)
        for n in nodes:
            if n["parent"] is not None:
                n["parent"] = renum[n["parent"]]
        self.nodes = nodes
        self.path_ids = [renum[i] for i in self.path_ids]
        if self.nodes:
            self.save()
        else:  # nothing left: like a new session, no file
            self.path.unlink(missing_ok=True)

    def save(self):
        self.sync()
        if not self.nodes:
            return
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "version": 3,
            "provider": self.provider,
            "model": self.model,
            "cwd": os.getcwd(),
            "head": self.path_ids[-1] if self.path_ids else None,
            "nodes": self.nodes,
        }, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)


def is_turn_start(message):
    """Whether `message` is user input (or a job event) that started a
    turn; only these are branch points."""
    blocks = as_blocks(message["content"])
    return (message["role"] == "user"
            and any(b.get("type") == "text" for b in blocks)
            and not any(b.get("type") == "tool_result" for b in blocks))


def message_text(message):
    return "\n".join(b["text"] for b in as_blocks(message["content"])
                     if b.get("type") == "text")


def next_input(session, node, old_path):
    """The user input of the turn after the end of a turn `node` (None:
    the start), to offer again after /goto: the turn `old_path` went on
    with if it passes `node`, else the newest one. "" if there is none
    or it is a job event."""
    if node is None:
        nexts = [old_path[0]] if old_path else []
    elif node in old_path:
        nexts = old_path[old_path.index(node) + 1:][:1]
    else:
        nexts = []
    if not nexts:
        nexts = [i for i, n in enumerate(session.nodes) if n["parent"] == node][-1:]
    if not nexts or not is_turn_start(session.nodes[nexts[0]]["message"]):
        return ""
    text = message_text(session.nodes[nexts[0]]["message"])
    return "" if text.startswith("[event] ") else text


def turns_after(session, node):
    """The turn starts that follow node `node` (None: the start) without
    passing another turn start; more than one means a fork."""
    out, stack = [], [i for i, n in enumerate(session.nodes) if n["parent"] == node]
    while stack:
        i = stack.pop()
        if is_turn_start(session.nodes[i]["message"]):
            out.append(i)
        else:
            stack.extend(j for j, n in enumerate(session.nodes) if n["parent"] == i)
    return sorted(out)


def clip(text, room):
    """First line of `text`, control characters as spaces, cut to `room`
    terminal columns (wide characters count as 2, combining ones as 0);
    "..." marks anything cut off, other lines included."""
    first, rest = (text.split("\n", 1) + [""])[:2]
    out, used = [], 0
    for ch in first:
        cat = unicodedata.category(ch)
        if cat == "Cc":
            ch, cat = " ", "Zs"
        w = (0 if unicodedata.combining(ch) or cat == "Cf"
             else 2 if unicodedata.east_asian_width(ch) in "WF" else 1)
        if used + w > room:
            return "".join(out) + "..."
        out.append(ch)
        used += w
    return "".join(out) + ("..." if rest else "")


def turn_tree(session):
    """Number the turns of the session for /tree and /goto.

    A turn is a turn start and the messages after it up to the next turn
    start. Returns (lines, targets, starts): display lines, and for each
    number N the node at the end of turn N (targets[0] = None: the empty
    start) and its first node (starts[0] = None).
    """
    nodes = session.nodes
    children = [[] for _ in nodes]
    roots = []
    for i, n in enumerate(nodes):
        (roots if n["parent"] is None else children[n["parent"]]).append(i)
    turn = [is_turn_start(n["message"]) for n in nodes]
    width = shutil.get_terminal_size().columns

    def inner(i):
        return [j for j in children[i] if not turn[j]]

    def turn_end(t):
        """Last node of turn `t` (the newest, should it have forked)."""
        ends, stack = [], [t]
        while stack:
            i = stack.pop()
            more = inner(i)
            if not more:
                ends.append(i)
            stack.extend(more)
        return max(ends)

    def next_turns(start):
        """Turn starts reachable from `start` without passing another."""
        out, stack = [], list(start)
        while stack:
            i = stack.pop()
            if turn[i]:
                out.append(i)
            else:
                stack.extend(children[i])
        return sorted(out)

    # The turn the head is in (the head is normally its last node).
    here = session.path_ids[-1] if session.path_ids else None
    while here is not None and not turn[here]:
        here = nodes[here]["parent"]

    lines = [c(META, "[0] (start)") + c(PROMPT, "  <- here" if here is None else "")]
    targets, starts = [None], [None]

    def line(t, indent):
        """Display line of turn `t` (numbering it) and the turns after it."""
        targets.append(turn_end(t))
        starts.append(t)
        label = f"[{len(targets) - 1}] "
        text = message_text(nodes[t]["message"])
        mark = "  <- here" if t == here else ""
        room = max(10, width - indent - len(label) - len(mark) - 3)
        shown = clip(text, room)
        shown = color_event(shown) if text.startswith("[event] ") else c(USER, shown)
        return label + shown + c(PROMPT, mark), next_turns(children[t])

    def walk(ts, prefix):
        """A straight run of turns stays in one column; at a fork every
        branch is indented under a ├/└ connector."""
        while len(ts) == 1:
            text, ts = line(ts[0], len(prefix))
            lines.append(prefix + text)
        for k, t in enumerate(ts):
            last = k == len(ts) - 1
            text, sub = line(t, len(prefix) + 2)
            lines.append(prefix + ("└ " if last else "├ ") + text)
            walk(sub, prefix + ("  " if last else "│ "))

    walk(next_turns(roots), "")
    return lines, targets, starts


