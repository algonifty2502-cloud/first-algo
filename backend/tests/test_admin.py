"""New accounts wait for the admin; the admin panel shows and manages everyone, and nobody else can."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.admin import routes as admin_routes
from app.admin import service
from app.auth import routes as auth
from app.auth.models import AuthSessionRecord, SignupRequestRecord, UserRecord
from tests.test_square_off import create_test_app

PW = "Long-Strong-Pass-123"


@pytest.fixture
def world(monkeypatch):
    app, factory, engine = create_test_app(monkeypatch)
    if "/api/v1/admin/pending" not in {getattr(r, "path", "") for r in app.routes}:
        app.include_router(admin_routes.router)
    monkeypatch.setattr(auth, "_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(auth.settings, "signup_needs_approval", False)
    service._RESULTS = None
    boss = _client(app)
    _signup(boss, "BOSS", "boss@example.com")
    with factory() as s:
        s.scalar(select(UserRecord).where(UserRecord.client_id == "BOSS")).role = "admin"
        s.commit()
    assert _login(boss, "BOSS").status_code == 200
    monkeypatch.setattr(auth.settings, "signup_needs_approval", True)
    yield app, factory, boss
    service._RESULTS = None
    engine.dispose()


def _client(app):
    return TestClient(app, base_url="http://testserver")


def _csrf(c):
    return {"X-CSRF-Token": c.cookies.get("nifty_csrf") or ""}


def _signup(c, client_id, email, name="Asha Patel"):
    return c.post("/api/v1/auth/signup", json={"full_name": name, "client_id": client_id, "email": email, "password": PW})


def _login(c, client_id, password=PW):
    return c.post("/api/v1/auth/login", json={"client_id": client_id, "password": password})


def _post(boss, url):
    return boss.post(f"/api/v1/admin/{url}", headers=_csrf(boss))


def _member(app, boss, client_id="ASHA1", email="asha@example.com"):
    c = _client(app)
    assert _signup(c, client_id, email).status_code == 201
    rid = boss.get("/api/v1/admin/requests").json()[0]["id"]
    assert _post(boss, f"requests/{rid}/approve").status_code == 200
    assert _login(c, client_id).status_code == 200
    return c, next(u["id"] for u in boss.get("/api/v1/admin/users").json() if u["client_id"] == client_id)


def test_new_account_waits_until_the_admin_approves_it(world):
    app, factory, boss = world
    c = _client(app)
    r = _signup(c, "asha1", "Asha@Example.com")
    assert r.status_code == 201 and r.json()["pending"] is True and "approved" in r.json()["message"]
    assert boss.get("/api/v1/admin/pending").json() == {"pending": 1}
    with factory() as s:
        assert s.scalar(select(UserRecord).where(UserRecord.client_id == "ASHA1")) is None
    waiting = _login(c, "ASHA1")
    assert waiting.status_code == 403 and "waiting for the admin" in waiting.json()["detail"]
    assert _login(c, "ASHA1", "wrong-password").status_code == 401  # says nothing without the password

    [req] = boss.get("/api/v1/admin/requests").json()
    assert (req["full_name"], req["client_id"], req["email"], req["status"]) == ("Asha Patel", "ASHA1", "asha@example.com", "pending")
    done = _post(boss, f"requests/{req['id']}/approve")
    assert done.json()["status"] == "approved" and done.json()["decided_by"] == "Asha Patel"
    me = _login(c, "ASHA1")
    assert me.status_code == 200
    assert me.json()["user"] | {"id": ""} == {"id": "", "full_name": "Asha Patel", "client_id": "ASHA1",
                                             "email": "asha@example.com", "role": "user"}
    assert boss.get("/api/v1/admin/pending").json() == {"pending": 0}
    assert _post(boss, f"requests/{req['id']}/approve").status_code == 409  # decided once
    assert _signup(_client(app), "OTHER", "asha@example.com").json()["detail"] == "Client ID or email is already registered"


def test_same_email_or_client_id_waits_only_once(world):
    app, factory, boss = world
    assert _signup(_client(app), "ASHA1", "asha@example.com").status_code == 201
    again = _signup(_client(app), "ASHA2", "ASHA@example.com")
    assert again.status_code == 409 and again.json()["detail"] == auth.EMAIL_WAITING
    same_id = _signup(_client(app), "asha1", "new@example.com")
    assert same_id.status_code == 409 and same_id.json()["detail"] == auth.CLIENT_WAITING
    assert len(boss.get("/api/v1/admin/requests").json()) == 1
    with factory() as s, pytest.raises(IntegrityError):  # the database itself refuses a second one
        s.add(SignupRequestRecord(full_name="X", client_id="ZZZ", email="asha@example.com", password_hash="h", status="pending"))
        s.commit()


def test_rejected_request_says_so_and_may_be_sent_again(world):
    app, _factory, boss = world
    c = _client(app)
    _signup(c, "ASHA1", "asha@example.com")
    rid = boss.get("/api/v1/admin/requests").json()[0]["id"]
    assert _post(boss, f"requests/{rid}/reject").json()["status"] == "rejected"
    no = _login(c, "ASHA1")
    assert no.status_code == 403 and "not approved" in no.json()["detail"]
    assert _signup(c, "ASHA1", "asha@example.com").status_code == 201
    assert "waiting" in _login(c, "ASHA1").json()["detail"]
    assert [r["status"] for r in boss.get("/api/v1/admin/requests").json()] == ["pending", "rejected"]


def test_approve_never_makes_a_second_account(world):
    app, factory, boss = world
    _signup(_client(app), "ASHA1", "asha@example.com")
    with factory() as s:
        s.add(UserRecord(full_name="Old", client_id="ASHA9", email="asha@example.com", password_hash="x" * 40))
        s.commit()
    rid = boss.get("/api/v1/admin/requests").json()[0]["id"]
    assert _post(boss, f"requests/{rid}/approve").status_code == 409
    assert boss.get("/api/v1/admin/requests").json()[0]["status"] == "pending"


def test_only_an_admin_gets_in(world):
    app, _factory, boss = world
    c, uid = _member(app, boss)
    for who, code in ((_client(app), 401), (c, 403)):
        for url in ("pending", "overview", "requests", "users", f"users/{uid}", "activity"):
            assert who.get(f"/api/v1/admin/{url}").status_code == code, url
        for url in (f"users/{uid}/block", f"users/{uid}/unblock", f"users/{uid}/sign-out", "requests/x/approve", "requests/x/reject"):
            assert _post(who, url).status_code == code, url


def test_block_signs_out_stops_the_algo_and_unblock_lets_in_again(world, monkeypatch):
    from app.risk import square_off

    app, factory, boss = world
    c, uid = _member(app, boss)
    stopped = []
    monkeypatch.setattr(square_off, "stop_user_algo", lambda s, u, why: stopped.append((s.info["user_id"], u, why)))
    assert c.get("/api/v1/auth/me").status_code == 200
    assert _post(boss, f"users/{uid}/block").json() == {"is_active": False}
    assert stopped == [(uid, uid, "BLOCKED_BY_ADMIN")]
    assert c.get("/api/v1/auth/me").status_code == 401
    blocked = _login(c, "ASHA1")
    assert blocked.status_code == 403 and "blocked" in blocked.json()["detail"]
    assert _login(c, "ASHA1", "wrong-password").status_code == 401
    assert _post(boss, f"users/{uid}/unblock").status_code == 200
    assert _login(c, "ASHA1").status_code == 200
    assert _post(boss, f"users/{uid}/sign-out").json() == {"ended": 1}
    assert c.get("/api/v1/auth/me").status_code == 401
    boss_id = next(u["id"] for u in boss.get("/api/v1/admin/users").json() if u["role"] == "admin")
    assert _post(boss, f"users/{boss_id}/block").status_code == 409  # never locks the admin out
    events = [e["event"] for e in boss.get("/api/v1/admin/activity").json()]
    assert {"account_request_approved", "user_blocked", "user_unblocked", "user_signed_out"} <= set(events)


def _trade(factory, uid, net, days_ago=0, n=[0]):
    from app.execution.models import PaperTradeRecord

    n[0] += 1
    at = datetime.now(timezone.utc) - timedelta(days=days_ago)
    cols = {c.name for c in PaperTradeRecord.__table__.columns}
    values = {"position_id": n[0], "user_id": uid, "instrument_identifier": "NIFTY29DEC2625500CE", "entry_quantity": 65, "exit_quantity": 65,
              "average_entry_price": Decimal("100"), "average_exit_price": Decimal("101"), "gross_realized_pnl": Decimal(net) + 50,
              "transaction_costs": Decimal("50"), "net_realized_pnl": Decimal(net), "status": "CLOSED", "opened_at": at, "closed_at": at}
    with factory() as s:
        s.add(PaperTradeRecord(**{k: v for k, v in values.items() if k in cols}))
        s.commit()


def test_overview_adds_up_every_user_and_the_period(world):
    app, factory, boss = world
    _c1, a = _member(app, boss)
    _c2, b = _member(app, boss, "RAVI1", "ravi@example.com")
    for uid, net, ago in ((a, "500", 0), (a, "-200", 0), (b, "100.50", 2), (b, "-900", 60)):
        _trade(factory, uid, net, ago)
    o = boss.get("/api/v1/admin/overview?mode=PAPER&days=30").json()
    assert (o["result"]["trades"], o["result"]["wins"], o["result"]["losses"], o["result"]["win_rate"]) == (3, 2, 1, 66.67)
    assert (o["result"]["gross"], o["result"]["costs"], o["result"]["net"]) == ("550.50", "150.00", "400.50")
    assert [(p["client_id"], p["net"]) for p in o["people"]] == [("ASHA1", "300.00"), ("RAVI1", "100.50")]
    assert [d["net"] for d in o["daily"]] == ["100.50", "300.00"]
    assert o["users"]["total"] == 2 and o["users"]["signed_in"] == 2
    assert boss.get("/api/v1/admin/overview?mode=PAPER&days=0").json()["result"]["net"] == "-499.50"
    assert boss.get("/api/v1/admin/overview?mode=LIVE").json()["result"]["trades"] == 0
    assert [(t["user"], t["net"]) for t in o["trades"]].count(("Asha Patel", "100.50")) == 1 and len(o["trades"]) == 3
    assert [c["client_id"] for c in o["choices"]] == ["ASHA1", "RAVI1"] and o["user"] is None

    only = boss.get(f"/api/v1/admin/overview?days=0&user_id={b}").json()  # one user, all time
    assert only["user"]["client_id"] == "RAVI1" and only["result"]["net"] == "-799.50"
    assert [p["client_id"] for p in only["people"]] == ["RAVI1"] and len(only["daily"]) == len(only["trades"]) == 2
    old = only["daily"][0]["date"]
    one = boss.get(f"/api/v1/admin/overview?days=7&user_id={b}&day={old}").json()  # one day, however long ago
    assert one["result"]["net"] == "-900.00" and [t["date"] for t in one["trades"]] == [old]
    assert boss.get(f"/api/v1/admin/overview?user_id={a}&day={old}").json()["result"]["trades"] == 0
    assert boss.get("/api/v1/admin/overview?user_id=none").status_code == 404
    assert boss.get("/api/v1/admin/overview?day=yesterday").status_code == 422

    d = boss.get(f"/api/v1/admin/users/{a}").json()
    assert d["results"]["PAPER"]["total"]["net"] == "300.00" and len(d["results"]["PAPER"]["trades"]) == 2
    assert boss.get("/api/v1/admin/users/none").status_code == 404


def test_no_secret_ever_leaves_the_admin_panel(world):
    from app.broker.models import BrokerAccountConfigRecord

    app, factory, boss = world
    _c, uid = _member(app, boss)
    _signup(_client(app), "RAVI1", "ravi@example.com")
    with factory() as s:
        cols = {c.name for c in BrokerAccountConfigRecord.__table__.columns if "encrypted" in c.name}
        s.add(BrokerAccountConfigRecord(user_id=uid, broker="ANGEL_ONE", execution_mode="LIVE", connected=True, is_active_route=True,
                                        live_trading_enabled=True, token_expiry=datetime.now(timezone.utc) - timedelta(hours=1),
                                        **{c: "TOP-SECRET" for c in cols}))
        s.commit()
        hashes = [h for (h,) in s.execute(select(UserRecord.password_hash))] + \
                 [h for (h,) in s.execute(select(SignupRequestRecord.password_hash)) if h] + \
                 [h for (h,) in s.execute(select(AuthSessionRecord.hashed_refresh_token))]
    text = json.dumps([boss.get(f"/api/v1/admin/{u}").json() for u in ("overview", "requests", "users", f"users/{uid}", "activity")])
    assert "TOP-SECRET" not in text and "password" not in text and not any(h in text for h in hashes)
    row = next(u for u in boss.get("/api/v1/admin/users").json() if u["id"] == uid)
    assert (row["mode"], row["broker"]) == ("LIVE", "expired")


def test_make_admin_creates_promotes_and_refuses(world, monkeypatch, capsys):
    from app.auth import admin_cli

    app, factory, boss = world
    monkeypatch.setattr(admin_cli, "SessionLocal", factory)

    def run(client_id, *typed, passwords=(PW, PW)):
        texts, secrets = iter(typed), iter(passwords)
        monkeypatch.setattr("builtins.input", lambda _p: next(texts))
        monkeypatch.setattr(admin_cli, "getpass", lambda _p: next(secrets))
        admin_cli.main([client_id])

    run("chief01", "Chief Admin", "Chief@Example.com")
    c = _client(app)
    assert _login(c, "CHIEF01").json()["user"]["role"] == "admin" and c.get("/api/v1/admin/pending").status_code == 200
    assert PW not in capsys.readouterr().out
    _member(app, boss)
    run("asha1")  # an existing account: nothing is asked
    assert next(u["role"] for u in boss.get("/api/v1/admin/users").json() if u["client_id"] == "ASHA1") == "admin"
    for typed, passwords, why in ((("X Y", "chief@example.com"), (PW, PW), "already uses this email"),
                                  (("X Y", "new@example.com"), (PW, "other"), "do not match"),
                                  (("X Y", "new@example.com"), ("short", "short"), "at least 12"),
                                  (("X Y", "not-an-email"), (PW, PW), "email")):
        with pytest.raises(SystemExit) as stop:
            run("NEWBIE", *typed, passwords=passwords)
        assert why in str(stop.value) and passwords[0] not in str(stop.value)
    assert "NEWBIE" not in {u["client_id"] for u in boss.get("/api/v1/admin/users").json()}


def test_results_match_every_users_own_history_with_few_queries(world, monkeypatch):
    from sqlalchemy import event

    from app.live_account import history
    from app.portfolio.service import pnl_history

    app, factory, boss = world
    ids = [_member(app, boss, f"USER{i}", f"user{i}@example.com")[1] for i in range(4)]
    for i, uid in enumerate(ids[:3]):
        for ago in (0, 0, 3):
            _trade(factory, uid, str(100 * i - 150 + ago), ago)
    book = [{"orderid": f"o{k}", "tradingsymbol": "NIFTY29DEC2625500CE", "transactiontype": side, "quantity": "65", "filledshares": "65",
             "averageprice": price, "status": "complete", "ordertype": "MARKET", "producttype": "INTRADAY",
             "updatetime": f"24-Dec-2026 10:0{k}:00"} for k, (side, price) in enumerate((("BUY", 50), ("SELL", 55), ("BUY", 60), ("SELL", 58)))]
    with factory() as s:
        s.add(history.LiveOrderBookRecord(user_id=ids[1], day="2026-12-24", rows_json=json.dumps(book)))
        s.commit()
    service._RESULTS = None
    counted = []
    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", lambda *a: counted.append(a[2]))
    got = service.overview("PAPER", 0)
    assert len(counted) <= 9  # not more with every further user
    assert len(got["people"]) == 4
    monkeypatch.setattr("app.db.SessionLocal", factory)
    for uid in ids:
        with factory() as s:
            s.info["user_id"] = uid
            own = pnl_history(s)
        assert service.overview("PAPER", 0, uid)["result"]["net"] == own["totals"]["net"]
        live = history.pnl_history(uid, [], "2026-12-26")
        assert service.overview("LIVE", 0, uid)["result"]["net"] == live["totals"]["net"]
        assert [d["date"] for d in service.overview("LIVE", 0, uid)["daily"]] == [d["date"] for d in live["days"]]
    assert service.overview("LIVE", 0, ids[1])["result"]["trades"] == 2
