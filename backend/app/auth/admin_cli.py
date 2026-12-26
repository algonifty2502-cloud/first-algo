"""Make an account an admin, or create a new admin account, after an explicit operator action.

An existing account is only promoted. For a new one the name, email and password are asked for in the
terminal: the password is typed by its owner, is not shown and is stored only as a hash.
"""
import argparse
from getpass import getpass

from pydantic import ValidationError
from sqlalchemy import or_, select

from app.auth.models import SignupRequestRecord, UserRecord
from app.auth.routes import SignUpBody, hasher
from app.db import SessionLocal


def _new_admin(db, client_id: str) -> UserRecord:
    print(f"No account with client ID {client_id} yet. Enter its details.")
    full_name, email = input("Full name: "), input("Email: ")
    password = getpass("Password (at least 12 characters, not shown): ")
    if password != getpass("The same password again: "):
        raise SystemExit("The passwords do not match. Nothing was changed.")
    try:
        body = SignUpBody(full_name=full_name, client_id=client_id, email=email.strip(), password=password)
    except ValidationError as exc:
        problems = "; ".join(f"{e['loc'][-1]}: {e['msg']}" for e in exc.errors(include_input=False))
        raise SystemExit(f"{problems}. Nothing was changed.") from None
    address = str(body.email).lower()
    if db.scalar(select(UserRecord.id).where(UserRecord.email == address)):
        raise SystemExit("Another account already uses this email. Nothing was changed.")
    for request in db.scalars(select(SignupRequestRecord).where(
            SignupRequestRecord.status == "pending",
            or_(SignupRequestRecord.email == address, SignupRequestRecord.client_id == client_id))):
        request.status = "rejected"  # the account made here takes its place
    user = UserRecord(full_name=body.full_name, client_id=client_id, email=address,
                      password_hash=hasher.hash(body.password), is_active=True, is_email_verified=False, role="admin")
    db.add(user)
    return user


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Make a dashboard account an admin, or create a new admin account")
    parser.add_argument("client_id", help="Application Client ID (not the broker account ID)")
    client_id = parser.parse_args(argv).client_id.strip().upper()
    with SessionLocal.begin() as db:
        user = db.scalar(select(UserRecord).where(UserRecord.client_id == client_id))
        if user is None:
            _new_admin(db, client_id)
        elif not user.is_active:
            raise SystemExit("This account is blocked. Nothing was changed.")
        else:
            user.role = "admin"
    print(f"{client_id} is an admin now. Sign in with this client ID.")


if __name__ == "__main__":
    main()
