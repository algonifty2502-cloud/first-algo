from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker, with_loader_criteria
from fastapi import Request
from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import get_settings


class Base(DeclarativeBase):
    pass


class TenantScopedMixin:
    """Rows owned by an application user; legacy unowned rows are never exposed to users."""

    user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True
    )


engine = create_engine(
    get_settings().database_url,
    pool_size=10,
    max_overflow=10,
    pool_timeout=15,
    pool_recycle=60,
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


@event.listens_for(Session, "do_orm_execute")
def scope_queries_to_authenticated_user(execute_state) -> None:
    user_id = execute_state.session.info.get("user_id")
    if user_id and execute_state.is_select:
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(
                TenantScopedMixin,
                lambda model: model.user_id == user_id,
                include_aliases=True,
            )
        )


@event.listens_for(Session, "before_flush")
def assign_owner_to_new_rows(session: Session, _flush_context, _instances) -> None:
    user_id = session.info.get("user_id")
    if not user_id:
        return
    for row in session.new:
        if isinstance(row, TenantScopedMixin):
            if row.user_id is None:
                row.user_id = user_id
            elif row.user_id != user_id:
                raise PermissionError("cannot create a row for another application user")


def get_db(request: Request = None):
    session = SessionLocal()
    if request is not None:
        user_id = getattr(getattr(request, "state", None), "user_id", None)
        if user_id:
            session.info["user_id"] = user_id
    try:
        yield session
    finally:
        session.close()


# Ensure all TenantScoped models know about app_users
import app.auth.models  # noqa: E402, F401
