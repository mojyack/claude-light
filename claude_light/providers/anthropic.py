"""Anthropic OAuth, Messages API, and explicit prompt caching."""
import json
import os
import tempfile
import time
import urllib.request
import urllib.error
from pathlib import Path
from .base import ApiError, combined, file_lock, resolve as _resolve
from ..cache import with_cache_markers
from ..messages import merge_roles, usage_counts
from ..tools import TEXT_EDITOR_TOOL, WEB_SEARCH_TOOL, model_tools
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
# Separate from the credentials file, which is replaced on every refresh.
LOCK_FILE = CONFIG_DIR / ".claude-light-credentials.lock"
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


def read_oauth():
    try:
        creds = json.loads(CREDS_FILE.read_text())
        return creds, creds["claudeAiOauth"]
    except (OSError, ValueError, KeyError) as e:
        raise ApiError(401, f"cannot load Claude credentials from {CREDS_FILE}; log in with `claude`") from e


def fresh(oauth):
    return oauth["expiresAt"] / 1000 > time.time() + 60


def write_creds(creds):
    """Replace atomically so concurrent readers never see a partial file;
    the temporary file is private from creation."""
    fd, temporary = tempfile.mkstemp(prefix=".credentials-", dir=CREDS_FILE.parent)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(creds, output)
        os.replace(temporary, CREDS_FILE)
    finally:
        Path(temporary).unlink(missing_ok=True)


def load_token():
    creds, oauth = read_oauth()
    if fresh(oauth):
        return oauth["accessToken"]
    with file_lock(LOCK_FILE):
        creds, oauth = read_oauth()
        if fresh(oauth):
            return oauth["accessToken"]
        sent = oauth["refreshToken"]
        body = json.dumps({
            "grant_type": "refresh_token",
            "refresh_token": sent,
            "client_id": CLIENT_ID,
        }).encode()
        req = urllib.request.Request(
            TOKEN_URL, data=body,
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            # Claude Code itself does not take our lock and may have
            # rotated the refresh token meanwhile; use what it stored.
            creds, oauth = read_oauth()
            if oauth["refreshToken"] != sent and fresh(oauth):
                return oauth["accessToken"]
            # 401 whatever the endpoint answered (invalid_grant is a 400):
            # run_turn takes a 400 for a rejected image.
            detail = e.read().decode("utf-8", "replace")[:300]
            raise ApiError(401, f"Claude token refresh failed: HTTP {e.code} {detail};"
                           " log in with `claude`") from e
        oauth["accessToken"] = data["access_token"]
        if data.get("refresh_token"):
            oauth["refreshToken"] = data["refresh_token"]
        oauth["expiresAt"] = int((time.time() + data.get("expires_in", 3600)) * 1000)
        write_creds(creds)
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
        # The timeout is per read: a stream sends pings while the model thinks.
        with urllib.request.urlopen(req, timeout=300) as resp:
            if "text/event-stream" in (resp.headers.get("Content-Type") or ""):
                return read_stream(resp)
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, e.read().decode("utf-8", "replace")[:500])


def stream_events(resp):
    """The JSON payloads of an SSE stream."""
    frame = []
    for line in [*resp, b""]:
        try:
            line = line.decode("utf-8").rstrip("\r\n")
        except UnicodeError as e:
            raise ApiError(502, "Claude returned invalid UTF-8") from e
        if line.startswith("data:"):
            frame.append(line[5:].removeprefix(" "))
        elif not line and frame:
            payload = "\n".join(frame)
            frame.clear()
            try:
                yield json.loads(payload)
            except ValueError as e:
                raise ApiError(502, "Claude returned invalid JSON") from e


def read_stream(resp):
    """Assemble a streamed Messages API reply into the message a
    non-streaming request returns."""
    message, partial_json = None, {}
    for event in stream_events(resp):
        kind = event.get("type")
        if kind == "error":
            error = event.get("error") or {}
            code = 529 if error.get("type") == "overloaded_error" else 502
            raise ApiError(code, json.dumps(error)[:500])
        if kind == "message_start":
            message = event["message"]
            message.setdefault("content", [])
            continue
        if message is None:
            continue  # ping
        content = message["content"]
        if kind == "content_block_start":
            content.append(event["content_block"])
        elif kind == "content_block_delta":
            block, delta = content[event["index"]], event["delta"]
            dtype = delta.get("type")
            if dtype == "text_delta":
                block["text"] = block.get("text", "") + delta["text"]
            elif dtype == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta["thinking"]
            elif dtype == "signature_delta":
                block["signature"] = block.get("signature", "") + delta["signature"]
            elif dtype == "input_json_delta":
                i = event["index"]
                partial_json[i] = partial_json.get(i, "") + delta["partial_json"]
            elif dtype == "citations_delta":
                block.setdefault("citations", []).append(delta["citation"])
        elif kind == "content_block_stop":
            i = event["index"]
            if i in partial_json:
                try:
                    content[i]["input"] = json.loads(partial_json.pop(i) or "{}")
                except ValueError:
                    content[i]["input"] = {}  # cut off; such calls are not run
        elif kind == "message_delta":
            message.update(event.get("delta") or {})
            message["usage"] = {**(message.get("usage") or {}), **(event.get("usage") or {})}
        elif kind == "message_stop":
            return message
    raise ApiError(502, "Claude stream ended before message_stop")


def call_api(model, system, messages, cache):
    model, effort = resolve(model)
    system, messages = with_cache_markers(system, merge_roles(messages), cache.ttl)
    body = {
        "model": model,
        # Thinking counts against it: a low limit cuts off long thoughts
        # and large file writes. Streaming keeps such long replies alive.
        "max_tokens": 64000,
        "stream": True,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort},
        "system": system,
        "tools": model_tools([TEXT_EDITOR_TOOL], [WEB_SEARCH_TOOL]),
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
            resp = post(dict(cache.body, max_tokens=0, stream=False))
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
