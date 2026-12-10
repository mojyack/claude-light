"""Read Antigravity CLI (agy) credentials and renew its Google OAuth token."""
import json
import mmap
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .base import ApiError, file_lock

# agy's installed-app OAuth client. Its secret ships in the agy binary
# (installed-app secrets are not confidential) but is not copied here: it is
# read from $AGY_CLIENT_SECRET or found in the installed agy at refresh time.
CLIENT_ID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
SECRET_PATTERN = re.compile(rb"GOCSPX-[A-Za-z0-9_-]{28}")
TOKEN_URL = "https://oauth2.googleapis.com/token"
LOGIN_HINT = "run `agy` once and log in"


def token_path():
    return Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


_known_secret = None


def client_secrets():
    """Candidate client secrets: $AGY_CLIENT_SECRET, else every one in agy."""
    if _known_secret:
        return [_known_secret]
    if os.environ.get("AGY_CLIENT_SECRET"):
        return [os.environ["AGY_CLIENT_SECRET"]]
    binary = shutil.which("agy") or shutil.which("agy", path=str(Path.home() / ".local" / "bin"))
    if not binary:
        raise ValueError("agy not found in PATH; install agy or set AGY_CLIENT_SECRET")
    with open(os.path.realpath(binary), "rb") as f, \
            mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        found = list(dict.fromkeys(m.group().decode() for m in SECRET_PATTERN.finditer(data)))
    if not found:
        raise ValueError(f"no OAuth client secret found in {binary}; set AGY_CLIENT_SECRET")
    return found


def refresh(refresh_token):
    """Refresh with the first client secret Google accepts for CLIENT_ID."""
    global _known_secret
    for secret in client_secrets():
        req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode({
            "client_id": CLIENT_ID,
            "client_secret": secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                refreshed = json.load(response)
        except urllib.error.HTTPError as e:
            try:
                wrong_secret = json.load(e).get("error") == "invalid_client"
            except (ValueError, AttributeError):
                wrong_secret = False
            if wrong_secret:
                continue
            # 401 whatever the endpoint answered (invalid_grant is a 400):
            # run_turn takes a 400 for a rejected image.
            raise ApiError(401, f"Antigravity token refresh failed: HTTP {e.code}; {LOGIN_HINT}") from e
        _known_secret = secret
        return refreshed
    raise ValueError("no client secret was accepted for agy's OAuth client; set AGY_CLIENT_SECRET")


def expiry_time(text):
    """Seconds since the epoch of agy's RFC 3339 expiry (Go writes nanoseconds)."""
    try:
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return 0


def read_token(path):
    try:
        data = json.loads(path.read_text())
        return data, data["token"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ValueError(f"cannot load Antigravity credentials from {path}; {LOGIN_HINT}") from e


def usable(token, rejected):
    """Unexpired and not the token the API just refused."""
    return bool(token.get("access_token")) and token["access_token"] != rejected \
        and expiry_time(token.get("expiry")) > time.time() + 60


def access_token(rejected=None):
    """Return a valid access token; `rejected` is one the API refused, which
    forces a refresh. Refreshed tokens are written back for agy too.
    Never print credentials."""
    path = token_path()
    data, token = read_token(path)
    if usable(token, rejected):
        return token["access_token"]
    # Google does not normally rotate refresh tokens, but parallel sessions
    # would still all refresh; see file_lock.
    with file_lock(path.parent / ".claude-light-token.lock"):
        data, token = read_token(path)
        if usable(token, rejected):
            return token["access_token"]
        if not token.get("refresh_token"):
            raise ValueError(f"Antigravity token expired; {LOGIN_HINT}")
        refreshed = refresh(token["refresh_token"])
        if not refreshed.get("access_token"):
            raise ValueError(f"Antigravity refresh returned no access token; {LOGIN_HINT}")
        expires_in = int(refreshed.get("expires_in") or 3599)
        token["access_token"] = refreshed["access_token"]
        if refreshed.get("refresh_token"):
            token["refresh_token"] = refreshed["refresh_token"]
        token["expires_in"] = expires_in
        # Same shape as agy's own file (Go parses RFC 3339 with an offset).
        token["expiry"] = (datetime.now(timezone.utc).astimezone()
                           + timedelta(seconds=expires_in)).isoformat()
        # Replace atomically; temporary credentials are private from creation.
        fd, temporary = tempfile.mkstemp(prefix=".token-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as output:
                json.dump(data, output)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return token["access_token"]
