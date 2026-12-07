---
doc_id: DOCS-INDEX
title: 文档导航与编写规范
status: Accepted
version: 2.0.0
created: 2026-12-03
updated: 2026-12-07
scope: Documentation / Architecture / Guides / Reference
---

# 文档导航与编写规范

本文档是 `docs/` 的统一入口。全仓文档按 **「架构设计 (`architecture/`)」「实践与运维指南 (`guides/`)」「格式与契约参考 (`reference/`)」** 三类组织，**只保留当前生效的权威文档**，不保留历史审计过程日志、阶段性交付流水、过期设计稿或冗余静态设计图（`.png` / `.svg` / `.html`）。

---

## 1. 架构设计（`docs/architecture/`）

所有核心系统设计均以 `NNN-<kebab-case>.md` 编号归档，详见首篇基准规范 [`ARCH-001`](architecture/001-rbac-asset-governance-and-onboarding.md)。

| 编号 | 文档 | 状态 | 核心范围 |
| :--- | :--- | :--- | :--- |
| `ARCH-001` | [`001-rbac-asset-governance-and-onboarding.md`](architecture/001-rbac-asset-governance-and-onboarding.md) | Proposed | **核心基准**：三层 RBAC（`PLATFORM → DOMAIN → PROJECT`）、全平台 8 类资产协作边界与 7 大防护、数据可见性与漏洞治理、用户自助注册/项目引导/主管晋升、用户绑定与超管全局 MCP 令牌（审批单表模型与统一审批 API 以 `ARCH-009` 为准） |
| `ARCH-002` | [`002-multi-tenant-and-container-architecture.md`](architecture/002-multi-tenant-and-container-architecture.md) | Accepted | PostgreSQL 事务级 RLS、Trace 冷热物理分治、五类进程容器化与零停机蓝绿发布（权限、资产协作与 MCP 令牌以 `ARCH-001` 为准，统一审批表与 RLS 以 `ARCH-009` 为准） |
| `ARCH-003` | [`003-mcp-integration.md`](architecture/003-mcp-integration.md) | Accepted | MCP Streamable HTTP 协议接入与工具编排（令牌权限以 `ARCH-001` 第 7 节为准，移动端通知与审批闭环扩展见 `ARCH-007` 与 `ARCH-009`） |
| `ARCH-004` | [`004-data-retention-and-cleanup.md`](architecture/004-data-retention-and-cleanup.md) | Accepted | Trace（14 天）、执行记录与任务（30 天）及个人环境自动归档的保留期与异步清理架构 |
| `ARCH-005` | [`005-stack-modernization-caching-and-worker-resilience.md`](architecture/005-stack-modernization-caching-and-worker-resilience.md) | Proposed | 全栈底座升级（PG 18 + Valkey 9 + Python 3.14 + Nginx 1.30 + Vite 8/Tailwind v4）、Epoch O(1) 多租户读缓存、多 Worker 接管加固与轻量单机 K8s 快速上云基线（探针/摘流/JSON 日志/极简清单） |
| `ARCH-006` | [`006-auth-pipeline-and-telemetry-extensibility.md`](architecture/006-auth-pipeline-and-telemetry-extensibility.md) | Proposed | 多步仿真鉴权链（每执行全隔离、不复用 Token）、双向 Cookie 注入与可插拔外部运行底座（`TelemetryProvider` SPI / 声明式采集器）调用链异步回填架构 |
| `ARCH-007` | [`007-notification-subscriptions-and-agent-loop.md`](architecture/007-notification-subscriptions-and-agent-loop.md) | Proposed | 可插拔通知订阅矩阵（默认 WebSocket + `GENERIC_WEBHOOK` + 三层 SPI 扩展）、个人中心自主开关与勾选控制面、及移动端外部 Agent MCP 闭环补齐架构（审批事件目录与 `USER` 回执作用域对齐 `ARCH-009`） |
| `ARCH-008` | [`008-concurrency-governance-and-capacity.md`](architecture/008-concurrency-governance-and-capacity.md) | Proposed | 多层并发治理与容量规划：环境/外部底座独立并发上限、跨环境防队头阻塞抢占、Worker 容器 cgroup 自适配容量、高并发控制面减负（去重轮询/批量续租）、Trace 写盘与 DB 事务解耦及 LLM 裁判削峰 |
| `ARCH-009` | [`009-unified-approval-and-asset-governance.md`](architecture/009-unified-approval-and-asset-governance.md) | Proposed | **统一审批与共享态治理**：全平台唯一审批表 `approval_request`（移除 3 张旧审批表）、统一 8 状态与 11 类审批 Handler、唯一 `/api/v1/approvals` API、裁撤 `DataSource` 伪发布、模型/底座密钥防清空与环境转共享警示、`CATEGORY_APPROVAL` 通知闭环、`/approvals` 审批中心与 `manage_approvals` MCP 工具 |

---

## 2. 实践与运维指南（`docs/guides/`）

面向真实业务接入、日常质量评测操作与生产部署发布的可执行手册。

| 编号 | 文档 | 核心内容 |
| :--- | :--- | :--- |
| `GUIDE-001` | [`001-agent-integration.md`](guides/001-agent-integration.md) | 真实 Agent 报文对接：Basic / mTLS、多步前置鉴权链（`pre_hooks[]`）、双向 `CookieJar`/`cookies_template`、外部底座绑定、字段提取与联调步骤 |
| `GUIDE-002` | [`002-answer-contract-operations.md`](guides/002-answer-contract-operations.md) | 答案契约判分操作手册：四道闸门、输入形态、Must/May/MustNot 包络与实战示例 |
| `GUIDE-003` | [`003-container-release.md`](guides/003-container-release.md) | 容器化发布与运维指南：多阶段镜像构建、Compose 叠加编排、在线/离线交付、蓝绿升级与回滚、统一日志目录与定时清理 |
| `GUIDE-004` | [`004-standalone-deployment.md`](guides/004-standalone-deployment.md) | 无 Docker 环境单机 Linux 部署备选方案（systemd + Nginx + 备份恢复 + 统一日志落盘/清理） |
| `GUIDE-005` | [`005-demo-dataset.md`](guides/005-demo-dataset.md) | 三业务域 × 六项目演示数据集：账号矩阵、L2 三级资产、环境协议、流转与真实执行历史、Telemetry 四态 |
| `GUIDE-006` | [`006-telemetry-provider-custom-guide.md`](guides/006-telemetry-provider-custom-guide.md) | 外部运行底座 Trace 回填定制：`GENERIC_HTTP` 声明式字段字典、Python SPI 插件模板、安全红线与录制样本单测 |
| `GUIDE-007` | [`007-notification-channel-custom-guide.md`](guides/007-notification-channel-custom-guide.md) | 外部通知通道与订阅规则定制：`GENERIC_WEBHOOK` 配置字典、Python SPI 插件/事件/条件模板、WS + MCP 集成规范与安全红线 |
| `GUIDE-008` | [`008-mcp-setup-and-subscription-guide.md`](guides/008-mcp-setup-and-subscription-guide.md) | MCP 接入配置与通知订阅实战指南：PAT 签发与 scope 组合、OpenCode / `mcpServers` JSON 配置、`manage_notifications` 订阅矩阵操控、`WS /api/v1/ws/notifications` 接入与 `confirm_token` 两阶段确认 |

---

## 3. 格式与契约参考（`docs/reference/`）

面向研发与测试的精确字段、语法、规则与数据契约速查表。

| 编号 | 文档 | 核心内容 |
| :--- | :--- | :--- |
| `REF-001` | [`001-case-json-format.md`](reference/001-case-json-format.md) | 用例 JSON 导入导出格式规范（`schema_version = 1`）、字段清单与 dry-run 冲突策略 |
| `REF-002` | [`002-response-extraction.md`](reference/002-response-extraction.md) | 响应字段提取器配置规范：JSONPath、条件规则（if/elif/else）与 SSE 帧序命中 |
| `REF-003` | [`003-template-expression-syntax.md`](reference/003-template-expression-syntax.md) | 环境模板与 Prompt 的变量占位、Jinja2 表达式、内置过滤器与沙箱安全限制 |
| `REF-004` | [`004-case-trace-data-contract.md`](reference/004-case-trace-data-contract.md) | 单笔执行详情与对话轮次数据契约：展示项来源映射与缺数据降级口径 |

---

## 4. 文档编写与维护规范（全仓库统一基准）

后续所有新增与修订文档均须遵守以下规范（详见 [`ARCH-001` 附录](architecture/001-rbac-asset-governance-and-onboarding.md#附录本仓库架构设计文档编写规范后续文档参考基准)）：

1. **目录与统一命名**：全部子目录统一采用 `NNN-<kebab-case-topic>.md` 编号命名，且三位数字编号 `NNN` 必须与 YAML Frontmatter 中的 `doc_id` 一一对应：
   - 架构设计放入 `docs/architecture/NNN-<kebab-case>.md`（`doc_id: ARCH-NNN`）；
   - 操作与部署指南放入 `docs/guides/NNN-<kebab-case>.md`（`doc_id: GUIDE-NNN`）；
   - 语法与数据格式参考放入 `docs/reference/NNN-<kebab-case>.md`（`doc_id: REF-NNN`）；
   - 禁止在 `docs/` 根目录堆放散落的大写 `.md` 文件，禁止在仓库内维护一次性 HTML 原型与 `.png`/`.svg` 导出设计图。
2. **标准 YAML Frontmatter**：每篇文档顶部必填 `doc_id`、`title`、`status`（`Draft` / `Proposed` / `Accepted` / `Deprecated`）、`version`、`created`、`updated`、`scope`；替代旧设计时显式声明 `supersedes`。
3. **图表与安全要求**：统一使用 Mermaid 源码绘图；任何涉及认证、授权、密钥、PII、跨租户数据流的设计文档必须单列安全风险矩阵并列出可自动化验证的验收标准。
4. **失效即清理**：设计被新架构替代或仅属一次性过程评审/验收流水时，及时清理并在本索引同步移除，确保 `docs/` 中每一篇都是当前生效的真相源。
