"""User profile and recoverable vector indexing."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import DATETIME

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "agent_user_profile",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False, unique=True),
        sa.Column("profile_json", sa.JSON(), nullable=False),
        sa.Column("sources_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", DATETIME(fsp=3), nullable=False, server_default=sa.func.now(3)),
        sa.Column("updated_at", DATETIME(fsp=3), nullable=False, server_default=sa.func.now(3)),
    )
    table = "agent_memory"
    op.add_column(table, sa.Column("index_status", sa.String(16), nullable=False, server_default="PENDING"))
    op.add_column(table, sa.Column("index_version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column(table, sa.Column("index_retry_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column(table, sa.Column("next_retry_at", DATETIME(fsp=3)))
    op.execute("UPDATE agent_memory SET index_status = 'NOT_REQUIRED' "
               "WHERE status <> 'active' OR type <> 'FACT'")
    op.create_index("idx_memory_due", table, ["index_status", "next_retry_at", "id"])


def downgrade():
    op.drop_index("idx_memory_due", table_name="agent_memory")
    for column in ("index_status", "index_version", "index_retry_count", "next_retry_at"):
        op.drop_column("agent_memory", column)
    op.drop_table("agent_user_profile")
