<div align="center">

# 企业级 AI Agent 自动化评测与质量治理平台

**面向多项目对话式 AI Agent 的自动化批量评测、精密判分与全生命周期质量治理平台**

<p>
  <img alt="Python 3.14" src="https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-Async-009688?logo=fastapi&logoColor=white">
  <img alt="Vue 3.5" src="https://img.shields.io/badge/Vue-3.5%20%2B%20TS%205.9-4FC08D?logo=vuedotjs&logoColor=white">
  <img alt="PostgreSQL 18" src="https://img.shields.io/badge/PostgreSQL-18%20FORCE%20RLS-4169E1?logo=postgresql&logoColor=white">
  <img alt="Valkey 9" src="https://img.shields.io/badge/Valkey-9-DC382D?logo=redis&logoColor=white">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-35%20Tools%20%7C%209%20Resources%20%7C%205%20Prompts-6366F1">
</p>

**让企业级 AI Agent 的质量评估，从「玄学抽检」进化为可量化、可复现、可审计、多团队协同的工业级质量流水线。**

[快速体验](#5-分钟极速体验内置全套-mock) · [核心竞争力](#核心竞争力) · [技术架构](#硬核技术架构) · [工作原理](#工作流全景) · [文档中心](#文档中心)

</div>

---

## 为什么选择这个平台？

通用 LLM 评测脚本只适合「一问一答」的玩具场景；一旦进入**企业级多项目 Agent**（如问账、问计、问因、金融/政企专业问答、数据查数助手等）——**精确数值错一位、业务口径偏一句就是事故，多轮追问丢上下文或调错工具更是生产灾难**——传统人工抽检与单轮打分瞬间失灵。

本平台专为**高精度、强口径、多轮复杂交互的问答式 AI Agent**打造，天然支持多条业务线 Agent 独立入驻与并行治理（内置电信计费问账项目作为开箱即用的完整演示数据集）：

- **告别主观玄学**：规则硬校验 × 答案契约四道闸门 × 白盒取数取证 × 多裁判 `AVG / VETO` 一票否决，用硬指标回答「这次迭代能不能上线」。
- **告别孤岛脚本**：一套平台同时支撑任意多个 Agent 项目、`DEV` / `QA` 双团队隔离与 8 类资产协同流转。
- **零外部依赖开箱验真**：内置 OpenAI 兼容 Mock LLM、Mock 被测 Agent 与 Mock 取数执行器，**无需真实 Key 与生产接口，本机 5 分钟离线跑通全链路**。

---

## 核心竞争力

### 1. 零幻觉「答案契约 + 名称-数值绑定」混合判分引擎
不止看「回答里有没有出现这个数字」，而是用工程化红线锁死准确率：
- **四道闸门裁决（`ANSWER_CONTRACT`）**：安全闸门 → 行为闸门（澄清 / 拒答 / 部分披露）→ 事实闸门（Must / May / MustNot 包络）→ 扩展闸门，彻底杜绝 LLM 裁判「和稀泥」。
- **名称-数值防张冠李戴**：自动校验数值是否归属正确业务实体（例如防止「账单 100 / 税额 10」答反成「账单 10 / 税额 100」蒙混过关）。
- **白盒取证 + 侥幸诊断**：联动底层只读数据源执行 `GoldQuery` 交叉验证，精准识别「蒙对答案但取数逻辑错误」的 `lucky_pass`；并支持**判分器变异自检**，用变异样本反向验证判分器自身检出率与误杀率。
- **多裁判混合策略**：同时支持传统 4 维评分 + 规则硬校验 + 多 LLM 裁判并行（`AVG` 均分 / `VETO` 一票否决）。

### 2. 动态多轮对抗模拟 + AI 全字段起草 + 零污染调试台
覆盖静态脚本永远测不到的真实人类对话：
- **三类用例形态**：单轮问答、静态多轮脚本、**LLM 动态多轮模拟**——模拟器按用户目标与人设「挤牙膏式」逐轮释放隐藏信息，内置**轮次上限 / 复读检测 / 主动放弃**三重熔断。
- **AI 帮我填（绝不编造数字）**：一键起草多轮对话、事实包络、规则与响应契约；严守「无依据的金额与日期绝不编造，自动归入待补充」，人审确认后才落库。
- **所见即所得调试工作台**：表单改完即试跑，不产生垃圾版本、不退回评审态、不污染大盘通过率统计（`SANDBOX` 独立隔离），支持失败后在同一会话**追问 Agent 自检根因**。

### 3. 零侵入协议适配：任何 HTTP(S) JSON / SSE 对话式 Agent 开箱即接
不用改被测 Agent 一行代码，配置即对接：
- **全形态接入**：原生支持 SSE 流式（实时统计首字时延 TTFT）与 JSON 非流式、Basic Auth、mTLS 双向证书与**前置接口钩子**（登录换 Token / 创建 `conversationId` 多字段提取）。
- **Jinja2 沙箱模板 + 条件提取引擎**：请求头/体支持表达式与内置编码过滤器（Base64 / MD5 / SHA256 / 时间戳）；响应提取支持 JSONPath 与 `if / elif / else` 条件规则、`occurrence=last` 与 SSE 帧序精准命中。

### 4. PostgreSQL 内核级多租户隔离 + 三层 RBAC 治理
面向中大型产研测多团队协作原生设计，而非事后打补丁：
- **内核级硬隔离**：运行态强制低权限数据库账号 + PostgreSQL 事务级 `FORCE RLS` + 启动期 `NOBYPASSRLS` 熔断校验，不同项目 Agent 数据物理级零串流。
- **三层 RBAC（`平台 → 项目 → 团队`；后端标识 `Platform → Domain → Project`）**：11 个内置角色 + 自定义项目/团队角色 + 严格作用域隔离；支持**自助注册、邀请码/申请入组引导中心（`/onboarding`）与项目总览（`/domains`）**。
- **分级密钥纵深保护**：Fernet 加密落库、全链路脱敏落盘；平台共享密钥仅超管可见、个人调测环境密钥仅本人与超管可见，杜绝越权泄密。

### 5. 全平台 8 类资产统一协作流转（DEV ↔ QA 工业级闭环）
把研发调测与测试回归的真实协作摩擦彻底打通：
- **四级就近归属解析（`个人 < 团队 < 项目 < 平台`）**：模型、Prompt、业务口径、取数能力与数据源按 `STAGE（团队）> DOMAIN（项目）> PLATFORM（平台）` 自动就近生效；取数能力按数据源编码随团队自动路由，**跨环境迁移零手改**。
- **跨团队环境安全协作**：QA 环境可一键授权开发「借用调测」（仅允许试跑，屏蔽密钥与配置明文）；支持 `DEV ↔ QA` **双向协议模板复用与同步**，自动剥离密钥并保留本地 IP/鉴权。
- **双向门禁流转 + 盲测防泄露**：`DEV → QA` 提交与 `QA → DEV` 缺陷下发均走硬门禁与异人审批，内置双向单血缘防冲突、5 重重复流转防呆，以及 **`QA_GOLDEN` 黄金盲测集防泄露保护**。

### 6. 原生 MCP 编排 + 零停机高吞吐企业架构
专为 AI Native 工作流与大规模回归稳定性而生：
- **原生 MCP Streamable HTTP（`POST /mcp`）**：内置 **35 Tools / 9 Resources / 5 Prompts**，让 OpenCode / Claude / 内部 AI Agent 直接驱动用例起草、回归执行、Trace 根因定位与发布门禁报告；配备 **`PROJECT` / `USER` / `GLOBAL` 三类用户绑定安全令牌**，全程记录真实 `actor_id` 审计。
- **零新增中间件 + 零停机热发布**：仅依赖 PostgreSQL 18 + Valkey 9；后端同镜像拆分为 `api / worker-qa / worker-dev / cron / db-init` 五类无状态进程，Trace 经 Zstd 按团队物理冷热分治，支持失败指数退避重试、断点续做/崩溃自愈，以及 **`< 20s` API 蓝绿切换 + 在途长耗时用例永不中断的 Worker 软排空**。

---

## 硬核技术架构

> **拒绝玩具脚本式实现**——全系统按企业级高可靠、多租户、零停机标准工程化设计，且**零新增重型中间件**（仅依赖 PostgreSQL 18 + Valkey 9）。

```mermaid
flowchart TB
    subgraph Entry["接入与编排层"]
        SPA["Vue 3.5 + TS 多租户 SPA\nTab 独立内存 activeProjectId"]
        MCPClient["AI Coding Agent / CI\nMCP Streamable HTTP · ae_pat_* / ae_adm_*"]
    end

    subgraph Edge["边缘网关"]
        NGX["Nginx 1.30 (非 root / read_only)\nSPA · WS · MCP SSE · upstream_api.inc 蓝绿热切"]
    end

    subgraph Runtime["同镜像五类无状态进程 (UID 10001 / cap_drop: ALL)"]
        API["api (Uvicorn 多 Worker)\nREST + WebSocket + 进程内 FastMCP"]
        WQA["worker-qa 算力池\n窗口函数公平抢占 · 软排空"]
        WDEV["worker-dev 算力池\n开发调测隔离 · 软排空"]
        CRON["cron 调度面\n定时入队 · 孤儿回收 · TTL 清理"]
    end

    subgraph Data["数据与控制面（零新增中间件）"]
        PG[("PostgreSQL 18\n低权限账号 + 事务级 FORCE RLS\n4-GUC 上下文自动重放")]
        RD[("Valkey 9\nZSET 三层并发槽位 · 心跳租约\nEventBus Fail-Closed 推送")]
        FS[("Zstd 冷热存储\n{domain}/{stage}/p_{pid}\n原子落盘 · 流式 Gzip 导出")]
    end

    SPA & MCPClient --> NGX --> API
    API & WQA & WDEV & CRON --> PG
    API & WQA & WDEV & CRON --> RD
    API & WQA & WDEV & CRON --> FS
```

| 技术维度 | 关键工程实现 |
| :--- | :--- |
| **三道纵深租户防线** | 突破传统 `WHERE project_id = ?` 脆弱过滤：**PG 事务级 `FORCE RLS`（4-GUC `set_config`）+ SQLAlchemy `after_begin` 重放 + `do_orm_execute`/`before_flush` ORM 拦截**；启动期强检运行时账号必须 `NOSUPERUSER NOBYPASSRLS`，内核级杜绝跨租户数据泄露。 |
| **零中间件分布式调度** | 无需 Kafka / Celery / RabbitMQ：独立 `worker-qa` / `worker-dev` 算力池通过 **PG 窗口函数跨项目公平抢占 + Redis ZSET 三层并发槽位（项目 / 环境 / 任务）+ 15s 租约续期 + 孤儿任务自愈 + 实例崩溃自动续做**，兼顾极简运维与高吞吐稳定性。 |
| **零停机蓝绿 + 长用例永不中断** | 遵循 Expand-and-Contract 迁移规范，`release.sh` 通过 Nginx `upstream_api.inc` 热重载实现 **`< 20s` API 蓝绿无感发布**；旧 Worker 切入 `DRAINING` 停止抢占新任务、**绝不强杀在途协程**，持续续租直至长耗时多轮用例全部到达终态后优雅退场。 |
| **Trace 冷热分治 + 实时通道安全** | PG 仅存检索热字段，10 个重型调用链/原始报文字段经 **Zstd 压缩原子落盘**（`.tmp` + `os.replace`），按项目与团队物理分治；WS 长连接每 20s 周期复验成员资格与 `token_version`，`EventBus` 按 `project_id` Fail-Closed 强过滤，杜绝实时事件串流。 |
| **纵深执行安全 + 零开销 MCP** | 模板渲染运行在 `Jinja2 SandboxedEnvironment` 防 SSTI；内置 SSRF 网段防护、多密钥不停机 Fernet 轮换与全链路 `redact_secrets` 脱敏；`/mcp` 通过 **`httpx.ASGITransport` 进程内直调**全量复用现有 REST / 三层 RBAC / PG RLS，零网络开销、零逻辑冗余。 |

---

## 工作流全景

```mermaid
flowchart LR
    A["零侵入环境对接\nJSON / SSE · Basic / mTLS\n前置钩子 · Jinja2 · 条件提取"] --> B["用例生产与门禁\nAI 帮我填 · 沙盒试跑\n取证校验 · 评审冻结"]
    B --> C["DEV ↔ QA 资产协同\n8 类资产三级共享\n双向审批 · 盲测保护"]
    C --> D["高并发批量执行\nQA/DEV 独立 Worker\n三重熔断 · 异常重试 · 续做"]
    D --> E["全链路观测与定责\n大盘/TTFT/P95 · Zstd Trace\n趋势/Run 对比 · 失败自检"]
    E -->|沉淀候选坏例 / 修订口径| B
    MCP["MCP Agent 编排\n35 Tools / 9 Resources / 5 Prompts"] -.用户绑定安全令牌.-> D
    MCP -.自动诊断 & 门禁报告.-> E
```

---

## 5 分钟极速体验（内置全套 Mock）

### 方式一：Docker Compose 一键拉起全栈 + 离线演示集（推荐）

```bash
cp deploy/.env.docker.example .env.docker
docker compose -f docker-compose.yml -f deploy/compose/docker-compose.demo.yml up -d
```

启动后访问 `http://127.0.0.1:8080`，默认管理员账号 `admin` / `admin123`。**Demo 叠加层**会写入：**3 大项目 × 6 个团队**（问账 / 问计 / 问因 × DEV / QA）、118 条多形态用例、21 个环境、6 类 L2 资产三级共享、统一审批样例、真实历史任务与 Telemetry 四态回填，全部可在页面直接走查。完整账号矩阵与走查路线见 [`11 · 演示数据集与内置 Mock 走查指南`](docs/guides/11-demo-dataset.md)。

> 出厂初始化（不带 `--demo`）是干净环境：仅保留 4 套内置 Prompt（固定 V1）、权限目录、内置角色与引导管理员，不预制任何业务域、团队或演示数据；默认视图由前端按系统配置渲染。

### 方式二：本机源码开发启动（Windows / Linux / macOS）

> 前置依赖：Python 3.14+、Node.js 26+、PostgreSQL 18+、Valkey 9+

```bash
# 1. 初始化后端配置、建库（--demo 会重建三大项目演示数据；去掉 --demo 即干净出厂环境）
cd backend
python -m venv .venv && source .venv/bin/activate   # Windows: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
cp .env.example .env
python -m agent_eval.db.init_db --demo --reset --force-reset

# 2. 启动 API（8000）与内置 3 套离线 Mock（LLM 8001 / 被测 Agent 8002 / 取数执行器 8003）
python -m uvicorn agent_eval.main:app --host 127.0.0.1 --port 8000
python -m uvicorn mock_servers.llm_api:app --host 127.0.0.1 --port 8001
python -m uvicorn mock_servers.target_api:app --host 127.0.0.1 --port 8002
python -m uvicorn mock_servers.capability_api:app --host 127.0.0.1 --port 8003

# 3. 启动前端（另开终端，访问 http://127.0.0.1:5173）
cd ../frontend && npm install && npm run dev
```

<details>
<summary>可选：生成历史大盘/趋势数据与运行自动化回归测试</summary>

```bash
# 生成近 6 天多团队演示历史（批量 / 续做 / 重试 / 在途终止 / 定时计划 / 自检 / Telemetry 四态）
cd backend
python scripts/seed_demo_history.py
python scripts/seed_environment_runs.py --project-code ask-bill-qa --env-code BILL-QA-SSE
python scripts/seed_environment_runs.py --project-code ask-plan-qa --env-code PLAN-QA-SSE

# 后端单测 / Lint / MCP 自检 / 冒烟
python -m pytest -q
python -m ruff check agent_eval scripts tests
python scripts/mcp_selftest.py
python scripts/api_smoke.py

# 前端类型检查与构建
cd ../frontend && npm run typecheck && npm run build
```

</details>

---

## 生产部署

- **容器化蓝绿发布与单机 K8s（推荐）**：内置多阶段非 root 镜像、只读根文件系统加固层、外部托管 PG/Redis 叠加层、内网离线镜像打包、`release.sh` 零停机蓝绿发布/回滚脚本及 `deploy/k8s/base/` 单机 Kustomize 清单，详见 [`09 · 容器化发布方案与运维指南`](docs/guides/09-container-release.md)。
- **单机无 Docker 部署**：提供 Linux `systemd` + Nginx 备选方案，详见 [`10 · 单机部署指南`](docs/guides/10-standalone-deployment.md)；整体架构与运维容量基线见 [`07 · 部署架构与运维基线`](docs/architecture/07-deployment-and-operations.md)。

### 并发治理与容量参数速查

| 参数 | 默认值 | 作用 |
| :--- | :--- | :--- |
| `WORKER_CAPACITY_MODE` | `auto` | `auto` 按容器 cgroup 推导；`fixed` 直接使用硬上限 |
| `WORKER_MAX_CONCURRENCY` | `500` | 单 Worker 绝对硬上限，任何模式不可突破 |
| `WORKER_FALLBACK_CONCURRENCY` | `20` | 无 cgroup / 无法识别容器规格时的安全回退 |
| `WORKER_MIN_CONCURRENCY` | `10` | 容量推导下限（硬上限更小时以硬上限为准） |
| `WORKER_MEMORY_LIMIT` | `2g` | Compose `mem_limit`，作为 `auto` 模式的 cgroup 输入 |
| `WORKER_MEMORY_HEADROOM_MB` | `512` | 为解释器 / 线程池 / 缓冲区预留的内存余量 |
| `WORKER_PER_CASE_MEMORY_MB` | `8` | 单在途用例的估算内存占用 |
| `TRACE_WRITE_CONCURRENCY` | `4` | 同时进入 Trace 写盘 + DB 事务的协程上限 |
| `LLM_JUDGE_MAX_CONCURRENCY` | `16` | 进程级 LLM 裁判信号量上限；`0` 表示不限制 |
| `TELEMETRY_BACKFILL_CONCURRENCY` | `4` | 阶段 B 遥测回填有界并发 |
| `CASE_LEASE_SECONDS` | `60` | 执行行租约时长，必须显著大于续租周期 |
| `CASE_LEASE_RENEW_SECONDS` | `15` | Worker 进程级批量续租周期 |
| `CASE_HARD_TIMEOUT_SECONDS` | `1200` | 单用例硬超时；Compose `stop_grace_period` 必须更大 |
| `ENVIRONMENT_CONCURRENCY_LIMIT` | `10` | 历史环境行的兜底并发上限（新环境以 `max_concurrency` 为准） |
| `SLOT_LOSS_POLICY` | `WARN` | 并发槽位连续丢失策略：`WARN` 观察或 `YIELD` 取消并让回 `QUEUED` |

> 容量红线：`TRACE_WRITE_CONCURRENCY` 必须小于 Worker 连接池预算（`POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW`），`stop_grace_period` 必须大于 `CASE_HARD_TIMEOUT_SECONDS`；完整说明见 [`05 · 执行引擎、并发治理与数据保留`](docs/architecture/05-execution-engine-concurrency-and-retention.md) 与 [`09 · 容器化发布方案与运维指南`](docs/guides/09-container-release.md)。

---

## 技术栈与目录速览

| 层级 | 技术选型 |
| :--- | :--- |
| **后端与引擎** | Python 3.14 · FastAPI · SQLAlchemy 2.0 Async · Alembic · FastMCP 1.x · Jinja2 Sandbox · Zstd |
| **前端界面** | Vue 3.5 (`<script setup>`) · TypeScript 5.9 · Vite 8（Rolldown）· Tailwind CSS v4 · Pinia · ECharts 6 |
| **数据与控制面** | PostgreSQL 18（事务级 `FORCE RLS`）· Valkey 9（并发槽位 / 租约 / EventBus / 精准读缓存）· Nginx 1.30 |

```text
agent-eval/
├── backend/       # FastAPI API、独立 Worker/Cron、执行与判分引擎、PG RLS、MCP 服务端与内置 Mock
├── frontend/      # Vue 3 + TS 多租户 SPA、调试工作台、Trace 诊断、流转中心与权限管理
├── deploy/        # 生产/外部库/演示 Compose、单机 K8s Kustomize 清单、Nginx TLS/蓝绿配置与发布脚本
└── docs/          # 双分类文档中心（系统特性与架构设计 architecture/ + 操作指导与接入参考 guides/）
```

---

## 文档中心

完整导航见 [`docs/README.md`](docs/README.md)：

| 分类 | 文档 | 核心内容 |
| :--- | :--- | :--- |
| **系统与架构** | [`01-rbac-multi-tenant-and-security.md`](docs/architecture/01-rbac-multi-tenant-and-security.md) | 39 表五层隔离、70 项权限 × 11 内置角色三层 RBAC、PostgreSQL `FORCE RLS`、自助入驻与三类用户绑定令牌 |
| **系统与架构** | [`02-unified-approval-and-asset-governance.md`](docs/architecture/02-unified-approval-and-asset-governance.md) | 8 类资产协作边界（裁撤 `DataSource` 伪发布）、唯一审批表 `approval_request`（11 类 × 8 状态）、`/api/v1/approvals` 与 `manage_approvals` |
| **系统与架构** | [`03-agent-integration-and-telemetry.md`](docs/architecture/03-agent-integration-and-telemetry.md) | 执行环境协议、多步前置鉴权链（`pre_hooks[]`）与 `CookieJar`、Jinja2 模板、提取器与外部 `TelemetryProvider` 异步回填架构 |
| **系统与架构** | [`04-case-grading-and-trace-contract.md`](docs/architecture/04-case-grading-and-trace-contract.md) | 用例 Excel 导入导出规范、4 维评分 vs 答案契约四道闸门、单笔执行详情与多轮 Trace 架构 |
| **系统与架构** | [`05-execution-engine-concurrency-and-retention.md`](docs/architecture/05-execution-engine-concurrency-and-retention.md) | 四维并发治理与抢占、Worker cgroup 容量、故障接管与控制面减负、Valkey Epoch 读缓存与保留清理 |
| **系统与架构** | [`06-notifications-and-mcp-integration.md`](docs/architecture/06-notifications-and-mcp-integration.md) | 通知订阅中心（24 规范事件、User RLS、WS、`GENERIC_WEBHOOK` 与 SPI）与 MCP Streamable HTTP（42 Tools / 11 Resources / 6 Prompts） |
| **系统与架构** | [`07-deployment-and-operations.md`](docs/architecture/07-deployment-and-operations.md) | 生产技术栈基线（PG 18 / Valkey 9 / Python 3.14 / Nginx 1.30 / Vite 8）、容器拓扑、蓝绿发布与运维基线 |
| **对接与语法** | [`01-agent-integration.md`](docs/guides/01-agent-integration.md) · [`02-telemetry-provider-custom.md`](docs/guides/02-telemetry-provider-custom.md) · [`03-response-extraction.md`](docs/guides/03-response-extraction.md) · [`04-template-expression-syntax.md`](docs/guides/04-template-expression-syntax.md) | Agent 真实报文对接（Basic / mTLS / `pre_hooks[]`）· Telemetry SPI 定制 · 条件响应提取器语法 · Jinja2 沙箱模板语法 |
| **操作与集成** | [`05-answer-contract-operations.md`](docs/guides/05-answer-contract-operations.md) · [`06-case-trace-data-contract.md`](docs/guides/06-case-trace-data-contract.md) · [`07-notification-channel-custom.md`](docs/guides/07-notification-channel-custom.md) · [`08-mcp-setup-and-subscription.md`](docs/guides/08-mcp-setup-and-subscription.md) | 答案契约判分操作手册 · Trace 数据展示契约 · 通知通道 SPI 定制 · MCP 接入与订阅实战指南 |
| **部署与演示** | [`09-container-release.md`](docs/guides/09-container-release.md) · [`10-standalone-deployment.md`](docs/guides/10-standalone-deployment.md) · [`11-demo-dataset.md`](docs/guides/11-demo-dataset.md) | 容器化蓝绿发布与单机 K8s · 单机 `systemd` 部署方案 · 演示数据集与内置 Mock 走查指南 |
