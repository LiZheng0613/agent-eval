---
doc_id: ARCH-006
title: 多步仿真鉴权链（每执行完全隔离）、双向 Cookie 注入与可插拔外部调用链异步回填架构
status: Proposed
version: 1.2.1
created: 2026-12-05
updated: 2026-12-05
scope: Backend / Frontend / Environment / Adapter / Pre-Hook Pipeline / Execution-Isolated CookieJar / Pluggable Telemetry Provider & Async Trace Enrichment
---

# ARCH-006：多步仿真鉴权链、双向 Cookie 注入与可插拔外部调用链异步回填架构

> **前置依赖**：本文档基于 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md)（三层 RBAC、`L2` 资产协作与环境跨阶段复用）与 [`ARCH-002`](002-multi-tenant-and-container-architecture.md)（PG 事务级 RLS 与 Trace 冷热分治）构建，并复用 [`ARCH-005`](005-stack-modernization-caching-and-worker-resilience.md) 提供的 Valkey/ControlStore 与 Worker/Cron 底座。
> **配套开发指南**：[`GUIDE-006`](../guides/006-telemetry-provider-custom-guide.md)（`GENERIC_HTTP` 声明式配置字典、Python SPI 插件模板、安全红线与录制样本单测）。
> **设计哲学**：
> 1. **执行期强隔离不复用 Token**：每条用例执行独立走完完整前置鉴权与建会话流程、独享独立 `CookieJar`，绝不在跨用例间复用 Token/Cookie，从根源消除 Session 与身份串号风险并保持实现极简；
> 2. **核心收口 + 可插拔扩展**：「核心平台做通用收口与安全护栏，脏/定制化的第三方对接做配置化与可插拔 SPI」，严禁将特定运行底座（如 GDE）的私有接口与过滤逻辑硬编码进评测主干引擎。

---

## 1. 背景、痛点与设计边界

### 1.1 真实生产使用现状与核心痛点

对照当前内网仿真评测场景与现有 [`target_api.py`](../../backend/agent_eval/services/adapter/target_api.py)、[`schemas/environment.py`](../../backend/agent_eval/schemas/environment.py)、[`executor.py`](../../backend/agent_eval/services/engine/executor.py) 实现，存在三大关键缺口：

1. **QA / ToC 仿真环境普遍需要「多步鉴权链路 + 双向 Cookie 管理」**：
   - 无论统一仿真号还是 **ToC 多测试账号**场景，真实调用链通常都要经过：**Step 1（登录接口，用当前用例账号密码/凭据）**获取 `token` 及服务端 `Set-Cookie` → **Step 2（创建会话接口）**携带登录 `token`/Cookie（含跨域名认证 Cookie 透传）换取 `conversationId` → **Step 3（SSE 流式对话接口）**携带 `conversationId`、`token`，并**将换回来的 `token`/字段写入指定 Cookie 名**一同发出；
   - 现状 `PreHookConfig` 仅支持**单步**前置请求、仅支持解析 JSON body（不支持提取 `Set-Cookie` 与响应头），也缺少按执行隔离的 CookieJar 与显式 `cookies_template` 合并注入机制，且 `pre_hook.path` 未走模板渲染。
2. **ToC 多测试账号需要「每执行独立登录、Token 直传覆盖与条件跳过」**：
   - ToC 仿真测试中不同用例通过 `TestCase.request_variables` 携带各自测试账号/密码（走完上述多步前置与 Cookie 链路）或直接传入 `auth_token`（内网测试号无需前端掩码与加密表单复杂度）；
   - 为确保每次执行拿到的 `conversationId`/Session 与 CookieJar 100% 物理隔离、彻底避免同号并发下 Token/Cookie/Session 相互污染或被 Redis 持久化泄露，**采用“每次执行独立跑完整登录 + 建会话链路、不跨执行复用账号 Token”的干净设计**；
   - 当前虽支持按执行新建 `TargetApiAdapter`（变量优先级：`运行时 > 用例 request_variables > 前置提取 > 环境变量`），但仍缺少：
     - **多步流水线与步级变量传递**：Step 1 登录提取的 `token`/Cookie 无法传递给 Step 2 创建会话；
     - **条件跳过（`skip_if`）**：用例已在 `request_variables` 直接传入 `auth_token` 时，无法跳过前置登录步骤。
3. **运行底座（如 GDE 等外部 Agent 运行/观测平台）绑定与事后异步调用链回填需求**：
   - 被测对话响应本身往往只有回复文本，**模型思考过程、隐式工具调用、SQL/内部调用链详情**留存在外部运行底座（当前为 GDE，未来可能对接其他平台）；
   - 这些底座常同时存在「实时会话级汇总接口（如按 `session_id` 拉整段会话，但缺思考与隐藏工具）」与「异步延迟上报的明细接口（对话刚结束查不到、无直接匹配 Key，需先列表查询再条件过滤后逐个查详情）」；
   - 如果由核心引擎逐家硬编码，系统会迅速耦合失控；平台必须做的是**标准抽象收口 + 并发安全写回机制 + 配置化/插件化双扩展点 + 详尽定制文档**。

### 1.2 核心目标（Goals）

1. **多步前置编排与双向 CookieJar（`Pre-Hook Pipeline`）**：平滑升级 `pre_hook` 为有序 `pre_hooks[]`（100% 兼容存量单步配置），支持 `body` / `header` / `cookie` 三元提取、`path` 渲染、`skip_if` 条件跳过、跨主机 `Set-Cookie` 桥接、单执行完全隔离 `CookieJar` 及显式 `cookies_template` 注入。
2. **每执行全隔离认证与会话模型（零跨执行 Token/Cookie 复用）**：所有测试账号（无论异号还是同号多用例）每次执行均以独占 `TargetApiAdapter` + 独占 `httpx.Cookies()` 顺序执行前置步骤与对话，保证不同用例、不同账号及同账号多次运行之间的 Token、Session 与 Cookie 100% 物理隔离，Valkey 中**零用户 Token 缓存**。
3. **运行底座（`TelemetryProvider`）抽象收口与可插拔异步回填引擎**：新增可复用的 `TelemetryProvider` 配置实体（支持三层 L2 作用域）与 `ExecutionRecord` 回填状态机，核心框架统一负责**定时/退避重试调度、防竞态合并写入 `TurnTrace` 与冷盘 `.json.zst`**；对外提供 **「声明式 HTTP 配置管线」** 与 **「Python SPI 插件注册 (`BaseTelemetryProvider`)」** 两种扩展方式。
4. **交付即用级《外部底座 Trace 回填定制开发规范》**：随本文档第 5 节给出标准接口契约、GDE 类似「列表过滤 → 异步详情补全」的完整定制代码骨架、安全红线与本地自测模板，让后续业务线开发者无需改动平台内核即可快速对接任意运行底座。

### 1.3 非目标（Non-Goals）

- **不实现跨执行的用户认证 Token/Cookie 共享缓存**：每条执行独立登录并新建会话（单次执行内的多轮对话仍复用本执行的 `TargetApiAdapter` 粘性 Token 与 CookieJar），不维护 Valkey 用户认证缓存、Singleflight 锁与 401 跨执行刷新状态机。
- **不在平台主干代码内置 GDE 私有业务接口与硬编码过滤规则**：核心仓仅交付抽象 SPI、通用声明式 HTTP 采集器及完整定制开发示例/文档；具体对接 GDE 某套环境 URL/字段匹配逻辑作为独立可插拔 Provider 按本文第 5 节规范接入。
- **不将异步延迟回填绑定为“实时判分阻塞条件”**：默认不拖慢主对话执行、不占用执行并发槽位与 `case_hard_timeout_seconds`；主对话完成即用同步拿到的数据完成判分，异步回填数据合并入 `TurnTrace`/冷盘 `.json.zst` 供 Trace 复盘、导出与事后分析使用（若后续少数任务确实需同步等待，预留开关配置，但不作为本轮默认路径）。
- **不新增用例级加密表单与密码掩码复杂度**：内部测试账号凭据继续直接复用现有 `TestCase.request_variables` 载体。

---

## 2. 总体架构与执行隔离时序

```mermaid
flowchart TB
    subgraph Config["配置层（多租户 RLS / L2 协同）"]
        CASE["TestCase\nrequest_variables（account/token/env vars）"]
        ENV["Environment\npre_hooks[] · cookies_template\nmTLS / basic_auth · telemetry_provider_id"]
        TP["TelemetryProvider（L2 三级共享）\nprovider_type（GENERIC_HTTP / CUSTOM_SPI）\n底座 URL · 专属鉴权 · 采集配置"]
    end

    subgraph Runtime["执行期适配层（每条 Execution 独占 TargetApiAdapter + 独立 CookieJar）"]
        HOOKS["pre_hooks[] 顺序流水线（单执行隔离 · 不跨执行复用 Token）\nStep 1 登录（支持 skip_if）-> Step 2 建会话（独立 convId）\n支持 body/header/cookie 三元提取与跨域 Set-Cookie 桥接"]
        CHAT["主对话 SSE/JSON 请求（多轮复用本执行 CookieJar 与变量）\n自动合并 服务端 Set-Cookie + step.cookies + cookies_template"]
    end

    subgraph Telemetry["可扩展异步回填总线（零重型新中间件）"]
        SYNC["阶段 A：低超时同步钩子（可选）\n如 session 级实时汇总补全"]
        ASYNC["阶段 B：Cron/Worker 异步退避队列\npending -> partial -> enriched/failed\n调用 Plugin SPI 或 Declarative HTTP"]
        MERGE["幂等合并写入器\n围栏校验(reclaim_count) -> Coalesce TurnTrace & .json.zst"]
    end

    CASE --> HOOKS & CHAT
    ENV --> HOOKS & CHAT
    TP -.可选绑定.-> ENV
    HOOKS --> CHAT
    CHAT --> SYNC --> MERGE
    CHAT -- "若未补全 / 需异步详情" --> ASYNC --> MERGE
```

### 每执行完全隔离的多步鉴权与独立会话时序图

```mermaid
sequenceDiagram
    participant E1 as 执行1（账号 u_alice / 独立 CookieJar_1）
    participant E2 as 执行2（账号 u_alice / 独立 CookieJar_2）
    participant E3 as 执行3（账号 u_bob / 独立 CookieJar_3）
    participant S1 as 下游登录接口
    participant S2 as 建会话接口
    participant LLM as Agent 流式对话接口

    Note over E1,E3: 所有执行均不跨用例复用 Token/Cookie：各自独立登录 + 各自独立建会话

    par 执行1 与 执行2（同账号）与 执行3（不同账号）各自隔离跑完前置链
        E1->>S1: POST /login（username=u_alice）-> tok_1 + Set-Cookie(sso_1)
        E1->>S2: POST /conversation（带 tok_1 + sso_1）-> conv_101
        E1->>LLM: POST /chat（conv_101 + Cookie: x-auth-token=tok_1; sso_1）
    and
        E2->>S1: POST /login（username=u_alice）-> tok_2 + Set-Cookie(sso_2)
        E2->>S2: POST /conversation（带 tok_2 + sso_2）-> conv_102
        E2->>LLM: POST /chat（conv_102 + Cookie: x-auth-token=tok_2; sso_2）
    and
        E3->>S1: POST /login（username=u_bob）-> tok_3 + Set-Cookie(sso_3)
        E3->>S2: POST /conversation（带 tok_3 + sso_3）-> conv_103
        E3->>LLM: POST /chat（conv_103 + Cookie: x-auth-token=tok_3; sso_3）
    end
```

---

## 3. 多步前置编排（`pre_hooks[]`）、执行隔离与双向 Cookie 管理

### 3.1 `Environment` 模型与 Schema 平滑扩展

在 [`models/environment.py`](../../backend/agent_eval/models/environment.py) 与 [`schemas/environment.py`](../../backend/agent_eval/schemas/environment.py) 中采用**零破坏前向兼容设计**：

1. **数据库字段扩展（Alembic `expand-only`）**：
   - `environment` 表新增：
     - `pre_hooks`（`JSON`, `nullable=True`）：有序多步前置配置数组；未配置时自动兼容回退读取既有单步 `pre_hook` 列；
     - `cookies_template`（`JSON`, `nullable=True`）：主对话请求的显式 Cookie 键值映射（例如 `{"auth_token": "{{auth_token}}", "uid": "{{userid}}"}`）；
     - `telemetry_provider_id`（`ForeignKey("telemetry_provider.id", ondelete="SET NULL")`, `nullable=True`）；
     - `telemetry_binding`（`JSON`, `nullable=True`）：当前环境传给绑定底座的参数（如 `{"agent_id": "...", "gde_env": "qa"}`）。
2. **向后兼容读取规则**：
   - 保存环境时，若老前端/MCP 传单对象 `pre_hook`，后端写入时自动兼容；
   - 执行期读取优先取 `env.pre_hooks`（非空数组）；否则若 `env.pre_hook.enabled == True`，自动包装为单元素列表；
   - [`environment_collab.py`](../../backend/agent_eval/api/v1/environment_collab.py#L78-L90) 的 `_PROTOCOL_FIELDS` 与 [`secret_masker.py`](../../backend/agent_eval/core/secret_masker.py) 的 `mask_pre_hook()` 同步扩展覆盖 `pre_hooks` 与 `cookies_template`（含脱敏任意非 `{{ var }}` 字面量密钥/Cookie，同时 `DEV ↔ QA` 克隆保留协议骨架）。

### 3.2 `PreHookStep` 完整数据结构契约

```python
class ExtractRule(BaseModel):
    """三元提取规则：支持 body JSONPath / response headers / Set-Cookie。"""
    source: Literal["body", "header", "cookie"] = "body"
    expr: str  # source="body" 为 JSONPath；header 为不区分大小写头名；cookie 为 Cookie 键名
    required: bool = True

class PreHookStep(BaseModel):
    step_id: str = Field(min_length=1, max_length=64)
    name: str = ""
    enabled: bool = True
    # 条件跳过（Jinja2 沙箱布尔表达式）：为 True 时跳过该步骤（例如用例直传 auth_token 时跳过登录）
    skip_if: str | None = None

    # ---- HTTP 请求配置 ----
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    # 可选独立底座地址（解决登录中心与 Agent 网关不同域名场景）；为空默认拼接当前 env.base_url
    base_url: str | None = None
    # 支持模板渲染（如 "/api/v1/sessions/{{userid}}"），仍严守禁止协议绝对 URL 逃逸
    path: str = "/"
    headers: dict[str, str] = Field(default_factory=dict)
    # 步级显式 Cookie 映射，并与本执行 CookieJar 自动合并
    cookies: dict[str, str] = Field(default_factory=dict)
    # 跨域 Cookie 桥接开关：当登录步 base_url 与 Agent 网关域名不同时，允许把该步 Set-Cookie 提取进执行 Cookie 池透传
    forward_cookies_across_hosts: bool = True
    body: Any = None

    # ---- 提取规则 ----
    # 支持简写 {"auth_token": "$.data.token"}（默认 source="body"）或完整 ExtractRule 对象
    extract: dict[str, str | ExtractRule] = Field(default_factory=dict)
    # 兼容老配置：仅当 extract 为空时生效
    token_jsonpath: str | None = None
    token_var: str = "auth_token"
```

### 3.3 单执行隔离状态机、变量覆盖与双向 CookieJar

1. **流水线执行规则（每条 Execution 独立运行，单执行多轮内粘性保持）**：
   - 每条执行准备阶段初始化独立 `TargetApiAdapter`（内持**仅属于本执行的私有 `_hook_variables` 与独立 `httpx.Cookies()`**），变量初始池：`env.variables` 合并 `case.request_variables`；
   - 首轮对话前在 `adapter` 实例锁内运行一次 `pre_hooks[]`（同一次执行的多轮对话 2..N 复用首轮登录的 `token`/会话与 `CookieJar`；**绝不跨执行实例共享或写回 Valkey**）；
   - 按序执行 `step_i`：
     1. **评估 `skip_if`**：在当前变量池上用 [`templating/engine.py`](../../backend/agent_eval/services/templating/engine.py) 沙箱求值；若为真则跳过本步（继续下一步，不破坏已有变量）；
     2. **渲染并请求**：对 `path`、`headers`、`cookies`、`body` 全量渲染（已包含前一步提取出的变量与本用例 `request_variables`）；`base_url` 与目标路径经 [`net_guard.py`](../../backend/agent_eval/core/net_guard.py) SSRF 校验后发起请求；
     3. **三元提取与 Cookie 接管**：按 `extract` 从响应 `body` / `header` / `cookie` 提取变量写入本执行 `self._hook_variables`；服务端下发的 `Set-Cookie` 自动进入本执行独占的 `CookieJar`（当 `forward_cookies_across_hosts=True` 时，同步捕获写入本执行跨域 Cookie 映射供后续不同域名网关携带）。
2. **变量优先级与 `request_variables` 直接作 Token**：
   - 合并顺序：**`运行时变量（session_id/query/turn/idempotency_key） > 用例级 request_variables > 本执行前置步骤提取（后步覆盖前步） > 环境变量池`**；
   - 因此若某条用例直接在 `request_variables` 填入 `{"auth_token": "custom_tok"}`（且登录步配了 `skip_if: "auth_token is defined and auth_token"`，或未配跳过时同名覆盖），可直接把用例变量作为主接口 Token 使用。
3. **双向 CookieJar 与 `cookies_template` 合成规则**：
   - 每个 `TargetApiAdapter` 实例独占 `httpx.Cookies()`，**不使用进程级全局 Client 或共享 CookieJar**；
   - 每次发出 HTTP 请求前按优先级组装 Cookie 头部：`前置步骤积累的 Set-Cookie（含跨域名桥接 Cookie） → 当前步 step.cookies / 主请求 cookies_template（同名键值以显式模板覆盖）`；
   - **安全与脱敏**：
     - 进入 Trace（`request_payload.headers` / `response_payload.headers`）之前，Cookie 头部与含敏感关键字的变量必须经过 [`secret_masker.py`](../../backend/agent_eval/core/secret_masker.py) 全量打码；
     - **越权防护**：QA 共享环境开启 `allow_dev_debug=True` 供 DEV 借用单条调试时，仅在后端代理内安全执行前置链与对话，回传给 DEV 前端的调试详情必须彻底脱敏 `Cookie`/`Authorization`/所有提取出的密钥变量。

### 3.4 典型 ToC 多测试账号「多步鉴权 + 双向 Cookie」配置示例与混跑边界

同一套环境中，多条 ToC 用例均完整走完「**各自登录 → 各自建会话 → 带 Token 与组合 Cookie 流式对话**」的典型配置与行为如下：

```json
{
  "pre_hooks": [
    {
      "step_id": "toc_login",
      "name": "ToC 用户登录",
      "skip_if": "auth_token is defined and auth_token",
      "method": "POST",
      "base_url": "https://sso.internal.example",
      "path": "/api/toc/login",
      "body": { "account": "{{username}}", "password": "{{password}}" },
      "extract": {
        "auth_token": { "source": "body", "expr": "$.data.token" },
        "sso_ticket": { "source": "cookie", "expr": "SSO_TICKET", "required": false }
      },
      "forward_cookies_across_hosts": true
    },
    {
      "step_id": "create_conv",
      "name": "创建独立会话",
      "method": "POST",
      "path": "/api/agent/conversation",
      "headers": { "Authorization": "Bearer {{auth_token}}" },
      "cookies": { "uid": "{{username}}" },
      "body": { "userId": "{{username}}" },
      "extract": {
        "conversation_id": { "source": "body", "expr": "$.data.conversationId" },
        "gw_session_cookie": { "source": "cookie", "expr": "GW_SID", "required": false }
      }
    }
  ],
  "cookies_template": {
    "x-auth-token": "{{auth_token}}",
    "x-user-id": "{{username}}",
    "GW_SID": "{{gw_session_cookie | default('')}}"
  }
}
```

- **混跑行为确定性（彻底零串号）**：
  1. 用例 1~5 均配 `username="u_alice"`：并发或串行跑 5 条时，**各自独立走 5 次 Step 1 登录 + 5 次 Step 2 建会话 + 5 个隔离 `CookieJar`**，生成 5 个互不关联的 `auth_token` 与 `conversation_id`，任何单次登录/会话失效互不影响；
  2. 用例 6 配 `username="u_bob"`：独立用 `u_bob` 凭据走完 Step 1 → Step 2 → Step 3；
  3. 用例 7 直接在 `request_variables` 配 `{"username": "u_vip", "auth_token": "tok_vip"}`：`skip_if` 命中跳过 Step 1 登录，直接用 `tok_vip` 跑 Step 2 建会话并写入主对话 `Cookie`；
  4. 若某账号 `u_bob` 密码错误导致 Step 1 失败，只影响 `u_bob` 当前执行；
  5. 前端环境表单试跑/探活支持传入临时调试 `debug_variables`（如 `username`/`password`），无需修改环境变量即可验证整条 ToC 多步链与 Cookie 组装。

---

## 4. 运行底座抽象（`TelemetryProvider`）与异步 Trace 回填框架

### 4.1 `TelemetryProvider` 数据模型与环境变量绑定（解耦复用）

新增 `telemetry_provider` 表（继承 `TimestampMixin` + `HybridProjectScopedMixin`，天然支持 **`PLATFORM → DOMAIN → PROJECT` L2 三级就近复用**与 PostgreSQL RLS 隔离）：

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` / `project_id` / `domain_id` | Int（Hybrid L2） | 支持域级（DEV/QA 共用同一套内部 GDE 底座）或项目私有绑定 |
| `code` / `name` | String(64) / String(128) | 底座编码（如 `gde-qa-cluster`）与显示名 |
| `provider_type` | String(48) | 插件类型：`GENERIC_HTTP`（纯配置内置） \| 自定义注册名（如 `gde_custom`） |
| `base_url` | String(512) | 运行底座观测平台根地址（保存与出站前强制过 `net_guard` SSRF 校验） |
| `auth_config` | JSON（加密字段按 `secret_masker` / Fernet 存） | 底座独立鉴权（Basic / Bearer Token / Header / mTLS），与被测 Agent 鉴权隔离 |
| `sync_timeout_seconds` | Float（默认 `3.0`） | 阶段 A 同步尝试最大等待秒数（绝不拖慢主执行） |
| `async_retry_delays` | JSON（默认 `[5, 15, 45, 120]`） | 阶段 B 异步退避延迟秒数序列，决定最大重试次数 |
| `collector_config` | JSON | `GENERIC_HTTP` 管线声明或定制插件参数字典 |
| `max_concurrency` | Int（默认 `20`，`1–1000`） | 单底座跨环境共享遥测调用并发上限（演进详见 [`ARCH-008`](008-concurrency-governance-and-capacity.md)） |
| `is_active` | Boolean | 停用后绑定环境自动跳过回填，不报错阻断评测 |

**`Environment` 绑定关系**：
- `Environment.telemetry_provider_id` 指向绑定的底座（为空则跳过所有外部回填，100% 兼容原有环境）；
- `Environment.telemetry_binding`（JSON）：存放具体到该被测环境的参数，例如 `{"agent_code": "bill-qa-v2", "channel": "仿真", "sync_enabled": true, "async_enabled": true}`（**仅用于非敏感环境参数，严禁存放密钥或令牌；密钥统一放入 `TelemetryProvider.auth_config`**）。

### 4.2 `.json.zst` 冷盘零表扩张扩展 + 最小调度状态列

调用链明细不用于 SQL 条件检索，且单笔详情打开时 [`hydrate.py`](../../backend/agent_eval/services/storage/hydrate.py#L171-L195) 本就会读取并解压一次 `exec_{id}.json.zst`，因此遵循 **「明细全落 Zstd 磁盘、PG 表结构近乎零变更」** 原则：

- **`turn_trace` 表（PG）：零新数据库列！**
  - **严格保留既有的同步预制字段不动**：PG 与冷盘原有 `tool_calls`、`generated_sql`、`raw_db_data`、`intent`、`api_params` 保持原样，**仅代表主对话接口同步返回并经环境 `extractors` 解析出的实时轨迹**；
  - **`HEAVY_TRACE_FIELDS` 新增冷盘键 `telemetry_tracks`（仅写磁盘 `.json.zst`，PG 无对应列）**：
    - 写入端由 `trace_store.save_execution_trace(..., merge=True)` 直接合并进 `.json.zst` 的 `turns.{turn_index}.telemetry_tracks`；
    - 读取端由 `hydrate.py` 解压 `.json.zst` 后注入内存临时属性，`TurnTraceOut` 仅在 API 响应 Schema 增加可选字段 `telemetry_tracks: dict | None = None`（气泡摘要与抽屉展示直接由前端根据 `telemetry_tracks` 计算呈现，无需任何 `telemetry_summary` 数据库列）；
    - **按 `track_key` 分轨独立保存**（如 `session_sync` 存实时会话接口数据、`detail_async` 存异步 `trace-detail` 数据，两套甚至多套采集源**独立共存、互不覆盖**）：
      1. `track_label` / `status` / `fetched_at` / `trace_url`；
      2. `model_thinking`：模型推理/思考过程长文本（独立展示）；
      3. `data_queries: list[DataQueryTrace]`：**单轮多次 SQL / Cypher 查询与结果的一等公民列表**（逐条保留语句、参数、数据源、耗时、状态及结构化 `columns`/`rows` 二维结果或原始返回）；
      4. `nodes: list[TelemetryStepNode]`：外部底座真实步骤列表（支持 `parent_id` 层级、耗时、`hidden` 标记及任意异构 `input`/`output`）；
      5. `raw_payload`：该来源的原始响应留底（折叠查看）。
- **`execution_record` 表（PG）：仅保留 3 个极轻异步调度列（其余错误与元数据均入 `.json.zst`）**：
  - 仅用于让 `cron` 秒级扫描待退避重拉任务，避免全盘遍历文件：
    - `telemetry_status`：`String(16)`，`NONE` | `PENDING` | `PARTIAL` | `ENRICHED` | `FAILED`
    - `telemetry_attempts`：`Integer`（默认 `0`）
    - `telemetry_next_retry_at`：`DateTime`（配合部分索引 `(telemetry_status, telemetry_next_retry_at)`）
  - 底座回填的报错详情 `last_error` 与会话级摘要 `telemetry_meta` 均写入 `.json.zst` 根节点的 `"telemetry"` 字段，`execution_record` 不增加大文本/大 JSON 列（当开启 `trace_inline_fallback` 且磁盘不可写时再按既有降级策略处理或记录摘要）。

### 4.3 双阶段执行管道与并发安全合并契约

1. **阶段 A（主对话完成后的轻量同步钩子，可选）**：
   - 在 `executor.py` 完成全部轮次对话、进入或紧接 `_finalize()` 前，若环境绑定了启用中的 `TelemetryProvider` 且开启同步步骤：
   - 以 `asyncio.timeout(provider.sync_timeout_seconds)`（默认 3s）尝试调用 `collect_session_sync(ctx)`（如实时 `session/list` 写入 `track_key="session_sync"`）：
     - 成功则将对应轨道合并写入冷盘 `.json.zst` 的 `turns.{idx}.telemetry_tracks["session_sync"]`；若不需要异步步骤则直接置 `telemetry_status = "ENRICHED"`；
     - 若超 3s 仍未返回、或底座配置了异步明细阶段，**立即放弃等待并正常完成判分与终态提交**，同时将 `telemetry_status = "PENDING"`（或 `"PARTIAL"`）及 `telemetry_next_retry_at = now() + delays[0]` 落库——**彻底保证主链路吞吐与判分 SLA 零受影响**。
2. **阶段 B（异步退避回填调度，复用 `cron_main.py`）**：
   - 在 [`cron_main.py`](../../backend/agent_eval/cron_main.py) 现有分布式锁循环架构中增加轻量 `_telemetry_backfill_loop`（间隔 `5s`～`10s`，Redis 锁互斥防重，单批限制 e.g. 50 条）：
   - 按 `telemetry_status IN ('PENDING', 'PARTIAL') AND telemetry_next_retry_at <= now()` 查询候选（普通扫描）；真正写入前在 `_commit_result` 内用 `SELECT ... FOR UPDATE SKIP LOCKED` 行锁比对 `reclaim_count`、`telemetry_status` 与 `telemetry_attempts`，识别 PENDING→PENDING / PARTIAL→PARTIAL 并发重入；Redis 锁 TTL 覆盖单批最坏耗时并预留 10s 收敛窗口，防止锁提前过期；
   - 按 `project_id` 注入 `open_scoped_session(project_id)` 后调用对应 Provider 的 `collect_turns_async(ctx)`（写入 `track_key="detail_async"` 等目标轨道，**不覆盖 `session_sync`**）；
   - **返回三种语义结果**（由框架统一状态转移）：
     - `COMPLETE(patches)`：按 `track_key` 合并写入 `.json.zst` 并置 `ENRICHED`；
     - `RETRY_LATER(partial_patches?, reason)`：若本次拿到部分轮次或部分轨道先增量合入 `.json.zst`，同时 `attempts += 1`；未超 `len(async_retry_delays)` 则计算下一 `next_retry_at` 保持 `PENDING/PARTIAL`，耗尽则落 `FAILED`（错因写入 `.json.zst`）；
     - `PERMANENT_ERROR(reason)`：直接收口 `FAILED`（错因写入 `.json.zst`）。
3. **手工触发即时重拉**：提供 `POST /api/v1/executions/{execution_id}/telemetry/refresh`（校验当前项目读写权限，限流防刷），支持排查时在 Trace 页一键立即触发重新拉取并合并。
4. **安全合并红线（`Merge Safety`）**：
   - 合并更新冷盘 `.json.zst`（调用 `trace_store.save_execution_trace(..., merge=True)` 按 `track_key` 整轨原子替换 `turns.{idx}.telemetry_tracks.{track_key}`，并深度合并根键 `telemetry`）必须在 `FOR UPDATE` 行锁下核对：
     1. **严禁覆盖**原 `TurnTrace` 的 `query`、`final_answer`、`tool_calls`、`generated_sql`、`raw_db_data`、`latency_ms`、`ttft_ms` 及 `ExecutionRecord.status`/`pass_flag`/`total_score`；仅按 `track_key` 幂等更新 `.json.zst` 对应轨道；
     2. 若期间该执行被 Worker 回收重跑（`reclaim_count` 递增或 `status == QUEUED`），立即丢弃过期回填结果（同 Worker 围栏思想）。
5. **调用层并发保护与高并发演进（`ARCH-008`）**：
   - 阶段 A 同步尝试、阶段 B 后台回填与手工重拉统一在遥测调用层通过 `provider_slot`（Valkey ZSET `slot:provider:{provider_id}`）受 `TelemetryProvider.max_concurrency` 保护，不在 Worker 抢占层持有；阶段 A 拿不到槽位降级 `PENDING`（含仅同步底座补拉闭环），阶段 B 跳过不递增 `telemetry_attempts` 并带抖动顺延重试，详见 [`ARCH-008`](008-concurrency-governance-and-capacity.md#34-provider-调用层槽位与阶段-ab-状态机闭环)。

### 4.4 前端 Trace 界面展示规范（多套调用链共存 + SQL/Cypher 多次执行与结果直视）

围绕 [`CaseTraceInspector.vue`](../../frontend/src/views/components/CaseTraceInspector.vue)、[`TurnBubble.vue`](../../frontend/src/views/components/case-trace/TurnBubble.vue) 与 [`TurnDrawer.vue`](../../frontend/src/views/components/case-trace/TurnDrawer.vue) 做增量展示设计：

1. **执行页头回填状态条**：
   - 当环境绑定了外部底座时，页头展示独立状态胶囊：`等待异步回填 (PENDING)` / `部分轨道已就绪 (PARTIAL)` / `全量轨道已补齐 (ENRICHED)` / `回填失败 (FAILED)` + **「重拉调用链」按钮**（处 `PENDING/PARTIAL` 时支持点击或轻量自动刷新；`FAILED`/`ENRICHED` 也允许手工重拉，`FAILED` 会重置退避计数）。
2. **对话气泡轻摘要（`TurnBubble.vue`）**：
   - 原有顶部「N 步 / 调用链未记录」（对应同步 `tool_calls`）保持不变；
   - 当本轮解压返回的 `turn.telemetry_tracks` 非空时，气泡底部附带一行轻量点击入口，由前端直接统计呈现多套轨道及查数次数，例如：
     `外部链路：会话实时链 ✓ · 异步深度链 ✓ ｜ 含思考 ｜ SQL ×2 · Cypher ×1`（点击直达右侧抽屉对应轨道）。
3. **抽屉「执行」Tab 升级为「多来源轨道切换 + 数据查询直视面板」**：
   - **多套调用链轨道切换器（Track Switcher）**：顶部横向分段按钮按实际存在的来源动态渲染，**所有轨道互不覆盖、一键同台切换对照**：
     - `接口响应调用链 (同步)`：继续渲染原生 [`ChainList.vue`](../../frontend/src/views/components/case-trace/ChainList.vue) + 原 `generated_sql` / `raw_db_data`（零破坏）；
     - 外部轨道 `A`（如 `底座会话链 · 实时`）与外部轨道 `B`（如 `底座深度链 · 异步详情`）：各自独立渲染以下三个专属面板：
       1. **模型思考过程（Thinking）**：可折叠长文本卡片，支持一键复制推理内容；
       2. **SQL / Cypher 多次执行与查询结果专区（核心亮点）**：
          - 按 `seq` 顺序逐条列出本轮所有 SQL / Cypher 调用卡片（如 `#1 CYPHER · 86ms · 返回 4 行`、`#2 SQL · 42ms · 返回 0 行`、`#3 SQL · 51ms · 成功`），支持「全部展开 / 仅看异常或空结果」；
          - 每张卡片**上区**等宽高亮展示完整 `SQL` / `Cypher` 语句（带一键复制、数据源标识与绑定参数 `params`）；
          - 每张卡片**下区**紧邻展示**该次执行后的查询结果**：若回填了 `columns + rows`，**直接渲染为可横向滚动的结构化结果表格**（默认展示前 20 行 + 总行数/截断提示）；若为图对象/非二维表或报错，则显示格式化 JSON 或红色报错详情，让排查者一眼看清每次查数逻辑与返回值；
       3. **完整底座调用链步骤（Timeline / Nodes）**：按外部底座真实结构展示节点（标记 `隐藏调用`、`耗时`、`状态`），支持展开每步原始 `input`/`output` 及底部折叠查看本轨道 `raw_payload`。

---

## 5. 双模式定制能力与《外部底座 Trace 回填定制开发规范》

为了让你在不需要平台核心发大版本改主引擎的前提下，既能配置化快速对接标准平台、又能针对类似 **GDE「无直接 Key + 列表多条件过滤 + 异步延迟详情」** 的恶心接口写出干净定制插件，平台提供以下两套标准能力与落地开发文档（后续实施时同步沉淀为 `GUIDE-006`）：

### 5.1 模式 A：声明式通用 HTTP 采集器（`GENERIC_HTTP` · 零代码配置）

适用于接口规范、通过常规 JSONPath 即可过滤和映射的观测平台。在 `TelemetryProvider.collector_config` 中声明：

```json
{
  "sync_session_step": {
    "enabled": true,
    "method": "GET",
    "path": "/api/session/list",
    "query_params": { "sessionId": "{{session_id}}" },
    "turns_array_path": "$.data.items[*]",
    "turn_match_by": "index_or_query",
    "track_key": "session_sync",
    "track_label": "底座会话实时链",
    "field_mapping": {
      "nodes": "$.steps[*]",
      "data_queries_rule": {
        "from_nodes_where": "$.kind in ['SQL', 'CYPHER']",
        "statement_path": "$.input.query",
        "result_path": "$.output"
      }
    }
  },
  "async_detail_pipeline": {
    "enabled": true,
    "track_key": "detail_async",
    "track_label": "底座深度异步链",
    "search_step": {
      "method": "POST",
      "path": "/api/trace/query-list",
      "body": {
        "agentCode": "{{binding.agent_code}}",
        "startTime": "{{execution_started_ms - 5000}}",
        "endTime": "{{execution_finished_ms + 30000}}"
      },
      "items_path": "$.data.records[*]"
    },
    "filter_match_rules": {
      "strategy": "ALL_MATCH",
      "predicates": [
        { "item_field": "$.userQuery", "equals_turn_field": "query", "normalize": "trim" },
        { "item_field": "$.userId", "equals_var": "userid", "optional": true }
      ]
    },
    "detail_step": {
      "method": "GET",
      "path": "/api/trace/detail",
      "query_params": { "traceId": "{{matched.traceId}}" },
      "field_mapping": {
        "model_thinking": "$.data.reasoningContent",
        "nodes": "$.data.spans[*]",
        "data_queries_path": "$.data.dbExecutions[*]",
        "data_query_schema": {
          "engine": "$.engine",
          "tool_name": "$.toolName",
          "statement": "$.script",
          "params": "$.params",
          "status": "$.status",
          "latency_ms": "$.costMs",
          "columns": "$.result.columns",
          "rows": "$.result.rows",
          "raw_result": "$.result"
        }
      }
    }
  }
}
```

### 5.2 模式 B：Python 插件扩展接口（`BaseTelemetryProvider` SPI · 针对 GDE 等深度定制场景）

当碰到**复杂动态分页、多级嵌套签名、列表需模糊时间窗口+摘要交集排序过滤、多段流合并**等纯 JSON 配置表达力不够的平台时，使用标准 Python SPI 插件接入：

#### 1. 平台暴露的核心 SPI 契约（`backend/agent_eval/services/telemetry/base.py`）

```python
@dataclass(frozen=True, slots=True)
class TurnInputSnapshot:
    turn_index: int
    query: str
    final_answer: str | None
    session_id: str | None
    started_at: datetime
    finished_at: datetime | None
    request_payload: dict[str, Any] | None
    response_metadata: dict[str, Any] | None

@dataclass(frozen=True, slots=True)
class TelemetryCollectContext:
    execution_id: int
    trace_uid: str
    project_id: int
    session_id: str | None
    started_at: datetime
    finished_at: datetime | None
    hook_variables: dict[str, Any]      # 同步：conversationId + 前置提取字段；异步：conversation_id/conversationId 别名 + telemetry_binding.hook_variables 显式声明的标量
    request_variables: dict[str, Any]   # 包含用例 userid / request_variables
    binding_config: dict[str, Any]      # 来自 Environment.telemetry_binding
    provider_config: dict[str, Any]     # 来自 TelemetryProvider.collector_config
    turns: tuple[TurnInputSnapshot, ...]
    http_client: httpx.AsyncClient      # 平台托管：已预装底座 mTLS/Header/SSRF守卫，禁止自建 client

@dataclass(slots=True)
class DataQueryTrace:
    """单轮内每次 SQL / Cypher 查询语句与结果的标准化条目（支持一轮多次执行）。"""
    seq: int
    engine: Literal["SQL", "CYPHER", "OTHER"]
    tool_name: str
    statement: str
    datasource: str | None = None
    params: dict[str, Any] | list[Any] | None = None
    status: Literal["SUCCESS", "ERROR"] = "SUCCESS"
    latency_ms: float | None = None
    row_count: int | None = None
    columns: list[str] | None = None
    rows: list[Any] | None = None
    raw_result: Any = None
    error_message: str | None = None

@dataclass(slots=True)
class TelemetryStepNode:
    """外部运行底座步骤节点（保留外部异构结构，不与主 tool_calls 混杂）。"""
    node_id: str
    kind: str                      # LLM / SQL / CYPHER / HTTP / TOOL / PLAN / RETRIEVE
    name: str
    parent_id: str | None = None
    status: str = "OK"
    latency_ms: float | None = None
    hidden: bool = False
    input_data: Any = None
    output_data: Any = None
    raw: dict[str, Any] | None = None

@dataclass(slots=True)
class TelemetryTrackPayload:
    """单套外部调用链轨道（例如 session_sync 与 detail_async 各自独立共存）。"""
    track_key: str                 # "session_sync" / "detail_async" / 自定义标识
    track_label: str               # 前端展示标签
    status: Literal["READY", "PENDING", "MISSING", "ERROR"] = "READY"
    model_thinking: str | None = None
    data_queries: list[DataQueryTrace] = field(default_factory=list)
    nodes: list[TelemetryStepNode] = field(default_factory=list)
    trace_url: str | None = None
    raw_payload: dict[str, Any] | None = None

@dataclass(slots=True)
class TurnTelemetryPatch:
    turn_index: int
    tracks: dict[str, TelemetryTrackPayload] = field(default_factory=dict)
    extra: dict[str, Any] | None = None  # 附加分析字段（落入冷盘）

class BaseTelemetryProvider(Protocol):
    provider_type: str
    display_name: str
    config_schema: dict[str, Any]  # 自动供前端渲染环境绑定与底座参数校验

    async def health_check(self, client: httpx.AsyncClient, config: dict[str, Any]) -> tuple[bool, str]: ...
    async def collect_session_sync(self, ctx: TelemetryCollectContext) -> TelemetryCollectResult: ...
    async def collect_turns_async(self, ctx: TelemetryCollectContext) -> TelemetryCollectResult: ...
```

#### 2. 开发者定制对接 GDE 类平台的标准 4 步步骤（后续直接固化为可复制开发手册）

1. **新建插件模块**：在 `backend/agent_eval/services/telemetry/plugins/` 下新建独立文件（例如 `gde_custom.py`，与核心模块解耦）；该目录由 `plugins/__init__.py` 使用 `pkgutil.iter_modules` 自动发现并导入，新建文件即生效，无需改注册表；
2. **实现 SPI 并注册**：用 `@register_telemetry_provider` 注册 `provider_type`：
   ```python
   @register_telemetry_provider
   class GdeCustomProvider:
       provider_type = "gde_custom"
       display_name = "GDE 内部观测回填插件"

       async def collect_session_sync(self, ctx: TelemetryCollectContext) -> TelemetryCollectResult:
           # 阶段 A：调用实时 /session/list 一次性拿会话级全轮次轻轨迹（独立写入 session_sync 轨道）
           if not ctx.session_id:
               return TelemetryCollectResult.retry_later("尚无 session_id，交由异步处理")
           resp = await ctx.http_client.get("/session/list", params={"sessionId": ctx.session_id})
           patches = parse_session_list_to_patches(resp.json(), ctx.turns, track_key="session_sync")
           # 若环境开启了异步详情补全，返回 PARTIAL 交由阶段 B 继续拉思考、SQL/Cypher 与隐藏工具
           return TelemetryCollectResult.partial(patches, reason="等待异步 trace-detail")

       async def collect_turns_async(self, ctx: TelemetryCollectContext) -> TelemetryCollectResult:
           # 阶段 B（cron 退避调用）：1. 查候选列表 -> 2. 匹配各轮次 -> 3. 拉 /trace/trace-detail（独立写入 detail_async 轨道）
           candidates = await query_gde_trace_list(ctx.http_client, ctx)
           matched = match_candidates_to_turns(candidates, ctx.turns, ctx.request_variables)
           if len(matched) < len(ctx.turns):
               # GDE 异步上报尚未全量落地：先返回已匹配的部分 + RETRY_LATER，等待下次退避重试
               partial_patches = await fetch_details_batch(ctx.http_client, matched, track_key="detail_async")
               return TelemetryCollectResult.retry_later(
                   reason=f"已匹配 {len(matched)}/{len(ctx.turns)} 轮，等待 GDE 异步落库",
                   patches=partial_patches,
               )
           full_patches = await fetch_details_batch(ctx.http_client, matched, track_key="detail_async")
           return TelemetryCollectResult.complete(full_patches)
   ```
3. **安全与工程硬规范（定制开发者必读清单）**：
   - **禁止自建 `httpx.AsyncClient`**：必须统一使用框架注入的 `ctx.http_client`，确保底座出站域名受 [`net_guard.py`](../../backend/agent_eval/core/net_guard.py) SSRF 白名单监管、禁用重定向、`follow_redirects=False` 并复用底座连接池与 mTLS；
   - **禁止手写 SQL 或直接写 `TurnTrace`**：插件只返回纯数据 DTO（`TurnTelemetryPatch`），统一由平台写入器在行锁 + RLS 上下文 + `redact_secrets` 脱敏下合并落库与 `.json.zst`；
   - **必须做好局部成功容错**：即使 5 轮中只有 3 轮能查到 `trace-detail`，也应通过 `partial_patches` 回传并触发退避重试，避免单轮缺失拖死整条 Trace。
4. **验证验收**：插件目录配套 Mock 测试断言工具基类（`TelemetryProviderContractTest`），提供录制样本结构 / Trace 脱敏等静态断言助手；插件作者可基于该基类组合自己的 Mock 传输层回归用例，无需真实外部底座。

---

## 6. 安全风险矩阵（Security Risk Matrix）

| 编号 | 风险场景 | 潜在后果 | 强制缓解措施 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| **SEC-01** | 多账号/并发执行间混用 `TargetApiAdapter` 或共享 `CookieJar` / Token | 账号 A 错拿到账号 B 的身份或会话，越权测试 | 不存在跨执行的 `AUTH` Token 共享缓存；每条 `Execution` 强制独占全新 `TargetApiAdapter`、`httpx.Cookies()` 与 `_hook_variables`，多轮对话仅在单执行内粘性保持 | 双账号并发及同账号 5 并发单测断言 5 次各自独立登录与建会话、CookieJar 互不串流 |
| **SEC-02** | 跨域名认证 Cookie 在 `forward_cookies_across_hosts` 模式下误透传给非授权第三方域名 | Cookie 意外发送到非环境绑定主机 | `pre_hooks[].base_url`、`TelemetryProvider.base_url` 与主环境域名保存与运行时双检过 `net_guard` SSRF 白名单，且仅收集显式配置的前置步骤 `Set-Cookie` 并注入本环境主对话 | 跨域步骤与 SSRF 阻断单测 |
| **SEC-03** | 多步前置或 `cookies_template` 中的 Token / Cookie 明文泄漏进 Trace 或调试响应 | 内部凭据在导出报表或跨阶段 DEV 代理调试时泄露 | `TargetResponse.request_payload` 与 `TurnTrace` 经过 [`secret_masker.py`](../../backend/agent_eval/core/secret_masker.py) 对 `cookie`/`token`/`authorization` 强制掩码；`allow_dev_debug` 代理不泄露 QA 共享凭据明文与登录 Cookie | 单测断言落库 `TurnTrace`、`.json.zst` 与 `allow_dev_debug` 返回均不含真实 Cookie/Token 明文 |
| **SEC-04** | 新增 `pre_hooks[].base_url` / `TelemetryProvider.base_url` 被用于 SSRF 探测内网 | 借前置步骤或观测底座配置探测云元数据/内网服务 | 保存与发起请求前双阶段强制调用 [`assert_url_syntax`](../../backend/agent_eval/core/net_guard.py) + [`assert_url_allowed`](../../backend/agent_eval/core/net_guard.py)；`path` 字段经模板渲染后仍校验相对路径不逃逸，`follow_redirects=False` | SSRF 阻断测试用例覆盖 `pre_hooks.base_url`、`path` 与 `TelemetryProvider.base_url` |
| **SEC-05** | `TelemetryProvider` 异步回填覆盖主对话结论、或绕过 PG RLS 串写其他项目数据 | 窜改已评测通过率，或造成跨租户数据写入 | 回填调度按 `project_id` 显式打开 `open_scoped_session(project_id)` 受 PG RLS 硬隔离；合并写入仅更新白名单扩展列与冷盘扩展键，且在 `FOR UPDATE` 锁内核对 `reclaim_count` | 低权限 `agenteval_app` 下验证跨项目 `TelemetryProvider` 不可见、回填不改写终态 |
| **SEC-06** | 外部插件/配置文件异常（如死循环匹配、超大响应或恶意载荷）打垮 `cron` 进程 | 异步回填失败导致调度守护进程阻塞或 OOM | 插件统一共用平台强超时、响应字节上限（同 `_MAX_RESPONSE_BYTES`）与退避次数上限；单条回填异常全捕获并落 `FAILED`，绝不中断调度主循环 | 故障注入单测（超时/畸形 JSON/异常抛错）验证 `cron` 存活与状态收敛 |

---

## 7. 分期交付路线与自动化验收标准

### 7.1 分期实施计划

- **Phase 1（多步前置编排 + 执行完全隔离 + 双向 CookieJar）**：
  - 数据库 Alembic 迁移新增 `environment.pre_hooks` / `cookies_template`；
  - 升级 [`target_api.py`](../../backend/agent_eval/services/adapter/target_api.py) 实现 `pre_hooks[]` 顺序流水线、`skip_if` 条件跳过、`body/header/cookie` 三元提取、跨域 `Set-Cookie` 桥接与每执行完全隔离的 `CookieJar` + `cookies_template` 合成（零跨执行 Token 缓存）；
  - 升级前端环境表单 [`SettingsView.vue`](../../frontend/src/views/SettingsView.vue)（支持可视化编排多步 `pre_hooks[]`、Cookie 注入项及 `debug_variables` 预览）与 [`environment_collab.py`](../../backend/agent_eval/api/v1/environment_collab.py) 脱敏克隆兼容。
- **Phase 2（`TelemetryProvider` 底座收口 + 异步回填调度引擎 + SPI/配置化实现）**：
  - Alembic 仅新增 `telemetry_provider`（L2 Hybrid）与 `execution_record` 的 3 个极轻调度状态列（`turn_trace` **零新数据列**，多轨内容全入冷盘 `.json.zst` 的 `telemetry_tracks` 并经 `hydrate.py` 注入 `TurnTraceOut`）；
  - 实现 `TelemetryProvider` CRUD + 探活 API（权限对齐 `ARCH-001` L2 资产治理；跨阶段发布入域与提升至平台统一走 [`ARCH-009`](009-unified-approval-and-asset-governance.md) `approval_request` 审批流，覆盖更新强制保留目标既有 `auth_config`，新建未填鉴权默认 `is_active=False`，且 `asset_impact` 统计 `Environment.telemetry_provider_id` 引用）及 `Environment` 绑定配置；
  - 实现阶段 A 低超时同步钩子、阶段 B [`cron_main.py`](../../backend/agent_eval/cron_main.py) 异步退避补全调度器、手工重拉端点、`GenericHttpTelemetryProvider` 声明式采集器、以及 `BaseTelemetryProvider` SPI 与注册表；
  - Trace 详情页（[`TraceView.vue`](../../frontend/src/views/TraceView.vue) / [`TurnBubble.vue`](../../frontend/src/views/components/case-trace/TurnBubble.vue) / [`TurnDrawer.vue`](../../frontend/src/views/components/case-trace/TurnDrawer.vue)）新增回填状态条、手工重拉按钮、多来源轨道切换器（同步 `tool_calls` 与外部两套轨道互不覆盖共存）、`model_thinking` 思考卡片及 **多次 SQL / Cypher 执行语句与结构化查询结果表格卡片**。
- **Phase 3（定制开发指南文档 & 全栈回归）**：
  - 沉淀发布正式《外部运行底座（如 GDE）Trace 异步回填定制开发指南》（`GUIDE-006`），含完整插件模板与匹配调试指引；
  - 补全并跑绿端到端自动化验证。

### 7.2 自动化验收标准（Definition of Done）

1. **多步鉴权与执行隔离回归测试（`backend/tests/test_auth_pipeline_cookies.py`）**：
   - 验证「Step 1 登录 → Step 2 创建 `conversationId` → Step 3 流式 SSE 对话携带 `Set-Cookie` + 显式 `cookies_template` + `token`」全链路跑通；
   - 验证两个不同测试账号（`user_a` / `user_b`）并发执行同一环境：各自独立登录 1 次，Token 与 Cookie 100% 隔离；
   - 验证同一账号 `user_a` 并发执行 5 条用例：各自独立运行登录（5 次）与建会话（5 次），生成 5 个互不冲突的 Token、`conversationId` 与独立执行 `CookieJar`，绝不串会话；
   - 验证 `skip_if`（用例直接传入 `auth_token` 跳过登录步）与 `forward_cookies_across_hosts` 跨域 Cookie 注入；
   - 验证 `allow_dev_debug` 与 Trace 落盘不泄露真实 Cookie/Token 明文。
2. **可扩展多轨调用链回填契约测试（`backend/tests/test_telemetry_enrichment.py`）**：
   - 验证 `TelemetryProvider` 在 `STAGE > DOMAIN > PLATFORM` 三层解析与 low-privilege `agenteval_app` RLS 隔离正确；
   - 验证阶段 A 超时（模拟底座延迟 > 3s）时主执行不被阻塞，正常出判分结果且状态落为 `PENDING`；
   - 验证双轨共存与异步退避重试：模拟阶段 A 写入 `session_sync` 轨道，阶段 B 前 2 次返回未就绪、第 3 次通过「列表查询 → 条件过滤 → 详情拉取」写入 `detail_async` 轨道（含 `model_thinking` 与单轮 **多次 SQL + Cypher 查询及其 `columns/rows` 结果**）；断言两套轨道均完整留存互不覆盖，且原有同步 `TurnTrace.tool_calls` / `generated_sql` / `raw_db_data` / 主回答 / 判分不被改写；
   - 验证 `GENERIC_HTTP` 声明式配置模式与自定义 Python SPI 插件模式双通，且 `pre_hooks.base_url` / `TelemetryProvider.base_url` 通过 SSRF 防护拦截回归测试；
   - 低权限 `agenteval_app` 全量 `pytest -q`、`ruff check` 与前端 `npm run typecheck && npm run test:unit && npm run build` 全部通过。
