from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.audit.schemas import SystemLog
from app.audit.service import read_events
from app.db import get_db

router = APIRouter(prefix="/api/v1/system", tags=["system"])


@router.get("/logs", response_model=list[SystemLog])
def system_logs(
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    category: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    db: Session = Depends(get_db),
) -> list[SystemLog]:
    return [SystemLog.model_validate(item) for item in read_events(db, limit, category)]
