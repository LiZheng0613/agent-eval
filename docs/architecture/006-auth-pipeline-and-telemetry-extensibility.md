---
doc_id: ARCH-006
title: 多步仿真鉴权链（账号级复用 + 独立会话）、双向 Cookie 注入与可插拔外部调用链异步回填架构
status: Proposed
version: 1.0.1
created: 2026-12-05
updated: 2026-12-05
scope: Backend / Frontend / Environment / Adapter / Pre-Hook Pipeline / Account-Scoped Auth Cache / CookieJar / Pluggable Telemetry Provider & Async Trace Enrichment
---

# ARCH-006：多步仿真鉴权链、双向 Cookie 注入与可插拔外部调用链异步回填架构

> **前置依赖**：本文档基于 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md)（三层 RBAC、`L2` 资产协作与环境跨阶段复用）与 [`ARCH-002`](002-multi-tenant-and-container-architecture.md)（PG 事务级 RLS 与 Trace 冷热分治）构建，并复用 [`ARCH-005`](005-stack-modernization-caching-and-worker-resilience.md) 提供的 Valkey/ControlStore 与 Worker/Cron 底座。
> **设计哲学**：「核心平台做通用收口与安全护栏，脏/定制化的第三方对接做配置化与可插拔 SPI」，严禁将特定运行底座（如 GDE）的私有接口与过滤逻辑硬编码进评测主干引擎。

---

## 1. 背景、痛点与设计边界

### 1.1 真实生产使用现状与核心痛点

对照当前内网仿真评测场景与现有 [`target_api.py`](../../backend/billing_qa/services/adapter/target_api.py)、[`schemas/environment.py`](../../backend/billing_qa/schemas/environment.py)、[`executor.py`](../../backend/billing_qa/services/engine/executor.py) 实现，存在三大关键缺口：

1. **QA / ToC 仿真环境普遍需要「多步鉴权链路 + 双向 Cookie 管理」**：
   - 无论统一仿真号还是 **ToC 多测试账号**场景，真实调用链通常都要经过：**Step 1（登录接口，用当前用例账号密码/凭据）**获取 `token` 及服务端 `Set-Cookie` → **Step 2（创建会话接口）**携带登录 `token`/Cookie（含跨域名认证 Cookie 透传）换取 `conversationId` → **Step 3（SSE 流式对话接口）**携带 `conversationId`、`token`，并**将换回来的 `token`/字段写入指定 Cookie 名**一同发出；
   - 现状 `PreHookConfig` 仅支持**单步**前置请求、仅支持解析 JSON body（不支持提取 `Set-Cookie` 与响应头），也缺少按执行隔离的 CookieJar 与显式 `cookies_template` 合并注入机制，且 `pre_hook.path` 未走模板渲染。
2. **ToC 多测试账号「异号分登、同号复用登录态但每次新建独立 Session」**：
   - ToC 仿真测试中不同用例通过 `TestCase.request_variables` 携带各自测试账号/密码（走完上述多步前置与 Cookie 链路）或直接传入 `auth_token`（内网测试号无需前端掩码与加密表单复杂度）；
   - 当前虽支持按执行新建 `TargetApiAdapter`（变量优先级：`运行时 > 用例 request_variables > 前置提取 > 环境变量`），但缺少：
     - **步骤级作用域划分**：无法区分「应按账号复用 Token/Cookie 的 `AUTH` 步」和「每次执行必须重新生成独立会话的 `EXECUTION` 步」；
     - **同账号并发防击穿与 401 自动刷新**：多 Worker 并发用同一账号跑批量用例时，要么每条都重复登录打爆认证中心/互踢，要么没有按 `account_key` 隔离的短期登录态缓存；
     - **条件跳过（`skip_if`）**：用例直接传入 `user_token` 时无法跳过前置登录步骤。
3. **运行底座（如 GDE 等外部 Agent 运行/观测平台）绑定与事后异步调用链回填需求**：
   - 被测对话响应本身往往只有回复文本，**模型思考过程、隐式工具调用、SQL/内部调用链详情**留存在外部运行底座（当前为 GDE，未来可能对接其他平台）；
   - 这些底座常同时存在「实时会话级汇总接口（如按 `session_id` 拉整段会话，但缺思考与隐藏工具）」与「异步延迟上报的明细接口（对话刚结束查不到、无直接匹配 Key，需先列表查询再条件过滤后逐个查详情）」；
   - 如果由核心引擎逐家硬编码，系统会迅速耦合失控；平台必须做的是**标准抽象收口 + 并发安全写回机制 + 配置化/插件化双扩展点 + 详尽定制文档**。

### 1.2 核心目标（Goals）

1. **多步前置编排与双向 CookieJar（`Pre-Hook Pipeline`）**：平滑升级 `pre_hook` 为有序 `pre_hooks[]`（100% 兼容存量单步配置），支持 `body` / `header` / `cookie` 三元提取、`path` 渲染、`skip_if` 条件跳过、单执行隔离 `CookieJar` 及显式 `cookies_template` 注入。
2. **账号级登录缓存 + 执行级独立 Session 双层模型**：引入 `scope = AUTH | EXECUTION` 两类前置步骤；不同账号各自独立登录与隔离缓存，相同账号在有效期内复用 `AUTH` Token/登录 Cookie（含单飞锁防并发重复登录 + 401 自愈重登），而 `EXECUTION`（建会话）步骤与执行 CookieJar 每次运行必定独立执行，确保 Session 绝不串用。
3. **运行底座（`TelemetryProvider`）抽象收口与可插拔异步回填引擎**：新增可复用的 `TelemetryProvider` 配置实体（支持三层 L2 作用域）与 `ExecutionRecord` 回填状态机，核心框架统一负责**定时/退避重试调度、防竞态合并写入 `TurnTrace` 与冷盘 `.json.zst`**；对外提供 **「声明式 HTTP 配置管线」** 与 **「Python SPI 插件注册 (`BaseTelemetryProvider`)」** 两种扩展方式。
4. **交付即用级《外部底座 Trace 回填定制开发规范》**：随本文档第 5 节给出标准接口契约、GDE 类似「列表过滤 → 异步详情补全」的完整定制代码骨架、安全红线与本地自测模板，让后续业务线开发者无需改动平台内核即可快速对接任意运行底座。

### 1.3 非目标（Non-Goals）

- **不在平台主干代码内置 GDE 私有业务接口与硬编码过滤规则**：核心仓仅交付抽象 SPI、通用声明式 HTTP 采集器及完整定制开发示例/文档；具体对接 GDE 某套环境 URL/字段匹配逻辑作为独立可插拔 Provider 按本文第 5 节规范接入。
- **不将异步延迟回填绑定为“实时判分阻塞条件”**：默认不拖慢主对话执行、不占用执行并发槽位与 `case_hard_timeout_seconds`；主对话完成即用同步拿到的数据完成判分，异步回填数据合并入 `TurnTrace`/冷盘 `.json.zst` 供 Trace 复盘、导出与事后分析使用（若后续少数任务确实需同步等待，预留开关配置，但不作为本轮默认路径）。
- **不新增用例级加密表单与密码掩码复杂度**：内部测试账号凭据继续直接复用现有 `TestCase.request_variables` 载体。

---

## 2. 总体架构与双层执行时序

```mermaid
flowchart TB
    subgraph Config["配置层（多租户 RLS / L2 协同）"]
        CASE["TestCase\nrequest_variables（account/token/env vars）"]
        ENV["Environment\npre_hooks[] · cookies_template\nmTLS / basic_auth · telemetry_provider_id"]
        TP["TelemetryProvider（L2 三级共享）\nprovider_type（GENERIC_HTTP / CUSTOM_SPI）\n底座 URL · 专属鉴权 · 采集配置"]
    end

    subgraph Runtime["执行期适配层（TargetApiAdapter · 每执行独享 CookieJar）"]
        AUTH["AUTH 作用域步骤\n按 account_key + env_epoch 隔离缓存\n不同号分登 · 同号复用 Token/Cookie\nSingleflight 防击穿 · 401 自愈"]
        EXEC["EXECUTION 作用域步骤\n永不跨执行缓存 · 每次新建独立 conversationId"]
        CHAT["主对话 SSE/JSON 请求\n自动合并 AUTH Cookie + 执行 CookieJar + cookies_template"]
    end

    subgraph Telemetry["可扩展异步回填总线（零重型新中间件）"]
        SYNC["阶段 A：低超时同步钩子（可选）\n如 session 级实时汇总补全"]
        ASYNC["阶段 B：Cron/Worker 异步退避队列\npending -> partial -> enriched/failed\n调用 Plugin SPI 或 Declarative HTTP"]
        MERGE["幂等合并写入器\n围栏校验(reclaim_count) -> Coalesce TurnTrace & .json.zst"]
    end

    CASE --> AUTH & EXEC & CHAT
    ENV --> AUTH & EXEC & CHAT
    TP -.可选绑定.-> ENV
    AUTH --> EXEC --> CHAT
    CHAT --> SYNC --> MERGE
    CHAT -- "若未补全 / 需异步详情" --> ASYNC --> MERGE
```

### 多账号复用与独立会话时序图

```mermaid
sequenceDiagram
    participant E1 as 执行1（账号 u_alice）
    participant E2 as 执行2（账号 u_alice）
    participant E3 as 执行3（账号 u_bob）
    participant AC as AuthCache（Valkey + Singleflight）
    participant S1 as 下游登录接口
    participant S2 as 建会话接口
    participant LLM as Agent 流式对话接口

    Note over E1,E2: 并发同账号 u_alice：Singleflight 抢锁，只登录 1 次
    E1->>AC: 查 env_auth:{env_id}:v{epoch}:u_alice（Miss -> 拿单飞锁）
    E2->>AC: 查 env_auth:{env_id}:v{epoch}:u_alice（等待单飞锁 50ms 轮询）
    E1->>S1: POST /login（username=u_alice）
    S1-->>E1: token_A + Set-Cookie(sso=A)
    E1->>AC: 写入 u_alice 缓存（含 token_A + auth_cookies，TTL=300s）
    AC-->>E2: 命中缓存，直接拿到 token_A + auth_cookies

    Note over E3: 不同账号 u_bob：独立 Key，各自登录绝不串号
    E3->>AC: 查 env_auth:{env_id}:v{epoch}:u_bob（Miss -> 独立登录）
    E3->>S1: POST /login（username=u_bob）
    S1-->>E3: token_B + Set-Cookie(sso=B)

    Note over E1,E2: 即使同账号 u_alice，EXECUTION 步也各自创建独立 Session 与 CookieJar
    par 各自独立创建会话
        E1->>S2: POST /conversation（带 token_A + sso=A）-> conv_101
        E2->>S2: POST /conversation（带 token_A + sso=A）-> conv_102
    end

    par 各自独立 CookieJar + 显式 cookies_template 发起流式对话
        E1->>LLM: POST /chat（conv_101 + Cookie: auth=token_A; sso=A）
        E2->>LLM: POST /chat（conv_102 + Cookie: auth=token_A; sso=A）
    end
```

---

## 3. 多步前置编排（`pre_hooks[]`）、账号隔离缓存与 Cookie 管理

### 3.1 `Environment` 模型与 Schema 平滑扩展

在 [`models/environment.py`](../../backend/billing_qa/models/environment.py) 与 [`schemas/environment.py`](../../backend/billing_qa/schemas/environment.py) 中采用**零破坏前向兼容设计**：

1. **数据库字段扩展（Alembic `expand-only`）**：
   - `environment` 表新增：
     - `pre_hooks`（`JSON`, `nullable=True`）：有序多步前置配置数组；未配置时自动兼容回退读取既有单步 `pre_hook` 列；
     - `cookies_template`（`JSON`, `nullable=True`）：主对话请求的显式 Cookie 键值映射（例如 `{"auth_token": "{{auth_token}}", "uid": "{{userid}}"}`）；
     - `auth_epoch`（`Integer`, `default=1`, `nullable=False`）：环境保存/修改鉴权或前置配置时自增，令历史 `AUTH` 缓存 O(1) 立刻失效；
     - `telemetry_provider_id`（`ForeignKey("telemetry_provider.id", ondelete="SET NULL")`, `nullable=True`）；
     - `telemetry_binding`（`JSON`, `nullable=True`）：当前环境传给绑定底座的参数（如 `{"agent_id": "...", "gde_env": "qa"}`）。
2. **向后兼容读取规则**：
   - 保存环境时，若同时兼容老前端/MCP 传单对象 `pre_hook`，后端写入新 `pre_hooks` 时同步规范化；
   - 执行期读取优先取 `env.pre_hooks`（非空数组）；否则若 `env.pre_hook.enabled == True`，自动包装为单元素列表（默认 `scope="EXECUTION"` 或按 `cache_seconds > 0` 兼容既有单步语义）；
   - [`environment_collab.py`](../../backend/billing_qa/api/v1/environment_collab.py#L78-L90) 的 `_PROTOCOL_FIELDS` 与 [`secret_masker.py`](../../backend/billing_qa/core/secret_masker.py) 的 `mask_pre_hook()` 同步扩展覆盖 `pre_hooks` 与 `cookies_template`（含脱敏任意非 `{{ var }}` 字面量密钥/Cookie，同时 `DEV ↔ QA` 克隆保留协议骨架）。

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
    # 核心作用域：AUTH 按账号缓存复用；EXECUTION 每次执行必独立运行（建会话/取 conversationId）
    scope: Literal["AUTH", "EXECUTION"] = "EXECUTION"
    # 条件跳过（Jinja2 沙箱布尔表达式）：为 True 时跳过该步骤（例如用例直传 user_token 时跳过登录）
    skip_if: str | None = None

    # ---- AUTH 作用域复用配置（仅 scope == "AUTH" 生效）----
    # 指定区分“不同账号”的身份模板，如 "{{username}}" 或 "{{userid}}:{{tenant}}"；为空视为环境公共账号
    account_key_template: str | None = None
    cache_ttl_seconds: int = Field(default=300, ge=0, le=86400)
    retry_on_401: bool = True

    # ---- HTTP 请求配置 ----
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    # 可选独立底座地址（解决登录中心与 Agent 网关不同域名场景）；为空默认拼接当前 env.base_url
    base_url: str | None = None
    # 支持模板渲染（如 "/api/v1/sessions/{{userid}}"），仍严守禁止协议绝对 URL 逃逸
    path: str = "/"
    headers: dict[str, str] = Field(default_factory=dict)
    # 步级显式 Cookie 映射，并与本执行 CookieJar 自动合并
    cookies: dict[str, str] = Field(default_factory=dict)
    # 跨域 Cookie 桥接开关：当登录步 base_url 与 Agent 网关域名不同步时，允许把该步 Set-Cookie 提取进执行 Cookie 池透传
    forward_cookies_across_hosts: bool = True
    body: Any = None

    # ---- 提取规则 ----
    # 支持简写 {"auth_token": "$.data.token"}（默认 source="body"）或完整 ExtractRule 对象
    extract: dict[str, str | ExtractRule] = Field(default_factory=dict)
    # 兼容老配置：仅当 extract 为空时生效
    token_jsonpath: str | None = None
    token_var: str = "auth_token"
```

### 3.3 账号隔离复用 + 会话隔离状态机（关键并发细节）

1. **变量加载优先级与用例覆盖**：
   - 每条执行准备阶段初始变量池：`env.variables` 合并 `case.request_variables`（**用例变量覆盖同名环境变量**）。
   - 执行前置步骤 `step_i`（有序串行）：
     1. **评估 `skip_if`**：在当前变量池上用 [`templating/engine.py`](../../backend/billing_qa/services/templating/engine.py) 沙箱求值；若为真则跳过本步（继续下一步，不破坏已有变量）；
     2. **分支处理 `scope == "AUTH"`**：
        - 渲染 `account_key_template` 得到 `raw_account`（若未配则 `"__env_default__"`），做 `acct_hash = sha256(raw_account)[:16]`；
        - Cache Key：`{prefix}cache:env_auth:p{project_id}:e{env_id}:v{env.auth_epoch}:{acct_hash}`（严格带 `p_{project_id}` 租户前缀）；
        - **缓存载荷**：`{"vars": {k: v}, "cookies": [{"name": ..., "value": ..., "domain": ..., "path": ...}]}`；
        - **并发 Singleflight 防击穿**：未命中时通过 Valkey `SET {key}:lock 1 NX PX 8000`（本地 fallback 为进程内 `asyncio.Lock` 字典按 `acct_hash` 锁住）确保同一账号在多并发 Worker 启动瞬间**仅触发 1 次登录请求**，其余并发等待 `50ms` 轮询直取缓存；
        - 若仍未开启缓存或 `cache_ttl_seconds == 0`，直接发登录请求，**且本执行写入 `self._active_auth_keys`** 以备 `401` 失效刷新；
     3. **分支处理 `scope == "EXECUTION"`**：
        - **永不读/写共享缓存**！使用当前已注入 `AUTH` 变量 + `AUTH` Cookie 的本执行独立 `CookieJar` 直接发起请求（例如 `POST /conversation` 创建本次会话独占的 `conversationId`）；
        - 提取结果写入**本执行实例私有的 `self._exec_hook_variables`** 与本执行独占 `CookieJar`，绝不回写 `AUTH` 缓存。
2. **变量优先级与 `request_variables` 直接作 Token**：
   - 合并顺序保持一致：**`运行时变量（session_id/query/turn/idempotency_key） > 用例级 request_variables > 本执行前置步骤提取（EXECUTION 覆盖 AUTH） > 环境变量池`**；
   - 因此若某条用例直接在 `request_variables` 填入 `{"auth_token": "custom_tok"}`（且 `AUTH` 步配了 `skip_if: "auth_token is defined and auth_token"`，或未配跳过时同名覆盖），可直接把用例变量作为主接口 Token 使用。
3. **401 自动失效与重试自愈**：
   - 若后续 `EXECUTION` 步骤或主对话首轮请求收到 **`HTTP 401`**，且本次执行存在启用的 `AUTH` 步骤（`retry_on_401=True`，每执行最多触发 1 次防死循环）：
     1. 立即删除 Redis/本地对应的 `{acct_hash}` Auth 缓存；
     2. 清空本执行 CookieJar 并重新执行 `AUTH` 步骤（刷新新 Token 与新登录 Cookie），再重跑受影响的 `EXECUTION`/对话请求一次。
4. **双向 CookieJar 与 `cookies_template` 合成规则**：
   - 每个 `TargetApiAdapter` 实例创建时初始化独立隔离的 `httpx.Cookies()`，**不使用进程级全局 Client 或共享 CookieJar**；
   - 每次发出 HTTP 请求前按优先级组装 Cookie 头部：`AUTH 缓存 Cookie → 本执行过程服务端 Set-Cookie（CookieJar 自动追踪）→ 当前模板显式 cookies_template / step.cookies（同名键值以显式模板覆盖）`；
   - **安全与脱敏**：
     - 进入 Trace（`request_payload.headers` / `response_payload.headers`）之前，Cookie 头部与含敏感关键字的变量必须经过 [`secret_masker.py`](../../backend/billing_qa/core/secret_masker.py) 全量打码；
     - `AUTH` 缓存内的明文 `vars`/`cookies` 遵循 Valkey 安全基线：仅存储经过内存计算必须使用的运行时认证票据并强制设置短 TTL；若环境含 `is_secret` 变量值，同时注册进 `current_secret_values_var` 确保日志与冷盘 Trace `redact_secrets` 零泄露；
     - **越权防护**：QA 共享环境开启 `allow_dev_debug=True` 供 DEV 借用单条调试时，**禁止复用或暴露共享 `AUTH` 缓存里的共享密码/私钥**（仅在后端代理内安全执行，回传给 DEV 前端的调试详情必须彻底脱敏 `Cookie`/`Authorization`/所有提取出的密钥变量）。

### 3.4 典型 ToC 多测试账号「多步鉴权 + 双向 Cookie」配置示例与混跑边界

同一套环境中，多条 ToC 用例同时走完「**登录 → 建会话 → 带 Token 与组合 Cookie 流式对话**」的典型配置与行为如下：

```json
{
  "pre_hooks": [
    {
      "step_id": "toc_login",
      "name": "ToC 用户登录",
      "scope": "AUTH",
      "skip_if": "auth_token is defined and auth_token",
      "account_key_template": "{{username}}",
      "cache_ttl_seconds": 300,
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
      "scope": "EXECUTION",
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

- **混跑行为确定性**：
  1. 用例 1~5 配 `username="u_alice"`：Step 1 (`AUTH`) 仅登录 1 次，复用 `u_alice` 的 `auth_token` 与 `SSO_TICKET`；Step 2 (`EXECUTION`) 执行 5 次生成 5 个独立 `conversation_id` 与 `GW_SID`；
  2. 用例 6 配 `username="u_bob"`：因 `account_key_template` 哈希不同，独立走 Step 1 登录 + 独立 Step 2 建会话；
  3. 用例 7 直接在 `request_variables` 配 `{"username": "u_vip", "auth_token": "tok_vip"}`：`skip_if` 命中跳过 Step 1（不污染/不写入 `AUTH` 缓存），直接用 `tok_vip` 跑 Step 2 建会话并写入主对话 `Cookie`；
  4. 若某账号 `u_bob` 密码错误导致 Step 1 失败，只影响 `u_bob` 关联用例，绝不污染其他账号缓存；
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
| `is_active` | Boolean | 停用后绑定环境自动跳过回填，不报错阻断评测 |

**`Environment` 绑定关系**：
- `Environment.telemetry_provider_id` 指向绑定的底座（为空则跳过所有外部回填，100% 兼容原有环境）；
- `Environment.telemetry_binding`（JSON）：存放具体到该被测环境的参数，例如 `{"agent_code": "bill-qa-v2", "channel": "仿真", "sync_enabled": true, "async_enabled": true}`。

### 4.2 `ExecutionRecord` 与 `TurnTrace` 状态/字段扩展

在 [`models/execution.py`](../../backend/billing_qa/models/execution.py) 做纯扩展列迁移：

- **`ExecutionRecord` 新增轻量状态列**（与执行状态 `status` 完全正交，互不干扰）：
  - `telemetry_status`：`String(16)`，`NONE`（未绑定/无需）| `PENDING`（待异步拉取）| `PARTIAL`（已拿到会话级，待补明细）| `ENRICHED`（已全量补齐）| `FAILED`（退避耗尽，可手工重拉）
  - `telemetry_attempts`：`Integer`（已尝试次数，默认 `0`）
  - `telemetry_next_retry_at`：`DateTime`（加部分索引 `(telemetry_status, telemetry_next_retry_at)` 专供定时扫表秒级定位待补全行）
  - `telemetry_error`：`String(512)`（最近失败摘要，脱敏）
  - `telemetry_meta`：`JSON`（会话级摘要或底座 Trace Link 等轻元数据）
- **`TurnTrace` 与冷盘 `.json.zst` 扩展**：
  - 现有标准字段可直接被回填填充：`intent`、`generated_sql`、`api_params`、`raw_db_data`、`tool_calls`、`evidence`；
  - 新增扩展轨迹字段 **`extra_trace`（或 `model_thinking` / `hidden_tool_calls`）**：存入 `TurnTrace` 轻量摘要或并入冷盘 `HEAVY_TRACE_FIELDS`（推荐将大段模型思考 `model_thinking` 与 `hidden_tool_calls` 纳入 [`trace_store.py`](../../backend/billing_qa/services/storage/trace_store.py#L37-L48) 的 `HEAVY_TRACE_FIELDS` 随 `.json.zst` 冷盘压缩保存，PG 只保留 `has_external_trace: bool` / `telemetry_turn_id` 检索标识，避免 PG 再次膨胀！）。

### 4.3 双阶段执行管道与并发安全合并契约

1. **阶段 A（主对话完成后的轻量同步钩子，可选）**：
   - 在 `executor.py` 完成全部轮次对话、进入或紧接 `_finalize()` 前，若环境绑定了启用中的 `TelemetryProvider` 且开启同步步骤：
   - 以 `asyncio.timeout(provider.sync_timeout_seconds)`（默认 3s）尝试调用 `collect_session_sync(ctx)`（如实时 `session/list`）：
     - 成功则当场将已拿到的字段合并至 `TurnTrace`；若不需要异步步骤则直接置 `telemetry_status = "ENRICHED"`；
     - 若超 3s 仍未返回、或底座配置了异步明细阶段，**立即放弃等待并正常完成判分与终态提交**，同时将 `telemetry_status = "PENDING"`（或 `"PARTIAL"`）及 `telemetry_next_retry_at = now() + delays[0]` 落库——**彻底保证主链路吞吐与判分 SLA 零受影响**。
2. **阶段 B（异步退避回填调度，复用 `cron_main.py`）**：
   - 在 [`cron_main.py`](../../backend/billing_qa/cron_main.py) 现有分布式锁循环架构中增加轻量 `_telemetry_backfill_loop`（间隔 `5s`～`10s`，Redis 锁互斥防重，单批限制 e.g. 50 条）：
   - 按 `telemetry_status IN ('PENDING', 'PARTIAL') AND telemetry_next_retry_at <= now()` 查询候选（带 `FOR UPDATE SKIP LOCKED` 防重入）；
   - 按 `project_id` 注入 `open_scoped_session(project_id)` 后调用对应 Provider 的 `collect_turns_async(ctx)`；
   - **返回三种语义结果**（由框架统一状态转移）：
     - `COMPLETE(patches)`：合并补全并置 `ENRICHED`；
     - `RETRY_LATER(partial_patches?, reason)`：若本次拿到部分字段先增量合并，同时 `attempts += 1`；未超 `len(async_retry_delays)` 则计算下一 `next_retry_at` 保持 `PENDING/PARTIAL`，耗尽则落 `FAILED`；
     - `PERMANENT_ERROR(reason)`：直接收口 `FAILED`。
3. **手工触发即时重拉**：提供 `POST /api/v1/executions/{execution_id}/telemetry/refresh`（校验当前项目读写权限，限流防刷），支持排查时在 Trace 页一键立即触发重新拉取并合并。
4. **安全合并红线（`Merge Safety`）**：
   - 合并更新 `TurnTrace` 及冷盘 `.json.zst`（调用 `trace_store.save_execution_trace(..., merge=True)`）必须在 `FOR UPDATE` 行锁下核对：
     1. 仅允许填充白盒/扩展字段（`intent`、`generated_sql`、`api_params`、`raw_db_data`、`tool_calls`、`evidence`、`model_thinking`、`hidden_tool_calls`、`telemetry_raw`），**严禁覆盖** `query`、`final_answer`、`latency_ms`、`ttft_ms` 及 `ExecutionRecord.status`/`pass_flag`/`total_score`；
     2. 若期间该执行被 Worker 回收重跑（`reclaim_count` 递增或 `status == QUEUED`），立即丢弃过期回填结果（同 Worker 围栏思想）。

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
    "field_mapping": {
      "intent": "$.intent",
      "tool_calls": "$.tools"
    }
  },
  "async_detail_pipeline": {
    "enabled": true,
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
      ],
      "fallback_time_window_ms": 15000
    },
    "detail_step": {
      "method": "GET",
      "path": "/api/trace/detail",
      "query_params": { "traceId": "{{matched.traceId}}" },
      "field_mapping": {
        "model_thinking": "$.data.reasoningContent",
        "hidden_tool_calls": "$.data.innerTools[*]",
        "generated_sql": "$.data.sql",
        "raw_db_data": "$.data.dbResult"
      }
    }
  }
}
```

### 5.2 模式 B：Python 插件扩展接口（`BaseTelemetryProvider` SPI · 针对 GDE 等深度定制场景）

当碰到**复杂动态分页、多级嵌套签名、列表需模糊时间窗口+摘要交集排序过滤、多段流合并**等纯 JSON 配置表达力不够的平台时，使用标准 Python SPI 插件接入：

#### 1. 平台暴露的核心 SPI 契约（`backend/billing_qa/services/telemetry/base.py`）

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
    hook_variables: dict[str, Any]      # 包含 conversationId / 前置提取字段
    request_variables: dict[str, Any]   # 包含用例 userid / request_variables
    binding_config: dict[str, Any]      # 来自 Environment.telemetry_binding
    provider_config: dict[str, Any]     # 来自 TelemetryProvider.collector_config
    turns: tuple[TurnInputSnapshot, ...]
    http_client: httpx.AsyncClient      # 平台托管：已预装底座 mTLS/Header/SSRF守卫，禁止自建 client

@dataclass(slots=True)
class TurnTelemetryPatch:
    turn_index: int
    intent: str | None = None
    generated_sql: str | None = None
    api_params: dict[str, Any] | None = None
    raw_db_data: Any = None
    tool_calls: list[dict[str, Any]] | None = None
    evidence: list[dict[str, Any]] | None = None
    model_thinking: str | None = None
    hidden_tool_calls: list[dict[str, Any]] | None = None
    extra: dict[str, Any] | None = None  # 附加分析字段（落入冷盘与 Trace 扩展面板）

class BaseTelemetryProvider(Protocol):
    provider_type: str
    display_name: str
    config_schema: dict[str, Any]  # 自动供前端渲染环境绑定与底座参数校验

    async def health_check(self, client: httpx.AsyncClient, config: dict[str, Any]) -> tuple[bool, str]: ...
    async def collect_session_sync(self, ctx: TelemetryCollectContext) -> TelemetryCollectResult: ...
    async def collect_turns_async(self, ctx: TelemetryCollectContext) -> TelemetryCollectResult: ...
```

#### 2. 开发者定制对接 GDE 类平台的标准 4 步步骤（后续直接固化为可复制开发手册）

1. **新建插件模块**：在 `backend/billing_qa/services/telemetry/plugins/` 下新建独立文件（例如 `gde_custom.py`，与核心模块解耦，便于内部独立维护或通过配置开关加载）；
2. **实现 SPI 并注册**：用 `@register_telemetry_provider` 注册 `provider_type`：
   ```python
   @register_telemetry_provider
   class GdeCustomProvider:
       provider_type = "gde_custom"
       display_name = "GDE 内部观测回填插件"

       async def collect_session_sync(self, ctx: TelemetryCollectContext) -> TelemetryCollectResult:
           # 阶段 A：调用实时 /session/list 一次性拿会话级全轮次轻轨迹
           if not ctx.session_id:
               return TelemetryCollectResult.retry_later("尚无 session_id，交由异步处理")
           resp = await ctx.http_client.get("/session/list", params={"sessionId": ctx.session_id})
           patches = parse_session_list_to_patches(resp.json(), ctx.turns)
           # 若环境开启了异步详情补全，返回 PARTIAL 交由阶段 B 继续拉思考与隐藏工具
           return TelemetryCollectResult.partial(patches, reason="等待异步 trace-detail")

       async def collect_turns_async(self, ctx: TelemetryCollectContext) -> TelemetryCollectResult:
           # 阶段 B（cron 退避调用）：1. 查候选列表 -> 2. 匹配各轮次 -> 3. 拉 /trace/trace-detail
           candidates = await query_gde_trace_list(ctx.http_client, ctx)
           matched = match_candidates_to_turns(candidates, ctx.turns, ctx.request_variables)
           if len(matched) < len(ctx.turns):
               # GDE 异步上报尚未全量落地：先返回已匹配的部分 + RETRY_LATER，等待下次退避重试
               partial_patches = await fetch_details_batch(ctx.http_client, matched)
               return TelemetryCollectResult.retry_later(
                   reason=f"已匹配 {len(matched)}/{len(ctx.turns)} 轮，等待 GDE 异步落库",
                   patches=partial_patches,
               )
           full_patches = await fetch_details_batch(ctx.http_client, matched)
           return TelemetryCollectResult.complete(full_patches)
   ```
3. **安全与工程硬规范（定制开发者必读清单）**：
   - **禁止自建 `httpx.AsyncClient`**：必须统一使用框架注入的 `ctx.http_client`，确保底座出站域名受 [`net_guard.py`](../../backend/billing_qa/core/net_guard.py) SSRF 白名单监管、禁用重定向、`follow_redirects=False` 并复用底座连接池与 mTLS；
   - **禁止手写 SQL 或直接写 `TurnTrace`**：插件只返回纯数据 DTO（`TurnTelemetryPatch`），统一由平台写入器在行锁 + RLS 上下文 + `redact_secrets` 脱敏下合并落库与 `.json.zst`；
   - **必须做好局部成功容错**：即使 5 轮中只有 3 轮能查到 `trace-detail`，也应通过 `partial_patches` 回传并触发退避重试，避免单轮缺失拖死整条 Trace。
4. **验证验收**：插件目录配套 Mock 测试契约基类（`TelemetryProviderContractTest`），只需传入几份录制 JSON 样本即可本地 0 外部依赖全自动跑通回归。

---

## 6. 安全风险矩阵（Security Risk Matrix）

| 编号 | 风险场景 | 潜在后果 | 强制缓解措施 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| **SEC-01** | 同环境不同 ToC 账号混用同一 `AUTH` 缓存或 CookieJar | 账号 A 错拿到账号 B 的身份或会话，越权测试 | `AUTH` 缓存 Key 强制按渲染后 `account_key_template` 的 `sha256` 隔离，且绑定 `p_{project_id}:e_{env_id}:v{auth_epoch}`；每次 `Execution` 独占新 `httpx.Cookies()`，严禁把 `EXECUTION` Cookie 写回共享 `AUTH` 缓存 | 双账号并发测试断言 `acct_A` 与 `acct_B` 互不串 Token/Cookie |
| **SEC-02** | 同账号并发测试复用 `AUTH` 缓存时误复用同一 Session / `conversationId` | 多轮对话上下文彼此覆盖错乱 | 强制划分 `scope=AUTH`（可缓存）与 `scope=EXECUTION`（**硬性禁止跨执行缓存**）；每次执行必定重新运行 `EXECUTION` 建会话步骤 | 同账号并发 N 次执行断言每次均生成独立 `conversationId`/`session_id` |
| **SEC-03** | 多步前置或 `cookies_template` 中的 Token / Cookie 明文泄漏进 Trace 或调试响应 | 内部凭据在导出报表或跨阶段 DEV 代理调试时泄露 | `TargetResponse.request_payload` 与 `TurnTrace` 经过 [`secret_masker.py`](../../backend/billing_qa/core/secret_masker.py) 对 `cookie`/`token`/`authorization` 强制掩码；`allow_dev_debug` 代理不泄露 QA 共享凭据明文与登录 Cookie | 单测断言落库 `TurnTrace`、`.json.zst` 与 `allow_dev_debug` 返回均不含真实 Cookie/Token 明文 |
| **SEC-04** | 新增 `pre_hooks[].base_url` / `TelemetryProvider.base_url` 被用于 SSRF 探测内网 | 借前置步骤或观测底座配置探测云元数据/内网服务 | 保存与发起请求前双阶段强制调用 [`assert_url_syntax`](../../backend/billing_qa/core/net_guard.py) + [`assert_url_allowed`](../../backend/billing_qa/core/net_guard.py)；`path` 字段经模板渲染后仍校验相对路径不逃逸，`follow_redirects=False` | SSRF 阻断测试用例覆盖 `pre_hooks.base_url`、`path` 与 `TelemetryProvider.base_url` |
| **SEC-05** | `TelemetryProvider` 异步回填覆盖主对话结论、或绕过 PG RLS 串写其他项目数据 | 窜改已评测通过率，或造成跨租户数据写入 | 回填调度按 `project_id` 显式打开 `open_scoped_session(project_id)` 受 PG RLS 硬隔离；合并写入仅更新白名单扩展列与冷盘扩展键，且在 `FOR UPDATE` 锁内核对 `reclaim_count` | 低权限 `billingqa_app` 下验证跨项目 `TelemetryProvider` 不可见、回填不改写终态 |
| **SEC-06** | 外部插件/配置文件异常（如死循环匹配、超大响应或恶意载荷）打垮 `cron` 进程 | 异步回填失败导致调度守护进程阻塞或 OOM | 插件统一共用平台强超时、响应字节上限（同 `_MAX_RESPONSE_BYTES`）与退避次数上限；单条回填异常全捕获并落 `FAILED`，绝不中断调度主循环 | 故障注入单测（超时/畸形 JSON/异常抛错）验证 `cron` 存活与状态收敛 |

---

## 7. 分期交付路线与自动化验收标准

### 7.1 分期实施计划

- **Phase 1（多步前置编排 + 账号级缓存 + 双向 CookieJar）**：
  - 数据库 Alembic 迁移新增 `environment.pre_hooks` / `cookies_template` / `auth_epoch`；
  - 升级 [`target_api.py`](../../backend/billing_qa/services/adapter/target_api.py) 实现 `AUTH`/`EXECUTION` 分域流水线、`skip_if` 条件跳过、`body/header/cookie` 三元提取、单飞 `AuthCache`（支持不同号分登、同号复用、401 失效重登）与执行独占 `CookieJar` + `cookies_template` 合成；
  - 升级前端环境表单 [`SettingsView.vue`](../../frontend/src/views/SettingsView.vue)（支持可视化编排多步 `pre_hooks[]`、作用域开关、Cookie 注入项及调试预览）与 [`environment_collab.py`](../../backend/billing_qa/api/v1/environment_collab.py) 脱敏克隆兼容。
- **Phase 2（`TelemetryProvider` 底座收口 + 异步回填调度引擎 + SPI/配置化实现）**：
  - Alembic 新增 `telemetry_provider`（L2 Hybrid）与 `execution_record` / `turn_trace` / `HEAVY_TRACE_FIELDS` 扩展字段；
  - 实现 `TelemetryProvider` CRUD + 探活 API（权限对齐 `ARCH-001` L2 资产治理）及 `Environment` 绑定配置；
  - 实现阶段 A 低超时同步钩子、阶段 B [`cron_main.py`](../../backend/billing_qa/cron_main.py) 异步退避补全调度器、手工重拉端点、`GenericHttpTelemetryProvider` 声明式采集器、以及 `BaseTelemetryProvider` SPI 与注册表；
  - Trace 详情页（[`TraceView.vue`](../../frontend/src/views/TraceView.vue) / `case-trace` 组件）新增回填状态徽标、手工重拉按钮及 `model_thinking` / `hidden_tool_calls` 展示区。
- **Phase 3（定制开发指南文档 & 全栈回归）**：
  - 沉淀发布正式《外部运行底座（如 GDE）Trace 异步回填定制开发指南》（`GUIDE-006`），含完整插件模板与匹配调试指引；
  - 补全并跑绿端到端自动化验证。

### 7.2 自动化验收标准（Definition of Done）

1. **多步鉴权与账号/会话隔离回归测试（`backend/tests/test_auth_pipeline_cookies.py`）**：
   - 验证「Step 1（`AUTH`）登录 → Step 2（`EXECUTION`）创建 `conversationId` → Step 3 流式 SSE 对话携带 `Set-Cookie` + 显式 `cookies_template` + `token`」全链路跑通；
   - 验证两个不同测试账号（`user_a` / `user_b`）并发执行同一环境：各自独立登录 1 次，Token 与 Cookie 100% 隔离；
   - 验证同一账号 `user_a` 并发执行 5 条用例：`AUTH` 登录仅触发 1 次（Singleflight 复用），但 `EXECUTION` 建会话被触发 **5 次**、生成 5 个互不冲突的 `conversationId` 与独立执行 CookieJar；
   - 验证 `401` 失效自愈（清缓存重登并成功）与 `skip_if`（用例直接传入 `user_token` 跳过 `AUTH` 步）；
   - 验证 `allow_dev_debug` 与 Trace 落盘不泄露真实 Cookie/Token 明文。
2. **可扩展调用链回填契约测试（`backend/tests/test_telemetry_enrichment.py`）**：
   - 验证 `TelemetryProvider` 在 `STAGE > DOMAIN > PLATFORM` 三层解析与 low-privilege `billingqa_app` RLS 隔离正确；
   - 验证阶段 A 超时（模拟底座延迟 > 3s）时主执行不被阻塞，正常出判分结果且状态落为 `PENDING`；
   - 验证阶段 B 异步退避重试：模拟前 2 次返回未就绪、第 3 次通过「列表查询 → 条件过滤 → 详情拉取」成功，断言合并写回 `TurnTrace`（`model_thinking` / `hidden_tool_calls` / `tool_calls`）及冷盘 `.json.zst` 完整，且主回答/判分不被篡改；
   - 验证 `GENERIC_HTTP` 声明式配置模式与自定义 Python SPI 插件模式双通，且 `pre_hooks.base_url` / `TelemetryProvider.base_url` 通过 SSRF 防护拦截回归测试；
   - 低权限 `billingqa_app` 全量 `pytest -q`、`ruff check` 与前端 `npm run typecheck && npm run test:unit && npm run build` 全部通过。
