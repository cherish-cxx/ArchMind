"""agent_context 重建为 Checkpoint 链（每轮一行 + parent 指针）

- 旧 `agent_context` 覆盖写形态直接删除（不迁移旧数据，用户已拍板）
- 新表复合主键 `(conversation_id, turn_no)`，`parent_turn_no` 指向上轮
  （NULL = 源头轮），`snapshot_source`/`snapshot_ts` 记录来源与时刻

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-15
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table("agent_context")
    op.create_table(
        "agent_context",
        sa.Column("conversation_id", sa.String(64), nullable=False),
        sa.Column("turn_no", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", sa.BigInteger(), nullable=False),
        sa.Column("parent_turn_no", sa.Integer(), nullable=True),
        sa.Column("snapshot_source", sa.String(16), nullable=False, server_default="input"),
        sa.Column("snapshot_ts", sa.String(32), nullable=False),
        sa.Column("state_json", sa.JSON(), nullable=False),
        sa.Column("model_version", sa.Integer(), nullable=False, server_default="2"),
        sa.PrimaryKeyConstraint(
            "conversation_id", "turn_no", name="pk_agent_context_conv_turn"
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["agent_conversation.id"], ondelete="CASCADE"
        ),
    )
    op.create_index(
        "idx_agent_context_owner",
        "agent_context",
        ["user_id", "project_id", "turn_no"],
    )


def downgrade() -> None:
    op.drop_index("idx_agent_context_owner", table_name="agent_context")
    op.drop_table("agent_context")
    op.create_table(
        "agent_context",
        sa.Column("conversation_id", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", sa.BigInteger(), nullable=False),
        sa.Column("state_json", sa.JSON(), nullable=False),
        sa.Column("model_version", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("updated_at", mysql.DATETIME(fsp=3), nullable=False,
                  server_default=sa.text("CURRENT_TIMESTAMP(3)")),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["agent_conversation.id"], ondelete="CASCADE"
        ),
    )
