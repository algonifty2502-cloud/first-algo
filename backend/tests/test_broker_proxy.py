"""Per-user static-IP proxy for Angel One SmartAPI requests."""
from __future__ import annotations

import base64
import select
import json
import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.broker import proxy as broker_proxy
from app.broker.angel_one import AngelOneAdapter
from app.broker.crypto import decrypt_broker_session, encrypt_broker_session

PROXY_USER = "algo"
PROXY_PASS = "s3cret:pass@word"


# ---------------------------------------------------------------- local servers


class FakeSmartApi(BaseHTTPRequestHandler):
    """Plays Angel One: records each request (path, header, client port) and answers like SmartAPI."""

    protocol_version = "HTTP/1.1"  # keep-alive, like the real API
    seen: list[dict] = []

    def _record(self) -> None:
        FakeSmartApi.seen.append({
            "path": self.path,
            "public_ip": self.headers.get("X-ClientPublicIP"),
            "client_port": self.client_address[1],
        })

    def _reply(self, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self._record()
        if self.path.endswith("loginByPassword"):
            self._reply({"status": True, "data": {"jwtToken": "jwt-1", "refreshToken": "ref-1", "feedToken": "feed-1"}})
        else:
            self._reply({"status": True, "data": {"orderid": "ORD123"}})

    def do_GET(self):  # noqa: N802
        self._record()
        self._reply({"status": True, "data": {"availablecash": "1000.00"}})

    def log_message(self, *args):  # silence
        pass


class FakeApiServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True


class FakeProxy(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """CONNECT proxy with Basic auth, like tinyproxy on the VPS."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self):
        self.tunnels: list[str] = []
        self.upstream_ports: set[int] = set()
        self.rejected = 0
        super().__init__(("127.0.0.1", 0), FakeProxyHandler)


class FakeProxyHandler(socketserver.StreamRequestHandler):
    def handle(self):
        request_line = self.rfile.readline().decode().strip()
        headers = {}
        while True:
            line = self.rfile.readline().decode()
            if line in ("\r\n", "\n", ""):
                break
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
        expected = "Basic " + base64.b64encode(f"{PROXY_USER}:{PROXY_PASS}".encode()).decode()
        if headers.get("proxy-authorization") != expected:
            self.server.rejected += 1
            self.wfile.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
            return
        method, target, _ = request_line.split(" ", 2)
        assert method == "CONNECT"
        host, port = target.rsplit(":", 1)
        upstream = socket.create_connection((host, int(port)))
        self.server.tunnels.append(target)
        self.server.upstream_ports.add(upstream.getsockname()[1])
        self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        self.wfile.flush()
        client = self.connection
        while True:
            ready, _, _ = select.select([client, upstream], [], [], 5)
            if not ready:
                break
            for sock in ready:
                data = sock.recv(65536)
                if not data:
                    upstream.close()
                    return
                (upstream if sock is client else client).sendall(data)
        upstream.close()


@pytest.fixture()
def servers(monkeypatch):
    FakeSmartApi.seen = []
    api = FakeApiServer(("127.0.0.1", 0), FakeSmartApi)
    proxy = FakeProxy()
    for srv in (api, proxy):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(broker_proxy, "ALLOW_PRIVATE_PROXY", True)
    monkeypatch.setattr(AngelOneAdapter, "BASE_URL", f"http://127.0.0.1:{api.server_address[1]}")
    try:
        yield api, proxy
    finally:
        api.shutdown()
        proxy.shutdown()
        api.server_close()
        proxy.server_close()


def _proxy_cfg(proxy: FakeProxy, password: str = PROXY_PASS) -> dict:
    return broker_proxy.normalize_proxy("127.0.0.1", proxy.server_address[1], PROXY_USER, password)


def _creds(**extra) -> dict:
    return {"api_key": "key", "client_code": "AB1234", "password": "1234", "totp": "123456", **extra}


def _no_feed(monkeypatch):
    import app.market_data.routes as md_routes

    monkeypatch.setattr(md_routes, "start_angel_one_feed_from_broker", lambda **kw: {"started": False}, raising=False)


# ---------------------------------------------------------------- validation


def test_normalize_proxy_rules():
    assert broker_proxy.normalize_proxy("", "", "", "") is None
    cfg = broker_proxy.normalize_proxy(" 139.59.10.20 ", "8888", "u", "p")
    assert cfg == {"host": "139.59.10.20", "port": 8888, "username": "u", "password": "p"}
    for bad in (
        ("139.59.10.20", "", "", ""),            # port missing
        ("", "8888", "", ""),                    # host missing
        ("139.59.10.20", "abc", "", ""),         # port not a number
        ("139.59.10.20", "70000", "", ""),       # port out of range
        ("http://139.59.10.20", "8888", "", ""),  # scheme not allowed
        ("139.59.10.20", "8888", "u", ""),       # half credentials
        ("127.0.0.1", "8888", "", ""),           # private / loopback
        ("10.0.0.5", "8888", "", ""),
        ("192.168.1.5", "8888", "", ""),
    ):
        with pytest.raises(broker_proxy.ProxyConfigError):
            broker_proxy.normalize_proxy(*bad)


def test_proxy_url_escapes_credentials():
    url = broker_proxy.proxy_url({"host": "1.2.3.4", "port": 8888, "username": "a b", "password": "p@ss:/x"})
    assert url == "http://a%20b:p%40ss%3A%2Fx@1.2.3.4:8888"


# ---------------------------------------------------------------- routing


def test_without_proxy_requests_go_direct(servers, monkeypatch):
    from app.core.config import get_settings as _gs

    monkeypatch.setattr(_gs(), "angel_one_static_ip", "203.0.113.7")
    _no_feed(monkeypatch)
    _api, proxy = servers
    adapter = AngelOneAdapter(sandbox=False)
    assert adapter.authenticate(_creds()).success
    adapter.fetch_rms()
    assert proxy.tunnels == []  # unchanged behaviour: nothing touches the proxy
    from app.core.config import get_settings

    assert {s["public_ip"] for s in FakeSmartApi.seen} == {"203.0.113.7"}  # the configured IP


def test_with_proxy_every_smartapi_request_goes_through_it(servers, monkeypatch):
    _no_feed(monkeypatch)
    _api, proxy = servers
    adapter = AngelOneAdapter(sandbox=False)
    result = adapter.authenticate(_creds(proxy=_proxy_cfg(proxy)))
    assert result.success, result.message
    adapter.fetch_rms()
    adapter._smartapi_request("/rest/secure/angelbroking/order/v1/placeOrder", payload={"x": 1}, method="POST")
    adapter._refresh_token = "ref-1"
    assert adapter._refresh_jwt_token() is True  # token refresh also goes through the proxy
    paths = [s["path"] for s in FakeSmartApi.seen]
    for name in ("/loginByPassword", "/getRMS", "/placeOrder", "/generateTokens"):
        assert any(p.endswith(name) for p in paths), name
    # Every request Angel One received came out of a proxy tunnel: nothing bypassed it.
    assert {s["client_port"] for s in FakeSmartApi.seen} <= proxy.upstream_ports
    assert adapter.get_status().outbound_proxy == f"127.0.0.1:{proxy.server_address[1]}"
    # The proxy IP is what we tell Angel One as the client public IP.
    assert {s["public_ip"] for s in FakeSmartApi.seen} == {"127.0.0.1"}


def test_wrong_proxy_password_fails_closed(servers, monkeypatch):
    _no_feed(monkeypatch)
    _api, proxy = servers
    adapter = AngelOneAdapter(sandbox=False)
    result = adapter.authenticate(_creds(proxy=_proxy_cfg(proxy, password="wrong")))
    assert result.success is False
    assert proxy.rejected >= 1
    assert FakeSmartApi.seen == []  # never fell back to a direct connection


def test_unreachable_proxy_never_falls_back_to_direct(servers, monkeypatch):
    _no_feed(monkeypatch)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()
    adapter = AngelOneAdapter(sandbox=False)
    cfg = broker_proxy.normalize_proxy("127.0.0.1", dead_port, "", "")
    result = adapter.authenticate(_creds(proxy=cfg))
    assert result.success is False
    assert FakeSmartApi.seen == []


def test_reconnect_without_proxy_clears_it(servers, monkeypatch):
    _no_feed(monkeypatch)
    _api, proxy = servers
    adapter = AngelOneAdapter(sandbox=False)
    assert adapter.authenticate(_creds(proxy=_proxy_cfg(proxy))).success
    assert adapter.authenticate(_creds(proxy=None)).success
    FakeSmartApi.seen.clear()
    adapter.fetch_rms()
    rms = [s for s in FakeSmartApi.seen if s["path"].endswith("/getRMS")]
    assert rms and rms[0]["client_port"] not in proxy.upstream_ports
    assert adapter.get_status().outbound_proxy is None


def test_proxy_survives_encrypted_session_restore(servers, monkeypatch):
    _no_feed(monkeypatch)
    _api, proxy = servers
    adapter = AngelOneAdapter(sandbox=False)
    assert adapter.authenticate(_creds(proxy=_proxy_cfg(proxy))).success
    blob = encrypt_broker_session(adapter.export_session_state())
    assert PROXY_PASS not in blob  # stored encrypted, never in plain text

    restored = AngelOneAdapter(sandbox=False)
    assert restored.restore_session_state(decrypt_broker_session(blob))
    FakeSmartApi.seen.clear()
    restored.fetch_rms()
    rms = [s for s in FakeSmartApi.seen if s["path"].endswith("/getRMS")]
    assert len(rms) == 1 and rms[0]["client_port"] in proxy.upstream_ports


def test_warm_requests_reuse_one_tunnel(servers):
    _api, proxy = servers
    adapter = AngelOneAdapter(sandbox=False)
    assert adapter.restore_session_state({
        "connected": True, "api_key": "k", "client_code": "AB1234", "jwt_token": "j",
        "live_authenticated": True, "proxy": _proxy_cfg(proxy),
    })
    for _ in range(5):
        assert adapter.fetch_rms()["status"] is True
    assert len(proxy.tunnels) == 1  # one CONNECT + TLS, then keep-alive


def test_stale_tunnel_resends_reads_but_never_orders(servers, monkeypatch):
    _api, proxy = servers
    adapter = AngelOneAdapter(sandbox=False)
    adapter.restore_session_state({
        "connected": True, "api_key": "k", "client_code": "AB1234", "jwt_token": "j",
        "live_authenticated": True, "proxy": _proxy_cfg(proxy),
    })
    adapter.fetch_rms()
    session = adapter._proxy_opener
    # Simulate the far side closing the idle tunnel.
    for pool in session._idle.values():
        for _, conn in pool:
            conn.sock.shutdown(socket.SHUT_RDWR)
    assert adapter.fetch_rms()["status"] is True  # read: resent on a fresh tunnel
    adapter.fetch_rms()
    for pool in session._idle.values():
        for _, conn in pool:
            conn.sock.shutdown(socket.SHUT_RDWR)
    before = sum(s["path"].endswith("/placeOrder") for s in FakeSmartApi.seen)
    with pytest.raises(OSError):
        adapter._smartapi_request("/rest/secure/angelbroking/order/v1/placeOrder", payload={"x": 1}, method="POST")
    # The order was not silently resent (the order code then checks the order book instead).
    assert sum(s["path"].endswith("/placeOrder") for s in FakeSmartApi.seen) == before


def test_old_sessions_without_proxy_restore_unchanged():
    adapter = AngelOneAdapter(sandbox=False)
    assert adapter.restore_session_state({"connected": True, "api_key": "k", "client_code": "AB1234", "jwt_token": "j"})
    assert adapter._proxy is None and adapter._proxy_opener is None


def test_check_proxy_reports_seen_ip(servers, monkeypatch):
    api, proxy = servers
    monkeypatch.setattr(broker_proxy, "IP_ECHO_URL", f"http://127.0.0.1:{api.server_address[1]}/ip")
    monkeypatch.setattr(FakeSmartApi, "do_GET", lambda self: self._reply({"ip": "127.0.0.1"}))
    res = broker_proxy.check_proxy(_proxy_cfg(proxy))
    assert res["ok"] is True and res["public_ip"] == "127.0.0.1" and res["matches_proxy_ip"] is True
    bad = broker_proxy.check_proxy(_proxy_cfg(proxy, password="nope"))
    assert bad["ok"] is False and "nope" not in bad["message"]


# ---------------------------------------------------------------- HTTP routes


def test_connect_route_validates_proxy_and_keeps_old_connect_working(monkeypatch):
    from fastapi import Depends, FastAPI, Request
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.auth import routes as auth_routes
    from app.broker import registry as broker_registry
    from app.broker import routes as broker_routes
    from app.db import Base, get_db

    monkeypatch.setattr(auth_routes.settings, "auth_jwt_secret", "proxy-test-jwt-secret-32-chars-long!!")
    monkeypatch.setattr(auth_routes.settings, "auth_cookie_secure", False)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr("app.db.SessionLocal", factory)

    def override_db(request: Request = None):
        session = factory()
        if request is not None and getattr(getattr(request, "state", None), "user_id", None):
            session.info["user_id"] = request.state.user_id
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(auth_routes.router)
    app.include_router(broker_routes.router, dependencies=[Depends(auth_routes.require_authenticated_user)])
    app.dependency_overrides[get_db] = override_db
    client = TestClient(app, base_url="http://testserver")

    # Not signed in: the proxy test is protected like every broker route.
    assert client.post("/api/v1/brokers/angel_one/proxy-test", json={}).status_code in (401, 403)

    assert client.post("/api/v1/auth/signup", json={
        "full_name": "Proxy User", "client_id": "PROXY1",
        "email": "proxy@example.com", "password": "Strong-Password-123!",
    }).status_code == 201
    login = client.post("/api/v1/auth/login", json={"client_id": "PROXY1", "password": "Strong-Password-123!"})
    user_id = login.json()["user"]["id"]
    csrf = {"X-CSRF-Token": client.cookies.get("nifty_csrf", "")}

    bad = client.post("/api/v1/brokers/ANGEL_ONE/connect", json={
        "api_key": "k", "client_code": "AO1", "proxy_host": "10.0.0.1", "proxy_port": "8888",
    }, headers=csrf)
    assert bad.status_code == 400 and "public" in bad.json()["detail"]

    assert client.post("/api/v1/brokers/angel_one/proxy-test", json={}, headers=csrf).status_code == 400

    # Old form (no proxy fields) still connects exactly as before.
    ok = client.post("/api/v1/brokers/ANGEL_ONE/connect", json={"api_key": "k", "client_code": "AO1"}, headers=csrf)
    assert ok.status_code == 200
    card = next(b for b in ok.json()["summary"]["brokers"] if b["broker"] == "ANGEL_ONE")
    assert card["connected"] is True and card["outbound_proxy"] is None

    # Sandbox connect with a public proxy IP stores it and shows it on the card.
    ok2 = client.post("/api/v1/brokers/ANGEL_ONE/connect", json={
        "api_key": "k", "client_code": "AO1", "proxy_host": "139.59.10.20", "proxy_port": "8888",
        "proxy_username": "u", "proxy_password": "p",
    }, headers=csrf)
    assert ok2.status_code == 200
    card2 = next(b for b in ok2.json()["summary"]["brokers"] if b["broker"] == "ANGEL_ONE")
    assert card2["outbound_proxy"] == "139.59.10.20:8888"
    broker_registry.clear_user_broker_registry(user_id)
