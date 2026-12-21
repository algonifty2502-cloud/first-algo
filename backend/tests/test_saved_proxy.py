"""Static IP Proxy saved apart from the broker session: saved once, used on every connect,
kept on Disconnect, never sent back to the page with its password."""
from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import routes as auth_routes
from app.broker import proxy_store
from app.broker import registry as broker_registry
from app.broker import routes as broker_routes
from app.db import Base, get_db


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setattr(auth_routes.settings, "auth_jwt_secret", "saved-proxy-jwt-secret-32-chars-long!")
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
    assert client.post("/api/v1/auth/signup", json={
        "full_name": "Saved Proxy", "client_id": "SPX1",
        "email": "spx@example.com", "password": "Strong-Password-123!",
    }).status_code == 201
    login = client.post("/api/v1/auth/login", json={"client_id": "SPX1", "password": "Strong-Password-123!"})
    user_id = login.json()["user"]["id"]
    csrf = {"X-CSRF-Token": client.cookies.get("nifty_csrf", "")}
    try:
        yield client, csrf, user_id, factory
    finally:
        broker_registry.clear_user_broker_registry(user_id)


PROXY = {"proxy_host": "139.59.10.20", "proxy_port": "8888", "proxy_username": "algouser", "proxy_password": "s3cret"}


def _card(resp):
    return next(b for b in resp.json()["summary"]["brokers"] if b["broker"] == "ANGEL_ONE")


def test_saved_proxy_is_used_on_connect_and_kept_on_disconnect(env):
    client, csrf, _user_id, _factory = env
    assert client.get("/api/v1/brokers/proxy").json()["configured"] is False

    saved = client.put("/api/v1/brokers/proxy", json=PROXY, headers=csrf)
    assert saved.status_code == 200
    view = client.get("/api/v1/brokers/proxy").json()
    assert view == {"configured": True, "host": "139.59.10.20", "port": 8888, "username": "algouser", "has_password": True}
    assert "s3cret" not in saved.text and "s3cret" not in client.get("/api/v1/brokers/proxy").text

    # Connect form without any proxy fields: the saved proxy is used.
    first = client.post("/api/v1/brokers/ANGEL_ONE/connect", json={"api_key": "k", "client_code": "AO1"}, headers=csrf)
    assert first.status_code == 200 and _card(first)["outbound_proxy"] == "139.59.10.20:8888"

    assert client.post("/api/v1/brokers/ANGEL_ONE/disconnect", headers=csrf).status_code == 200
    assert client.get("/api/v1/brokers/proxy").json()["configured"] is True

    again = client.post("/api/v1/brokers/ANGEL_ONE/connect", json={"api_key": "k", "client_code": "AO1"}, headers=csrf)
    assert _card(again)["outbound_proxy"] == "139.59.10.20:8888"


def test_edit_with_empty_password_keeps_the_saved_password(env):
    client, csrf, user_id, factory = env
    client.put("/api/v1/brokers/proxy", json=PROXY, headers=csrf)
    edited = client.put("/api/v1/brokers/proxy", json={**PROXY, "proxy_port": "8899", "proxy_password": ""}, headers=csrf)
    assert edited.status_code == 200 and edited.json()["port"] == 8899
    with factory() as db:
        cfg = proxy_store.load_proxy(db, user_id)
    assert cfg["password"] == "s3cret" and cfg["port"] == 8899


def test_saving_applies_to_a_connected_session_and_remove_goes_direct(env):
    client, csrf, _user_id, _factory = env
    client.post("/api/v1/brokers/ANGEL_ONE/connect", json={"api_key": "k", "client_code": "AO1"}, headers=csrf)
    client.put("/api/v1/brokers/proxy", json=PROXY, headers=csrf)
    summary = client.get("/api/v1/brokers/summary").json()
    card = next(b for b in summary["brokers"] if b["broker"] == "ANGEL_ONE")
    assert card["outbound_proxy"] == "139.59.10.20:8888"

    assert client.delete("/api/v1/brokers/proxy", headers=csrf).json()["configured"] is False
    summary = client.get("/api/v1/brokers/summary").json()
    card = next(b for b in summary["brokers"] if b["broker"] == "ANGEL_ONE")
    assert card["outbound_proxy"] is None
    later = client.post("/api/v1/brokers/ANGEL_ONE/connect", json={"api_key": "k", "client_code": "AO1"}, headers=csrf)
    assert _card(later)["outbound_proxy"] is None


def test_restore_after_restart_uses_saved_proxy_and_adopts_legacy_session_proxy(env):
    client, csrf, user_id, factory = env
    # Legacy: proxy typed in the connect form (before the section existed) lives in the session.
    client.post("/api/v1/brokers/ANGEL_ONE/connect", json={"api_key": "k", "client_code": "AO1", **PROXY}, headers=csrf)
    with factory() as db:
        proxy_store.delete_proxy(db, user_id)  # as if saved by the old code: only in the session

    broker_registry.clear_user_broker_registry(user_id)  # restart
    summary = client.get("/api/v1/brokers/summary").json()
    card = next(b for b in summary["brokers"] if b["broker"] == "ANGEL_ONE")
    assert card["outbound_proxy"] == "139.59.10.20:8888"
    with factory() as db:
        assert proxy_store.load_proxy(db, user_id)["host"] == "139.59.10.20"  # adopted

    # The saved proxy wins over the session copy after the next restart.
    client.put("/api/v1/brokers/proxy", json={**PROXY, "proxy_host": "139.59.10.21"}, headers=csrf)
    broker_registry.clear_user_broker_registry(user_id)
    summary = client.get("/api/v1/brokers/summary").json()
    card = next(b for b in summary["brokers"] if b["broker"] == "ANGEL_ONE")
    assert card["outbound_proxy"] == "139.59.10.21:8888"


def test_proxy_routes_validate_input(env):
    client, csrf, _user_id, _factory = env
    assert client.put("/api/v1/brokers/proxy", json={"proxy_host": "10.0.0.1", "proxy_port": "8888"}, headers=csrf).status_code == 400
    assert client.put("/api/v1/brokers/proxy", json={}, headers=csrf).status_code == 400
    # Nothing saved and nothing typed: test has nothing to check.
    assert client.post("/api/v1/brokers/angel_one/proxy-test", json={}, headers=csrf).status_code == 400
