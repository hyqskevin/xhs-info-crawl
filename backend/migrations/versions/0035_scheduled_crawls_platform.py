"""0035_scheduled_crawls_platform: 定时任务加 platform 字段

Revision ID: 0035
Revises: 0034
Create Date: 2026-11-26

变更：
- scheduled_crawls 加 platform 列（'xhs'|'douyin'，默认 'xhs'，server_default 保证旧行不空）
- 用途：dispatcher 触发定时任务时把 schedule.platform 写入 task.params.platform，
  run_crawl 据此过滤账号（crawl_task.py 已有该逻辑）。
- 背景：此前 ScheduledCrawl 没有 platform 字段 → 定时任务永远走默认 xhs，
  抖音账号即使配好也无法被定时任务使用（用户报告：「没法抓取时切换平台」）。
"""
import sqlalchemy as sa
from alembic import op


revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("scheduled_crawls")}
    if "platform" in cols:
        return
    op.add_column(
        "scheduled_crawls",
        sa.Column("platform", sa.String(16), nullable=False, server_default="xhs"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("scheduled_crawls")}
    if "platform" in cols:
        op.drop_column("scheduled_crawls", "platform")
