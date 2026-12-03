# Billing QA Bench — 多租户、容器化与全链路数据治理架构设计总纲（v2.2）

> **文档用途**：本文档为 `billing-qa-bench` 平台从“单租户多实例碎片化部署”演进为“单套高并发、零停机、多业务域多阶段多租户评测平台”的**总体架构与详细设计汇总规范**，适用于项目仓库沉淀、研发/测试团队交接、后续需求评审及代码一致性审计。
> **技术栈基线**：Python 3.11+ / FastAPI / SQLAlchemy 2.0（`AsyncSession` + `asyncpg`）/ Alembic / PostgreSQL 16 / Redis 7 / FastMCP 1.x / Nginx / Vue 3.5 + TypeScript + Vite + Pinia + vue-router 4。

---

## 第 1 章：架构演进目标与全局工程红线

### 1.1 四大核心设计哲学

1. **业务域硬隔离（Domain Isolation）**：不同业务线 Agent（如 `ask-bill` 问账、`ask-plan` 问计、`ask-cause` 问因）在 PostgreSQL 内核层通过 `FORCE ROW LEVEL SECURITY` 强制隔离，除全平台公共底座外零数据互通。
2. **开发 / 测试阶段解耦（Stage Decoupling）**：同一业务 Agent 下的开发空间（`*-dev`）与测试空间（`*-qa`）拥有独立的用例集、执行环境、跑批记录与物理磁盘调用链目录，保证**开发调用链分析数据 100% 纯净**，且双方调测与回归互不污染。
3. **业务语义域共享，物理连接阶段绑定（Shared Semantics, Bound Infrastructure）**：业务口径、取证工具定义、数据源模板与领域专用 Prompt 在同业务域的 `DEV` 与 `QA` 间共享一份；底层数据库连接串、接口地址与密钥通过 `{{VAR}}` 占位符随阶段环境动态绑定。
4. **双向对等流转与双边审批制（Bidirectional Flow & Mutual Approval）**：同业务域内 `DEV` 与 `QA` 之间的用例流转对称受控——无论是开发向测试晋级（`DEV_TO_QA`），还是测试向开发下发/转交坏例（`QA_TO_DEV`），均须经自动化前置门禁与目标空间负责人审批通过，严禁任意一方单方面直写或静默覆盖对方用例库。

### 1.2 全局架构拍板（R1–R16）与工程红线

| 维度 | 强制规范与工程红线 |
| :--- | :--- |
| **零新增中间件** | 全系统仅使用 `FastAPI + PostgreSQL 16 + Redis 7 + Nginx`，不引入 MinIO、ClickHouse、RabbitMQ、Celery 等额外组件。 |
| **PG 双角色与启动熔断** | 迁移/建库使用高权限账号（`billingqa`），应用运行时强制使用低权限账号 `billingqa_app`（`NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`）；启动期执行 `verify_rls_runtime_role` 强检，超管或 `BYPASSRLS` 角色直接阻断启动。 |
| **事务级 RLS 与默认拒绝** | 严禁会话级 `SET`；必须使用事务级 `SELECT set_config(..., true)`，并由 SQLAlchemy `after_begin` 事件覆盖同会话多次 `commit()` 的上下文重放。未设置上下文且非 bypass 时，PG RLS 严格 **Fail-Closed**（读返回 0 行、写抛出权限错误）。 |
| **时间与状态口径** | 所有时间列统一使用 **naive `DateTime` + `billing_qa.db.base.now()`**（R14）；执行通过终态严格为 `ExecutionStatus.PASS`（`"PASS"`，严禁 `"PASSED"`，R3）；执行排队态为 `QUEUED`（R4）；任务终止态统一沿用 `TaskStatus.ABORTED`（R5）。 |
| **通知零新表** | 不新建独立通知表；扩展 `SysAuditLog`（`project_id` + `domain_id`），由 `services/notifications.py` 投影为项目与域级通知（R7）。 |
| **Expand-and-Contract 迁移** | 零停机发版期间严禁破坏性 `DROP COLUMN` 或改列类型，确保新老 API / Worker 容器并存期完全前向兼容。 |
| **长耗时用例必达终态** | Worker 收到 `DRAINING` 信号后严禁 `cancel()` 正在执行的用例协程，必须为在途用例持续续租直至全部自然进入终态、写库并落盘 Trace 后以退出码 `0` 退场。 |

---

## 第 2 章：两级组织建模、四层数据治理与 PG RLS 设计

### 2.1 两级组织工作空间模型

新增核心空间模型（`models/workspace.py`）：

* **`AgentDomain`（业务域）**：代表独立业务 Agent（如 `ask-bill`、`ask-plan`、`ask-cause`）。已有记录的 `code` 锁定不可修改（保障磁盘 Trace 目录前缀稳定）。
* **`Project`（团队阶段空间）**：归属唯一 `domain_id`，通过 `stage`（`DEV` | `QA`，创建后不可修改）区分开发团队与测试团队（默认初始化 3 域 $\times$ 2 阶段 = 6 个 Project）。承载项目级配额与治理参数：`max_concurrency`、`trace_retention_days`、`execution_retention_days`、`task_retention_days`（DEV 默认 14/30/30 天，QA 默认 180/180/180 天）。
* **`ProjectMember`（项目成员）**：绑定 `(project_id, user_id)` 与项目级角色（`PROJECT_OWNER`、`PROJECT_MAINTAINER`、`PROJECT_RUNNER`、`PROJECT_VIEWER`）。
* **`SysApiToken`（Project-Scoped PAT）**：绑定单一 `(user_id, project_id)` 与 `scopes`，明文前缀 `bqb_pat_` 仅签发时返回一次，数据库仅存 SHA-256 哈希。

### 2.2 四层数据分层与全库 32 张表归属矩阵

| 治理层级 | 作用域定位 | 可见范围 | 包含的数据表与核心资产 |
| :--- | :--- | :--- | :--- |
| **L1：全平台全局层**<br>(`PLATFORM`) | `domain_id IS NULL`<br>`project_id IS NULL` | 全平台所有业务域与阶段 | `sys_user`、`sys_permission`、`sys_role`（新增 `scope: PLATFORM \| PROJECT`）、`sys_user_role`、`sys_role_permission`、`grader_eval`、`sys_audit_log`（全局日志）、`scope=PLATFORM` 的通用 `model_config` / `prompt_template` |
| **L2：Agent 业务域共享层**<br>(`DOMAIN`) | `domain_id = <did>`<br>`project_id IS NULL` | **仅同业务域的 `DEV` 与 `QA` 共享**（跨业务域 RLS 熔断） | 6 张混合共享表的 `DOMAIN` 行：`caliber`、`capability`、`data_source`、`prompt_template`、`prompt_template_version`、`model_config`；以及域级跨项目表 `case_promotion`、域级审计 `sys_audit_log(domain_id != NULL)` |
| **L3-DEV：开发团队独有空间**<br>(`STAGE = DEV`) | `project_id = <dev_pid>`<br>*(L2 表 `domain_id IS NULL`)* | 开发团队主导控制（QA 默认只读观察） | 13 张强隔离业务表：`test_case`（`DEV_WORKING`）、`test_case_revision`、`gold_query`、`environment`（含 `PERSONAL` 个人调测环境）、`environment_variable`、`batch_task`、`execution_record`、`turn_trace`、`judge_result`、`fact_result`、`case_retry_request`、`case_candidate`、`maintenance_run`；以及 `sys_api_token`、DEV 独有 `STAGE` L2 覆盖资产、磁盘 `/data/traces/{domain}/dev/p_{pid}/` |
| **L3-QA：测试团队独有空间**<br>(`STAGE = QA`) | `project_id = <qa_pid>`<br>*(L2 表 `domain_id IS NULL`)* | 测试团队主导控制（DEV 默认只读观察） | 同上 13 张强隔离业务表（`test_case` 含 `QA_BASELINE` / `QA_GOLDEN`、受控基准环境、正式回归报告与候选坏例池）、QA 专属 `sys_api_token`、QA 独有 `STAGE` L2 覆盖资产、磁盘 `/data/traces/{domain}/qa/p_{pid}/` |

### 2.3 L2 三级互斥作用域约束与三段部分唯一索引

对 `model_config`、`prompt_template`、`prompt_template_version`、`data_source`、`capability`、`caliber` 六张 L2 表实施严格的**三态互斥设计**：

1. **检查约束**：`ck_<table>_scope_exclusive` 强制 `project_id IS NULL OR domain_id IS NULL`，彻底杜绝既填 `project_id` 又填 `domain_id` 的脏状态：
   * `PLATFORM`：`project_id IS NULL AND domain_id IS NULL`
   * `DOMAIN`：`project_id IS NULL AND domain_id IS NOT NULL`
   * `STAGE`：`project_id IS NOT NULL AND domain_id IS NULL`
2. **三段部分唯一索引**（允许同一 `code`/`key` 在三层分别存在以实现局部覆盖，同时在同层严格防重）：
   * 平台唯一：`(<col>) UNIQUE WHERE project_id IS NULL AND domain_id IS NULL`
   * 业务域唯一：`(domain_id, <col>) UNIQUE WHERE project_id IS NULL AND domain_id IS NOT NULL`
   * 阶段唯一：`(project_id, <col>) UNIQUE WHERE project_id IS NOT NULL`
3. **`prompt_template_version` 冗余同步**：版本表同步冗余父模板的 `project_id` 与 `domain_id`，避免 RLS 策略产生子查询开销。

### 2.4 PostgreSQL RLS 策略与会话上下文重放机制

所有 L2、L3 表及 `case_promotion` 均启用 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`，核心策略如下：

```sql
-- 1. L3 强隔离业务表（13 张）
USING (
  current_setting('app.bypass_rls', true) = 'on'
  OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
)
WITH CHECK (
  current_setting('app.bypass_rls', true) = 'on'
  OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
)

-- 2. L2 混合共享表（6 张）读策略
USING (
  current_setting('app.bypass_rls', true) = 'on'
  OR (project_id IS NULL AND domain_id IS NULL)
  OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
  OR (project_id IS NULL AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer)
)

-- 3. L2 混合共享表（6 张）写策略（非对称角色权限叠加由应用层 core/asset_scope.py 守卫）
USING / WITH CHECK (
  current_setting('app.bypass_rls', true) = 'on'
  OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
  OR (project_id IS NULL AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer)
)

-- 4. case_promotion 双向参与表（源项目或目标项目均可见）
USING / WITH CHECK (
  current_setting('app.bypass_rls', true) = 'on'
  OR source_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
  OR target_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
)
```

**三道纵深隔离防线**（`core/context.py` & `db/session.py`）：
1. **事务级 `set_config` + `after_begin` 自动重放**：通过 `ContextVar` 维护 `current_project_id`、`current_domain_id`、`current_project_stage`、`rls_bypass`；`SessionLocal` 监听 `after_begin` 在同一 `AsyncSession` 每次 `commit()` 开启新事务时自动重放 3 个会话变量。
2. **ORM `before_flush` 写入守卫**：在刷新数据库前拦截跨项目/跨域脏写入。
3. **ORM `with_loader_criteria` 查询守卫**：与 PG RLS 形成双保险，并提供 `open_scoped_session(project_id)` 与 `open_bypass_session()` 受控短事务封装（进出用 `ContextVar` token 严格还原）。

---

## 第 3 章：权限边界矩阵、审计通知与通信安全

### 3.1 多角色非对称权限治理矩阵

核心设计原则：**L3 空间双向对等保护（严禁直写对方用例库），L2 `DOMAIN` 共享标准非对称保护（防止开发白天调测直接改坏测试夜间回归标准）**。

| 资源 / 操作类别 | 平台管理员<br>(`is_admin`) | QA 负责人/维护者<br>(`QA OWNER/MAINTAINER`) | DEV 负责人/维护者<br>(`DEV OWNER/MAINTAINER`) | 普通执行/观察者<br>(`RUNNER / VIEWER`) | 外部 Agent / CI<br>(`Project PAT`) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **L1 全局资产 (`PLATFORM`)** | 读写 | 只读 | 只读 | 只读 | 只读 |
| **L2 域共享标准 (`DOMAIN`)** | 读写 | **直接读写 & 采纳沉淀** | **只读 + Fork 为 DEV 独有 + 申请沉淀**（直改 403） | 只读 | 只读 |
| **L3 DEV 用例 / 环境 / 独有配置** | 读写 | 只读观察 | **完全自主读写** | 仅 Runner 跑测 / 建个人环境 | 锁定单一项目权限 |
| **L3 QA 用例 / 环境 / 独有配置** | 读写 | **完全自主读写 & 黄金集打标** | 只读观察 | 仅 Runner 跑测 | 锁定单一项目权限 |
| **`DEV → QA` 晋级流转单** | 读写 | **审批 / 退回 / 拒绝** | **发起 / 撤回**（严禁自批 403） | 只读 | 只读 |
| **`QA → DEV` 下发流转单** | 读写 | **发起 / 撤回**（严禁自批 403） | **审批 / 退回 / 拒绝** | 只读 | 只读 |
| **跨业务域访问** | 显式切换 | **403 / PG RLS 零行** | **403 / PG RLS 零行** | **403 / PG RLS 零行** | **403 / 404** |

### 3.2 开发环境治理与个人环境自动归档

* `environment` 表扩展 `visibility`（`SHARED` | `PERSONAL`）、`owner_user_id`、`last_used_at`、`is_archived`。
* **可见性隔离**：`PERSONAL` 环境仅对创建者本人（`owner_user_id == user.id`）与当前项目 `PROJECT_OWNER` 可见，且绝不泄露到 QA 空间。
* **默认策略与 TTL 清理**：DEV 项目新建环境默认 `PERSONAL`，QA 项目默认 `SHARED`（需 Maintainer 及以上）；维护任务自动将 DEV 项目中超过 **14 天**（`DEV_ENV_ARCHIVE_DAYS=14`）未使用的 `PERSONAL` 环境归档（`is_archived=True`）。

### 3.3 域级审计日志与跨阶段通知

* `sys_audit_log` 同时具备 `project_id` 与 `domain_id`（索引 `ix_sys_audit_project_created`、`ix_sys_audit_domain_created`）。
* 凡 `DOMAIN` 级资产增删改、`prompt:publish_domain`、双向用例流转单提交/审批/退回/撤回，均写入 `domain_id = project.domain_id`。
* `api/v1/audit.py` 与 `services/notifications.py` 在项目上下文下合并展示本项目事件（`project_id == current_project_id`）及同域共享事件（`domain_id == current_domain_id`），使同域 DEV 与 QA 实时感知标准变更与待审动态。

### 3.4 WebSocket、EventBus、MCP PAT 与下载短链隔离

1. **EventBus & WebSocket**：所有总线事件强制携带 `project_id`；订阅收口为 `subscribe_project(project_id)`；`/ws/tasks` 强制校验 `project_id` 成员读权，越权以 `4403` 关闭。
2. **MCP Project-Scoped PAT**：`mcp/server.py` 解析 `Authorization: Bearer bqb_pat_...`，SHA-256 校验 `sys_api_token`（未吊销、未过期、仍为项目成员）后锁定唯一 `project_id` 并通过 `InternalBackendClient` 透传 `X-Project-Id`；禁止通过参数切换项目，拒绝平台管理员工具；生产环境强制 `MCP_ALLOW_DEV_BYPASS=false`。
3. **短时导出下载票据**：`get_task_export_info` 签发的 60 秒下载短链在签名载荷中锁定 `project_id`；下载端直接以票据中的 `project_id` 激活 RLS 上下文（若额外携带不一致的 `X-Project-Id` Header 直接返回 `403`）。

---

## 第 4 章：Trace 冷热剥离、团队物理分治与 Agent 流式导出

### 4.1 关键热数据留库 vs 重型调用链下沉磁盘

为应对单批次约 1 GB 原始调用链冲击，同时保持 PostgreSQL 稳态轻量化（< 1 GB）及看板/门禁毫秒级查询，系统严格划定冷热数据边界：

* **PostgreSQL 原库保留全部关键热数据**：
  * `execution_record`：`status`、`pass_flag`、`total_score`、`error_kind`、`error_message`、`trace_uid`（全局唯一）、`case_version`、`started_at`、`finished_at`、`latency_ms`、`ttft_ms`、`turns_used`、`trace_blob_ref`；`case_snapshot` 使用 `JSON(none_as_null=True)` 落库写 **SQL 真 `NULL`**（消除 500$\times$ 冗余）。
  * `turn_trace`：`turn_index`、`query`、`final_answer[:1000]` 摘要、`intent`、`ttft_ms`、`latency_ms`、`simulator_status`、`rule_check`、`trace_blob_ref`、`payload_size_bytes`。
  * `judge_result`、`fact_result`、`batch_task` 统计汇总字段全量留库。
* **磁盘 Zstd 压缩冷存储（`.json.zst`，压缩级别 3，帧魔数 `28b52ffd`，约 8$\sim$10$\times$ 压缩比）**：
  * 落盘内容：完整 `case_snapshot`、执行元数据、每轮完整 `final_answer` 以及 `turn_trace` 的 10 个重型字段（`request_payload`、`response_raw`、`raw_db_data`、`tool_calls`、`evidence`、`rendered_prompt`、`simulator_thought`、`hidden_context_released`、`generated_sql`、`api_params`），对应 PG 重列全部置 SQL `NULL`。
  * 容错机制：`TRACE_INLINE_FALLBACK` 控制落盘异常时是否降级回退旧内联列；压缩/解压统一运行于 `asyncio.to_thread` 防阻塞事件循环。

### 4.2 严格按「业务域内具体团队」物理分治目录

由于同业务域内开发团队与测试团队的清理周期完全不同（DEV 默认 14 天快周转 vs QA 默认 180 天长留存），Trace **严禁按 `domain_id` 合并存放**，必须严格按业务域内的具体团队分目录物理存储：

```text
{trace_storage_dir}/{domain_code}/{stage_lower}/p_{project_id}/{YYYY-MM}/t_{task_id_or_adhoc}/exec_{execution_id}.json.zst
```

* **示例**：
  * 问账开发团队：`ask-bill/dev/p_1/2026-12/t_15/exec_901.json.zst`
  * 问账测试团队：`ask-bill/qa/p_2/2026-12/t_16/exec_902.json.zst`
* **写入与读取安全契约（`services/storage/trace_store.py`）**：
  * **单执行独立文件 + 原子替换**：同目录 `.tmp.{uuid}` + `os.replace`，多 Worker 并发写零锁冲突、防半写损坏。
  * **路径穿越与跨团队硬校验**：严格校验 `domain_code`（`[a-z0-9_-]`）、`stage_lower`（`dev|qa`）与 `p_{project_id}`；读取端仅允许命中当前团队前缀或历史兼容前缀 `p_{project_id}/...`，杜绝跨团队或路径穿越读取。

### 4.3 独立 TTL 清理、优雅降级与磁盘可观测性

1. **逐项目独立 TTL 清理（`services/maintenance/cleanup.py`）**：在 `open_bypass_session()` 枚举活跃项目后，逐个切入 `open_scoped_session(project.id)` 按项目自身 `trace_retention_days` 扫描并直接 `unlink` 过期 `.json.zst` 与空子目录（停止于团队根目录，不触碰同域另一阶段目录），彻底消灭 PG `UPDATE SET NULL` 写放大；每个项目独立记账 `MaintenanceRun`。
2. **Trace 过期删盘后的热数据优雅降级（`services/storage/hydrate.py`）**：当 DEV 记录处于第 15$\sim$30 天（磁盘 Trace 已按 14 天策略清理、PG 热记录按 30 天仍保留）时，`hydrate_execution_detail`、`/raw` 与导出端点不抛 500，平滑返回 PG 热字段 + 从 `test_case_revision` 回读 `case_snapshot`，并标注 `trace_expired = True`（前端 `TraceView.vue` 展示温和提示）。
3. **团队级磁盘可观测性**：`GET /api/v1/ops/storage-summary` 按业务域 + 团队阶段实时统计文件数、磁盘字节占用与留存天数，展示于 `OpsView.vue`。

### 4.4 面向分析 Agent 的流式压缩与裁剪导出

* **轻量失败聚合**：`GET /api/v1/tasks/{task_id}/failure-summary`（对应 MCP `get_task_failure_summary`）直接查 PG 窄表输出状态/错误类型/根因计数与 Top 失败用例，不触碰磁盘 Trace。
* **流式裁剪导出**：`GET /api/v1/tasks/{task_id}/export`（对应 MCP `get_task_export_info` / `export_results`）支持：
  * `verdict=FAIL,ERROR,lucky_pass`：先查 PG 窄表过滤目标 `execution_id`，再按需定向解压 `.json.zst`；
  * `include=summary,turns,tools,judge,raw`：默认省略极重原始 SSE 帧，按需裁剪 80%+ 体积；
  * `compress=gzip`：使用增量 `zlib.compressobj(wbits=16 + MAX_WBITS)` 边产出边压缩（`.jsonl.gz`），内存恒定 < 50 MB；
  * Excel / 多轮报告等同步重 CPU 导出统一包入 `asyncio.to_thread`。

---

## 第 5 章：四角色容器解耦、高并发流控与零停机热发布

### 5.1 同镜像四角色拆分架构

使用同一份后端镜像（非 root 用户 `billingqa`，UID/GID `10001`，生产根文件系统 `read_only: true`，共享挂载 `trace_data:/data/traces`，`ulimits.nofile: 65535`），通过 `docker-entrypoint.sh` 拆分为 4 类无状态职责角色：

| 服务角色 | 启动入口 | 核心职责与并发模型 | 健康探针与重启策略 |
| :--- | :--- | :--- | :--- |
| **`db-init`** | `init-db` | 使用 `billingqa` 迁移账号执行 `alembic upgrade head`、幂等创建 `billingqa_app` 与默认 3 域 6 项目种子 | 一次性初始化任务 |
| **`api`** | `api`（多 worker） | 仅提供 HTTP / WS / MCP 服务；**不跑进程内调度器**（`INLINE_WORKER_ENABLED=false`），支持 `--workers` 多进程并发 | HTTP `/health`；Nginx 蓝绿切换 |
| **`worker-qa` / `worker-dev`** | `worker` | 按 `WORKER_STAGE_FILTER=QA\|DEV` 物理隔离消费两类队列，避免开发大规模跑批挤占测试回归算力 | PID 1 存活探针；**`restart: on-failure`**（排空 `exit 0` 不自动拉起） |
| **`cron`** | `cron` | 专职运行定时计划调度、按项目 TTL 清理与孤儿租约回收（Redis 分布式锁防重）；Worker 队列模式下跳过 `adopt_interrupted_tasks` 防误杀在途长用例 | PID 1 存活探针 |

### 5.2 用例级抢占、心跳续租与双层流控

1. **解耦协同（R13）**：保留 `batch_task.run_token` / `run_lease_until` 协调批次与多轮推进；API 启动任务时批量写入 `status = 'QUEUED'` 的 `execution_record`（含冗余 `project_stage`）并向 Redis 发唤醒信号 `bqb:wake:{stage}`。
2. **原子抢占与 15s 动态续租**：Worker 使用 `FOR UPDATE SKIP LOCKED` 短事务认领用例，置为 `RUNNING`、`claimed_by_worker_id`、`lease_until = now() + 60s` 后立即提交释放连接，切入 `open_scoped_session(project_id)` 执行；运行期间后台协程每 15 秒续租 60 秒。
3. **硬超时与孤儿回收**：单用例硬超时 `case_hard_timeout_seconds = 1200`（超时收口为 `ERROR / HARD_TIMEOUT` 并保留已完成轮次 Trace）；`lease_until` 过期的孤儿记录在 `reclaim_count < 2` 时退回 `QUEUED`，超限则收口为 `ERROR / WORKER_LOST`。最后一条完成用例加行锁原子将 `BatchTask` 推进至 `COMPLETED`（或 `ABORTED`）。
4. **双层并发流控与连接池**：Redis Lua 原子计数器同时约束 `project.max_concurrency` 与 `environment_id` 级并发槽位；全局复用 `httpx.AsyncClient`（`max_connections=500, max_keepalive_connections=100`）。

### 5.3 长耗时用例“必达终态”零停机热发布协议（`release.sh`）

1. **前置检查与秒级元库备份**（因重型 Trace 已剥离至磁盘，PG 备份秒级完成）；
2. **前向兼容迁移**：运行 `db-init` 执行 `alembic upgrade head`；
3. **API 蓝绿切换**：拉起新版 `bqb-api-{TAG}` $\rightarrow$ `/health` 探活通过 $\rightarrow$ 刷新 Nginx `upstream_api.inc` 并 `nginx -s reload` $\rightarrow$ 优雅停止旧 API；
4. **Worker 并存软排空**：
   * 拉起新版 `bqb-worker-qa-{TAG}` 与 `bqb-worker-dev-{TAG}` 并确认心跳注册至 Redis（`bqb:workers:{id}`，`status=ACTIVE`）；
   * 调用 `POST /api/v1/ops/workers/drain-old` 将所有旧版 Worker 标记为 `DRAINING`；
   * 旧 Worker 立即停止抢占新用例，**不中断任何在途长耗时用例**，持续续租跑至终态、写库刷盘，待 `in_flight == 0` 时主动 `sys.exit(0)` 退场（配合 `restart: on-failure` 不被拉起）；
   * 发布脚本**不阻塞等待旧长用例完成**，清理历史已退出容器并更新 `cron` / `frontend` 后立即返回（预构建镜像实测临界路径 **16.6 秒**）。

---

## 第 6 章：全系统 6 条合法数据流转与 `DEV ↔ QA` 双向审批闭环

### 6.1 全系统合法数据流转全景图

```text
                       ┌────────────────────────────────────────────────┐
                       │           L1：全平台全局层 (PLATFORM)           │
                       │         通用底座模型 / 通用系统 Prompt           │
                       └───────────────────────┬────────────────────────┘
                                               │ ① Config Fork (向下派生)
                                               ▼
┌─────────────────────────┐  ② 双向共享/沉淀  ┌──────────────────────────┐
│  L3-DEV：开发团队空间    │◄────────────────►│  L2：Agent 业务域共享层  │
│    (ask-bill-dev)       │  Fork / Publish  │       (ask-bill)         │
│                         │                  │                          │
│ • DEV_WORKING 用例集     │                  │ • 业务口径 (Caliber)     │
│ • 个人/联调环境 + 密钥    │                  │ • 工具/数据源定义        │
│ • 纯净开发调用链 (.zst)   │                  │ • 领域 4 类 Prompt       │
│ • DEV 独有 Prompt 覆盖   │                  │ • 域级变更审计日志        │
│ • DEV 候选坏例池         │                  └────────────┬─────────────┘
└───┬────────▲────────▲───┘                               │ ① Config Fork
    │        │        │                                   ▼
    │        │        │  ③ QA → DEV 审批下发   ┌──────────────────────────┐
    │        │        └──────────────────────────┤  L3-QA：测试团队空间     │
    │        │           (QA 发起 → DEV 审批)     │    (ask-bill-qa)         │
    │        │                                   │                          │
    │        │  ⑤ Candidate Transfer (坏例转交)   │ • QA_BASELINE / GOLDEN   │
    │        └───────────────────────────────────┤ • 受控基准评测环境        │
    │                                            │ • 正式回归报告 (.zst)     │
    │  ④ DEV → QA 审批晋级 (4 门禁 + QA 审批)     │ • QA 独有 Prompt 覆盖     │
    └───────────────────────────────────────────►│ • QA 回归候选坏例池       │
       (DEV 发起 PASS 实证 → QA 审批合入)         └────────────┬─────────────┘
                                                              │ ⑥ 内部定级
                                                              ▼
                                                    [QA_GOLDEN 黄金集]
```

| 通道 | 名称 | 方向 | 核心载体 | 准入控制与落地动作 |
| :---: | :--- | :--- | :--- | :--- |
| **①** | **共享配置派生** *(Fork)* | `PLATFORM / DOMAIN` $\rightarrow$ `STAGE` | `PromptTemplate` | 默认沿用同 `code` 生成团队独有 `STAGE` 副本（记 `forked_from_id`），以最高优先级局部覆盖，原共享版无损 |
| **②** | **领域标准沉淀** *(Publish)* | `STAGE` $\rightarrow$ `DOMAIN` | `PromptTemplate` / L2 资产 | 仅平台管理员或同域 QA `OWNER/MAINTAINER` 可直接生效；若派生自同域 `DOMAIN` 则新增递增版本，写 `domain_id` 审计 |
| **③** | **测试下发用例给开发** | `QA` $\rightarrow$ `DEV` | `TestCase` + `Revision` + `GoldQuery` + 可选失败 `Trace` | 过 3 道前置体检（不强制 `PASS`）$\rightarrow$ **DEV `OWNER/MAINTAINER` 审批通过** $\rightarrow$ 合入 DEV（`DEV_WORKING` / `PULLED_FROM_QA`）并对齐血缘 |
| **④** | **开发晋级用例给测试** | `DEV` $\rightarrow$ `QA` | `TestCase` + `Revision` + `GoldQuery` + `PASS Trace` | 过 4 道硬门禁（强制 14 天内同版本 `PASS` 实证）$\rightarrow$ **QA `OWNER/MAINTAINER` 审批通过** $\rightarrow$ 合入 QA（`QA_BASELINE` / `PROMOTED_FROM_DEV`）并回写对齐 DEV 血缘 |
| **⑤** | **坏例挖掘与跨阶段转交** | `QA Candidate` $\rightarrow$ `DEV` | `CaseCandidate` $\rightarrow$ `QA_TO_DEV` 流转单 | QA 回归挖掘坏例一键转交生成 `QA_TO_DEV` 待审单（锁定原候选防重转），DEV 审批接收标记 `MINED_FROM_TRACE`，修复跑通后再经通道 ④ 晋级回 QA |
| **⑥** | **黄金集内部定级** | `QA_BASELINE` $\rightarrow$ `QA_GOLDEN` | `TestCase` | QA Maintainer 在 QA 空间打标沉淀发版阻断黄金集，写 `tier_changed` 审计 |

### 6.2 用例血缘与双向流转单模型设计

1. **`test_case` 血缘字段**：`lineage_key`（UUIDv4，同域配对锚点）、`upstream_case_id`、`upstream_revision_version`、`case_tier`（`DEV_WORKING` | `QA_BASELINE` | `QA_GOLDEN`）、`origin_type`（`MANUAL` | `PULLED_FROM_QA` | `PROMOTED_FROM_DEV` | `MINED_FROM_TRACE`）。
2. **`case_promotion` 双向流转单**：
   * 核心字段：`domain_id`、`direction`（`DEV_TO_QA` | `QA_TO_DEV`）、`source_project_id`、`target_project_id`、`source_case_id`（可空，兼容候选坏例直转）、`source_candidate_id`、`source_revision_version`、`source_snapshot`（提单瞬间固化不可变，含关联 `gold_query` 基准）、`target_case_id`、`action_type`（`CREATE` | `UPDATE`）、`status`（`GATE_FAILED` | `PENDING_REVIEW` | `APPROVED` | `CHANGES_REQUESTED` | `REJECTED` | `WITHDRAWN`）、`gate_report`、`evidence_snapshot`、`attached_trace_uid`。
   * 旧直写旁路收口：原 `POST /case-flow/pull` 与 `/sync-upstream` 禁用直写（返回 `400 DIRECT_*_DISABLED`），全系统跨空间快照写入唯一收口至 `services/case_flow/service.py`。

### 6.3 双向差异化门禁与关键安全闭环

* **`DEV_TO_QA` 四道硬门禁**：
  1. **Gate 1（契约完整性）**：按 `grading_mode` / `case_type` 校验输入、预期答案、契约/规则必填项。
  2. **Gate 2（模板与规则自检）**：Jinja 语法与规则结构静态校验；若引用 DEV 独有 `STAGE` Prompt，检查 QA 空间按 `STAGE > DOMAIN > PLATFORM` 是否可解析到同名模板（不可解析则阻断，可解析则输出对齐预警 `warnings`）。
  3. **Gate 3（开发执行实证）**：强制近 14 天内同 `case_version` 至少存在 1 条 `status == "PASS"` 记录并固化 `trace_uid` 与评分摘要至 `evidence_snapshot`。
  4. **Gate 4（血缘、查重与基线冲突保护）**：按 `lineage_key` 判定 `CREATE`/`UPDATE`；`CREATE` 场景拦阻 `dedupe_hash` 精确重复及 `code` 撞名（并做相似检索预警）；`UPDATE` 场景记录 `target_version_at_submit`，审批时若目标基线已演进则抛 `409 Conflict` 防覆盖。
* **`QA_TO_DEV` 三道前置体检**：
  1. **Gate 1（契约与域资产完整性）**：校验基础契约及引用 `DOMAIN` 口径/工具可用性。
  2. **Gate 2（环境与模板对齐预检）**：检查目标 DEV 空间是否存在同名调测环境与模板，缺失时以 `warnings` 提醒但不阻断。
  3. **Gate 3（血缘与本地冲突 Diff）**：识别 `CREATE`/`UPDATE`，自动产出 `QA 新版 vs DEV 本地版` 字段级 Diff 供开发审批决定覆盖或退回；**不要求 `PASS`**，支持附带 QA 失败 `attached_trace_uid`。
* **双边审批防线与完整交互闭环**：
  * **严禁自批**：审批（`approve` / `request-changes` / `reject`）强校验 `current_project.id == promotion.target_project_id` 且操作人在目标项目具备 `PROJECT_OWNER / PROJECT_MAINTAINER`（或 `is_admin`），否则 `403`。
  * **完整生命周期收口规范**（v2.2.0 终审收口要求）：
    * **受控只读 Trace 证据代理**：`GET /api/v1/case-flow/promotions/{id}/evidence-trace`，校验审批人有权查看该流转单后，后端受控定向回读该单据绑定的 `trace_uid`（解决审批人查看对侧 Trace 触发 RLS 与目录前缀双拦截的悖论）；
    * **发起方撤回与防重提**：支持 `POST /promotions/{id}/withdraw`（置为 `WITHDRAWN`），并对同源待审单做 `409` 去重校验；
    * **候选坏例状态联动**：转交后锁定原 `CaseCandidate` 状态防止重复转交或双头转正，若退回/拒绝则自动恢复待处理态；
    * **开发侧主动拉取申请**：保留 DEV 只读预览 QA 基线列表，支持 DEV 选定用例发起拉取/同步申请进入 QA 审批确认后落库。

---

## 第 7 章：L2 核心资产专题设计（4 类 Prompt 与动态环境变量绑定）

### 7.1 四大类 Prompt 全覆盖与三级逐层加载优先级

全平台统一覆盖全部 4 类 Prompt 资产（对应真实代码枚举）：
1. **用户模拟器**：`USER_SIMULATOR`
2. **LLM 裁判**：`LLM_JUDGE`
3. **失败追问自检**：`SELF_CHECK`
4. **用例辅助编写**：`CASE_AUTHOR`

**统一优先级公式**：任意团队在按编码（`code`/`key`）或按类型解析默认 L2 资产时，严格按以下顺序逐层命中（数值越小优先级越高）：

$$\text{当前团队独有 } (\texttt{STAGE}) \;\succ\; \text{Agent 领域共享 } (\texttt{DOMAIN}) \;\succ\; \text{全平台全局 } (\texttt{PLATFORM})$$

* 在 `core/asset_scope.py` 收口统一解析器：`resolve_l2_by_code`、`resolve_l2_map_by_codes`（消除批量导入 N+1 查询）、`resolve_default_prompt_by_type`。
* **全仓防崩溃铁律**：所有按 `code`/`key` 解析引用资产的路径（引擎上下文 `context.py`、裁判 `judge.py`、自检 `self_check.py`、辅助编写 `author/service.py`、模型注册 `registry.py`、JSON/Excel 导入与名称绑定 `case_json.py` / `excel.py` / `name_binding.py`）必须统一走上述解析器，严禁裸 `.scalar_one_or_none()` 导致多层级同 `code` 并存时抛出 `MultipleResultsFound`（500）。

### 7.2 分类加载策略与 Fork ↔ Publish 双向生命周期

为同时兼顾**评测基线 100% 可复现**与**交互工具开箱即用**，4 类 Prompt 采用分类加载：

| 分类 | 包含类型 | 加载与绑定机制 |
| :--- | :--- | :--- |
| **A. 用例契约绑定型** | `USER_SIMULATOR`、`LLM_JUDGE` | 用例落库时绑定**精确 `template_id`**（杜绝他人新建同名模板导致基线静默漂移）；仅在加载默认模板、批量导入按 `code` 绑定、以及跨阶段流转重映射时触发 `STAGE > DOMAIN > PLATFORM` 解析。 |
| **B. 交互分析工具型** | `SELF_CHECK`、`CASE_AUTHOR` | 不绑死于用例；通过 `GET /api/v1/prompts/resolve-default?template_type=...` 动态默认命中当前团队最高优先级模板，弹窗下拉同时展示全部可见层级模板及 `ScopeBadge` 供手动切换对比。 |

**双向生命周期闭环（`prompt_template.forked_from_id`）**：
* **向下派生（`POST /api/v1/prompts/{id}/fork`）**：任意团队成员可将可见的 `PLATFORM` 或 `DOMAIN` 模板一键派生为本团队 `STAGE` 独有副本（`project_id = project.id, domain_id = None, forked_from_id = source.id`），默认沿用源 `code` 实现本团队最高优先级局部覆盖（同团队同 `code` 重复派生返回 `409`）。
* **向上沉淀（`POST /api/v1/prompts/{id}/publish-to-domain`）**：
  * 仅支持 `STAGE` 模板向上发布至 `DOMAIN` 共享层；若 `forked_from_id` 指向同域 `DOMAIN` 模板（或显式 `overwrite_existing=true`），则在原共享模板上递增新版本（`version + 1`），否则新建 `DOMAIN` 模板，并写 `domain_id` 域级审计；
  * **防死锁协作机制**：为避免“DEV 改不了 `DOMAIN`、QA 在 QA 空间看不到 DEV `STAGE` 模板”的权限死锁，允许具备同域 QA `OWNER/MAINTAINER` 权限的负责人切入 DEV 空间只读查看并一键采纳发布该 DEV 调优模板至 `DOMAIN`，同时支持 DEV 发起「请求发布至域共享」通知提醒 QA 采纳。

### 7.3 `DataSource` & `Capability` 动态环境变量绑定与密钥脱敏

* **逻辑共享 + 参数动态渲染（`services/capability/placeholders.py`）**：
  * `DataSource` 的 `endpoint` / 鉴权 Header 与 `Capability` 的 `query_text` / 模板参数存放在 `DOMAIN` 共享层，支持 `{{VAR_NAME}}` 占位符；
  * 执行期（单测、批量跑测及管理页「测试连接 / 试运行」选择 `environment_id`）调用 `render_env_placeholders(value, env_vars)` 从当前阶段选中 `Environment` 的 `EnvironmentVariable` 动态渲染真实连接参数与密钥。
* **全链路密钥脱敏红线（`redact_secrets`）**：
  * 标记 `is_secret=True` 的环境变量值进入执行上下文 `current_secret_values_var`；
  * 落盘 `.json.zst` Trace、写入 PG 热列（`turn_trace.final_answer[:1000]`、`execution_record.error_message`）及返回接口响应前统一替换为 `***REDACTED***`；
  * 工程护栏：对全文替换设定最小密钥长度阈值（如 `len >= 4`），防止调试期极短占位密钥破坏正常 JSON/SQL 文本。

---

## 第 8 章：Vue 3 前端租户化与核心交互设计

1. **状态管理与路由契约**：
   * `frontend/src/stores/workspace.ts`（Pinia）管理 `domains`、`projects`、`currentProject`、`currentProjectPermissions`，记忆最近访问项目于 `localStorage`。
   * 业务路由收拢于 `/p/:projectCode/...`（显式声明 `path: 'dashboard'` 并为 `/p/:projectCode` 配默认重定向，防路由死循环），平台管理收拢于 `/admin/...`。
   * `frontend/src/api/client.ts` 自动对业务接口注入 `X-Project-Id`；`useTaskEventStream.ts` 随当前项目切换自动重连 `/ws/tasks?project_id=...`。
2. **Project Switcher 与安全降级**：`AppShell.vue` 顶栏按 `AgentDomain` 分组展示可见项目与 `DEV`/`QA` 徽标；在某资源详情页（如 `/p/ask-bill-dev/cases/{id}`）切换项目时平滑回退至目标项目列表页，杜绝跨租户 404。
3. **公共组件与关键页面**：
   * `ScopeBadge.vue` / `ScopeSelect.vue`：统一渲染「平台共享 / 业务域共享 / 仅本阶段」徽标与按非对称权限过滤的作用域选择器。
   * `PromotionsView.vue` & `AppShell.vue`：DEV 与 QA 双阶段均展示「用例流转」菜单（带 `?box=incoming&status=PENDING_REVIEW` 待审徽标），支持「待我审批 / 我发起的」双视角、方向徽标、门禁报告、Snapshot Diff、内嵌附带 Trace 证据查看及批准/退回/拒绝/撤回操作。
   * `CasesView.vue` / `CaseDetailView.vue`：统一移除旧直写同步调用；DEV 支持「申请晋级到测试」与「拉取/同步申请」，QA 支持「下发用例给开发」与「标记黄金集」。
   * `PromptsView.vue` / `PromptAssetCenter.vue` 及自检/辅助编写弹窗：支持 4 类 Prompt 三级展示、一键 Fork、Publish 至域共享与默认模板自动选中。
   * `OpsView.vue` / `TraceView.vue`：展示 Worker 算力池状态（`ACTIVE`/`DRAINING`/`in_flight`）与手动排空、按业务域 + 团队分组的 Trace 磁盘占用与 TTL 卡片、候选池「转交开发调试」、`DataSource`/`Capability` 带环境选择的试跑，以及 `trace_expired` 温和降级提示。

---

## 第 9 章：生产部署基线、验收矩阵与演进边界

### 9.1 生产安全配置基线（`.env.docker`）

```text
APP_ENV=prod
SECRET_KEY=<32位以上强随机密钥>
POSTGRES_USER=billingqa
DB_APP_USER=billingqa_app
DB_APP_PASSWORD=<强密码>
INLINE_WORKER_ENABLED=false
DEFAULT_PROJECT_CODE=
MCP_ALLOW_DEV_BYPASS=false
ENFORCE_RLS_RUNTIME_CHECK=true
TRACE_STORAGE_DIR=/data/traces
TRACE_ZSTD_LEVEL=3
TRACE_INLINE_FALLBACK=true
DEV_ENV_ARCHIVE_DAYS=14
```

### 9.2 全链路验收标准矩阵

| 验收维度 | 必过验证命令与核心硬断言 |
| :--- | :--- |
| **数据库迁移与双角色** | `python -m billing_qa.db.init_db` 幂等通过；`pg_roles` 核实 `billingqa_app` 满足 `rolsuper=f` 且 `rolbypassrls=f`；32 张表与 3 域 6 项目就绪 |
| **PG RLS 与三级作用域** | `pytest -q -m postgres_rls tests/test_tenant_isolation.py tests/test_domain_asset_scope.py` 全绿；覆盖无上下文零行、跨 commit 重放、跨域零行、L2 三级互斥与非对称 `DOMAIN` 写权 |
| **Trace 团队分治与降级** | `pytest -q tests/test_trace_storage.py` 全绿；验证 `{domain}/{stage}/p_{id}` 独立落盘、魔数 `28b52ffd`、`case_snapshot` SQL 真 `NULL`、DEV 过期删盘不影响 QA 且返回 `trace_expired=True` |
| **双向审批与零停机排空** | `pytest -q tests/test_case_flow_promotion.py tests/test_worker_claim_and_drain.py` 全绿；验证双方向防自批 403、Gate 3 仅认 `PASS`、长耗时任务发版 0 `ABORTED` 且旧 Worker `exit 0` |
| **全量回归与构建** | `pytest -q` 全绿、`ruff check .` 零告警、`cd frontend && npm run build`（`vue-tsc --noEmit && vite build`）通过、`bash -n deploy/scripts/release.sh` 通过 |
| **真实容器增量 E2E** | 腾讯云四角色集群（不带 `--demo`，CI 预构建镜像发布 < 20s）实测双账号切换、PAT 流式 `.jsonl.gz` 导出、零停机发版、双向审批与附带 Trace 查看 |

### 9.3 已知边界与后续扩展路径

1. **单宿主机 vs 多宿主机 Trace 共享存储**：当前单台云主机通过 Docker 命名卷 `trace_data:/data/traces` 实现零中间件高吞吐落盘；未来若需将 `worker-qa`/`worker-dev` 横向扩容至多台宿主机，将 `trace_data` 切换挂载至腾讯云 CFS（NFS）即可无缝扩展，应用代码零改造。
2. **PG RLS 纵深加固（可选演进）**：当前 `DOMAIN` 非对称写权限已在应用层 `core/asset_scope.py` 强制收口；后续可在 `set_config` 注入 `app.current_project_stage` 进一步将非对称写策略下沉至 PostgreSQL RLS 策略层形成双保险。
3. **删任务/删项目的磁盘即时回收（可选演进）**：当前过期文件由按项目独立 TTL 清理任务兜底回收；后续可在物理删除任务或项目接口中增加异步 `unlink` 加速磁盘空间即时释放。
---

## 附录：Phase 5 当前落地状态（2026-12-03）

- 当前版本：`v2.3.0`
- 当前提交：`4b70873`
- 迁移 head：`c1a2b3d4e5f6`
- 运行地址：`http://42.192.113.96/`

已落地能力：

- L2 三级共享资产：`PLATFORM / DOMAIN / STAGE`，按 `STAGE > DOMAIN > PLATFORM` 就近解析。
- `DOMAIN` 非对称写权：平台管理员或同域 QA `PROJECT_OWNER` / `PROJECT_MAINTAINER`。
- 四类 Prompt：`USER_SIMULATOR / LLM_JUDGE / CASE_AUTHOR / SELF_CHECK`。
- DEV ↔ QA 双向流转：门禁、审批、撤回、防重、防自批、附带 Trace 代理查看。
- Trace 团队物理分治：`{domain}/{stage}/p_{project_id}/...`，DEV / QA 独立 TTL。
- 审计：项目 + 业务域 + 平台级可见；管理员支持 `scope=all`。
- 容器发布：API 蓝绿 + Worker 软排空 + Nginx upstream 原子切换。

当前验收：

```text
pytest -q → 711 passed
ruff check . → All checks passed
npm run build → 通过
```

> 详细状态与文档索引见 `docs/CURRENT_PROJECT_STATUS.md`。
