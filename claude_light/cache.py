"""Anthropic prompt cache tracking and provider-neutral token status."""
import time
from . import tools
from .messages import as_blocks, usage_counts

def with_cache_markers(system, messages, ttl):
    """Return copies of system/messages with prompt-cache breakpoints.

    One marker on the last system block (tools render before system, so
    it covers them too) and one on the last block of the newest message,
    so each request reads the previous request's prefix from the cache
    and writes the new tail. The stored history is never modified.
    ttl: "5m", "1h", or None (no caching).
    """
    if ttl is None:
        return system, messages
    cc = {"type": "ephemeral"} if ttl == "5m" else {"type": "ephemeral", "ttl": ttl}
    system = system[:-1] + [dict(system[-1], cache_control=cc)]
    if messages:
        last = messages[-1]
        content = as_blocks(last["content"])
        # Thinking blocks take no marker; the newest message ends in one
        # only when it is a paused reply (pause_turn) sent back.
        marked = [i for i, b in enumerate(content)
                  if b.get("type") not in ("thinking", "redacted_thinking")]
        if marked:
            i = marked[-1]
            content = content[:i] + [dict(content[i], cache_control=cc)] + content[i + 1:]
            messages = messages[:-1] + [dict(last, content=content)]
    return system, messages


TTL_SECONDS = {"1h": 3600, "5m": 300}


class CacheState:
    """What the prompt cache holds, for keep-alive and the status line."""

    def __init__(self, ttl, keepalive=True):
        self.ttl = ttl              # "1h", "5m" or None (caching off)
        self.keepalive = keepalive
        self.body = None            # last successful request, for replay
        self.started = None         # its start (monotonic): TTL counts from here
        self.cached = False         # whether it read or wrote the cache
        self.context = None         # conversation size in tokens
        self.retry_at = 0           # after a failed keep-alive

    def record(self, body, started, usage, ping=False):
        self.body = body
        self.started = started
        inp, read, write, out = usage_counts(usage)
        self.cached = self.ttl is not None and read + write > 0
        if not ping:
            self.context = inp + read + write + out

    def expires_in(self):
        """Seconds until the cached prefix expires, or None if not cached."""
        if not self.cached:
            return None
        left = self.started + TTL_SECONDS[self.ttl] - time.monotonic()
        return left if left > 0 else None

    def keepalive_in(self):
        """Seconds until the next keep-alive is due, or None if none is.

        Only a still-warm cache is kept alive: re-creating an expired one
        would just be a full-price write with nobody asking for it.
        """
        left = self.expires_in()
        if not self.keepalive or left is None:
            return None
        margin = min(300, TTL_SECONDS[self.ttl] / 5)
        return max(0, left - margin, self.retry_at - time.monotonic())

    def status(self):
        if self.ttl is None:
            cache = "cache off"
        elif self.body is None:
            cache = "cache empty"
        elif not self.cached:
            cache = "not cached (prompt too short)"
        elif self.expires_in() is None:
            cache = "cache expired"
        else:
            until = time.strftime("%H:%M", time.localtime(time.time() + self.expires_in()))
            cache = f"cache warm until {until}"
        parts = [cache]
        if self.ttl is not None:
            parts.append("keep-alive " + ("on" if self.keepalive else "off"))
        parts.append("context " + (f"{self.context:,} tok" if self.context is not None else "-"))
        if tools.JOBS:
            parts.append(f"jobs {len(tools.JOBS)}")
        return "[" + " | ".join(parts) + "]"



class AutoCacheState(CacheState):
    """The provider caches automatically (Codex, Antigravity); Anthropic
    keep-alives don't apply."""

    def __init__(self, label):
        super().__init__(None, keepalive=False)
        self.label = label

    def status(self):
        context = f"{self.context:,} tok" if self.context is not None else "-"
        jobs = f" | jobs {len(tools.JOBS)}" if tools.JOBS else ""
        return f"[{self.label} automatic caching | context {context}{jobs}]"
