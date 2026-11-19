"""0031_xhs_accounts_profile: 账号绑定 opencli profile（一对一）。

新增 xhs_accounts.profile 列（nullable，唯一索引）：
- 非空 = 显式绑定的 opencli Browser Bridge profile 名（contextId，如 dapsmxcw）；
- 空 = 未显式绑定，运行时回退 session_name 别名（--profile 接受别名）。
唯一索引用 op.create_index（SQLite ADD COLUMN 不支持列级 UNIQUE；多行 NULL 合法）。

关联 spec: docs/superpowers/specs/2026-09-12-account-profile-binding-design.md
"""
import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def _existing_columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def _existing_indexes(bind, table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    # 幂等：0001 迁移用 Base.metadata.create_all 建表，用的是**当前**模型定义，
    # 因此全新库跑 0001 时 xhs_accounts 已带 profile 列 + 唯一索引。
    # 无保护的 add_column 会抛 "duplicate column name: profile"，导致打包版
    # 首次启动失败（2026-11-19 实测复现）。
    bind = op.get_bind()
    if "profile" not in _existing_columns(bind, "xhs_accounts"):
        op.add_column(
            "xhs_accounts",
            sa.Column("profile", sa.String(length=64), nullable=True),
        )
    if "ix_xhs_accounts_profile" not in _existing_indexes(bind, "xhs_accounts"):
        op.create_index("ix_xhs_accounts_profile", "xhs_accounts", ["profile"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    if "ix_xhs_accounts_profile" in _existing_indexes(bind, "xhs_accounts"):
        op.drop_index("ix_xhs_accounts_profile", table_name="xhs_accounts")
    if "profile" in _existing_columns(bind, "xhs_accounts"):
        with op.batch_alter_table("xhs_accounts") as batch_op:
            batch_op.drop_column("profile")
