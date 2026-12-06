"""5 个标准 QA 工作流 Prompt（User-controlled SOP 模板）。"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP


def register_prompts(mcp: FastMCP) -> None:
    @mcp.prompt(
        name="diagnose_failed_execution",
        title="单笔失败根因分析",
        description="按 Trace → 用例 → 趋势对比 → 口径的顺序定位单笔失败根因。",
    )
    def diagnose_failed_execution(execution_id: int) -> str:
        return f"""你是 AI Agent 质量分析专家，请对执行记录 {execution_id} 做根因分析。

请严格按以下步骤执行，并在每一步引用工具返回的关键证据：

1. 调用 `get_execution_trace(execution_id={execution_id})`，阅读逐轮对话、工具调用 SQL、规则校验、契约事实判分、多裁判结论与人工标注。
2. 若 Trace 中信息不足，调用 `get_execution_raw_excerpt(execution_id={execution_id})` 分页读取原始请求/响应报文（默认已掩码敏感信息）。
3. 调用 `get_case_detail(case_id=<Trace 中的 case_id>)`，核对用例期望、口径与事实定义。
4. 调用 `get_case_trend_and_compare(mode="executions", case_id=<case_id>, page_size=20)` 找到该用例最近一次 PASS 的执行，再用 `mode="compare"` 对比本次与最近 PASS 的差异。
5. 调用 `manage_caliber(action="list")` 核对相关业务口径是否有歧义或缺失。
6. 输出结论：问题归属（CASE / SYSTEM / ENVIRONMENT / DATA / PROMPT / UNKNOWN）、根因、证据链与修复建议。
7. 经我确认后，调用 `annotate_execution(execution_id={execution_id}, manual_issue_type=..., manual_root_cause=..., manual_note=...)` 登记结论。
"""

    @mcp.prompt(
        name="regression_release_report",
        title="回归发布门禁报告",
        description="基于批量任务结果生成发布门禁报告与放行建议。",
    )
    def regression_release_report(task_id: int) -> str:
        return f"""你是发布质量门禁评审专家，请针对批量任务 {task_id} 生成发布门禁报告。

步骤：

1. 调用 `get_task_progress(task_id={task_id}, include_runs=true)`，获取任务状态、通过率、P95、Token、ETA 与历次运行。
2. 调用 `get_task_failures(task_id={task_id}, include_borderline=true, page_size=50)`，聚合失败、异常、熔断与压线通过用例。
3. 从失败列表中选择影响最大的 Top 3，分别调用 `get_execution_trace(execution_id=...)` 抽查根因。
4. 输出报告，结构如下：
   - 结论：放行 / 有条件放行 / 阻塞
   - 核心指标：执行总数、通过率、失败数、压线数、P95、Token
   - 失败聚类：按问题归属与共同根因归类
   - 压线风险：得分接近阈值的用例清单
   - 建议动作：需要重跑的用例或需要修复的配置
5. 不要修改任何数据；如需重跑，先向我确认再调用 `control_task`。
"""

    @mcp.prompt(
        name="author_and_debug_case",
        title="起草并沙盒验证用例",
        description="从需求描述出发，借助口径/取数能力起草用例并沙盒试跑。",
    )
    def author_and_debug_case(requirement: str, environment_id: int | None = None) -> str:
        env_hint = (
            f"目标环境 environment_id={environment_id}。"
            if environment_id is not None
            else "未指定环境，请先询问或使用默认环境。"
        )
        return f"""你是 AI Agent 测试用例编写专家。请根据下面的需求起草一条可执行用例并完成沙盒验证。

需求描述：
{requirement}

{env_hint}

步骤：

1. 调用 `manage_caliber(action="list", keyword=<需求关键词>)` 查询相关业务口径。
2. 调用 `manage_capability_and_datasource(action="list_capabilities", is_active=true)` 查询可用取数能力。
3. 调用 `manage_case(action="ai_draft", payload={{"request": <需求描述>, "environment_id": <environment_id>, "mode": "CREATE"}})` 生成草稿。
4. 明确列出草稿中所有待确认的数值、日期、口径与期望答案，先向我确认。
5. 确认后调用 `manage_case(action="create", payload=<完整 CaseCreate>)` 创建用例。
6. 调用 `debug_case_sandbox(case_id=<新用例 ID>, environment_id=<environment_id>, draft=true)` 试跑；若失败，结合 `get_execution_trace` 迭代修正。
7. 如需补充事实取证，调用 `manage_capability_and_datasource(action="execute_evidence", capability_id=..., payload=...)`，再用 `manage_case_governance(action="verify_fact", ...)` 登记。
"""

    @mcp.prompt(
        name="tune_prompt_and_verify",
        title="Prompt 迭代调优与验证",
        description="围绕模板影响面与沙盒效果迭代 Prompt，并触发小批量回归验证。",
    )
    def tune_prompt_and_verify(template_id: int, sample_case_id: int) -> str:
        return f"""你是 Prompt 工程与质量验证专家，请对模板 {template_id} 做迭代调优并用样例用例 {sample_case_id} 验证。

步骤：

1. 调用 `manage_prompt(action="get", template_id={template_id})` 读取模板元信息与全部版本。
2. 调用 `manage_prompt(action="usage", template_id={template_id})` 查看引用影响面，列出受影响的用例。
3. 调用 `manage_prompt(action="sandbox", template_id={template_id}, payload={{"mode": "EXECUTION", "execution_id": <样例执行 ID>}})` 在不发布的前提下对比效果。
4. 基于沙盒结果提出具体修改建议（保留原有变量占位符），向我确认。
5. 确认后调用 `manage_prompt(action="create_version", template_id={template_id}, payload={{"content": <新内容>, "changelog": <变更说明>}})` 发布新版本。
6. 调用 `create_task(name=<调优验证>, case_ids=[{sample_case_id}], schedule_type="IMMEDIATE")` 触发单条验证，并用 `get_task_progress` 跟踪结果。
"""

    @mcp.prompt(
        name="triage_notification_alert",
        title="通知告警分流与闭环",
        description="根据 agent_hint 切换项目、拉取异常详情并向用户征求确认后执行修复/审批。",
    )
    def triage_notification_alert(delivery_id: int | None = None) -> str:
        target = f"通知 delivery_id={delivery_id}" if delivery_id else "最新一条未读通知"
        return f"""你是 AI Agent 质量助手，请处理 {target} 并完成闭环。

步骤：
1. 调用 `manage_notifications(action="inbox", unread_only=True, compact=True)` 读取脱敏摘要与 `agent_hint`。
2. 读取 `agent_hint.project_id` / `project_code`，后续所有项目级工具调用都显式传入这两个参数之一。
3. 按 `agent_hint.suggested_tools` 拉取详情（如 `get_task_failures`、`get_execution_trace`、`manage_case_flow(action="get_promotion_detail")`），只读取脱敏证据。
4. 先向用户汇报结论与影响范围；涉及审批 / 终止等破坏性动作时，先获取两阶段 `confirm_token` 预览，得到用户明确确认后再次调用。
5. 处理完成后调用 `manage_notifications(action="mark_read", delivery_id=...)` 消红点。
"""

    @mcp.prompt(
        name="ops_health_check",
        title="平台全量巡检",
        description="对大盘、环境、模型、通知、清理规模做一次平台级健康巡检。",
    )
    def ops_health_check(days: int = 7) -> str:
        return f"""你是平台运维巡检专家，请对企业级 AI Agent 自动化评测平台做一次全量健康巡检（时间窗 {days} 天）。

步骤：

1. 调用 `get_dashboard_overview(days={days})` 查看大盘通过率、趋势与契约事实。
2. 调用 `compare_environments(days={days})` 对比各环境通过率、TTFT、P95 与 Token。
3. 调用 `list_notifications(limit=20)` 查看平台告警与状态通知。
4. 调用 `manage_environment(action="list", is_active=true)`，对每个启用环境调用 `manage_environment(action="health_check", env_id=...)`。
5. 调用 `manage_model(action="list")`，对启用模型按需调用 `manage_model(action="test", model_id=...)`。
6. 调用 `manage_maintenance(action="preview_cleanup")` 查看待清理数据规模（不要执行清理）。
7. 输出健康报告：总体结论、异常项、风险等级与建议动作。若指标正常，明确说明无需干预。
"""


__all__ = ["register_prompts"]
