"""Prompt 模板引用计数维护。"""

from __future__ import annotations

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.models.prompt_template import PromptTemplate
from billing_qa.models.test_case import TestCase


async def refresh_template_refs(db: AsyncSession) -> None:
    """刷新当前可见模板的引用计数（被已删除用例不计入）。

    引用计数是系统派生的维护字段：平台/业务域共享模板不属于当前阶段，
    普通项目上下文无权直接 UPDATE。这里在**同一事务内**临时打开
    ``app.bypass_rls`` 仅用于计数回写，随后立刻恢复原值，既不改变请求
    的安全上下文，也避免把共享模板 ORM 对象标脏而误触发租户守卫。
    """
    rows = (
        await db.execute(
            select(
                TestCase.simulator_template_id,
                TestCase.judge_template_id,
                func.count(TestCase.id),
            )
            .where(
                TestCase.deleted_at.is_(None),
                or_(
                    TestCase.simulator_template_id.is_not(None),
                    TestCase.judge_template_id.is_not(None),
                ),
            )
            .group_by(TestCase.simulator_template_id, TestCase.judge_template_id)
        )
    ).all()
    totals: dict[int, int] = {}
    for sim_id, judge_id, count in rows:
        for template_id in {sim_id, judge_id}:
            if template_id is not None:
                totals[int(template_id)] = totals.get(int(template_id), 0) + int(count)

    # 只需要 id 与 ref_count，列查询不会触发 versions 关系加载。
    templates = (
        await db.execute(
            select(PromptTemplate.id, PromptTemplate.ref_count)
        )
    ).all()
    changing = [
        (int(template_id), int(totals.get(int(template_id), 0)))
        for template_id, current in templates
        if int(current or 0) != int(totals.get(int(template_id), 0))
    ]
    if not changing:
        return

    bind = db.bind
    if bind is None or bind.dialect.name != "postgresql":
        for template_id, new_count in changing:
            template = await db.get(PromptTemplate, template_id)
            if template is not None:
                template.ref_count = new_count
        return

    previous = await db.scalar(text("SELECT current_setting('app.bypass_rls', true)"))
    restore = previous if previous in {"on", "off"} else "off"
    await db.execute(text("SELECT set_config('app.bypass_rls', 'on', true)"))
    try:
        for template_id, new_count in changing:
            await db.execute(
                update(PromptTemplate)
                .where(PromptTemplate.id == template_id)
                .values(ref_count=new_count)
                .execution_options(synchronize_session=False)
            )
    finally:
        await db.execute(
            text("SELECT set_config('app.bypass_rls', :value, true)"),
            {"value": restore},
        )
