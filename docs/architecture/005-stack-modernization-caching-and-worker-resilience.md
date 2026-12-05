---
doc_id: ARCH-005
title: 底层技术栈升级、精准多租户读缓存、多 Worker 加固与云原生高可用架构设计
status: Proposed
version: 1.2.1
created: 2026-12-05
updated: 2026-12-05
scope: Infrastructure / PostgreSQL 18 / Valkey 9 / Python 3.14 / Nginx 1.30 / Vite 8 / Read Cache / Multi-Worker Queue / Cloud-Native K8s HA
---

# ARCH-005：底层技术栈升级、精准多租户读缓存、多 Worker 加固与云原生高可用架构设计

> **前置依赖**：本文档基于 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md)（三层 RBAC、8 类资产协作与三类 MCP 令牌）与 [`ARCH-002`](002-multi-tenant-and-container-architecture.md)（PostgreSQL 事务级 RLS、Trace 冷热分治与五类进程蓝绿发布）构建，计划在 `ARCH-001` 实施并审计验收通过后分期落地。
> **设计原则**：零新增重型中间件、零破坏现有多租户安全红线、所有优化均附带可自动化验证的故障注入与跨租户隔离用例。

---

## 1. 背景、目标与非目标

### 1.1 背景与三大核心痛点

随着平台进化为面向多业务域的通用对话式 AI Agent 评测与质量治理平台，在规模化多租户、多 Worker 容器集群运行场景下暴露出三类底层工程短板：

1. **底层技术栈声明滞后于业界主流与本地实装**：
   - 容器基线仍停留在 `postgres:16-alpine`、`redis:7-alpine`、`python:3.12-slim`、`nginx:1.27-alpine`（已 EOL）、`node:22-alpine`、`Vite 5.4` + `Tailwind CSS 3.4` + `ECharts 5.5`；
   - 本地开发与验证已跑在 `Python 3.14` / `TypeScript 5.9` / `redis-py 8.2`，存在本地与生产基线漂移；同时错失了 PostgreSQL 18（`TidStore` VACUUM、原生 AIO、B-Tree Skip Scan、`uuidv7()`）、Valkey 9（BSD 开源协议 + 异步多线程 I/O + 无 Fork 快照与低内存哈希表）、Nginx 1.30 及 Vite 8（Rolldown）+ Tailwind v4（Oxide）带来的全面性能与安全红利。
2. **缺少受控的多租户数据读缓存层**：
   - 现有 Redis 仅承担**控制面职责**（任务状态标志、ZSET 并发槽位、QPS 令牌桶、JWT 黑名单、EventBus）；
   - 三层 RBAC 每次 HTTP/MCP/WS 请求均需多表穿透 PG 校验成员与权限，高并发批量执行时每条用例重复解析 L2 共享资产（`STAGE > DOMAIN > PLATFORM`），大盘与多领域总览页频繁触发跨表统计聚合，PG 读负载缺乏有效缓冲。
3. **多 Worker 容器高并发与故障接管存在 3 处代码级深水隐患**：
   - **接管脏轨迹残留**：[`executor.py`](../../backend/billing_qa/services/engine/executor.py) 接管被回收的 `execution_id` 时未清空旧 Worker 遗留的尾部 `TurnTrace` / `JudgeResult` / `FactResult` 与冷盘 Trace 文件，若新 Worker 提前结束会残留死掉 Worker 的尾部轮次；
   - **`renew_lease` 缺少 `reclaim_count` 围栏**：[`queue.py`](../../backend/billing_qa/services/engine/queue.py) 的 `renew_lease()` 仅按 `claimed_by_worker_id == worker_id` 续租，若同 ID Worker 假死恢复或重建后重领同一行，旧协程会误续新代际租约；
   - **紧配额多 Worker 软抢占写放大与槽位丢失无分级策略**：`claim_batch()` 在检查 Redis 槽位前先将最多 `max(limit * 4, 8)` 行提交为 `RUNNING` 再回滚为 `QUEUED`，高并发下放大 PG 写锁、WAL 与 MVCC 膨胀；且 `_renew_loop()` 遇到 Redis 槽位持续丢失时仅打日志不分级熔断。

### 1.2 核心目标（Goals）

1. **底座代际一次升级到位**：面向全新环境重部署场景，将全栈生产底座一步到位升级至 **PostgreSQL 18（`postgres:18-alpine`）+ Valkey 9（`valkey/valkey:9-alpine`）+ Python 3.14（`python:3.14-slim`）+ Nginx 1.30（`nginx-unprivileged:1.30-alpine`）+ Node 26 Active LTS + Vite 8 + Tailwind CSS v4 + ECharts 6 + TypeScript 5.9**。
2. **零新增中间件的精准多租户读缓存**：直接复用 Valkey 9 建立 `ReadCache` 抽象，仅针对「三层 RBAC 权限快照」「L2 共享资产解析」「大盘与多领域统计聚合」「Worker 进程内只读微缓存」四类高读低写热点做缓存，采用 **Epoch 版本号 O(1) 主动失效 + 短 TTL 兜底 + 强租户命名空间 + 零明文密钥**。
3. **多 Worker 并发抢占与故障接管 100% 闭环**：根治接管残留脏轨迹、`renew_lease` 跨代际围栏缺失、紧配额软抢占写放大与槽位丢失策略，并补齐幂等请求变量 `idempotency_key` 与多 Worker 故障注入自动化测试套件。
4. **云原生与多可用区高可用（Cloud-Native & Multi-AZ HA）完整落地**：通过配置开关做到「单机 Docker Compose 零额外依赖默认运行，云原生 K8s 一键开启全链路无单点高可用」——完整交付 `TraceStorageBackend`（`LOCAL_POSIX` + `S3_OBJECT`）、`/health/live` & `/health/ready` 探针分离与优雅摘流、`EventBus` 自动重连、PgBouncer 事务池化与可选只读副本分流（`DATABASE_READ_URL`）、Valkey 9 Sentinel/Cluster + Sharded Pub/Sub 适配、JSON 日志与 Prometheus `/metrics`，以及标准 `deploy/k8s/` Kustomize 编排基线（含 `cron` 双副本热备、HPA/KEDA 与 PDB）。

### 1.3 非目标（Non-Goals）

- **不引入重型消息队列或独立缓存中间件**：严禁引入 Kafka、RabbitMQ、Celery 或 Memcached，继续坚持「仅 PostgreSQL + Valkey/Redis」的极简高可靠运维哲学。
- **暂不升级 `mcp` SDK 至 2.x**：`mcp 2.x` 将 `FastMCP` 改名为 `MCPServer` 且 API 破坏性变更，本阶段保持 `mcp>=1.20.0,<2.0.0` 稳定基线。
- **不对强一致状态机与门禁表加缓存**：`ExecutionRecord` 队列状态/租约、`BatchTask.control_state`、`CasePromotion` 流转审批、`GoldQuery` 取证核验与 JWT/PAT 吊销黑名单必须强一致直连底层。
- **不放宽任何 `ARCH-001` / `ARCH-002` 安全红线**：缓存命中绝不能绕过三层 RBAC、PG `FORCE RLS` 或字段级密钥隔离。

---

## 2. 总体架构全景图

```mermaid
flowchart TB
    subgraph Client["前端与外部集成（Node 26 LTS · Vite 8 · Tailwind v4 · TS 5.9 · ECharts 6）"]
        SPA["多租户 SPA 浏览器"]
        MCP["MCP Client / CI (bqb_pat_* / bqb_adm_*)"]
    end

    subgraph Edge["边缘代理（Nginx 1.30-alpine 非 root）"]
        NGX["SPA + /api/* + /ws/* + /mcp\nupstream_api.inc 蓝绿热切"]
    end

    subgraph App["无状态应用层（Python 3.14-slim · UID 10001）"]
        API["api 进程群\nRBAC 缓存读 + 写后 Epoch 失效"]
        WKR["worker-qa / worker-dev 算力池\n槽位余量预检 -> SKIP LOCKED\n(worker_id, reclaim_count) 全链路围栏\n接管清场 Reset + 5s 本地微缓存"]
        CRON["cron 进程\n定时入队 + 孤儿回收 + TTL 清理"]
    end

    subgraph Valkey["Valkey 9（控制面 + 精准只读缓存 · AOF 持久化）"]
        CP["控制面\nZSET 三层并发槽位 · QPS 令牌桶\nJWT/PAT 吊销 · EventBus"]
        RC["ReadCache 精准读缓存\nauthz 权限快照 (60s)\nL2 资产密文/元数据 (120s)\nstats/domains 聚合 (30s)\nEpoch 版本号 O(1) 失效"]
    end

    subgraph PG["PostgreSQL 18（低权限账号 + 事务级 FORCE RLS）"]
        DB[("35 张物理表\n原生 AIO · B-Tree Skip Scan\nTidStore VACUUM · 原生 uuidv7()")]
    end

    SPA & MCP --> NGX --> API
    API <--> RC
    API & WKR & CRON <--> CP
    WKR <--> RC
    API & WKR & CRON -- "billingqa_app (NOBYPASSRLS)" --> DB
```

---

## 3. 支柱一：底层组件与技术栈现代化升级设计

### 3.1 目标版本矩阵与选型理由

| 层级 | 组件 | 现状基线 | 目标版本（一次做到位） | 核心收益 | 兼容性与改动范围 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **数据库** | PostgreSQL | `postgres:16-alpine` | **`postgres:18-alpine`** | 直接一步到位吃满 PG 18 全部内核红利：原生异步 I/O（AIO）、B-Tree Skip Scan（大幅优化多租户复合索引查询）、`TidStore` VACUUM 重写（大幅缓解 `execution_record` 高频更新膨胀）、默认开启页校验和（data checksums）以及原生时间有序 `uuidv7()`（优化 `trace_uid` 写入局部性）。 | 全新环境重部署无存量数据卷包袱；**关键变更**：`postgres:18+` 官方镜像卷挂载点变更为 `/var/lib/postgresql`（详见 3.2 节）；`asyncpg>=0.30` / `psycopg>=3.2` / SQLAlchemy 2.0 均兼容。 |
| **缓存/控制面** | Redis → Valkey | `redis:7-alpine` | **`valkey/valkey:9-alpine`**（兼容托管 Redis 8） | Linux 基金会 BSD 开源协议（无商业许可风险）；Valkey 9 具备异步多线程 I/O、低内存重写哈希表、Path Hash 与无 Fork 快照能力，高并发 ZSET 槽位/Lua/EventBus 吞吐与尾延迟大幅优化。 | `redis-py 8.x` 协议 100% 兼容；更新 `docker-compose.yml` 与 `deploy/compose/docker-compose.prod.yml` 镜像与命令（`valkey-server` / `valkey-cli`），全量回归全部 Lua 脚本。 |
| **后端运行时** | Python | `python:3.12-slim`（`>=3.11`） | **`python:3.14-slim`** | 与本机 `Python 3.14.3` 验证环境 1:1 对齐，彻底消除本地/生产漂移；标准库原生内置 `uuid.uuid7()`（零三方依赖直配 PG 18）、更好排障堆栈与更高执行效率。 | 更新 `backend/Dockerfile` 两阶段基础镜像与 `pyproject.toml`（`requires-python = ">=3.14"`、`ruff target-version = "py314"`），收紧依赖最低版本下界；`mcp` 暂保持 `1.x`。 |
| **反代网关** | Nginx | `nginx-unprivileged:1.27-alpine`（EOL） | **`nginx-unprivileged:1.30-alpine`** | 彻底告别已 EOL 的 `1.27/1.28/1.29` 分支，对齐当前最新稳定安全基线。 | 更新 `frontend/Dockerfile`，现有 `default.conf.template` 与 `upstream_api.inc` 蓝绿热切零改动。 |
| **前端构建与运行时** | Node / Vite / TS / Vue / ECharts | Node 22 / Vite 5.4 / TS 5.6 / Vue 3.5 / ECharts 5.5 | **Node 26 Active LTS / Vite 8 / TS 5.9 / Vue 3.5 / ECharts 6** | Vite 8 集成 Rust Rolldown 打包器构建与冷启暴快；ECharts 6 新一代主题与坐标系；Node 26 Active LTS 长期安全维护。 | 更新 `frontend/Dockerfile`（`node:26-alpine`）与 `frontend/package.json`，确认 ECharts 6 图表配色与 Option 兼容，通过 `typecheck && build && test:e2e`。 |
| **前端样式引擎** | Tailwind CSS | `tailwindcss 3.4` + `postcss` + `autoprefixer` | **Tailwind CSS v4** | Rust Oxide 引擎全量构建提速 5×、增量提速 100×，内置 Lightning CSS 省去独立 PostCSS/Autoprefixer。 | 配置由 `tailwind.config.js` 迁至 CSS-first `@theme`；在 Phase 4 执行独立视觉回归与 Playwright E2E 验证后收口。 |

### 3.2 PostgreSQL 18 全新部署配置与关键变更规范

鉴于目标环境采用**全新重部署**，直接启用 `postgres:18-alpine`，无需保留历史 PG 16 数据卷，但必须在编排与代码中落实以下 PG 18 专属适配：

1. **官方镜像数据卷路径变更（必改，否则 PG 18 容器拒绝启动）**：
   - 自 PostgreSQL 18 官方 Docker 镜像起，数据目录改由 `PGDATA=/var/lib/postgresql/18/docker` 管理，**卷挂载点必须从旧的 `pg_data:/var/lib/postgresql/data` 改为 `pg_data:/var/lib/postgresql`**（同步更新 `docker-compose.yml` 与 `GUIDE-003`）。
2. **启用 PG 18 原生特性**：
   - 默认受益于 PG 18 原生异步 I/O（`io_method=worker`，容器默认生效，无需特权 `CAP_SYS_ADMIN`/`io_uring` 即可与 `cap_drop: ALL` 完美共存）与默认开启的数据页校验和（`data_checksums=on`）；
   - 新写入 `ExecutionRecord.trace_uid` 统一由应用侧 Python 3.14 标准库 `uuid.uuid7()` 生成（替代 [`executor.py`](../../backend/billing_qa/services/engine/executor.py)、[`queue.py`](../../backend/billing_qa/services/engine/queue.py)、[`scheduler.py`](../../backend/billing_qa/services/engine/scheduler.py) 现有随机 `uuid.uuid4()`，仍存 `String(36)`，零 Schema 变更，消除随机 UUIDv4 带来的 B-Tree 页分裂；不使用 PG 18 SQL `uuidv7()` 默认表达式，从而保持本地开发/CI PG 16 与生产 PG 18 双环境 100% 一致）。
3. **双角色与 RLS 校验**：
   - `db-init` 照常执行 `alembic upgrade head` 并幂等初始化表所有者 `billingqa` 与低权限运行时账号 `billingqa_app`（`NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`）；
   - 应用启动期 `verify_rls_runtime_role()` 熔断检查与 `test_tenant_isolation.py` 真实 PG 18 RLS 回归全量通过。
4. **如有历史环境数据导入需求（可选）**：
   - 通过旧库 `./deploy/scripts/backup-db.sh backup` 导出 `-Fc` 逻辑备份，再在新 PG 18 实例执行 `pg_restore` + `VACUUM ANALYZE;` 即可无损导入，严禁直接复用旧版物理数据目录。

### 3.3 Valkey 9 编排对齐规范

在 [`docker-compose.yml`](../../docker-compose.yml) 与 [`deploy/compose/docker-compose.prod.yml`](../../deploy/compose/docker-compose.prod.yml) 中：

- **保持服务键名为 `redis` 与数据卷 `redis_data`**（确保与 `deploy/scripts/release.sh`、`deploy/compose/docker-compose.external-db.yml`、`backup-db.sh` 100% 向后兼容），镜像改为变量可配：`CACHE_IMAGE=${CACHE_IMAGE:-valkey/valkey:9-alpine}`（兼容企业内部采用外部托管 Redis 8 或 Valkey）；
- 在 `docker-compose.yml` 与 `deploy/compose/docker-compose.prod.yml` 两处同步将启动命令保持 AOF 持久化与强口令检查：`valkey-server --appendonly yes --appendfsync everysec --dir /data --requirepass "$${REDISCLI_AUTH}"`；
- 健康检查切换为 `valkey-cli ping`，并在 CI 中针对真实 Valkey 9 容器执行 `control_store.py` 全部 Lua 脚本（含新增 `_AVAILABLE_SLOTS_SCRIPT`）原子性回归。

---

## 4. 支柱二：精准多租户只读缓存层设计

### 4.1 架构红线（不可突破）

| 红线维度 | 强制规范 |
| :--- | :--- |
| **零新增中间件** | 缓存客户端直接复用 `control_store` 维护的 Valkey/Redis 连接池，不新增第二套外部存储。 |
| **强租户命名空间** | 业务缓存 Key **必须显式嵌入 `p_{project_id}` 或 `d_{domain_id}`**（仅跨项目按用户视角聚合的 `domains_overview` 强制嵌入 `u_{user_id}` 并附带成员权限 Epoch，禁止无租户/无用户归属的全局业务 Key）。 |
| **零明文密钥落缓存** | `ModelConfig.api_key_encrypted` / `ModelConfig.serve_password_encrypted`、`DataSource.auth_config`（应用层加密字典）、`EnvironmentVariable.value_encrypted` / `Environment.basic_auth` 敏感字段**严禁以明文形式写入缓存**；L2 缓存仅存脱敏/密文态标量字段，真正发起调用前才在内存中由 `decrypt_secret()` 解密。 |
| **不绕过安全校验** | 缓存层仅替代只读 DB 查询，**绝不跳过** `token_version` 核验、JWT JTI 黑名单、PAT 实时吊销状态或 `assert_environment_access()` 对象级守卫。 |
| **Fail-Open 降级** | 读缓存遇 Valkey/Redis 瞬断、超时或反序列化异常时，记录 `cache_error` 计数并**透明回源 PG**，绝不因缓存故障导致业务请求 500；写后失效失败时依赖短 TTL 自动收敛。 |
| **O(1) Epoch 失效** | 严禁在生产调用 `KEYS *` 或全量 `SCAN` 删缓存！采用**轻量版本号（Epoch Counter）拼接进 Key**，变更时仅执行一次 `INCR` 即可令整组关联缓存 O(1) 瞬间失效。 |

### 4.2 统一缓存抽象（`billing_qa/core/cache.py`）

新增轻量模块 `billing_qa/core/cache.py`，提供 `ReadCache` 单例：

```python
class ReadCache:
    async def get_json(self, key: str) -> Any | None: ...
    async def set_json(self, key: str, value: Any, *, ttl: int) -> None: ...
    async def get_or_load(
        self,
        key: str,
        loader: Callable[[], Awaitable[T]],
        *,
        ttl: int,
        singleflight: bool = False,
    ) -> T: ...
    async def get_epoch(self, scope: str, target_id: int | str) -> int: ...
    async def bump_epoch(self, scope: str, target_id: int | str) -> int: ...
    def stats_snapshot(self) -> dict[str, Any]: ...  # hits / misses / errors / hit_ratio
```

- **单飞防击穿（Singleflight）**：对大盘统计等重查询，支持基于 `SET {key}:lock 1 NX PX 5000` 的短时互斥防缓存雪崩；未抢到锁的并发读短暂退避 `50ms` 重查缓存，超时则直接回源 PG。
- **本地无 Redis 模式**：`CACHE_ENABLED=false` 或 `control_store.using_redis == False` 时，自动直穿 PG，不引入多进程不一致的进程内持久化缓存。

### 4.3 四大精准缓存域与精确失效矩阵

#### 域 1：三层 RBAC 有效权限与工作空间快照（最高频热路径）

- **切入点**：[`core/project_scope.py`](../../backend/billing_qa/core/project_scope.py)（`resolve_project_for_user`）与 [`core/asset_scope.py`](../../backend/billing_qa/core/asset_scope.py)（`can_manage_domain_assets`）。
- **Epoch 组合**：
  - `eu = get_epoch("u", user_id)`（用户角色/状态/成员关系变更时 `INCR`）
  - `ep = get_epoch("p", project_id)`（项目停用/配置/成员批量变更时 `INCR`）
  - `ed = get_epoch("d", domain_id)`（域停用/域成员变更时 `INCR`）
  - `er = get_epoch("roles", "global")`（任意角色权限编辑/停用时 `INCR`）
- **Cache Key**：`{prefix}cache:authz:u{user_id}:p{project_id}:v{eu}.{ep}.{ed}.{er}`
- **TTL**：`60s`（`CACHE_AUTHZ_TTL_SECONDS`）
- **缓存载荷**：
  ```json
  {
    "project": {"id": 2, "code": "ask-bill-qa", "stage": "QA", "domain_id": 1, "domain_code": "ask-bill", "is_active": true},
    "domain_active": true,
    "permissions": ["case:read", "case:write", "..."],
    "can_write_domain": true
  }
  ```
- **安全校验顺序（不可颠倒）**：
  1. `get_current_user()` 仍实时核验 JWT 签名、JTI 黑名单、账号 `status == ACTIVE` 与 `token_version`（或 PAT 哈希/未吊销/未过期）；
  2. 命中权限快照后，若当前为 `PROJECT`/`USER`/`GLOBAL` 令牌，仍在内存中按 `cached_permissions ∩ token.scopes` 动态交集收敛；
  3. 无论是否命中缓存，**每次请求仍必须执行 `apply_rls_context()` 写入 PostgreSQL 事务级 4-GUC**，保证数据库内核 RLS 零绕过。
- **主动失效钩子**：

  | 写操作入口 | 触发的 `bump_epoch` |
  | :--- | :--- |
  | 用户停用/启用/锁定/分配平台角色（`api/v1/users.py`） | `bump_epoch("u", user_id)` |
  | 项目成员增改删、入项申请审批通过、邀请码兑换（`api/v1/workspaces.py`） | `bump_epoch("u", user_id)` |
  | 业务域成员增改删、一键晋升 `DOMAIN_OWNER`（`api/v1/workspaces.py` / `users.py`） | `bump_epoch("u", user_id)` + `bump_epoch("d", domain_id)` |
  | 项目启停、业务域启停（`api/v1/workspaces.py`） | `bump_epoch("p", project_id)` / `bump_epoch("d", domain_id)` |
  | 角色权限修改、角色停用/删除（`api/v1/roles.py`） | `bump_epoch("roles", "global")` |

#### 域 2：L2 三级共享资产只读解析缓存

- **切入点**：[`core/asset_scope.py`](../../backend/billing_qa/core/asset_scope.py) 中的 `resolve_l2_by_code`、`resolve_l2_map_by_codes`、`resolve_default_prompt_by_type`（覆盖 `model_config` / `prompt_template` / `caliber` / `capability` / `data_source`）。
- **Epoch 组合**：
  - `ea_plat = get_epoch("l2", "platform")`
  - `ea_dom = get_epoch("l2_d", domain_id)`
  - `ea_prj = get_epoch("l2_p", project_id)`
- **Cache Key**：`{prefix}cache:l2:{asset_kind}:p{project_id}:d{domain_id}:a{int(active_only)}:v{ea_plat}.{ea_dom}.{ea_prj}:{code}`（`resolve_default_prompt_by_type` 使用 `:default:{template_type}:a{int(active_only)}`）。
- **TTL**：`120s`（`CACHE_ASSET_TTL_SECONDS`）
- **ORM 返回契约与安全约束**：上述三个解析函数均返回 SQLAlchemy `AssetT` 模型实例（调用方直接读取 `.id` / `.code` / `.is_active` / `.template_type` / `.role` 等属性）。Valkey 仅存储脱敏/密文态**纯标量字段字典 JSON**（对 `ModelConfig` 与 `DataSource`，严禁写入解密后明文 API Key/密码；如 `PromptTemplate.versions` 等 `selectin` 关联关系不进入缓存），命中时在 `asset_scope.py` 中重构为只读非持久化的 `AssetT` 实体对象，绝不触发额外懒加载。资产在 `models.py` / `prompts.py` / `calibers.py` / `capabilities.py` / `asset_collaboration_routes.py` 完成 `POST/PUT/DELETE/Fork/Publish/Rollback` 提交后，按目标作用域精确 `bump_epoch("l2_p", pid)` / `bump_epoch("l2_d", did)` / `bump_epoch("l2", "platform")`。

#### 域 3：统计大盘与多领域总览聚合缓存

- **项目级统计大盘（`p{project_id}` 隔离）**：
  - 切入点：[`api/v1/stats.py`](../../backend/billing_qa/api/v1/stats.py)（`GET /stats/overview`、`GET /stats/facts`、`GET /stats/datasets`）与 [`api/v1/executions.py`](../../backend/billing_qa/api/v1/executions.py)（`GET /executions/pass-rate`）；
  - Cache Key：`{prefix}cache:stats:p{project_id}:v{es}:{endpoint}:{sha256(normalized_query)[:16]}`（默认动态时间窗 `since/until` 按分钟级截断对齐，提升命中率）；
  - TTL：`30s`（`CACHE_STATS_TTL_SECONDS`）+ `singleflight=True`；
  - 主动失效：`queue.py:finalize_task()`、`executor.py:_finalize()`（仅非 `SANDBOX` 正式执行）、`maintenance/cleanup.py` 完成清理时触发 `bump_epoch("stats_p", project_id)`（新增/软删用例也同步递增）。
- **用户级多领域总览（严格按用户权限集合隔离，严禁跨用户共享）**：
  - 切入点：[`api/v1/workspaces.py`](../../backend/billing_qa/api/v1/workspaces.py#L971)（`GET /workspaces/domains/overview`）；因该接口无单一 `project_id` 且内部依据 `can_manage_members` 条件展示 `pending_requests`（`ProjectJoinRequest`），**严禁写入 `p{project_id}` 通用统计键**；
  - Cache Key：`{prefix}cache:domains_overview:u{user_id}:v{eu}.{er}.{eo}`（其中 `eu = get_epoch("u", user_id)`、`er = get_epoch("roles", "global")`、`eo = get_epoch("overview", "global")`）；
  - TTL：`15s~30s` + `singleflight=True`；域/项目启停、成员与入组审批、晋升审批（`CasePromotion`）、任务执行与用例增删改时调用 `bump_epoch("overview", "global")`。

#### 域 4：Worker 进程内短周期只读微缓存（TTL `5s`）

- **切入点**：[`services/engine/queue.py`](../../backend/billing_qa/services/engine/queue.py) 中高频点查的 `BatchTask.qps_limit`（原 `_acquire_task_qps_token` 每条用例查一次 DB）与 `BatchTask` 只读元信息。
- **实现**：`WorkerRunner` 进程内有界 `OrderedDict`（最多 512 项，TTL `5.0s`），不跨租户共享状态，运行时通过 `update_runtime_config` 调大/调小 QPS 最多 5 秒内生效，同时把批量执行期对 `batch_task` 的高频只读点查降低 90%+。

### 4.4 明确禁止缓存的数据清单（Cache Prohibition Matrix）

| 数据对象 | 禁止原因 |
| :--- | :--- |
| `execution_record.status` / `lease_until` / `reclaim_count` / `claimed_by_worker_id` | 多 Worker 并发抢占与围栏强一致真相源 |
| `batch_task.status` / `control_state`（终止意图优先读 Redis 控制位 + DB 复核） | 终止指令需 ≤2s 生效，禁止读缓存延迟 |
| `case_promotion` 审批状态 / `gold_query` 取证核验 / `test_case.review_status` | 门禁与审批强一致业务，低频写，容不得脏读 |
| `sys_api_token` 吊销状态 & JWT `jti` 黑名单 | 离职/吊销必须零延迟生效 |
| 任何明文 API Key / Basic 密码 / mTLS 私钥 / 敏感环境变量明文 | 防 Valkey/Redis 侧信道或 AOF 文件泄露密钥 |

---

## 5. 支柱三：多 Worker 并发抢占与故障接管深度加固

### 5.1 故障接管全生命周期（加固后时序图）

```mermaid
sequenceDiagram
    participant WA as Worker A (原持有者)
    participant PG as PostgreSQL (FORCE RLS / 行锁)
    participant VK as Valkey 9 (ZSET 槽位)
    participant CR as Cron (reclaim_orphans)
    participant WB as Worker B (接管者)

    Note over WA,VK: 1. 抢占前预检槽位余量 -> 精准 FOR UPDATE SKIP LOCKED
    WA->>VK: get_available_slots(project/env/task)
    WA->>PG: CLAIM (status=RUNNING, worker=WA, reclaim_count=0, lease=+60s)
    WA->>PG: 写入 Turn 1, Turn 2 (turn_trace) + 写冷盘 Trace
    Note over WA: 2. Worker A OOM / 网络分区卡死 (>60s)
    CR->>PG: reclaim_orphans(): lease_until < now() -> status=QUEUED, reclaim_count=1
    CR->>VK: wake_stage(stage)

    Note over WB,PG: 3. Worker B 接管并清场（Fix-1）
    WB->>PG: CLAIM (status=RUNNING, worker=WB, reclaim_count=1, lease=+60s)
    WB->>PG: _adopt_execution() 行锁内检测 reclaim_count > 0\n清空旧 TurnTrace / JudgeResult / FactResult 并重置冷盘主文件与 journal
    WB->>PG: 重新从 Turn 1 执行并落盘（带 Idempotency-Key）

    Note over WA,PG: 4. 即使 Worker A 假死苏醒（Fix-2 围栏阻断）
    WA->>PG: renew_lease(exec_id, worker=WA, reclaim_count=0) -> rowcount=0 (失败!)
    WA->>WA: 立即 cancel() 在途协程
    WA--xPG: 任何晚到写回均因 reclaim_count=0 != 1 触发 STALE_RESULT_DISCARDED
```

### 5.2 四大精准加固方案（对应代码级隐患根治）

#### Fix-1（P0 · 数据正确性）：故障接管时原子清空残留旧轨迹与冷盘文件

- **根因定位**：当前 [`executor.py` L1036–1136](../../backend/billing_qa/services/engine/executor.py#L1036-L1136) 的 `_adopt_execution()` 接管被回收的 `ExecutionRecord` 时虽重写了快照，但未清理历史子表；[`executor.py` L1278–1283](../../backend/billing_qa/services/engine/executor.py#L1278-L1283) 仅按单轮 `turn_index == turn_index` 删除替换。当旧 Worker 跑了 3 轮后崩溃、新 Worker 接管后 2 轮结束时，旧第 3 轮会永久残留在 `turn_trace`。
- **修改方案**：
  1. 在 `CaseExecutor._adopt_execution()`（持有 `ExecutionRecord` `FOR UPDATE` 行锁且校验通过 `(claimed_by_worker_id, expected_reclaim_count)` 围栏之后），**当 `int(record.reclaim_count or 0) > 0` 时**：
     - 同一事务内原子执行：
       - `DELETE FROM turn_trace WHERE execution_id = :id`
       - `DELETE FROM judge_result WHERE execution_id = :id`
       - `DELETE FROM fact_result WHERE execution_id = :id`
     - 清零历史执行汇总列：`turns_used = 0`、`total_score = None`、`pass_flag = None`、`termination_status = None`、`rule_result = None`、`judge_result = None`、`answer_grading = None`、`fact_results = None`、`self_check = None`、`diagnostics = None`、`trace_blob_ref = None`。
  2. 在 [`services/storage/`](../../backend/billing_qa/services/storage) 增加 `reset_execution_trace(project_id, execution_id, ...)`，显式删除并重置冷盘主轨迹（`.json.zst`）与增量日志（`.journal.json.zst`），同时兼容 `LOCAL_POSIX` 与 `S3_OBJECT` 双后端，确保即使开启 `trace_inline_fallback` 也不会在冷盘残留已死 Worker 的旧轮次帧。
  3. 同步修正 `_adopt_execution()` 围栏校验：由 `queue.py:_run_claimed_case` → `scheduler` → `execute()` → `_adopt_execution()` 透传 `expected_reclaim_count`，并在 `FOR UPDATE` 锁内强制比对 `int(record.reclaim_count or 0) != int(expected_reclaim_count)`（失配立即回滚并抛出 `LeaseLostError`），消除 `claim_batch` 到 `_adopt_execution` 之间极短窗口的代际错位。

#### Fix-2（P0 · 防同 ID 脑裂）：`renew_lease` 补全 `reclaim_count` 围栏 + 实例级唯一 `boot_id`

- **根因定位**：[`queue.py` L1127–1142](../../backend/billing_qa/services/engine/queue.py#L1127-L1142) 的 `renew_lease(execution_id, worker_id)` 遗漏 `ExecutionRecord.reclaim_count == reclaim_count` 条件；若同一容器假死恢复或固定 `WORKER_ID` 容器重启后重领该行，旧代际 `_renew_loop` 可误续新代际租约。
- **修改方案**：
  1. 将函数签名升级为：
     ```python
     async def renew_lease(
         execution_id: int, worker_id: str, reclaim_count: int
     ) -> bool:
     ```
     在 `UPDATE execution_record ... WHERE` 中强制加入 `ExecutionRecord.reclaim_count == int(reclaim_count)`。
  2. 在 [`worker_main.py`](../../backend/billing_qa/worker_main.py#L40-L43) 中，即便用户显式设置了静态环境变量 `WORKER_ID=bqb-worker-qa-1`，进程启动时也附加唯一启动后缀（如 `bqb-worker-qa-1#<6位hex>`，若未含 `#` 自动拼接），从根源杜绝「重启后同名容器冒充前世 Worker」的边界情况；同时**必须同步兼容蓝绿发布链**：[`ops_cli.py`](../../backend/billing_qa/ops_cli.py) 的 `drain-old --keep-worker-id` / `drain --worker-id` 匹配规则升级为「精确匹配或前缀匹配 `k#`」，[`deploy/scripts/release.sh`](../../deploy/scripts/release.sh#L387-L399) 的 `wait_workers_registered` 剥离 `#<hex>` 后比对基础名（避免新 Worker 心跳等待超时或误将刚拉起的新 Worker 标为 `DRAINING`）。

#### Fix-3（P1 · 消除多 Worker 软抢占写放大）：抢占前 Valkey 槽位余量预检 + 精准限额锁定

- **根因定位**：[`queue.py:claim_batch()` L887–1124](../../backend/billing_qa/services/engine/queue.py#L887-L1124)（临界区 `L980–1115`）在申请 Redis 并发槽位之前先锁定最多 `max(limit * 4, 8)` 行并提交为 `RUNNING`，槽位不足再回滚为 `QUEUED`。10+ Worker 争抢窄配额项目/环境时，产生大量无意义的 `QUEUED → RUNNING → QUEUED` 写放大与 PG MVCC 死元组。
- **修改方案**：
  1. 在 `control_store.py` 新增只读 Lua 脚本 `_AVAILABLE_SLOTS_SCRIPT` 与 `available_concurrency_slots()`（本地无 Redis 降级模式同样按 `_local_slots` 剪除过期成员并返回精确余量；Redis 瞬断异常时保守返回 `None` 回退旧路径，绝不饿死队列）：
     ```lua
     -- 清理已过期成员并返回剩余可用槽位数，O(log N)
     local now = tonumber(ARGV[1])
     local limit = tonumber(ARGV[2])
     redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
     local used = redis.call('ZCARD', KEYS[1])
     local avail = limit - used
     if avail < 0 then return 0 end
     return avail
     ```
  2. `claim_batch` 在进入 `FOR UPDATE SKIP LOCKED` 前，批量预检候选项目与环境的 `redis_avail`：
     - 过滤掉 `redis_avail == 0` 的项目/环境（**零行锁、零无效 `RUNNING` 写入**）；
     - 将本次 `FOR UPDATE SKIP LOCKED` 的行数严格收敛至 `min(limit, sum_redis_avail)`（仅留最小冗余 `+1` 防并行争抢空转），而非固定 `limit * 4`；
     - 保留原有锁外槽位申请与围栏回滚 `_release_claims()` 作为并发竞态的最终安全兜底，同时记录 `claim_rollback_count` 观测指标。

#### Fix-4（P1 · 槽位丢失分级治理与幂等声明）：区分网络瞬断与真实槽位丢失

- **根因定位**：[`queue.py` L1324–1386](../../backend/billing_qa/services/engine/queue.py#L1324-L1386) 中并发槽位续期与重新获取均失败时仅打印 `logger.error`，缺乏策略控制；同时故障接管后重跑属于 At-Least-Once 语义，需为有状态被测 Agent 提供标准幂等键。
- **修改方案**：
  1. 在 `_renew_loop` 中区分两类异常：
     - **`ControlStoreError`（Valkey/Redis 瞬断）**：PG 租约健康时仅告警重试，不误杀长耗时用例；
     - **Valkey 可达但连续 `N >= 3` 次（约 45s）无法续期且无法重获槽位**：记录结构化告警 `CONCURRENCY_SLOT_LOST`；按配置项 `SLOT_LOSS_POLICY` 执行：
       - `WARN`（默认）：继续完成当前长耗时用例，优先保证长用例不白跑；
       - `YIELD`（严格限流模式）：主动取消当前在途协程并让出，交由队列安全重排，严格守住下游限流红线。
  2. 在模板运行时保留变量中新增 **`idempotency_key`**（格式：`exec-{execution_id}-r{reclaim_count}-t{turn_index}`），并在 `REF-003` 中文档化：对接有写副作用或计费扣减类 Agent 时，可在请求头模板配置 `"Idempotency-Key": "{{idempotency_key}}"`，使 At-Least-Once 故障接管对下游可实现幂等。

---

## 6. 支柱四：云原生与多可用区高可用（K8s / Multi-AZ）部署架构设计

> **双模兼容原则**：所有云原生与高可用能力均通过环境变量按需开启——默认配置保持单机 Docker Compose 零外部依赖开箱即用；切换到 Kubernetes 集群时，同一套容器镜像无需二次打包即可完整启用全链路高可用、无单点故障（Zero-SPOF）与弹性扩缩容。

### 6.1 云原生高可用拓扑图

```mermaid
flowchart TB
    LB["云负载均衡 / Ingress Controller\nTLS 1.3 终结 · WS/MCP 长连接 · 滚动摘流"]

    subgraph K8S["Kubernetes 集群（跨可用区 podAntiAffinity 打散）"]
        FE["frontend Deployment (≥2 副本)\nNginx 1.30 非 root · HPA · PDB"]
        API["api Deployment (≥2 副本)\n/health/live + /health/ready 优雅摘流 · HPA · PDB"]
        WQA["worker-qa Deployment (1~N 副本)\nKEDA 按 QUEUED 积压弹性扩缩\nterminationGracePeriodSeconds=1300"]
        WDEV["worker-dev Deployment (1~N 副本)\nKEDA 独立弹性 · PDB 保护"]
        CRON["cron Deployment (2 副本主备热活)\nValkey 分布式锁选主 · 故障 ≤90s 自动接管"]
        JOB["db-init Pre-Upgrade Job\nalembic upgrade head + 幂等双角色"]
    end

    subgraph Managed["高可用底座层（零单点 SPOF）"]
        PGB["PgBouncer (pool_mode=transaction)\n收敛 50+ Pod 并发连接"]
        PGHA[("PostgreSQL 18 HA\n主从流复制 + 自动故障转移\n(DATABASE_READ_URL 分流大盘统计)")]
        VKHA[("Valkey 9 Sentinel / Cluster\nAOF 持久化 · Sharded Pub/Sub")]
        S3[("S3 兼容对象存储 (MinIO/OSS/COS/S3)\nTrace Zstd 冷存储 + 14 天生命周期自动过期\n(单机模式默认 LOCAL_POSIX)")]
    end

    LB --> FE --> API
    JOB -.迁移账号.-> PGHA
    API & WQA & WDEV & CRON --> PGB --> PGHA
    API & WQA & WDEV & CRON --> VKHA
    API & WQA & WDEV & CRON --> S3
```

### 6.2 六大云原生与高可用架构交付项

#### 1. 无状态冷存储：`TraceStorageBackend` 双后端（`LOCAL_POSIX` + `S3_OBJECT`）
- **接口抽象**：在 [`services/storage/`](../../backend/billing_qa/services/storage) 抽离 `TraceStorageBackend` Protocol（`put_blob` / `get_blob` / `delete_blob` / `reset_execution_trace`），由配置项 `TRACE_STORAGE_BACKEND` 选择实现：
  - `LOCAL_POSIX`（默认）：延续现有本地 Zstd 原子落盘（`.tmp.{uuid}` + `os.replace`），单机零外部依赖；
  - `S3_OBJECT`（K8s 多节点推荐）：通过轻量化异步 S3 兼容客户端（复用 SigV4 + `httpx.AsyncClient` 或官方标准依赖，不引入臃肿同步阻塞库）对接 MinIO / 阿里云 OSS / 腾讯云 COS / AWS S3；对象 Key 沿用 `{domain_code}/{stage}/p_{pid}/{YYYY-MM}/t_{tid}/exec_{eid}.json.zst`，读取强校验 `p_{current_project_id}/` 前缀防越权（`SEC-07`），应用容器彻底摆脱 RWX 共享盘成为 100% 真无状态。

#### 2. K8s 三分离探针与优雅摘流
- `GET /health/live`（Liveness）：**仅校验进程事件循环存活**，绝不查 DB / Valkey，彻底杜绝依赖短暂抖动触发 K8s 雪崩重启全部 Pod；
- `GET /health/ready`（Readiness）：校验 PG + Valkey 连通性且未处于 `shutting_down` 状态；收到 `SIGTERM` 时立即置 `shutting_down=True` 返回 `503`，配合 K8s `lifecycle.preStop: sleep 5` 完成 Ingress/Service Endpoints 摘流，再由 Uvicorn 排空在途请求；
- `GET /health`：严格保留现有轻量公开健康探针契约（`{"status": "ok"|"degraded", "redis_mode": ...}`），向后兼容 [`release.sh`](../../deploy/scripts/release.sh) 与 Docker `HEALTHCHECK`；严禁未鉴权暴露缓存命中率或存储配置详情（`P3-07`，深度诊断统一收口至 `GET /api/v1/ops/health`）。

#### 3. 消除单点：`cron` 双副本热备 + `EventBus` 自动重连
- **`cron` 双副本主备热活**：[`cron_main.py`](../../backend/billing_qa/cron_main.py) 定时派发、孤儿回收与数据清理均已走 Valkey 分布式锁互斥，K8s 清单直接部署 `replicas: 2`（跨可用区反亲和），任一节点宕机后锁过期（≤90s）备节点无缝接管；
- **修复 `EventBus` 启动/断线永久降级**：重构 [`core/event_bus.py` L68–73](../../backend/billing_qa/core/event_bus.py#L68-L73)，引入与 `control_store.py` 同款的后台指数退避重连循环（2s → 4s → … 上限 30s），无论 Valkey 晚于 API 启动还是运行期主从切换，订阅连接均能自动自愈并恢复跨 Pod WebSocket 扇出。

#### 4. 数据库高可用：PgBouncer 事务池化 + 可选只读副本分流
- **PgBouncer 事务池零改造兼容**：由于本平台严守事务级 `SELECT set_config(..., true)` + SQLAlchemy `after_begin` 重放（禁止会话级 `SET`），天然 100% 兼容 `PgBouncer (pool_mode=transaction)`；连接配置显式提供 `POSTGRES_STATEMENT_CACHE_SIZE=0` 开关（asyncpg 经 PgBouncer 事务池必须关闭服务端 prepared statement cache，避免跨连接 `InvalidCachedStatementError`！）；
- **只读副本分流（`DATABASE_READ_URL`）**：配置时初始化独立只读 `AsyncEngine`（启动期同样强制通过 `verify_rls_runtime_role()` 校验 `NOBYPASSRLS`），自动承接 `/stats/*`、`/domains/overview` 与历史结果大导出，不与主库高并发写入争抢 I/O；未配置时无缝回退主库。

#### 5. Valkey 9 高可用：Sentinel / Cluster 与 Sharded Pub/Sub
- `control_store.py` 与 `event_bus.py` 统一通过工厂函数初始化连接，支持三种模式：
  1. 单节点（默认 `REDIS_URL`）；
  2. **Valkey Sentinel**（配置 `REDIS_SENTINEL_URLS` + `REDIS_SENTINEL_MASTER`）；
  3. **Valkey Cluster**（配置 `REDIS_CLUSTER_MODE=true`）。
- **Cluster 兼容红线**：全部 Lua 脚本坚持单 Key（或多 Key 强制同 Hash Tag `{p_pid}`），杜绝 `CROSSSLOT`；Cluster 模式下 `claim_batch` 槽位预检逐 Key/按槽位独立执行（避免跨槽 multi-key pipeline 报错）；`EventBus` 按项目分片使用 **Sharded Pub/Sub（`SPUBLISH` / `SSUBSCRIBE`）**，同时保留带 `{global}` Hash Tag 的全局订阅频道（兜底 `subscribe_all` 与仅按 `execution_id` 订阅的 WS 会话），防止跨项目 WebSocket 监听漏推。

#### 6. 可观测性与标准 Kubernetes 编排基线（`deploy/k8s/`）
- **结构化 JSON 日志 + Prometheus `/metrics`**：
  - `LOG_FORMAT=json`（容器生产默认）输出单行 JSON 至 `stdout`（`ts`、`level`、`role`、`request_id`、`project_id`、`worker_id`、`execution_id`），容器零本地日志落盘；
  - `METRICS_ENABLED=true` 暴露受保护的 `/metrics`：`nginx/default.conf.template` 显式配置 `location = /metrics { return 403; }`（防止被 SPA `location /` 回退为 `index.html`），仅内网 Prometheus/ServiceMonitor 直连抓取；对于 `API_WORKERS > 1` 的多进程场景，`bqb_queue_depth{stage}`、`bqb_worker_in_flight{stage}`、`bqb_orphan_reclaim_total` 等全集群指标在抓取时直接聚合 DB/Valkey 状态，进程内直方图/计数器附带可聚合口径或明确标注进程内统计维度。
- **标准 Kustomize 编排交付物（`deploy/k8s/`）**：
  ```text
  deploy/k8s/
  ├── base/
  │   ├── kustomization.yaml
  │   ├── configmap.yaml               # 非敏感配置
  │   ├── secret.example.yaml          # SECRET_KEY / DB / Valkey / S3 密钥模板（ExternalSecrets 兼容）
  │   ├── job-db-init.yaml             # 发布前迁移 Job（alembic upgrade head + 双角色）
  │   ├── deployment-api.yaml          # ≥2 副本、live/ready 探针、preStop 摘流、podAntiAffinity
  │   ├── deployment-worker-qa.yaml    # terminationGracePeriodSeconds: 1300、readOnlyRootFilesystem
  │   ├── deployment-worker-dev.yaml   # 独立 DEV 算力池
  │   ├── deployment-cron.yaml         # 2 副本主备热活
  │   ├── deployment-frontend.yaml     # Nginx 1.30 非 root ≥2 副本
  │   ├── services.yaml                # ClusterIP Services（含内部 metrics 端口）
  │   ├── ingress.example.yaml         # TLS 1.3 + WS/MCP 超时与禁缓冲注解
  │   ├── pdb.yaml                     # PodDisruptionBudget（api/frontend/worker-qa/cron minAvailable: 1）
  │   └── autoscaling.example.yaml     # API/Frontend HPA + Worker KEDA ScaledObject（按队列深度）
  └── overlays/
      └── prod/kustomization.yaml      # 生产副本数、资源限额与镜像版本覆盖示例
  ```

---

## 7. 配置项与可观测性扩展

### 7.1 新增环境变量（向后兼容，均提供安全默认值）

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `POSTGRES_IMAGE` | `postgres:18-alpine` | PostgreSQL 容器镜像（注意 `18+` 卷挂载点为 `/var/lib/postgresql`） |
| `POSTGRES_STATEMENT_CACHE_SIZE` | `100`（PgBouncer 设 `0`） | asyncpg prepared statement 缓存大小；接入 PgBouncer 事务池时设为 `0` |
| `DATABASE_READ_URL` | 空（回退主库） | 可选 PG 只读副本连接串（分流 `/stats/*` 与大报表，启动期强检 `NOBYPASSRLS`） |
| `CACHE_IMAGE` | `valkey/valkey:9-alpine` | 控制面与只读缓存容器镜像（兼容外部托管 `REDIS_URL` / Redis 8） |
| `REDIS_SENTINEL_URLS` / `REDIS_SENTINEL_MASTER` | 空 | 可选 Valkey/Redis Sentinel 哨兵地址列表与主节点名 |
| `REDIS_CLUSTER_MODE` | `false` | 是否启用 Valkey Cluster 模式（自动开启 Sharded Pub/Sub 与 Hash Tag） |
| `TRACE_STORAGE_BACKEND` | `LOCAL_POSIX` | Trace 冷存储后端：`LOCAL_POSIX` \| `S3_OBJECT`（K8s 多节点推荐） |
| `TRACE_S3_ENDPOINT` / `TRACE_S3_BUCKET` / `TRACE_S3_REGION` | 空 | `S3_OBJECT` 模式的对象存储配置（凭据由 `TRACE_S3_ACCESS_KEY` / `SECRET_KEY` 或 IRSA 注入） |
| `CACHE_ENABLED` | `true` | 是否开启 `ReadCache` 精准读缓存（无 Valkey/Redis 时自动直穿 PG） |
| `CACHE_AUTHZ_TTL_SECONDS` | `60` | 三层 RBAC 权限快照缓存 TTL（秒） |
| `CACHE_ASSET_TTL_SECONDS` | `120` | L2 共享资产只读解析缓存 TTL（秒） |
| `CACHE_STATS_TTL_SECONDS` | `30` | 大盘/多领域统计聚合缓存 TTL（秒） |
| `WORKER_MICRO_CACHE_TTL_SECONDS` | `5` | Worker 进程内只读微缓存 TTL（秒） |
| `SLOT_LOSS_POLICY` | `WARN` | Valkey 可达但槽位连续丢失时的策略：`WARN` \| `YIELD` |
| `LOG_FORMAT` / `METRICS_ENABLED` | `text`（生产 `json`） / `false` | 云原生 JSON 结构化日志与 Prometheus `/metrics` 开关 |

### 7.2 可观测性接口（`/health/*`、`/ops/health`、`/ops/workers` 与 `/metrics`）

- **公开探针（严格最小暴露，延续 `P3-07` 安全红线）**：`GET /health/live`（仅校验事件循环存活，零外部 IO）、`GET /health/ready`（校验 PG + Valkey + 非停机摘流态，就绪返回 `200`，否则 `503`）与 `GET /health`（保留现有 `{"status": "ok"|"degraded", "redis_mode": ...}`），均**严禁未鉴权回显内部架构、缓存与存储详情**；
- **鉴权运维诊断（`GET /api/v1/ops/health`，平台 `ops:platform:read`）**保持现有字段（`status`/`db`/`redis`/`redis_mode`/`inline_worker` 等）并补充非敏感运行状态：
  - `cache.enabled`、`cache.mode`（`valkey`/`redis`/`disabled`）、`cache.hit_ratio`、`cache.errors`、`trace_storage.backend`、`event_bus.remote_enabled`
- `GET /api/v1/ops/workers`（平台 `ops:workers:read`）补充队列健康度字段：
  - 每个 Worker 上报 `claim_success_total`、`claim_rollback_total`、`reclaim_takeover_total`、`slot_loss_events`，便于上线后量化验证写放大降低效果；
- `GET /metrics`（`METRICS_ENABLED=true` 时启用，Nginx 默认阻断公网访问）：输出标准 Prometheus 文本指标。

---

## 8. 安全风险矩阵（Security Risk Matrix）

| 编号 | 风险场景 | 潜在后果 | 强制缓解措施 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| **SEC-01** | 缓存 Key 未隔离租户或误复用 | 租户 A 读到租户 B 的资产/统计/权限 | 所有业务 Key 强制包含 `p_{project_id}` / `d_{domain_id}`；代码审查禁止无租户前缀 Key；缓存后仍强制注入 PG 4-GUC RLS | 跨项目并发读取 + 断言 Key 隔离单测 |
| **SEC-02** | 角色降权、移出成员或账号停用后权限缓存未失效 | 离职或被移出用户在 TTL 窗口内仍越权访问 | `get_current_user()` 实时查停用/`token_version`/PAT 吊销；全部角色与成员写接口同事务后触发 `bump_epoch()` 令快照 O(1) 瞬间失效 | 改权/踢人后 0ms 立刻请求返回 `403`/`401` |
| **SEC-03** | 明文 API Key / 环境密钥误写入 Valkey/Redis | AOF 或只读泄露导致全平台密钥暴露 | `ReadCache` 仅允许存储脱敏 DTO 或 Fernet 密文；严禁缓存任何明文密钥字段 | 单测断言 Valkey 全量 Key value 不包含明文测试 Key |
| **SEC-04** | PG 18 升级或只读副本配置后角色权限漂移 / 卷挂载错位 | 应用误以 `BYPASSRLS` 身份运行或容器拒启 | 主库与 `DATABASE_READ_URL` 启动期均强制通过 `verify_rls_runtime_role()` 熔断；`pg_data` 严格挂载至 `/var/lib/postgresql` | 真实 PG 18 容器运行 `test_tenant_isolation.py` |
| **SEC-05** | Valkey 9 与 Lua 5.1 沙箱或 Cluster 跨槽行为差异 | 分布式锁或并发槽位脚本异常导致双主/限流失效 | 全量控制面 Lua + 新增 `_AVAILABLE_SLOTS_SCRIPT` 保持单 Key（或同 Hash Tag），在真实 Valkey 9 容器回归 | 真实 Valkey 9 容器执行 `test_control_store` + 并发压测 |
| **SEC-06** | 僵尸 Worker 复活或同名容器重启续租成功 | 脑裂写回覆盖新 Worker 结果或脏轨迹 | `renew_lease` 强制校验 `(worker_id, reclaim_count)`；`_adopt_execution` 行锁校验 `expected_reclaim_count` 并清场旧子表 | 故障注入单测模拟同 ID 假死恢复与脑裂写回 |
| **SEC-07** | S3 对象存储 Trace 跨租户前缀穿越或凭据泄露 | 租户越权读取其他项目冷盘调用链或泄露 AK/SK | S3 Object Key 强制校验 `{domain_code}/{stage}/p_{current_project_id}/` 前缀；凭据走 K8s Secret / IRSA 注入，禁止硬编码或明文落日志 | S3 Mock 跨租户 Key 穿越拒绝单测 |
| **SEC-08** | `/metrics` 指标端点直接暴露公网 | 泄露内部租户数量、队列与拓扑信息 | Nginx 反代模板显式拒绝外部 `/metrics`（403/404），仅 K8s 集群内网 ServiceMonitor / Prometheus 抓取 | Nginx 规则与路由访问控制回归 |

---

## 9. 分期交付路线与自动化验收标准

### 9.1 分期实施计划

- **Phase 1（P0 · 多 Worker 并发接管加固 + `EventBus` 自动重连）**：
  - 落地 Fix-1（接管清场 `TurnTrace`/`JudgeResult`/`FactResult` + 冷盘 Reset）、Fix-2（`renew_lease` 补全 `reclaim_count` 围栏 + 实例启动唯一标识）、Fix-3（`_AVAILABLE_SLOTS_SCRIPT` 预检减写放大）、Fix-4（槽位丢失分级策略 + `idempotency_key`），并修复 `EventBus` 启动与断线自动重连。
- **Phase 2（P1 · 精准多租户读缓存 + 云原生探针与可观测性）**：
  - 新增 `billing_qa/core/cache.py`；依次接入三层 RBAC 权限快照、L2 资产解析、统计大盘与 Worker 5s 微缓存及全部 `bump_epoch()` 失效钩子；
  - 落地 `GET /health/live`、`GET /health/ready`（含 `SIGTERM` 优雅摘流）、`LOG_FORMAT=json` 与受保护的 Prometheus `/metrics`。
- **Phase 3（P1 · 全栈底座现代化升级）**：
  - 升级 `docker-compose.yml` & `docker-compose.prod.yml`（`postgres:18-alpine` 含 `/var/lib/postgresql` 卷路径适配 + `valkey/valkey:9-alpine`）、`backend/Dockerfile`（`python:3.14-slim` + `uuid.uuid7()`）、`frontend/Dockerfile`（`node:26-alpine` + `nginx-unprivileged:1.30-alpine`）、`frontend/package.json`（`Vite 8` + `TS 5.9` + `vue-tsc 2.2` + `ECharts 6`），同步更新 `GUIDE-003` 与 `README.md` 技术栈声明。
- **Phase 4（P1 · 云原生无状态存储、高可用底座与 K8s 编排基线）**：
  - 实现 `TraceStorageBackend` 双后端（`LOCAL_POSIX` + `S3_OBJECT`），支持 `POSTGRES_STATEMENT_CACHE_SIZE=0`（PgBouncer 事务池）、`DATABASE_READ_URL` 只读副本分流、`REDIS_SENTINEL_URLS` / `REDIS_CLUSTER_MODE`（含 Sharded Pub/Sub）；
  - 交付标准 Kustomize 编排清单 `deploy/k8s/`（含 `db-init` Job、多副本反亲和 Deployment、`cron` 2 副本热备、PDB、HPA 与 KEDA ScaledObject 示例）并补充部署文档。
- **Phase 5（P2 · Tailwind CSS v4 样式引擎迁移）**：
  - 独立分支执行 Tailwind CSS v3 → v4 迁移（`@theme` CSS-first 配置，移除独立 PostCSS/Autoprefixer），通过全量 Playwright 视觉与主链路 E2E 回归后合入。

### 9.2 自动化验收标准（Definition of Done）

1. **新增多 Worker 故障接管测试套件 `backend/tests/test_worker_takeover_resilience.py`**：
   - 模拟 Worker A 写入 Turn 1~3 后崩溃 → `reclaim_orphans` 回收（`reclaim_count=1`）→ Worker B 接管后仅跑 2 轮完成 → **断言 `turn_trace` 仅存在 2 轮且冷盘 Trace 无残留 Turn 3**；
   - 模拟同 `worker_id` 的旧代际协程调用 `renew_lease(exec_id, worker_id, reclaim_count=0)` → **断言返回 `False` 且无法续租**；
   - 模拟 8 个并发 Worker 争抢 `project_limit=2` 的 20 条 `QUEUED` 用例 → **断言同时 `RUNNING` 数恒 `<= 2` 且 `claim_rollback_count` 显著收敛**；
   - 模拟 `SLOT_LOSS_POLICY=YIELD` 下连续 3 次槽位丢失 → **断言在途协程安全让出且不产生脏终态**。
2. **新增多租户缓存与云原生高可用测试套件 `backend/tests/test_multitenant_cache.py` & `backend/tests/test_cloud_native_ha.py`**：
   - 验证角色改权、踢出成员、停用项目/域、L2 资产更新、任务收口后，Epoch 递增使关联缓存 **0ms 立即失效**；
   - 验证缓存命中路径下不同项目/域严禁串数据、不绕过 PG RLS、Valkey 全量载荷 **零明文密钥**、Valkey 断连 **Fail-Open 回源**；
   - 验证 `/health/live` 在依赖断开时仍返回 `200`，`/health/ready` 在收到 `SIGTERM` 或依赖断开时返回 `503`；
   - 验证 `EventBus` 在 Valkey 晚于 API 启动或重启后可自动重连并恢复跨实例 WS 事件广播；
   - 验证 `TraceStorageBackend` 的 `S3_OBJECT` 读写、接管清场与跨租户前缀防穿越测试全绿；
   - 验证 `deploy/k8s/` 清单通过 `kubectl kustomize` / YAML 语法与安全基线校验（`runAsNonRoot: true`、`readOnlyRootFilesystem: true`、`drop: [ALL]`、`terminationGracePeriodSeconds: 1300`）。
3. **升级后全栈集成回归**：
   - 真实 `postgres:18-alpine` + `valkey/valkey:9-alpine` + `python:3.14-slim` + `nginx-unprivileged:1.30-alpine` 容器环境下，`pytest -m postgres_rls`、全量 `pytest`、`ruff check`、`mcp_selftest.py`、`api_smoke.py`、前端 `npm run typecheck && npm run build && npm run test:e2e` 全部绿灯通过。
