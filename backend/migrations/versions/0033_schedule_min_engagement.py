"""0033_schedule_min_engagement: scheduled_crawls 加最低点赞收藏阈值列

- scheduled_crawls: 新增 min_likes (Integer, default 0) + min_favorites (Integer, default 0)
- 0 = 不限（沿用组配置的阈值）；>0 = 任务级阈值，与组阈值取更严格者（max）

关联 spec: docs/superpowers/specs/2026-11-10-schedule-min-engagement-design.md
"""
import sqlalchemy as sa
from alembic import op


revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def _existing_columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    cols = _existing_columns(bind, "scheduled_crawls")
    if "min_likes" not in cols:
        op.add_column(
            "scheduled_crawls",
            sa.Column("min_likes", sa.Integer(), nullable=False, server_default="0"),
        )
    if "min_favorites" not in cols:
        op.add_column(
            "scheduled_crawls",
            sa.Column("min_favorites", sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    cols = _existing_columns(bind, "scheduled_crawls")
    for col in ("min_favorites", "min_likes"):
        if col in cols:
            op.drop_column("scheduled_crawls", col)
