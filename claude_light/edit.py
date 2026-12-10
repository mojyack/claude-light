"""File edits for the model, behind the enable-edit-tool tweak: the tools
of the formats models were trained on (Anthropic's text editor, Codex's
apply_patch, the Gemini CLI's replace and write_file) and the edit
command for Muse, all on one core of exact text replacement.

All of it works on UTF-8 text files and changes nothing unless the whole
request applies. Runs in claude-light, or in a sandboxed child process
(run_child), or as the edit command (main), so it imports only the
standard library.
"""
import difflib
import json
import os
import sys


class EditError(Exception):
    pass


# ------------------------------------------------------------------ files
def read(path):
    """(text, crlf): the file's text, with CRLF line ends turned into LF
    if every line end is CRLF (crlf is then True)."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        raise EditError(f"{path}: no such file") from None
    except IsADirectoryError:
        raise EditError(f"{path}: is a directory") from None
    except OSError as e:
        raise EditError(f"{path}: {e.strerror}") from None
    if b"\0" in data:
        raise EditError(f"{path}: binary file; change it with a command")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise EditError(f"{path}: not UTF-8 text; change it with a command") from None
    crlf = "\r\n" in text and text.count("\r\n") == text.count("\n")
    return (text.replace("\r\n", "\n") if crlf else text), crlf


def write(path, text, crlf=False):
    """Write in place (keeps the mode, owner and hard links); creates
    missing parent directories of a new file."""
    data = (text.replace("\n", "\r\n") if crlf else text).encode("utf-8")
    try:
        parent = os.path.dirname(path)
        if parent and not os.path.exists(path):
            os.makedirs(parent, exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
    except OSError as e:
        raise EditError(f"{path}: cannot write: {e.strerror}") from None


def line_of(text, index):
    return text.count("\n", 0, index) + 1


def numbered(lines, first):
    return "\n".join(f"{first + i:6}\t{ln}" for i, ln in enumerate(lines))


# ------------------------------------------------------------ replacement
def near_miss(text, old):
    """A hint for text that does not contain `old`: where something close
    to it is, shown with line numbers; "" if nothing is close."""
    lines = text.split("\n")
    want = old.strip("\n").split("\n")
    key = [ln.strip() for ln in want]
    stripped = [ln.strip() for ln in lines]
    k = len(key)
    for i in range(len(lines) - k + 1):
        if stripped[i:i + k] == key:
            return ("\nIt is at line {} with different whitespace or indentation:\n{}"
                    .format(i + 1, numbered(lines[i:i + k], i + 1)))
    # Vote for start lines: each line of `old` found in the file votes for
    # the window it would start.
    where = {}
    for i, s in enumerate(stripped):
        if s:
            where.setdefault(s, []).append(i)
    votes = {}
    for off, s in enumerate(key):
        for i in where.get(s, ()) if s else ():
            votes[i - off] = votes.get(i - off, 0) + 1
    meaningful = sum(1 for s in key if s)
    if votes:
        start, n = max(votes.items(), key=lambda kv: (kv[1], -kv[0]))
        if n * 2 >= meaningful and n < meaningful:
            start = max(0, start)
            return ("\nThe closest text, lines {}-{}:\n{}".format(
                start + 1, start + k, numbered(lines[start:start + k], start + 1)))
    first = next((ln for ln in want if ln.strip()), "")
    close = difflib.get_close_matches(first, lines, n=1, cutoff=0.7) if first else []
    if close:
        i = lines.index(close[0])
        return ("\nThe closest text, lines {}-{}:\n{}".format(
            i + 1, i + k, numbered(lines[i:i + k], i + 1)))
    return ""


def replace(path, text, old, new, count=1, name="old_string"):
    """Replace `old` in `text`, which must occur exactly `count` times.
    Returns (new text, line where the first replacement starts)."""
    if old == new:
        raise EditError(f"{path}: {name} and the new text are the same; nothing to do")
    if not old:
        raise EditError(f"{path}: {name} is empty; give the text to replace")
    n = text.count(old)
    if n == 0:
        raise EditError(f"{path}: {name} not found." + near_miss(text, old))
    if n != count:
        starts, i = [], text.find(old)
        while i >= 0 and len(starts) < 20:
            starts.append(line_of(text, i))
            i = text.find(old, i + len(old))
        where = ", ".join(map(str, starts)) + (", ..." if n > len(starts) else "")
        fix = ("add surrounding lines to make it unique" if count == 1
               else f"expected {count}")
        raise EditError(f"{path}: {name} found {n} times (at lines {where}); {fix}.")
    return text.replace(old, new), line_of(text, text.find(old))


def apply_replacements(path, edits, name="old_string"):
    """edits: [(old, new, count)], applied in order. An empty `old` on a
    missing file creates it with `new`. Returns a short report."""
    if not edits:
        raise EditError("no edits given")
    if not os.path.exists(path) and len(edits) == 1 and not edits[0][0]:
        write(path, edits[0][1])
        return f"created {path}"
    if not os.path.exists(path):
        raise EditError(f"{path}: no such file (an empty {name} creates a new file)")
    text, crlf = read(path)
    report = []
    for i, (old, new, count) in enumerate(edits):
        try:
            text, line = replace(path, text, old, new, count, name)
        except EditError as e:
            msg = str(e)
            if len(edits) > 1:
                msg = f"edit {i + 1} of {len(edits)}: {msg}"
            raise EditError(msg + "\nNothing was changed.") from None
        lines = len(new.splitlines())
        report.append(f"line {line}" + (f" ({count} places)" if count > 1 else "")
                      + f", now {lines} line{'s' * (lines != 1)}")
    write(path, text, crlf)
    return f"edited {path}: " + "; ".join(report)


# -------------------------------------------------- Anthropic text editor
VIEW_MAX_CHARS = 16000


def view(path, view_range=None):
    """A directory's files two levels deep, or a file's lines numbered."""
    if os.path.isdir(path):
        out = []
        for root, dirs, files in os.walk(path):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            if root[len(path):].count(os.sep) >= 2:
                dirs[:] = []
            for name in dirs + sorted(f for f in files if not f.startswith(".")):
                out.append(os.path.join(root, name) + ("/" if name in dirs else ""))
        return "\n".join(out) or "(empty directory)"
    text, _ = read(path)
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    first, last = 1, len(lines)
    if view_range:
        try:
            first, last = int(view_range[0]), int(view_range[1])
        except (TypeError, ValueError, IndexError):
            raise EditError("view_range must be [first line, last line]") from None
        if last == -1:
            last = len(lines)
        if not 1 <= first <= max(1, len(lines)) or last < first:
            raise EditError(f"{path}: invalid view_range {view_range}; the file has {len(lines)} lines")
    out = numbered(lines[first - 1:last], first)
    if len(out) > VIEW_MAX_CHARS:
        cut = out[:VIEW_MAX_CHARS].rsplit("\n", 1)[0]
        shown = cut.count("\n") + first
        out = cut + f"\n(file is longer: shown up to line {shown} of {len(lines)}; use view_range)"
    return out


def insert(path, line, new):
    """Insert `new` after line `line` (0: at the top)."""
    text, crlf = read(path)
    lines = text.split("\n")
    total = len(lines) - (lines[-1] == "")
    try:
        line = int(line)
    except (TypeError, ValueError):
        raise EditError("insert_line must be a line number") from None
    if not 0 <= line <= total:
        raise EditError(f"{path}: insert_line {line} is out of range (0-{total})")
    lines[line:line] = new.removesuffix("\n").split("\n")
    write(path, "\n".join(lines), crlf)
    return f"inserted text after line {line} of {path}"


def create(path, text):
    """Write a whole file, new or not."""
    if os.path.isdir(path):
        raise EditError(f"{path}: is a directory")
    existed = os.path.exists(path)
    write(path, text)
    return f"{'overwrote' if existed else 'created'} {path}"


# --------------------------------------------------------- apply_patch
def parse_patch(patch):
    """Codex's apply_patch format -> [(kind, path, data)]: ("add", path,
    text), ("delete", path, None), ("update", path, (move_to, chunks))
    with chunks [(context header or None, [(mark, line)], at eof)], mark
    one of " -+"."""
    lines = patch.strip("\n").split("\n")
    # A heredoc wrapper (apply_patch <<'EOF' ... EOF) is tolerated.
    if lines and lines[0].lstrip().startswith("<<") and lines[-1].strip() in ("EOF", "'EOF'", '"EOF"'):
        lines = lines[1:-1]
    lines = [ln.rstrip("\r") for ln in lines]
    if not lines or lines[0].strip() != "*** Begin Patch":
        raise EditError("the patch must start with '*** Begin Patch'")
    if lines[-1].strip() != "*** End Patch":
        raise EditError("the patch must end with '*** End Patch'")
    lines = lines[1:-1]
    hunks, i = [], 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("*** Add File: "):
            path, i, body = ln[len("*** Add File: "):].strip(), i + 1, []
            while i < len(lines) and not lines[i].startswith("*** "):
                if not lines[i].startswith("+"):
                    raise EditError(f"line {i + 2} of the patch: lines of an added file start with '+'")
                body.append(lines[i][1:])
                i += 1
            hunks.append(("add", path, "\n".join(body) + "\n" if body else ""))
        elif ln.startswith("*** Delete File: "):
            hunks.append(("delete", ln[len("*** Delete File: "):].strip(), None))
            i += 1
        elif ln.startswith("*** Update File: "):
            path, i, move = ln[len("*** Update File: "):].strip(), i + 1, None
            if i < len(lines) and lines[i].startswith("*** Move to: "):
                move, i = lines[i][len("*** Move to: "):].strip(), i + 1
            chunks, cur = [], None
            while i < len(lines) and not (lines[i].startswith("*** ") and lines[i] != "*** End of File"):
                ln = lines[i]
                if ln.startswith("@@"):
                    cur = [ln[2:].strip() or None, [], False]
                    chunks.append(cur)
                elif ln == "*** End of File":
                    if cur is None:
                        raise EditError(f"line {i + 2} of the patch: '*** End of File' before any change")
                    cur[2] = True
                else:
                    if cur is None or cur[2]:
                        cur = [None, [], False]
                        chunks.append(cur)
                    mark, rest = (ln[:1], ln[1:]) if ln else (" ", "")
                    if mark not in " -+":
                        raise EditError(f"line {i + 2} of the patch: a change line starts with"
                                        f" ' ', '-' or '+': {ln!r}")
                    cur[1].append((mark, rest))
                i += 1
            chunks = [tuple(ch) for ch in chunks if ch[0] or ch[1]]
            if not chunks and not move:
                raise EditError(f"{path}: the update has no changes")
            hunks.append(("update", path, (move, chunks)))
        elif not ln.strip():
            i += 1
        else:
            raise EditError(f"line {i + 2} of the patch: expected '*** Add File:', "
                            f"'*** Delete File:' or '*** Update File:', got {ln!r}")
    if not hunks:
        raise EditError("the patch has no files")
    return hunks


def seek(lines, pattern, start, eof=False):
    """Index of `pattern` (a list of lines) in `lines` at or after `start`,
    comparing exactly, then ignoring trailing, then all surrounding
    whitespace (as Codex does); None if absent."""
    if not pattern:
        return len(lines)
    last = len(lines) - len(pattern)
    starts = ([last] if eof and last >= start else []) + list(range(start, last + 1))
    for norm in (lambda s: s, str.rstrip, str.strip):
        want = [norm(p) for p in pattern]
        for i in starts:
            if [norm(x) for x in lines[i:i + len(pattern)]] == want:
                return i
    return None


def update_text(path, text, chunks):
    lines = text.split("\n")
    trailing = lines and lines[-1] == ""
    if trailing:
        lines.pop()
    cursor, plan = 0, []
    for header, ops, eof in chunks:
        if header is not None:
            at = seek(lines, [header], cursor)
            if at is None:
                raise EditError(f"{path}: context line not found: @@ {header}")
            cursor = at + 1
        old = [t for m, t in ops if m != "+"]
        if not old:
            plan.append((len(lines), 0, [t for _, t in ops]))
            continue
        at = seek(lines, old, cursor, eof)
        if at is None and old[-1] == "":  # a blank last line the file lacks
            ops = ops[:-1] if ops[-1] == (" ", "") else ops
            old = [t for m, t in ops if m != "+"]
            at = seek(lines, old, cursor, eof)
        if at is None:
            raise EditError(f"{path}: these lines were not found"
                            + (" (searching after the earlier changes)" if cursor else "")
                            + ":\n" + "\n".join(old) + near_miss("\n".join(lines), "\n".join(old)))
        # Context lines stay as they are in the file (they may have matched
        # only up to whitespace).
        new, k = [], at
        for m, t in ops:
            if m == " ":
                new.append(lines[k])
            elif m == "+":
                new.append(t)
            k += m != "+"
        plan.append((at, len(old), new))
        cursor = at + len(old)
    for at, n, new in sorted(plan, reverse=True):
        lines[at:at + n] = new
    return "\n".join(lines) + ("\n" if trailing or not lines else "")


def apply_patch(patch):
    hunks = parse_patch(patch)
    writes, report = [], []
    for kind, path, data in hunks:  # check everything before writing
        if kind == "add":
            if os.path.exists(path):
                raise EditError(f"{path}: already exists (use '*** Update File:')")
            writes.append(("write", path, data, False))
            report.append(f"A {path}")
        elif kind == "delete":
            if not os.path.isfile(path):
                raise EditError(f"{path}: no such file")
            writes.append(("delete", path, None, False))
            report.append(f"D {path}")
        else:
            move, chunks = data
            text, crlf = read(path)
            text = update_text(path, text, chunks) if chunks else text
            if move:
                writes += [("write", move, text, crlf), ("delete", path, None, False)]
            else:
                writes.append(("write", path, text, crlf))
            report.append(f"M {move or path}")
    for kind, path, text, crlf in writes:
        if kind == "write":
            write(path, text, crlf)
        else:
            try:
                os.unlink(path)
            except OSError as e:
                raise EditError(f"{path}: cannot delete: {e.strerror}") from None
    return "Success. Updated the following files:\n" + "\n".join(report)


# ----------------------------------------------------------- requests
def run(req):
    """Carry out a request (see tools.edit_request); returns (message,
    is_error)."""
    try:
        op = req.get("op")
        path = os.path.expanduser(req.get("path") or "")
        if op != "patch" and not path:
            raise EditError("no path given")
        if op == "replace":
            return apply_replacements(path, [tuple(e) for e in req["edits"]],
                                      req.get("name", "old_string")), False
        if op == "view":
            return view(path, req.get("view_range")), False
        if op == "create":
            return create(path, req.get("text") or ""), False
        if op == "insert":
            return insert(path, req.get("line"), req.get("text") or ""), False
        if op == "patch":
            return apply_patch(req.get("patch") or ""), False
        raise EditError(f"unknown operation {op!r}")
    except EditError as e:
        return str(e), True


def run_child(req, preexec_fn):
    """run() in a child process entered into a sandbox by preexec_fn."""
    import subprocess
    parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = (f"import sys; sys.path.insert(0, {parent!r}); "
            "from claude_light.edit import child_main; child_main()")
    p = subprocess.run([sys.executable, "-IS", "-c", code], input=json.dumps(req),
                       capture_output=True, text=True, preexec_fn=preexec_fn)
    try:
        message, is_error = json.loads(p.stdout)
        return message, is_error
    except ValueError:
        return f"edit failed: {(p.stderr or p.stdout).strip()[-2000:]}", True


def child_main():
    print(json.dumps(run(json.load(sys.stdin))))


# --------------------------------------------------------- edit command
USAGE = """\
usage: edit FILE <<'END_EDIT'
<<<<<<< SEARCH
exact current text (whole lines, with their indentation)
=======
replacement text
>>>>>>> REPLACE
END_EDIT
Several blocks apply in order; each SEARCH must occur exactly once. If any
block fails, the file is left unchanged. An empty SEARCH on a missing FILE
creates it."""

SEARCH, DIVIDER, REPLACE = "<<<<<<< SEARCH", "=======", ">>>>>>> REPLACE"


def parse_blocks(text):
    """SEARCH/REPLACE blocks -> [(old, new)]. Lines between blocks are
    ignored; a block's text keeps its line ends."""
    blocks, lines, i = [], text.splitlines(keepends=True), 0
    while i < len(lines):
        if lines[i].rstrip("\r\n") != SEARCH:
            i += 1
            continue
        start = i
        i += 1
        old, new, part = [], [], None
        while i < len(lines):
            ln = lines[i].rstrip("\r\n")
            if ln == DIVIDER and part is None:
                part = new
            elif ln == REPLACE and part is not None:
                break
            elif ln == SEARCH:
                raise EditError(f"line {i + 1}: a new {SEARCH} inside the block started at line {start + 1}")
            else:
                (old if part is None else part).append(lines[i])
            i += 1
        else:
            raise EditError(f"the block started at line {start + 1} is not closed "
                            f"('{DIVIDER}' and then '{REPLACE}'). If the text has a line"
                            " equal to the here-document's delimiter, the here-document"
                            " ended there (and bash ran the rest as commands): use a"
                            " delimiter the text does not contain")
        blocks.append(("".join(old), "".join(new)))
        i += 1
    return blocks


def main(argv=None):
    """The edit command: edit FILE, SEARCH/REPLACE blocks on stdin."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ("-h", "--help") or sys.stdin.isatty():
        sys.stderr.write(USAGE + "\n")
        sys.exit(0 if args[:1] in (["-h"], ["--help"]) else 2)
    try:
        blocks = parse_blocks(sys.stdin.read())
        if not blocks:
            raise EditError(f"no {SEARCH} / {DIVIDER} / {REPLACE} blocks on stdin\n\n{USAGE}")
        print(apply_replacements(args[0], [(o, n, 1) for o, n in blocks], "SEARCH text"))
    except EditError as e:
        sys.stderr.write(f"edit: {e}\n")
        sys.exit(1)
