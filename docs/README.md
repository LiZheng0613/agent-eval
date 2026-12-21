---
doc_id: DOCS-INDEX
title: 文档导航与分类规范
status: Accepted
version: 3.2.0
updated: 2026-12-21
scope: Documentation / Architecture / Guides
---

# 文档导航与分类规范

全仓文档严格分为两类，均保持与当前主干实现一致：

1. **系统特性与架构设计（`docs/architecture/`）**：面向系统理解与架构治理，阐述当前生效的权限隔离、资产治理与统一审批、对接底座、判分/Trace 契约、并发引擎、通知/MCP 与部署基线；不再按迭代顺号保留过期 RFC 或阶段性排期文档。
2. **操作指导与接入参考（`docs/guides/`）**：面向联调、对接、日常评测操作、插件二次开发、精确语法/数据契约查表与部署运维的实操指南。

---

## 一、系统特性与架构设计（`docs/architecture/`）

| 编号 | 文档 | 核心覆盖范围 |
| :-: | :--- | :--- |
| **01** | [`01-rbac-multi-tenant-and-security.md`](architecture/01-rbac-multi-tenant-and-security.md) | 组织模型与 39 表五层隔离、70 项权限 × 11 内置角色三层 RBAC、PostgreSQL `FORCE RLS` 与 5-GUC 防线、自助注册与 `/onboarding`、三类用户绑定令牌、字段级密钥与审计安全 |
| **02** | [`02-unified-approval-and-asset-governance.md`](architecture/02-unified-approval-and-asset-governance.md) | 全平台 8 类资产协作矩阵（裁撤 `DataSource` 伪发布）、全平台唯一审批表 `approval_request`（11 类审批 × 8 状态机 × 幂等锁 × RLS）、四大 Handler 闭环、`/api/v1/approvals` 唯一 API、`/approvals` 审批中心与 `manage_approvals` MCP |
| **03** | [`03-agent-integration-and-telemetry.md`](architecture/03-agent-integration-and-telemetry.md) | 被测环境协议（HTTP/SSE、Basic/mTLS、会话模式与多轮联调预览）、多步前置鉴权链（`pre_hooks[]`）与执行隔离 `CookieJar`、Jinja2 沙箱模板、条件规则响应提取器、外部运行底座 `TelemetryProvider` 两阶段 Trace 回填与冷盘后置审计钩子 |
| **04** | [`04-case-grading-and-trace-contract.md`](architecture/04-case-grading-and-trace-contract.md) | 用例 Excel 导入导出规范（含多轮治理 4 列与 dry-run 冲突策略）、双轨判分机制（4 维评分 vs 答案契约四道闸门与行为白名单）、单笔执行详情与静态多轮逐轮/检查点 Trace 架构 |
| **05** | [`05-execution-engine-concurrency-and-retention.md`](architecture/05-execution-engine-concurrency-and-retention.md) | 四维并发治理与防队头阻塞抢占、Worker 容器 cgroup 自适配容量、控制面减负与故障接管、Valkey Epoch 多租户读缓存、Trace 冷热 Zstd 分治与 14/30 天保留清理 |
| **06** | [`06-notifications-and-mcp-integration.md`](architecture/06-notifications-and-mcp-integration.md) | 统一通知订阅中心（5 表 User RLS、25 规范事件与 `USER` 回执严格隔离、WS 推送、`GENERIC_WEBHOOK` 与 SPI）、MCP Streamable HTTP（42 Tools / 12 Resources / 6 Prompts、两阶段 `confirm_token`） |
| **07** | [`07-deployment-and-operations.md`](architecture/07-deployment-and-operations.md) | 生产技术栈基线（PG 18 / Valkey 9 / Python 3.14 / Nginx 1.30 / Vite 8）、五类进程容器拓扑、蓝绿发布与单机 K8s 基线、统一日志与核心参数速查 |
| **08** | [`08-case-asset-workbench.md`](architecture/08-case-asset-workbench.md) | 用例资产极简高自由度自定义工作台（v2 视图状态机与预览闭环、可定制搜索栏与列注册表、`case_execution_stat` 按环境执行态读模型、`case_field_definition` + `custom_fields`、`case_saved_view` + `FORCE RLS`） |
| **09** | [`09-multi-turn-evaluation-and-audit.md`](architecture/09-multi-turn-evaluation-and-audit.md) | 只读客服多轮对话评测与两阶段解耦审计架构（4 大能力域 / 双轨套件 / 4 对防偏科设防、在线轮级检查点与全轮红线、`JUDGE_CS_MULTI_TURN` 二元维度断言、冷盘异步 `nodes[]` 轨迹审计且不覆写主判分、`pass@k / pass^k` 与成对平衡矩阵、全链路多轮联调与 AI 粘贴对话提炼） |

---

## 二、操作指导与接入参考（`docs/guides/`）

### 2.1 对接、语法与 Trace 数据契约指导

| 编号 | 文档 | 核心内容 |
| :-: | :--- | :--- |
| **01** | [`01-agent-integration.md`](guides/01-agent-integration.md) | **Agent 真实报文对接配置指南**：Basic / mTLS、多步前置鉴权链（`pre_hooks[]`）、双向 `CookieJar`、用例变量、同项目 DEV 调试代理、底座绑定与排障验证 |
| **02** | [`02-telemetry-provider-custom.md`](guides/02-telemetry-provider-custom.md) | **外部运行底座 Trace 回填定制开发指南**：`GENERIC_HTTP` 声明式配置字典、Python SPI 插件模板、`TelemetryProviderContractTest` 离线单测与状态排查 |
| **03** | [`03-response-extraction.md`](guides/03-response-extraction.md) | **响应提取器配置指南**：JSONPath 与条件规则（`rules` / `occurrence` / `take` / `take_join` / `take_parent`）、SSE 帧提取与 Trace 命中排查 |
| **04** | [`04-template-expression-syntax.md`](guides/04-template-expression-syntax.md) | **模板变量与 Jinja2 表达式语法指南**：运行时保留变量（含 `idempotency_key`）、内置与扩展过滤器、缺失变量严格语义、`templating` 包扩展方式 |

### 2.2 评测判分、Trace 契约与通知 / MCP 实战

| 编号 | 文档 | 核心内容 |
| :-: | :--- | :--- |
| **05** | [`05-answer-contract-operations.md`](guides/05-answer-contract-operations.md) | **答案契约判分操作手册**：4 维 vs 契约选型、四道闸门、输入形态、Must/May/MustNot 包络、响应契约实战案例、界面字段与 FAQ |
| **06** | [`06-case-trace-data-contract.md`](guides/06-case-trace-data-contract.md) | **用例执行详情与对话轮次 Trace 数据契约**：页头 / 对照 / 判分页 / 抽屉 5 段精确后端来源、pass 阈值回落链、多轮检查点与冷盘审计字段契约及现行边界 |
| **07** | [`07-notification-channel-custom.md`](guides/07-notification-channel-custom.md) | **外部通知通道与订阅规则定制指南**：`GENERIC_WEBHOOK` 字段字典、Python 通道 SPI 模板、自定义事件与条件注册、安全红线与单测模板 |
| **08** | [`08-mcp-setup-and-subscription.md`](guides/08-mcp-setup-and-subscription.md) | **MCP 接入配置与通知订阅实战指南**：三类令牌签发与 `scopes` 组合、OpenCode/`mcpServers` 配置、`manage_notifications` 矩阵操控、`WS` 接入、`confirm_token` 与排查 |
| **12** | [`12-multi-turn-evaluation-guide.md`](guides/12-multi-turn-evaluation-guide.md) | **客服多轮对话评测与联调操作指南**：6 套内置客服模板、多轮治理与可视化检查点配置、粘贴任意格式聊天记录提炼用例、全链路多轮试聊固化、`pass@k / pass^k` 与防偏科平衡分析解读 |

### 2.3 部署发布与演示走查

| 编号 | 文档 | 核心内容 |
| :-: | :--- | :--- |
| **09** | [`09-container-release.md`](guides/09-container-release.md) | **容器化发布方案与运维指南**：Compose 叠加编排、镜像构建与离线导出、`release.sh` 零停机蓝绿发布/回滚、统一日志与单机 K8s 清单 |
| **10** | [`10-standalone-deployment.md`](guides/10-standalone-deployment.md) | **单机部署指南（`systemd` + Nginx）**：无 Docker Linux 部署步骤、MySQL 数据迁移说明、备份恢复与巡检 |
| **11** | [`11-demo-dataset.md`](guides/11-demo-dataset.md) | **演示数据集与内置 Mock 走查指南**：三项目六团队全景数据、三层 RBAC 演示账号、L2 资产与审批样例、内置 3 套 Mock 及 10 步走查路线 |

---

## 文档维护红线

1. **严格二分**：设计原理、表结构与权限/安全边界归入 `docs/architecture/`（原地更新，不堆迭代 RFC）；接口对接、参数配置、语法参考、插件模板、操作与部署步骤归入 `docs/guides/`。
2. **代码即基准**：所有表数量、权限数、事件数、MCP 工具数、环境变量默认值与导入格式必须与主干代码严格一致；图表统一使用 Mermaid。
