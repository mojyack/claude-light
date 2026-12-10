"""Anthropic OAuth, Messages API, and explicit prompt caching."""
import json
import os
import time
import urllib.request
import urllib.error
from pathlib import Path
from .base import ApiError, combined, resolve as _resolve
from ..cache import with_cache_markers
from ..messages import merge_roles, usage_counts
from ..tools import TEXT_EDITOR_TOOL, model_tools
from ..terminal import Activity, META, ERROR, say

MODELS = ("claude-opus-5-5", "claude-sonnet-5-5")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_MODEL = "claude-opus-5-5-high"


def model_ids():
    return combined(MODELS, EFFORTS)


def resolve(model):
    """model+effort id -> (api model, effort)."""
    return _resolve(model, MODELS, EFFORTS)

# Same lookup as Claude Code: $CLAUDE_CONFIG_DIR if set, else ~/.claude.
CONFIG_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
CREDS_FILE = CONFIG_DIR / ".credentials.json"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
API_URL = "https://api.anthropic.com/v1/messages"
# Subscription OAuth requests are only accepted when the first system
# block is the Claude Code identity sentence (this is what every
# third-party OAuth client does).
IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."
# Without a Claude-Code-like UA the token endpoint answers 403 (edge
# filtering of urllib's default UA); the API requests send it too.
USER_AGENT = "claude-cli/2.1.337 (external, cli)"


def load_token():
    creds = json.loads(CREDS_FILE.read_text())
    oauth = creds["claudeAiOauth"]
    if oauth["expiresAt"] / 1000 > time.time() + 60:
        return oauth["accessToken"]
    # Refresh.
    body = json.dumps({
        "grant_type": "refresh_token",
        "refresh_token": oauth["refreshToken"],
        "client_id": CLIENT_ID,
    }).encode()
    req = urllib.request.Request(
        TOKEN_URL, data=body,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read())
    oauth["accessToken"] = data["access_token"]
    if data.get("refresh_token"):
        oauth["refreshToken"] = data["refresh_token"]
    oauth["expiresAt"] = int((time.time() + data.get("expires_in", 3600)) * 1000)
    CREDS_FILE.write_text(json.dumps(creds))
    return oauth["accessToken"]


def post(body):
    """POST a Messages API request; refreshes the OAuth token as needed,
    so long-running sessions outlive a single access token."""
    req = urllib.request.Request(
        API_URL, data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {load_token()}",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "oauth-2025-04-20,claude-code-20250219",
            "User-Agent": USER_AGENT,
            "x-app": "cli",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, e.read().decode("utf-8", "replace")[:500])


def call_api(model, system, messages, cache):
    model, effort = resolve(model)
    system, messages = with_cache_markers(system, merge_roles(messages), cache.ttl)
    body = {
        "model": model,
        "max_tokens": 16384,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort},
        "system": system,
        "tools": model_tools([TEXT_EDITOR_TOOL]),
        "messages": messages,
    }
    started = time.monotonic()
    with Activity("waiting for Claude", META):
        resp = post(body)
    cache.record(body, started, resp.get("usage"))
    return resp


def keep_cache_alive(cache):
    """Replay the last request with max_tokens 0: the API reads the cached
    prefix (refreshing its TTL) and returns without generating anything,
    so only a cache read is billed and the conversation is unchanged."""
    started = time.monotonic()
    try:
        with Activity("refreshing the prompt cache", META):
            resp = post(dict(cache.body, max_tokens=0))
    except (ApiError, OSError, KeyboardInterrupt) as e:
        cache.retry_at = time.monotonic() + 60
        say(f"[cache keep-alive failed: {e}]", ERROR)
        return
    cache.record(cache.body, started, resp.get("usage"), ping=True)
    _, read, write, _ = usage_counts(resp.get("usage"))
    if write and not read:
        say(f"[cache keep-alive: the cache had already expired;"
            f" re-written {write:,} tokens]", ERROR)
    else:
        say(f"[cache keep-alive: read {read:,} tokens]", META)


def authenticate():
    return load_token()
