---
doc_id: GUIDE-01
title: Agent 真实报文对接配置指南
status: Accepted
version: 1.1.0
created: 2026-12-03
updated: 2026-12-06
scope: Backend / Adapter / Environment / Integration / Auth Pipeline / CookieJar
---

# 01 · Agent 真实报文对接配置指南

> 适用场景：被测 Agent 平台「单步前置取 `conversationId` → 多步 ToC 登录/建会话（`pre_hooks[]` + 双向 Cookie 桥接）→ 首轮/多轮对话 → 绑定外部运行底座回填」的完整对接方式。
> 平台版本：包含 `timestamp_iso` 运行时变量、环境级 Basic 鉴权、mTLS、多步前置鉴权链 `pre_hooks[]`、单执行隔离 `CookieJar`、`cookies_template`、同项目 DEV 调试代理与外部 `TelemetryProvider` 绑定（详见 [`03 · 被测 Agent 协议对接与外部底座`](../architecture/03-agent-integration-and-telemetry.md)）。
> 本地 Mock 已内置等价接口，可按本文先离线跑通再切换真实环境。

---

## 1. 目标流程

```
① 前置接口  POST /api/v1/conversation
   Header: Authorization: Basic base64(账号:密码)
   Body:   {"userid": "...", "custid": "..."}          ← 可按用例取不同值
   → 返回 conversationId

② 首轮对话  POST /api/v1/agent/chat
   Header: Authorization: Basic base64(账号:密码)
   Body:   {
             "conversationId": "xxx",
             "message": {
               "content": "用户输入",
               "type": "text",
               "xxx": "固定值",
               "agent": "opencode",
               "model": "ds-xxx",
               "sessionid": "",                        ← 首轮空字符串 = 首轮对话
               "metadata": {
                 "timestampe": "2026-11-17T18:00:00.123",   ← ISO 时间戳，每轮刷新
                 "requestcontext": "userid:xxx,custid:xxx,beid:101"
               }
             }
           }
   → 响应返回 sessionid

③ 后续轮次  同上，message.sessionid 填 ② 返回值，其余字段不变
```

平台对应能力：

| 需求 | 平台能力 |
| --- | --- |
| 前置取 `conversationId`（单步） | 环境「前置接口钩子（`pre_hook`）」，`extract` 支持多字段 |
| 多步登录 / SSO / 换票 / 建会话 | 环境「多步前置鉴权链（`pre_hooks[]`）」，支持独立 `base_url`、`skip_if` 与 `body`/`header`/`cookie` 三元提取 |
| 登录 Cookie 跨步、跨主机粘性复用 | 每执行独立 `CookieJar` + `forward_cookies_across_hosts` 桥接池 + `cookies_template` |
| Basic / mTLS 鉴权 | 环境「Basic 鉴权」与「mTLS 双向证书」 |
| 动态时间戳 | 运行时变量 `{{timestamp_iso}}` |
| 按用例变化 `userid` / `custid` / 账号 | 用例级 `request_variables`（多账号混跑零串号） |
| 首轮空 `sessionid`、次轮回填 | 环境 `session_mode = SERVER_RETURNED` |
| 外部调用链（SQL / 思考 / 隐藏节点）回填 | 绑定 `telemetry_provider_id` + `telemetry_binding`（详见 [`02 · 外部运行底座 Trace 回填定制指南`](02-telemetry-provider-custom.md)） |

---

## 2. 环境配置

进入「环境与模型 → 执行环境」，新建或编辑环境。

### 2.1 基础字段

| 字段 | 值 |
| --- | --- |
| Base URL | `https://<agent-gateway>`（本地 Mock：`http://127.0.0.1:8002`） |
| 接口方法 / 路径 | `POST` / `/api/v1/agent/chat`（按实际调整） |
| 超时 | 按接口 SLA 设置，默认 60s |
| 会话绑定 | **服务端返回会话**（`SERVER_RETURNED`） |

### 2.2 Basic 鉴权

勾选「启用 Basic 鉴权」，填写账号与密码：

- 密码加密存储；无 `environment:secret_read` 权限时接口只返回 `password_set: true`，
  有权限的账号在编辑表单中会回显明文原值；
- 编辑时留空表示不修改密码；
- 执行时自动生成 `Authorization: Basic base64(账号:密码)`，主对话请求与前置接口请求都会携带；
- 如果请求头模板里显式写了 `Authorization`，以模板为准（一般不需要）。

### 2.3 mTLS 双向证书认证

当被测接口要求 **mTLS 双向证书**（例如 `client_cert.pem` + `client_key.pem`）时，勾选「启用 mTLS 双向证书」，填写或上传：

- **客户端证书**：`client_cert.pem`（PEM，包含 `-----BEGIN CERTIFICATE-----`）；
- **客户端私钥**：`client_key.pem`（PEM，支持 `PRIVATE KEY` / `RSA PRIVATE KEY` / `EC PRIVATE KEY` / `ENCRYPTED PRIVATE KEY`）；
- **私钥口令**（可选）：加密私钥的口令；
- **自定义 CA**（可选）：用于校验服务端证书的 CA PEM；不填时沿用环境的 `verify_ssl` 配置。

说明：

- 证书与私钥使用应用层 Fernet 加密存储；无 `environment:secret_read` 权限时接口只返回
  `cert_set` / `key_set` 等布尔标记，有权限的账号在编辑表单中会回显明文 PEM；
- 编辑时留空表示不修改已保存的证书、私钥或 CA；
- 执行、探活与前置接口请求都会携带客户端证书；
- mTLS 与 Basic 鉴权可以同时启用：mTLS 作用于 TLS 传输层，Basic 作用于 `Authorization` 请求头；
- 运行时会将 PEM 写入仅当前进程可读的临时文件，供 httpx 加载，适配器生命周期结束后立即清理。

### 2.4 前置接口钩子：单步 `pre_hook` 与多步鉴权流水线 `pre_hooks[]`

平台兼容两种配置形态；执行优先级为：**若 `pre_hooks` 为非空数组则按序执行 `pre_hooks[]`，否则回退旧版单步 `pre_hook`**（兼容既有环境零迁移）。

#### 形态 A：单步前置接口钩子（`pre_hook`）

仅需一次前置请求（如直接取 `conversationId` 或固定登录接口）时，勾选「启用前置接口钩子」，填写：

```json
{
  "enabled": true,
  "method": "POST",
  "path": "/api/v1/conversation",
  "headers": {},
  "body": {
    "userid": "{{userid}}",
    "custid": "{{custid}}"
  },
  "extract": {
    "conversationId": "$.data.conversationId"
  }
}
```

说明：

- `body` / `headers` / `path` 可用环境变量池与**用例请求变量**渲染；
- 模板支持 Jinja2 表达式，可对变量做去空格 / 替换 / 编码等加工，例如 `"x-agent-usr": "admin_{{ custCode | replace(' ', '') }}"`（完整语法见 [`04 · 模板变量与 Jinja2 表达式语法指南`](04-template-expression-syntax.md)）；
- `extract` 为「变量名 → JSONPath」映射，提取结果写入本执行上下文变量池，供主请求与后续轮次复用；
- 兼容旧配置：不写 `extract` 时沿用 `token_jsonpath` / `token_var`。

#### 形态 B：多步前置鉴权流水线（`pre_hooks[]`）

当被测系统需要先走「Step 1 SSO/网关登录 → Step 2 创建会话 / 取票 → Step 3 主对话」，或存在多套 ToC 测试账号混跑、条件跳过与跨域名 Cookie 传递时，在环境编辑弹窗的 **「多步前置鉴权链（pre_hooks）」** 中按顺序添加步骤：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `step_id` | string | 是 | 步骤唯一标识（界面自动按递增后缀生成，支持自定义如 `toc_login`） |
| `name` | string | 否 | 展示名称（如 `ToC 用户登录`） |
| `enabled` | bool | 否 | 是否启用（默认 `true`） |
| `skip_if` | string | 否 | Jinja2 沙箱布尔表达式（如 `auth_token is defined and auth_token`）；求值为真时安全跳过该步 |
| `method` | string | 否 | `GET` / `POST` / `PUT` / `PATCH` / `DELETE`（默认 `POST`）；`GET`/`DELETE` 下 `body` 自动转 query params |
| `base_url` | string | 否 | 独立底座根地址（如登录中心 `https://sso.internal.example`）；留空默认使用当前环境 `base_url`；保存与运行时均经过 `net_guard` SSRF 白名单校验 |
| `path` | string | 否 | 相对路径（默认 `/`），支持 `{{var}}` 模板，严禁相对路径逃逸或传绝对 URL |
| `headers` / `cookies` / `body` | object / any | 否 | 全量支持模板渲染；同名变量优先级：`用例 request_variables > 前置提取（后步覆盖前步） > 环境变量池` |
| `forward_cookies_across_hosts` | bool | 否 | 跨域 Cookie 桥接开关（默认 `true`）；开启时把该步服务端返回的 `Set-Cookie` 同步写入本执行跨主机桥接池 |
| `extract` | object | 否 | 支持简写 `"$.data.token"` 或**三元提取规则** `{"source": "body|header|cookie", "expr": "...", "required": true}` |

**三元提取（`extract`）示例**：

```json
{
  "auth_token": { "source": "body", "expr": "$.data.token" },
  "trace_hdr": { "source": "header", "expr": "X-Request-Id", "required": false },
  "sso_ticket": { "source": "cookie", "expr": "SSO_TICKET", "required": false }
}
```

- `required` 默认 `true`：必填字段未取到非空值时当次执行立即失败；`source: "cookie"` 会同时检索当次响应 `Set-Cookie` 与桥接池；
- 每条执行的 `TargetApiAdapter` 严格独占一份前置状态与提取变量池：**不跨执行缓存任何 Token / `conversationId` / Cookie**，多测试账号并发混跑彻底零串号；
- 只有全部启用的前置步骤成功执行完毕后才会标记当前执行鉴权就绪；若某次瞬时失败，不会毒化后续独立重试。

#### 2.4.1 双向 `CookieJar` 与主对话 Cookie 模板（`cookies_template`）

- **单执行隔离 `CookieJar`**：每次执行新建独立的 `httpx.Cookies()` 并将底层 `CookieJar` 直接共享给当次执行的 `AsyncClient`；前置步骤与多轮主对话在同域/同执行内粘性复用登录态 `Set-Cookie`（自动遵循 RFC 6265 的 `Domain` domain-match、`Path` 前缀匹配、`Secure` 与 `Expires`/`Max-Age<=0` 清除语义）。
- **跨主机 Cookie 桥接（严格 RFC 6265）**：当登录中心（如 `sso.internal.example`）与 Agent 网关不同域且步骤开启 `forward_cookies_across_hosts=true` 时，响应中的 `Set-Cookie` 会进入该执行独占的内存桥接池，并在校验 `Domain`/`Path`/`Secure`/过期时间后附加到后续请求；主对话响应若下发新 `Set-Cookie` 也会同步刷新桥接池。注意桥接不会突破浏览器同源语义：`Domain=.corp.com` 等带 Domain 属性的 Cookie 可跨同域子域；**host-only Cookie（无 Domain）只回发原主机**。跨主机传递 host-only 票据须通过 `extract`（`source: "cookie"`）提取，再经 `cookies_template` 显式注入。
- **主对话 Cookie 模板（`cookies_template`）**：在界面 **「主对话 Cookie 模板（JSON）」** 配置键值对模板，例如：

```json
{
  "x-auth-token": "{{auth_token}}",
  "x-user-id": "{{username}}",
  "GW_SID": "{{gw_session_cookie | default('')}}"
}
```

- **唯一 `Cookie` 头合成优先级（低 → 高，同名覆盖不重复发送）**：
  1. 执行级 `CookieJar`（域名匹配的 `Set-Cookie`）
  2. 执行级跨主机桥接池（按请求 URL 校验匹配后的值）
  3. 当前前置步骤 `cookies` / 主对话 `cookies_template`
  4. 请求 `headers` 中显式书写的 `Cookie` 头（不区分大小写合并摘除后重拼为唯一 `Cookie` 头）

#### 2.4.2 绑定外部运行底座与同项目 DEV 调试代理

- **绑定外部运行底座**：在环境编辑弹窗底部选择 **「绑定外部运行底座」**（`telemetry_provider_id`），并填写 **「底座绑定参数（JSON）」**（`telemetry_binding`，如 `{"agent_code":"bill-qa-v2","sync_enabled":true,"async_enabled":true}`）。`telemetry_binding` 仅填写非敏感环境参数，外部底座的认证凭据统一维护在 `TelemetryProvider.auth_config`（详见 [`02 · 外部运行底座 Trace 回填定制指南`](02-telemetry-provider-custom.md)）。
- **同项目 DEV 单条调试代理（`allow_dev_debug`）**：仅 **QA 共享环境**（`SHARED`）且拥有 `env:manage_shared` 权限的成员可勾选 **「允许同项目 DEV 单条调试代理（allow_dev_debug）」**。开启后，同项目 DEV 团队成员可在 DEV 团队安全发起单条代理调试（可用临时 `debug_variables` 覆盖账号密码试跑多步前置链）；代理返回的响应体、请求预览与日志对 `Cookie`、`Authorization` 与所有提取密钥强制脱敏，绝不回传 QA 共享密钥明文。

### 2.5 请求体模板

```json
{
  "conversationId": "{{conversationId}}",
  "message": {
    "content": "{{query}}",
    "type": "text",
    "xxx": "固定值",
    "agent": "opencode",
    "model": "ds-xxx",
    "sessionid": "{{session_id}}",
    "metadata": {
      "timestampe": "{{timestamp_iso}}",
      "requestcontext": "userid:{{userid}},custid:{{custid}},beid:101"
    }
  }
}
```

- 示例中的 `xxx`、`agent`、`model` 为固定字段，按真实接口保留/增删；
- 模板支持 Jinja2 表达式：可拼接固定前缀、去空格、做 Base64 / MD5 / 时间格式化等，例如
  `"x-agent-usr": "admin_{{ custCode | replace(' ', '') }}"`、
  `"ts": "{{ now('%Y%m%d%H%M%S') }}"`（完整语法见 [`04 · 模板变量与 Jinja2 表达式语法指南`](04-template-expression-syntax.md)）；
- 首轮 `sessionid` 会渲染为 `""`，服务端按首轮处理；后续轮次自动填入响应返回值；
- `timestampe` 的字段名以接口为准（示例沿用对接报文中的拼写）。

### 2.6 响应提取器

```json
{
  "final_answer": "$.data.answer",
  "session_id": "$.data.sessionid",
  "intent": "$.data.intent"
}
```

- `session_id` 必须指向真实的会话字段路径，`SERVER_RETURNED` 模式依赖它回填；
- 自定义提取器为**整体替换**，请至少保留 `final_answer` 与 `session_id`；
- 其余字段（`intent` / `generated_sql` / `api_params` 等）按需保留。

**条件解析（流式场景推荐）**：当 Agent 的流式帧里存在多种结构（如 `type=chart`、`type=text`），
需要「**有 chart 就取最后一次 chart 的 message，否则取最后一次 context**」这类条件逻辑时，
字段值可以用**条件规则对象**替代字符串 JSONPath：

```json
{
  "final_answer": {
    "rules": [
      {
        "id": "IF-最后一次chart",
        "path": "$..[?(@.type=='chart')]",
        "occurrence": "last",
        "take": ["$.message", "$..message"],
        "take_parent": ["$.message"]
      },
      { "id": "ELSE-最后一次context", "path": "$..context", "occurrence": "last" }
    ],
    "fallback_content": true
  },
  "session_id": "$.data.sessionid"
}
```

规则按序求值、首个产出非空值的规则生效（if / elif / else），支持任意深度条件匹配、
`first` / `last` / 下标选择命中、同级（`take`）与上级（`take_parent`）相对导航、
多字段拼接（`take_join`，支持跨层级 `parent::` 前缀混拼）、
SSE 帧序保留（`$._frames`）；命中轨迹写入执行记录「原始报文」的 `extraction` 节点，
保存时对非法规则直接 422 报错。字符串 JSONPath 形态行为不变，存量环境零迁移。

完整语法、语义顺序、更多样例与排障说明见 [`03 · 响应提取器配置指南`](03-response-extraction.md)。

### 2.7 完整环境 JSON 参考

```json
{
  "code": "AGENT-PROD",
  "name": "Agent 生产评测环境",
  "base_url": "https://<agent-gateway>",
  "health_path": "/health",
  "api_method": "POST",
  "api_path": "/api/v1/agent/chat",
  "session_mode": "SERVER_RETURNED",
  "basic_auth": { "username": "<账号>", "password": "<密码>" },
  "mtls": {
    "client_cert_pem": "-----BEGIN CERTIFICATE-----\n...",
    "client_key_pem": "-----BEGIN PRIVATE KEY-----\n...",
    "key_password": "<私钥口令，可选>",
    "ca_cert_pem": "-----BEGIN CERTIFICATE-----\n... 可选"
  },
  "pre_hook": {
    "enabled": true,
    "method": "POST",
    "path": "/api/v1/conversation",
    "body": { "userid": "{{userid}}", "custid": "{{custid}}" },
    "extract": { "conversationId": "$.data.conversationId" }
  },
  "headers_template": {},
  "body_template": {
    "conversationId": "{{conversationId}}",
    "message": {
      "content": "{{query}}",
      "type": "text",
      "agent": "opencode",
      "model": "ds-xxx",
      "sessionid": "{{session_id}}",
      "metadata": {
        "timestampe": "{{timestamp_iso}}",
        "requestcontext": "userid:{{userid}},custid:{{custid}},beid:101"
      }
    }
  },
  "extractors": {
    "final_answer": "$.data.answer",
    "session_id": "$.data.sessionid"
  },
  "timeout_seconds": 60,
  "verify_ssl": true,
  "is_active": true
}
```

> 通过界面保存时无需手写整段 JSON；此段用于核对字段或通过接口批量初始化。

**多步鉴权 + 双向 Cookie + 外部底座绑定 JSON 示例（ToC 多账号混跑场景）**：

```json
{
  "code": "TOC-AGENT-QA",
  "name": "ToC 多账号评测环境",
  "base_url": "https://agent.internal.example",
  "health_path": "/health",
  "api_method": "POST",
  "api_path": "/api/v1/agent/chat",
  "session_mode": "SERVER_RETURNED",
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
  },
  "telemetry_provider_id": 1,
  "telemetry_binding": {
    "agent_code": "bill-qa-v2",
    "sync_enabled": true,
    "async_enabled": true
  },
  "extractors": {
    "final_answer": "$.data.answer",
    "session_id": "$.data.sessionid"
  },
  "timeout_seconds": 60,
  "verify_ssl": true,
  "is_active": true
}
```

---

## 3. 用例配置

每条用例只需维护**按用例变化**的字段，通常就是 `userid` / `custid`：

```json
{
  "code": "AGENT-CASE-001",
  "name": "账单查询（用户 A）",
  "case_type": "SINGLE",
  "environment_code": "AGENT-PROD",
  "query": "帮我查一下本月账单总额",
  "request_variables": {
    "userid": "13800138000",
    "custid": "C0001"
  }
}
```

- 用例抽屉「请求变量」支持按行或 JSON 编辑；
- **会话方式由执行环境统一决定**，用例上不再提供选择项；
- 运行时保留字（`query` / `history` / `history_text` / `turn` / `timestamp_iso`）不能出现在请求变量里；`session_id` 不是保留字，但运行时会用会话实际值覆盖同名变量。

---

## 4. 配置验证

### 4.1 报文预览（不发真实请求）

1. 保存环境后，点击「报文预览」，选择一条示例用例；
2. 检查：
   - `conversationId` 来源标注为「前置接口」，预览值为占位符 `<前置接口注入:conversationId>`；
   - `session_id` 来源为「会话」，首轮为空字符串；
   - `timestamp_iso` 来源为「运行时」，值为 ISO 时间；
   - `userid` / `custid` 来源为「用例」；
   - `Authorization` 显示为 `***`（Basic 鉴权已启用）。

### 4.2 单条调试

1. 在用例抽屉点击「调试」；
2. 执行完成后进入 Trace 页，检查第 1 轮「原始报文」：
   - 请求头含 `Authorization: Basic ***`；
   - 请求体 `conversationId` 为前置接口返回值；
   - `message.sessionid` 为 `""`；
   - `metadata.timestampe` 为 ISO 时间字符串；
3. 第 2 轮：
   - `conversationId` 与第 1 轮一致；
   - `message.sessionid` 等于第 1 轮响应中的 `sessionid`；
   - `timestampe` 已刷新（与第 1 轮不同）；
4. 若「会话」徽标提示连续性异常，优先检查 `extractors.session_id` 路径。

### 4.3 本地 Mock 验证（无需真实环境）

Mock 已内置等价接口（启动 `uvicorn mock_servers.target_api:app --port 8002`）：

| 接口 | 行为 |
| --- | --- |
| `POST /api/v1/conversation` | 校验 Basic 头，返回 `data.conversationId`，回显请求参数 |
| `POST /api/v1/agent/chat` | 校验 Basic 头；`message.sessionid` 为空视为首轮并生成 `sessionid`；回显 `received` |

> 内置演示环境 **`QA-MOCK-JSON`** 已按本文配置好（Agent 报文、Basic 鉴权、前置 `conversationId`、时间戳），
> 68 条 `ACTIVE` 演示用例默认绑定该环境（另有 1 条绑定已停用环境），可直接执行或调试验证。

手工验证命令（PowerShell）：

```powershell
$basic = "Basic " + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("<账号>:<密码>"))
$h = @{ "Content-Type" = "application/json"; "Authorization" = $basic }

# 1) 取 conversationId
$conv = Invoke-RestMethod -Uri "http://127.0.0.1:8002/api/v1/conversation" -Method Post -Headers $h `
  -Body ([Text.Encoding]::UTF8.GetBytes('{"userid":"13800138000","custid":"C0001"}'))
$conv.data.conversationId

# 2) 首轮（sessionid 为空）
$b1 = @{ conversationId = $conv.data.conversationId; message = @{ content = "帮我查一下本月账单总额"; type = "text"; sessionid = ""; metadata = @{ timestampe = "2026-11-17T18:00:00.000" } } } | ConvertTo-Json -Depth 6
$r1 = Invoke-RestMethod -Uri "http://127.0.0.1:8002/api/v1/agent/chat" -Method Post -Headers $h `
  -Body ([Text.Encoding]::UTF8.GetBytes($b1))
$r1.data.sessionid

# 3) 次轮（带上 sessionid）
$b2 = @{ conversationId = $conv.data.conversationId; message = @{ content = "那费用都包含哪些项目？"; type = "text"; sessionid = $r1.data.sessionid; metadata = @{ timestampe = "2026-11-17T18:00:01.000" } } } | ConvertTo-Json -Depth 6
Invoke-RestMethod -Uri "http://127.0.0.1:8002/api/v1/agent/chat" -Method Post -Headers $h `
  -Body ([Text.Encoding]::UTF8.GetBytes($b2))
```

Mock 环境下：

| 字段 | 值 |
| --- | --- |
| Base URL | `http://127.0.0.1:8002` |
| 对话路径 | `/api/v1/agent/chat` |
| 前置路径 | `/api/v1/conversation` |
| Basic 账号 / 密码 | 任意非空（Mock 只校验 Basic 头存在，并回显账号） |
| 提取器 | `{"final_answer": "$.data.answer", "session_id": "$.data.sessionid"}` |

---

## 5. 常见问题

| 现象 | 原因与处理 |
| --- | --- |
| 执行报「前置接口失败 HTTP 401」 | Basic 账号密码错误，或前置接口使用了另一套鉴权；检查环境 Basic 或 `pre_hooks[]` 登录步骤配置 |
| 执行报「前置步骤 xxx 未提取到字段: auth_token」 | `extract` 的 `source`（`body`/`header`/`cookie`）或表达式与实际响应不符；非必填字段需设置 `"required": false` |
| 执行报「前置步骤 xxx 变量缺失: username」 | 用例 `request_variables` 与环境变量池均未提供 `username`，或可复用 `debug_variables` 临时调试参数 |
| `pre_hooks[]` 多步同时配置 `pre_hook` 未生效 | 当 `pre_hooks` 为非空数组时优先级高于旧单步 `pre_hook`；清空 `pre_hooks` 或把步骤统一迁入 `pre_hooks[]` |
| 前置步骤拿到的 `Set-Cookie` 未带到主对话 | 检查主对话与登录中心是否不同域名且开启 `forward_cookies_across_hosts: true`，并核对服务端 `Set-Cookie` 的 `Domain` / `Path` / `Secure` 属性是否匹配主对话 URL |
| 报错提示 URL / 路径 SSRF 校验拒绝 | `pre_hooks[].base_url` 与 `TelemetryProvider.base_url` 需加入平台 SSRF 白名单，`path` 必须为相对路径且禁止包含 `..` 或 `://` |
| 第 2 轮没有带上 `sessionid` | `extractors.session_id` 路径不对，或会话模式不是 `SERVER_RETURNED` |
| `timestampe` 是空值 | 模板写成 `{{timestamp}}`；正确变量名是 `{{timestamp_iso}}` |
| 接口把 `${userid}` 原样收下 | 平台占位符是 `{{userid}}`，需把报文里的 `${...}` 改为 `{{...}}` |

---

## 6. 安全与运维提示

- Basic 密码、mTLS 客户端证书/私钥/口令以及环境变量 `is_secret=true` 均使用应用层 Fernet 加密存储，无 `environment:secret_read` 权限只返回布尔标记或 `***` 占位符，临时 mTLS 证书文件在适配器关闭后立即清理；
- **单执行隔离（SEC-01）**：每条执行的 `TargetApiAdapter`、执行级 `CookieJar`、跨主机桥接池与 `_hook_variables` 严格隔离，并发混跑多 ToC 账号零串号；
- **全链路脱敏（SEC-03）**：`Authorization`、`Cookie`、静态模板敏感字面量与前置运行期动态提取的 Token / Cookie 均会在写入 `TurnTrace`、`.json.zst`、SSE 事件、裁判/自检上下文、`allow_dev_debug` 调试代理响应以及异步遥测回填前自动脱敏；
- **SSRF 防护（SEC-04）**：`pre_hooks[].base_url`、`TelemetryProvider.base_url` 与模板渲染后的相对 `path` 在保存与运行时均经过 `net_guard` 校验且强制 `follow_redirects=False`；
- 其他部署环境升级后需执行一次 `alembic upgrade head`（应用 `environment.pre_hooks`、`environment.cookies_template`、`telemetry_provider` 等迁移）。

---

## 7. 相关文档

- 多步鉴权链与外部底座架构规范：[`03 · 被测 Agent 协议对接与外部底座`](../architecture/03-agent-integration-and-telemetry.md)
- 外部运行底座（`GENERIC_HTTP` / SPI）对接指南：[`02 · 外部运行底座 Trace 回填定制指南`](02-telemetry-provider-custom.md)
- 响应条件规则与流式提取语法：[`03 · 响应提取器配置指南`](03-response-extraction.md)
- 模板表达式与沙箱语法：[`04 · 模板变量与 Jinja2 表达式语法指南`](04-template-expression-syntax.md)
