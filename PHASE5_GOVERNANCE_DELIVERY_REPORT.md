# Phase 5 交付报告：数据治理、双向审批流转与 Trace 团队物理分治

> 迁移版本：`b5e2f8c1d7a3`（基于 `f4c9d2a7b6e1` / v2.1.0）
> 执行范围：模块一 ~ 模块四 + 第 5 节机器验收
> 状态：全部验收命令已实跑通过；按指令**未执行 git commit**

## 1. 交付摘要

| 模块 | 交付内容 | 状态 |
| :--- | :--- | :--- |
| 模块一 | Trace 按「业务域 / 团队阶段」物理分治、历史路径兼容、TTL 降级、团队存储统计 | 完成 |
| 模块二 | `case_promotion` 双向流转（DEV↔QA）、双边审批、候选坏例转交、旧直写旁路收口 | 完成 |
| 模块三 | DOMAIN 非对称写权限、`SysAuditLog.domain_id`、同域审计/通知、环境变量占位符与密钥脱敏 | 完成 |
| 模块四 | 4 类 Prompt 三级解析、`forked_from_id`、Fork / Publish 双向生命周期、`resolve-default` | 完成 |

## 2. 模块一：Trace 团队物理分治

### 2.1 路径契约

新写入路径：

```text
{trace_storage_dir}/{domain_code}/{stage_lower}/p_{project_id}/{YYYY-MM}/t_{task_id_or_adhoc}/exec_{execution_id}.json.zst
```

示例：

```text
ask-bill/dev/p_1/2026-12/t_15/exec_901.json.zst
ask-bill/qa/p_2/2026-12/t_16/exec_902.json.zst
```

历史 `p_{project_id}/...` 路径继续透明可读。

### 2.2 安全与清理

- `build_ref` / `_resolve` 强制校验 `domain_code`（`[a-z0-9_-]`）、`stage_lower`（`dev|qa`）与 `p_{project_id}`；
- 读取时只允许命中当前团队前缀或历史项目前缀，`ask-bill/qa` 无法读取 `ask-bill/dev` 的 ref；
- `delete_expired` / `count_expired` 同时扫描团队目录与历史目录；删除空目录时停在团队/项目根，不删除父级域目录；
- 新增 `get_project_storage_stats(project_id, domain_code, stage)`；
- 新增 `GET /api/v1/ops/storage-summary`，按业务域 + 团队返回文件数、字节数、留存天数；
- `OpsView.vue` 增加「团队级 Trace 磁盘与留存策略」卡片。

### 2.3 冷热降级

- `ExecutionDetail` 新增 `trace_expired: bool`；
- `hydrate_execution_detail` 在 `trace_blob_ref` 存在但文件已清理时：
  - 不抛 500；
  - 保留 PG 热字段（status / total_score / 摘要等）；
  - 回查 `test_case_revision` 补 `case_snapshot`；
  - 返回 `trace_expired=True`；
- `TraceView.vue` 对 `trace_expired` 展示温和提示。

## 3. 模块二：DEV ↔ QA 双向审批流转

### 3.1 数据模型

`case_promotion` 迁移新增：

- `direction`：`DEV_TO_QA` / `QA_TO_DEV`，默认 `DEV_TO_QA`；
- `source_candidate_id`：候选坏例来源；
- `attached_trace_uid`：QA 下发失败复现调用链；
- `source_case_id` 改为可空（候选坏例可直接转交）；
- 索引 `ix_case_promotion_domain_dir_status(domain_id, direction, status)`；
- RLS 继续沿用 `p_case_flow_participant`（源项目或目标项目可见）。

### 3.2 双向服务与门禁

- `submit_promotion` 按当前项目阶段自动判定方向：
  - DEV → QA：四道硬门禁（契约、模板/规则、PASS 实证、血缘查重）；
  - QA → DEV：三道前置体检（契约与域资产、目标环境/模板对齐、血缘/冲突 Diff），不要求 PASS。
- Gate 2 新增：DEV 独有 STAGE Prompt 必须在 QA 空间按 `STAGE > DOMAIN > PLATFORM` 可解析，否则阻断；可解析时输出内容对齐 warning。
- 审批强制目标项目 `OWNER / MAINTAINER`，禁止源侧自批。
- QA → DEV 合入：
  - `case_tier="DEV_WORKING"`；
  - 普通下标记 `PULLED_FROM_QA`，候选坏例标记 `MINED_FROM_TRACE`；
  - 对齐 `lineage_key`、`upstream_case_id`、`upstream_revision_version`；
  - UPDATE 场景做基线并发检查。
- 候选坏例：`POST /api/v1/case-flow/candidates/{candidate_id}/transfer-to-dev`。
- 旧直写旁路收口：
  - `POST /api/v1/case-flow/pull` 返回 `400 DIRECT_PULL_DISABLED`；
  - `POST /api/v1/case-flow/cases/{id}/sync-upstream` 返回 `400 DIRECT_SYNC_DISABLED`；
  - 统一入口：`POST /api/v1/case-flow/transfers`（兼容 `/promotions`）。
- 列表支持 `?box=incoming|outgoing|all` 与 `?direction=DEV_TO_QA|QA_TO_DEV`。

### 3.3 前端

- `PromotionsView.vue`：
  - 「待我审批 / 我发起的」两个视角；
  - 方向徽标「开发 → 测试晋级 / 测试 → 开发下发」；
  - 门禁报告、快照 Diff、附带失败 Trace、批准/退回/拒绝。
- `CasesView.vue`：
  - DEV 侧直拉按钮改为「等待测试下发」提示；
  - QA 侧新增「下发用例给开发」批量入口。
- `OpsView.vue` 候选池新增「转交开发调试」。

## 4. 模块三：DOMAIN 非对称治理与域级审计

### 4.1 写权限

`core/asset_scope.py`：

- `PLATFORM`：仅 `user.is_admin`；
- `DOMAIN`：仅 `is_admin` 或**同业务域 QA 阶段**的 `PROJECT_OWNER / PROJECT_MAINTAINER`；
- DEV-only Owner 直接修改/新建 DOMAIN 返回 `403`，但可 Fork 为 DEV STAGE 私有副本；
- `ScopeSelect.vue` 同步按 QA 阶段 + Owner/Maintainer 展示 DOMAIN 选项。

### 4.2 域级审计

- `sys_audit_log` 新增 `domain_id`（FK `agent_domain.id, ondelete=SET NULL`）与索引 `ix_sys_audit_domain_created`；
- DOMAIN 资产增删改、`prompt:publish_domain`、双向流转状态变更均写 `domain_id`；
- `notifications.py` 在项目上下文下额外展示 `domain_id == 当前域` 的审计事件；
- `AuditLogOut` 增加 `project_id` / `domain_id`。

### 4.3 环境变量动态绑定

- 新增 `services/capability/placeholders.py`：
  - `render_env_placeholders(value, env_vars)`：递归替换 `{{VAR_NAME}}`；
  - `redact_secrets(value, secrets)`：递归脱敏为 `***REDACTED***`。
- `EnvContext` 增加 `secret_keys` / `secret_values`；
- `build_executor(..., env_vars=...)` 在数据源 endpoint / auth headers 渲染占位符；
- `execute_capability` 渲染 `query_text`，并对 `template_params` / 结果行做密钥脱敏；
- 执行期通过 `current_secret_values_var` 在 Trace 落盘前统一脱敏。

## 5. 模块四：4 类 Prompt 三级加载与 Fork/Publish

> 实际枚举值与文档别名对应：`USER_SIMULATOR`（模拟器）、`LLM_JUDGE`（裁判）、
> `SELF_CHECK`（失败追问自检）、`CASE_AUTHOR`（用例辅助编写）。

- `prompt_template` 新增 `forked_from_id`（自引用 FK，`ON DELETE SET NULL`）；
- `core/asset_scope.py` 新增：
  - `resolve_l2_by_code`；
  - `resolve_l2_map_by_codes`；
  - `resolve_default_prompt_by_type`；
  - 三者均显式按当前 `project_id/domain_id` 过滤可见性，再按 `STAGE > DOMAIN > PLATFORM` 排序；
- 新增 `GET /api/v1/prompts/resolve-default?template_type=...`，返回默认模板与全部候选；
- Fork：`POST /api/v1/prompts/{id}/fork`，写入 `forked_from_id=source.id`；
- Publish：`POST /api/v1/prompts/{id}/publish-to-domain`：
  - 仅 STAGE 模板可发布；
  - `forked_from_id` 指向同域 DOMAIN 时新增递增版本；
  - 显式 `overwrite_existing=true` 时覆盖同 code DOMAIN；
  - 写 `prompt:publish_domain` 域级审计；
- 前端：
  - `PromptAssetCenter.vue` 新增「发布至业务域共享」；
  - `PromptsView.vue` 提供发布确认；
  - 列表/详情继续显示 `ScopeBadge`。

## 6. 修改文件清单

### 后端

- `billing_qa/api/v1/{calibers,capabilities,case_flow,cases,notifications,ops,prompts,serializers,tasks}.py`
- `billing_qa/core/{asset_scope,audit,context,project_scope}.py`
- `billing_qa/main.py`
- `billing_qa/models/{case_promotion,prompt_template,user}.py`
- `billing_qa/schemas/{audit,case_flow,prompt,task}.py`
- `billing_qa/services/adapter/target_api.py`
- `billing_qa/services/author/service.py`
- `billing_qa/services/capability/{factory,placeholders,service}.py`
- `billing_qa/services/case_flow/{__init__,service}.py`
- `billing_qa/services/engine/{context,executor,queue,scheduler}.py`
- `billing_qa/services/maintenance/cleanup.py`
- `billing_qa/services/notifications.py`
- `billing_qa/services/storage/{hydrate,trace_store}.py`
- `migrations/versions/b5e2f8c1d7a3_phase5_governance.py`

### 测试

- `tests/test_trace_storage.py`
- `tests/test_case_flow_promotion.py`
- `tests/test_domain_asset_scope.py`

### 前端

- `src/api/index.ts`
- `src/types.ts`
- `src/components/ScopeSelect.vue`
- `src/views/{CasesView,OpsView,PromotionsView,PromptsView,TraceView}.vue`
- `src/views/components/PromptAssetCenter.vue`

## 7. 机器验收真实输出

```text
cd backend && python -m billing_qa.db.init_db
→ 数据库结构已升级到 head（31 张表），低权限角色与默认工作区同步通过

cd backend && python -m pytest -q -m postgres_rls tests/test_tenant_isolation.py tests/test_domain_asset_scope.py
→ 21 passed

cd backend && python -m pytest -q tests/test_trace_storage.py tests/test_case_flow_promotion.py
→ 23 passed

cd backend && python -m pytest -q
→ 702 passed

cd backend && ruff check .
→ All checks passed!

cd frontend && npm run build
→ vue-tsc --noEmit && vite build 通过（built in 8.68s）
```

## 8. 新增测试说明

- `test_trace_storage.py`
  - 团队物理目录 `ask-bill/dev/p_*` 与 `ask-bill/qa/p_*`；
  - 跨团队 ref 读取拒绝；
  - 历史 `p_*` 路径兼容；
  - DEV 过期清理不影响 QA 文件；
  - 文件被清理后 `trace_expired=True` 且无异常。
- `test_case_flow_promotion.py`
  - QA → DEV 下发、附带失败 `trace_uid`；
  - QA 自批 `403`；
  - DEV 审批合入 `DEV_WORKING` / `PULLED_FROM_QA` / 血缘对齐；
  - 候选坏例转交并标记 `MINED_FROM_TRACE`。
- `test_domain_asset_scope.py`
  - DEV Owner 修改 DOMAIN 返回 `403`，Fork 成功；
  - QA Owner 创建/Publish DOMAIN 成功并写 `domain_id` 审计；
  - 4 类 Prompt 的 `STAGE > DOMAIN > PLATFORM` 默认解析与 QA 删除后回落 DOMAIN；
  - 环境变量占位符渲染与密钥脱敏。

## 9. 已知边界与说明

- 文档中的 Prompt 类型别名与代码真实枚举存在差异，本实现统一以代码枚举为准，并在前端展示层保持中文语义。
- `pull_subset_from_qa` / `sync_from_upstream` 领域函数仍保留供内部兼容与历史测试使用，但 HTTP 直写入口已禁用，必须走审批流转单。
- `DOMAIN` 写权限按「同域 QA OWNER/MAINTAINER」执行；DEV Owner 只能 Fork 后调优，不能直接修改共享标准。
- 本阶段未新增任何中间件，仍为 FastAPI + PostgreSQL + Redis + Nginx + Vue 3。

---

## 10. v2.3.0 最终收口（2026-12-03）

本节覆盖 Phase 5 交付后的安全审查与上线前收口，当前以本节为准。

### 10.1 安全与隔离

- 通知可见性收紧为「当前项目 + 当前业务域 + 平台级事件」，杜绝跨业务域 DOMAIN 通知泄露。
- 双向流转增加防自批：`approve` / `request-changes` / `reject` 均校验
  `promotion.submitted_by == reviewer.username`，命中返回 `403 SELF_APPROVAL_FORBIDDEN`。
- 队列与调度器异常兜底写入 `execution_record.error_message` 前统一调用 `redact_secrets`。
- 管理员审计支持 `scope=all`；普通成员仍强制项目上下文并严格隔离。

### 10.2 业务闭环

- 候选坏例转交审批通过后，源候选状态更新为 `PROMOTED`；Trace 被 TTL 清理时不阻断转交。
- `GoldQuery` 随用例流转快照迁移；UPDATE 时刷新 `rows / columns / row_count / fact_ids /
  template_params / capability_id`，源侧已移除记录在目标侧置 `is_active=False`。
- DOMAIN Prompt 新增版本写 `prompt:version_created` 域级审计。
- 新增 `POST /prompts/{id}/request-publish`，DEV 可提醒 QA 采纳发布。
- Capability 取证与 DataSource 探活支持 `environment_id`，MCP 同步透传。
- 前端用例编辑仅在新建态填充默认 Prompt，避免覆盖存量绑定；模板下拉显示作用域徽标。

### 10.3 并发与迁移

- 当前迁移 head：`c1a2b3d4e5f6`
- 新增两个部分唯一索引：
  - `uq_case_promotion_pending_case`
  - `uq_case_promotion_pending_candidate`
- 服务层捕获 `IntegrityError` 转 `409`。
- 提单时校验 `attached_trace_uid` 属于源项目；历史候选 Trace 已清理时优雅跳过。

### 10.4 当前验收

```text
python -m billing_qa.db.init_db
→ b5e2f8c1d7a3 -> c1a2b3d4e5f6，31 张表

pytest -q -m postgres_rls tests/test_tenant_isolation.py tests/test_domain_asset_scope.py
→ 23 passed

pytest -q tests/test_trace_storage.py tests/test_case_flow_promotion.py tests/test_snapshot_diff.py
→ 32 passed

pytest -q
→ 711 passed

ruff check .
→ All checks passed

npm run build
→ 通过
```

### 10.5 当前部署

```text
版本：v2.3.0
提交：4b70873
地址：http://42.192.113.96/
健康检查：{"status":"ok","app":"BillQABench","env":"prod","db":"up","redis":"up"}
```
