#!/usr/bin/env python3
"""Log in to muse.ai for claude-light's muse-chat provider.

  tools/login-muse.py [EMAIL|PHONE] [--region US]

Asks muse.ai to send a one-time code to the email address or phone number,
reads the code from the terminal, and saves the session cookies to
$XDG_CONFIG_HOME/claude-light/muse.json (default ~/.config/, mode 0600).
Standard library only.
"""
import argparse
import http.cookiejar
import json
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from claude_light.providers import muse_gateway  # noqa: E402
from claude_light.providers.base import ApiError  # noqa: E402

ORIGIN = muse_gateway.ORIGIN


class Client:
    """Cookie-keeping JSON client for the muse.ai login endpoints."""

    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.headers = {"User-Agent": muse_gateway.UA, "Origin": ORIGIN, "Referer": ORIGIN + "/",
                        "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors",
                        "Sec-Fetch-Dest": "empty", "x-hatch-waterfall-id": str(uuid.uuid4())}

    def post(self, path, body):
        req = urllib.request.Request(ORIGIN + path, data=json.dumps(body).encode(), headers={
            **self.headers, "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=30) as response:
                status, text = response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            status, text = e.code, e.read().decode("utf-8", "replace")
        try:
            data = json.loads(text)
        except ValueError:
            data = {}
        return status, data if isinstance(data, dict) else {}, text

    def get(self, path):
        req = urllib.request.Request(ORIGIN + path, headers={"User-Agent": muse_gateway.UA})
        with self.opener.open(req, timeout=30) as response:
            response.read()

    def cookies(self):
        return {c.name: c.value for c in self.jar if c.domain.endswith("muse.ai") and c.value}


def fail(message):
    sys.exit(f"login-muse: {message}")


def main():
    ap = argparse.ArgumentParser(prog="login-muse", description="Log in to muse.ai for claude-light")
    ap.add_argument("contact", nargs="?", help="email address or phone number")
    ap.add_argument("--region", default="US", help="phone number region (default: US)")
    args = ap.parse_args()
    contact = args.contact or input("Mobile number or email: ").strip()
    if not contact:
        fail("no email address or phone number")

    client = Client()
    status, data, text = client.post("/api/auth/native/restart", {})
    if status >= 400 or "csrf_token" not in data:
        fail(f"cannot start the login: {status} {text[:300]}")
    client.headers.update({"X-Hatch-CSRF-Token": data["csrf_token"],
                           "x-hatch-caa-reg-entry-point": "login_home"})
    status, data, text = client.post("/api/auth/native/send-otp",
                                     {"contact_point": contact, "region": args.region})
    if status >= 400 or data.get("registration_state") != "otp_sent":
        fail(f"cannot send the code: {status} {text[:300]}")
    if not data.get("has_muse_account", True):
        print("warning: this account has no Muse account", file=sys.stderr)
    code = input(f"Code sent to {contact}: ").strip()
    status, data, text = client.post("/api/auth/native/confirm-otp", {
        "otp_code": code, "remember_device": True, "supports_muse_link_transparency": True,
        "security_key_related_origins": True})
    if status >= 400:
        fail(f"login failed: {status} {text[:300]}")
    if "redirect_to" not in data:
        fail(f"login not finished (more verification may be needed): {text[:300]}")
    client.get("/")  # the page sets the remaining session cookies
    cookies = client.cookies()
    if "hatch_sess" not in cookies:
        fail("login failed: no hatch_sess cookie")

    state = muse_gateway.load_state()
    state.pop("gateway", None)
    state["cookies"] = cookies
    muse_gateway.save_state(state)
    try:
        muse_gateway.gateway_init(state, force=True)
    except (ValueError, ApiError) as e:
        fail(f"logged in, but the Muse page did not accept the session: {e}")
    muse_gateway.node_id(state)
    print(f"Logged in; saved to {muse_gateway.state_path()}")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
