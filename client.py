"""Careful HTTP client for the hotel system: rate limited, retrying, fully logged."""
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent


def load_env():
    env = HERE / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


_lookup = socket.getaddrinfo


def _lookup_with_nat64(host, port, family=0, *a, **k):
    """On IPv6-only networks (many phone hotspots) IPv4 can die while IPv6 still works.
    Offer the standard NAT64 address of each IPv4 host first; plain IPv4 stays as fallback.
    HTTPS still checks the server's certificate, so this only changes the route."""
    found = _lookup(host, port, family, *a, **k)
    if family not in (0, socket.AF_UNSPEC) or any(f[0] == socket.AF_INET6 for f in found):
        return found
    extra = []
    for f in found:
        o = [int(x) for x in f[4][0].split(".")]
        addr = f"64:ff9b::{o[0] * 256 + o[1]:x}:{o[2] * 256 + o[3]:x}"
        extra.append((socket.AF_INET6, f[1], f[2], "", (addr, f[4][1], 0, 0)))
    return extra + found


socket.getaddrinfo = _lookup_with_nat64


class Client:
    MIN_GAP = 0.23  # seconds between requests: stays under the 5/s limit

    def __init__(self, log_path):
        load_env()
        self.base = os.environ["HOTEL_API_BASE"].rstrip("/")
        self.key = os.environ["HOTEL_API_KEY"]
        self._lock = threading.Lock()
        self._next = 0.0
        self._log = open(log_path, "a", encoding="utf-8")
        self._loglock = threading.Lock()

    def _slot(self):
        with self._lock:
            now = time.monotonic()
            at = max(now, self._next)
            self._next = at + self.MIN_GAP
        time.sleep(max(0, at - now))

    def _once(self, method, path, body):
        self._slot()
        req = urllib.request.Request(
            self.base + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        t = time.time()
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                status, raw = r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read().decode("utf-8", "replace")
        except Exception as e:  # timeouts, resets
            status, raw = 0, json.dumps({"error": repr(e)})
        try:
            data = json.loads(raw)
        except ValueError:
            status, data = (0 if status == 200 else status), {"error": raw[:200]}
        if not isinstance(data, dict):
            status, data = 0, {"error": "unexpected answer"}
        with self._loglock:
            self._log.write(json.dumps({"t": round(t, 2), "dt": round(time.time() - t, 2), "m": method,
                                        "p": path, "req": body, "s": status, "b": data}) + "\n")
            self._log.flush()
        return status, data

    def call(self, method, path, body=None, tries=4):
        """Returns (status, data, uncertain). uncertain = an earlier try failed in a way
        that may still have taken effect, so a 409 on the retry can mean 'already done'."""
        uncertain = False
        for i in range(tries):
            status, data = self._once(method, path, body)
            if status == 429 or status == 0 or status >= 500:
                uncertain = uncertain or status != 429
                time.sleep(0.3 * (i + 1))
                continue
            break
        return status, data, uncertain

    def get(self, path):
        status, data, _ = self.call("GET", path)
        return data if status == 200 else None

    def post(self, path, body):
        return self.call("POST", path, body)
