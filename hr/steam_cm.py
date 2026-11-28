"""A small client for Steam's own protocol (the one the Steam client, SteamCMD and SteamDB use),
logged in anonymously: no account, no key. It asks for "product info" (PICS) for hundreds of apps
per request, which has what the web APIs don't: the size of each game's files, Steam Deck
compatibility, controller support.

Only what that needs is here: a WebSocket connection to a Steam connection manager (TLS, so
Steam's own channel encryption isn't needed), the protobuf wire format, the anonymous logon,
access tokens and product info, and Valve's text KeyValues format the answers come in.
Python's standard library only."""
from __future__ import annotations

import base64
import gzip
import json
import os
import random
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import urllib.request

from .logs import log

# --------------------------------------------------------------------------- message types
EMSG_MULTI = 1
EMSG_HEARTBEAT = 703
EMSG_LOGON_RESPONSE = 751
EMSG_LOGGED_OFF = 757
EMSG_LOGON = 5514
EMSG_PICS_PRODUCT_INFO_REQUEST = 8903
EMSG_PICS_PRODUCT_INFO_RESPONSE = 8904
EMSG_PICS_ACCESS_TOKEN_REQUEST = 8905
EMSG_PICS_ACCESS_TOKEN_RESPONSE = 8906
EMSG_CLIENT_HELLO = 9805
PROTO_FLAG = 0x80000000
PROTOCOL_VERSION = 65580
ANON_STEAMID = (1 << 56) | (10 << 52)            # public universe, "anonymous user" account type
DIRECTORY = "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/?cellid=0&cmtype=websockets"
BATCH = 200                                      # apps per product-info request


# --------------------------------------------------------------------------- protobuf (wire format only)
def _varint(n: int) -> bytes:
    n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb_encode(fields: list[tuple]) -> bytes:
    """fields: (number, kind, value); kind "v" varint, "f64" fixed64, "s" bytes/str/nested message."""
    out = bytearray()
    for num, kind, val in fields:
        if val is None:
            continue
        if kind == "v":
            out += _varint(num << 3 | 0) + _varint(int(val))
        elif kind == "f64":
            out += _varint(num << 3 | 1) + struct.pack("<Q", val & ((1 << 64) - 1))
        else:
            data = val.encode() if isinstance(val, str) else bytes(val)
            out += _varint(num << 3 | 2) + _varint(len(data)) + data
    return bytes(out)


def pb_decode(data: bytes) -> dict[int, list]:
    """{field number: [values]}: ints for varint/fixed, bytes for length-delimited (decode nested yourself)."""
    out: dict[int, list] = {}
    i, n = 0, len(data)
    while i < n:
        key, i = _read_varint(data, i)
        num, wt = key >> 3, key & 7
        if wt == 0:
            val, i = _read_varint(data, i)
        elif wt == 1:
            val, i = struct.unpack_from("<Q", data, i)[0], i + 8
        elif wt == 2:
            ln, i = _read_varint(data, i)
            val, i = data[i:i + ln], i + ln
        elif wt == 5:
            val, i = struct.unpack_from("<I", data, i)[0], i + 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wt}")
        out.setdefault(num, []).append(val)
    return out


def _read_varint(data: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        b = data[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def _one(msg: dict, num: int, default=None):
    v = msg.get(num)
    return v[0] if v else default


# --------------------------------------------------------------------------- KeyValues (text VDF)
def parse_vdf(text: str) -> dict:
    """Valve's text KeyValues: "key" "value" and "key" { ... }; later duplicate keys win."""
    tokens = _vdf_tokens(text)
    root: dict = {}
    stack = [root]
    key = None
    for tok, quoted in tokens:
        if not quoted and tok == "{":
            child: dict = {}
            stack[-1][key if key is not None else ""] = child
            stack.append(child)
            key = None
        elif not quoted and tok == "}":
            if len(stack) > 1:
                stack.pop()
            key = None
        elif key is None:
            key = tok
        else:
            stack[-1][key] = tok
            key = None
    return root


def _vdf_tokens(text: str):
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n\x00":
            i += 1
        elif c == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
        elif c in "{}":
            yield c, False
            i += 1
        elif c == '"':
            j, out = i + 1, []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    out.append({"n": "\n", "t": "\t", "\\": "\\", '"': '"'}.get(text[j + 1], text[j + 1]))
                    j += 2
                else:
                    out.append(text[j])
                    j += 1
            yield "".join(out), True
            i = j + 1
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n"{}':
                j += 1
            yield text[i:j], True
            i = j


# --------------------------------------------------------------------------- WebSocket (TLS, binary frames)
class _WebSocket:
    def __init__(self, host: str, timeout: float = 15):
        hostname, _, port = host.partition(":")
        ctx = ssl.create_default_context()
        raw = socket.create_connection((hostname, int(port or 443)), timeout=timeout)
        self.sock = ctx.wrap_socket(raw, server_hostname=hostname)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /cmsocket/ HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("Steam closed the connection during the handshake")
            head += chunk
            if len(head) > 65536:
                raise OSError("Steam's handshake reply is too long")
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise OSError("Steam refused the connection: " + head.split(b"\r\n", 1)[0].decode(errors="replace"))
        self.buf = head.split(b"\r\n\r\n", 1)[1]
        self.lock = threading.Lock()

    def send(self, data: bytes):
        mask = os.urandom(4)
        n = len(data)
        hdr = bytes([0x82]) + (bytes([0x80 | n]) if n < 126 else
                               bytes([0x80 | 126]) + n.to_bytes(2, "big") if n < 65536 else
                               bytes([0x80 | 127]) + n.to_bytes(8, "big"))
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        with self.lock:
            self.sock.sendall(hdr + mask + masked)

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(262144)
            if not chunk:
                raise OSError("Steam closed the connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self) -> bytes:
        parts = []
        while True:
            b0, b1 = self._read(2)
            n = b1 & 0x7F
            if n == 126:
                n = int.from_bytes(self._read(2), "big")
            elif n == 127:
                n = int.from_bytes(self._read(8), "big")
            if n > 64 * 1024 * 1024:
                raise OSError("Steam sent an oversized message")
            payload = self._read(n)
            op = b0 & 0x0F
            if op == 0x8:
                raise OSError("Steam closed the connection")
            if op == 0x9:                                       # ping: answer it
                self._pong(payload)
                continue
            if op == 0xA:
                continue
            parts.append(payload)
            if b0 & 0x80:
                return b"".join(parts)

    def _pong(self, payload: bytes):
        mask = os.urandom(4)
        with self.lock:
            self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask + bytes(b ^ mask[i & 3] for i, b in enumerate(payload)))

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- the client
class SteamCM:
    """One anonymous session. Use: with SteamCM() as cm: cm.product_info([appids])."""

    def __init__(self, timeout: float = 20, servers: list[str] | None = None):
        self.timeout = timeout
        self.servers = servers
        self.ws: _WebSocket | None = None
        self.session = 0
        self.steamid = ANON_STEAMID
        self.job = 0
        self.pending: list[tuple[int, dict, bytes]] = []    # messages read while waiting for another

    # -- connection
    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    def connect(self):
        servers = self.servers or _cm_servers()
        last = None
        for host in servers[:4]:
            try:
                self.ws = _WebSocket(host, self.timeout)
                self._logon()
                return
            except (OSError, ValueError, TimeoutError) as e:
                last = e
                if self.ws:
                    self.ws.close()
                self.ws = None
        raise OSError(f"couldn't log on to Steam ({last})")

    def close(self):
        if self.ws:
            self.ws.close()
            self.ws = None

    def _send(self, emsg: int, body: bytes, job: int | None = None):
        header = pb_encode([(1, "f64", self.steamid), (2, "v", self.session),
                            (10, "f64", job if job is not None else (1 << 64) - 1)])
        self.ws.send(struct.pack("<II", emsg | PROTO_FLAG, len(header)) + header + body)

    def _messages(self, raw: bytes):
        """Unpacks one frame into (emsg, header, body) messages (a Multi holds several, maybe gzipped)."""
        emsg, hlen = struct.unpack_from("<II", raw)
        if not emsg & PROTO_FLAG:
            return
        emsg &= ~PROTO_FLAG
        header = pb_decode(raw[8:8 + hlen])
        body = raw[8 + hlen:]
        if emsg != EMSG_MULTI:
            yield emsg, header, body
            return
        m = pb_decode(body)
        payload = _one(m, 2, b"")
        if _one(m, 1, 0):
            payload = gzip.decompress(payload)
        i = 0
        while i + 4 <= len(payload):
            n = struct.unpack_from("<I", payload, i)[0]
            yield from self._messages(payload[i + 4:i + 4 + n])
            i += 4 + n

    def _wait(self, want: int, job: int | None = None, deadline: float | None = None) -> tuple[dict, bytes]:
        deadline = deadline or time.monotonic() + self.timeout
        while True:
            for k, (emsg, header, body) in enumerate(self.pending):
                if emsg == want and (job is None or _one(header, 11) == job):
                    del self.pending[k]
                    return header, body
            if time.monotonic() > deadline:
                raise TimeoutError(f"no answer from Steam (message {want})")
            self.ws.sock.settimeout(max(0.5, deadline - time.monotonic()))
            for emsg, header, body in self._messages(self.ws.recv()):
                if emsg == EMSG_LOGGED_OFF:
                    raise OSError("Steam logged the session off")
                if emsg == EMSG_LOGON_RESPONSE or emsg in (EMSG_PICS_PRODUCT_INFO_RESPONSE, EMSG_PICS_ACCESS_TOKEN_RESPONSE):
                    self.pending.append((emsg, header, body))

    def _logon(self):
        self._send(EMSG_CLIENT_HELLO, pb_encode([(1, "v", PROTOCOL_VERSION)]))
        self._send(EMSG_LOGON, pb_encode([(1, "v", PROTOCOL_VERSION), (3, "v", 0), (6, "s", "english"),
                                          (7, "v", 16)]))       # client_os_type 16: Linux
        header, body = self._wait(EMSG_LOGON_RESPONSE)
        eresult = _one(pb_decode(body), 1, 2)
        if eresult != 1:
            raise OSError(f"Steam refused the anonymous logon (result {eresult})")
        self.session = _one(header, 2, 0)
        self.steamid = _one(header, 1, self.steamid)

    def _job(self) -> int:
        self.job += 1
        return self.job

    # -- product info
    def access_tokens(self, appids: list[int]) -> dict[int, int]:
        job = self._job()
        self._send(EMSG_PICS_ACCESS_TOKEN_REQUEST, pb_encode([(2, "v", a) for a in appids]), job)
        _, body = self._wait(EMSG_PICS_ACCESS_TOKEN_RESPONSE, job)
        tokens = {}
        for t in pb_decode(body).get(3, []):
            m = pb_decode(t)
            if _one(m, 2):
                tokens[_one(m, 1)] = _one(m, 2)
        return tokens

    def product_info(self, appids: list[int]) -> dict[int, dict]:
        """appid -> its appinfo KeyValues ("common", "depots", ...). Unknown apps are left out."""
        out: dict[int, dict] = {}
        for i in range(0, len(appids), BATCH):
            chunk = appids[i:i + BATCH]
            tokens = self.access_tokens(chunk)
            job = self._job()
            apps = [pb_encode([(1, "v", a), (2, "v", tokens.get(a, 0))]) for a in chunk]
            self._send(EMSG_PICS_PRODUCT_INFO_REQUEST, pb_encode([(2, "s", a) for a in apps] + [(3, "v", 0)]), job)
            deadline = time.monotonic() + max(self.timeout, 60)
            while True:
                _, body = self._wait(EMSG_PICS_PRODUCT_INFO_RESPONSE, job, deadline)
                m = pb_decode(body)
                http_host = _one(m, 8, b"").decode()
                for a in m.get(1, []):
                    app = pb_decode(a)
                    appid = _one(app, 1)
                    buf = _one(app, 5)
                    if not buf and http_host and _one(app, 4):        # large ones come over HTTP
                        buf = _fetch_http(http_host, appid, _one(app, 4))
                    kv = _appinfo(buf)
                    if appid and kv:
                        out[appid] = kv
                if not _one(m, 6, 0):                                 # response_pending
                    break
        return out


def _appinfo(buf: bytes | None) -> dict | None:
    if not buf:
        return None
    try:
        kv = parse_vdf(buf.rstrip(b"\x00").decode("utf-8", "replace"))
    except Exception:                                   # a damaged answer just means no data for that app
        return None
    return kv.get("appinfo") if isinstance(kv.get("appinfo"), dict) else None


def _fetch_http(host: str, appid: int, sha: bytes) -> bytes | None:
    url = f"https://{host}/appinfo/{appid}/sha/{sha.hex()}.txt.gz"
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = r.read(32 * 1024 * 1024)
        return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data
    except (OSError, ValueError):
        return None


def _cm_servers() -> list[str]:
    with urllib.request.urlopen(DIRECTORY, timeout=15) as r:
        data = json.load(r)
    servers = [s["endpoint"] for s in data.get("response", {}).get("serverlist", [])
               if isinstance(s, dict) and s.get("type") == "websockets" and s.get("endpoint")]
    if not servers:
        raise OSError("Steam's server list is empty")
    head = servers[:8]
    random.shuffle(head)                                # spread the load like Steam's own clients do
    return head + servers[8:]


# --------------------------------------------------------------------------- what we read from it
def install_size(appinfo: dict) -> dict | None:
    """The game's own Windows files in English (no DLC, other languages or shared redistributables):
    {"disk": bytes, "download": bytes}, or None if Steam doesn't say."""
    depots = appinfo.get("depots")
    if not isinstance(depots, dict):
        return None
    chosen = []
    for did, d in depots.items():
        if not did.isdigit() or not isinstance(d, dict):
            continue
        conf = d.get("config") if isinstance(d.get("config"), dict) else {}
        oslist = conf.get("oslist", "")
        lang = conf.get("language", "")
        if oslist and "windows" not in oslist.split(","):
            continue
        if lang and lang != "english":
            continue
        if d.get("dlcappid") or d.get("sharedinstall") == "1" or d.get("depotfromapp") or conf.get("lowviolence") == "1":
            continue
        man = d.get("manifests") if isinstance(d.get("manifests"), dict) else {}
        pub = man.get("public")
        if isinstance(pub, dict):
            disk, dl = _int(pub.get("size")), _int(pub.get("download"))
        elif pub:                                       # older format: the size is on the depot
            disk, dl = _int(d.get("maxsize")), None
        else:
            continue
        if disk and not any(c[1] == disk for c in chosen):    # the same files for another edition: once
            chosen.append((conf.get("osarch", ""), disk, dl or 0))
    if any(arch == "64" for arch, _, _ in chosen):      # 32- and 64-bit builds side by side: count the 64-bit one
        chosen = [c for c in chosen if c[0] != "32"]
    if not chosen:
        return None
    return {"disk": sum(c[1] for c in chosen), "download": sum(c[2] for c in chosen) or None}


def _int(v) -> int | None:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def fetch(appids: list[int], timeout: float = 20) -> dict[int, dict]:
    """appid -> appinfo for many apps, in one anonymous session."""
    if not appids:
        return {}
    with SteamCM(timeout=timeout) as cm:
        info = cm.product_info(sorted(set(appids)))
    log(f"Steam product info: {len(info)} of {len(set(appids))} apps")
    return info


if __name__ == "__main__":       # python3 -m hr.steam_cm 870780 1145360
    import sys
    res = fetch([int(a) for a in sys.argv[1:]])
    for appid, kv in res.items():
        common = kv.get("common", {})
        print(appid, common.get("name"), install_size(kv), "deck:", (common.get("steam_deck_compatibility") or {}).get("category"),
              "controller:", common.get("controller_support"))
