"""Per-user outbound proxy for Angel One SmartAPI requests.

Angel One accepts orders only from the static IP registered in the user's SmartAPI app.
A user who runs a small proxy on a VPS with a static IP (e.g. a DigitalOcean Droplet with a
Reserved IP) gives its address here; every SmartAPI REST request of that user then leaves
through that proxy, so Angel One sees the user's own registered IP.

Requests stay HTTPS end to end (CONNECT tunnel): the proxy relays encrypted bytes only.
A user with no proxy configured keeps the direct connection, exactly as before.

Latency: opening a tunnel costs a TCP connect to the proxy, the CONNECT exchange and a TLS
handshake. ProxySession keeps finished tunnels open for a short while and reuses them, so a
warm request costs a single round trip.
"""

from __future__ import annotations

import base64
import http.client
import io
import ipaddress
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

# Tests flip this to reach a proxy on localhost. In normal operation a proxy must be a public
# address, so a user cannot make the server probe its own private network through this feature.
ALLOW_PRIVATE_PROXY = False

IP_ECHO_URL = "https://api.ipify.org?format=json"


class ProxyConfigError(ValueError):
    """The proxy settings a user entered are not usable."""


def normalize_proxy(
    host: Any, port: Any, username: Any = "", password: Any = ""
) -> Optional[dict[str, Any]]:
    """Validate proxy fields. Returns None when no proxy is given (host and port both empty)."""
    host_s = str(host or "").strip()
    port_s = str(port or "").strip()
    user_s = str(username or "").strip()
    pass_s = str(password or "")
    if not host_s and not port_s:
        return None
    if not host_s or not port_s:
        raise ProxyConfigError("Proxy IP and Proxy Port are both required (or leave both empty).")
    if "://" in host_s or "/" in host_s or "@" in host_s or ":" in host_s or " " in host_s:
        raise ProxyConfigError("Proxy IP must be a plain IPv4 address or host name, e.g. 139.59.10.20.")
    try:
        port_i = int(port_s)
    except ValueError as exc:
        raise ProxyConfigError("Proxy Port must be a number, e.g. 8888.") from exc
    if not 1 <= port_i <= 65535:
        raise ProxyConfigError("Proxy Port must be between 1 and 65535.")
    if bool(user_s) != bool(pass_s):
        raise ProxyConfigError("Enter both Proxy Username and Proxy Password, or neither.")
    _ensure_public(host_s)
    return {"host": host_s, "port": port_i, "username": user_s, "password": pass_s}


def _ensure_public(host: str) -> None:
    if ALLOW_PRIVATE_PROXY:
        return
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise ProxyConfigError(f"Proxy host '{host}' could not be resolved.") from exc
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if not addr.is_global:
            raise ProxyConfigError("Proxy IP must be a public internet address (your VPS static IP).")


def proxy_url(cfg: dict[str, Any]) -> str:
    auth = ""
    if cfg.get("username"):
        auth = (
            urllib.parse.quote(str(cfg["username"]), safe="")
            + ":"
            + urllib.parse.quote(str(cfg.get("password") or ""), safe="")
            + "@"
        )
    return f"http://{auth}{cfg['host']}:{int(cfg['port'])}"


class _PooledResponse:
    """Response wrapper: returns its tunnel to the pool once the body has been read."""

    def __init__(self, session: "ProxySession", key: tuple, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse):
        self._session = session
        self._key = key
        self._conn = conn
        self._resp = resp
        self.status = resp.status
        self.headers = resp.headers

    def read(self, *args: Any) -> bytes:
        return self._resp.read(*args)

    def close(self) -> None:
        if self._conn is None:
            return
        conn, self._conn = self._conn, None
        if self._resp.isclosed() and not self._resp.will_close:
            self._session._release(self._key, conn)
        else:
            self._resp.close()
            conn.close()

    def __enter__(self) -> "_PooledResponse":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class ProxySession:
    """Sends requests through one user's proxy, reusing open tunnels (keep-alive).

    Errors keep urllib's meaning, which the order code relies on: urllib.error.URLError when
    the request never left (proxy down, tunnel refused, TLS failure), urllib.error.HTTPError
    for an HTTP error status, and a plain OSError / TimeoutError when the request went out but
    the reply was lost.
    """

    IDLE_SECONDS = 15.0  # well under proxy / server keep-alive limits, so a pooled tunnel is alive
    MAX_IDLE_PER_HOST = 4

    def __init__(self, cfg: dict[str, Any]) -> None:
        self._cfg = dict(cfg)
        self._tunnel_headers: dict[str, str] = {}
        if cfg.get("username"):
            token = base64.b64encode(f"{cfg['username']}:{cfg.get('password') or ''}".encode()).decode()
            self._tunnel_headers["Proxy-Authorization"] = f"Basic {token}"
        self._idle: dict[tuple, list[tuple[float, http.client.HTTPConnection]]] = {}
        self._lock = threading.Lock()

    def _new_conn(self, key: tuple, timeout: float) -> http.client.HTTPConnection:
        scheme, host, port = key
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        conn = cls(self._cfg["host"], int(self._cfg["port"]), timeout=timeout)
        conn.set_tunnel(host, port, headers=self._tunnel_headers)
        return conn

    def _acquire(self, key: tuple) -> Optional[http.client.HTTPConnection]:
        now = time.monotonic()
        with self._lock:
            pool = self._idle.get(key) or []
            while pool:
                since, conn = pool.pop()
                if now - since <= self.IDLE_SECONDS and conn.sock is not None:
                    return conn
                conn.close()
        return None

    def _release(self, key: tuple, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            pool = self._idle.setdefault(key, [])
            if len(pool) < self.MAX_IDLE_PER_HOST:
                pool.append((time.monotonic(), conn))
                return
        conn.close()

    def close(self) -> None:
        with self._lock:
            pools, self._idle = self._idle, {}
        for pool in pools.values():
            for _, conn in pool:
                conn.close()

    def open(self, req: urllib.request.Request, timeout: float = 10.0) -> _PooledResponse:
        parts = urllib.parse.urlsplit(req.full_url)
        scheme = parts.scheme or "https"
        key = (scheme, parts.hostname, parts.port or (443 if scheme == "https" else 80))
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        method = req.get_method()
        headers = dict(req.header_items())
        # A reused tunnel can have been closed by the far side while idle. That shows up as a
        # failed send or an empty reply; the request is then sent again on a fresh tunnel, except
        # for order calls (place / modify / cancel), where a resend could duplicate an order.
        resend_ok = method == "GET" or "/order/" not in path

        conn = self._acquire(key)
        if conn is not None:
            try:
                conn.sock.settimeout(timeout)
                conn.request(method, path, body=req.data, headers=headers)
                resp = conn.getresponse()
                return self._finish(req, key, conn, resp)
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError, http.client.BadStatusLine) as exc:
                conn.close()
                if not resend_ok:
                    raise ConnectionResetError(f"proxy tunnel closed before Angel One replied: {exc}") from exc
            except urllib.error.HTTPError:
                raise
            except Exception:
                conn.close()
                raise

        conn = self._new_conn(key, timeout)
        try:
            conn.request(method, path, body=req.data, headers=headers)
        except OSError as exc:  # connect, CONNECT tunnel or TLS failed: nothing was sent
            conn.close()
            raise urllib.error.URLError(exc) from exc
        try:
            resp = conn.getresponse()
        except Exception:
            conn.close()
            raise
        return self._finish(req, key, conn, resp)

    def _finish(self, req: urllib.request.Request, key: tuple, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse) -> _PooledResponse:
        wrapped = _PooledResponse(self, key, conn, resp)
        if resp.status >= 400:
            body = resp.read()
            wrapped.close()
            raise urllib.error.HTTPError(req.full_url, resp.status, resp.reason, resp.headers, io.BytesIO(body))
        return wrapped


def build_opener(cfg: dict[str, Any]) -> ProxySession:
    return ProxySession(cfg)


def public_ip_header(cfg: Optional[dict[str, Any]]) -> Optional[str]:
    """The proxy's IP, sent to Angel One as X-ClientPublicIP when it is an IP literal."""
    if not cfg:
        return None
    try:
        return str(ipaddress.ip_address(str(cfg.get("host"))))
    except ValueError:
        return None


_DETECTED_IP: Optional[str] = None
_DETECTED_LOCK = threading.Lock()


def detected_public_ip(timeout: float = 3.0) -> str:
    """This server's own public IPv4 (asked once, then cached); the machine's local address if the
    lookup fails. Used for Angel One's X-ClientPublicIP header when no proxy / IP is configured."""
    global _DETECTED_IP
    with _DETECTED_LOCK:
        if _DETECTED_IP:
            return _DETECTED_IP
    ip = ""
    try:
        with urllib.request.urlopen(urllib.request.Request(IP_ECHO_URL), timeout=timeout) as resp:
            ip = str(json.loads(resp.read().decode()).get("ip") or "")
            ipaddress.ip_address(ip)
    except Exception:
        ip = ""
    if not ip:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = "127.0.0.1"
        return ip  # not cached: try the real lookup again next time
    with _DETECTED_LOCK:
        _DETECTED_IP = ip
    return ip


def describe(cfg: Optional[dict[str, Any]]) -> Optional[str]:
    """Display form without the password."""
    if not cfg:
        return None
    return f"{cfg['host']}:{cfg['port']}"


def check_proxy(cfg: dict[str, Any], timeout: float = 8.0) -> dict[str, Any]:
    """Send one request through the proxy and report the IP the internet sees, with timing."""
    session = ProxySession(cfg)
    started = time.perf_counter()
    try:
        with session.open(urllib.request.Request(IP_ECHO_URL, headers={"Accept": "application/json"}), timeout=timeout) as resp:
            body = json.loads(resp.read().decode())
    except Exception as exc:
        reason = getattr(exc, "reason", None) or exc
        return {
            "ok": False,
            "proxy": describe(cfg),
            "message": f"Proxy not reachable or rejected the request: {reason}",
        }
    finally:
        session.close()
    elapsed_ms = round((time.perf_counter() - started) * 1000)
    seen_ip = str(body.get("ip") or "")
    expected = public_ip_header(cfg)
    matches = bool(expected) and seen_ip == expected
    message = f"Proxy working. Angel One will see IP {seen_ip} ({elapsed_ms} ms)."
    if expected and not matches:
        message += f" Note: this differs from the proxy IP {expected}; register {seen_ip} in SmartAPI."
    return {
        "ok": True,
        "proxy": describe(cfg),
        "public_ip": seen_ip,
        "matches_proxy_ip": matches,
        "latency_ms": elapsed_ms,
        "message": message,
    }
