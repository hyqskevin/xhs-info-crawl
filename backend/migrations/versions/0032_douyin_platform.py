"""add platform fields for douyin expansion

Revision ID: 0032_douyin_platform
Revises: 0031_xhs_accounts_profile
Create Date: 2026-11-05

变更：
- notes 加 platform 列（'xhs'|'douyin'，默认 'xhs'，server_default 保证旧行不空）
- crawl_tasks.params JSON 内约定 platform 键（无需 DDL）
- xhs_accounts 加 platform 列（'xhs'|'douyin'，默认 'xhs'；抖音账号复用同表，
  session_name/profile/cdp_port 语义不变，登录通道换 douyin 命令族）
"""
from alembic import op
import sqlalchemy as sa

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "notes",
        sa.Column("platform", sa.String(16), nullable=False, server_default="xhs"),
    )
    op.create_index("ix_notes_platform", "notes", ["platform"])
    op.add_column(
        "xhs_accounts",
        sa.Column("platform", sa.String(16), nullable=False, server_default="xhs"),
    )
    # 抖音只取链接：视频/图片直链单独成列，便于查询与导出
    op.add_column("notes", sa.Column("media_url", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("notes", "media_url")
    op.drop_column("xhs_accounts", "platform")
    op.drop_index("ix_notes_platform", table_name="notes")
    op.drop_column("notes", "platform")
