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
    if "/api/v1/admin/board" not in {getattr(r, "path", "") for r in app.routes}:
        app.include_router(admin_routes.router)
    monkeypatch.setattr(auth, "_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(auth.settings, "signup_needs_approval", False)
    monkeypatch.setattr(service, "FRESH_SECONDS", 0.0)  # every answer straight from the database
    monkeypatch.setattr(service, "KEEP_SECONDS", 0.0)
    service._SNAPSHOT = None
    boss = _client(app)
    _signup(boss, "BOSS", "boss@example.com")
    with factory() as s:
        s.scalar(select(UserRecord).where(UserRecord.client_id == "BOSS")).role = "admin"
        s.commit()
    assert _login(boss, "BOSS").status_code == 200
    monkeypatch.setattr(auth.settings, "signup_needs_approval", True)
    yield app, factory, boss
    service._SNAPSHOT = None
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


def _board(boss):
    r = boss.get("/api/v1/admin/board")
    assert r.status_code == 200, r.text
    return r.json()


def _net(board, user_id, mode="PAPER"):
    return str(sum((Decimal(d["net"]) for d in board["days"] if d["user_id"] == user_id and d["mode"] == mode), Decimal("0.00")))


def _member(app, boss, client_id="ASHA1", email="asha@example.com"):
    c = _client(app)
    assert _signup(c, client_id, email).status_code == 201
    rid = _board(boss)["requests"][0]["id"]
    assert _post(boss, f"requests/{rid}/approve").status_code == 200
    assert _login(c, client_id).status_code == 200
    return c, next(u["id"] for u in _board(boss)["users"] if u["client_id"] == client_id)


def test_new_account_waits_until_the_admin_approves_it(world):
    app, factory, boss = world
    c = _client(app)
    r = _signup(c, "asha1", "Asha@Example.com")
    assert r.status_code == 201 and r.json()["pending"] is True and "approved" in r.json()["message"]
    assert [r["status"] for r in _board(boss)["requests"]] == ["pending"]
    with factory() as s:
        assert s.scalar(select(UserRecord).where(UserRecord.client_id == "ASHA1")) is None
    waiting = _login(c, "ASHA1")
    assert waiting.status_code == 403 and "waiting for the admin" in waiting.json()["detail"]
    assert _login(c, "ASHA1", "wrong-password").status_code == 401  # says nothing without the password

    [req] = _board(boss)["requests"]
    assert (req["full_name"], req["client_id"], req["email"], req["status"]) == ("Asha Patel", "ASHA1", "asha@example.com", "pending")
    done = _post(boss, f"requests/{req['id']}/approve")
    [after] = done.json()["requests"]  # the answer is the board after the change
    assert after["status"] == "approved" and after["decided_by"] == "Asha Patel"
    assert "ASHA1" in {u["client_id"] for u in done.json()["users"]}
    me = _login(c, "ASHA1")
    assert me.status_code == 200
    assert me.json()["user"] | {"id": ""} == {"id": "", "full_name": "Asha Patel", "client_id": "ASHA1",
                                             "email": "asha@example.com", "role": "user"}
    assert _post(boss, f"requests/{req['id']}/approve").status_code == 409  # decided once
    assert _signup(_client(app), "OTHER", "asha@example.com").json()["detail"] == "Client ID or email is already registered"


def test_same_email_or_client_id_waits_only_once(world):
    app, factory, boss = world
    assert _signup(_client(app), "ASHA1", "asha@example.com").status_code == 201
    again = _signup(_client(app), "ASHA2", "ASHA@example.com")
    assert again.status_code == 409 and again.json()["detail"] == auth.EMAIL_WAITING
    same_id = _signup(_client(app), "asha1", "new@example.com")
    assert same_id.status_code == 409 and same_id.json()["detail"] == auth.CLIENT_WAITING
    assert len(_board(boss)["requests"]) == 1
    with factory() as s, pytest.raises(IntegrityError):  # the database itself refuses a second one
        s.add(SignupRequestRecord(full_name="X", client_id="ZZZ", email="asha@example.com", password_hash="h", status="pending"))
        s.commit()


def test_rejected_request_says_so_and_may_be_sent_again(world):
    app, _factory, boss = world
    c = _client(app)
    _signup(c, "ASHA1", "asha@example.com")
    rid = _board(boss)["requests"][0]["id"]
    assert _post(boss, f"requests/{rid}/reject").json()["requests"][0]["status"] == "rejected"
    no = _login(c, "ASHA1")
    assert no.status_code == 403 and "not approved" in no.json()["detail"]
    assert _signup(c, "ASHA1", "asha@example.com").status_code == 201
    assert "waiting" in _login(c, "ASHA1").json()["detail"]
    assert [r["status"] for r in _board(boss)["requests"]] == ["pending", "rejected"]


def test_approve_never_makes_a_second_account(world):
    app, factory, boss = world
    _signup(_client(app), "ASHA1", "asha@example.com")
    with factory() as s:
        s.add(UserRecord(full_name="Old", client_id="ASHA9", email="asha@example.com", password_hash="x" * 40))
        s.commit()
    rid = _board(boss)["requests"][0]["id"]
    assert _post(boss, f"requests/{rid}/approve").status_code == 409
    assert _board(boss)["requests"][0]["status"] == "pending"


def test_only_an_admin_gets_in(world):
    app, _factory, boss = world
    c, uid = _member(app, boss)
    for who, code in ((_client(app), 401), (c, 403)):
        for url in ("board", "trades?mode=PAPER&day=2026-12-24", f"users/{uid}", "activity"):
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
    monkeypatch.setattr(service, "_algo_in_use", lambda u: u == uid)
    gone = _post(boss, f"users/{uid}/block").json()
    assert next(u["is_active"] for u in gone["users"] if u["id"] == uid) is False
    assert stopped == [(uid, uid, "BLOCKED_BY_ADMIN")]
    assert c.get("/api/v1/auth/me").status_code == 401
    blocked = _login(c, "ASHA1")
    assert blocked.status_code == 403 and "blocked" in blocked.json()["detail"]
    assert _login(c, "ASHA1", "wrong-password").status_code == 401
    assert _post(boss, f"users/{uid}/unblock").status_code == 200
    assert _login(c, "ASHA1").status_code == 200
    out = _post(boss, f"users/{uid}/sign-out").json()
    assert next(u["devices"] for u in out["users"] if u["id"] == uid) == 0
    assert c.get("/api/v1/auth/me").status_code == 401
    boss_id = next(u["id"] for u in _board(boss)["users"] if u["role"] == "admin")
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


def test_board_has_every_users_days_and_trades(world):
    app, factory, boss = world
    _c1, a = _member(app, boss)
    _c2, b = _member(app, boss, "RAVI1", "ravi@example.com")
    for uid, net, ago in ((a, "500", 0), (a, "-200", 0), (b, "100.50", 2), (b, "-900", 60)):
        _trade(factory, uid, net, ago)
    board = _board(boss)
    [day] = [d for d in board["days"] if d["user_id"] == a]
    assert (day["mode"], day["trades"], day["wins"], day["losses"]) == ("PAPER", 2, 1, 1)
    assert (day["gross"], day["costs"], day["net"]) == ("400.00", "100.00", "300.00")
    assert _net(board, b) == "-799.50" and _net(board, b, "LIVE") == "0.00"
    assert [(t["user_id"], t["net"]) for t in board["trades"]][-2:] == [(b, "100.50"), (b, "-900.00")]

    old = min(d["date"] for d in board["days"] if d["user_id"] == b)
    def trades(**q):
        return boss.get("/api/v1/admin/trades", params={"mode": "PAPER", "day": old, **q})
    assert [t["net"] for t in trades().json()] == [t["net"] for t in trades(user_id=b).json()] == ["-900.00"]
    assert trades(user_id=a).json() == trades(mode="LIVE").json() == []
    assert trades(day="yesterday").status_code == 422
    d = boss.get(f"/api/v1/admin/users/{a}").json()
    assert len(d["trades"]["PAPER"]) == 2 and d["trades"]["LIVE"] == [] and isinstance(d["activity"], list)
    assert boss.get("/api/v1/admin/users/none").status_code == 404


def test_old_trades_are_left_out_of_the_board_but_still_answered(world, monkeypatch):
    app, factory, boss = world
    _c, a = _member(app, boss)
    for ago in range(4):
        _trade(factory, a, str(100 + ago), ago)
    monkeypatch.setattr(service, "MAX_TRADES", 2)
    board = _board(boss)
    assert [t["net"] for t in board["trades"]] == ["100.00", "101.00"] and len(board["days"]) == 4
    oldest = min(d["date"] for d in board["days"])
    assert boss.get("/api/v1/admin/trades", params={"mode": "PAPER", "day": oldest}).json()[0]["net"] == "103.00"


def test_board_is_answered_from_memory_and_read_again_meanwhile(world, monkeypatch):
    app, factory, boss = world
    monkeypatch.setattr(service, "FRESH_SECONDS", 5.0)
    monkeypatch.setattr(service, "KEEP_SECONDS", 1800.0)
    reads, again = [], []
    real = service.list_users
    monkeypatch.setattr(service, "list_users", lambda s: (reads.append(1), real(s))[1])
    monkeypatch.setattr(service, "warm", lambda: again.append(1))
    service._SNAPSHOT = None
    for _ in range(4):
        assert _board(boss)["age"] < 5
    assert len(reads) == 1 and not again
    service._SNAPSHOT.started -= 60  # a minute later: at once, with the old figures, and a new reading starts
    assert _board(boss)["age"] >= 60 and len(reads) == 1 and again == [1]
    _signup(_client(app), "ASHA1", "asha@example.com")
    rid = service.board(new=True)["requests"][0]["id"]
    n = len(reads)
    assert _post(boss, f"requests/{rid}/approve").json()["requests"][0]["status"] == "approved"  # never the old one
    assert len(reads) == n + 1
    service._SNAPSHOT.started -= 3600
    assert _board(boss)["age"] < 5 and len(reads) == n + 2


def test_waiting_requests_share_one_reading(world, monkeypatch):
    import threading
    import time

    reads = []

    def slow(_s):
        reads.append(1)
        time.sleep(0.2)
        return []

    monkeypatch.setattr(service, "list_users", slow)
    monkeypatch.setattr(service, "list_requests", lambda *_a: [])
    monkeypatch.setattr(service, "results", lambda _s: {})
    service._SNAPSHOT = None
    threads = [threading.Thread(target=service.board) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(reads) <= 2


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
    text = json.dumps([boss.get(f"/api/v1/admin/{u}").json() for u in ("board", f"users/{uid}", "activity")])
    assert "TOP-SECRET" not in text and "password" not in text and not any(h in text for h in hashes)
    row = next(u for u in _board(boss)["users"] if u["id"] == uid)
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
    assert _login(c, "CHIEF01").json()["user"]["role"] == "admin" and c.get("/api/v1/admin/board").status_code == 200
    assert PW not in capsys.readouterr().out
    _member(app, boss)
    run("asha1")  # an existing account: nothing is asked
    assert next(u["role"] for u in _board(boss)["users"] if u["client_id"] == "ASHA1") == "admin"
    for typed, passwords, why in ((("X Y", "chief@example.com"), (PW, PW), "already uses this email"),
                                  (("X Y", "new@example.com"), (PW, "other"), "do not match"),
                                  (("X Y", "new@example.com"), ("short", "short"), "at least 12"),
                                  (("X Y", "not-an-email"), (PW, PW), "email")):
        with pytest.raises(SystemExit) as stop:
            run("NEWBIE", *typed, passwords=passwords)
        assert why in str(stop.value) and passwords[0] not in str(stop.value)
    assert "NEWBIE" not in {u["client_id"] for u in _board(boss)["users"]}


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
    counted = []
    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", lambda *a: counted.append(a[2]))
    board = service.board()
    assert len(counted) <= 9  # not more with every further user
    assert len(board["users"]) == 5
    monkeypatch.setattr("app.db.SessionLocal", factory)
    for uid in ids:
        with factory() as s:
            s.info["user_id"] = uid
            own = pnl_history(s)
        assert _net(board, uid) == own["totals"]["net"]
        live = history.pnl_history(uid, [], "2026-12-26")
        assert _net(board, uid, "LIVE") == live["totals"]["net"]
        assert [d["date"] for d in board["days"] if d["user_id"] == uid and d["mode"] == "LIVE"] == [d["date"] for d in live["days"]]
    assert next(d["trades"] for d in board["days"] if d["user_id"] == ids[1] and d["mode"] == "LIVE") == 2
