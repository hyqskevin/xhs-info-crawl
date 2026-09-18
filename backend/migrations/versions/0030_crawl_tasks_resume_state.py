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


def upgrade() -> None:
    op.add_column(
        "crawl_tasks",
        sa.Column("resume_state", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("crawl_tasks", "resume_state")
