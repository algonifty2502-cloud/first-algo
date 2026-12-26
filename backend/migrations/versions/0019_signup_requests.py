"""Add signup_requests: a new account waits here until the admin approves it."""
from alembic import op
import sqlalchemy as sa

revision = "0019_signup_requests"
down_revision = "0018_live_order_books"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "signup_requests" in set(sa.inspect(bind).get_table_names()):
        return
    op.create_table(
        "signup_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("full_name", sa.String(120), nullable=False),
        sa.Column("client_id", sa.String(30), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("password_hash", sa.String(512), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", sa.String(36), nullable=True),
        sa.CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="ck_signup_request_status"),
    )
    waiting = sa.text("status = 'pending'")
    op.create_index("uq_signup_pending_email", "signup_requests", ["email"], unique=True,
                    postgresql_where=waiting, sqlite_where=waiting)
    op.create_index("uq_signup_pending_client", "signup_requests", ["client_id"], unique=True,
                    postgresql_where=waiting, sqlite_where=waiting)


def downgrade() -> None:
    bind = op.get_bind()
    if "signup_requests" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("signup_requests")
