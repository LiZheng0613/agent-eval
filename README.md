<div align="center">

# 企业级 AI Agent 自动化评测与质量治理平台

**面向多项目对话式 AI Agent 的自动化批量评测、混合判分、资产协同与质量治理平台**

<p>
  <img alt="Python 3.14" src="https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-Async-009688?logo=fastapi&logoColor=white">
  <img alt="Vue 3.5" src="https://img.shields.io/badge/Vue-3.5%20%2B%20TS%205.9-4FC08D?logo=vuedotjs&logoColor=white">
  <img alt="PostgreSQL 18" src="https://img.shields.io/badge/PostgreSQL-18%20FORCE%20RLS-4169E1?logo=postgresql&logoColor=white">
  <img alt="Valkey 9" src="https://img.shields.io/badge/Valkey-9-DC382D?logo=redis&logoColor=white">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-42%20Tools%20%7C%2012%20Resources%20%7C%206%20Prompts-6366F1">
</p>

[核心能力](#核心能力) · [系统架构](#系统架构) · [快速开始](#快速开始) · [生产部署](#生产部署) · [技术栈与目录](#技术栈与目录结构) · [文档中心](#文档中心)

</div>

---

## 项目简介

本平台专为**高精度、强口径、多轮复杂交互的企业级对话式 AI Agent**（如问账、问计、问因、专业业务问答与数据查数助手等）打造，提供从协议接入、用例资产治理、批量评测执行、混合判分取证到可观测与发布门禁的全生命周期质量保障能力：

- **可量化、防幻觉判分**：结合规则硬校验、答案契约四道闸门、白盒取数取证与多裁判投票，解决人工抽检成本高、单一 LLM 打分不可靠的问题。
- **多项目、多团队原生隔离**：一套平台支撑多条业务线 Agent 独立入驻，提供 `平台 → 项目 → 团队（DEV / QA）` 三层 RBAC、PostgreSQL `FORCE RLS` 硬隔离与统一审批治理。
- **开箱即用，支持离线体验**：默认出厂初始化为干净环境；同时内置 OpenAI 兼容 Mock LLM、Mock 被测 Agent 与 Mock 取数执行器，通过 Demo 叠加层即可在无外部密钥的情况下跑通完整评测链路。

---

## 核心能力

### 1. 混合判分与白盒取证
- **双轨判分机制**：同时支持传统 4 维评分（准确性 / 完整性 / 一致性 / 合规性 + 规则硬校验）与 **答案契约四道闸门（`ANSWER_CONTRACT`：安全 → 行为 → 事实包络 → 扩展）**。
- **防张冠李戴与侥幸诊断**：支持「名称-数值」实体绑定校验；可联动只读数据源执行 `GoldQuery` 交叉取证，精准识别「答对结果但取数逻辑错误」的 `lucky_pass`。
- **多裁判协同与判分器自检**：支持多 LLM 裁判并行（`AVG` 均分 / `VETO` 一票否决），内置判分器变异自检以反向评估判分器检出率与误杀率。

### 2. 用例资产自定义工作台与多轮调试
- **极简高自由度自定义工作台**：日常运行态极简，通过视图设置抽屉自由配置表格 / 卡片墙 / 列表分栏三态布局、搜索筛选条件、列顺序、自定义字段（`custom_fields`）、左侧维度/标签导航与个人/团队保存视图，支持无损草稿预览；列表直接集成按环境口径隔离的执行态读模型。
- **多形态用例与动态对抗模拟**：支持单轮问答、静态多轮脚本与 **LLM 动态多轮模拟**（按目标与人设逐轮释放信息，内置轮次上限 / 复读检测 / 主动放弃三重熔断）。
- **AI 辅助起草与零污染沙盒**：支持 AI 一键起草多轮对话、事实包络与规则（无依据数值不编造，归入待补充）；支持 `SANDBOX` 独立沙盒试跑（不污染大盘统计与评审状态）、失败后同会话追问 Agent 自检根因、Excel 批量导入导出与版本 Diff/回滚。

### 3. 零侵入 Agent 协议对接与外部底座 Trace 回填
- **全形态 HTTP(S) 接入**：无需修改被测 Agent 代码，原生支持 JSON 非流式与 SSE 流式（实时统计首字时延 TTFT）、Basic Auth、mTLS 双向证书，以及 **多步前置鉴权链（`pre_hooks[]`）与执行隔离 `CookieJar`**。
- **沙箱模板与条件提取**：请求头/体/Cookie 支持 Jinja2 沙箱表达式与内置编码过滤器；响应提取支持 JSONPath、`if / elif / else` 条件规则、`parse_json`、SSE 帧序与片段聚合提取。
- **外部运行底座 Trace 回填（`TelemetryProvider`）**：通过声明式 `GENERIC_HTTP` 或 Python SPI 插件，在主执行后同步/异步回填外部 Agent 平台的检索、工具调用与节点轨迹，与主 Trace 同屏展示。

### 4. 多租户隔离、三层 RBAC 与统一审批治理
- **内核级多租户隔离**：运行态强制使用低权限数据库账号（`NOBYPASSRLS`）+ PostgreSQL 事务级 `FORCE RLS`，配合分级 Fernet 密钥加密与全链路日志脱敏。
- **三层 RBAC 与自助入驻**：覆盖 `平台 → 项目 → 团队` 三层组织（70 项作用域隔离权限 × 11 个内置角色 + 自定义角色），提供自助注册、邀请码与入驻引导中心（`/onboarding`）。
- **8 类资产治理与统一审批中心（`/approvals`）**：模型、Prompt、口径、取数能力、观测底座等按 `个人 < 团队 < 项目 < 平台` 四级归属就近生效；资产向上共享、环境团队共享、用例双向流转（`DEV ↔ QA` 门禁与 `QA_GOLDEN` 黄金盲测隔离）及入驻申请统一走异人审批与防漂移校验。

### 5. 高并发执行引擎、可观测与通知订阅中心
- **独立算力池与故障自愈**：无需引入 Kafka/Celery，基于 PostgreSQL + Valkey 实现 `worker-qa` / `worker-dev` 算力隔离、跨项目公平抢占、项目/环境/任务多维并发治理、异常退避重试、断点续做与孤儿任务自愈。
- **全链路观测与冷热存储**：提供趋势大盘、环境对比、Run 对比、失败分析进度与人工定责；Trace 重字段经 Zstd 压缩冷热分治落盘，支持周期定时清理。
- **可插拔通知订阅中心**：统一覆盖审批、任务、质量波动、观测异常与平台运维事件，支持个人站内信、WebSocket 实时推送、`GENERIC_WEBHOOK` 与 Python 通道 SPI 插件，并提供免打扰时段与个人订阅矩阵。

### 6. 原生 MCP 编排（AI Native）
- **Streamable HTTP 端点（`POST /mcp`）**：内置 **42 Tools / 12 Resources / 6 Prompts**，支持 OpenCode、Claude 等 AI Agent 直接驱动用例起草、回归执行、Trace 根因定位、审批流转与质量报告生成。
- **安全治理对齐**：进程内复用完整 REST / 三层 RBAC / PG RLS 鉴权与审计链路；支持 `PROJECT` / `USER` / `GLOBAL` 三类用户绑定安全令牌。连接可锁定单个项目（Agent 无法切换到其他项目），工具返回值回显生效项目，删除、批量导入、真实执行、跨项目发布、关闭密钥脱敏等高危操作强制两阶段 `confirm_token` 确认，每次工具调用均落审计。

---

## 系统架构

系统采用无额外重型中间件的精简企业架构（仅依赖 **PostgreSQL 18 + Valkey 9**），后端同一镜像拆分为五类无状态进程，支持 `< 20s` API 蓝绿无感切换与 Worker 软排空（保障长耗时多轮用例不中断）。

```mermaid
flowchart TB
    subgraph Entry["接入与编排层"]
        SPA["Vue 3.5 + TS 多租户 SPA"]
        MCPClient["AI Coding Agent / CI\nMCP Streamable HTTP"]
    end

    subgraph Edge["边缘网关"]
        NGX["Nginx 1.30 反向代理\nSPA · WebSocket · MCP · 蓝绿切换"]
    end

    subgraph Runtime["后端无状态进程（同镜像多角色）"]
        API["api\nREST · WebSocket · 进程内 MCP"]
        WQA["worker-qa\nQA 回归算力池 · 软排空"]
        WDEV["worker-dev\nDEV 调测算力池 · 软排空"]
        CRON["cron\n定时计划 · 孤儿回收 · 回填与清理"]
    end

    subgraph Data["数据与控制面"]
        PG[("PostgreSQL 18\n低权限账号 + 事务级 FORCE RLS")]
        VK[("Valkey 9\n并发槽位 · 租约 · EventBus · 读缓存")]
        FS[("Zstd 冷热存储\nTrace 原子落盘与流式导出")]
    end

    SPA & MCPClient --> NGX --> API
    API & WQA & WDEV & CRON --> PG
    API & WQA & WDEV & CRON --> VK
    API & WQA & WDEV & CRON --> FS
```

### 核心工作流

```mermaid
flowchart LR
    A["零侵入环境对接\nHTTP/SSE · 鉴权链 · 模板提取"] --> B["用例资产与调试\n自定义工作台 · AI 起草 · 沙盒试跑"]
    B --> C["协同与审批门禁\nDEV ↔ QA 流转 · 资产分级共享"]
    C --> D["高并发批量评测\nQA/DEV 算力池 · 混合判分 · 取证"]
    D --> E["观测、通知与定责\n大盘/对比 · Trace 回填 · Webhook/WS"]
    E -->|沉淀候选坏例 / 修订口径| B
    MCP["MCP Agent 编排\n42 Tools / 12 Resources / 6 Prompts"] -.安全令牌.-> D
    MCP -.自动诊断 & 报告.-> E
```

---

## 快速开始

### 方式一：Docker Compose 一键启动（内置演示集与 Mock）

```bash
# 1. 生成容器环境配置（本地体验请按需修改密码、SECRET_KEY 与 CORS_ORIGINS=http://127.0.0.1:8080）
cp deploy/.env.docker.example .env.docker

# 2. 启动全栈服务 + 离线演示数据集与 3 套内置 Mock
docker compose --env-file .env.docker -f docker-compose.yml -f deploy/compose/docker-compose.demo.yml up -d --build
```

启动后访问 `http://127.0.0.1:8080`，默认演示管理员账号 `admin` / `admin123`。

- **Demo 叠加层**会初始化 **3 个项目 × 6 个团队（问账 / 问计 / 问因 × DEV / QA）**，涵盖多形态用例、协议环境、分级共享资产、统一审批样例与内置 Mock 服务。完整账号矩阵与走查路线见 [`11 · 演示数据集与内置 Mock 走查指南`](docs/guides/11-demo-dataset.md)。
- **干净出厂初始化**（不启用 `docker-compose.demo.yml` 或不传 `--demo`）：仅初始化权限目录、11 个内置角色、4 套内置 Prompt（固定 V1）与引导管理员，不预制任何业务项目、团队或演示数据。

> **安全提示**：Demo 模式包含固定口令演示账号与无鉴权 Mock 服务，仅限本机或内网隔离环境体验，**切勿直接暴露至公网作为生产环境使用**。

### 方式二：本机源码开发启动

> 前置依赖：Python 3.14+、Node.js 26+、PostgreSQL 18+、Valkey 9+（或兼容 Redis）

```bash
# 1. 初始化后端环境与数据库（去掉 --demo 即干净出厂库）
cd backend
python -m venv .venv && source .venv/bin/activate   # Windows: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
cp .env.example .env
python -m agent_eval.db.init_db --demo --reset --force-reset

# 2. 启动后端 API（8000，本地默认启用内联 Worker）与 3 套内置离线 Mock（8001 / 8002 / 8003）
python -m uvicorn agent_eval.main:app --host 127.0.0.1 --port 8000
python -m uvicorn mock_servers.llm_api:app --host 127.0.0.1 --port 8001
python -m uvicorn mock_servers.target_api:app --host 127.0.0.1 --port 8002
python -m uvicorn mock_servers.capability_api:app --host 127.0.0.1 --port 8003

# 3. 另开终端启动前端（访问 http://127.0.0.1:5173）
cd ../frontend && npm install && npm run dev
```

Windows 本地免 Docker 一键启停完整演示栈（API + Worker + Cron + Mock + 前端预览）可使用：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/scripts/local-demo.ps1 start
```

<details>
<summary>可选：生成历史大盘数据与运行自动化检查</summary>

```bash
# 生成真实引擎回放的历史任务、趋势与 Telemetry 四态数据
cd backend
python scripts/seed_demo_history.py
python scripts/seed_environment_runs.py --project-code ask-bill-qa --env-code BILL-QA-SSE
python scripts/seed_environment_runs.py --project-code ask-plan-qa --env-code PLAN-QA-SSE

# 后端测试、Lint、MCP 自检与冒烟
python -m pytest -q
python -m ruff check agent_eval scripts tests
python scripts/mcp_selftest.py
python scripts/api_smoke.py

# 前端类型检查、单测与构建
cd ../frontend && npm run typecheck && npm run test:unit && npm run build
```

</details>

---

## 生产部署

- **容器化蓝绿发布与单机 K8s（推荐）**：提供非 root 多阶段镜像、生产只读加固编排（`deploy/compose/docker-compose.prod.yml`）、外部托管 PG/Redis 叠加层（`docker-compose.external-db.yml`）、离线镜像打包脚本（`deploy/scripts/build.sh`）、零停机蓝绿发布与回滚脚本（`deploy/scripts/release.sh`）及单机 Kustomize 清单（`deploy/k8s/base/`），详见 [`09 · 容器化发布方案与运维指南`](docs/guides/09-container-release.md)。
- **单机无 Docker 部署**：提供 Linux `systemd` + Nginx 部署方案与数据库备份迁移流程，详见 [`10 · 单机部署指南`](docs/guides/10-standalone-deployment.md)。
- **架构拓扑与容量参数基线**：并发治理、连接池预算、Worker cgroup 自适配容量与保留清理参数详见 [`05 · 执行引擎、并发治理与数据保留`](docs/architecture/05-execution-engine-concurrency-and-retention.md) 及 [`07 · 部署架构与运维基线`](docs/architecture/07-deployment-and-operations.md)。

---

## 技术栈与目录结构

| 层级 | 技术选型 |
| :--- | :--- |
| **后端与引擎** | Python 3.14 · FastAPI · SQLAlchemy 2.0 Async · Alembic · FastMCP 1.x · Jinja2 Sandbox · Zstd |
| **前端界面** | Vue 3.5 (`<script setup>`) · TypeScript 5.9 · Vite 8 · Tailwind CSS v4 · Pinia · ECharts 6 |
| **数据与网关** | PostgreSQL 18（`FORCE RLS`）· Valkey 9 · Nginx 1.30 |

```text
agent-eval/
├── backend/       # FastAPI 服务、Worker/Cron 进程、执行与混合判分引擎、PG RLS、MCP 服务端与内置 Mock
├── frontend/      # Vue 3 + TS 多租户 SPA（用例工作台、调试台、Trace 诊断、审批中心、大盘与权限管理）
├── deploy/        # 生产/外部库/演示 Compose 叠加层、单机 K8s Kustomize 清单、Nginx 模板与发布脚本
└── docs/          # 文档中心（architecture/ 系统与架构设计 + guides/ 接入、操作与部署指南）
```

---

## 文档中心

完整分类与维护规范见 [`docs/README.md`](docs/README.md)：

| 分类 | 文档 | 核心内容 |
| :--- | :--- | :--- |
| **系统与架构** | [`01-rbac-multi-tenant-and-security.md`](docs/architecture/01-rbac-multi-tenant-and-security.md) | 组织模型与分层隔离、三层 RBAC（70 权限 × 11 内置角色）、PostgreSQL `FORCE RLS`、自助入驻与用户绑定令牌 |
| **系统与架构** | [`02-unified-approval-and-asset-governance.md`](docs/architecture/02-unified-approval-and-asset-governance.md) | 8 类资产协作边界、统一审批中心（`approval_request` 11 类审批 × 8 状态机）与跨团队用例流转治理 |
| **系统与架构** | [`03-agent-integration-and-telemetry.md`](docs/architecture/03-agent-integration-and-telemetry.md) | 被测环境协议、多步前置鉴权链（`pre_hooks[]`）与 `CookieJar`、Jinja2 模板、提取器与外部 `TelemetryProvider` 回填架构 |
| **系统与架构** | [`04-case-grading-and-trace-contract.md`](docs/architecture/04-case-grading-and-trace-contract.md) | 用例 Excel 导入导出、双轨判分（4 维评分 vs 答案契约四道闸门）、单笔执行详情与多轮 Trace 架构 |
| **系统与架构** | [`05-execution-engine-concurrency-and-retention.md`](docs/architecture/05-execution-engine-concurrency-and-retention.md) | 四维并发治理与抢占、Worker cgroup 自适配容量、故障接管、Valkey 读缓存与数据保留清理 |
| **系统与架构** | [`06-notifications-and-mcp-integration.md`](docs/architecture/06-notifications-and-mcp-integration.md) | 通知订阅中心（25 规范事件、User RLS、WS、`GENERIC_WEBHOOK` 与 SPI）与 MCP Streamable HTTP（42 Tools / 12 Resources / 6 Prompts） |
| **系统与架构** | [`07-deployment-and-operations.md`](docs/architecture/07-deployment-and-operations.md) | 生产技术栈基线、五类进程容器拓扑、蓝绿发布、单机 K8s、日志与运维基线 |
| **系统与架构** | [`08-case-asset-workbench.md`](docs/architecture/08-case-asset-workbench.md) | 用例资产自定义工作台（三态布局与无损草稿预览、按环境执行态读模型、自定义字段与保存视图） |
| **系统与架构** | [`09-multi-turn-evaluation-and-audit.md`](docs/architecture/09-multi-turn-evaluation-and-audit.md) | 只读客服多轮评测与两阶段解耦审计架构（轮级检查点、二元维度断言、冷盘异步 `nodes[]` 审计、`pass@k / pass^k` 与防偏科治理） |
| **对接与语法** | [`01-agent-integration.md`](docs/guides/01-agent-integration.md) · [`02-telemetry-provider-custom.md`](docs/guides/02-telemetry-provider-custom.md) · [`03-response-extraction.md`](docs/guides/03-response-extraction.md) · [`04-template-expression-syntax.md`](docs/guides/04-template-expression-syntax.md) | Agent 真实报文对接 · Telemetry SPI 定制 · 条件响应提取器语法 · Jinja2 沙箱模板语法 |
| **操作与集成** | [`05-answer-contract-operations.md`](docs/guides/05-answer-contract-operations.md) · [`06-case-trace-data-contract.md`](docs/guides/06-case-trace-data-contract.md) · [`07-notification-channel-custom.md`](docs/guides/07-notification-channel-custom.md) · [`08-mcp-setup-and-subscription.md`](docs/guides/08-mcp-setup-and-subscription.md) · [`12-multi-turn-evaluation-guide.md`](docs/guides/12-multi-turn-evaluation-guide.md) | 答案契约判分操作手册 · Trace 数据契约 · 通知通道 SPI 定制 · MCP 接入与通知订阅实战 · 客服多轮评测与联调操作指南 |
| **部署与演示** | [`09-container-release.md`](docs/guides/09-container-release.md) · [`10-standalone-deployment.md`](docs/guides/10-standalone-deployment.md) · [`11-demo-dataset.md`](docs/guides/11-demo-dataset.md) | 容器化蓝绿发布与单机 K8s · 单机 `systemd` 部署方案 · 演示数据集与内置 Mock 走查指南 |
