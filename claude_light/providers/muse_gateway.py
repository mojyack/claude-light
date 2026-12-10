"""Muse (muse.ai) login state and its gateway: HTTP requests framed in
protobuf over a Noise_XX_25519_AESGCM_SHA256 channel on a WebSocket.

The protocol follows muse-proxy (it reverse-engineered the web client).
`tools/login-muse.py` logs in and writes the cookies this module reads.
Unlike the other providers this needs two packages outside
the standard library, `cryptography` (X25519, AES-GCM) and `websockets`;
they are imported only when a Muse connection is opened.
"""
import base64
import hashlib
import hmac
import http.cookies
import json
import os
import secrets
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .base import ApiError, file_lock

ORIGIN = "https://muse.ai"
GATEWAY_URL = "wss://hatch.metaaivm.com/v1/noise"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko)"
      " Chrome/140.0 Safari/537.36")
LOGIN_HINT = "log in with tools/login-muse.py"
INIT_KEY = 'window.__HATCH_GATEWAY_INIT__={"'


def state_path():
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "claude-light" / "muse.json"


def load_state():
    try:
        return json.loads(state_path().read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot read Muse login state {state_path()}: {e}") from e


def save_state(state):
    """Atomic replace; the file holds session cookies, so 0600 from creation."""
    path = state_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=1)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def node_id(state):
    """This client's device id."""
    if "node_id" not in state:
        state["node_id"] = str(uuid.uuid4())
        save_state(state)
    return state["node_id"]


def token_expiry(token):
    """Expiry (epoch seconds) in the notary token's restrictions, or 0."""
    try:
        body = token.split(".")[2]
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        for r in data.get("restrictions", []):
            if r.startswith("timeout:"):
                return int(r[8:])
    except (IndexError, ValueError, TypeError, AttributeError):
        pass
    return 0


def gateway_init(state, force=False):
    """The VM name and tokens the web page embeds for the gateway; cached
    in the state file until shortly before they expire."""
    cached = state.get("gateway")
    if not force and cached and cached.get("expires", 0) > time.time() + 300:
        return cached["init"]
    rejected = cached and cached["init"]
    path = state_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Saving writes back the whole state, cookies included: re-read it under
    # the lock so cookies another session stored are kept, and use the
    # tokens it fetched unless they are the ones that were refused.
    with file_lock(path.with_name("muse.lock")):
        state.clear()
        state.update(load_state())
        cached = state.get("gateway")
        if cached and cached.get("expires", 0) > time.time() + 300 \
                and not (force and cached["init"] == rejected):
            return cached["init"]
        return fetch_gateway_init(state)


def fetch_gateway_init(state):
    cookies = state.get("cookies") or {}
    if "hatch_sess" not in cookies:
        raise ValueError(f"not logged in to Muse; {LOGIN_HINT}")
    req = urllib.request.Request(ORIGIN + "/", headers={
        "User-Agent": UA, "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            text = response.read().decode("utf-8", "replace")
            for header in response.headers.get_all("Set-Cookie") or []:
                jar = http.cookies.SimpleCookie()
                try:
                    jar.load(header)
                except http.cookies.CookieError:
                    continue
                cookies.update({k: m.value for k, m in jar.items() if m.value})
    except urllib.error.URLError as e:
        raise ApiError(getattr(e, "code", 502), f"cannot load {ORIGIN}: {e}") from e
    i = text.find(INIT_KEY)
    if i < 0:
        raise ValueError(f"Muse login expired; {LOGIN_HINT}")
    init, _ = json.JSONDecoder().raw_decode(text, i + len(INIT_KEY) - 2)
    state["cookies"] = cookies
    state["gateway"] = {"init": init,
                        "expires": token_expiry(init.get("noiseNotaryToken", "")) or time.time() + 3600}
    save_state(state)
    return init


# ---------------------------------------------------------------- protobuf (minimal)
def varint(n):
    n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        if not n:
            out.append(b)
            return bytes(out)
        out.append(b | 0x80)


def pb_int(field, value):
    return varint(field << 3) + varint(value)


def pb_bytes(field, value):
    if isinstance(value, str):
        value = value.encode()
    return varint(field << 3 | 2) + varint(len(value)) + value


def pb_parse(b):
    """{field: [values]}; varints as int, length-delimited as bytes."""
    i, out = 0, {}

    def read_varint():
        nonlocal i
        v = s = 0
        while True:
            x = b[i]
            i += 1
            v |= (x & 0x7F) << s
            s += 7
            if x < 0x80:
                return v

    while i < len(b):
        key = read_varint()
        field, kind = key >> 3, key & 7
        if kind == 0:
            v = read_varint()
        elif kind == 2:
            n = read_varint()
            v = bytes(b[i:i + n])
            i += n
        elif kind == 1:
            v, i = b[i:i + 8], i + 8
        elif kind == 5:
            v, i = b[i:i + 4], i + 4
        else:
            raise ValueError("bad protobuf wire type")
        out.setdefault(field, []).append(v)
    return out


def pb_get(message, field, default=None):
    values = message.get(field)
    return values[0] if values else default


# ---------------------------------------------------------------- Noise_XX_25519_AESGCM_SHA256
def hkdf2(ck, ikm):
    t = hmac.digest(ck, ikm, "sha256")
    o1 = hmac.digest(t, b"\x01", "sha256")
    return o1, hmac.digest(t, o1 + b"\x02", "sha256")


class Cipher:
    def __init__(self, key=None):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self.aead = AESGCM(key) if key else None
        self.n = 0

    def _nonce(self):
        nonce = b"\0\0\0\0" + self.n.to_bytes(8, "big")
        self.n += 1
        return nonce

    def encrypt(self, ad, plaintext):
        return self.aead.encrypt(self._nonce(), plaintext, ad) if self.aead else plaintext

    def decrypt(self, ad, ciphertext):
        return self.aead.decrypt(self._nonce(), ciphertext, ad) if self.aead else ciphertext


class NoiseXX:
    """Initiator side of the XX handshake. The server's static key is not
    verified against an attestation (the web client does); the channel is
    encrypted but trusts the TLS connection for the server's identity."""

    def __init__(self):
        self.h = b"Noise_XX_25519_AESGCM_SHA256".ljust(32, b"\0")
        self.ck = self.h
        self.cipher = Cipher()
        self.mix_hash(b"")

    def mix_hash(self, data):
        self.h = hashlib.sha256(self.h + data).digest()

    def mix_key(self, ikm):
        self.ck, key = hkdf2(self.ck, ikm)
        self.cipher = Cipher(key)

    def encrypt_hash(self, plaintext):
        ciphertext = self.cipher.encrypt(self.h, plaintext)
        self.mix_hash(ciphertext)
        return ciphertext

    def decrypt_hash(self, ciphertext):
        plaintext = self.cipher.decrypt(self.h, ciphertext)
        self.mix_hash(ciphertext)
        return plaintext

    @staticmethod
    def public(key):
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    def message1(self, payload):
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        self.e = X25519PrivateKey.generate()
        self.mix_hash(self.public(self.e))
        return self.public(self.e) + self.encrypt_hash(payload)

    def read_message2(self, m):
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
        if len(m) < 96:
            raise ValueError("Noise message 2 too short")
        self.re = X25519PublicKey.from_public_bytes(m[:32])
        self.mix_hash(m[:32])
        self.mix_key(self.e.exchange(self.re))
        rs = self.decrypt_hash(m[32:80])
        self.mix_key(self.e.exchange(X25519PublicKey.from_public_bytes(rs)))
        return self.decrypt_hash(m[80:])

    def message3(self, payload=b""):
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        s = X25519PrivateKey.generate()
        out = self.encrypt_hash(self.public(s))
        self.mix_key(s.exchange(self.re))
        return out + self.encrypt_hash(payload)

    def split(self):
        k1, k2 = hkdf2(self.ck, b"")
        return Cipher(k1), Cipher(k2)


# ---------------------------------------------------------------- gateway connection
class Stream:
    def __init__(self):
        self.status = None
        self.headers = {}
        self.buf = b""
        self.done = False
        self.reset = None
        self.zstd = None


class Gateway:
    """One encrypted connection carrying multiplexed HTTP-like streams."""

    CHUNK = 65489  # bytes of a service request per Noise frame

    def __init__(self, init):
        try:
            import cryptography  # noqa: F401  (used by the Noise handshake)
            from websockets.sync.client import connect
        except ImportError as e:
            raise ApiError(500, "the muse-chat provider needs the Python packages"
                                " `websockets` and `cryptography`") from e
        query = {"vm_id": init["vmName"], "auth_token": init["authToken"],
                 "notary_token": init["noiseNotaryToken"], "app_id": "hatch-web",
                 "app_version": "2", "request_id": str(uuid.uuid4())}
        self.ws = connect(GATEWAY_URL + "?" + urllib.parse.urlencode(query), origin=ORIGIN,
                          user_agent_header=UA, max_size=None, open_timeout=30)
        try:
            hs = NoiseXX()
            self.ws.send(hs.message1(pb_bytes(1, secrets.token_bytes(32))))
            hs.read_message2(self.ws.recv(timeout=30))
            self.ws.send(hs.message3())
            self.tx, self.rx = hs.split()
        except BaseException:
            self.ws.close()
            raise
        self.next_id = 1
        self.streams = {}
        self.chunks = {}

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass

    def _send_frame(self, frame):
        request = pb_bytes(2, frame)  # ServiceRequest{service=DAEMON, payload}
        cid = secrets.randbits(63)
        parts = [request[i:i + self.CHUNK] for i in range(0, len(request), self.CHUNK)] or [b""]
        for index, part in enumerate(parts):
            frame = pb_int(1, cid) + pb_int(2, index) + pb_int(3, len(parts)) + pb_bytes(4, part)
            self.ws.send(self.tx.encrypt(b"", frame))

    def request(self, verb, path, body=None):
        """Start a request; returns its stream id (read with pump/lines)."""
        sid = self.next_id
        self.next_id += 1
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
        headers = [("x-app-id", "hatch-web"), ("x-request-id", str(uuid.uuid4()))]
        if body is not None:
            headers.insert(0, ("Content-Type", "application/json"))
        req = pb_bytes(1, verb) + pb_bytes(2, path) + b"".join(
            pb_bytes(3, pb_bytes(1, k) + pb_bytes(2, v)) for k, v in headers)
        req += pb_bytes(4, data) + pb_int(5, 1)
        self.streams[sid] = Stream()
        self._send_frame(pb_int(1, sid) + pb_bytes(2, req))
        return sid

    def reset(self, sid, reason="client aborted request"):
        self.streams.pop(sid, None)
        self._send_frame(pb_int(1, sid) + pb_bytes(5, pb_int(1, 1) + pb_bytes(2, reason)))

    def pump(self, timeout=None):
        """Receive and dispatch one frame (TimeoutError if none comes)."""
        raw = self.ws.recv(timeout=timeout)
        if isinstance(raw, str):
            return
        frame = pb_parse(self.rx.decrypt(b"", raw))
        cid, index = pb_get(frame, 1, 0), pb_get(frame, 2, 0)
        total, payload = pb_get(frame, 3, 1), pb_get(frame, 4, b"")
        if total > 1:
            parts = self.chunks.setdefault(cid, {})
            parts[index] = payload
            if len(parts) < total:
                return
            payload = b"".join(parts[i] for i in range(total))
            del self.chunks[cid]
        message = pb_parse(pb_get(pb_parse(payload), 1, b""))
        stream = self.streams.get(pb_get(message, 1, 0))
        if stream is None:
            return
        if 3 in message:  # headers (+ first data)
            m = pb_parse(message[3][0])
            stream.status = pb_get(m, 1, 0)
            for h in m.get(2, []):
                hm = pb_parse(h)
                stream.headers[pb_get(hm, 1, b"").decode().lower()] = pb_get(hm, 2, b"").decode()
            if "zstd" in stream.headers.get("content-encoding", ""):
                from compression import zstd  # Python 3.14+
                stream.zstd = zstd.ZstdDecompressor()
            self._data(stream, pb_get(m, 3, b""), pb_get(m, 4, 0))
        elif 4 in message:  # data
            m = pb_parse(message[4][0])
            self._data(stream, pb_get(m, 1, b""), pb_get(m, 2, 0))
        elif 5 in message:  # reset
            m = pb_parse(message[5][0])
            stream.reset = (pb_get(m, 1, 0), pb_get(m, 2, b"").decode())
            stream.done = True

    @staticmethod
    def _data(stream, data, end):
        if data:
            stream.buf += stream.zstd.decompress(data) if stream.zstd else data
        if end:
            stream.done = True

    def call(self, verb, path, body=None, timeout=60):
        """A request with a JSON response; returns its `result`."""
        sid = self.request(verb, path, body)
        stream = self.streams[sid]
        deadline = time.monotonic() + timeout
        while not stream.done:
            left = deadline - time.monotonic()
            if left <= 0:
                self.reset(sid)
                raise ApiError(504, f"{path}: no response from Muse")
            self.pump(timeout=left)
        del self.streams[sid]
        return result(path, stream)

    def lines(self, sid):
        """NDJSON events received so far on a streaming request."""
        stream = self.streams[sid]
        while b"\n" in stream.buf:
            line, stream.buf = stream.buf.split(b"\n", 1)
            if line.strip():
                yield json.loads(line)


def result(path, stream):
    if stream.reset:
        raise ApiError(502, f"{path}: stream reset {stream.reset}")
    try:
        data = json.loads(stream.buf or b"null")
    except ValueError:
        data = stream.buf.decode("utf-8", "replace")
    if (stream.status or 0) >= 400:
        detail = data
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            detail = data["error"].get("message") or data["error"]
        raise ApiError(stream.status, f"{path}: {str(detail)[:300]}")
    return data.get("result", data) if isinstance(data, dict) else data


def connection_error(e):
    """Whether `e` means the gateway connection is gone (reconnecting may help)."""
    return isinstance(e, (OSError, EOFError)) or type(e).__module__.startswith("websockets")


def connect():
    """Open a gateway connection, refreshing the tokens once if refused.
    Returns (gateway, node id)."""
    state = load_state()
    init = gateway_init(state)
    try:
        return Gateway(init), node_id(state)
    except Exception as e:
        if not connection_error(e) and not isinstance(e, ValueError):
            raise
    try:
        return Gateway(gateway_init(state, force=True)), node_id(state)
    except Exception as e:
        if connection_error(e) or isinstance(e, ValueError):
            raise ApiError(502, f"cannot connect to the Muse gateway: {e}") from e
        raise
