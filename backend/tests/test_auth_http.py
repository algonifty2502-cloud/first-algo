import time

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import routes as auth_routes
from app.auth.models import UserRecord
from app.db import Base, get_db


def build_client(monkeypatch):
    monkeypatch.setattr(auth_routes.settings, "auth_jwt_secret", "integration-test-secret-longer-than-32-characters")
    monkeypatch.setattr(auth_routes.settings, "auth_cookie_secure", False)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)

    def override_db(request: Request):
        session = factory()
        if getattr(request.state, "user_id", None):
            session.info["user_id"] = request.state.user_id
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
                       allow_credentials=True, allow_methods=["GET", "POST"], allow_headers=["Content-Type", "X-CSRF-Token"])

    @app.middleware("http")
    async def csrf_check(request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"} and (request.cookies.get("nifty_access") or request.cookies.get("nifty_refresh")):
            csrf_cookie = request.cookies.get("nifty_csrf", "")
            if not csrf_cookie or csrf_cookie != request.headers.get("x-csrf-token", ""):
                return JSONResponse(status_code=403, content={"detail": "CSRF validation failed"})
        return await call_next(request)

    app.include_router(auth_routes.router)
    private = APIRouter(prefix="/api/v1/private", dependencies=[Depends(auth_routes.require_authenticated_user)])

    @private.get("/dashboard")
    def dashboard(user: UserRecord = Depends(auth_routes.require_authenticated_user)):
        return {"client_id": user.client_id}

    @private.get("/forbidden")
    def forbidden():
        raise HTTPException(status_code=403, detail="Forbidden")

    app.include_router(private)
    app.dependency_overrides[get_db] = override_db
    return TestClient(app, base_url="http://127.0.0.1:5173"), engine, app


def test_browser_cookie_login_refresh_page_reload_and_logout(monkeypatch):
    client, engine, _ = build_client(monkeypatch)
    try:
        with client:
            signup = client.post("/api/v1/auth/signup", json={
                "full_name": "Session Test", "client_id": "SESSIONTEST",
                "email": "session-test@example.com", "password": "Safe-Integration-Password-900",
            })
            assert signup.status_code == 201
            login = client.post("/api/v1/auth/login", json={
                "client_id": "SESSIONTEST", "password": "Safe-Integration-Password-900",
            })
            assert login.status_code == 200
            assert client.cookies.get("nifty_access")
            assert client.cookies.get("nifty_refresh")
            assert client.cookies.get("nifty_csrf")
            for header in login.headers.get_list("set-cookie"):
                if header.startswith("nifty_access="):
                    assert "HttpOnly" in header and "SameSite=lax" in header and "Path=/" in header
                    assert "Max-Age=900" in header

            assert client.get("/api/v1/auth/me").status_code == 200
            assert client.get("/api/v1/private/dashboard").json() == {"client_id": "SESSIONTEST"}
            # A 403 authorization response is not an authentication failure.
            assert client.get("/api/v1/private/forbidden").status_code == 403
            assert client.get("/api/v1/auth/me").status_code == 200

            csrf = {"X-CSRF-Token": client.cookies.get("nifty_csrf")}
            old_refresh = client.cookies.get("nifty_refresh")
            monkeypatch.setattr(auth_routes, "REFRESH_KEEP_SECONDS", 0)
            rotated = client.post("/api/v1/auth/refresh", headers=csrf)
            assert rotated.status_code == 200
            assert client.cookies.get("nifty_refresh") != old_refresh
            # This second /me call models a browser page reload with persistent cookies.
            assert client.get("/api/v1/auth/me").status_code == 200
            assert client.get("/api/v1/private/dashboard").status_code == 200

            logout = client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": client.cookies.get("nifty_csrf")})
            assert logout.status_code == 200
            assert client.get("/api/v1/auth/me").status_code == 401
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_invalid_credentials_and_cors_credentials(monkeypatch):
    client, engine, _ = build_client(monkeypatch)
    try:
        with client:
            response = client.post("/api/v1/auth/login", json={"client_id": "UNKNOWN", "password": "invalid"})
            assert response.status_code == 401
            preflight = client.options("/api/v1/auth/login", headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            })
            assert preflight.status_code == 200
            assert preflight.headers["access-control-allow-origin"] == "http://127.0.0.1:5173"
            assert preflight.headers["access-control-allow-credentials"] == "true"
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_authenticated_session_survives_60_seconds_and_reopened_client(monkeypatch):
    client, engine, app = build_client(monkeypatch)
    try:
        with client:
            client.post("/api/v1/auth/signup", json={
                "full_name": "Persisted Session", "client_id": "PERSISTTEST",
                "email": "persist-test@example.com", "password": "Safe-Integration-Password-901",
            }).raise_for_status()
            client.post("/api/v1/auth/login", json={
                "client_id": "PERSISTTEST", "password": "Safe-Integration-Password-901",
            }).raise_for_status()
            persisted_cookies = dict(client.cookies)
            time.sleep(60)
            assert client.get("/api/v1/auth/me").status_code == 200
            reopened = TestClient(app, base_url="http://127.0.0.1:5173")
            reopened.cookies.update(persisted_cookies)
            with reopened:
                assert reopened.get("/api/v1/auth/me").status_code == 200
                assert reopened.get("/api/v1/private/dashboard").status_code == 200
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()
