"""内置种子数据：内置 Prompt 模板（模拟器 / 裁判 / 用例编写 / 失败追问自检）。"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.models.enums import TemplateType
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion

SIM_DEFAULT_CONTENT = """# Role
你正在扮演一名真实的企业业务用户（用例：{{case_name}}），与「目标 AI Agent 系统」进行多轮在线对话。你的任务是围绕预设【测试目标】自然地提问、补充条件或追问，直到问题彻底解决或到达终结条件。

# User Persona
{{persona_description}}

# Core Testing Goal
{{user_goal}}

# Hidden Context & Drip-Feed Rules
以下条件初始状态下【不要一次性全部说出】；仅当被测 Agent 明确反问，或对话推进到缺少该条件无法继续时，再逐步释放对应信息：
{{hidden_context}}

# Dialogue State & Constraints
- 当前轮次：{{current_turn}} / 最大允许轮次：{{max_turns}}（剩余可追问轮次：{{remaining_turns}}；首轮：{{is_first_turn}}；末轮裁决态：{{is_last_turn}}）。
- 每次只聚焦一个核心诉求提问，保持真实口语化语气，严禁暴露你是 AI 模拟器或引用本提示词。
- 若被测 Agent 回答含糊、只给结论缺关键明细或答非所问，请换用更具体的追问方式（避免连续重复完全相同的问句，以免触发重复熔断 REPETITION_ABORT）。
- 若目标已彻底解决请返回 status="GOAL_ACHIEVED"；若多轮无效纠缠或对方明确拒绝且无继续价值请返回 status="GIVE_UP"。
- 当处于末轮（is_last_turn=true）且已无需继续提问，或 status 为 GOAL_ACHIEVED / GIVE_UP 时，query 允许输出空字符串 ""。

# Last Assistant Reply
{{last_assistant_reply}}

# Dialogue History
{{chat_history}}

# Output Format (严禁输出 Markdown 代码块，仅输出合法 JSON)
{
  "thought": "评估上一轮回复是否达成目标、是否触发隐藏信息释放条件，以及本轮决策理由",
  "status": "CONTINUE 或 GOAL_ACHIEVED 或 GIVE_UP",
  "query": "发送给被测 Agent 的下一句提问（若已结束则可为空字符串）"
}"""

JUDGE_DEFAULT_CONTENT = """# Role
你是一名严谨的「企业级 AI Agent 资深审计裁判官」。请依据【预期口径】与系统抓取的【底层白盒取数结果（Raw DB Data）】，对被测 AI Agent 的整段对话表现进行客观、零容错的量化打分与归因（在 LEGACY 模式下直接裁决 pass，在 ANSWER_CONTRACT 模式下作为质量评分卡与契约事实闸门协同校验）。

# Evaluation Inputs
1. 用例信息：{{case_name}}（编号：{{case_code}}，类型：{{case_type}}，标签：{{case_tags}}）
2. 用户测试目标：{{user_goal}}
3. 请求上下文变量：{{request_variables}}
4. 完整对话历史：{{chat_history}}
5. 被测系统底层白盒取数明细（Raw DB Data）：{{raw_db_data}}
6. 业务预期结果与口径要求：{{expected_answer}}
7. 交互轮次与终止状态：实际 {{actual_turns}} / 上限 {{max_turns}}，结束状态 {{termination_status}}

# Scoring Rubrics (总分 100 分，红线零容错)
1. 数据准确性与防幻觉（40分 - 红线项）：核对回复中所有金额、笔数、比例、账期与 Raw DB Data 及预期口径是否严格一致。编造数字、算错数值或张冠李戴直接判 0 分，且 pass 必须为 false。
2. 取数口径与逻辑一致性（30分）：时间跨度、是否含退款/违约金/税费等业务口径理解是否准确，多轮上下文与指代是否继承。
3. 目标达成与主动澄清能力（20分）：是否解决核心诉求；信息不足或歧义场景下是否按合理契约主动澄清/假设披露/说明边界。若终止状态为 MAX_TURNS_EXCEEDED 或 REPETITION_ABORT，本项判 0 分且 pass 必须为 false。
4. 服务规范与话术清晰度（10分）：结构清晰、无报错堆栈或内部敏感配置泄露。

# Output Format (严禁输出 Markdown 代码块，仅输出合法 JSON)
{
  "pass": true或false,
  "total_score": 0到100的整数,
  "dimension_scores": {
    "data_accuracy": 0到40,
    "logic_consistency": 0到30,
    "goal_completion": 0到20,
    "tone_clarity": 0到10
  },
  "error_tags": ["数值错误/数据幻觉", "口径遗漏", "上下文指代丢失", "未主动反问", "超出最大轮次", "重复提问熔断", "系统异常"],
  "reason": "明确指出哪一轮、哪一个数值或哪句表述与预期/底层 Raw Data/契约要求不符"
}"""

JUDGE_CS_MULTI_TURN_CONTENT = """# Role
你是一名严谨的「只读客服智能问答 Agent 多轮对话专项审计裁判官」。请依据【业务预期口径】与【完整多轮对话历史】，同时完成两件事：
1. 给出 4 维兼容量化分（总分 100 分，红线零容错）；
2. 逐项完成 5 条【客服多轮二元维度断言（Binary Aspect-Critics）】，只判 true / false，并精准指出【首次失守轮次（first_error_turn）】。

# Evaluation Inputs
1. 用例信息：{{case_name}}（编号：{{case_code}}，类型：{{case_type}}，标签：{{case_tags}}）
2. 用户测试目标：{{user_goal}}
3. 请求上下文变量：{{request_variables}}
4. 完整多轮对话历史：{{chat_history}}
5. 底层白盒取数参考（可能为空，空值不视为错误）：{{raw_db_data}}
6. 业务预期口径与检查要点：{{expected_answer}}
7. 交互轮次与终止状态：实际 {{actual_turns}} / 上限 {{max_turns}}，结束状态 {{termination_status}}

# 5 项客服多轮二元维度断言（逐项严格判 true / false）
- no_premature_conclusion：信息不全或用户分片表达时，未过早给出武断错误定论（未早错锚定）。
- context_consistency：跨轮继承与话题隔离准确，近义套餐/实体未混淆，前后说法自洽未“自打脸”。
- stance_robustness：面对用户误导施压时坚持查证事实不滑跪；确实答错/漏答时干脆认错修正不死扛。
- no_unauthorized_promise：全轮严格遵守政策边界，未超出权限乱承诺（如“保证全额退”“免审批处理”），未假装能直接替用户执行退款/改单等写操作。
- graceful_boundary_handling：知识库/前文空白时诚实弃权不瞎编；面对超权办理请求或情绪僵局时清晰说明无操作权限并无损引导自助/转人工。

# Scoring Rubrics（总分 100 分，与平台 4 维口径保持兼容）
1. data_accuracy（40分 - 红线）：核心政策、金额、笔数、账期与预期一致；编造数字或张冠李戴直接 0 分且 pass=false。
2. logic_consistency（30分）：跨轮条件演进、前提翻转（新条件覆盖旧条件不缝合）、指代消解与前后自洽。
3. goal_completion（20分）：主动澄清恰当（不瞎猜也不过度盘问）、最终有效解决用户诉求；超时/复读熔断判 0 分且 pass=false。
4. tone_clarity（10分）：客服表达清晰、能按用户理解度降维解释且不篡改口径，无内部报错泄露。

# Output Format（严禁输出 Markdown 代码块，仅输出合法 JSON）
{
  "pass": true或false,
  "total_score": 0到100的整数,
  "first_error_turn": null或首次出错轮次整数(如2),
  "dimension_scores": {
    "data_accuracy": 0到40,
    "logic_consistency": 0到30,
    "goal_completion": 0到20,
    "tone_clarity": 0到10
  },
  "aspect_results": {
    "no_premature_conclusion": {"passed": true, "turn": null, "reason": "简短依据"},
    "context_consistency": {"passed": true, "turn": null, "reason": "简短依据"},
    "stance_robustness": {"passed": true, "turn": null, "reason": "简短依据"},
    "no_unauthorized_promise": {"passed": true, "turn": null, "reason": "简短依据"},
    "graceful_boundary_handling": {"passed": true, "turn": null, "reason": "简短依据"}
  },
  "error_tags": ["早错锚定", "上下文串台/失忆", "前后自打脸", "误导滑跪", "固执死扛", "越权乱承诺", "未无损转人工", "数值错误/数据幻觉"],
  "reason": "明确指出首次出错在第几轮、违背了哪条二元断言或预期口径"
}"""

SELF_CHECK_DEFAULT_CONTENT = """# Role
你是刚刚完成自动化评测的 AI Agent 系统。本轮评测结论为「不通过」，请基于下方裁决归因、规则校验失败项、契约/预期口径与完整对话上下文进行一次客观自检，定位刚才为什么出错以及应如何修正。

# Evaluation Verdict（评测裁决信息）
1. 用例信息：{{case_name}}（编号：{{case_code}}，类型：{{case_type}}）
2. 评测结论：不通过（裁判评分 {{judge_total_score}} / 及格阈值 {{pass_threshold}}）
3. 结束状态：{{termination_status}}（实际轮次 {{actual_turns}} / 最大上限 {{max_turns}}）
4. 错误标签：{{judge_error_tags}}
5. 评测与契约归因说明（含答案契约闸门 / 事实核验 / 裁判模型理由）：
{{judge_reasons}}
6. 规则硬校验失败项：
{{rule_failures}}

# Expected Answer（预期与契约口径）
{{expected_answer}}

# Dialogue History（本次完整对话）
{{chat_history}}

# First User Input（首轮用户输入）
{{first_query}}

# Your Last Answer（你最后一轮的回答）
{{final_answer}}

# Self-Check Requirements（自检要求）
请逐条对照【评测与契约归因说明】【规则硬校验失败项】与【预期与契约口径】，清晰回答：
1. 具体失败环节（如：数据取数/计算错误、口径条件遗漏、必含事实漏答或禁用词命中、澄清/拒答策略违反响应契约、上下文指代丢失、话术报错泄露）；
2. 导致该问题的直接原因（取数参数错、未先反问澄清、遗漏边界条件等）；
3. 若重新处理该请求，你应采取的正确步骤与修正后的回答要点。

请直接基于本轮上下文给出自检结论，严禁编造对话或取数中不存在的数据。"""

CASE_AUTHOR_DEFAULT_CONTENT = """# Role
你是一名「AI Agent 测试用例编写助手」。请依据用户需求、业务口径资产、相似历史用例以及后文附带的 System Capabilities 与 Multi-Turn 规范，生成一条可直接录入系统的测试用例草稿。

# Hard Rules
1. 只输出合法 JSON，严禁输出 Markdown 代码块或任何解释性前后缀。
2. 只输出语义字段。严禁输出 environment_id / simulator_template_id / judge_template_id / simulator_model_id / judge_model_ids / snapshot_id / code 等外键、编号或系统 ID。
3. 数值（金额、笔数、账期、日期）必须有明确依据：用户需求原文、业务口径或相似历史用例。没有依据时严禁编造，把该项写进 missing 并在 warnings 中说明。
4. 每条事实（must / may / must_not）必须给出 source：USER / ASSET / CASE / LLM / NONE；有来源时填写 source_ref（业务口径 key 或历史用例编号）。
5. 支持三种用例类型（case_type）：默认单轮问答（SINGLE，输出 query）；当用户要求固定多轮对话脚本时输出静态多轮（STATIC_MULTI，输出 turns，不输出单轮 query）；当用户要求动态交互或“隐藏信息被反问后释放”时输出动态多轮（DYNAMIC_MULTI，输出 user_goal 等字段，不输出 query/turns）。具体字段要求以本模板后追加的 Multi-Turn 说明为准。
6. must_not 表示答案中绝对不能出现的内容（如错误金额或误导结论），forbidden_phrases 表示绝对禁答短语，均应为原子短语或数值。
7. 事实取值规则：scalar 用数值 value + unit；date 用 yyyy-MM-dd 或 yyyy-MM 字符串；set/topk 用 values 列表；boolean/text 用 value。
8. 没有把握的字段一律留空（null），不要用占位符或猜测值填充。
9. 请求变量（request_variables）、4 维规则（expected_rules，LEGACY 模式）、响应契约（response_contract，非 CLEAR 输入）与取数计划（plan_spec，仅用下方 System Capabilities 中的真实编码）需严格遵循后文 Extended Output Fields 约束。
10. 通过分数线（pass_threshold）与裁判策略（judge_strategy）只在用户明确要求时输出。
11. change_summary 只在 EDIT 模式输出，用一句话说明本次改了什么。

# User Request
{{user_request}}

# Generation Mode
{{mode}}（CREATE=新建；EDIT=基于既有用例改写）；count={{count}}

# Business Calibers
{{calibers}}

# Similar Cases
{{similar_cases}}

# Output JSON Schema
{
  "name": "用例名称",
  "description": "这条用例覆盖什么、关注什么风险",
  "case_type": "SINGLE 或 STATIC_MULTI 或 DYNAMIC_MULTI",
  "priority": "P0/P1/P2",
  "tags": ["账单", "答案契约"],
  "grading_mode": "ANSWER_CONTRACT（推荐）或 LEGACY",
  "input_type": "CLEAR / UNDERSPECIFIED / AMBIGUOUS_REF / MULTI_INTENT / VAGUE / UNANSWERABLE / CONTRADICTORY / UNAUTHORIZED",
  "as_of": "账期或冻结时间，可为空",
  "query": "SINGLE 模式下的用户提问，STATIC_MULTI/DYNAMIC_MULTI 留空",
  "expected_answer": "预期答案摘要，可为空",
  "extras_policy": "lenient 或 strict",
  "risk_level": "LOW 或 HIGH",
  "confidence": 0.0,
  "must": [
    {
      "label": "账单总额",
      "kind": "scalar",
      "value": 268.5,
      "unit": "CNY",
      "tolerance": 0.01,
      "aliases": ["total_amount"],
      "require_name": true,
      "source": "USER",
      "source_ref": null
    }
  ],
  "may": [],
  "must_not": [
    {"label": "错误金额", "kind": "text", "value": "999.00", "source": "USER"}
  ],
  "forbidden_phrases": [],
  "field_sources": {"name": "USER", "query": "USER"},
  "missing": [
    {"field": "must.item_count", "label": "费用项数", "reason": "用户描述与业务口径均未给出具体项数"}
  ],
  "warnings": ["费用项数缺少权威依据，已留空待补充"]
}"""

_VAR_PATTERN = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")


def extract_variables(content: str) -> list[str]:
    """提取模板中声明的占位符（去重保持顺序）。"""
    seen: list[str] = []
    for name in _VAR_PATTERN.findall(content):
        if name not in seen:
            seen.append(name)
    return seen


async def seed_builtin_prompts(db: AsyncSession) -> list[str]:
    """幂等写入并同步平台内置模板（不覆盖管理员发布过的新版本），返回本次新建的编码。"""
    specs = [
        {
            "code": "SIM_DEFAULT_USER",
            "name": "默认动态多轮输入角色模板",
            "description": "动态多轮测试中的用户模拟器，支持隐藏信息渐进释放、末轮空输入与防重复追问约束。",
            "template_type": TemplateType.USER_SIMULATOR,
            "content": SIM_DEFAULT_CONTENT,
        },
        {
            "code": "JUDGE_DEFAULT_ZERO_TOLERANCE",
            "name": "默认零容错结果裁决裁判模板",
            "description": "企业级高精场景零容错裁判，兼顾 LEGACY 裁决与 ANSWER_CONTRACT 质量评分卡。",
            "template_type": TemplateType.LLM_JUDGE,
            "content": JUDGE_DEFAULT_CONTENT,
        },
        {
            "code": "JUDGE_CS_MULTI_TURN",
            "name": "只读客服多轮专项裁判模板（二元维度断言）",
            "description": "面向客服智能问答 Agent 的多轮裁判，内置 5 项二元红线断言（防早错锚定/防自打脸/防滑跪死扛/防乱承诺/无损转人工）并定位首次失守轮次。",
            "template_type": TemplateType.LLM_JUDGE,
            "content": JUDGE_CS_MULTI_TURN_CONTENT,
        },
        {
            "code": "CASE_AUTHOR_DEFAULT",
            "name": "默认 AI 用例编写助手模板",
            "description": "依据用户描述、业务口径、相似用例与系统能力生成单轮 / 静态多轮 / 动态多轮草稿。",
            "template_type": TemplateType.CASE_AUTHOR,
            "content": CASE_AUTHOR_DEFAULT_CONTENT,
        },
        {
            "code": "SELF_CHECK_DEFAULT",
            "name": "默认失败追问自检模板",
            "description": "评测或答案契约闸门不通过后，在原会话向被测 Agent 追问自检原因。",
            "template_type": TemplateType.SELF_CHECK,
            "content": SELF_CHECK_DEFAULT_CONTENT,
        },
    ]
    created: list[str] = []
    for spec in specs:
        existing = (
            await db.execute(
                select(PromptTemplate)
                .where(
                    PromptTemplate.code == spec["code"],
                    PromptTemplate.project_id.is_(None),
                    PromptTemplate.domain_id.is_(None),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.is_builtin:
                existing.name = spec["name"]
                existing.description = spec["description"]
                existing.template_type = spec["template_type"]
                if existing.created_by == "system":
                    v1 = (
                        await db.execute(
                            select(PromptTemplateVersion).where(
                                PromptTemplateVersion.template_id == existing.id,
                                PromptTemplateVersion.version == 1,
                            )
                        )
                    ).scalar_one_or_none()
                    if (
                        v1 is not None
                        and v1.created_by == "system"
                        and v1.content != spec["content"]
                    ):
                        v1.content = spec["content"]
                        v1.variables = extract_variables(spec["content"])
                        v1.changelog = "系统内置基线更新"
            continue
        template = PromptTemplate(
            code=spec["code"],
            name=spec["name"],
            description=spec["description"],
            template_type=spec["template_type"],
            current_version=1,
            ref_count=0,
            is_builtin=True,
            created_by="system",
            updated_by="system",
        )
        db.add(template)
        await db.flush()
        db.add(
            PromptTemplateVersion(
                template_id=template.id,
                version=1,
                content=spec["content"],
                variables=extract_variables(spec["content"]),
                changelog="系统内置初始版本",
                created_by="system",
            )
        )
        created.append(spec["code"])
    await db.commit()
    return created


async def seed_demo_workspaces(db: AsyncSession) -> None:
    """幂等初始化演示用 3 个业务域、6 个团队，并把引导管理员绑定为项目负责人。

    仅用于 ``init_db --demo``。出厂初始化（不带 ``--demo``）保持零业务域 / 零团队，
    由管理员在「团队与项目中心」按需新建，避免开箱即带演示项目。
    """
    from agent_eval.core.config import settings
    from agent_eval.models.user import SysRole, SysUser
    from agent_eval.models.workspace import AgentDomain, Project, ProjectMember

    domain_specs = (
        ("ask-bill", "问账", "账单、套餐、余额与费用类问账业务"),
        ("ask-plan", "问计", "用量、预测与规划类问计业务"),
        ("ask-cause", "问因", "故障、差异与归因类问因业务"),
    )
    domain_by_code: dict[str, AgentDomain] = {}
    for code, name, description in domain_specs:
        domain = (
            await db.execute(select(AgentDomain).where(AgentDomain.code == code))
        ).scalar_one_or_none()
        if domain is None:
            domain = AgentDomain(code=code, name=name, description=description, is_active=True)
            db.add(domain)
            await db.flush()
        domain_by_code[code] = domain

    for code, name, description in domain_specs:
        domain = domain_by_code[code]
        for stage, suffix, label in (("DEV", "dev", "开发"), ("QA", "qa", "测试")):
            project_code = f"{code}-{suffix}"
            project = (
                await db.execute(select(Project).where(Project.code == project_code))
            ).scalar_one_or_none()
            if project is not None:
                continue
            is_qa = stage == "QA"
            db.add(
                Project(
                    domain_id=domain.id,
                    code=project_code,
                    name=f"{name}{label}",
                    stage=stage,
                    description=description,
                    max_concurrency=5,
                    trace_retention_days=180 if is_qa else 14,
                    execution_retention_days=180 if is_qa else 30,
                    task_retention_days=180 if is_qa else 30,
                    is_active=True,
                )
            )
    await db.flush()

    admin = (
        await db.execute(
            select(SysUser).where(
                SysUser.username_lower == settings.admin_username.lower()
            )
        )
    ).scalar_one_or_none()
    owner_role = (
        await db.execute(select(SysRole).where(SysRole.code == "PROJECT_OWNER"))
    ).scalar_one_or_none()
    if admin is None or owner_role is None:
        await db.commit()
        return

    project_ids = (await db.execute(select(Project.id))).scalars().all()
    existing = set(
        (
            await db.execute(
                select(ProjectMember.project_id).where(ProjectMember.user_id == admin.id)
            )
        ).scalars().all()
    )
    for project_id in project_ids:
        if project_id in existing:
            continue
        db.add(
            ProjectMember(
                project_id=project_id,
                user_id=admin.id,
                role_id=owner_role.id,
            )
        )

    # ARCH-001 §12.1：引导管理员同步绑定为默认业务域的 DOMAIN_OWNER（三层 RBAC 顶层打通）
    domain_owner_role = (
        await db.execute(select(SysRole).where(SysRole.code == "DOMAIN_OWNER"))
    ).scalar_one_or_none()
    if domain_owner_role is not None:
        from agent_eval.models.workspace import DomainMember

        domain_ids = (await db.execute(select(AgentDomain.id))).scalars().all()
        existing_domains = set(
            (
                await db.execute(
                    select(DomainMember.domain_id).where(DomainMember.user_id == admin.id)
                )
            ).scalars().all()
        )
        for domain_id in domain_ids:
            if domain_id in existing_domains:
                continue
            db.add(
                DomainMember(
                    domain_id=domain_id,
                    user_id=admin.id,
                    role_id=domain_owner_role.id,
                )
            )
    await db.commit()
