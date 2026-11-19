"""0030_crawl_tasks_resume_state: 添加断点续跑状态字段。

新增 crawl_tasks.resume_state JSON 列，用于记录抓取进度：
- search_completed: 搜索阶段是否完成
- search_results: 搜索结果序列化（续跑时跳过搜索）
- bloggers/keywords: 博主/关键词粒度进度
- current_phase: 当前阶段（search/download/ocr/extract）
- staged_note_ids: 阶段1完成但未OCR的笔记ID列表

关联 spec: docs/superpowers/specs/2026-09-12-crawl-resume-checkpoint-design.md
"""
import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def _existing_columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    # 幂等：0001 迁移用 Base.metadata.create_all 建表，用的是**当前**模型定义，
    # 因此全新库跑 0001 时 crawl_tasks 已带 resume_state 列。无保护的
    # add_column 会抛 "duplicate column name: resume_state"，导致打包版首次
    # 启动失败（2026-11-19 实测复现）。
    bind = op.get_bind()
    if "resume_state" not in _existing_columns(bind, "crawl_tasks"):
        op.add_column(
            "crawl_tasks",
            sa.Column("resume_state", sa.JSON(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if "resume_state" in _existing_columns(bind, "crawl_tasks"):
        op.drop_column("crawl_tasks", "resume_state")
