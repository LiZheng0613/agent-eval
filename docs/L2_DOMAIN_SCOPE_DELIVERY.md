# L2 业务域级共享资产交付报告

> 版本：v2.3.0（Phase 5 最终收口）
> 迁移版本：`f4c9d2a7b6e1`（L2 起）→ `c1a2b3d4e5f6`（当前 head）
> 适用范围：`model_config`、`prompt_template`、`prompt_template_version`、
> `data_source`、`capability`、`caliber` 六张 L2 资产表。

## 1. 目标与作用域语义

在原有「平台共享 / 阶段私有」两级模型之上，补上业务域（`AgentDomain`）中间层，
形成三级互斥作用域：

| 作用域 | `project_id` | `domain_id` | 可见范围 | 写入权限 |
| :--- | :--- | :--- | :--- | :--- |
| `PLATFORM` | `NULL` | `NULL` | 全平台所有业务域、所有阶段 | 平台管理员（bypass） |
| `DOMAIN` | `NULL` | 非空 | 同一业务域下的 DEV / QA 阶段 | 平台管理员，或同域 QA 的 `PROJECT_OWNER` / `PROJECT_MAINTAINER` |
| `STAGE` | 非空 | `NULL` | 仅该阶段空间 | 模块写权限（沿用原逻辑） |

典型效果：

```text
ask-bill-dev  ─┐
               ├─ 可见 ask-bill 的 DOMAIN 资产 + PLATFORM 资产
ask-bill-qa   ─┘
ask-plan-dev  ─── 只可见 PLATFORM 资产（看不到 ask-bill 的 DOMAIN 资产）
```

## 2. 数据库迁移

新增 `backend/migrations/versions/f4c9d2a7b6e1_l2_domain_scope.py`：

1. 六张 L2 表新增可空 `domain_id`，外键指向 `agent_domain.id`（`ON DELETE CASCADE`）。
2. 新增检查约束 `ck_<table>_scope_exclusive`：
   `project_id IS NULL OR domain_id IS NULL`，禁止同时归属阶段与业务域。
3. 唯一索引从「全局唯一」改为按作用域局部唯一：
   - `uq_<table>_<col>_platform`：`(col) WHERE project_id IS NULL AND domain_id IS NULL`
   - `uq_<table>_<col>_domain`：`(domain_id, col) WHERE project_id IS NULL AND domain_id IS NOT NULL`
   - `uq_<table>_<col>_project`：`(project_id, col) WHERE project_id IS NOT NULL`
4. 新增 `ix_<table>_scope(project_id, domain_id)` 与
   `ix_prompt_template_version_domain_tpl(domain_id, template_id)`。
5. 历史数据 `project_id IS NULL` 全部保持为 `PLATFORM`，无破坏性回填。
6. `downgrade()` 可逆恢复旧索引、旧 RLS 策略并删除 `domain_id`。

## 3. PostgreSQL RLS

`billing_qa/db/rls.py` 与迁移中的 `p_hybrid_select` / `p_hybrid_write` 已重写：

```sql
-- 读
bypass_rls = 'on'
OR (project_id IS NULL AND domain_id IS NULL)
OR project_id = current_setting('app.current_project_id')::integer
OR (project_id IS NULL AND domain_id = current_setting('app.current_domain_id')::integer)

-- 写
bypass_rls = 'on'
OR project_id = current_setting('app.current_project_id')::integer
OR (project_id IS NULL AND domain_id = current_setting('app.current_domain_id')::integer)
```

- 新增事务级 `app.current_domain_id`，由 `set_config(..., true)` 注入；
- `AsyncSession` 的 `after_begin` 在每次 `commit()` 后都会重放项目、业务域与
  bypass 三个变量；
- `before_flush` 租户守卫改为三级校验：平台行必须 bypass、业务域行必须匹配
  `current_domain_id`、阶段行必须匹配 `current_project_id`；
- SQLAlchemy 层 `with_loader_criteria` 同步改为三级可见性条件，作为 PG RLS 之外的第二道保险。

## 4. 后端接口

所有 L2 写接口新增 `scope` 字段（`STAGE | DOMAIN | PLATFORM`，默认 `STAGE`）：

```http
POST /api/v1/calibers
{ "key": "bill_total", "name": "账单总额", "scope": "DOMAIN" }
```

覆盖：

- `POST/PUT /api/v1/calibers`
- `POST/PUT /api/v1/data-sources`
- `POST/PUT /api/v1/capabilities`
- `POST/PUT /api/v1/models`
- `POST/PUT /api/v1/prompts`

响应统一新增 `scope_type`、`project_id`、`domain_id`，前端据此渲染作用域徽标。

关键实现：

- `core/asset_scope.py`：作用域解析、权限校验、唯一性条件构造；
- 唯一性冲突检查按作用域进行，同名 code/key 可分别存在于平台、业务域、阶段；
- `PromptTemplateVersion` 创建/改作用域时同步父模板的 `project_id` / `domain_id`；
- 模型解析优先级：`STAGE > DOMAIN > PLATFORM`（`services/llm/registry.py`）；
- Prompt 默认模板解析优先级：`STAGE > DOMAIN > PLATFORM`（`services/engine/context.py`）；
- 模型执行期缓存 key 加入 `(project_id, domain_id)`，避免阶段私有模型跨项目命中；
- Worker / 内联调度器在设置项目上下文时一并注入 `domain_id`，保证执行期能读到业务域资产；
- `refresh_template_refs` 对共享模板的引用计数采用「同事务临时 bypass + 立即恢复」，
  只写派生计数，不改变请求安全上下文。

## 5. Vue 3 前端

新增组件：

- `frontend/src/components/ScopeBadge.vue`：展示「平台共享 / 业务域共享 / 仅本阶段」；
- `frontend/src/components/ScopeSelect.vue`：按权限展示可选作用域（平台共享仅管理员，
  业务域共享仅同域 QA 的 Owner / Maintainer）。

接入页面：

| 页面 | 改造 |
| :--- | :--- |
| `OpsView.vue` | 业务口径、数据源、取数能力表单增加作用域选择，列表显示作用域徽标 |
| `SettingsView.vue` | 模型注册/编辑增加作用域选择，模型列表显示徽标 |
| `PromptsView.vue` | 新建 Prompt 增加作用域选择，模板列表显示徽标 |
| `PromptAssetCenter.vue` | 模板详情头部显示作用域徽标 |

## 6. 验收命令与结果

```bash
cd backend && python -m billing_qa.db.init_db
# 数据库结构已升级到 head；角色、Prompt、工作区同步通过

cd backend && python -m pytest -q -m postgres_rls tests/test_tenant_isolation.py tests/test_domain_asset_scope.py
# 23 passed

cd backend && python -m pytest -q tests/test_trace_storage.py tests/test_case_flow_promotion.py tests/test_snapshot_diff.py
# 32 passed

cd backend && python -m pytest -q
# 711 passed

cd backend && ruff check .
# All checks passed!

cd frontend && npm run build
# vue-tsc --noEmit && vite build 通过
```

新增 `backend/tests/test_domain_asset_scope.py` 覆盖：

1. 三级作用域可见性矩阵（DEV / QA / 其它业务域）；
2. 同业务域跨阶段可写；
3. 阶段私有资产跨阶段不可写；
4. 其它业务域不可写本域资产；
5. 平台资产必须 bypass 才能写；
6. 同名 key 可在三种作用域并存，同阶段重复被唯一索引拒绝；
7. API 层：同域 QA Owner / Maintainer 可建或发布 `DOMAIN`，DEV 建 `PLATFORM` 或写 `DOMAIN` 返回 403；
8. API 层：DEV 建的 `DOMAIN` 口径在 QA 可见，在其它业务域不可见。

## 7. 已知边界

- `DOMAIN` 资产写权限为非对称治理：平台管理员，或同域 QA 项目的 `PROJECT_OWNER` /
  `PROJECT_MAINTAINER`。DEV 阶段即使拥有 `prompt:write` / `capability:write` 也不能直接改写
  `DOMAIN` 共享资产；DEV 可 Fork 调优后通过 `request-publish` 提醒 QA 采纳。
- 本增量不引入新的中间件、缓存或消息队列，仍只依赖 PostgreSQL 16 + Redis 7 + Nginx。
- 旧的全局唯一索引已由迁移替换；如从本版本回滚，需要先处理跨作用域同名数据，
  否则旧全局唯一索引可能创建失败。

## 8. v2.2.0 增量：Prompt 一键派生与全仓就近优先级

### 8.1 共享 Prompt 派生（Fork）

新增 `POST /api/v1/prompts/{template_id}/fork`：

- 源模板必须是当前上下文可见的 `DOMAIN` 或 `PLATFORM` 共享模板；
- 源模板已是 `STAGE` 私有模板时返回 `400`；
- 默认沿用源 `code`，在当前阶段生成同编码 `STAGE` 私有副本，
  利用局部唯一索引实现「本阶段就近覆盖」；
- 默认名称为 `f"{source.name}（{project.stage}私有）"`，可自定义 `code`/`name`/`version`；
- 同阶段同编码已存在时返回 `409`；
- 写入 `SysAuditLog(action="prompt:fork")`，记录源模板、源版本与目标编码；
- 返回 `201 Created` 及新模板详情（`scope_type == "STAGE"`）。

前端：

- `api.prompts.fork(templateId, payload?)`；
- `PromptsView.vue` 列表行与 `PromptAssetCenter.vue` 详情头部提供「派生私有副本」入口；
- 派生弹窗支持自定义编码/名称/源版本，成功后刷新列表并自动打开新模板。

### 8.2 全仓 L2 就近优先级解析

`core/asset_scope.py` 新增：

```python
await resolve_l2_by_code(db, Model, Model.code, code_value,
                         project_id=..., domain_id=..., active_only=True)
await resolve_l2_map_by_codes(db, Model, Model.code, codes,
                              project_id=..., domain_id=..., active_only=True)
```

优先级严格为 `STAGE(1) > DOMAIN(2) > PLATFORM(3)`，同优先级按 `id` 最大者取一条，
彻底消除同编码多级并存时的 `MultipleResultsFound`。

已收口路径：

| 路径 | 改造 |
| :--- | :--- |
| 用例 JSON/Excel 导入的 `simulator_template_code` / `judge_template_code` / `judge_model_codes` | `api/v1/cases.py` 使用批量解析器构建 code→id 映射 |
| 任务/用例列表的历史自检模板名称 | `cases.py`、`tasks.py` 使用批量解析器 |
| 执行详情自检模板名称 | `api/v1/serializers.py` 使用单条解析器 |
| 执行期默认 Prompt 解析 | `services/engine/context.py` 使用单条解析器 |
| 跨空间拉取/晋级快照重映射 | `services/case_flow/service.py`：共享模板保留原 ID，STAGE 私有模板按目标优先级重解析 |
| AI 用例编写资产召回 | `services/author/service.py` 对 Caliber/Capability 按就近优先级去重 |

### 8.3 增量验收结果

```text
cd backend && python -m pytest -q -m postgres_rls tests/test_tenant_isolation.py tests/test_domain_asset_scope.py
→ 23 passed

cd backend && python -m pytest -q tests/test_case_flow_promotion.py
→ 15 passed

cd backend && python -m pytest -q
→ 711 passed

cd backend && ruff check .
→ All checks passed!

cd frontend && npm run build
→ 通过
```

新增用例覆盖：Fork 隔离与同编码覆盖、Fork 重复 409、Fork STAGE 源 400、
三级模板在 DEV/QA/PLAN 的解析矩阵、三种阶段下的 JSON 导入绑定、
共享模板晋级重映射保留原 ID。

---

## 9. Phase 5 最终收口（v2.3.0）

### 9.1 新增能力

- `GET /api/v1/prompts/domain-candidates`：同域 QA 只读查看 DEV 阶段私有模板。
- `POST /api/v1/prompts/{id}/publish-to-domain`：QA Owner / Maintainer 可采纳 DEV 调优稿并发布至 `DOMAIN`；DEV 直接调用仍返回 403。
- `POST /api/v1/prompts/{id}/request-publish`：DEV 发起「提醒测试采纳发布」，写 `prompt:publish_requested` 域级审计通知。
- `POST /prompts/{id}/versions`：DOMAIN 模板版本变更写 `prompt:version_created` 域级审计。
- 前端 Prompt 选择器接入 `resolve-default` 与 `ScopeBadge`：区分「全局 / 域共享 / 本阶段」。
- Capability 取证与 DataSource 探活支持 `environment_id`，用于渲染 `{{VAR}}` 环境变量；缺少变量时返回明确缺失项。
- Audit：管理员可 `scope=all` 查看全平台日志；普通成员仍按当前项目 + 当前域 + 平台级过滤。
- 用例流转：支持发起方撤回、同源 pending 去重、防自批、候选坏例转交闭环。
- `GoldQuery` 随流转快照迁移，UPDATE 时刷新取证结果并停用已移除记录。
- Trace 跨阶段审批读取：`GET /case-flow/promotions/{id}/evidence-trace`。

### 9.2 迁移与索引

- 当前迁移 head：`c1a2b3d4e5f6`
- 新增部分唯一索引：
  - `uq_case_promotion_pending_case`
  - `uq_case_promotion_pending_candidate`
- `case_promotion.status` 增加 `WITHDRAWN` 语义。

### 9.3 当前验收基线

```text
python -m billing_qa.db.init_db
→ head = c1a2b3d4e5f6，31 张表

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

### 9.4 当前部署

```text
版本：v2.3.0
提交：4b70873
地址：http://42.192.113.96/
健康检查：{"status":"ok","app":"BillQABench","env":"prod","db":"up","redis":"up"}
```
