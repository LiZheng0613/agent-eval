---
doc_id: ARCH-003
title: MCP 协议接入与工具编排架构设计
status: Accepted
version: 2.0.0
created: 2026-12-03
updated: 2026-12-05
scope: Backend / MCP / Security
---

# ARCH-003：MCP 协议接入与工具编排架构设计

> **传输协议**：MCP Streamable HTTP，`POST /mcp`，`stateless_http=True` + JSON 响应
> **能力规模**：基础 35 Tools / 9 Resources / 5 Prompts，经 [`ARCH-007`](007-notification-subscriptions-and-agent-loop.md) 与 [`ARCH-009`](009-unified-approval-and-asset-governance.md) 扩展至 **42 Tools / 11 Resources / 6 Prompts**（新增 `manage_approvals` 统一审批工具、`manage_notifications`、`manage_telemetry_provider` 等）
> **关联文档**：三类用户绑定型 MCP 令牌（`PROJECT` / `USER` / `GLOBAL`）的签发规则、实时权限交集与安全矩阵以 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 7 节为单一真相源；多租户 RLS 与容器部署见 [`ARCH-002`](002-multi-tenant-and-container-architecture.md)；移动端通知闭环见 [`ARCH-007`](007-notification-subscriptions-and-agent-loop.md)；统一审批工具 `manage_approvals` 与 `manage_case_flow` 职责切分见 [`ARCH-009`](009-unified-approval-and-asset-governance.md)。

---

## 1. 设计目标

- 让 Agent 通过 MCP 操作平台现有 REST 能力，不新增端口、不复制业务逻辑。
- 工具按业务域聚合，用 `action` 分发，避免 100+ REST 接口 1:1 暴露导致上下文膨胀。
- 所有工具返回结构化 `outputSchema` / `structuredContent`，大列表附带 ResourceLink。
- 生产环境强制用户绑定型 MCP 令牌（`PROJECT` / `USER` `ae_pat_*` 与仅限超管的 `GLOBAL` `ae_adm_*`），真实记录 `actor_id` 审计；严禁生产静态共享令牌或免密绕过。
- 读工具默认掩码密钥；删除、终止、清理、回滚等破坏性操作要求调用方先确认。

---

## 2. 架构

```text
OpenCode / MCP Client
        │  Authorization: Bearer ae_pat_... (PROJECT / USER)
        │             或 Bearer ae_adm_... (GLOBAL, SYSTEM_ADMIN only)
        │  [USER / GLOBAL 可选头] X-Project-Id / 工具参数 project_id
        ▼
FastAPI  /mcp  (FastMCP, stateless HTTP)
        │  实时解析：user_id + token_scope + project_id(可选) + scopes
        ▼
InternalBackendClient (httpx.ASGITransport)
        │  进程内调用 /api/v1，透传 Bearer 令牌与目标 X-Project-Id，无网络开销
        ▼
现有 REST API / 三层 RBAC / PostgreSQL RLS / Redis / Trace 存储
```

- MCP 路由直接挂在现有 FastAPI 应用上，由 `mcp/server.py` 的 `mount_mcp()` 完成。
- 生产环境一律透传调用方用户绑定令牌（`ae_pat_*` / `ae_adm_*`），**严禁遇 `401` 回退登录超管账号重试**；仅当显式开启 `MCP_ALLOW_DEV_BYPASS=true` 的本地开发模式才允许使用 `MCP_USERNAME` / `MCP_PASSWORD` 调试。
- 所有 MCP 工具调用落入 `sys_audit_log` 时以签发令牌的真实用户作为 `actor_id`，满足完整追责与离职即失效要求。

---

## 3. 鉴权与三类令牌隔离

### 3.1 生产模式（与 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 7 节对齐）

支持三类用户绑定型令牌（均只存 SHA-256 哈希，支持用户在界面 `MyMcpTokensModal` / `/api/v1/auth/tokens` 自助签发与吊销）：

| 令牌类型 (`token_scope`) | 前缀 | 适用主体 | 作用范围与权限边界 |
| :--- | :--- | :--- | :--- |
| **`PROJECT`** | `ae_pat_*` | 任意项目成员 / CI | 锁定单一 `project_id`；生效权限 = `实时项目成员权限 ∩ token_scopes`；访问平台管理面（`/users` `/roles` `/audit` `/workspaces` `/ops` `/grader`）一律返回 `403 MCP_PLATFORM_FORBIDDEN`。 |
| **`USER`** | `ae_pat_*` | 跨多项目成员 / 域主管 | 绑定个人身份、不锁死单项目；调用时通过 `X-Project-Id` 或工具参数指定目标项目，按 `用户在该项目的实时三层权限 ∩ token_scopes` 动态鉴权；同样禁止访问平台管理面（`403 MCP_PLATFORM_FORBIDDEN`）。 |
| **`GLOBAL`** | `ae_adm_*` | **仅限 `SYSTEM_ADMIN`** | 跨项目与平台管理面全能力；**强制非空显式 `scopes` + 强制设置过期时间（最长 90 天）**，禁止无期限签发；每次调用实时校验签发者仍持有活跃 `SYSTEM_ADMIN` 角色。 |

每次请求实时校验：
- 签发用户状态为 `ACTIVE`；
- 令牌未过期、未吊销（`revoked_at IS NULL`）；
- 目标项目与业务域处于启用状态（针对项目级调用），且用户仍具备有效项目/域成员角色；
- 成员被移出项目时同事务吊销其该项目 `PROJECT` 令牌；用户被停用或降级去超管时其 `USER` / `GLOBAL` 令牌实时失效。

### 3.2 开发兼容

- `MCP_ALLOW_DEV_BYPASS=true` 时，本地开发可跳过令牌校验（生产环境启动检查强制禁止开启）。
- `MCP_AUTH_TOKEN` 仅作为非生产环境的静态 Bearer 令牌；生产环境忽略该配置。
- 默认 `MCP_ALLOW_DEV_BYPASS=false`，避免误把全能力端点暴露到内网或公网。

### 3.3 Origin 与网络

- 浏览器 `Origin` 必须在 `CORS_ORIGINS` 白名单内，否则返回 `403 FORBIDDEN_ORIGIN`。
- 无 `Origin` 的 CLI Agent 放行。
- 生产建议只暴露在受控网络或反向代理之后，并启用 HTTPS。

---

## 4. 工具分组（35 个）

| 域 | 数量 | 文件 | 工具 |
| --- | :---: | --- | --- |
| 大盘与通知 | 4 | `mcp/tools/dashboard.py` | `get_dashboard_overview`、`compare_environments`、`get_fact_stats`、`list_notifications` |
| 用例资产 | 8 | `mcp/tools/cases.py` | `search_cases`、`get_case_detail`、`manage_case`、`manage_case_governance`、`get_case_revisions`、`get_case_trend_and_compare`、`debug_case_sandbox`、`import_or_export_cases` |
| 批量任务 | 6 | `mcp/tools/tasks.py` | `list_tasks`、`create_task`、`get_task_progress`、`get_task_failures`、`control_task`、`update_task_config` |
| 执行与导出 | 7 | `mcp/tools/executions.py` | `list_executions`、`get_execution_trace`、`get_execution_raw_excerpt`、`annotate_execution`、`export_results`、`get_task_failure_summary`、`get_task_export_info` |
| 环境/模型/Prompt | 4 | `mcp/tools/infra.py` | `manage_environment`、`manage_environment_variables_and_debug`、`manage_model`、`manage_prompt` |
| 口径/候选/取数/判分器 | 4 | `mcp/tools/ops.py` | `manage_caliber`、`manage_candidate`、`manage_capability_and_datasource`、`manage_grader` |
| 清理与访问审计 | 2 | `mcp/tools/admin.py` | `manage_maintenance`、`manage_access_and_audit` |

工具实现遵循：

- 读工具标注 `readOnly`；删除/清理/终止/回滚标注 `destructive`。
- 返回统一 `ok / data / error / hint` 结构，错误归一为 `BackendError`。
- 大列表与 Trace 返回 ResourceLink，避免一次塞满上下文。
- 原始报文读取默认 16 KB、UTF-8 安全截断、默认掩码敏感头。

---

## 5. Resources（9 个）

| URI | 类型 | 用途 |
| --- | --- | --- |
| `agent-eval://overview/dashboard` | 静态 | 平台质量总览 |
| `agent-eval://environments` | 静态 | 被测环境清单（脱敏） |
| `agent-eval://models` | 静态 | 模型注册清单（脱敏） |
| `agent-eval://prompts` | 静态 | Prompt 模板清单 |
| `agent-eval://calibers` | 静态 | 业务口径摘要 |
| `agent-eval://capabilities` | 静态 | 取数能力编码清单 |
| `agent-eval://cases/{case_id}` | 模板 | 用例详情与事实 |
| `agent-eval://tasks/{task_id}` | 模板 | 任务进度与指标 |
| `agent-eval://executions/{execution_id}/trace` | 模板 | 执行全链路 Trace |

---

## 6. Prompts（5 个）

| Prompt | 用途 |
| --- | --- |
| `diagnose_failed_execution` | 单笔失败根因分析 |
| `regression_release_report` | 回归发布门禁报告 |
| `author_and_debug_case` | 起草并沙盒验证用例 |
| `tune_prompt_and_verify` | Prompt 迭代调优与验证 |
| `ops_health_check` | 平台全量巡检 |

---

## 7. 配置项

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `MCP_ENABLED` | `true` | 是否挂载 `/mcp` |
| `MCP_PATH` | `/mcp` | Streamable HTTP 端点 |
| `MCP_AUTH_TOKEN` | 空 | 仅非生产环境静态 Bearer（生产忽略） |
| `MCP_ALLOW_DEV_BYPASS` | `false` | 本地开发跳过令牌校验（生产强制 `false`） |
| `MCP_USERNAME` / `MCP_PASSWORD` | 空 | 仅 `MCP_ALLOW_DEV_BYPASS=true` 本地调试登录账号，生产禁用 |
| `MCP_INTERNAL_TIMEOUT_SECONDS` | `120` | 内部 REST 超时 |
| `MCP_RAW_MAX_BYTES` | `16384` | 原始报文单次读取上限 |
| `MCP_DOWNLOAD_BASE_URL` | 空 | 导出下载链接基地址 |

---

## 8. 验证

```bash
cd backend
python scripts/mcp_selftest.py
pytest -q tests/test_mcp_http.py
```

重点校验：

- `tools/list` 返回 35 个工具，均带 `title`、`inputSchema`、`outputSchema`、`annotations`。
- `resources/list` 返回 9 个资源，`prompts/list` 返回 5 个 Prompt。
- 生产无令牌返回 `401`；非法/过期/已吊销令牌返回 `401`；`PROJECT` / `USER` 令牌访问平台管理面返回 `403 MCP_PLATFORM_FORBIDDEN`；`GLOBAL`（`ae_adm_*`）仅允许 `SYSTEM_ADMIN` 在显式 `scopes` 范围内调用平台管理面。
- 非法 Origin 返回 `403`；`POST /mcp` 不产生 `307`。
