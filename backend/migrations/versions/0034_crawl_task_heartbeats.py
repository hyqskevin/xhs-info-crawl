"""0034_crawl_task_heartbeats: 新增抓取任务心跳表（孤儿任务判定依据）

Revision ID: 0034
Revises: 0033
Create Date: 2026-11-12

变更：
- 新建 crawl_task_heartbeats 表：task_id 主键 + run_token + beat_at + updated_at
- 用途：celery worker 重启/崩溃后，crawl_tasks 里会残留 status='RUNNING' 的孤儿任务。
  执行期由守护线程周期写心跳；'RUNNING' 且心跳超时 → 判定孤儿 → 自动回收重跑。

关联实现：backend/app/services/orphan_watchdog.py
"""
import sqlalchemy as sa
from alembic import op


revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "crawl_task_heartbeats" in tables:
        return
    op.create_table(
        "crawl_task_heartbeats",
        sa.Column("task_id", sa.Integer(), primary_key=True),
        sa.Column("run_token", sa.String(36), nullable=True),
        sa.Column("beat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_crawl_task_heartbeats_run_token",
        "crawl_task_heartbeats",
        ["run_token"],
    )
    op.create_index(
        "ix_crawl_task_heartbeats_beat_at",
        "crawl_task_heartbeats",
        ["beat_at"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "crawl_task_heartbeats" not in tables:
        return
    op.drop_index("ix_crawl_task_heartbeats_beat_at", table_name="crawl_task_heartbeats")
    op.drop_index("ix_crawl_task_heartbeats_run_token", table_name="crawl_task_heartbeats")
    op.drop_table("crawl_task_heartbeats")
