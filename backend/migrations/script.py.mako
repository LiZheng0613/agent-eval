"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}
"""

# ==============================================================================
# 强制规范（Multi-Tenant RLS）：
# 1. 任何新增业务表必须在同一迁移中明确归属层级：L1 全局 / L2 混合共享 / L3 强隔离；
# 2. L2 表必须新增可空 project_id（FK project.id, ondelete=CASCADE）；
#    L3 表必须新增 project_id NOT NULL，并建立以 project_id 为最左列的热路径索引；
# 3. L2/L3 表必须在同一迁移内调用 billing_qa/db/rls.py 的
#    enable_hybrid_rls / enable_strict_rls 开启 ENABLE + FORCE ROW LEVEL SECURITY；
# 4. 禁止在热发布迁移中 DROP COLUMN 或破坏性改列类型（Expand-and-Contract）。
#
# ------ 大表建索引 / 回填硬约束（R2 FINAL-36）------
# execution_record / turn_trace / judge_result / sys_audit_log / batch_task 等
# 大表上新建索引必须使用 CONCURRENTLY，避免锁表阻塞线上写入：
#
#     with op.get_context().autocommit_block():
#         op.create_index(
#             "ix_<table>_<cols>",
#             "<table>",
#             ["<col1>", "<col2>"],
#             unique=False,
#             postgresql_where=sa.text("status = 'QUEUED'"),   # 可选部分索引
#             postgresql_concurrently=True,
#         )
#
# * CONCURRENTLY 不能在事务内执行，必须包裹 autocommit_block()；
# * 删除索引同样使用 op.drop_index(..., postgresql_concurrently=True)；
# * 大表回填数据必须分批（按主键范围 / LIMIT 分批 UPDATE，每批 ≤ 5000 行并 sleep），
#   禁止单条 UPDATE 全表；回填期间避免长事务持有锁；
# * 新索引若已在 ORM __table_args__ 声明，须保证迁移与 ORM 一致（alembic check 零漂移）。
# ==============================================================================

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

revision: str = ${repr(up_revision)}
down_revision: str | None = ${repr(down_revision)}
branch_labels: str | Sequence[str] | None = ${repr(branch_labels)}
depends_on: str | Sequence[str] | None = ${repr(depends_on)}


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
