"""What runs as a shim (a stand-in for a command, first in the PATH of the
model's commands; see tweaks.py): check the arguments, then exec the real
command, or refuse with a message the model can act on.

It runs on every call of the command it stands in for, so it imports
nothing beyond os and sys.
"""
import os
import sys


# In every shim (tweaks.install).
SHIM_MARK = b"\nfrom claude_light.shim import main\n"


def is_shim(path):
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return False
    return head.startswith(b"#!") and SHIM_MARK in head


def real_command(name):
    """The command's path in PATH, skipping shims: this claude-light's and
    those of any claude-light it runs under (each would find the other's
    shim as the real command, and loop). Recognized by their content, not
    by an environment variable: doas or sudo may drop that and keep PATH."""
    for d in os.environ.get("PATH", "").split(os.pathsep):
        path = os.path.join(d or ".", name)
        if os.path.isfile(path) and os.access(path, os.X_OK) and not is_shim(path):
            return path
    return None


# --- find ---------------------------------------------------------------

def find_starts(args):
    """GNU find's starting points (all paths before the expression) and
    whether the expression limits the depth."""
    i = 0
    while i < len(args):  # leading options: -H -L -P -D debugopts -Olevel
        a = args[i]
        if a in ("-H", "-L", "-P"):
            i += 1
        elif a == "-D":
            i += 2
        elif a.startswith("-O"):
            i += 1
        elif a == "--":
            i += 1
            break
        else:
            break
    starts = []
    while i < len(args) and not args[i].startswith("-") and args[i] not in ("(", "!"):
        starts.append(args[i])
        i += 1
    expr = args[i:]
    if "-files0-from" in expr:
        return [], True  # the starting points are in a file; let it be
    return starts or ["."], "-maxdepth" in expr


# --- grep ---------------------------------------------------------------

GREP_SHORT_WITH_ARG = set("ABCDXdefm")
# GNU grep's long options; True: takes an argument (required or optional,
# only "--color" and "--colour" are optional: they never take the next word).
GREP_LONG = {
    "after-context": True, "before-context": True, "context": True,
    "basic-regexp": False, "extended-regexp": False, "fixed-strings": False,
    "perl-regexp": False, "regexp": True, "file": True, "ignore-case": False,
    "no-ignore-case": False, "word-regexp": False, "line-regexp": False,
    "null-data": False, "no-messages": False, "invert-match": False,
    "version": False, "help": False, "max-count": True, "byte-offset": False,
    "line-number": False, "no-line-number": False, "line-buffered": False,
    "with-filename": False, "no-filename": False, "label": True,
    "only-matching": False, "quiet": False, "silent": False,
    "binary-files": True, "text": False, "devices": True, "directories": True,
    "exclude": True, "exclude-from": True, "exclude-dir": True, "include": True,
    "recursive": False, "dereference-recursive": False,
    "files-without-match": False, "files-with-matches": False, "count": False,
    "initial-tab": False, "null": False, "color": None, "colour": None,
    "binary": False, "group-separator": True, "no-group-separator": False,
}


def grep_long(name):
    """Full name of a long option, given whole or as an unambiguous prefix."""
    if name in GREP_LONG:
        return name
    matches = [n for n in GREP_LONG if n.startswith(name)]
    return matches[0] if len(matches) == 1 else name


def grep_starts(args):
    """The paths GNU grep would search recursively (empty if it would not
    recurse)."""
    recurse = False
    has_pattern = False  # given with -e / -f
    operands = []
    posix = "POSIXLY_CORRECT" in os.environ
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            operands += args[i:]
            break
        if a.startswith("--"):
            name, eq, value = a[2:].partition("=")
            name = grep_long(name)
            if GREP_LONG.get(name) and not eq:
                value = args[i] if i < len(args) else ""
                i += 1
            if name in ("recursive", "dereference-recursive"):
                recurse = True
            elif name == "directories":
                recurse = value == "recurse"
            elif name in ("regexp", "file"):
                has_pattern = True
            continue
        if a.startswith("-") and a != "-":
            j = 1
            while j < len(a):
                c = a[j]
                j += 1
                if c in GREP_SHORT_WITH_ARG:
                    if j < len(a):
                        value = a[j:]
                    else:
                        value = args[i] if i < len(args) else ""
                        i += 1
                    if c == "d":
                        recurse = value == "recurse"
                    elif c in "ef":
                        has_pattern = True
                    break
                if c in "rR":
                    recurse = True
            continue
        operands.append(a)
        if posix:
            operands += args[i:]
            break
    if not recurse:
        return []
    if not has_pattern:
        operands = operands[1:]
    return [p for p in operands if p != "-"] if operands else ["."]


# --- main ---------------------------------------------------------------

def refused(path, big_dirs):
    real = os.path.realpath(path)
    return real if real in big_dirs else None


def main(command, config):
    args = sys.argv[1:]
    big_dirs = config.get("forbid-big-search")
    if big_dirs:
        if command == "find":
            starts, bounded = find_starts(args)
            if bounded:
                starts = []
            hint, status = "Search a narrower path, or add -maxdepth.", 1
        else:
            starts = grep_starts(args)
            hint, status = "Search a narrower path.", 2
        for path in starts:
            real = refused(path, big_dirs)
            if real:
                shown = path if path == real else f"{path} ({real})"
                sys.stderr.write(
                    f"{command}: refusing to search {shown}: too large"
                    " (claude-light forbid-big-search).\n"
                    "Refused directories (subdirectories are fine): "
                    + ", ".join(big_dirs) + f"\n{hint}\n")
                sys.exit(status)
    real = real_command(command)
    if real is None:
        sys.stderr.write(f"{command}: command not found\n")
        sys.exit(127)
    os.execv(real, [command] + args)
