# 当前项目状态（权威索引）

> 最后更新：2026-12-03
> 当前分支：`feat/l2-domain-scope`
> 当前提交：`4b70873`
> 远程分支：`origin/feature/multi-tenant`
> 运行版本：`v2.3.0`
> 迁移 head：`c1a2b3d4e5f6`

本文档是当前实现与交付状态的权威入口。历史 Phase 0–4 报告记录当时阶段性交付，不再代表当前全量能力；如与本文冲突，以本文和代码为准。

---

## 1. 当前能力总览

### 1.1 多租户与数据隔离

- PostgreSQL 双角色：
  - 迁移/运维账号 `billingqa`
  - 运行时低权限账号 `billingqa_app`（非 SUPERUSER / 非 BYPASSRLS）
- 事务级 RLS：
  - `app.current_project_id`
  - `app.current_domain_id`
  - `app.bypass_rls`
  - `after_begin` 在每次新事务重放上下文
- 三层数据：
  - L1 目录表：业务域 / 项目 / 用户 / 角色 / 审计等
  - L2 混合共享表：`model_config`、`prompt_template`、`prompt_template_version`、`data_source`、`capability`、`caliber`
  - L3 强隔离表：环境、用例、任务、执行、Trace、事实、候选、取证等
- 项目级路由上下文：`X-Project-Id` / `X-Project-Code`；PAT 锁定单项目。

### 1.2 L2 三级共享资产

| 作用域 | 可见性 | 写权限 |
| :--- | :--- | :--- |
| `PLATFORM` | 全平台 | 平台管理员 |
| `DOMAIN` | 同业务域 DEV / QA | 平台管理员，或同域 QA 的 `PROJECT_OWNER` / `PROJECT_MAINTAINER` |
| `STAGE` | 当前阶段空间 | 当前模块写权限 |

统一解析入口：

```text
core/asset_scope.py
- resolve_l2_by_code
- resolve_l2_map_by_codes
- resolve_default_prompt_by_type
```

优先级固定为：`STAGE > DOMAIN > PLATFORM`。

### 1.3 四类 Prompt

| 类型 | 枚举 | 用途 |
| :--- | :--- | :--- |
| 用户模拟器 | `USER_SIMULATOR` | 动态多轮用户代理 |
| LLM 裁判 | `LLM_JUDGE` | 结构化评分与红线判定 |
| AI 用例编写 | `CASE_AUTHOR` | 用例草稿生成 |
| 失败追问自检 | `SELF_CHECK` | 判失败后在同一会话追问被测 Agent |

支持：

- 版本管理与 `LATEST / PINNED`
- 用例级覆写
- Fork 为 STAGE 私有副本
- QA 侧通过 `/prompts/domain-candidates` 采纳同域 DEV 调优稿并发布至 DOMAIN
- DEV 侧通过 `/prompts/{id}/request-publish` 提醒 QA 采纳
- DOMAIN 模板新增版本写 `prompt:version_created` 域级审计

### 1.4 双向用例流转

```text
DEV — 申请晋级 DEV_TO_QA ——> QA 审批合入
QA  — 下发用例 QA_TO_DEV ——> DEV 审批合入
```

当前状态机：

```text
PENDING_REVIEW
  ├─ approve -> APPROVED
  ├─ request-changes -> CHANGES_REQUESTED
  ├─ reject -> REJECTED
  └─ withdraw -> WITHDRAWN
GATE_FAILED
```

已具备：

- 四道 DEV→QA 门禁与三道 QA→DEV 体检
- 同一用户禁止审批自己发起的流转单（`SELF_APPROVAL_FORBIDDEN`）
- 发起方撤回
- 同源用例 / 同候选 pending 去重
- 数据库部分唯一索引兜底：
  - `uq_case_promotion_pending_case`
  - `uq_case_promotion_pending_candidate`
- 审批人跨阶段查看附带 Trace：
  - `GET /case-flow/promotions/{id}/evidence-trace`
- 候选坏例转交审批通过后自动 `PROMOTED`
- 历史候选 Trace 已被 TTL 清理时不阻断转交
- `GoldQuery` 取证 SQL 随流转迁移，并在 UPDATE 时刷新 / 停用旧记录

### 1.5 Trace 团队物理分治

```text
{TRACE_STORAGE_DIR}/{domain_code}/{stage_lower}/p_{project_id}/{YYYY-MM}/t_{task_id_or_adhoc}/exec_{execution_id}.json.zst
```

- 兼容历史 `p_{project_id}/...` 路径
- 严格路径前缀与防穿越校验
- DEV / QA 独立 TTL
- 重型字段落盘，PG 保留关键热数据
- 文件过期返回 `trace_expired=True`，导出链路透传该标记
- PG 摘要与错误信息统一脱敏，短密钥 `len < 4` 不参与全文替换

### 1.6 审计与通知

- 审计可见性：
  - 当前项目
  - 当前业务域
  - 平台级事件（project/domain 均为空）
- 通知不可跨业务域泄露
- 管理员支持全平台审计：
  - `GET /audit-logs?scope=all`
- DOMAIN 资产变更写域级审计并双侧可见

---

## 2. 当前版本与部署

| 项 | 值 |
| :--- | :--- |
| 应用版本 | `v2.3.0` |
| Git 提交 | `4b70873` |
| 迁移 head | `c1a2b3d4e5f6` |
| 远程地址 | `http://42.192.113.96/` |
| 健康检查 | `GET http://42.192.113.96/health` |
| API | `bqb-api-v2.3.0` |
| Worker | `bqb-worker-qa-v2.3.0` / `bqb-worker-dev-v2.3.0` |
| Frontend | `billing-qa/frontend:v2.3.0` |
| Cron | `billing-qa/backend:v2.3.0` |
| 数据库 | PostgreSQL 16 |
| 缓存 | Redis 7 |

部署方式：蓝绿 API + Worker 软排空 + Nginx upstream 原子切换。

---

## 3. 最近验收结果

```text
python -m billing_qa.db.init_db
→ b5e2f8c1d7a3 -> c1a2b3d4e5f6，31 张表，head 就绪

pytest -q -m postgres_rls tests/test_tenant_isolation.py tests/test_domain_asset_scope.py
→ 23 passed

pytest -q tests/test_trace_storage.py tests/test_case_flow_promotion.py tests/test_snapshot_diff.py
→ 32 passed

pytest -q
→ 711 passed

ruff check .
→ All checks passed

npm run build
→ built successfully
```

远程健康检查：

```json
{"status":"ok","app":"BillQABench","env":"prod","db":"up","redis":"up"}
```

---

## 4. 文档索引

| 文档 | 说明 |
| :--- | :--- |
| `README.md` | 项目总览、快速启动、API、数据模型与已知限制 |
| `docs/CONTAINER_RELEASE_GUIDE.md` | 容器构建、编排、蓝绿发布、回滚与安全加固 |
| `docs/REMOTE_DEPLOY_AND_UPGRADE.md` | 腾讯云远程演示环境与一键升级 |
| `docs/L2_DOMAIN_SCOPE_DELIVERY.md` | L2 业务域共享资产与权限边界 |
| `docs/PHASE5_GOVERNANCE_DELIVERY_REPORT.md` | Phase 5 治理交付与最终收口 |
| `docs/DATA_RETENTION_AND_CLEANUP_DESIGN.md` | Trace / 执行 / 任务保留与清理 |
| `docs/AGENT_INTEGRATION_GUIDE.md` | 真实 Agent 接入 |
| `docs/MCP_DESIGN.md` | MCP 工具与资源 |
| `docs/ANSWER_CONTRACT_OPERATIONS.md` | 答案契约判分操作手册 |
| `docs/CASE_JSON_FORMAT.md` | 用例 JSON 导入导出格式 |
| `docs/Billing QA Bench 总体架构与详细设计汇总方案.md` | 架构与详细设计汇总（含当前实现补充） |

> 历史 Phase 0–4 报告仅用于追溯阶段性交付，不再作为当前能力清单。
