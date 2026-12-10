"""Parallel sessions refreshing one OAuth token (single-use refresh tokens).
No real credentials or network: the token endpoint is mocked."""
import base64
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from claude_light.providers import agy_auth, anthropic, codex_auth, muse_gateway
from claude_light.providers.base import ApiError

SESSIONS = 6


class TokenServer:
    """Token endpoint whose refresh tokens are single-use, like Anthropic's
    and OpenAI's. Slow, so concurrent refreshes overlap."""

    def __init__(self, first, access=lambda n: f"at{n}"):
        self.valid, self.access, self.calls, self.n = first, access, 0, 0
        self.mutex = threading.Lock()

    def __call__(self, req, timeout=None):
        sent = json.loads(req.data)["refresh_token"]
        time.sleep(0.1)
        with self.mutex:
            self.calls += 1
            if sent != self.valid:
                raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {},
                                             io.BytesIO(b'{"error":"invalid_grant"}'))
            self.n += 1
            self.valid = f"rt{self.n}"
            return io.BytesIO(json.dumps({"access_token": self.access(self.n),
                                          "refresh_token": self.valid, "expires_in": 28800}).encode())


def in_parallel(fn):
    """Run fn in SESSIONS threads (each takes the flock through its own
    open(), so they exclude each other like processes); results or errors."""
    results = [None] * SESSIONS

    def run(i):
        try:
            results[i] = fn()
        except Exception as e:  # noqa: BLE001 - reported to the test
            results[i] = e
    threads = [threading.Thread(target=run, args=(i,)) for i in range(SESSIONS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def jwt(exp):
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def other_cli_rotates(path, write):
    """urlopen that fails like a used-up refresh token after another CLI
    (which ignores our lock) has stored fresh tokens."""
    def urlopen(req, timeout=None):
        write()
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {},
                                     io.BytesIO(b'{"error":"invalid_grant"}'))
    return urlopen


class AnthropicRefreshTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.creds = Path(tmp.name) / ".credentials.json"
        for p in (patch.object(anthropic, "CREDS_FILE", self.creds),
                  patch.object(anthropic, "LOCK_FILE", Path(tmp.name) / "lock")):
            p.start()
            self.addCleanup(p.stop)

    def write(self, refresh, expires=0, access="old"):
        self.creds.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": access, "refreshToken": refresh, "expiresAt": expires, "other": 1}}))
        self.creds.chmod(0o600)

    def test_parallel_sessions_refresh_once(self):
        self.write("rt0")
        server = TokenServer("rt0")
        with patch.object(anthropic.urllib.request, "urlopen", server):
            results = in_parallel(anthropic.load_token)
        self.assertEqual(results, ["at1"] * SESSIONS)
        self.assertEqual(server.calls, 1)
        saved = json.loads(self.creds.read_text())["claudeAiOauth"]
        self.assertEqual((saved["refreshToken"], saved["other"]), ("rt1", 1))
        self.assertEqual(self.creds.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.creds.parent.iterdir() if p.name.startswith(".credentials-")], [])

    def test_token_rotated_by_claude_code_is_used(self):
        self.write("rt0")
        fresh = lambda: self.write("rt-cc", (time.time() + 3600) * 1000, "cc")
        with patch.object(anthropic.urllib.request, "urlopen", other_cli_rotates(self.creds, fresh)):
            self.assertEqual(anthropic.load_token(), "cc")

    def test_failed_refresh_is_an_api_error_not_400(self):
        self.write("revoked")
        with patch.object(anthropic.urllib.request, "urlopen", TokenServer("rt0")), \
                self.assertRaisesRegex(ApiError, "invalid_grant") as e:
            anthropic.load_token()
        self.assertEqual(e.exception.code, 401)  # a 400 would pass for a rejected image
        self.creds.unlink()
        with self.assertRaises(ApiError):
            anthropic.load_token()


class CodexRefreshTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "auth.json"
        p = patch.dict(os.environ, {"CODEX_HOME": tmp.name, "OPENAI_API_KEY": ""})
        p.start()
        self.addCleanup(p.stop)

    def write(self, access, refresh):
        self.path.write_text(json.dumps({"tokens": {
            "access_token": access, "refresh_token": refresh, "account_id": "acct"}}))

    def test_parallel_sessions_refresh_once(self):
        self.write(jwt(0), "rt0")
        server = TokenServer("rt0", lambda n: jwt(time.time() + 3600 + n))
        with patch.object(codex_auth.urllib.request, "urlopen", server):
            results = in_parallel(codex_auth.credentials)
        self.assertEqual(server.calls, 1)
        self.assertEqual(len(set(results)), 1, results)
        self.assertEqual(results[0][1:], ("acct", True))

    def test_parallel_401_refreshes_once(self):
        """Every session gets a 401 for the same (unexpired) token: one
        refresh, the others use the token it stored."""
        refused = jwt(time.time() + 3600)
        self.write(refused, "rt0")
        server = TokenServer("rt0", lambda n: jwt(time.time() + 3600 + n))
        with patch.object(codex_auth.urllib.request, "urlopen", server):
            results = in_parallel(lambda: codex_auth.credentials(rejected=refused))
        self.assertEqual(server.calls, 1)
        self.assertEqual(len(set(results)), 1, results)
        self.assertNotEqual(results[0][0], refused)

    def test_token_rotated_by_codex_cli_is_used(self):
        self.write(jwt(0), "rt0")
        fresh = jwt(time.time() + 3600)
        with patch.object(codex_auth.urllib.request, "urlopen",
                          other_cli_rotates(self.path, lambda: self.write(fresh, "rt-cli"))):
            self.assertEqual(codex_auth.credentials()[0], fresh)

    def test_failed_refresh_is_401(self):
        self.write(jwt(0), "revoked")
        with patch.object(codex_auth.urllib.request, "urlopen", TokenServer("rt0")), \
                self.assertRaises(ApiError) as e:
            codex_auth.credentials()
        self.assertEqual(e.exception.code, 401)


class AgyRefreshTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "antigravity-oauth-token"
        for p in (patch.object(agy_auth, "token_path", return_value=self.path),
                  patch.object(agy_auth, "client_secrets", return_value=["secret"]),
                  patch.object(agy_auth, "_known_secret", None)):
            p.start()
            self.addCleanup(p.stop)
        self.path.write_text(json.dumps({"token": {
            "access_token": "old", "refresh_token": "rt", "expiry": "2000-01-01T00:00:00+00:00"}}))
        self.calls = 0

    def urlopen(self, req, timeout=None):
        time.sleep(0.1)
        self.calls += 1
        return io.BytesIO(json.dumps({"access_token": f"new{self.calls}", "expires_in": 3599}).encode())

    def test_parallel_sessions_refresh_once(self):
        with patch.object(agy_auth.urllib.request, "urlopen", self.urlopen):
            self.assertEqual(in_parallel(agy_auth.access_token), ["new1"] * SESSIONS)
        self.assertEqual(self.calls, 1)

    def test_rejected_token_is_refreshed_once(self):
        with patch.object(agy_auth.urllib.request, "urlopen", self.urlopen):
            token = agy_auth.access_token()
            self.assertEqual(in_parallel(lambda: agy_auth.access_token(rejected=token)),
                             ["new2"] * SESSIONS)
        self.assertEqual(self.calls, 2)

    def test_failed_refresh_is_401(self):
        error = urllib.error.HTTPError(agy_auth.TOKEN_URL, 400, "Bad Request", {},
                                       io.BytesIO(b'{"error":"invalid_grant"}'))
        with patch.object(agy_auth.urllib.request, "urlopen", side_effect=error), \
                self.assertRaises(ApiError) as e:
            agy_auth.access_token()
        self.assertEqual(e.exception.code, 401)


class MuseStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name})
        p.start()
        self.addCleanup(p.stop)
        self.fetches = 0

    def fetch(self, state):
        time.sleep(0.1)
        self.fetches += 1
        state["cookies"]["hatch_sess"] = f"rotated{self.fetches}"
        state["gateway"] = {"init": {"n": self.fetches}, "expires": time.time() + 3600}
        muse_gateway.save_state(state)
        return state["gateway"]["init"]

    def test_parallel_sessions_fetch_once_and_keep_cookies(self):
        muse_gateway.save_state({"cookies": {"hatch_sess": "s0"}, "node_id": "n"})
        with patch.object(muse_gateway, "fetch_gateway_init", self.fetch):
            results = in_parallel(lambda: muse_gateway.gateway_init(muse_gateway.load_state()))
        self.assertEqual(results, [{"n": 1}] * SESSIONS)
        self.assertEqual(self.fetches, 1)
        self.assertEqual(muse_gateway.load_state()["cookies"]["hatch_sess"], "rotated1")

    def test_forced_refresh_skips_tokens_another_session_fetched(self):
        muse_gateway.save_state({"cookies": {"hatch_sess": "s0"}})
        with patch.object(muse_gateway, "fetch_gateway_init", self.fetch):
            stale = muse_gateway.load_state()
            muse_gateway.gateway_init(stale)                         # fetch 1
            other = muse_gateway.load_state()
            self.assertEqual(muse_gateway.gateway_init(other, force=True), {"n": 2})
            # `stale` was refused {"n": 1}; another session already got {"n": 2}.
            self.assertEqual(muse_gateway.gateway_init(stale, force=True), {"n": 2})
            self.assertEqual(stale["cookies"]["hatch_sess"], "rotated2")
        self.assertEqual(self.fetches, 2)


if __name__ == "__main__":
    unittest.main()
