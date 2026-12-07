"""Read Codex CLI credentials and renew ChatGPT OAuth access tokens."""
import base64
import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .base import ApiError

CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
TOKEN_URL = "https://auth.openai.com/oauth/token"


def auth_path():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser() / "auth.json"


def claims(token):
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, IndexError, UnicodeError):
        return {}


def credentials(force_refresh=False):
    """Return (bearer, account id, is ChatGPT); never print credentials."""
    key = os.environ.get("OPENAI_API_KEY")
    if key:
        return key, None, False
    path = auth_path()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot load Codex credentials from {path}; run `codex login` or set OPENAI_API_KEY") from e
    if data.get("auth_mode") == "apikey" or not data.get("tokens"):
        if data.get("OPENAI_API_KEY"):
            return data["OPENAI_API_KEY"], None, False
        raise ValueError("Codex credentials are missing; run `codex login`")
    tokens = data["tokens"]
    token = tokens.get("access_token", "")
    expires = claims(token).get("exp", 0)
    if force_refresh or expires <= time.time() + 60:
        if not tokens.get("refresh_token"):
            raise ValueError("Codex token expired; run `codex login`")
        req = urllib.request.Request(TOKEN_URL, data=json.dumps({
            "client_id": CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
        }).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                refreshed = json.load(response)
        except urllib.error.HTTPError as e:
            raise ApiError(e.code, "Codex token refresh failed; run `codex login`") from e
        if not refreshed.get("access_token"):
            raise ValueError("Codex refresh returned no access token; run `codex login`")
        for name in ("access_token", "refresh_token", "id_token"):
            if refreshed.get(name):
                tokens[name] = refreshed[name]
        data["last_refresh"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        # Replace atomically; temporary credentials are private from creation.
        fd, temporary = tempfile.mkstemp(prefix=".auth-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as output:
                json.dump(data, output)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        token = tokens["access_token"]
    account = tokens.get("account_id") or claims(token).get("https://api.openai.com/auth", {}).get("chatgpt_account_id")
    return token, account, True
