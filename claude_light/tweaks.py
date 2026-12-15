"""Tweaks: optional changes that make some models do better, chosen
with --tweaks / CLAUDE_LIGHT_TWEAKS ("name,name=value,..."). They are off
by default; docs/model-tune.md says which to turn on for which model.

Some are enforced by shims: small scripts standing in for commands, put
first in the PATH of the model's commands (tools.start_command). Those
are guards against accidents, not restrictions the model cannot get
around (it can run /usr/bin/find). The system prompt does not mention
them: the accidents are rare, and a shim's refusal says what to do
instead.
"""
import json
import os
import sys
from pathlib import Path

PACKAGE_PARENT = str(Path(__file__).resolve().parent.parent)

# name: (default value, commands it shims). A value is a list of paths
# separated by ":"; giving one replaces the default. A default of None:
# the tweak takes no value (its value is True).
TWEAKS = {
    # find and grep -r refuse to search these directories themselves
    # (find is let through with -maxdepth).
    "forbid-big-search": (["/", "/usr", "/home", "/var", "/opt", "/nix", "~"],
                          ["find", "grep"]),
    # Give the model a file edit tool in the format its provider's models
    # were trained on (tools.edit_tools).
    "enable-edit-tool": (None, []),
    # Give the model a web search tool in the form its provider's models
    # were trained on (tools.WEB_SEARCH_ON).
    "enable-web-search": (None, []),
}


def parse(spec):
    """{name: value} from "name,name=a:b,..."; a value is a list of
    absolute paths (~ expanded, symlinks resolved, missing ones dropped),
    or True for a tweak that takes none. Raises ValueError."""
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
        if TWEAKS[name][0] is None:
            if eq:
                raise ValueError(f"tweak {name!r} takes no value")
            tweaks[name] = True
            continue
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
    # Embedded as a string literal: JSON is not Python source (a tweak
    # without a value is true, not True).
    config = json.dumps(tweaks)
    for command in commands:
        write_script(bin_dir, command,
                     "import json\nfrom claude_light.shim import main\n"
                     f"main({command!r}, json.loads({config!r}))\n")
    return True


def write_script(bin_dir, name, code):
    """Write bin_dir/name (bin_dir created), a Python script running code
    with this package importable."""
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / name
    path.write_text(f"#!{sys.executable} -IS\n"
                    "import sys\n"
                    f"sys.path.insert(0, {PACKAGE_PARENT!r})\n" + code)
    path.chmod(0o755)


def describe(tweaks):
    """For the user, at startup: in the form --tweaks takes, so that it
    can be copied, edited and given back."""
    return ",".join(name if value is True else f"{name}={':'.join(value)}"
                    for name, value in tweaks.items())
