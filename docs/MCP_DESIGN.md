# MCP 接入设计

> 状态：与当前代码对齐（代码基线 `8252c95`）
>
> 传输：MCP Streamable HTTP，`POST /mcp`，`stateless_http=True` + JSON 响应
>
> 规模：**35 Tools / 9 Resources / 5 Prompts**
>
> 多租户、PAT 与项目隔离的完整架构见 [`MULTI_TENANT_AND_CONTAINER_DESIGN.md`](MULTI_TENANT_AND_CONTAINER_DESIGN.md) 第 5.3 节。

---

## 1. 设计目标

- 让 Agent 通过 MCP 操作平台现有 REST 能力，不新增端口、不复制业务逻辑。
- 工具按业务域聚合，用 `action` 分发，避免 100+ REST 接口 1:1 暴露导致上下文膨胀。
- 所有工具返回结构化 `outputSchema` / `structuredContent`，大列表附带 ResourceLink。
- 生产环境强制项目级 PAT；PAT 只在该项目内生效，不能触碰平台管理面。
- 读工具默认掩码密钥；删除、终止、清理、回滚等破坏性操作要求调用方先确认。

---

## 2. 架构

```text
OpenCode / MCP Client
        │  Authorization: Bearer bqb_pat_...
        ▼
FastAPI  /mcp  (FastMCP, stateless HTTP)
        │  PAT 解析：user_id + project_id + scopes
        ▼
InternalBackendClient (httpx.ASGITransport)
        │  进程内调用 /api/v1，无网络开销
        ▼
现有 REST API / PostgreSQL RLS / Redis / Trace 存储
```

- MCP 路由直接挂在现有 FastAPI 应用上，由 `mcp/server.py` 的 `mount_mcp()` 完成。
- 有 PAT 时，内部客户端直接以 PAT 作为 `Authorization: Bearer` 并注入 `X-Project-Id`；只有无 PAT 的开发 bypass 模式才用 `MCP_USERNAME` / `MCP_PASSWORD` 登录获取后端 JWT。
- `TODO(security)` 注释仍保留在 `mcp/server.py` / `mcp/client.py`，用于提示后续 OAuth 2.1 演进，但**生产 PAT 校验已经生效**。

---

## 3. 鉴权与项目隔离

### 3.1 生产模式

- 必须携带 `Authorization: Bearer bqb_pat_...`。
- PAT 只存 SHA-256 哈希；每次请求实时校验：
  - 用户状态 `ACTIVE`
  - PAT 未过期、未吊销
  - 项目与业务域处于启用状态
  - 用户仍是该项目成员且项目角色启用
- 成员被移除或项目角色被撤销后，PAT 立即失效。
- PAT 永远不具备平台管理员身份；`/users`、`/roles`、`/audit`、`/workspaces`、`/ops`、`/grader` 等平台管理面返回 `403 MCP_PLATFORM_FORBIDDEN`。

### 3.2 开发兼容

- `MCP_ALLOW_DEV_BYPASS=true` 时，本地开发可跳过 PAT。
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
| `billing-qa://overview/dashboard` | 静态 | 平台质量总览 |
| `billing-qa://environments` | 静态 | 被测环境清单（脱敏） |
| `billing-qa://models` | 静态 | 模型注册清单（脱敏） |
| `billing-qa://prompts` | 静态 | Prompt 模板清单 |
| `billing-qa://calibers` | 静态 | 业务口径摘要 |
| `billing-qa://capabilities` | 静态 | 取数能力编码清单 |
| `billing-qa://cases/{case_id}` | 模板 | 用例详情与事实 |
| `billing-qa://tasks/{task_id}` | 模板 | 任务进度与指标 |
| `billing-qa://executions/{execution_id}/trace` | 模板 | 执行全链路 Trace |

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
| `MCP_AUTH_TOKEN` | 空 | 仅非生产环境静态 Bearer |
| `MCP_ALLOW_DEV_BYPASS` | `false` | 本地开发跳过 PAT |
| `MCP_USERNAME` / `MCP_PASSWORD` | 空 | 内部客户端登录账号；留空回退管理员 |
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
- 生产无 PAT 返回 401；非法 PAT 返回 401；Platform 管理面 PAT 返回 403。
- 非法 Origin 返回 403；`POST /mcp` 不产生 307。
