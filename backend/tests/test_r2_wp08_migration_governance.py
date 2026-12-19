"""R2-WP-08：迁移治理收口——线性单头、新迁移规范与大表建索引模板约束（FINAL-36）。"""

from __future__ import annotations

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from agent_eval.db.migrations import alembic_config

BACKEND_ROOT = Path(__file__).resolve().parents[1]
MAKO = BACKEND_ROOT / "migrations" / "script.py.mako"
NEW_MIGRATION = BACKEND_ROOT / "migrations" / "versions" / "c3f7a9e1d5b2_add_claim_queue_project_index.py"
# ARCH-001: single linear chain now extends c3f7a9e1d5b2 with e5f7a9c3b1d2
# ARCH-006: f6c2a8d4e1b9
# ARCH-007: g1a2b3c4d5e6 notification subscriptions
# ARCH-008: h3c4d5e6f7a8 environment / telemetry provider concurrency
# ARCH-009: i4d5e6f7a8b9 unified approvals
# AUDIT-037: j5e6f7a8b9c0 preset data refactor
# ARCH-010 v2: l7f8a9b0c1d2 case asset workbench v2
# R-02: n9h0i1j2k3l4 case recycle bin
# MCP reveal: o1j2k3l4m5n6 token ciphertext
# Triage: q3l4m5n6o7p8 / r4m5n6o7p8q9 处理视图索引
# ORM sync: s5n6o7p8q9r0 注释与 server default 对齐（alembic check 归零）
# Turn-level grading: t6o7p8q9r0s1 静态多轮逐轮判分列（turn_trace / judge_result）
HEAD_REVISION = "t6o7p8q9r0s1"
HEAD_PARENT = "s5n6o7p8q9r0"


def _script() -> ScriptDirectory:
    return ScriptDirectory.from_config(alembic_config())


def _single_head() -> str:
    """与 ``alembic heads`` 动态结果对齐的唯一线性 head。"""
    heads = _script().get_heads()
    assert len(heads) == 1, f"迁移链必须只有一个 head，实际: {heads}"
    return str(heads[0])


def test_alembic_has_single_linear_head() -> None:
    script = _script()
    # 常量必须与脚本目录的真实 head 一致，避免新增迁移后治理常量再次过期
    assert _single_head() == HEAD_REVISION
    assert script.get_heads() == [HEAD_REVISION]
    # 线性：从头往回走，每个 revision 恰好只有一个子节点
    head = script.get_revision(HEAD_REVISION)
    assert head.down_revision == HEAD_PARENT
    children: dict[str, list[str]] = {}
    for revision in script.walk_revisions():
        parents = revision.down_revision
        parents = parents if isinstance(parents, (list, tuple)) else ([parents] if parents else [])
        for parent in parents:
            children.setdefault(parent, []).append(revision.revision)
    assert all(len(child) == 1 for child in children.values()), "迁移链存在分叉"
    assert not children.get(HEAD_REVISION), "head must not have children"


def test_new_index_migration_follows_concurrently_rule() -> None:
    source = NEW_MIGRATION.read_text(encoding="utf-8")
    assert "with op.get_context().autocommit_block():" in source
    assert "postgresql_concurrently=True" in source
    # 先探测已存在再创建，幂等
    assert "pg_indexes" in source
    assert re.search(
        r"op\.create_index\(.*?postgresql_concurrently=True", source, flags=re.DOTALL
    ), "upgrade 建索引必须 CONCURRENTLY"
    assert re.search(
        r"op\.drop_index\(.*?postgresql_concurrently=True", source, flags=re.DOTALL
    ), "downgrade 删索引必须 CONCURRENTLY"


def test_mako_template_documents_big_table_index_rules() -> None:
    template = MAKO.read_text(encoding="utf-8")
    assert "FINAL-36" in template
    assert "postgresql_concurrently=True" in template
    assert "autocommit_block()" in template
    assert re.search(r"分批", template) and "5000" in template
    assert "alembic check" in template
    # 模板仍可被 alembic 解析（占位符完整）
    for placeholder in ("${message}", "${up_revision}", "${down_revision", "${create_date}"):
        assert placeholder in template
