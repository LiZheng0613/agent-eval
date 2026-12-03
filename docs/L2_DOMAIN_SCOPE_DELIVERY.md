# L2 业务域级共享资产交付报告

> 版本：v2.1.0（Phase 4 之后的能力增量）
> 迁移版本：`f4c9d2a7b6e1`
> 适用范围：`model_config`、`prompt_template`、`prompt_template_version`、
> `data_source`、`capability`、`caliber` 六张 L2 资产表。

## 1. 目标与作用域语义

在原有「平台共享 / 阶段私有」两级模型之上，补上业务域（`AgentDomain`）中间层，
形成三级互斥作用域：

| 作用域 | `project_id` | `domain_id` | 可见范围 | 写入权限 |
| :--- | :--- | :--- | :--- | :--- |
| `PLATFORM` | `NULL` | `NULL` | 全平台所有业务域、所有阶段 | 平台管理员（bypass） |
| `DOMAIN` | `NULL` | 非空 | 同一业务域下的 DEV / QA 阶段 | 平台管理员或项目 Owner（`project:manage`） |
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
  业务域共享仅管理员或项目 Owner）。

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
# 16 passed

cd backend && python -m pytest -q
# 691 passed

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
7. API 层：项目 Owner 可建 `DOMAIN` / `STAGE`，建 `PLATFORM` 返回 403；
8. API 层：DEV 建的 `DOMAIN` 口径在 QA 可见，在其它业务域不可见。

## 7. 已知边界

- `DOMAIN` 资产写权限当前收敛到「平台管理员或项目 Owner」；`PROJECT_MAINTAINER`
  可维护阶段资产，但不能提升为业务域共享，避免越权扩大可见范围。
- 本增量不引入新的中间件、缓存或消息队列，仍只依赖 PostgreSQL 16 + Redis 7 + Nginx。
- 旧的全局唯一索引已由迁移替换；如从本版本回滚，需要先处理跨作用域同名数据，
  否则旧全局唯一索引可能创建失败。
