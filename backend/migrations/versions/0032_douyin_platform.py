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


def _existing_columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def _existing_indexes(bind, table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    # 幂等：0001 迁移用 Base.metadata.create_all 建表，用的是**当前**模型定义，
    # 因此全新库跑 0001 时 notes/xhs_accounts 已带 platform / media_url 列。
    # 无保护的 add_column 会抛 "duplicate column name"，导致打包版首次启动
    # 失败（2026-11-19 实测复现）。
    bind = op.get_bind()
    note_cols = _existing_columns(bind, "notes")
    if "platform" not in note_cols:
        op.add_column(
            "notes",
            sa.Column("platform", sa.String(16), nullable=False, server_default="xhs"),
        )
    if "ix_notes_platform" not in _existing_indexes(bind, "notes"):
        op.create_index("ix_notes_platform", "notes", ["platform"])
    if "platform" not in _existing_columns(bind, "xhs_accounts"):
        op.add_column(
            "xhs_accounts",
            sa.Column("platform", sa.String(16), nullable=False, server_default="xhs"),
        )
    # 抖音只取链接：视频/图片直链单独成列，便于查询与导出
    if "media_url" not in _existing_columns(bind, "notes"):
        op.add_column("notes", sa.Column("media_url", sa.Text(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    note_cols = _existing_columns(bind, "notes")
    if "media_url" in note_cols:
        op.drop_column("notes", "media_url")
    if "platform" in _existing_columns(bind, "xhs_accounts"):
        op.drop_column("xhs_accounts", "platform")
    if "ix_notes_platform" in _existing_indexes(bind, "notes"):
        op.drop_index("ix_notes_platform", table_name="notes")
    if "platform" in note_cols:
        op.drop_column("notes", "platform")
