---
doc_id: GUIDE-005
title: 演示数据集说明（三业务域 · 六项目 · 全链路质量治理）
status: Accepted
version: 2.0.0
created: 2026-12-03
updated: 2026-12-06
scope: Demo / Mock / QA / Telemetry
---

# GUIDE-005：演示数据集说明（三业务域 · 六项目 · 全链路质量治理）

本演示库围绕「某大型电信运营商 AI Agent 质量治理中心」构建，同时治理 3 条核心对话式
AI Agent 业务线，覆盖 `ARCH-001`（三层 RBAC / L2 三级共享 / 自助入驻）、`ARCH-002`
（多租户与项目阶段）、`ARCH-003`（MCP 安全令牌）、`ARCH-004`（数据保留清理）、
`ARCH-006`（多步鉴权与 Telemetry 回填）、`ARCH-007`（通知订阅矩阵）全部能力。

| 业务域 | DEV 项目 | QA 项目 | 业务口径 |
| --- | --- | --- | --- |
| `ask-bill` 问账 | `ask-bill-dev` | `ask-bill-qa` | 账单、套餐、offer、余额、欠费、漫游、增值、宽带、发票、积分 |
| `ask-plan` 问计 | `ask-plan-dev` | `ask-plan-qa` | 近三月用量趋势、套餐升档/降档、超套成本、漫游资费规划 |
| `ask-cause` 问因 | `ask-cause-dev` | `ask-cause-qa` | 账单突增归因、欠费停机根因、扣费争议多轮核查 |

> 所有执行记录、轮次轨迹、裁判明细、事实判分、自检与 Telemetry 多轨数据，均由真实
> `CaseExecutor` 调用本地 Mock（8001/8002/8003）生成；种子脚本不构造任何判分字段。

## 1. 生成与重置

```powershell
cd backend

# 1) 彻底清空旧 Demo（含冷盘 Trace / 读缓存）并重建 3 域 6 项目全景数据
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

### 1.1 破坏性操作防护

- `APP_ENV=production` 下 `--demo` 与 `--reset` 均被 `guard_destructive_init` 硬拒绝；
- 非交互终端执行 `--reset` 必须显式 `--force-reset`，交互终端需人工确认（默认取消）；
- `--reset` 在 `open_bypass_session()`（`app.bypass_rls=on`）下按外键拓扑逆序清空：
  执行/诊断链、用例/流转链、资产/环境链、通知/运维链、协同/入驻链；
- 同时清理 `trace_storage_dir` 下全部 `.json.zst` / `.journal.json.zst` 冷盘文件
  （保留目录与权限），Redis/Valkey 可用时清理 `agenteval:*` 读缓存前缀；
- 保留系统基座：`alembic_version`、70 条 `sys_permission`、11 个内置 `sys_role`、
  4 套内置平台 `prompt_template`（v1，回放后会补 v2）、`admin`（`admin123`，
  `must_change_password=False`）。

## 2. 三层 RBAC 演示账号

演示账号默认不强制改密；可用 `DEMO_ACCOUNTS_PASSWORD` 统一覆盖全部演示账号口令。

### 2.1 平台层

| 账号 | 默认口令 | 平台角色 | 用途 |
| --- | --- | --- | --- |
| `admin` | `admin123` | `SYSTEM_ADMIN` | 平台超级管理员，全功能演示 |
| `platform_auditor` | `Auditor#12345` | `PLATFORM_AUDITOR` | 全平台只读审计与配置查看 |
| `newcomer_demo` | `Newcomer#12345` | `PLATFORM_MEMBER` | 无域/项目身份，演示 `/onboarding` 入驻全流程 |

### 2.2 业务域层

| 账号 | 默认口令 | 域 / 角色 | 说明 |
| --- | --- | --- | --- |
| `bill_director` | `Director#12345` | `ask-bill` / `DOMAIN_OWNER` | 问账域负责人，`/domains` 晋级总览与审批 |
| `bill_qa_lead` | `QaLead#12345` | `ask-bill` / `DOMAIN_QA_LEAD` | QA 拥有者 + DEV 观察者 |
| `bill_dev_lead` | `DevLead#12345` | `ask-bill` / `DOMAIN_DEV_LEAD` | DEV 拥有者 + QA 观察者 |
| `plan_owner` | `PlanOwner#12345` | `ask-plan` / `DOMAIN_OWNER` | 问计域负责人 |
| `cause_viewer` | `CauseViewer#12345` | `ask-cause` / `DOMAIN_VIEWER` | 问因域观察者 |

### 2.3 项目层（兼容旧账号名）

| 账号 | 默认口令 | 主要项目角色 | 说明 |
| --- | --- | --- | --- |
| `qa_owner` | `CaseOwner#12345` | `ask-bill-qa` OWNER / `ask-bill-dev` MAINTAINER | 执行、调试、批量任务、流转发起 |
| `qa_reviewer` | `Reviewer#12345` | `ask-bill-qa` MAINTAINER / `ask-cause-qa` 自定义 `CUSTOM_TRIAGE_ANALYST` | 审核、冻结、回滚、资产维护 |
| `qa_runner` | `Runner#12345` | `ask-bill-qa` / `ask-plan-qa` / `ask-cause-dev` RUNNER | 执行任务、查看 Trace、导出结果 |
| `qa_viewer` | `Viewer#12345` | `ask-bill-qa` / `ask-cause-qa` VIEWER | 只读看板、用例、Trace |
| `qa_locked` | `Locked#12345` | `ask-bill-dev` VIEWER | `LOCKED`，`locked_until=2027-12-31 09:00` |
| `qa_disabled` | `Disabled#12345` | `ask-bill-dev` RUNNER | `DISABLED`，演示停用账号无法登录 |

此外还写入 4 条邀请码（有效项目码 `BILLQA2026`、有效域码 `BILLDEV2026`、已用尽
`EXHAUSTED2026`、已吊销 `REVOKED2026`；库内仅存 SHA-256 与 4 位前缀）、5 条
入域/晋升申请（`PROJECT`/`DOMAIN` × `JOIN`/`UPGRADE`，含 `PENDING`/`APPROVED`/`REJECTED`）
以及 2 条域注册申请（`ask-ops` 待审批、`ask-data` 已驳回）。

## 3. L2 资产三级共享

| 资产 | PLATFORM | DOMAIN | STAGE |
| --- | --- | --- | --- |
| `model_config` | `MOCK-SIM` / `MOCK-JUDGE` / `MOCK-JUDGE-2` / `MOCK-AUTHOR` | `BILL-JUDGE-STRICT` / `PLAN-ADVISOR` / `CAUSE-ANALYST` | `BILL-DEV-EXP`（已弃用）/ `PLAN-DEV-EXP` |
| `prompt_template` | 4 套内置（v1 + 关键模板 v2） | 问账/问计/问因域级裁判 Prompt（`forked_from_id`；问计域默认停用待启用） | `BILL_DEV_DRAFT_JUDGE` DEV 私有草稿 |
| `caliber` | 金额精度 / 日期格式 / 隐私红线 + 问账通用口径 | 各域专属口径（账单、offer、性价比、归因优先级） | `ask-bill-dev` / `ask-bill-qa` / `ask-plan-*` / `ask-cause-*` 私有口径 |
| `data_source` | `MOCK-CYPHER-TOOL`（启用）/ `MOCK-CYPHER-LEGACY`（停用） | `BILL-CYPHER-DS` / `PLAN-CYPHER-DS` / `CAUSE-CYPHER-DS` | 同编码阶段覆盖（DEV/QA 各一套） |
| `capability` | 14 条问账能力（含 `DRAFT` / `DEPRECATED`） | 问计 3 条、问因 4 条、问账 2 条 | 14 条阶段能力（同 key 就近路由） |
| `telemetry_provider` | `TELEM-PLATFORM` | `TELEM-BILL` / `TELEM-PLAN` / `TELEM-CAUSE` / `TELEM-CAUSE-PARTIAL` / `TELEM-CAUSE-FAILED`（不可达异常样例） | — |

## 4. 环境与协议

| 项目 | 环境 | 协议 / 说明 |
| --- | --- | --- |
| `ask-bill-dev` | `QA-MOCK` | SSE 流式 |
| | `QA-MOCK-JSON` | 非流式真实 Agent 报文（Basic + `conversationId` + 首轮空 `sessionid`），68 条 ACTIVE 用例默认绑定 |
| | `QA-MOCK-OFFLINE` | 已停用，演示 BUSINESS 错误且不自动重试 |
| | `BILL-DEV-PERSONAL-1` | PERSONAL，`share_template_in_domain=True`，两步鉴权 + CookieJar + Telemetry |
| | `BILL-DEV-PERSONAL-2` | PERSONAL，`is_archived=True`、`last_used_at` 40 天前 |
| | `BILL-DEV-AUTHCHAIN` | ARCH-006：登录换票写 Cookie → 创建会话提取 `conversationId`，绑定 Telemetry |
| `ask-bill-qa` | `BILL-QA-AGENT` | 非流式 Agent 报文，`allow_dev_debug=True`，绑定 Telemetry |
| | `BILL-QA-SSE` | SSE 流式，用于环境对比调试 |
| | `BILL-QA-OFFLINE` | 已停用 |
| `ask-plan-dev` | `PLAN-DEV-MOCK` / `PLAN-DEV-OFFLINE` | 规划 Agent / 停用样例 |
| `ask-plan-qa` | `PLAN-QA-MOCK` / `PLAN-QA-SSE` / `PLAN-QA-OFFLINE` | 非流式 / 流式对比 / 停用 |
| `ask-cause-dev` | `CAUSE-DEV-MOCK` / `CAUSE-DEV-OFFLINE` | 多步归因取数 |
| `ask-cause-qa` | `CAUSE-QA-MOCK` | 同步+异步双轨 Telemetry，产出 `ENRICHED` |
| | `CAUSE-QA-PARTIAL` | 异步详情端点不可达，产出 `PARTIAL` |
| | `CAUSE-QA-FAILED` | Provider 地址不可达，重试耗尽后 `FAILED` |
| | `CAUSE-QA-NO-TELEM` | 未绑定 Provider，产出 `NONE` |
| | `CAUSE-QA-OFFLINE` | 已停用 |

所有环境密码、变量密文、模型 API Key、Telemetry 鉴权密文、通知通道密钥均经 Fernet
`encrypt_value` 加密落库；PAT / 邀请码仅存 SHA-256 哈希与脱敏前缀。

## 5. 用例矩阵与流转

| 项目 | 用例数 | 层级 |
| --- | --- | --- |
| `ask-bill-dev` | 72 | `DEV_WORKING`（69 ACTIVE + 2 DRAFT + 1 DISABLED） |
| `ask-bill-qa` | 12 | `QA_BASELINE` 8 + `QA_GOLDEN` 4 |
| `ask-plan-dev` | 8 | `DEV_WORKING`（7 ACTIVE + 1 DRAFT） |
| `ask-plan-qa` | 9 | `QA_BASELINE` 7 + `QA_GOLDEN` 2 |
| `ask-cause-dev` | 8 | `DEV_WORKING`（7 ACTIVE + 1 DRAFT） |
| `ask-cause-qa` | 9 | `QA_BASELINE` 7 + `QA_GOLDEN` 2 |

用例形态覆盖 `SINGLE` / `STATIC_MULTI`（含 `fail_fast`）/ `DYNAMIC_MULTI`
（`GOAL_ACHIEVED` / `MAX_TURNS_EXCEEDED` / `REPETITION_ABORT` / `GIVE_UP`）；
判分模式覆盖 `LEGACY`（4 维 + 规则硬校验 + AVG/VETO）与 `ANSWER_CONTRACT`
（安全/行为/事实/扩展四道闸门、名称-数值绑定、`strict/lenient`、`lucky_pass`）；
8 种 `InputType` 全部落地。版本演进：`DEMO-SINGLE-001` 与 `PLAN-SINGLE-001`
均具备 `CREATE → UPDATE → ROLLBACK` 完整历史。

统一审批单（`approval_request`，详见 `ARCH-009`）覆盖：

- `CASE_PROMOTION`（`DEV_TO_QA`）：`APPROVED` 3 / `PENDING` 2 / `CHANGES_REQUESTED` 1 /
  `REJECTED` 1 / `FAILED_PRECONDITION` 1 / `WITHDRAWN` 1；
- `CASE_TRANSFER`（`QA_TO_DEV`）：2 条，其中 1 条携带真实 `FAIL` 执行的 `attached_trace_uid`，
  另 1 条由 `case_candidate` 坏例转交 `source_candidate_id`；
- 资产 / 环境 / 入组 / 新域 / 自助注册审批样例：覆盖 `ASSET_PUBLISH`、`ENV_SHARE_IN_PROJECT`、`JOIN_PROJECT`、`DOMAIN_REGISTRATION`、`USER_REGISTRATION`；
- `case_candidate` 覆盖 `NEW` / `TRIAGED` / `PROMOTED` / `REJECTED`，跨
  `ask-bill-qa` / `ask-bill-dev` / `ask-plan-qa` / `ask-cause-qa`。

## 6. 真实执行、冷热 Trace 与 Telemetry

`seed_demo_history.py` 在 6 个项目上下文内真实调用 `CaseExecutor`，生成：

- 近 6 天时间分布的全量回归、单轮契约、动态多轮、DEV 小批量任务；
- 中断待续做 `ABORTED` 任务（可点「续做」）、在途慢响应取消 `ABORTED` 执行；
- 错误策略：LLM 5xx → `attempt_no=2` + `source=RETRY` + `CaseRetryRequest`；
  BUSINESS 已停用环境不重试；
- 草稿沙箱 `source=SANDBOX` 试跑、SSE 对比 `source=DEBUG` 调试执行；
- `enable_self_check=True` 任务产出 `DONE` / `ERROR` / `SKIPPED` 自检结论；
- 定时计划组：`DAILY` / `WEEKLY` 停在「已停止」，`SCHEDULED` 远期等待触发；
- 人工定责：`SYSTEM` / `DATA` / `PROMPT` / `CASE` / `ENVIRONMENT` 五类标记；
- Telemetry 四态：`ENRICHED`（含 `session_sync` + `detail_async` 双轨写入
  `.json.zst`）、`PARTIAL`、`FAILED`、`NONE`。

冷盘路径为
`{trace_storage_dir}/{domain}/{stage}/p_{project_id}/{YYYY-MM}/t_{task_id}/exec_{id}.json.zst`；
`TelemetryTrackPanel` 直接读取其中 `turns.*.telemetry_tracks`，无需再次请求外部系统。

本次实库重建基线（与 `backend/.env` 指向的本地库一致）：

- 21 条任务：13 `COMPLETED`、7 `ABORTED`（含续做/在途终止/已停止计划）、1 `SCHEDULED`；
- 221 条执行：182 `PASS` / 26 `FAIL` / 8 `ERROR` / 2 `MAX_TURNS_EXCEEDED` /
  2 `REPETITION_ABORT` / 1 `ABORTED`；来源 196 `BATCH`、21 `DEBUG`、3 `SANDBOX`、1 `RETRY`；
- 252 条轮次、224 条裁判明细、266 条事实级判分、1 条 `CaseRetryRequest`、221 个冷盘文件；
- Telemetry 四态：179 `ENRICHED` / 16 `PARTIAL` / 4 `FAILED` / 22 `NONE`。

## 7. 通知、清理与审计

- `notification_preference` 覆盖 admin / 域负责人 / QA 主管 / DEV 主管 / 执行者 / 维护者，
  含 1 个开启 `quiet_hours` + `external_push_enabled` 的样例；
- `notification_channel`：1 个启用且 `last_test_status="OK"` 的 `GENERIC_WEBHOOK`，
  1 个停用且测试失败样例；`signing_secret_encrypted` / `bearer_token_encrypted` 加密；
- `notification_subscription` 覆盖 `INBOX` / `WEBSOCKET` / `CHANNEL` 与
  `ALL_ACCESSIBLE` / `DOMAIN` / `PROJECT` / `OWN_ONLY`，含
  `quality.pass_rate_drop` 阈值 `{"pass_rate_below": 90}`；
- `notification_event` / `notification_delivery` 与真实任务、流转单、Telemetry
  失败、安全事件关联，`agent_hint_json` 指向真实 `task_id` / `execution_id` /
  `promotion_id`；收件箱同时有已读/未读，外部投递覆盖 `SENT` / `FAILED` /
  `SKIPPED_QUIET` / `DEAD`；
- `maintenance_run`：`ask-bill-dev` / `ask-bill-qa` / `ask-plan-qa` 的 `DRY_RUN`
  与真实完成记录；`sys_audit_log` 覆盖登录、角色变更、入驻审批、域注册、环境探活、
  能力认证、用例流转、PAT 签发/吊销、通知通道变更、数据清理，无 `PYTEST` 噪音。

## 8. 推荐演示走查路线

1. `admin` 登录：总览大盘 → 三业务域趋势 / P95 / Run 对比 → 环境对比；
2. `bill_director`：`/domains` 查看问账域总览，在 `/approvals` 统一审批中心处理 `PENDING` 审批单（用例晋级、资产发布、入组申请）；
3. `bill_qa_lead`：QA 基线 / 黄金盲测（DEV 不可见）、失败追问自检、人工定责；
4. `bill_dev_lead`：DEV 个人环境、ARCH-006 多步鉴权环境、草稿生态与本域协作；
5. `qa_owner`：批量任务、续做、重试、草稿沙箱、通知订阅与外部通道；
6. `qa_reviewer`：用例版本 `CREATE → UPDATE → ROLLBACK`、自定义 `CUSTOM_TRIAGE_ANALYST` 角色；
7. `newcomer_demo`：`/onboarding` 填邀请码 / 提交加入申请 / 申请注册 `ask-ops` 域；
8. `platform_auditor`：审计日志、PAT 治理（有效 / 过期 / 吊销）、维护清理记录；
9. `cause_viewer`：问因域 Trace 页查看 `TelemetryTrackPanel` 双轨调用链；
10. 退出登录，用 `qa_locked` / `qa_disabled` 验证锁定与停用账号拦截。

## 9. 验证命令

```powershell
cd backend
ruff check .
alembic current
pytest -q
pytest -q -m postgres_rls
python scripts/e2e_smoke.py
python scripts/mcp_selftest.py
```

> 说明：Mock 均在本机回环地址，脚本会在导入 `settings` 前注入
> `SSRF_ALLOWLIST_CIDRS=127.0.0.0/8,::1/128` 与 `SSRF_ALLOWLIST_HOSTS=localhost`；
> 测试账号使用低权限 `agenteval_app` 连接串验证真实 `FORCE RLS`。
