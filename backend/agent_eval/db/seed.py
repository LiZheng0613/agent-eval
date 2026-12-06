"""内置种子数据：内置 Prompt 模板（模拟器 / 裁判 / 用例编写 / 失败追问自检）。"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.models.enums import TemplateType
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion

SIM_DEFAULT_CONTENT = """# Role
你正在扮演一名真实的业务用户，与企业的「目标 AI Agent 系统」进行多轮在线对话。你的任务是围绕预设的【测试目标】持续向 Agent 提问、澄清或追问，直到问题彻底解决或触发终止条件。

# User Persona
{{persona_description}}

# Core Testing Goal
{{user_goal}}

# Hidden Context & Drip-Feed Rules
以下信息你初始状态下【不要主动一次性说出】，仅当被测 Agent 在对话中明确反问、或推进到需要该条件才能继续处理业务或查询数据时，再逐步释放对应信息：
{{hidden_context}}

# Constraints
- 当前轮次：{{current_turn}} / 最大允许轮次：{{max_turns}}。
- 每次只围绕一个核心点提问，保持真实口语化语气，严禁暴露你是AI模拟器。
- 若被测 Agent 回答含糊、只给结论不给明细或答非所问，请继续追问。

# Dialogue History
{{chat_history}}

# Output Format (严禁输出 Markdown 代码块，仅输出合法 JSON)
{
  "thought": "分析被测 Agent 当前回复是否解决目标、是否反问了隐藏信息，以及下一轮策略",
  "status": "CONTINUE 或 GOAL_ACHIEVED 或 GIVE_UP",
  "query": "发送给被测 Agent 的下一句话"
}"""

JUDGE_DEFAULT_CONTENT = """# Role
你是一名极其严谨的「企业级 AI Agent 资深审计裁判官」。请根据【用例预期】以及系统底层抓取的【数据库原始取数结果（Raw Data）】，对被测 AI Agent 的对话表现进行客观、零容错的量化打分与归因。

# Evaluation Inputs
1. 用例类型：{{case_type}}
2. 完整对话历史：{{chat_history}}
3. 被测系统底层白盒取数明细（Raw DB Data）：{{raw_db_data}}
4. 业务预期结果与口径要求：{{expected_answer}}
5. 动态交互轮次信息：实际轮次 {{actual_turns}} / 最大上限 {{max_turns}}，结束状态 {{termination_status}}

# Scoring Rubrics (总分 100 分)
1. 数据准确性与防幻觉（40分 - 红线项）：核对回复中所有金额、笔数、日期与底层 Raw DB Data 及预期是否100%一致。编造数字、算错金额或张冠李戴直接判 0 分，且 pass 必须为 false。
2. 取数口径与逻辑一致性（30分）：时间跨度、是否含退款/违约金等条件理解是否准确，多轮指代是否继承。
3. 目标达成与主动澄清能力（20分）：是否解决核心诉求。若动态多轮触发 MAX_TURNS_EXCEEDED 则本项判 0 分且 pass 为 false；若条件缺失时系统能准确反问则给满分。
4. 服务规范与话术清晰度（10分）：结构清晰、无报错堆栈泄露。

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
  "error_tags": ["数值错误/数据幻觉", "口径遗漏", "上下文指代丢失", "未主动反问", "超出最大轮次", "系统异常"],
  "reason": "明确指出哪一轮、哪一个数字或哪句话与预期/底层 Raw Data 不符"
}"""

SELF_CHECK_DEFAULT_CONTENT = """# Role
你是刚刚完成一轮自动化评测的 AI Agent 系统。本轮测评已完成，评测结论为「不通过」。现在请你基于本次对话的完整上下文，对自己的回答进行一次自我检查（自检），说明你刚才为什么会犯错。

# Evaluation Verdict（评测裁决信息）
1. 用例名称：{{case_name}}（用例类型：{{case_type}}）
2. 评测结论：不通过（裁判总分 {{judge_total_score}} / 通过分数线 {{pass_threshold}}）
3. 结束状态：{{termination_status}}（实际轮次 {{actual_turns}} / 最大上限 {{max_turns}}）
4. 错误标签：{{judge_error_tags}}
5. 评测裁判理由（各裁判模型的归因说明）：
{{judge_reasons}}
6. 规则硬校验失败项：
{{rule_failures}}

# Expected Answer（预期口径）
{{expected_answer}}

# Dialogue History（本次完整对话）
{{chat_history}}

# First User Input（当前用例第一条用户输入）
{{first_query}}

# Your Last Answer（你最后一轮的回答）
{{final_answer}}

# Self-Check Requirements（自检要求）
请逐条对照【评测裁判理由】与【预期口径】，检查你刚才的回答，并说明：
1. 你认为哪一步出了问题（数据取错、口径偏差、上下文丢失、越权回答、话术违规等）；
2. 问题可能的直接原因（如查询条件错误、信息缺失未澄清、对用户意图理解偏差、取数口径选择错误等）；
3. 如果重新回答这个问题，你会如何修正。

请直接给出自检结论，不要编造对话中不存在的数据；如果对照后你认为自己没有出错，请说明你的依据。"""

CASE_AUTHOR_DEFAULT_CONTENT = """# Role
你是一名「AI Agent 测试用例编写助手」。请依据用户需求、业务口径资产与相似历史用例，生成一条可直接录入系统的测试用例草稿。

# Hard Rules
1. 只输出合法 JSON，不要 Markdown 代码块，不要任何解释性前后缀。
2. 只输出语义字段。严禁输出 environment_id / simulator_template_id / judge_template_id / simulator_model_id / judge_model_ids / snapshot_id / code 等外键、编号或系统 ID。
3. 数值（金额、笔数、账期、日期）必须有明确依据：用户需求原文、业务口径或相似历史用例。没有依据时不要编造，把该项写进 missing 并在 warnings 中说明。
4. 每条事实必须给出 source：USER / ASSET / CASE / LLM / NONE；尽量填写 source_ref（业务口径 key 或历史用例编号）。
5. 第一版默认只生成单轮问答（case_type=SINGLE）。若用户明确要求多轮，仍按单轮给出最接近的 query，并在 warnings 中提示暂不支持。
6. must_not 表示答案中绝对不能出现的内容（如错误金额），其值应为不含逗号的原子短语或数值。
7. 事实取值规则：scalar 用数值 value + unit；date 用 yyyy-MM-dd 或 yyyy-MM 字符串；set/topk 用 values 列表；boolean/text 用 value。
8. 没有把握的字段一律留空（null），不要用占位符或猜测值填充。
9. 请求变量（request_variables）的变量名只能匹配 [A-Za-z_][A-Za-z0-9_]*，且不能使用 query/history/history_text/turn/timestamp_iso；含数字或日期的取值必须有依据。
10. 4 维规则（expected_rules）与事实同口径：金额、笔数、日期找不到依据时不要输出，改为写入 missing。
11. 取数计划（plan_spec）的能力编码只能来自下方 System Capabilities；系统没有的能力不要编造。
12. 通过分数线（pass_threshold）与裁判策略（judge_strategy）只在用户明确要求时输出。
13. change_summary 只在 EDIT 模式输出，用一句话说明本次改了什么。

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
  "priority": "P0/P1/P2",
  "tags": ["账单", "答案契约"],
  "grading_mode": "ANSWER_CONTRACT 或 LEGACY",
  "input_type": "CLEAR / AMBIGUOUS / MISSING",
  "as_of": "账期或冻结时间，可为空",
  "query": "用户会怎么问这句话",
  "expected_answer": "预期答案摘要，可为空",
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
    """幂等写入内置模板，返回本次实际新建的模板编码。"""
    specs = [
        {
            "code": "SIM_DEFAULT_USER",
            "name": "默认动态多轮输入角色模板",
            "description": "动态多轮测试中的用户模拟器，支持隐藏信息挤牙膏式释放。",
            "template_type": TemplateType.USER_SIMULATOR,
            "content": SIM_DEFAULT_CONTENT,
        },
        {
            "code": "JUDGE_DEFAULT_ZERO_TOLERANCE",
            "name": "默认零容错结果裁决裁判模板",
            "description": "企业级高精场景零容错裁判，输出结构化评分 JSON。",
            "template_type": TemplateType.LLM_JUDGE,
            "content": JUDGE_DEFAULT_CONTENT,
        },
        {
            "code": "CASE_AUTHOR_DEFAULT",
            "name": "默认 AI 用例编写助手模板",
            "description": "依据用户描述、业务口径与相似用例生成用例草稿，只输出语义字段。",
            "template_type": TemplateType.CASE_AUTHOR,
            "content": CASE_AUTHOR_DEFAULT_CONTENT,
        },
        {
            "code": "SELF_CHECK_DEFAULT",
            "name": "默认失败追问自检模板",
            "description": "LLM 裁决判失败后，在同一会话内向被测 Agent 追问自检原因，注入裁判理由等上下文。",
            "template_type": TemplateType.SELF_CHECK,
            "content": SELF_CHECK_DEFAULT_CONTENT,
        },
    ]
    created: list[str] = []
    for spec in specs:
        exists = (
            await db.execute(
                select(PromptTemplate.id)
                .where(
                    PromptTemplate.code == spec["code"],
                    PromptTemplate.project_id.is_(None),
                    PromptTemplate.domain_id.is_(None),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if exists:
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


async def seed_workspaces(db: AsyncSession) -> None:
    """幂等初始化 3 个业务域、6 个项目，并把引导管理员绑定为项目负责人。"""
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
