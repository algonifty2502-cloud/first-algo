import hashlib
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie

import pytest
from fastapi import HTTPException, Request, Response
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import routes as auth_routes
from app.auth.models import AuthSessionRecord, PasswordResetRecord, UserRecord
from app.db import Base, TenantScopedMixin
from app.market_data.models import CandleRecord


@pytest.fixture
def database(monkeypatch):
    monkeypatch.setattr(auth_routes.settings, "auth_jwt_secret", "test-secret-that-is-long-enough-for-jwt")
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    session = factory()
    yield session, factory
    session.close()
    Base.metadata.drop_all(engine)
    engine.dispose()


def make_request(cookies: dict[str, str] | None = None) -> Request:
    cookie = "; ".join(f"{key}={value}" for key, value in (cookies or {}).items())
    headers = [(b"host", b"test.local")]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": "/", "raw_path": b"/", "query_string": b"", "headers": headers,
             "client": ("127.0.0.1", 12345), "server": ("test.local", 80)}
    return Request(scope)


def read_cookies(response: Response) -> dict[str, str]:
    cookies = SimpleCookie()
    for key, value in response.raw_headers:
        if key.lower() == b"set-cookie":
            cookies.load(value.decode())
    return {key: morsel.value for key, morsel in cookies.items()}


def signup(db, client_id="ALPHA", email="alpha@example.com"):
    return auth_routes.signup(auth_routes.SignUpBody(full_name="Alpha Trader", client_id=client_id,
                              email=email, password="Long-Strong-Pass-123"), make_request(), db)


def login(db, client_id="ALPHA"):
    response = Response()
    result = auth_routes.login(auth_routes.LoginBody(client_id=client_id, password="Long-Strong-Pass-123"),
                               make_request(), response, db)
    return result, read_cookies(response)


def get_coro_result(coro):
    try:
        coro.send(None)
    except StopIteration as result:
        return result.value
    raise AssertionError("Authentication dependency unexpectedly suspended")


def test_signup_hashes_password_duplicate_guards_and_login(database):
    db, _ = database
    result = signup(db)
    assert result["user"]["role"] == "user"
    user = db.scalar(select(UserRecord))
    assert user.password_hash.startswith("$argon2id$")
    assert user.password_hash != "Long-Strong-Pass-123"
    with pytest.raises(HTTPException) as duplicate_email:
        signup(db, "BETA", "alpha@example.com")
    assert duplicate_email.value.status_code == 409
    with pytest.raises(HTTPException) as duplicate_id:
        signup(db)
    assert duplicate_id.value.status_code == 409
    _, cookies = login(db)
    assert cookies["nifty_access"] and cookies["nifty_refresh"] and cookies["nifty_csrf"]
    user = get_coro_result(auth_routes.require_authenticated_user(make_request(cookies), db))
    assert auth_routes.me(user)["user"]["client_id"] == "ALPHA"


def test_protected_route_and_logout_revoke_session(database):
    db, _ = database
    with pytest.raises(HTTPException) as missing:
        get_coro_result(auth_routes.require_authenticated_user(make_request(), db))
    assert missing.value.status_code == 401
    signup(db)
    _, cookies = login(db)
    user = get_coro_result(auth_routes.require_authenticated_user(make_request(cookies), db))
    assert user.client_id == "ALPHA"
    auth_routes.logout(make_request(cookies), Response(), db)
    with pytest.raises(HTTPException):
        get_coro_result(auth_routes.require_authenticated_user(make_request(cookies), db))


def do_refresh(db, cookies):
    response = Response()
    auth_routes.refresh(make_request(cookies), response, db)
    return read_cookies(response)


def signed_in(db, cookies):
    try:
        get_coro_result(auth_routes.require_authenticated_user(make_request(cookies), db))
        return True
    except HTTPException as exc:
        assert exc.status_code == 401
        return False


@pytest.fixture
def clock(monkeypatch):
    """Moves the login code's clock; signing in is at a fixed daytime moment, far from midnight."""
    class Clock:
        now = datetime.now(UTC).replace(hour=5, minute=0, second=0, microsecond=0)

        def forward(self, **kw):
            self.now += timedelta(**kw)

    c = Clock()
    # The token library checks expiry against the real clock, so it is told not to here.
    real = auth_routes.jwt.decode
    monkeypatch.setattr(auth_routes.jwt, "decode", lambda *a, **kw: real(
        *a, **{**kw, "options": {**kw["options"], "verify_exp": False, "verify_nbf": False, "verify_iat": False}}))
    monkeypatch.setattr(auth_routes, "_now", lambda: c.now)
    monkeypatch.setattr(auth_routes, "_same_ist_day", lambda *_a: True)
    return c


def test_stolen_old_refresh_token_ends_that_device_only(database, clock):
    db, _ = database
    signup(db)
    _, phone = login(db)
    _, laptop = login(db)
    first = dict(phone)
    for _ in range(2):
        clock.forward(minutes=15)
        phone = do_refresh(db, phone)
    assert phone["nifty_refresh"] != first["nifty_refresh"]
    with pytest.raises(HTTPException) as reused:
        do_refresh(db, first)
    assert reused.value.status_code == 401
    assert not signed_in(db, phone)
    assert signed_in(db, laptop) and signed_in(db, do_refresh(db, laptop))


def test_signed_out_device_opened_again_never_signs_out_the_others(database, clock):
    db, _ = database
    signup(db)
    _, laptop = login(db)
    auth_routes.logout(make_request(laptop), Response(), db)
    _, phone = login(db)
    for _ in range(3):  # the laptop still has its ended session and keeps trying
        with pytest.raises(HTTPException):
            do_refresh(db, laptop)
    assert signed_in(db, phone) and signed_in(db, do_refresh(db, phone))


def test_many_devices_and_users_stay_signed_in_all_day(database, clock):
    db, _ = database
    signup(db)
    signup(db, client_id="BETA", email="beta@example.com")
    devices = [login(db)[1] for _ in range(5)] + [login(db, client_id="BETA")[1] for _ in range(3)]
    for _ in range(20):
        clock.forward(minutes=15)
        devices = [do_refresh(db, d) for d in devices]
    assert all(signed_in(db, d) for d in devices)
    assert db.query(auth_routes.AuthSessionRecord).count() == 8  # one row per device, not one per refresh


def test_tabs_refreshing_together_get_the_same_token(database, clock):
    db, _ = database
    signup(db)
    _, cookies = login(db)
    for _ in range(4):
        clock.forward(minutes=15)
        tabs = [do_refresh(db, cookies) for _ in range(6)]  # all still send the cookie from before
        clock.forward(seconds=2)
        tabs.append(do_refresh(db, tabs[0]))  # a slow tab that already sends the new one
        tabs.append(do_refresh(db, cookies))
        assert len({t["nifty_refresh"] for t in tabs}) == 1 and all(signed_in(db, t) for t in tabs)
        cookies = tabs[-1]


def test_answer_lost_on_the_way_to_the_phone_keeps_it_signed_in(database, clock):
    db, _ = database
    signup(db)
    _, cookies = login(db)
    clock.forward(minutes=15)
    do_refresh(db, cookies)  # the phone lost its connection: it still has the old cookie
    clock.forward(hours=2)
    cookies = do_refresh(db, cookies)
    assert signed_in(db, cookies)
    clock.forward(minutes=15)
    assert signed_in(db, do_refresh(db, cookies))


def test_session_made_before_this_version_goes_on(database, clock):
    db, _ = database
    signup(db)
    _, cookies = login(db)
    row = db.query(auth_routes.AuthSessionRecord).one()
    user = db.scalar(select(UserRecord))
    row.jti = "0b6c1f0e-5d5e-4a55-9b0c-3f1f3f1b7c11"
    old = auth_routes._jwt(user, row.id, "refresh", timedelta(hours=5), row.jti)
    row.hashed_refresh_token = auth_routes._digest(old)
    db.commit()
    cookies["nifty_refresh"] = old
    first, second = do_refresh(db, cookies), do_refresh(db, cookies)
    assert first["nifty_refresh"] == second["nifty_refresh"] != old
    assert signed_in(db, second)


def test_access_expiry_uses_valid_refresh_and_cookie_attributes_are_correct(database):
    db, _ = database
    signup(db)
    user = db.scalar(select(UserRecord))
    login_response = Response()
    auth_routes.login(auth_routes.LoginBody(client_id="ALPHA", password="Long-Strong-Pass-123"),
                      make_request(), login_response, db)
    cookies = read_cookies(login_response)
    cookie_headers = [value.decode() for key, value in login_response.raw_headers if key.lower() == b"set-cookie"]
    assert any(value.startswith("nifty_access=") and "HttpOnly" in value and "Path=/" in value and "SameSite=lax" in value and "Max-Age=900" in value for value in cookie_headers)
    assert any(value.startswith("nifty_refresh=") and "HttpOnly" in value and "Path=/" in value for value in cookie_headers)
    assert any(value.startswith("nifty_csrf=") and "HttpOnly" not in value for value in cookie_headers)

    claims = auth_routes._decode(cookies["nifty_refresh"], "refresh")
    expired_access = auth_routes._jwt(user, claims["sid"], "access", timedelta(seconds=-1))
    expired_cookies = {**cookies, "nifty_access": expired_access}
    with pytest.raises(HTTPException) as expired:
        get_coro_result(auth_routes.require_authenticated_user(make_request(expired_cookies), db))
    assert expired.value.status_code == 401

    response = Response()
    auth_routes.refresh(make_request(cookies), response, db)
    rotated = read_cookies(response)
    authenticated = get_coro_result(auth_routes.require_authenticated_user(make_request(rotated), db))
    assert authenticated.id == user.id


def test_expired_refresh_token_and_invalid_login_are_rejected(database):
    db, _ = database
    signup(db)
    user = db.scalar(select(UserRecord))
    expired_refresh = auth_routes._jwt(user, "expired-session", "refresh", timedelta(seconds=-1))
    with pytest.raises(HTTPException) as expired:
        auth_routes.refresh(make_request({"nifty_refresh": expired_refresh}), Response(), db)
    assert expired.value.status_code == 401

    with pytest.raises(HTTPException) as invalid:
        auth_routes.login(auth_routes.LoginBody(client_id="ALPHA", password="incorrect-password"),
                          make_request(), Response(), db)
    assert invalid.value.status_code == 401


def test_password_reset_single_use_and_revokes_sessions(database):
    db, _ = database
    signup(db)
    _, cookies = login(db)
    user = db.scalar(select(UserRecord))
    raw = "opaque-one-time-reset-token"
    db.add(PasswordResetRecord(user_id=user.id, hashed_reset_token=hashlib.sha256(raw.encode()).hexdigest(),
                               expires_at=datetime.now(UTC) + timedelta(minutes=15)))
    db.commit()
    auth_routes.reset_password(auth_routes.ResetBody(token=raw, password="A-Different-Strong-Pass-456"), Response(), db)
    with pytest.raises(HTTPException) as reused:
        auth_routes.reset_password(auth_routes.ResetBody(token=raw, password="A-Different-Strong-Pass-456"), Response(), db)
    assert reused.value.status_code == 400
    with pytest.raises(HTTPException):
        get_coro_result(auth_routes.require_authenticated_user(make_request(cookies), db))
    with pytest.raises(HTTPException) as bad_password:
        auth_routes.login(auth_routes.LoginBody(client_id="ALPHA", password="Long-Strong-Pass-123"), make_request(), Response(), db)
    assert bad_password.value.status_code == 401
    auth_routes.login(auth_routes.LoginBody(client_id="ALPHA", password="A-Different-Strong-Pass-456"), make_request(), Response(), db)


def test_expired_password_reset_is_rejected(database):
    db, _ = database
    signup(db)
    user = db.scalar(select(UserRecord))
    raw = "expired-one-time-token"
    db.add(PasswordResetRecord(user_id=user.id, hashed_reset_token=hashlib.sha256(raw.encode()).hexdigest(),
                               expires_at=datetime.now(UTC) - timedelta(minutes=1)))
    db.commit()
    with pytest.raises(HTTPException) as expired:
        auth_routes.reset_password(auth_routes.ResetBody(token=raw, password="A-Different-Strong-Pass-456"), Response(), db)
    assert expired.value.status_code == 400


def test_forgot_password_generates_token_and_resets_password(database):
    db, _ = database
    signup(db, client_id="RESETTEST", email="reset-test@example.com")
    res = auth_routes.forgot_password(auth_routes.EmailBody(email="reset-test@example.com"), make_request(), db)
    assert res["email_sent"] is False
    assert "reset_url" in res
    assert "#reset=" in res["reset_url"]
    raw_token = res["reset_url"].split("#reset=")[1]
    
    # Verify token exists in database and is not expired
    row = db.scalar(select(PasswordResetRecord).where(PasswordResetRecord.hashed_reset_token == hashlib.sha256(raw_token.encode()).hexdigest()))
    assert row is not None
    assert row.used_at is None

    # Now reset password using the generated token
    reset_res = auth_routes.reset_password(auth_routes.ResetBody(token=raw_token, password="Brand-New-Secure-Password-999"), Response(), db)
    assert "Password updated" in reset_res["message"]

    # Verify old password fails
    with pytest.raises(HTTPException) as bad_password:
        auth_routes.login(auth_routes.LoginBody(client_id="RESETTEST", password="Long-Strong-Pass-123"), make_request(), Response(), db)
    assert bad_password.value.status_code == 401

    # Verify new password succeeds for login
    login_res = Response()
    auth_routes.login(auth_routes.LoginBody(client_id="RESETTEST", password="Brand-New-Secure-Password-999"), make_request(), login_res, db)
    cookies = read_cookies(login_res)
    user = get_coro_result(auth_routes.require_authenticated_user(make_request(cookies), db))
    assert user.client_id == "RESETTEST"


def test_user_scoped_orm_queries_isolate_candle_records(database):
    db, _ = database
    signup(db, "ALPHA", "alpha@example.com")
    signup(db, "BETA", "beta@example.com")
    alpha, beta = db.scalars(select(UserRecord).order_by(UserRecord.client_id)).all()
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    db.add_all([
        CandleRecord(user_id=alpha.id, instrument_id="NIFTY", timestamp=timestamp, timeframe_minutes=1,
                     open=100, high=101, low=99, close=100, volume=1, source="historical"),
        CandleRecord(user_id=beta.id, instrument_id="NIFTY", timestamp=timestamp, timeframe_minutes=1,
                     open=200, high=201, low=199, close=200, volume=1, source="historical"),
    ])
    db.commit()
    db.info["user_id"] = alpha.id
    assert [item.close for item in db.scalars(select(CandleRecord)).all()] == [100]
    db.info["user_id"] = beta.id
    assert [item.close for item in db.scalars(select(CandleRecord)).all()] == [200]


def test_daily_session_expires_at_next_ist_midnight_and_rejects_previous_day(database):
    db, _ = database
    signup(db)
    _, cookies = login(db)
    session_row = db.scalar(select(AuthSessionRecord))
    assert session_row is not None

    # Next IST midnight from current IST date must match stored expires_at (in naive/UTC form)
    expected_expiry_utc = auth_routes._next_ist_midnight_utc()
    stored_expiry = session_row.expires_at.replace(tzinfo=UTC) if session_row.expires_at.tzinfo is None else session_row.expires_at
    assert abs((stored_expiry - expected_expiry_utc).total_seconds()) < 5

    # Simulate midnight rollover (session issued yesterday IST, expired at 12:00 AM IST)
    session_row.created_at = datetime.now(UTC) - timedelta(days=1)
    session_row.expires_at = datetime.now(UTC) - timedelta(seconds=10)
    db.commit()
    auth_routes._AUTH_CACHE.clear()

    with pytest.raises(HTTPException) as req_exc:
        get_coro_result(auth_routes.require_authenticated_user(make_request(cookies), db))
    assert req_exc.value.status_code == 401

    with pytest.raises(HTTPException) as ref_exc:
        auth_routes.refresh(make_request(cookies), Response(), db)
    assert ref_exc.value.status_code == 401
