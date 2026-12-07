---
doc_id: FEATURE-08
title: 演示数据集与内置 Mock 走查指南
status: Accepted
version: 2.1.0
updated: 2026-12-07
scope: Demo / Mock / QA / Telemetry / Unified Approvals
---

# 08 · 演示数据集与内置 Mock 走查指南

演示库围绕「大型电信运营商 AI Agent 质量治理中心」构建，完整覆盖 3 业务域 × 6 项目、三层 RBAC、L2 共享资产、统一审批中心（`approval_request`）、多步鉴权链、Telemetry 四态回填、答案契约判分与通知订阅矩阵。所有执行、轮次轨迹、裁判明细、事实判分、自检与 Telemetry 多轨数据均由真实 `CaseExecutor` 调用本地 Mock 生成。

| 业务域 | DEV 项目 | QA 项目 | 业务场景 |
| :--- | :--- | :--- | :--- |
| `ask-bill` 问账 | `ask-bill-dev` | `ask-bill-qa` | 账单、套餐、offer、余额、欠费、漫游、增值、宽带、发票、积分 |
| `ask-plan` 问计 | `ask-plan-dev` | `ask-plan-qa` | 近三月用量趋势、套餐升档/降档、超套成本、漫游资费规划 |
| `ask-cause` 问因 | `ask-cause-dev` | `ask-cause-qa` | 账单突增归因、欠费停机根因、扣费争议多轮核查 |

---

## 1. 一键重置与真实回放命令

```powershell
cd backend

# 1) 清空旧 Demo（含冷盘 Trace 与读缓存）并重建 3 域 6 项目全景数据
python -m agent_eval.db.init_db --demo --reset --force-reset

# 2) 启动 3 套内置 Mock（LLM 8001 / 被测 Agent 8002 / 取数执行器 8003）
python -m uvicorn mock_servers.llm_api:app --host 127.0.0.1 --port 8001
python -m uvicorn mock_servers.target_api:app --host 127.0.0.1 --port 8002
python -m uvicorn mock_servers.capability_api:app --host 127.0.0.1 --port 8003

# 3) 真实引擎回放：批量任务 / 续做 / 重试 / 在途终止 / 定时计划 / 自检 / Telemetry 四态
python scripts/seed_demo_history.py

# 4) 补环境对比调试执行（非流式 Agent vs SSE 流式）
python scripts/seed_environment_runs.py --project-code ask-bill-qa --env-code BILL-QA-SSE
python scripts/seed_environment_runs.py --project-code ask-plan-qa --env-code PLAN-QA-SSE
```

**破坏性操作防护**：`APP_ENV=production` 硬拒绝 `--demo` / `--reset`；非交互终端执行 `--reset` 必须显式 `--force-reset`；重置保留 `alembic_version`、70 项内置权限、11 个内置角色、4 套平台 Prompt 模板与 `admin` 账号。

---

## 2. 三层 RBAC 演示账号矩阵

可通过 `DEMO_ACCOUNTS_PASSWORD` 统一覆盖演示账号密码（默认不强制改密）：

| 层级 | 账号 | 默认口令 | 角色与主要权限 | 演示用途 |
| :--- | :--- | :--- | :--- | :--- |
| **平台** | `admin` | `admin123` | `SYSTEM_ADMIN` | 全平台超管与平台级审批 |
| **平台** | `platform_auditor` | `Auditor#12345` | `PLATFORM_AUDITOR` | 全平台只读审计与运维观测 |
| **平台** | `newcomer_demo` | `Newcomer#12345` | `PLATFORM_MEMBER` | 零项目用户，演示 `/onboarding` 入驻与 `/approvals` 本人申请 |
| **业务域** | `bill_director` | `Director#12345` | `ask-bill` `DOMAIN_OWNER` | `/domains` 多项目总览、`/approvals` 统一审批 |
| **业务域** | `bill_qa_lead` | `QaLead#12345` | `ask-bill` `DOMAIN_QA_LEAD` | QA 全权（含 `QA_GOLDEN` 盲测）、域资产维护、DEV 只读 |
| **业务域** | `bill_dev_lead` | `DevLead#12345` | `ask-bill` `DOMAIN_DEV_LEAD` | DEV 全权（多步鉴权环境/草稿）、QA 只读 |
| **业务域** | `plan_owner` | `PlanOwner#12345` | `ask-plan` `DOMAIN_OWNER` | 问计域负责人 |
| **业务域** | `cause_viewer` | `CauseViewer#12345` | `ask-cause` `DOMAIN_VIEWER` | 问因域只读与 `TelemetryTrackPanel` 排查 |
| **项目** | `qa_owner` | `CaseOwner#12345` | `ask-bill-qa` OWNER / `ask-bill-dev` MAINTAINER | 批量任务、续做、沙盒调试、通知订阅与外部通道 |
| **项目** | `qa_reviewer` | `Reviewer#12345` | `ask-bill-qa` MAINTAINER / `ask-cause-qa` 自定义 `CUSTOM_TRIAGE_ANALYST` | 审核、冻结、回滚、自定义角色演示 |
| **项目** | `qa_runner` | `Runner#12345` | `ask-bill-qa` / `ask-plan-qa` / `ask-cause-dev` RUNNER | 任务执行、Trace 查看、导出与流转提单 |
| **项目** | `qa_viewer` | `Viewer#12345` | `ask-bill-qa` / `ask-cause-qa` VIEWER | 只读观察者 |
| **异常态** | `qa_locked` / `qa_disabled` | `Locked#12345` / `Disabled#12345` | `LOCKED` / `DISABLED` | 登录拦截与安全审计演示 |

- **邀请码样例**：有效项目码 `BILLQA2026`、有效域码 `BILLDEV2026`、已用尽 `EXHAUSTED2026`、已吊销 `REVOKED2026`；
- **统一审批单样例（`approval_request`）**：覆盖 `CASE_PROMOTION`（`APPROVED/PENDING/CHANGES_REQUESTED/REJECTED/FAILED_PRECONDITION/WITHDRAWN`）、`CASE_TRANSFER`（含附带失败 Trace 与候选坏例转交）、`ASSET_PUBLISH`、`ENV_SHARE_IN_PROJECT`、`JOIN_PROJECT`、`JOIN_DOMAIN`、`UPGRADE_*`、`DOMAIN_REGISTRATION`（`ask-ops` 待审 / `ask-data` 驳回）与 `USER_REGISTRATION`。

---

## 3. 演示数据覆盖与走查路线

### 3.1 覆盖矩阵
- **L2 三级资产**：`model_config` / `prompt_template` / `caliber` / `data_source` / `capability` / `telemetry_provider` 均覆盖 `PLATFORM`、`DOMAIN`、`STAGE` 与停用/废弃态；
- **执行环境**：覆盖非流式真实 Agent 协议（`QA-MOCK-JSON`）、SSE 流式（`BILL-QA-SSE`）、`PERSONAL` 共享模板与自动归档样例、多步鉴权链 + `CookieJar`（`BILL-DEV-AUTHCHAIN`）、QA `allow_dev_debug=True`（`BILL-QA-AGENT`）以及 Telemetry 四态环境（`CAUSE-QA-MOCK` `ENRICHED` / `CAUSE-QA-PARTIAL` / `CAUSE-QA-FAILED` / `CAUSE-QA-NO-TELEM`）；
- **用例与执行**：6 项目共 118 条用例（含 `SINGLE` / `STATIC_MULTI` / `DYNAMIC_MULTI`、`LEGACY` / `ANSWER_CONTRACT`、8 种 `InputType`、`QA_BASELINE` / `QA_GOLDEN`、完整版本回滚历史）；回放生成 `BATCH/DEBUG/SANDBOX/RETRY` 执行、中断续做、失败重试、追问自检、5 类人工定责、通知投递与清理审计记录。

### 3.2 推荐 10 步走查与验证命令

1. `admin`：大盘趋势与环境对比 → `/approvals` 处理平台级审批；
2. `bill_director`：`/domains` 多项目总览 → `/approvals` 审批用例晋级、资产发布与入组单；
3. `bill_qa_lead`：`QA_GOLDEN` 黄金盲测、失败追问自检与人工定责；
4. `bill_dev_lead`：DEV 个人环境、多步鉴权链与同域 QA 代理单条调试；
5. `qa_owner`：批量任务续做/重试、个人中心 `/me` 通知订阅矩阵与 Webhook 通道；
6. `qa_reviewer`：用例版本回滚与自定义角色权限演示；
7. `newcomer_demo`：`/onboarding` 邀请码加入 / 提入组单 / 申请新业务域；
8. `platform_auditor`：全平台审计日志、PAT 治理与数据清理运行记录；
9. `cause_viewer`：Trace 详情页 `TelemetryTrackPanel` 双轨调用链与 SQL/Cypher 结果表；
10. `qa_locked` / `qa_disabled`：验证锁定与停用拦截。

```powershell
cd backend
ruff check .
alembic current
pytest -q
pytest -q -m postgres_rls
python scripts/e2e_smoke.py
python scripts/mcp_selftest.py
```

> Mock 位于 `127.0.0.1`，脚本自动注入回环 SSRF 白名单；验证 RLS 时使用低权限 `agenteval_app` / `billingqa_app` 连接串。
