# 文档导航与代码基线

> 最后更新：2026-12-03
> 代码分支：`master`
> 代码提交：`8252c95`
> Alembic head：`d8e4a1f2c9b0`
> 数据表：31 张（29 个 ORM 模型 + 2 张关联表）
> 应用镜像版本：由 `APP_VERSION` 注入，`deploy/.env.docker.example` 示例值为 `v1.2.0`

本文档是 `docs/` 的入口。内容按「设计文档」「使用帮助」「部署运维」三类维护，不再保留历史阶段报告、单次 Agent 验收记录或实现过程日志。

---

## 1. 当前实现基线

| 项 | 当前实现 |
| :--- | :--- |
| 后端 | Python 3.11+ / FastAPI / SQLAlchemy 2.0 Async / Alembic / PostgreSQL 16 / Redis 7 |
| 前端 | Vue 3.5 / TypeScript / Vite / Pinia / vue-router |
| 多租户 | `AgentDomain → Project(DEV/QA)` 两级空间；PostgreSQL RLS + ORM 双保险 |
| 权限 | 平台级 3 个角色 + 项目级 4 个角色；60 个权限码 |
| 数据分层 | L1 平台目录 / L2 六张共享资产表 / L3 项目强隔离 / 域级流转表 |
| 执行 | API + QA/DEV Worker + Cron + DB Init 四角色；用例级抢占、软排空、蓝绿发布 |
| Trace | 重字段 Zstd 落盘，PG 保留热数据；按域/阶段/项目/月份物理分治 |
| MCP | Streamable HTTP `/mcp`；35 Tools / 9 Resources / 5 Prompts；生产强制项目 PAT |
| 测试 | `backend` 下 pytest 收集 728 项 |

关键入口：

```text
backend/billing_qa/db/init_db.py          # 建库 + Alembic 升级 + 种子
backend/billing_qa/core/permissions.py    # 权限目录与内置角色
backend/billing_qa/core/asset_scope.py    # L2 就近解析
backend/billing_qa/db/rls.py              # PostgreSQL RLS
backend/billing_qa/mcp/server.py          # MCP 挂载与 PAT 校验
deploy/scripts/release.sh                 # 蓝绿发布 / 升级 / 回滚
```

---

## 2. 设计文档

| 文档 | 内容 |
| :--- | :--- |
| [`MULTI_TENANT_AND_CONTAINER_DESIGN.md`](MULTI_TENANT_AND_CONTAINER_DESIGN.md) | 多租户、数据隔离、两级 RBAC、L2 共享资产、双向流转、Trace 分治、容器化与零停机发布 |
| [`DATA_RETENTION_AND_CLEANUP_DESIGN.md`](DATA_RETENTION_AND_CLEANUP_DESIGN.md) | Trace / 执行记录 / 批量任务的保留期、清理与降级口径 |
| [`MCP_DESIGN.md`](MCP_DESIGN.md) | MCP 工具/资源/Prompt 划分、项目 PAT、鉴权与部署边界 |
| [`EXECUTION_EXPECTED_ANSWER_DESIGN.md`](EXECUTION_EXPECTED_ANSWER_DESIGN.md) | 用例执行详情「对照模式」的期望答案展示设计 |
| [`design/case-trace/data-contract.md`](design/case-trace/data-contract.md) | 用例执行详情对话轮次、判分、抽屉与证据的数据契约 |
| [`design/task-progress/final-design.md`](design/task-progress/final-design.md) | 批量任务进度条最终动效设计 |
| [`user-management/DESIGN.md`](user-management/DESIGN.md) | 用户与权限系统关键设计（平台管理员视角） |
| [`user-management/DIAGRAMS.md`](user-management/DIAGRAMS.md) | 用户与权限架构、数据模型、登录与授权流程图 |
| [`user-management/UI.md`](user-management/UI.md) | 用户管理、角色权限、审计日志界面设计 |

可交互设计稿与设计源文件位于 [`design/`](design/)。

---

## 3. 使用帮助

| 文档 | 内容 |
| :--- | :--- |
| [`AGENT_INTEGRATION_GUIDE.md`](AGENT_INTEGRATION_GUIDE.md) | 真实 Agent 报文对接：Basic/mTLS、前置接口、会话回填、字段提取与联调 |
| [`ANSWER_CONTRACT_OPERATIONS.md`](ANSWER_CONTRACT_OPERATIONS.md) | 答案契约判分操作手册：四道闸门、输入形态、响应契约与示例 |
| [`CASE_JSON_FORMAT.md`](CASE_JSON_FORMAT.md) | 用例 JSON 导入导出格式、字段清单、dry-run 与冲突策略 |
| [`DEMO_DATASET.md`](DEMO_DATASET.md) | 演示数据集：环境绑定、Mock 口径、用例清单与历史任务 |
| [`RESPONSE_EXTRACTION.md`](RESPONSE_EXTRACTION.md) | 响应字段提取器：JSONPath、条件规则与流式命中 |
| [`TEMPLATE_EXPRESSION_SYNTAX.md`](TEMPLATE_EXPRESSION_SYNTAX.md) | 环境模板与 Prompt 的变量、表达式、过滤器与安全限制 |
| [`EXTERNAL_INTEGRATION_QUESTIONS.md`](EXTERNAL_INTEGRATION_QUESTIONS.md) | 外部系统对接待确认事项（执行器、数据源、账号、口径、报文 schema） |

---

## 4. 部署与运维

| 文档 | 内容 |
| :--- | :--- |
| [`CONTAINER_RELEASE_GUIDE.md`](CONTAINER_RELEASE_GUIDE.md) | 容器构建、Compose 分层、在线/离线交付、升级回滚与安全加固 |
| [`deployment.md`](deployment.md) | 单机/单节点部署：systemd、Nginx、备份恢复与 MySQL 迁移 |
| [`REMOTE_DEPLOY_AND_UPGRADE.md`](REMOTE_DEPLOY_AND_UPGRADE.md) | 远程仓库发布、远程服务部署与一键升级 |

Compose 文件位置：

```text
docker-compose.yml                         # 标准全栈入口
deploy/compose/docker-compose.prod.yml     # 生产加固叠加层
deploy/compose/docker-compose.external-db.yml
deploy/compose/docker-compose.demo.yml
```

---

## 5. 文档维护约定

- 设计文档只描述**当前有效设计与约束**，不记录过程流水。
- 使用帮助必须给出可直接执行的命令、真实字段名和当前路径。
- 阶段性交付报告、单次 Agent 执行验收、临时设计对比稿不进入 `docs/`。
- 代码基线变化时，同步更新本文的提交号、Alembic head、表数量与关键计数。
