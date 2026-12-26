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


@router.get("/pending")
def pending() -> dict:
    return {"pending": service.pending_count()}


@router.get("/overview")
def overview(
    mode: Literal["PAPER", "LIVE"] = "PAPER",
    days: Annotated[int, Query(ge=0, le=3650)] = 30,
    user_id: Optional[str] = None,
    day: Optional[date] = None,
) -> dict:
    return service.overview(mode, days, user_id, day.isoformat() if day else None)


@router.get("/requests")
def requests() -> list[dict]:
    return service.list_requests()


@router.post("/requests/{request_id}/approve")
def approve(request_id: str, admin: Admin) -> dict:
    return service.decide(request_id, admin, True)


@router.post("/requests/{request_id}/reject")
def reject(request_id: str, admin: Admin) -> dict:
    return service.decide(request_id, admin, False)


@router.get("/users")
def users() -> list[dict]:
    return service.list_users()


@router.get("/users/{user_id}")
def user(user_id: str) -> dict:
    return service.user_detail(user_id)


@router.post("/users/{user_id}/block")
def block(user_id: str, admin: Admin) -> dict:
    service.set_blocked(user_id, admin, True)
    return {"is_active": False}


@router.post("/users/{user_id}/unblock")
def unblock(user_id: str, admin: Admin) -> dict:
    service.set_blocked(user_id, admin, False)
    return {"is_active": True}


@router.post("/users/{user_id}/sign-out")
def sign_out(user_id: str, admin: Admin) -> dict:
    return {"ended": service.sign_out_everywhere(user_id, admin)}


@router.get("/activity")
def activity(
    user_id: Optional[str] = None,
    severity: Optional[Literal["INFO", "WARNING", "ERROR"]] = None,
    limit: Annotated[int, Query(ge=1, le=300)] = 100,
) -> list[dict]:
    return service.activity(user_id, severity, limit)
