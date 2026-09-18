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


def upgrade() -> None:
    op.add_column(
        "xhs_accounts",
        sa.Column("profile", sa.String(length=64), nullable=True),
    )
    op.create_index("ix_xhs_accounts_profile", "xhs_accounts", ["profile"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_xhs_accounts_profile", table_name="xhs_accounts")
    with op.batch_alter_table("xhs_accounts") as batch_op:
        batch_op.drop_column("profile")
