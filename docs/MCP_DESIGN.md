# 问账智能客服批量测试平台 MCP 接入设计方案（个人自用全能力版）

> 状态：设计定稿 v3（个人自用 · **全平台 17 个模块能力 100% 暴露** · 无 Nginx · 极简免鉴权 · 对齐最新 MCP 协议）  
> 参考标准：[Model Context Protocol 规范与官方示例](https://modelcontextprotocol.io/examples)（对齐 **Streamable HTTP**、**Structured Output (`outputSchema` / `structuredContent`)**、**`ResourceLink`**、**Tool `title` & `ToolAnnotations`** 与 **Tasks 扩展演进**）  
> 部署形态：**评测平台部署在远端 Linux 服务器（FastAPI / uvicorn 单进程直出，不引入 Nginx）**，用户在**个人 PC 上使用 OpenCode 等 Agent** 直接连接远端 `/mcp` 端点操作平台。  
> 设计目标：**用户 PC 零安装（仅配 URL）、服务端零新增端口/进程、不建新表/不改前端、不设 MCP 侧鉴权门槛，并让 Agent 可以操作当前平台的全部功能**；本文档可直接交付给其他 Coding Agent 按图实现。

---

## 1. 最新 MCP 协议对齐与设计原则

### 1.1 参考 `modelcontextprotocol.io/examples` 的三大原语分工

遵循 MCP 官方控制权模型，将平台能力合理拆分为三大原语，并采用**「资源域高内聚 + `action` 分发」**策略：用 **33 个高内聚 Tools** 完整覆盖现有 17 个业务模块、100+ REST 接口，既实现 **100% 全能力暴露**，又避免把 100+ 接口 1:1 搬运导致 LLM 上下文膨胀与选工具失准。

| MCP 原语 | 控制权模型 | 本项目规模 | 设计要点 |
| --- | --- | --- | --- |
| **Tools** | **Model-controlled**（模型自主决策调用） | **33 个**（覆盖全部 17 个模块） | 使用 Pydantic `BaseModel` 返回类型自动生成 **`outputSchema`** 并返回 **`structuredContent`**；配置中文 `title` 与 `ToolAnnotations`；大列表/大报文附带 **`ResourceLink`** 引用 |
| **Resources & Resource Templates** | **Application-controlled**（客户端/用户挂载只读上下文） | **9 个** `billing-qa://` URI 与模板（8 个基线 + 1 个用例详情扩展） | 覆盖大盘、环境、模型、Prompt、口径、能力、用例、任务与 Trace，供 OpenCode 或 `ResourceLink` 直接读取 |
| **Prompts** | **User-controlled**（用户显式触发 SOP / 斜杠命令） | **5 个**标准 QA 工作流模板 | 固化失败根因分析、发布门禁报告、用例起草与验证、Prompt 迭代调优、数据治理巡检 |

### 1.2 采用的最新 MCP 协议特性

| 协议特性 | 标准版本 | 本项目落地方式 |
| --- | --- | --- |
| **Streamable HTTP（单端点 `/mcp`）** | `2025-03-26+`（取代旧 HTTP+SSE） | 直接挂载在 FastAPI `/mcp` 由 uvicorn 直出；启用 `stateless_http=True`（无状态抗重启），支持 JSON 响应与按需 SSE 流式推送 |
| **`MCP-Protocol-Version` 协议头** | `2025-06-18+`（最新修订强制校验） | 由官方 Python MCP SDK 自动协商与校验，直连 FastAPI 无中间代理丢头风险 |
| **Structured Output（`outputSchema` + `structuredContent`）** | `2025-06-18+` | 全部 33 个 Tools 返回统一 Pydantic 模型，自动生成 JSON Schema Draft 2020-12 `outputSchema`，同时输出强类型 `structuredContent` 与兼容文本 `content` |
| **`ResourceLink` 内容块** | `2025-06-18+` | 列表/失败聚合/试跑结果附带 `billing-qa://...` 资源引用，避免几十 KB 明细撑爆对话上下文 |
| **Tool `title` 与 `ToolAnnotations`** | `2025-03-26` / `2025-11-25+` | 为所有 Tool 标注中文 `title` 及四项行为提示（`readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint`），尤其对删除、清理、终止、重置密码等破坏性操作明确标 `destructiveHint=True`，便于 OpenCode 在执行前向你弹窗确认 |
| **`Origin` 防护（防 DNS Rebinding）** | Streamable HTTP 规范必选 | 若请求带浏览器 `Origin` 头且不在允许列表返回 `403`；无 `Origin` 的 OpenCode 等 CLI Agent 直接放行 |
| **Tasks 扩展 & Elicitation（二期预留）** | `2025-11-25` → `2026` 扩展 | v1 用通用异步任务句柄确保所有版本 OpenCode 开箱兼容；架构预留升级 `io.modelcontextprotocol/tasks` 原生异步扩展与 **Elicitation** 交互追问的能力 |

---

## 2. 部署拓扑与零侵入架构

### 2.1 远端 Linux 直连 + 个人 PC 零安装

当前为个人使用阶段，**不引入 Nginx**，架构极简：

- 评测平台后端（FastAPI + PostgreSQL + Redis）运行在远端 Linux 服务器的单进程 `uvicorn`（默认端口 `8000`，`--workers 1`）。
- 个人 PC 上的 OpenCode 无需拉取仓库、无需 Python 环境，直接通过 HTTP 连接远端 `/mcp`。

```mermaid
flowchart LR
    subgraph PC["用户个人 PC（零代码、零 Python 依赖）"]
        Agent["OpenCode / Cursor / Claude Code\nopencode.json 配置 type: remote"]
    end

    subgraph Linux["远端 Linux 服务器（无 Nginx，FastAPI 直出）"]
        subgraph FastAPI["现有 FastAPI 单进程 (uvicorn :8000 --workers 1)"]
            MCP["MCP Streamable HTTP (/mcp)\n官方 Python SDK FastMCP (stateless_http=True)\n33 Tools (全平台 17 模块) / 8 Resources / 5 Prompts"]
            Client["InternalBackendClient\nhttpx ASGITransport (进程内零网络开销)\n+ 内存自动登录/续期"]
            API["现有 REST API (/api/v1/*)\n完整复用 17 个业务模块校验 / 快照 / 调度 / 判分"]
        end
        DB[("PostgreSQL 15+")]
        Redis[("Redis")]
    end

    Agent <-->|"HTTP (内网直连或 SSH 端口转发)\nPOST /mcp (Streamable HTTP + MCP-Protocol-Version)"| MCP
    MCP --> Client -->|"进程内 ASGI 调用"| API
    API --> DB
    API --> Redis
```

### 2.2 极简无鉴权对接方案（零侵入现有后端）

现有 `/api/v1/*` 接口全部依赖 `Depends(get_current_user)`。为实现「个人使用零配置、不改一行既有路由、不建新表、不改前端」：

1. `InternalBackendClient` 通过进程内 `httpx.ASGITransport(app=app)` 调用 `/api/v1/*`；
2. 首次调用时自动从环境变量或服务器 `backend/.env` 读取账号（`MCP_USERNAME` / `MCP_PASSWORD`，留空默认回退到现有 `settings.admin_username` / `settings.admin_password`，即拥有全部权限的管理员账号，**代码中绝不硬编码**），在进程内调用 `POST /api/v1/auth/login` 缓存 JWT，过期前 60 秒或遇 `401` 自动重登刷新；
3. 即使全部能力均已暴露，对环境/模型读取工具提供默认 `mask_secrets: bool = True` 参数——**默认掩码密钥防止无意间把 API Key 发给外部大模型**，当你明确需要查看或排障时传 `mask_secrets=False` 即可读取明文（与后端 `_can_read_secret` 机制完全一致）。

### 2.3 安全说明与 `TODO(security)`

> **TODO(security) — 个人自用全能力模式的边界声明**：  
> 当前设计按「个人自用、全能力开放、暂不做 MCP 鉴权与 Nginx」定稿，**仅适用于个人内网/受控网络环境**。须遵守：
> 1. **禁止将无鉴权的全能力 `/mcp` 暴露到公网**：远端 Linux 服务器建议绑定内网 IP + 防火墙限制仅个人 PC/办公网段访问，或保持 `--host 127.0.0.1` 配合 PC 端 SSH 端口转发访问；自动化测试与本地开发须严格仅监听 `127.0.0.1`（不得监听 `0.0.0.0`）。
> 2. **防误操作提示**：所有破坏性工具（删除用例/环境/模型/Prompt/角色/口径/数据源/能力、终止任务、数据清理、重置密码、回滚版本）均须标注 `destructiveHint=True`，配合 OpenCode 的工具执行确认机制避免误删。
> 3. **防密钥意外外泄给云端模型**：`manage_environment`、`manage_model`、`get_execution_raw_excerpt` 默认对密码/API Key/`Authorization`/`Cookie` 做掩码（提供 `mask_secrets=False` 可按需关闭）；代码零硬编码凭据、服务端日志零打印密码与 JWT。
> 4. **后续多人/公网演进**：若未来从个人自用扩展为团队共享或公网访问，需补齐 HTTPS、MCP OAuth 2.1（RFC 9728 + RFC 8707）/ 最小权限 PAT 表、按角色动态裁剪 `tools/list` 及独立速率限制。

---

## 3. 代码结构、SDK 选型与 FastAPI 集成要点

### 3.1 新增与改动文件清单

```text
backend/
├── pyproject.toml                         # 新增依赖：官方 Python MCP SDK (mcp)
├── .env.example                           # 新增 MCP_* 可选配置项示例与注释
├── billing_qa/
│   ├── core/
│   │   └── config.py                      # Settings 新增 mcp_* 字段（6 个，均带默认值）
│   ├── main.py                            # 仅两处改动：lifespan 托管 session_manager + 挂载 /mcp
│   └── mcp/                               # 新增：MCP 能力模块（与现有业务完全解耦）
│       ├── __init__.py                    # 导出 create_mcp_server / mount_mcp
│       ├── client.py                      # InternalBackendClient（ASGITransport + 自动登录 + 二进制/文件上传支持）
│       ├── schemas.py                     # 工具结构化返回 Pydantic 模型（驱动 outputSchema / structuredContent）
│       ├── formatter.py                   # 响应拼装、ResourceLink 构造、可选脱敏、UTF-8 截断、Trace 裁剪
│       ├── server.py                      # FastMCP 实例构建、Origin 校验中间件与统一注册
│       ├── tools/
│       │   ├── __init__.py                # register_all_tools(mcp, client)
│       │   ├── dashboard.py               # 域 1：大盘观测、统计与通知（4 个）
│       │   ├── cases.py                   # 域 2：用例资产全生命周期（8 个）
│       │   ├── tasks.py                   # 域 3：批量任务与定时计划全生命周期（6 个）
│       │   ├── executions.py              # 域 4：全链路 Trace、原始报文、标注与结果导出（5 个）
│       │   ├── infra.py                   # 域 5：被测环境、模型注册与 Prompt 资产（4 个）
│       │   ├── ops.py                     # 域 6：口径、候选池、取数能力与判分自检（4 个）
│       │   └── admin.py                   # 域 7：数据治理与用户/角色/审计管理（2 个）
│       ├── resources.py                   # 9 个只读 billing-qa:// Resource 与模板
│       └── prompts.py                     # 5 个标准 QA SOP Prompt
└── tests/
    ├── test_mcp_client.py                 # 自动登录、401 续期、文件/JSON 请求与错误归一单测
    ├── test_mcp_formatter.py              # 敏感头/密钥掩码、16KB 截断、Trace 裁剪、Pydantic schema 单测
    └── test_mcp_http.py                   # /mcp Streamable HTTP 端到端协议测试（含 33 工具注册、Origin 校验与无 307 验证）
```

### 3.2 官方 SDK 选型与集成防坑指南

在 `backend/pyproject.toml` 添加最新稳定版官方 Python MCP SDK：

```toml
"mcp>=1.20.0",
```

实现 Agent 必须注意以下 4 个集成细节：

1. **先查再写（SDK v1/v2 签名核验）**：安装依赖后先运行 `python -c "import mcp, inspect; from mcp.server.fastmcp import FastMCP; print(mcp.__version__, inspect.signature(FastMCP.__init__), inspect.signature(FastMCP.streamable_http_app))"`，按实际安装版本的参数名设置 `stateless_http=True`、`json_response=True`、`streamable_http_path`。
2. **`lifespan` 托管 `session_manager.run()`**：在 [main.py](../backend/billing_qa/main.py) 的 `lifespan` 中用 `contextlib.AsyncExitStack` 启动 `mcp.session_manager.run()`（如所装版本暴露该管理器），关闭时 `await client.aclose()`，防止 `RuntimeError: Task group is not initialized`。
3. **杜绝 `/mcp/mcp` 与 `POST /mcp` 的 `307` 重定向**：确保客户端直接请求 `POST /mcp`（无尾斜杠）直接返回 `200`，并在 `test_mcp_http.py` 显式断言。
4. **Structured Output 严格契合 `outputSchema`**：所有 Tool 统一返回 `McpToolResult`（见第 4.2 节），可恢复业务错误通过 `ok=False, error=McpErrorDetail(...)` 返回或按 SDK 规范抛 `ToolError`；不使用已被 `2025-06-18` 移除的 JSON-RPC Batching。

---

## 4. 核心基础组件与结构化输出设计

### 4.1 配置项扩展（`backend/billing_qa/core/config.py`）

| 配置字段 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `mcp_enabled` | `MCP_ENABLED` | `True` | 是否启用并挂载 `/mcp` |
| `mcp_path` | `MCP_PATH` | `"/mcp"` | Streamable HTTP 端点路径 |
| `mcp_username` | `MCP_USERNAME` | `""` | 内部调用 `/api/v1` 的账号（留空回退 `admin_username`） |
| `mcp_password` | `MCP_PASSWORD` | `""` | 内部调用 `/api/v1` 的密码（留空回退 `admin_password`，**严禁日志打印**） |
| `mcp_internal_timeout_seconds` | `MCP_INTERNAL_TIMEOUT_SECONDS` | `120.0` | 内部调用超时（兼容沙盒试跑、判分自检、数据清理与 AI 草稿） |
| `mcp_raw_max_bytes` | `MCP_RAW_MAX_BYTES` | `16384` | 原始报文与 JSONL 导出片段单次返回上限（16 KB） |

### 4.2 统一结构化返回 Schema（`billing_qa/mcp/schemas.py`）

```python
from typing import Any
from pydantic import BaseModel, Field


class McpPagination(BaseModel):
    page: int
    page_size: int
    total: int
    has_more: bool


class McpErrorDetail(BaseModel):
    code: str = Field(description="平台错误码，如 VALIDATION_ERROR / NOT_FOUND / CONFLICT")
    status_code: int = Field(description="后端 HTTP 状态码")
    message: str = Field(description="可读错误描述")
    hint: str | None = Field(default=None, description="下一步修正建议")


class McpResourceRef(BaseModel):
    uri: str = Field(description="关联的 billing-qa:// MCP Resource URI")
    name: str = Field(description="资源名称")
    mime_type: str = Field(default="application/json")


class McpToolResult(BaseModel):
    ok: bool = True
    summary: str = Field(description="简明中文结论，便于 Agent 快速决策")
    data: dict[str, Any] | list[Any] | None = Field(default=None, description="结构化核心数据")
    pagination: McpPagination | None = None
    truncated: bool = Field(default=False, description="是否因上下文预算触发截断")
    web_url: str | None = Field(default=None, description="平台 Web 端直达或下载链接")
    resource_links: list[McpResourceRef] = Field(
        default_factory=list,
        description="按需通过 resources/read 展开的只读资源引用",
    )
    hints: list[str] = Field(default_factory=list, description="推荐的下一步操作提示")
    error: McpErrorDetail | None = None
```

### 4.3 `InternalBackendClient` 增强能力（`billing_qa/mcp/client.py`）

除常规 JSON 请求外，还需支持两类现有接口：
- `request_json(method, path, *, params=None, json_body=None, timeout=None)`：普通 REST JSON 读写（自动登录 + 401 重登重试 1 次）。
- `request_multipart(method, path, *, files=..., params=None)`：用于 `POST /api/v1/cases/import`（把 MCP 传入的 JSON 对象序列化为内存 `cases.json` 文件上传）。
- `request_text(method, path, *, params=None)`：用于读取 `format=jsonl` 导出文本或 `GET /cases/export` JSON 信封并按 `mcp_raw_max_bytes` 截断。

---

## 5. 全平台 MCP 能力规格（33 Tools / 8 Resources / 5 Prompts）

> 下表完整覆盖 [router.py](../backend/billing_qa/api/v1/router.py) 中全部 **17 个业务模块**（除纯前端实时推送用的 `ws.py` 外无任何遗漏；实时任务进度通过 `get_task_progress` 短轮询 + MCP Progress 替代）。

### 5.1 Tools 全量清单（33 个高内聚工具）

#### 域 1：大盘观测、统计与通知（4 个 — `tools/dashboard.py`）

| # | Tool 名称 / `title` | 入参 | 底层 `/api/v1` 路由映射 | 说明 & `ToolAnnotations` |
| --- | --- | --- | --- | --- |
| 1 | `get_dashboard_overview`<br>「质量大盘总览」 | `hours: int = 24`, `days: int = 7`, `all_time: bool = False` | `GET /executions/summary`, `GET /executions/pass-rate`, `GET /stats/overview`, `GET /stats/datasets` | 一键汇总执行通过率、趋势、契约事实与数据集分布<br>`readOnly=True, idempotent=True` |
| 2 | `compare_environments`<br>「跨环境质量对比」 | `days: int = 7` | `GET /executions/environment-summary` | 按执行环境横向对比通过率、TTFT、P95、Token<br>`readOnly=True, idempotent=True` |
| 3 | `get_fact_stats`<br>「事实级通过率统计」 | `case_id: int \| None = None`, `since: str \| None = None`, `until: str \| None = None`, `all_time: bool = False`, `limit: int = 30` | `GET /stats/facts` | 展示通过率最低的前 `limit` 条事实及总数<br>`readOnly=True, idempotent=True` |
| 4 | `list_notifications`<br>「查看系统通知」 | 无（或可选 `limit: int = 30`） | `GET /notifications` | 查看平台统一告警与状态通知<br>`readOnly=True, idempotent=True` |

#### 域 2：用例资产全生命周期（8 个 — `tools/cases.py`）

| # | Tool 名称 / `title` | 入参 | 底层 `/api/v1` 路由映射 | 说明 & `ToolAnnotations` |
| --- | --- | --- | --- | --- |
| 5 | `search_cases`<br>「检索测试用例」 | `keyword`, `case_type`, `status`, `grading_mode`, `review_status`, `tag`, `environment_id`, `page=1`, `page_size=20`（≤50） | `GET /cases` | 支持分号多词搜索，返回紧凑用例摘要<br>`readOnly=True, idempotent=True` |
| 6 | `get_case_detail`<br>「查看用例详情与事实」 | `case_id: int`, `include_facts: bool = True` | `GET /cases/{id}`, `GET /cases/{id}/facts` | 返回完整配置、事实取证进度与 `web_url`<br>`readOnly=True, idempotent=True` |
| 7 | `manage_case`<br>「用例增删改与 AI 起草」 | `action: Literal["ai_draft","create","update","delete"]`, `case_id: int \| None = None`, `payload: dict \| None = None` | `ai_draft` → `POST /cases/ai-draft`；`create` → `POST /cases`；`update` → `PUT /cases/{id}`；`delete` → `DELETE /cases/{id}` | 覆盖全字段 AI 草稿（不落库）、新建、编辑（自动版本快照）与软删除<br>`destructive=True`（因含 `delete`） |
| 8 | `manage_case_governance`<br>「用例取证、评审、冻结与回滚」 | `action: Literal["verify_fact","review","freeze","rollback"]`, `case_id: int`, `fact_id: str \| None = None`, `payload: dict` | `verify_fact` → `POST /cases/{id}/facts/{fact_id}/verify`；`review` → `POST /cases/{id}/review`；`freeze` → `POST /cases/{id}/freeze`；`rollback` → `POST /cases/{id}/rollback` | 完整覆盖事实取证登记、评审通过/驳回/撤回、冻结进数据集、回滚历史版本<br>`destructive=True` |
| 9 | `get_case_revisions`<br>「用例版本历史与 Diff」 | `case_id: int`, `from_version: int \| None = None`, `to_version: int \| None = None`, `include_snapshot: bool = False` | `GET /cases/{id}/revisions` 或 `GET /cases/{id}/revisions/diff` | 传两版本号时返回字段级 Diff，否则返回修改记录<br>`readOnly=True, idempotent=True` |
| 10 | `get_case_trend_and_compare`<br>「用例趋势、历史执行与 Run 对比」 | `mode: Literal["trend","executions","compare"] = "trend"`, `case_id: int \| None = None`, `run_a: int \| None = None`, `run_b: int \| None = None`, `status: str \| None = None`, `page: int = 1`, `page_size: int = 20` | `trend` → `GET /cases/{id}/trend`；`executions` → `GET /cases/{id}/executions`；`compare` → `GET /cases/compare/runs` | 覆盖近 20 次趋势、分页执行历史与任意两次 Run 对比<br>`readOnly=True, idempotent=True` |
| 11 | `debug_case_sandbox`<br>「单条用例调试 / 沙盒试跑」 | `case_id: int`, `environment_id: int \| None = None`, `case_snapshot_override: dict \| None = None`, `draft: bool = True`, `enable_self_check: bool = False` | `POST /cases/{id}/debug`（Body 见 `../backend/billing_qa/schemas/case.py` 的 `CaseDebugRequest`） | 支持覆盖字段试跑；默认 `draft=True`（`SANDBOX`）不污染统计，也可设 `False` 做正式调试<br>`openWorld=True, destructive=False` |
| 12 | `import_or_export_cases`<br>「用例 JSON 批量导入导出」 | `action: Literal["export","import"]`, `filters: dict \| None = None`, `cases_payload: dict \| None = None`, `dry_run: bool = False`, `on_conflict: Literal["upsert","skip","error"] = "upsert"` | `export` → `GET /cases/export?format=json`；`import` → `POST /cases/import`（multipart 上传 JSON） | 支持导出版本化信封与预演/正式批量导入<br>`destructive=False` |

#### 域 3：批量任务与定时计划全生命周期（6 个 — `tools/tasks.py`）

| # | Tool 名称 / `title` | 入参 | 底层 `/api/v1` 路由映射 | 说明 & `ToolAnnotations` |
| --- | --- | --- | --- | --- |
| 13 | `list_tasks`<br>「任务与计划列表」 | `status`, `schedule_type`, `keyword`, `include_runs: bool = False`, `page=1`, `page_size=20` | `GET /tasks` | 返回任务状态、`chain_status`、进度与通过率<br>`readOnly=True, idempotent=True` |
| 14 | `create_task`<br>「创建批量任务或定时计划」 | 完整支持 `TaskCreate`（见 `../backend/billing_qa/schemas/task.py`）：`name`, `case_scope`, `case_ids`, `environment_id`, `concurrency=3`, `qps_limit=5.0`, `retry_on_error=True`, `max_error_retries=2`, `enable_self_check=False`, `schedule_type="IMMEDIATE"`, `scheduled_at`, `schedule_time`, `schedule_weekdays`, `repeat_rounds=1`, `auto_start=True`, `description` | `POST /tasks` | 支持立即批量回归、连续多轮、定时/每日/每周计划；毫秒返回 `task_id` 与 `billing-qa://tasks/{id}`<br>`openWorld=True, destructive=False` |
| 15 | `get_task_progress`<br>「任务详情、实时指标与历次运行」 | `task_id: int`, `wait_seconds: int = 0`（≤30）, `include_runs: bool = False` | `GET /tasks/{id}`, `GET /tasks/{id}/metrics`, 可选 `GET /tasks/{id}/runs` | `wait_seconds > 0` 时短轮询并上报 MCP Progress；返回通过/熔断分布、TTFT/P95、Token、ETA 与 `web_url`<br>`readOnly=True, idempotent=True` |
| 16 | `get_task_failures`<br>「任务失败聚类与可重试候选」 | `task_id: int`, `include_borderline: bool = False`, `include_retry_candidates: bool = True`, `page=1`, `page_size=20` | `GET /tasks/{id}/executions?latest_per_case=true`, `GET /tasks/{id}/retry-candidates` | 聚合失败/异常/熔断/压线通过用例明细，附 `billing-qa://executions/{id}/trace` 链接与可重试分组<br>`readOnly=True, idempotent=True` |
| 17 | `control_task`<br>「任务生命周期控制」 | `task_id: int`, `action: Literal["start","run_now","abort","stop_plan","resume","retry_failed","continue_rounds","retry_cases","retry_case"]`, `case_ids: list[int] \| None = None`, `case_id: int \| None = None` | 对应 `POST /tasks/{id}/{start\|run-now\|abort\|stop-plan\|resume\|retry-failed\|continue-rounds\|cases/retry\|cases/{case_id}/retry}` | 全覆盖启动、立即触发计划、终止、停计划、断点续做、失败重跑、跳过失败轮、批量/单用例重试<br>`destructive=True, openWorld=True` |
| 18 | `update_task_config`<br>「调整定时计划或运行态参数」 | `task_id: int`, `target: Literal["schedule","runtime_config"]`, `payload: dict` | `schedule` → `PUT /tasks/{id}/schedule`；`runtime_config` → `PUT /tasks/{id}/runtime-config` | 支持动态调整运行中任务的并发数/QPS/重试策略/自检开关或修改周期计划<br>`idempotent=True, destructive=False` |

#### 域 4：全链路 Trace、原始报文、标注与导出（5 个 — `tools/executions.py`）

| # | Tool 名称 / `title` | 入参 | 底层 `/api/v1` 路由映射 | 说明 & `ToolAnnotations` |
| --- | --- | --- | --- | --- |
| 19 | `list_executions`<br>「查询执行记录列表」 | `task_id`, `case_id`, `status`, `source`, `pass_flag`, `hours`, `page=1`, `page_size=20` | `GET /executions` | 返回紧凑执行列表<br>`readOnly=True, idempotent=True` |
| 20 | `get_execution_trace`<br>「查看单笔全链路 Trace」 | `execution_id: int`, `include_snapshot: bool = False`, `include_judge_prompts: bool = False` | `GET /executions/{id}` | 返回逐轮对话、白盒工具调用 SQL、规则校验、契约事实判分、多裁判、追问自检、人工标注与 `web_url`<br>`readOnly=True, idempotent=True` |
| 21 | `get_execution_raw_excerpt`<br>「分页读取原始请求/响应报文」 | `execution_id: int`, `turn_index: int = 1`, `section: Literal["request","response","both"] = "both"`, `offset: int = 0`, `max_bytes: int = 16384`, `mask_secrets: bool = True` | `GET /executions/{id}/raw` | 默认掩码敏感头（`mask_secrets=False` 可查看原文排障），UTF-8 安全截断并标注 `truncated`<br>`readOnly=True, idempotent=True` |
| 22 | `annotate_execution`<br>「标注或清除失败根因」 | `execution_id: int`, `manual_issue_type: Literal["CASE","SYSTEM","ENVIRONMENT","DATA","PROMPT","UNKNOWN"] \| None = None`, `manual_root_cause: str \| None = None`, `manual_note: str \| None = None` | `PATCH /executions/{id}/annotation` | 登记问题归属/根因/说明，三项全空清除标注<br>`idempotent=True, destructive=False` |
| 23 | `export_results`<br>「导出任务或用例执行报表」 | `target: Literal["task_results","task_rounds","case_executions"]`, `target_id: int`, `format: Literal["jsonl","xlsx"] = "jsonl"`, `latest_per_case: bool = True`, `include_raw: bool = False`, `max_bytes: int = 16384` | `jsonl` 直接拉 `/tasks/{id}/export` / `/tasks/{id}/export/rounds` / `/cases/{id}/export/executions` 返回截断内容；`xlsx` 调 `POST /auth/download-ticket` 返回 60 秒可直点下载链接 | 让 Agent 既能直接分析 JSONL，也能一键生成浏览器可下载的 Excel 链接<br>`readOnly=True` |

#### 域 5：被测环境、模型注册与 Prompt 资产（4 个 — `tools/infra.py`）

| # | Tool 名称 / `title` | 入参 | 底层 `/api/v1` 路由映射 | 说明 & `ToolAnnotations` |
| --- | --- | --- | --- | --- |
| 24 | `manage_environment`<br>「被测环境 CRUD、影响面与探活」 | `action: Literal["list","get","create","update","delete","usage","health_check"]`, `env_id: int \| None = None`, `payload: dict \| None = None`, `keyword: str \| None = None`, `is_active: bool \| None = None`, `mask_secrets: bool = True`, `page=1`, `page_size=20` | `GET/POST /environments`, `GET/PUT/DELETE /environments/{id}`, `GET /environments/{id}/usage`, `POST /environments/{id}/health-check` | 全覆盖环境管理与探活；默认掩码密码字段，`mask_secrets=False` 可查明文<br>`destructive=True, openWorld=True` |
| 25 | `manage_environment_variables_and_debug`<br>「环境变量池、报文预览与直发调试」 | `action: Literal["list_variables","replace_variables","preview","debug_chat"]`, `env_id: int`, `payload: dict \| None = None`, `mask_secrets: bool = True` | `GET/PUT /environments/{id}/variables`, `POST /environments/{id}/preview`, `POST /environments/{id}/debug-chat` | 管理环境变量池、带入示例用例预览 Jinja2 渲染报文、不落库直发目标系统排障<br>`openWorld=True, destructive=True` |
| 26 | `manage_model`<br>「LLM 模型注册、测通与 OpenCode 目录」 | `action: Literal["list","get","create","update","delete","test","opencode_catalog"]`, `model_id: int \| None = None`, `payload: dict \| None = None`, `keyword: str \| None = None`, `mask_secrets: bool = True`, `page=1`, `page_size=20` | `GET/POST /models`, `GET/PUT/DELETE /models/{id}`, `POST /models/{id}/test`, `POST /models/opencode/catalog` | 管理模拟器/裁判/用例编写模型、连通性测试及拉取 OpenCode 模型目录；默认掩码 API Key<br>`destructive=True, openWorld=True` |
| 27 | `manage_prompt`<br>「Prompt 模板、版本管理与沙盒试跑」 | `action: Literal["list","get","create","update","delete","create_version","get_version","usage","sandbox"]`, `template_id: int \| None = None`, `version: int \| None = None`, `payload: dict \| None = None`, `keyword: str \| None = None`, `page=1`, `page_size=20` | `GET/POST /prompts`, `GET/PUT/DELETE /prompts/{id}`, `POST /prompts/{id}/versions`, `GET /prompts/{id}/versions/{v}`, `GET /prompts/{id}/usage`, `POST /prompts/{id}/sandbox` | 完整覆盖 Prompt 全生命周期、引用影响面分析与在线沙盒试跑<br>`destructive=True, openWorld=True` |

#### 域 6：业务口径、候选池、取数资产与判分器自检（4 个 — `tools/ops.py`）

| # | Tool 名称 / `title` | 入参 | 底层 `/api/v1` 路由映射 | 说明 & `ToolAnnotations` |
| --- | --- | --- | --- | --- |
| 28 | `manage_caliber`<br>「业务口径字典管理」 | `action: Literal["list","get","create","update","delete"]`, `caliber_id: int \| None = None`, `payload: dict \| None = None`, `keyword: str \| None = None`, `page=1`, `page_size=20` | `GET/POST /calibers`, `GET/PUT/DELETE /calibers/{id}` | 完整增删改查业务口径字典<br>`destructive=True` |
| 29 | `manage_candidate`<br>「候选用例池分诊与转正」 | `action: Literal["list","get","create","triage","reject","promote","transfer_to_dev"]`, `candidate_id: int \| None = None`, `payload: dict \| None = None`, `status: str \| None = None`, `page=1`, `page_size=20` | `GET/POST /candidates`, `GET/PATCH /candidates/{id}`, `POST /candidates/{id}/reject`, `POST /candidates/{id}/promote`, `POST /case-flow/candidates/{id}/transfer-to-dev` | 支持登记候选、分诊、拒绝、一键转正与转交开发审批；转交审批仍仅限 Web 人工操作<br>`destructive=False` |
| 30 | `manage_capability_and_datasource`<br>「数据源、取数能力与取证记录」 | `action: Literal["list_sources","get_source","create_source","update_source","delete_source","probe_source","list_capabilities","get_capability","create_capability","update_capability","delete_capability","execute_evidence","list_gold_queries"]`, `source_id`, `capability_id`, `case_id`, `environment_id: int \| None = None`, `payload`, `keyword`, `page=1`, `page_size=20` | `/data-sources*`, `/capabilities*`, `POST /data-sources/{id}/probe`, `POST /capabilities/{id}/evidence`, `GET /gold-queries` | 全覆盖数据源探活/管理、取数能力管理、执行取证生成 GoldQuery 及查询取证记录；`environment_id` 用于渲染 `{{VAR}}` 环境变量<br>`destructive=True, openWorld=True` |
| 31 | `manage_grader`<br>「判分器变异集与自检」 | `action: Literal["list_mutants","run_eval","list_evals"]`, `payload: dict \| None = None`, `page=1`, `page_size=20` | `GET /grader/mutants`, `POST /grader/evals/run`, `GET /grader/evals` | 查看内置变异样本、运行判分器自检并查看历史检出/误杀率<br>`openWorld=True, destructive=False` |

#### 域 7：数据治理与访问/审计管理（2 个 — `tools/admin.py`）

| # | Tool 名称 / `title` | 入参 | 底层 `/api/v1` 路由映射 | 说明 & `ToolAnnotations` |
| --- | --- | --- | --- | --- |
| 32 | `manage_maintenance`<br>「数据保留策略与清理」 | `action: Literal["get_retention","preview_cleanup","run_cleanup","list_runs"]`, `payload: dict \| None = None` | `GET /maintenance/retention`, `POST /maintenance/cleanup/preview`, `POST /maintenance/cleanup/run`, `GET /maintenance/runs` | 查看保留策略、预览待清理数据、执行清理与查历史清理记录<br>`destructive=True` |
| 33 | `manage_access_and_audit`<br>「用户、角色权限与审计日志」 | `action: Literal["list_users","get_user","create_user","update_user","set_user_roles","reset_password","unlock_user","list_roles","get_role","create_role","update_role","set_role_permissions","delete_role","permission_catalog","list_audit_logs"]`, `user_id`, `role_id`, `payload`, `filters`, `page=1`, `page_size=20` | `/users*`, `/roles*`, `/roles/permissions/catalog`, `GET /audit-logs` | 覆盖平台账号、角色、权限目录与操作审计查询<br>`destructive=True` |

---

### 5.2 Resources & Resource Templates 规格（9 个只读 URI）

> 说明：设计基线为 8 个；实现时为消除工具返回的 `billing-qa://cases/{case_id}`
> ResourceLink 死链，额外注册了 1 个用例详情模板（共 9 个）。

均提供 `name`、`title`、`description` 与 `mimeType="application/json"`：

| Resource URI / Template | 类型 | 对应逻辑 | 用途 |
| --- | --- | --- | --- |
| `billing-qa://overview/dashboard` | Static Resource | 复用 `get_dashboard_overview()` | 平台整体质量态势 |
| `billing-qa://environments` | Static Resource | `GET /environments`（默认脱敏） | 被测环境清单 |
| `billing-qa://models` | Static Resource | `GET /models`（默认脱敏） | 模型注册清单 |
| `billing-qa://prompts` | Static Resource | `GET /prompts` | Prompt 模板清单 |
| `billing-qa://calibers` | Static Resource | `GET /calibers?page=1&page_size=50` | 业务口径字典摘要 |
| `billing-qa://capabilities` | Static Resource | `GET /capabilities?is_active=true&page=1&page_size=50` | 取数能力编码清单 |
| `billing-qa://tasks/{task_id}` | Resource Template | 复用 `get_task_progress(task_id)` | 按 ID 引用任务进度与指标 |
| `billing-qa://cases/{case_id}` | Resource Template | 复用 `get_case_detail(case_id)` | 按 ID 引用用例完整配置与事实 |
| `billing-qa://executions/{execution_id}/trace` | Resource Template | 复用 `get_execution_trace(execution_id)` | 按 ID 引用全链路 Trace |

### 5.3 Prompts 规格（5 个标准 SOP 工作流）

| Prompt 名称 / `title` | 参数 | 编排步骤指引 |
| --- | --- | --- |
| `diagnose_failed_execution`<br>「单笔失败根因分析」 | `execution_id: int` | `get_execution_trace` → `get_case_detail` → `get_case_trend_and_compare`（找最近 PASS 对比）→ `manage_caliber(action="list")` → 输出定责结论与修复建议，确认后调 `annotate_execution`。 |
| `regression_release_report`<br>「回归发布门禁报告」 | `task_id: int` | `get_task_progress` + `get_task_failures(include_borderline=True)` → 抽查 Top 3 失败 Trace → 输出放行建议、核心指标、失败聚类与压线风险。 |
| `author_and_debug_case`<br>「起草并沙盒验证用例」 | `requirement: str`, `environment_id: int \| None = None` | 查口径与取数能力 → `manage_case(action="ai_draft")` → 明确列出待确认的数值/日期 → 建用例并调 `debug_case_sandbox` 验证；如需取证可调 `manage_capability_and_datasource(action="execute_evidence")` 与 `manage_case_governance`。 |
| `tune_prompt_and_verify`<br>「Prompt 迭代调优与验证」 | `template_id: int`, `sample_case_id: int` | `manage_prompt(action="get")` + `usage` 查影响面 → `manage_prompt(action="sandbox")` 对比效果 → 满意后发布新版本并触发单条或小批量回归验证。 |
| `ops_health_check`<br>「平台全量巡检」 | `days: int = 7` | 检查 `get_dashboard_overview`、`compare_environments`、`list_notifications`、对启用环境与模型探活/测通、`manage_maintenance(action="preview_cleanup")` 查看待清理规模并汇总健康报告。 |

---

## 6. 远端服务器启动与个人 PC OpenCode 接入（无 Nginx）

### 6.1 远端 Linux 服务器启动

安装依赖并重启现有后端服务即可（无需安装或配置 Nginx）：

```bash
cd /opt/billing-qa/app/backend
.venv/bin/pip install -e .

# 方式 A（内网直连）：监听服务器内网网卡 IP（配合防火墙仅放行个人 PC / 办公网段）
.venv/bin/python -m uvicorn billing_qa.main:app --host <服务器内网IP> --port 8000 --workers 1

# 方式 B（本机回环 + SSH 转发）：保持监听 127.0.0.1，无需改服务器防火墙
.venv/bin/python -m uvicorn billing_qa.main:app --host 127.0.0.1 --port 8000 --workers 1
```

> 若使用 systemd 托管（`billing-qa.service`），安装依赖后执行 `sudo systemctl restart billing-qa` 即可生效。`backend/.env` 中 `REPORT_BASE_URL` 建议设置为当前前端访问地址（如 `http://<服务器内网IP>:5173`），以便 MCP 返回可点击的 Trace / 导出链接。

### 6.2 个人 PC 上 OpenCode 配置（Windows / macOS / Linux 通用）

在个人 PC 的项目目录 `opencode.json` 或全局 `~/.config/opencode/opencode.json` 中添加：

#### 方式 A：内网直连远端 Linux 服务器（最简单）

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "billing-qa": {
      "type": "remote",
      "url": "http://<服务器内网IP>:8000/mcp",
      "enabled": true
    }
  }
}
```

#### 方式 B：服务器仅监听 `127.0.0.1` 时，PC 端用 SSH 端口转发

在 PC 终端执行一次：
```bash
ssh -N -L 8000:127.0.0.1:8000 <user>@<服务器IP>
```
然后 `opencode.json` 中 `url` 填 `"http://127.0.0.1:8000/mcp"`。

---

## 7. 给实现 Agent 的分步实施清单

实现 Agent 按以下 6 步完成全部开发与验证：

1. **依赖与版本核验**：
   - 在 `backend/pyproject.toml` 添加官方 `mcp` SDK 依赖并安装；
   - 运行 `inspect.signature` 自检确认所装版本的 `FastMCP` 与 `streamable_http_app` 精确签名；
   - 在 `backend/billing_qa/core/config.py` 添加 `mcp_*` 配置项并同步到 `backend/.env.example`。
2. **结构化 Schema、进程内客户端与格式化层**：
   - 实现 `backend/billing_qa/mcp/schemas.py`（`McpToolResult` 等模型，驱动 `outputSchema` / `structuredContent`）；
   - 实现 `backend/billing_qa/mcp/client.py`（`InternalBackendClient`：支持 JSON、multipart 导入与 JSONL 文本导出，自动登录与 401 续期）；
   - 实现 `backend/billing_qa/mcp/formatter.py`（可选密钥/敏感头掩码、UTF-8 截断、Trace 精简裁剪、`web_url` 与 `resource_links` 构造）。
3. **注册全平台 33 Tools / 8 Resources / 5 Prompts**：
   - 按第 5 节规格实现 `tools/{dashboard,cases,tasks,executions,infra,ops,admin}.py`、`resources.py`、`prompts.py`，每个 Tool 均声明 `title`、`McpToolResult` 返回类型与准确的 `ToolAnnotations`；
   - 在 `server.py` 构建无状态 `FastMCP` 实例并添加 `Origin` 防 DNS Rebinding 校验（非法浏览器 `Origin` 返回 `403`，无 `Origin` 的 OpenCode 放行）。
4. **挂载到 FastAPI**：
   - 在 `backend/billing_qa/main.py` 的 `lifespan` 中托管 MCP `session_manager.run()` 与 `client.aclose()`；
   - 挂载 Streamable HTTP 端点，确保 `POST /mcp`（无尾斜杠）直接返回 `200` 而非 `307`。
5. **自动化测试**：
   - 编写 `tests/test_mcp_client.py`、`tests/test_mcp_formatter.py`、`tests/test_mcp_http.py`；
   - 使用 `ASGITransport` 端到端测试 `POST /mcp`（携带 `Accept: application/json, text/event-stream` 与 `MCP-Protocol-Version`）：校验 33 个 Tools 的 `outputSchema` & `annotations`、8 个 Resources、5 个 Prompts、`structuredContent` 返回、非法 `Origin` 返回 `403`、以及每个域的核心动作分发。
6. **实机验证与回归**：
   - 本地启动 `uvicorn billing_qa.main:app --host 127.0.0.1 --port 8000`；
   - 用官方 MCP Client / OpenCode 实机验证 `http://127.0.0.1:8000/mcp`；
   - 运行 `ruff check billing_qa/mcp tests/test_mcp_*.py` 与全量 `pytest`，确保原有 508 项测试零回归。

---

## 8. 验收标准与安全核对清单（Verification & Security Plan）

### 8.1 功能与协议验收

- [ ] `POST /mcp`（无尾斜杠）发送 `initialize` 直接返回 `200`（无 `307` 重定向、无 `Task group is not initialized`）。
- [ ] `tools/list` 精确返回第 5.1 节全部 **33 个工具**，覆盖平台全部 17 个业务模块，每个工具均具备 `title`、`inputSchema`、`outputSchema`（JSON Schema Draft 2020-12）与 `annotations`。
- [ ] `tools/call` 返回结果包含符合 `outputSchema` 的 **`structuredContent`** 与兼容文本 `content`。
- [ ] `resources/list` / `resources/templates/list` 返回 **9 个资源**（8 个基线 + 用例详情扩展），`prompts/list` 返回 **5 个模板**，模板 URI 可正确读取。
- [ ] 服务端重启后客户端无需重连初始化即可继续调用（`stateless_http=True` 生效）。
- [ ] `InternalBackendClient` 支持 JSON / multipart 导入 / JSONL 导出与 401 自动续期。
- [ ] `export_results(format="xlsx")` 可生成有效下载链接，`get_execution_raw_excerpt` 对超长报文正确 UTF-8 截断并标记 `truncated=true`。
- [ ] 全量 `pytest` 通过，原有 REST API 与前端零回归。

### 8.2 安全核对清单

- [ ] **Streamable HTTP `Origin` 防护**：携带非法 `Origin: https://evil.example` 请求 `POST /mcp` 返回 `403`；无 `Origin` 的 OpenCode 请求返回 `200`。
- [ ] **破坏性操作标注完整**：凡涉及删除、清理、终止任务、回滚版本、重置密码的工具均已正确设置 `destructiveHint=True`。
- [ ] **默认防密钥外泄给外部模型**：`manage_environment`、`manage_model`、`get_execution_raw_excerpt` 默认 `mask_secrets=True`（返回掩码），仅在显式传 `mask_secrets=False` 时返回原文。
- [ ] **无硬编码凭据与零日志泄露**：代码中零硬编码账号/密码/Secret；服务端日志与错误响应中绝不打印密码、JWT 或第三方 API Key。
- [ ] **输入校验与错误脱敏**：所有工具入参均经 Pydantic / `Literal` / 分页与字节上限校验；异常统一包装为 `McpErrorDetail`，不暴露底层 SQL 或 traceback。
- [ ] **监听与网络边界**：自动化测试与本地开发 `uvicorn` 严格仅监听 `127.0.0.1:8000`（不监听 `0.0.0.0`）；远端服务器按内网防火墙或 SSH 转发保护，严禁将无鉴权全能力 `/mcp` 暴露至公网。
- [ ] **`TODO(security)` 留痕**：在 `billing_qa/mcp/server.py` 与 `client.py` 顶部保留 `TODO(security)` 注释，注明当前为个人自用全能力无鉴权模式及后续转向多用户/公网部署时的 OAuth 2.1 / PAT / 权限裁剪加固清单。
