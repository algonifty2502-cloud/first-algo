"""Promote an already registered account after an explicit operator action."""
import argparse

from sqlalchemy import select

from app.auth.models import UserRecord
from app.db import SessionLocal


def main() -> None:
    parser = argparse.ArgumentParser(description="Promote an existing dashboard account to admin")
    parser.add_argument("client_id", help="Existing application Client ID (not the broker account ID)")
    args = parser.parse_args()
    with SessionLocal.begin() as db:
        user = db.scalar(select(UserRecord).where(UserRecord.client_id == args.client_id.upper()))
        if not user or not user.is_active:
            raise SystemExit("No active application account found for that Client ID")
        user.role = "admin"
    print(f"Promoted application account {args.client_id.upper()} to admin")


if __name__ == "__main__":
    main()
