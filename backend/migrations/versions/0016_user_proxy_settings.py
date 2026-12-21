"""Add user_proxy_settings: each user's saved static-IP proxy, kept apart from broker sessions."""
from alembic import op
import sqlalchemy as sa

revision = "0016_user_proxy_settings"
down_revision = "0015_auto_strike_switches"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "user_proxy_settings" in set(sa.inspect(bind).get_table_names()):
        return
    op.create_table(
        "user_proxy_settings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
        sa.Column("encrypted_json", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", name="uq_user_proxy_settings_user"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if "user_proxy_settings" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("user_proxy_settings")
