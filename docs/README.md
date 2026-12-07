---
doc_id: DOCS-INDEX
title: 特性功能文档中心
status: Accepted
version: 3.0.0
updated: 2026-12-07
scope: Documentation / Living Feature Specs
---

# 特性功能文档中心

本目录按 **核心业务与系统特性域** 收口为 **8 篇高内聚聚合文档**，作为全平台唯一生效的文档真相源。历史按迭代编号的 RFC 提案、分期改造计划、旧版本升级草案及跨文档重复章节均已合并清理。

| 编号 | 特性聚合文档 | 核心覆盖范围 |
| :-: | :--- | :--- |
| **01** | [`01-rbac-multi-tenant-and-security.md`](01-rbac-multi-tenant-and-security.md) | 组织模型与 39 表五层隔离、70 项权限 × 11 内置角色三层 RBAC、PostgreSQL `FORCE RLS` 与 5-GUC 防线、自助注册与 `/onboarding`、三类用户绑定令牌（`PROJECT`/`USER`/`GLOBAL`）、字段级密钥与审计安全红线 |
| **02** | [`02-unified-approval-and-asset-governance.md`](02-unified-approval-and-asset-governance.md) | 全平台 8 类资产协作矩阵（裁撤 `DataSource` 伪发布）、全平台唯一审批表 `approval_request`（11 类审批 × 8 状态机 × 幂等锁 × RLS）、四大 Handler 闭环、`/api/v1/approvals` 唯一 API、`/approvals` 审批中心与 `manage_approvals` MCP |
| **03** | [`03-agent-integration-and-telemetry.md`](03-agent-integration-and-telemetry.md) | 被测环境协议（HTTP/SSE、Basic/mTLS、会话模式）、多步前置鉴权链（`pre_hooks[]`）与执行隔离 `CookieJar`、Jinja2 沙箱模板语法、JSONPath 与条件规则响应提取器、外部运行底座 `TelemetryProvider`（`GENERIC_HTTP` + Python SPI + 两阶段 Trace 回填） |
| **04** | [`04-case-grading-and-trace-contract.md`](04-case-grading-and-trace-contract.md) | 用例 JSON 导入导出规范（`schema_version = 1` 与 dry-run 冲突策略）、双轨判分机制（4 维评分 vs 答案契约四道闸门与行为白名单）、单笔执行详情与多轮 Trace 数据展示契约 |
| **05** | [`05-execution-engine-concurrency-and-retention.md`](05-execution-engine-concurrency-and-retention.md) | 四维并发治理与防队头阻塞抢占、Worker 容器 cgroup 自适配容量、控制面减负与 Trace 写盘解耦、多 Worker 故障接管清场与代际围栏、Valkey Epoch O(1) 多租户读缓存、Trace 冷热 Zstd 分治与 14/30 天异步清理 |
| **06** | [`06-notifications-and-mcp-integration.md`](06-notifications-and-mcp-integration.md) | 统一通知订阅中心（5 表 User RLS、24 规范事件与 `USER` 回执严格隔离、WS 推送、`GENERIC_WEBHOOK` + Python SPI 定制）、MCP Streamable HTTP 集成（全量 42 Tools / 11 Resources / 6 Prompts、两阶段 `confirm_token`、客户端接入配置） |
| **07** | [`07-deployment-and-operations.md`](07-deployment-and-operations.md) | 生产技术栈基线（PG 18 / Valkey 9 / Python 3.14 / Nginx 1.30 / Vite 8）、五类进程容器化编排、`release.sh` 零停机蓝绿发布与回滚、单机 K8s Kustomize 清单、无 Docker `systemd + Nginx` 备选方案、统一日志目录与容量参数速查 |
| **08** | [`08-demo-dataset-and-mock.md`](08-demo-dataset-and-mock.md) | 三业务域 × 六项目演示数据集、三层 RBAC 演示账号与统一审批样例、3 套内置 Mock、10 步端到端走查路线与一键重置验证命令 |

---

## 文档维护红线

1. **特性聚合优先**：新增或迭代能力时，直接原地更新对应的特性聚合文档，禁止按迭代/RFC 顺号散落临时设计稿、改造前后对比或分期排期流水。
2. **单一真相源**：每项配置、表结构、事件目录、工具清单只在其所属特性文档维护一次，跨特性用相对链接引用，不重复粘贴整段代码或字段表。
3. **代码即基准**：文档中的表数量、权限数、事件数、MCP 工具数与配置默认值必须与主干代码严格一致，图表统一使用 Mermaid。
