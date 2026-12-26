"""Admin panel. Every endpoint needs a signed-in account whose role is admin."""
from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from app.admin import service
from app.auth.models import UserRecord
from app.auth.routes import require_authenticated_user


def require_admin(user: UserRecord = Depends(require_authenticated_user)) -> UserRecord:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Only the admin can do this.")
    return user


Admin = Annotated[UserRecord, Depends(require_admin)]
router = APIRouter(prefix="/api/v1/admin", tags=["admin"], include_in_schema=False, dependencies=[Depends(require_admin)])


@router.get("/board")
def board() -> dict:
    return service.board()


@router.get("/trades")
def trades(mode: Literal["PAPER", "LIVE"], day: date, user_id: Optional[str] = None) -> list[dict]:
    return service.day_trades(mode, day.isoformat(), user_id)


@router.get("/users/{user_id}")
def user(user_id: str) -> dict:
    return service.user_detail(user_id)


# Every change answers with the board as it is afterwards, so the page need not ask again.


@router.post("/requests/{request_id}/approve")
def approve(request_id: str, admin: Admin) -> dict:
    service.decide(request_id, admin, True)
    return service.board(new=True)


@router.post("/requests/{request_id}/reject")
def reject(request_id: str, admin: Admin) -> dict:
    service.decide(request_id, admin, False)
    return service.board(new=True)


@router.post("/users/{user_id}/block")
def block(user_id: str, admin: Admin) -> dict:
    service.set_blocked(user_id, admin, True)
    return service.board(new=True)


@router.post("/users/{user_id}/unblock")
def unblock(user_id: str, admin: Admin) -> dict:
    service.set_blocked(user_id, admin, False)
    return service.board(new=True)


@router.post("/users/{user_id}/sign-out")
def sign_out(user_id: str, admin: Admin) -> dict:
    service.sign_out_everywhere(user_id, admin)
    return service.board(new=True)


@router.get("/activity")
def activity(
    user_id: Optional[str] = None,
    severity: Optional[Literal["INFO", "WARNING", "ERROR"]] = None,
    limit: Annotated[int, Query(ge=1, le=300)] = 100,
) -> list[dict]:
    return service.activity(user_id, severity, limit)
