---
doc_id: ARCH-005
title: 底层技术栈升级、精准多租户读缓存、多 Worker 加固与轻量 K8s 上云基线
status: Proposed
version: 1.3.0
created: 2026-12-05
updated: 2026-12-05
scope: Infrastructure / PostgreSQL 18 / Valkey 9 / Python 3.14 / Nginx 1.30 / Vite 8 / Read Cache / Multi-Worker Queue / Single-Node K8s
---

# ARCH-005：底层技术栈升级、精准多租户读缓存、多 Worker 加固与轻量 K8s 上云基线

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
   - **接管脏轨迹残留**：[`executor.py`](../../backend/agent_eval/services/engine/executor.py) 接管被回收的 `execution_id` 时未清空旧 Worker 遗留的尾部 `TurnTrace` / `JudgeResult` / `FactResult` 与冷盘 Trace 文件，若新 Worker 提前结束会残留死掉 Worker 的尾部轮次；
   - **`renew_lease` 缺少 `reclaim_count` 围栏**：[`queue.py`](../../backend/agent_eval/services/engine/queue.py) 的 `renew_lease()` 仅按 `claimed_by_worker_id == worker_id` 续租，若同 ID Worker 假死恢复或重建后重领同一行，旧协程会误续新代际租约；
   - **紧配额多 Worker 软抢占写放大与槽位丢失无分级策略**：`claim_batch()` 在检查 Redis 槽位前先将最多 `max(limit * 4, 8)` 行提交为 `RUNNING` 再回滚为 `QUEUED`，高并发下放大 PG 写锁、WAL 与 MVCC 膨胀；且 `_renew_loop()` 遇到 Redis 槽位持续丢失时仅打日志不分级熔断。

### 1.2 核心目标（Goals）

1. **底座代际一次升级到位**：面向全新环境重部署场景，将全栈生产底座一步到位升级至 **PostgreSQL 18（`postgres:18-alpine`）+ Valkey 9（`valkey/valkey:9-alpine`）+ Python 3.14（`python:3.14-slim`）+ Nginx 1.30（`nginx-unprivileged:1.30-alpine`）+ Node 26 Active LTS + Vite 8 + Tailwind CSS v4 + ECharts 6 + TypeScript 5.9**。
2. **零新增中间件的精准多租户读缓存**：直接复用 Valkey 9 建立 `ReadCache` 抽象，仅针对「三层 RBAC 权限快照」「L2 共享资产解析」「大盘与多领域统计聚合」「Worker 进程内只读微缓存」四类高读低写热点做缓存，采用 **Epoch 版本号 O(1) 主动失效 + 短 TTL 兜底 + 强租户命名空间 + 零明文密钥**。
3. **多 Worker 并发抢占与故障接管 100% 闭环**：根治接管残留脏轨迹、`renew_lease` 跨代际围栏缺失、紧配额软抢占写放大与槽位丢失策略，并补齐幂等请求变量 `idempotency_key` 与多 Worker 故障注入自动化测试套件。
4. **轻量 K8s 快速上云就绪（单机部署先行，避免过度复杂化）**：现阶段保持**单机部署形态**（Docker Compose 与单节点/单副本 Kubernetes 共享同一套轻量容器镜像与本地/PVC Trace 卷），重点补齐 `/health/live` & `/health/ready` 探针分离与 `SIGTERM` 优雅摘流、`EventBus` 自动重连、JSON 结构化日志、可选 `/metrics`、PgBouncer 友好参数 `POSTGRES_STATEMENT_CACHE_SIZE` 以及极简 `deploy/k8s/` Kustomize 单机可运行清单；将 S3 对象存储、只读副本分流、Valkey Sentinel/Cluster 及 HPA/KEDA 等重型多可用区高可用能力留待业务功能完善后演进。

### 1.3 非目标（Non-Goals）

- **不引入重型消息队列或独立缓存中间件**：严禁引入 Kafka、RabbitMQ、Celery 或 Memcached，继续坚持「仅 PostgreSQL + Valkey/Redis」的极简高可靠运维哲学。
- **暂不升级 `mcp` SDK 至 2.x**：`mcp 2.x` 将 `FastMCP` 改名为 `MCPServer` 且 API 破坏性变更，当前客户端生态尚未全部兼容；本平台现有 `FastMCP(..., stateless_http=True, json_response=True)` 在 HTTP 层已具备无状态转发能力，本阶段保持 `mcp>=1.20.0,<2.0.0` 稳定基线。
- **现阶段暂不落地重型分布式多 AZ 高可用组件（留待业务功能完善后演进）**：本轮保持单机存储与单库直连架构，**暂不开发** `S3_OBJECT` 异步对象存储客户端、只读副本双引擎分流（`DATABASE_READ_URL`）、Valkey Sentinel / Cluster + Sharded Pub/Sub，以及 K8s 多副本 `podAntiAffinity` / PDB / HPA / KEDA 等复杂编排（仅保持脚本与代码单 Key/事务级设计，为后续无缝演进留白）。
- **不对强一致状态机与门禁表加缓存**：`ExecutionRecord` 队列状态/租约、`BatchTask.control_state`、`CasePromotion` 流转审批、`GoldQuery` 取证核验与 JWT/PAT 吊销黑名单必须强一致直连底层。
- **不放宽任何 `ARCH-001` / `ARCH-002` 安全红线**：缓存命中绝不能绕过三层 RBAC、PG `FORCE RLS` 或字段级密钥隔离。

---

## 2. 总体架构全景图

```mermaid
flowchart TB
    subgraph Client["前端与外部集成（Node 26 LTS · Vite 8 · Tailwind v4 · TS 5.9 · ECharts 6）"]
        SPA["多租户 SPA 浏览器"]
        MCP["MCP Client / CI (ae_pat_* / ae_adm_*)"]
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
    API & WKR & CRON -- "agenteval_app (NOBYPASSRLS)" --> DB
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
   - 新写入 `ExecutionRecord.trace_uid` 统一由应用侧 Python 3.14 标准库 `uuid.uuid7()` 生成（替代 [`executor.py`](../../backend/agent_eval/services/engine/executor.py)、[`queue.py`](../../backend/agent_eval/services/engine/queue.py)、[`scheduler.py`](../../backend/agent_eval/services/engine/scheduler.py) 现有随机 `uuid.uuid4()`，仍存 `String(36)`，零 Schema 变更，消除随机 UUIDv4 带来的 B-Tree 页分裂；不使用 PG 18 SQL `uuidv7()` 默认表达式，从而保持本地开发/CI PG 16 与生产 PG 18 双环境 100% 一致）。
3. **双角色与 RLS 校验**：
   - `db-init` 照常执行 `alembic upgrade head` 并幂等初始化表所有者 `agenteval` 与低权限运行时账号 `agenteval_app`（`NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`）；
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

### 4.2 统一缓存抽象（`agent_eval/core/cache.py`）

新增轻量模块 `agent_eval/core/cache.py`，提供 `ReadCache` 单例：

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

- **切入点**：[`core/project_scope.py`](../../backend/agent_eval/core/project_scope.py)（`resolve_project_for_user`）与 [`core/asset_scope.py`](../../backend/agent_eval/core/asset_scope.py)（`can_manage_domain_assets`）。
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

- **切入点**：[`core/asset_scope.py`](../../backend/agent_eval/core/asset_scope.py) 中的 `resolve_l2_by_code`、`resolve_l2_map_by_codes`、`resolve_default_prompt_by_type`（覆盖 `model_config` / `prompt_template` / `caliber` / `capability` / `data_source`）。
- **Epoch 组合**：
  - `ea_plat = get_epoch("l2", "platform")`
  - `ea_dom = get_epoch("l2_d", domain_id)`
  - `ea_prj = get_epoch("l2_p", project_id)`
- **Cache Key**：`{prefix}cache:l2:{asset_kind}:p{project_id}:d{domain_id}:a{int(active_only)}:v{ea_plat}.{ea_dom}.{ea_prj}:{code}`（`resolve_default_prompt_by_type` 使用 `:default:{template_type}:a{int(active_only)}`）。
- **TTL**：`120s`（`CACHE_ASSET_TTL_SECONDS`）
- **ORM 返回契约与安全约束**：上述三个解析函数均返回 SQLAlchemy `AssetT` 模型实例（调用方直接读取 `.id` / `.code` / `.is_active` / `.template_type` / `.role` 等属性）。Valkey 仅存储脱敏/密文态**纯标量字段字典 JSON**（对 `ModelConfig` 与 `DataSource`，严禁写入解密后明文 API Key/密码；如 `PromptTemplate.versions` 等 `selectin` 关联关系不进入缓存），命中时在 `asset_scope.py` 中重构为只读非持久化的 `AssetT` 实体对象，绝不触发额外懒加载。资产在 `models.py` / `prompts.py` / `calibers.py` / `capabilities.py` / `asset_collaboration_routes.py` 完成 `POST/PUT/DELETE/Fork/Publish/Rollback` 提交后，按目标作用域精确 `bump_epoch("l2_p", pid)` / `bump_epoch("l2_d", did)` / `bump_epoch("l2", "platform")`。

#### 域 3：统计大盘与多领域总览聚合缓存

- **项目级统计大盘（`p{project_id}` 隔离）**：
  - 切入点：[`api/v1/stats.py`](../../backend/agent_eval/api/v1/stats.py)（`GET /stats/overview`、`GET /stats/facts`、`GET /stats/datasets`）与 [`api/v1/executions.py`](../../backend/agent_eval/api/v1/executions.py)（`GET /executions/pass-rate`）；
  - Cache Key：`{prefix}cache:stats:p{project_id}:v{es}:{endpoint}:{sha256(normalized_query)[:16]}`（默认动态时间窗 `since/until` 按分钟级截断对齐，提升命中率）；
  - TTL：`30s`（`CACHE_STATS_TTL_SECONDS`）+ `singleflight=True`；
  - 主动失效：`queue.py:finalize_task()`、`executor.py:_finalize()`（仅非 `SANDBOX` 正式执行）、`maintenance/cleanup.py` 完成清理时触发 `bump_epoch("stats_p", project_id)`（新增/软删用例也同步递增）。
- **用户级多领域总览（严格按用户权限集合隔离，严禁跨用户共享）**：
  - 切入点：[`api/v1/workspaces.py`](../../backend/agent_eval/api/v1/workspaces.py#L971)（`GET /workspaces/domains/overview`）；因该接口无单一 `project_id` 且内部依据 `can_manage_members` 条件展示 `pending_requests`（`ProjectJoinRequest`），**严禁写入 `p{project_id}` 通用统计键**；
  - Cache Key：`{prefix}cache:domains_overview:u{user_id}:v{eu}.{er}.{eo}`（其中 `eu = get_epoch("u", user_id)`、`er = get_epoch("roles", "global")`、`eo = get_epoch("overview", "global")`）；
  - TTL：`15s~30s` + `singleflight=True`；域/项目启停、成员与入组审批、晋升审批（`CasePromotion`）、任务执行与用例增删改时调用 `bump_epoch("overview", "global")`。

#### 域 4：Worker 进程内短周期只读微缓存（TTL `5s`）

- **切入点**：[`services/engine/queue.py`](../../backend/agent_eval/services/engine/queue.py) 中高频点查的 `BatchTask.qps_limit`（原 `_acquire_task_qps_token` 每条用例查一次 DB）与 `BatchTask` 只读元信息。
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

- **根因定位**：当前 [`executor.py` L1036–1136](../../backend/agent_eval/services/engine/executor.py#L1036-L1136) 的 `_adopt_execution()` 接管被回收的 `ExecutionRecord` 时虽重写了快照，但未清理历史子表；[`executor.py` L1278–1283](../../backend/agent_eval/services/engine/executor.py#L1278-L1283) 仅按单轮 `turn_index == turn_index` 删除替换。当旧 Worker 跑了 3 轮后崩溃、新 Worker 接管后 2 轮结束时，旧第 3 轮会永久残留在 `turn_trace`。
- **修改方案**：
  1. 在 `CaseExecutor._adopt_execution()`（持有 `ExecutionRecord` `FOR UPDATE` 行锁且校验通过 `(claimed_by_worker_id, expected_reclaim_count)` 围栏之后），**当 `int(record.reclaim_count or 0) > 0` 时**：
     - 同一事务内原子执行：
       - `DELETE FROM turn_trace WHERE execution_id = :id`
       - `DELETE FROM judge_result WHERE execution_id = :id`
       - `DELETE FROM fact_result WHERE execution_id = :id`
     - 清零历史执行汇总列：`turns_used = 0`、`total_score = None`、`pass_flag = None`、`termination_status = None`、`rule_result = None`、`judge_result = None`、`answer_grading = None`、`fact_results = None`、`self_check = None`、`diagnostics = None`、`trace_blob_ref = None`。
  2. 在 [`services/storage/trace_store.py`](../../backend/agent_eval/services/storage/trace_store.py) 增加 `reset_execution_trace(project_id, execution_id, ...)`，显式删除并重置冷盘主轨迹（`.json.zst`）与增量日志（`.journal.json.zst`），确保即使开启 `trace_inline_fallback` 也不会在冷盘残留已死 Worker 的旧轮次帧。
  3. 同步修正 `_adopt_execution()` 围栏校验：由 `queue.py:_run_claimed_case` → `scheduler` → `execute()` → `_adopt_execution()` 透传 `expected_reclaim_count`，并在 `FOR UPDATE` 锁内强制比对 `int(record.reclaim_count or 0) != int(expected_reclaim_count)`（失配立即回滚并抛出 `LeaseLostError`），消除 `claim_batch` 到 `_adopt_execution` 之间极短窗口的代际错位。

#### Fix-2（P0 · 防同 ID 脑裂）：`renew_lease` 补全 `reclaim_count` 围栏 + 实例级唯一 `boot_id`

- **根因定位**：[`queue.py` L1127–1142](../../backend/agent_eval/services/engine/queue.py#L1127-L1142) 的 `renew_lease(execution_id, worker_id)` 遗漏 `ExecutionRecord.reclaim_count == reclaim_count` 条件；若同一容器假死恢复或固定 `WORKER_ID` 容器重启后重领该行，旧代际 `_renew_loop` 可误续新代际租约。
- **修改方案**：
  1. 将函数签名升级为：
     ```python
     async def renew_lease(
         execution_id: int, worker_id: str, reclaim_count: int
     ) -> bool:
     ```
     在 `UPDATE execution_record ... WHERE` 中强制加入 `ExecutionRecord.reclaim_count == int(reclaim_count)`。
  2. 在 [`worker_main.py`](../../backend/agent_eval/worker_main.py#L40-L43) 中，即便用户显式设置了静态环境变量 `WORKER_ID=ae-worker-qa-1`，进程启动时也附加唯一启动后缀（如 `ae-worker-qa-1#<6位hex>`，若未含 `#` 自动拼接），从根源杜绝「重启后同名容器冒充前世 Worker」的边界情况；同时**必须同步兼容蓝绿发布链**：[`ops_cli.py`](../../backend/agent_eval/ops_cli.py) 的 `drain-old --keep-worker-id` / `drain --worker-id` 匹配规则升级为「精确匹配或前缀匹配 `k#`」，[`deploy/scripts/release.sh`](../../deploy/scripts/release.sh#L387-L399) 的 `wait_workers_registered` 剥离 `#<hex>` 后比对基础名（避免新 Worker 心跳等待超时或误将刚拉起的新 Worker 标为 `DRAINING`）。

#### Fix-3（P1 · 消除多 Worker 软抢占写放大）：抢占前 Valkey 槽位余量预检 + 精准限额锁定

- **根因定位**：[`queue.py:claim_batch()` L887–1124](../../backend/agent_eval/services/engine/queue.py#L887-L1124)（临界区 `L980–1115`）在申请 Redis 并发槽位之前先锁定最多 `max(limit * 4, 8)` 行并提交为 `RUNNING`，槽位不足再回滚为 `QUEUED`。10+ Worker 争抢窄配额项目/环境时，产生大量无意义的 `QUEUED → RUNNING → QUEUED` 写放大与 PG MVCC 死元组。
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

> **后续演进引用（`ARCH-008`）**：环境并发上限由全局 `ENVIRONMENT_CONCURRENCY_LIMIT` 下沉为 `environment.max_concurrency`、同项目多环境防队头阻塞抽样、Worker 容器自适配容量（`capacity.py`）、以及 200–500 长阻塞高并发下的控制面减负（`_apply_rls` 单条 `set_config`、按 `task_id` 去重汇总终止轮询与批量续租 `renew_leases_batch`），统一在 [`ARCH-008`](008-concurrency-governance-and-capacity.md) 规范。

#### Fix-4（P1 · 槽位丢失分级治理与幂等声明）：区分网络瞬断与真实槽位丢失

- **根因定位**：[`queue.py` L1324–1386](../../backend/agent_eval/services/engine/queue.py#L1324-L1386) 中并发槽位续期与重新获取均失败时仅打印 `logger.error`，缺乏策略控制；同时故障接管后重跑属于 At-Least-Once 语义，需为有状态被测 Agent 提供标准幂等键。
- **修改方案**：
  1. 在 `_renew_loop` 中区分两类异常：
     - **`ControlStoreError`（Valkey/Redis 瞬断）**：PG 租约健康时仅告警重试，不误杀长耗时用例；
     - **Valkey 可达但连续 `N >= 3` 次（约 45s）无法续期且无法重获槽位**：记录结构化告警 `CONCURRENCY_SLOT_LOST`；按配置项 `SLOT_LOSS_POLICY` 执行：
       - `WARN`（默认）：继续完成当前长耗时用例，优先保证长用例不白跑；
       - `YIELD`（严格限流模式）：主动取消当前在途协程并让出，交由队列安全重排，严格守住下游限流红线。
  2. 在模板运行时保留变量中新增 **`idempotency_key`**（格式：`exec-{execution_id}-r{reclaim_count}-t{turn_index}`），并在 `REF-003` 中文档化：对接有写副作用或计费扣减类 Agent 时，可在请求头模板配置 `"Idempotency-Key": "{{idempotency_key}}"`，使 At-Least-Once 故障接管对下游可实现幂等。

---

## 6. 支柱四：轻量 Kubernetes 快速上云与单机双模部署基线

> **实用优先原则**：当前阶段仍坚持**单机部署形式**——Docker Compose 与单节点/单机 Kubernetes 共享同一套极简架构（本地/PVC `/data/traces` + 单实例 PostgreSQL 18 + 单实例 Valkey 9 + `replicas: 1` 应用组）。先用最小改动做到「`kubectl apply -k deploy/k8s/base` 几分钟内拉起整套平台」，不提前堆叠复杂的多可用区分布式中间件。

### 6.1 单机 K8s 快速上云拓扑图

```mermaid
flowchart TB
    ING["Ingress / NodePort 入口\nWS & MCP 长连接透传"]

    subgraph K8S["单节点 Kubernetes（单机部署形态 · 同一套容器镜像）"]
        FE["frontend Deployment (replicas: 1)\nNginx 1.30 非 root · 阻断外部 /metrics"]
        API["api Deployment (replicas: 1)\n/health/live + /health/ready 优雅摘流 · EventBus 重连"]
        WQA["worker-qa / worker-dev Deployment (replicas: 1)\nterminationGracePeriodSeconds=1300"]
        CRON["cron Deployment (replicas: 1)\n定时派发 · 孤儿回收 · TTL 清理"]
        JOB["db-init Job\nalembic upgrade head + 双角色校验"]
        PVC[("PVC (ReadWriteOnce)\npg-data · valkey-data · trace-data (/data/traces)")]
        PG[("PostgreSQL 18 单实例\n(/var/lib/postgresql)")]
        VK[("Valkey 9 单实例\nAOF 持久化")]
    end

    ING --> FE --> API
    JOB -.迁移账号.-> PG
    API & WQA & CRON --> PG
    API & WQA & CRON --> VK
    API & WQA & CRON --> PVC
    PG & VK --> PVC
```

### 6.2 现阶段轻量上云必需交付项（4 项即可上 K8s）

#### 1. K8s 三分离探针与 `SIGTERM` 优雅摘流
- `GET /health/live`（Liveness）：**仅校验进程事件循环存活**，绝不查 DB / Valkey，杜绝依赖短暂抖动触发 K8s 误重启；
- `GET /health/ready`（Readiness）：校验 PG + Valkey 连通性且未处于 `shutting_down` 状态；收到 `SIGTERM` 时立即置 `shutting_down=True` 返回 `503`，配合 K8s `lifecycle.preStop: sleep 5` 完成 Service Endpoints 摘流，再由 Uvicorn 排空在途请求；
- `GET /health`：严格保留现有轻量公开健康探针契约（`{"status": "ok"|"degraded", "redis_mode": ...}`），向后兼容 [`release.sh`](../../deploy/scripts/release.sh) 与 Docker `HEALTHCHECK`；严禁未鉴权暴露缓存命中率或内部细节（`P3-07`，深度诊断统一收口至 `GET /api/v1/ops/health`）。

#### 2. `EventBus` 启动/断线自动重连 + PgBouncer 轻量兼容开关
- **修复 `EventBus` 启动/断线永久降级**：重构 [`core/event_bus.py` L68–73](../../backend/agent_eval/core/event_bus.py#L68-L73)，引入与 `control_store.py` 同款的后台指数退避重连循环（2s → 4s → … 上限 30s）。在 K8s 中即使 `api` Pod 先于 `valkey` Pod 就绪，WebSocket 实时推送也能在数秒后自动自愈恢复；
- **事务池参数预留**：连接池初始化显式透传可配 `POSTGRES_STATEMENT_CACHE_SIZE`（默认 `100`；若未来 K8s 外接 PgBouncer 事务池直接改 `0` 即可，本系统已遵守事务级 `set_config(..., true)` + `after_begin`，天然兼容无需改业务）。

#### 3. 容器可观测性（结构化 JSON 日志 + 轻量 `/metrics`）
- `LOG_FORMAT=json`（容器生产默认）向 `stdout` 输出单行 JSON（`ts`、`level`、`role`、`request_id`、`project_id`、`worker_id`、`execution_id`），直接对接 K8s 日志采集，零容器内日志文件写入；
- `METRICS_ENABLED=true` 挂载轻量 Prometheus 文本 `/metrics`（[`nginx/default.conf.template`](../../frontend/nginx/default.conf.template) 显式配置 `location = /metrics { return 403; }` 阻断公网访问及 SPA 回退，仅集群内网抓取），输出 `agent_eval_queue_depth{stage}`、`agent_eval_worker_in_flight{stage}`、`agent_eval_claim_rollback_total`、`agent_eval_orphan_reclaim_total`、`agent_eval_cache_requests_total{domain,result}`、`agent_eval_http_request_duration_seconds`（队列/Worker 集群指标在抓取时直接聚合 DB/Valkey，适配 `API_WORKERS > 1`）。

#### 4. 极简单机版 Kustomize 基线（`deploy/k8s/`）
以**单机 / 单 Node 即可一键拉起**为目标交付极简清单，无重型 CRD 依赖：
```text
deploy/k8s/base/
├── kustomization.yaml
├── configmap.yaml               # 非敏感配置（LOG_FORMAT=json 等）
├── secret.example.yaml          # SECRET_KEY / DB / Valkey / ADMIN_PASSWORD 模板
├── pvc.yaml                     # 单机 ReadWriteOnce PVC（pg-data / valkey-data / trace-data）
├── statefulset-postgres.yaml    # postgres:18-alpine 单实例（挂载 /var/lib/postgresql）
├── statefulset-valkey.yaml      # valkey/valkey:9-alpine 单实例（AOF + 密码校验）
├── job-db-init.yaml             # 迁移与双角色初始化（init-db）
├── deployment-api.yaml          # replicas: 1、live/ready 探针、preStop 摘流、非 root 只读根系统
├── deployment-worker-qa.yaml    # replicas: 1、terminationGracePeriodSeconds: 1300、挂载 trace-data
├── deployment-worker-dev.yaml   # replicas: 1、独立 DEV 池、挂载 trace-data
├── deployment-cron.yaml         # replicas: 1
├── deployment-frontend.yaml     # Nginx 1.30 非 root（replicas: 1）
├── services.yaml                # ClusterIP Services（含 postgres / redis / api / frontend）
└── ingress.example.yaml         # Ingress + WS/MCP 超时与禁缓冲注解示例
```

### 6.3 远期云原生高可用演进预留（待业务功能完善后按需实施）

以下重型分布式能力**不在本次 `ARCH-005` 交付范围**，待后续平台业务功能稳定、需要跨节点/多可用区扩容时再独立立项落地：
- **对象存储冷轨迹后端（`S3_OBJECT`）**：替代跨 Pod 的 `trace-data` PVC（当 `api`/`worker` 需要跨多台物理机水平扩容时引入）；
- **数据库读写分离（`DATABASE_READ_URL`）与 PgBouncer**：大盘高频只读分流；
- **Valkey Sentinel / Cluster + Sharded Pub/Sub**：高可用缓存与控制面无单点（本轮所有新 Lua 脚本已遵守单 Key 约束，届时无 `CROSSSLOT` 障碍）；
- **弹性与高可用编排扩展**：`cron` 双副本主备、`podAntiAffinity`、PDB、API HPA 与 Worker KEDA `ScaledObject`。

---

## 7. 配置项与可观测性扩展

### 7.1 新增环境变量（向后兼容，均提供安全默认值）

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `POSTGRES_IMAGE` | `postgres:18-alpine` | PostgreSQL 容器镜像（注意 `18+` 卷挂载点为 `/var/lib/postgresql`） |
| `POSTGRES_STATEMENT_CACHE_SIZE` | `100`（PgBouncer 设 `0`） | asyncpg prepared statement 缓存大小；未来接入 PgBouncer 事务池时设为 `0` |
| `CACHE_IMAGE` | `valkey/valkey:9-alpine` | 控制面与只读缓存容器镜像（兼容外部托管 `REDIS_URL` / Redis 8） |
| `CACHE_ENABLED` | `true` | 是否开启 `ReadCache` 精准读缓存（无 Valkey/Redis 时自动直穿 PG） |
| `CACHE_AUTHZ_TTL_SECONDS` | `60` | 三层 RBAC 权限快照缓存 TTL（秒） |
| `CACHE_ASSET_TTL_SECONDS` | `120` | L2 共享资产只读解析缓存 TTL（秒） |
| `CACHE_STATS_TTL_SECONDS` | `30` | 大盘/多领域统计聚合缓存 TTL（秒） |
| `WORKER_MICRO_CACHE_TTL_SECONDS` | `5` | Worker 进程内只读微缓存 TTL（秒） |
| `SLOT_LOSS_POLICY` | `WARN` | Valkey 可达但槽位连续丢失时的策略：`WARN` \| `YIELD` |
| `LOG_FORMAT` / `METRICS_ENABLED` | `text`（容器 `json`） / `false` | 云原生 JSON 结构化日志与 Prometheus `/metrics` 开关 |

### 7.2 可观测性接口（`/health/*`、`/ops/health`、`/ops/workers` 与 `/metrics`）

- **公开探针（严格最小暴露，延续 `P3-07` 安全红线）**：`GET /health/live`（仅校验事件循环存活，零外部 IO）、`GET /health/ready`（校验 PG + Valkey + 非停机摘流态，就绪返回 `200`，否则 `503`）与 `GET /health`（保留现有 `{"status": "ok"|"degraded", "redis_mode": ...}`），均**严禁未鉴权回显内部架构、缓存与存储详情**；
- **鉴权运维诊断（`GET /api/v1/ops/health`，平台 `ops:platform:read`）**保持现有字段（`status`/`db`/`redis`/`redis_mode`/`inline_worker` 等）并补充非敏感运行状态：
  - `cache.enabled`、`cache.mode`（`valkey`/`redis`/`disabled`）、`cache.hit_ratio`、`cache.errors`、`event_bus.remote_enabled`
- `GET /api/v1/ops/workers`（平台 `ops:workers:read`）补充队列健康度字段：
  - 每个 Worker 上报 `claim_success_total`、`claim_rollback_total`、`reclaim_takeover_total`、`slot_loss_events`，便于上线后量化验证写放大降低效果；
- `GET /metrics`（`METRICS_ENABLED=true` 时启用，Nginx 默认阻断公网访问）：输出标准 Prometheus 文本指标。

---

## 8. 安全风险矩阵（Security Risk Matrix）

| 编号 | 风险场景 | 潜在后果 | 强制缓解措施 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| **SEC-01** | 缓存 Key 未隔离租户或误复用 | 租户 A 读到租户 B 的资产/统计/权限 | 所有业务 Key 强制包含 `p_{project_id}` / `d_{domain_id}`（`domains_overview` 强制 `u_{user_id}`）；缓存后仍强制注入 PG 4-GUC RLS | 跨项目/跨用户并发读取 + Key 隔离单测 |
| **SEC-02** | 角色降权、移出成员或账号停用后权限缓存未失效 | 离职或被移出用户在 TTL 窗口内仍越权访问 | `get_current_user()` 实时查停用/`token_version`/PAT 吊销；全部角色与成员写接口同事务后触发 `bump_epoch()` 令快照 O(1) 瞬间失效 | 改权/踢人后 0ms 立刻请求返回 `403`/`401` |
| **SEC-03** | 明文 API Key / 环境密钥误写入 Valkey/Redis | AOF 或只读泄露导致全平台密钥暴露 | `ReadCache` 仅允许存储脱敏 DTO 或密文态字段；严禁缓存任何明文密钥 | 单测断言 Valkey 全量 Key value 不包含明文测试 Key |
| **SEC-04** | PG 18 升级后角色权限漂移 / 卷挂载错位 | 应用误以 `BYPASSRLS` 身份运行或容器拒启 | 启动期强制通过 `verify_rls_runtime_role()` 熔断；`pg_data` 严格挂载至 `/var/lib/postgresql` | 真实 PG 18 容器运行 `test_tenant_isolation.py` |
| **SEC-05** | Valkey 9 与 Lua 5.1 沙箱兼容性差异 | 分布式锁或并发槽位脚本异常导致双主/限流失效 | 全量控制面 Lua + 新增 `_AVAILABLE_SLOTS_SCRIPT` 保持单 Key 风格，在真实 Valkey 9 容器回归 | 真实 Valkey 9 容器执行 `test_control_store` + 并发压测 |
| **SEC-06** | 僵尸 Worker 复活或同名容器重启续租成功 | 脑裂写回覆盖新 Worker 结果或脏轨迹 | `renew_lease` 强制校验 `(worker_id, reclaim_count)`；`_adopt_execution` 行锁校验 `expected_reclaim_count` 并清场旧子表 | 故障注入单测模拟同 ID 假死恢复与脑裂写回 |
| **SEC-07** | `/metrics` 指标端点直接暴露公网 | 泄露内部租户数量、队列与拓扑信息 | Nginx 反代模板显式 `location = /metrics { return 403; }` 阻断外部与 SPA 回退，仅集群内网抓取 | Nginx 规则与路由访问控制回归 |

---

## 9. 分期交付路线与自动化验收标准

### 9.1 分期实施计划

- **Phase 1（P0 · 多 Worker 并发接管加固 + `EventBus` 自动重连）**：
  - 落地 Fix-1（`_adopt_execution` 清场 `TurnTrace`/`JudgeResult`/`FactResult` + 冷盘 `.json.zst`/`.journal.json.zst` Reset）、Fix-2（`renew_lease` 补全 `reclaim_count` 围栏 + 实例启动唯一标识 + `ops_cli`/`release.sh` 兼容）、Fix-3（`_AVAILABLE_SLOTS_SCRIPT` 预检减写放大）、Fix-4（槽位丢失分级策略 + `idempotency_key`），并修复 `EventBus` 启动与断线自动重连。
- **Phase 2（P1 · 精准多租户读缓存 + K8s 探针与可观测性）**：
  - 新增 `agent_eval/core/cache.py`；依次接入三层 RBAC 权限快照、L2 资产解析、统计大盘/`domains_overview` 与 Worker 5s 微缓存及全部 `bump_epoch()` 失效钩子；
  - 落地 `GET /health/live`、`GET /health/ready`（含 `SIGTERM` 优雅摘流）、`POSTGRES_STATEMENT_CACHE_SIZE` 配置、`LOG_FORMAT=json` 与受保护的 Prometheus `/metrics`。
- **Phase 3（P1 · 全栈底座升级 + 极简单机 K8s 清单交付）**：
  - 升级 `docker-compose.yml` & `docker-compose.prod.yml`（`postgres:18-alpine` 含 `/var/lib/postgresql` 卷路径适配 + `valkey/valkey:9-alpine`）、`backend/Dockerfile`（`python:3.14-slim` + `uuid.uuid7()`）、`frontend/Dockerfile`（`node:26-alpine` + `nginx-unprivileged:1.30-alpine`）、`frontend/package.json`（`Vite 8` + `TS 5.9` + `vue-tsc 2.2` + `ECharts 6`）；
  - 交付极简单机可运行 `deploy/k8s/base/`（PVC + PG 18 + Valkey 9 + `db-init` Job + `api`/`worker`/`cron`/`frontend` Deployments + Ingress 示例），并同步更新 `GUIDE-003` 与 `README.md`。
- **Phase 4（P2 · Tailwind CSS v4 样式引擎迁移）**：
  - 独立迁移 Tailwind CSS v3 → v4（`@tailwindcss/vite` + `@theme` CSS-first 配置，移除独立 PostCSS/Autoprefixer），通过 `typecheck && test:unit && build` 与主链路 E2E 验证后收口。

### 9.2 自动化验收标准（Definition of Done）

1. **新增多 Worker 故障接管测试套件 `backend/tests/test_worker_takeover_resilience.py`**：
   - 模拟 Worker A 写入 Turn 1~3 后崩溃 → `reclaim_orphans` 回收（`reclaim_count=1`）→ Worker B 接管后仅跑 2 轮完成 → **断言 `turn_trace` 仅存在 2 轮且冷盘 `.json.zst`/`.journal` 无残留 Turn 3**；
   - 模拟同 `worker_id` 的旧代际协程调用 `renew_lease(exec_id, worker_id, reclaim_count=0)` → **断言返回 `False` 且无法续租**；
   - 模拟 8 个并发 Worker 争抢 `project_limit=2` 的 20 条 `QUEUED` 用例 → **断言同时 `RUNNING` 数恒 `<= 2` 且 `claim_rollback_count` 显著收敛**；
   - 模拟 `SLOT_LOSS_POLICY=YIELD` 下连续 3 次槽位丢失 → **断言在途协程安全让出且不产生脏终态**。
2. **新增多租户缓存与 K8s 就绪测试套件 `backend/tests/test_multitenant_cache.py` & `backend/tests/test_k8s_readiness.py`**：
   - 验证角色改权、踢出成员、停用项目/域、L2 资产更新、任务收口后，Epoch 递增使关联缓存 **0ms 立即失效**；
   - 验证缓存命中路径下不同项目/域/用户（含 `domains_overview`）严禁串数据、不绕过 PG RLS、Valkey 全量载荷 **零明文密钥**、Valkey 断连 **Fail-Open 回源**；
   - 验证 `/health/live` 在依赖断开时仍返回 `200`，`/health/ready` 在收到 `SIGTERM` 或依赖断开时返回 `503`，`GET /health` 不暴露内部缓存细节；
   - 验证 `EventBus` 在 Valkey 晚于 API 启动或重启后可自动重连并恢复跨连接事件广播；
   - 验证 `deploy/k8s/base/` 全部 YAML 语法与安全基线校验（`runAsNonRoot: true`、`readOnlyRootFilesystem: true`、`drop: [ALL]`、`terminationGracePeriodSeconds: 1300`）。
3. **全栈集成回归**：
   - 低权限 `agenteval_app` 下 `pytest -q`、`pytest -m postgres_rls`、`ruff check`、`mcp_selftest.py`、`api_smoke.py` 及前端 `npm run typecheck && npm run test:unit && npm run build` 全部通过（并在真实容器环境中验证 `postgres:18-alpine` / `valkey/valkey:9-alpine` / `python:3.14-slim` / `nginx-unprivileged:1.30-alpine`）。
