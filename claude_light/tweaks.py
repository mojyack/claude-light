"""Tweaks: optional changes to how the model's commands behave, chosen
with --tweaks / CLAUDE_LIGHT_TWEAKS ("name,name=value,...").

They are enforced by shims: small scripts standing in for commands, put
first in the PATH of the model's commands (tools.start_command). They are
guards against accidents, not restrictions the model cannot get around
(it can run /usr/bin/find). The system prompt does not mention them: the
accidents are rare, and a shim's refusal says what to do instead.
"""
import json
import os
import sys
from pathlib import Path

PACKAGE_PARENT = str(Path(__file__).resolve().parent.parent)

# name: (default value, commands it shims). A value is a list of paths
# separated by ":"; giving one replaces the default.
TWEAKS = {
    # find and grep -r refuse to search these directories themselves
    # (find is let through with -maxdepth).
    "forbid-big-search": (["/", "/usr", "/home", "/var", "/opt", "/nix", "~"],
                          ["find", "grep"]),
}


def parse(spec):
    """{name: value} from "name,name=a:b,..."; a value is a list of
    absolute paths (~ expanded, symlinks resolved, missing ones dropped).
    Raises ValueError."""
    tweaks = {}
    for item in (spec or "").split(","):
        item = item.strip()
        if not item:
            continue
        name, eq, value = item.partition("=")
        name = name.strip()
        if name not in TWEAKS:
            raise ValueError(f"unknown tweak {name!r} (known: {', '.join(TWEAKS)})")
        if name in tweaks:
            raise ValueError(f"tweak {name!r} given twice")
        if eq and not value.strip():
            raise ValueError(f"tweak {name!r}: empty value")
        paths = value.split(":") if eq else TWEAKS[name][0]
        resolved = []
        for p in paths:
            p = os.path.expanduser(p.strip())
            if not os.path.isabs(p):
                raise ValueError(f"tweak {name!r}: not an absolute path: {p!r}")
            if os.path.exists(p) and os.path.realpath(p) not in resolved:
                resolved.append(os.path.realpath(p))
        tweaks[name] = resolved
    return tweaks


def install(tweaks, bin_dir):
    """Write the shims the tweaks need into bin_dir (created). Returns
    False if they need none."""
    commands = sorted({c for name in tweaks for c in TWEAKS[name][1]})
    if not commands:
        return False
    bin_dir.mkdir(exist_ok=True)
    config = json.dumps(tweaks)
    for command in commands:
        path = bin_dir / command
        path.write_text(
            f"#!{sys.executable} -IS\n"
            "import sys\n"
            f"sys.path.insert(0, {PACKAGE_PARENT!r})\n"
            "from claude_light.shim import main\n"
            f"main({command!r}, {config})\n")
        path.chmod(0o755)
    return True


def describe(tweaks):
    """For the user, at startup."""
    return ", ".join(f"{name} ({', '.join(value)})" for name, value in tweaks.items())
