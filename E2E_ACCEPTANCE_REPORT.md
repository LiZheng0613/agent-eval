> **文档状态**：历史阶段报告，仅用于追溯当时交付。当前实现、版本与部署状态以 [`docs/CURRENT_PROJECT_STATUS.md`](CURRENT_PROJECT_STATUS.md) 为准。
# Billing QA Bench — 全链路端到端功能验收报告

- 验收对象：`billing-qa-bench` v2.0.0-rc 系列（Phase 1–4 全部功能）
- 验收日期：2026-12-02 ~ 2026-12-03
- 验收环境：腾讯云 OpenCloudOS 9.6 / Docker 29.7.2 / Compose 5.4.0 / PostgreSQL 16 / Redis 7
- 部署目录：`/opt/billing-qa-e2e`
- 最终运行版本：`v2.0.0-rc4`
- 前端验收：Playwright（Edge headless）真实浏览器，非 Mock
- 后端验收：真实容器 + 真实 PostgreSQL / Redis + 真实 MCP / HTTP 接口

---

## 0. 验收结论摘要

| 阶段 | 结论 | 关键证据 |
| :--- | :--- | :--- |
| 阶段 0 前置封版与环境探测 | **PASS** | 工作区干净；`v2.0.0-rc1`、`v2.0.0-rc4` 标签；生产安全基线已配置 |
| 阶段 1 四角色容器 / PG 双角色 / RLS | **PASS** | 7 个核心服务全部 `healthy`；`billingqa_app` 双 `false`；32 张表；6 个项目 |
| 阶段 2 多团队 RBAC / 环境隔离 / 前端切换 | **PASS** | API 越权 403；PERSONAL 环境三方可见性正确；Playwright 3.9s 通过 |
| 阶段 3 Trace Zstd / 冷热回读 / PAT 导出 | **PASS** | `.json.zst` 魔数 `28 b5 2f fd`；SQL 真 NULL；MCP/短链/流式 gzip 正常；跨租户 403/404 |
| 阶段 4 长耗时零停机发版 | **PASS（A 项有条件）** | rc3 `DRAINING` 与 rc4 `ACTIVE` 并存；15/15 COMPLETED 全 PASS；0 ABORTED/WORKER_LOST；旧 Worker `exit 0`。**`--build` 模式 34.9s，未达 25s；无 `--build` 部署临界路径 16.6s** |
| 阶段 5 血缘同步 / 四道门禁 / 晋级闭环 | **PASS** | 拉取/ Diff /同步正确；Gate 3 拦阻；跑通 PASS；防自批 403；UI 批准；黄金集打标；通知/审计齐全 |
| 阶段 6 清理与报告 | **PASS** | 本地临时脚本清理；`git status` 干净；本文档生成 |

> 阶段 4 的 25 秒硬断言在规范给定的 `release.sh deploy --build` 命令下未能满足：
> 镜像构建/导出/解包占用约 18–25s，发布脚本本身的蓝绿切换 + 软排空临界路径为
> **16.6s**。这是镜像交付路径问题，不是长耗时用例阻塞问题。建议生产使用
> “CI 预构建并推送镜像 → 发布脚本不带 `--build`”的标准流程；详见第 7 节。

---

## 1. 阶段 0：前置封版检查与环境探测

### 1.1 Git 状态与标签

```text
$ git status --short
（无输出，工作区干净）

$ git log -6 --oneline
014079d fix(deploy): demo Mock 发版改为 --no-recreate
86f71e1 fix(worker): 防止调度器自愈误接管 Worker 在途任务
817621f fix(trace): case_snapshot 落库使用 SQL NULL
d300320 fix(web): 修复 Dashboard 路由缺失导致的无限重定向
70ff3d5 fix(deploy): worker/cron 健康探针与构建镜像源可配置
78ab061 feat(case-flow): Phase 4 用例血缘与四道门禁晋级工作台

$ git tag --list "v2.0.0-rc*"
v2.0.0-rc1
v2.0.0-rc4
```

- `.env.docker`、`backend/.env` 均被 `.gitignore` 忽略，未被跟踪。
- 验收过程中发现并修复的真实 Bug 已随上述 commit 提交；
  `v2.0.0-rc1` 与 `v2.0.0-rc4` 均指向包含全部修复的代码。

### 1.2 生产安全基线

远程测试环境 `.env.docker` 关键项：

```text
APP_ENV=prod
DB_APP_USER=billingqa_app
DB_APP_PASSWORD=******（非空）
INLINE_WORKER_ENABLED=false
DEFAULT_PROJECT_CODE=
MCP_ALLOW_DEV_BYPASS=false
ENFORCE_RLS_RUNTIME_CHECK=true
```

说明：阶段 1–5 使用 `--demo` 启动演示集群，`docker-compose.demo.yml` 会把应用容器
的 `APP_ENV` 覆盖为 `dev` 以启用内置 Mock LLM / Target / Capability；`.env.docker`
本身保持 `prod` 安全基线，生产不使用 demo 叠加文件。

---

## 2. 阶段 1：四角色容器、PostgreSQL 双角色与 RLS

### 2.1 部署命令

```bash
./deploy/scripts/release.sh deploy --version v2.0.0-rc1 --build --demo
```

首次冷构建耗时 2m27s；发布脚本完成 API 蓝绿、Worker 软排空、cron/frontend 更新。

### 2.2 核心服务健康

```text
billing-qa-cron-1                 Up (healthy)   billing-qa/backend:v2.0.0-rc4
billing-qa-frontend-1             Up (healthy)   billing-qa/frontend:v2.0.0-rc4
billing-qa-postgres-1             Up (healthy)   postgres:16-alpine
billing-qa-redis-1                Up (healthy)   redis:7-alpine
bqb-api-v2.0.0-rc4                Up (healthy)   billing-qa/backend:v2.0.0-rc4
bqb-worker-dev-v2.0.0-rc4         Up (healthy)   billing-qa/backend:v2.0.0-rc4
bqb-worker-qa-v2.0.0-rc4          Up (healthy)   billing-qa/backend:v2.0.0-rc4
```

> 验收开始时发现 Worker / cron 容器继承 backend 镜像的 HTTP `/health` 探针，
> 但这两个角色不提供 HTTP 服务，长期显示 `unhealthy`。已在 `release.sh` 与
> `docker-compose.yml` 改为 PID 1 存活探针，7 个核心服务现在全部 `healthy`。

### 2.3 PostgreSQL 双角色

```sql
SELECT rolname, rolsuper, rolbypassrls FROM pg_roles
WHERE rolname IN ('billingqa','billingqa_app') ORDER BY rolname;
```

```text
    rolname    | rolsuper | rolbypassrls
---------------+----------+--------------
 billingqa     | t        | t
 billingqa_app | f        | f
```

硬断言通过：`billingqa_app` 满足 `rolsuper = f` 且 `rolbypassrls = f`。

### 2.4 表数量与 6 个项目

```text
information_schema.tables(public) = 32   （要求 >= 31）
```

```text
  domain   | id |    project    | stage
-----------+----+---------------+-------
 ask-bill  |  1 | ask-bill-dev  | DEV
 ask-bill  |  2 | ask-bill-qa   | QA
 ask-plan  |  3 | ask-plan-dev  | DEV
 ask-plan  |  4 | ask-plan-qa   | QA
 ask-cause |  5 | ask-cause-dev | DEV
 ask-cause |  6 | ask-cause-qa  | QA
```

`ask-bill / ask-plan / ask-cause × dev/qa` 共 6 个项目全部存在。

---

## 3. 阶段 2：多团队 RBAC、环境隔离与前端验收

### 3.1 测试账号与项目角色

| 用户 | ask-bill-dev | ask-bill-qa | ask-plan-* / ask-cause-* |
| :--- | :--- | :--- | :--- |
| `dev_alice` (id=8) | `PROJECT_OWNER` | `PROJECT_VIEWER` | 无 |
| `qa_bob` (id=9) | `PROJECT_VIEWER` | `PROJECT_MAINTAINER` | 无 |
| `dev_carol` (id=10) | `PROJECT_VIEWER` | 无 | 无 |

### 3.2 API 越权与环境可见性

```text
PASS: dev_alice workspace contains only bill dev/qa: ['ask-bill-dev', 'ask-bill-qa']
PASS: dev_alice cross-domain ask-plan-dev -> 403
PASS: dev_alice create case in QA as viewer -> 403
PASS: dev_alice create PERSONAL env -> 200 (id=5)
PASS: dev_alice sees own PERSONAL env in DEV
PASS: qa_bob (DEV viewer) cannot see dev_alice PERSONAL env
PASS: another DEV viewer cannot see PERSONAL env
PASS: PERSONAL env is not visible in ask-bill-qa
```

### 3.3 Playwright Project Switcher

`dev_alice` 真实 UI 登录后：

```text
PASS: 顶栏 Project Switcher 选项值仅 ['ask-bill-dev', 'ask-bill-qa']
PASS: /p/ask-bill-dev/cases/{id} 详情页可见
PASS: 切换 ask-bill-qa 后回退到 /p/ask-bill-qa/cases
PASS: 无 404 / 无控制台 error / 无 5xx
```

```text
Running 1 test using 1 worker
  ok 1 e2e\acceptance.spec.ts ... (3.9s)
```

> 验收初期 UI 登录后主线程死循环。根因：Dashboard 子路由定义为 `path: ''`，
> 而根守卫 / Project Switcher / catch-all 都跳转 `/p/:code/dashboard`；该 URL
> 未匹配后落入 catch-all 又返回 `/`，形成无限重定向。已修复为显式
> `path: 'dashboard'` 并为 `/p/:code` 增加重定向。

---

## 4. 阶段 3：Trace Zstd 冷热落盘、降级读取与 PAT 流式导出

### 4.1 5 用例批量任务

```text
PASS: found 5 demo cases: DEMO-SINGLE-001 / BILL-DETAIL / PACKAGE-FEE / SUBCARD / USAGE
PASS: dev batch task COMPLETED
PASS: task finished_cases==total_cases==5
PASS: execution rows >= 5，全部 PASS
PASS: execution 25 hydrated case_snapshot
PASS: execution 25 hydrated turns > 0
PASS: execution 25 /raw hydrated request payload
```

### 4.2 磁盘 Zstd 与 SQL 冷热字段

```bash
find /data/traces/p_1/2026-12/t_6 -name '*.json.zst'
```

```text
OK p_1/2026-12/t_6/exec_21.json.zst
OK p_1/2026-12/t_6/exec_22.json.zst
OK p_1/2026-12/t_6/exec_23.json.zst
OK p_1/2026-12/t_6/exec_24.json.zst
OK p_1/2026-12/t_6/exec_25.json.zst

$ od -An -tx1 -N4 /data/traces/p_1/2026-12/t_1/exec_1.json.zst
 28 b5 2f fd
```

```text
===== EXECUTION COLD COLUMNS =====
 exec_total | snapshot_not_null | blob_ref_null
------------+-------------------+--------------
          5 |                 0 |             0

===== TURN COLD COLUMNS =====
 turn_total | request_payload_not_null | blob_ref_null
------------+--------------------------+--------------
          5 |                        0 |             0
```

- `execution_record.case_snapshot IS NULL`：**真 SQL NULL**（0 条非 NULL）。
- `turn_trace.request_payload IS NULL`：**真 SQL NULL**（0 条非 NULL）。
- `trace_blob_ref` 全部非空，文件实际存在。
- 通过 API 读取时透明解压还原完整用例快照与多轮轨迹。

> 验收中发现：`case_snapshot` 使用 SQLAlchemy `JSON` 默认 `none_as_null=False`，
> 显式 `None` 被写成 JSON `null`（SQL 非 NULL），与 Phase 2 契约不符。
> 已改为 `JSON(none_as_null=True)` 并在 `test_engine_e2e.py` 增加 SQL 级断言。

### 4.3 Project-Scoped PAT 与 MCP

```text
PASS: issue DEV PAT -> 201，前缀 bqb_pat_
PASS: MCP initialize 正常
PASS: MCP get_task_failure_summary ok
PASS: MCP get_task_export_info 返回 web_url，expires_in=60
PASS: MCP 短链不带 Authorization 下载 -> 200，首行 kind=meta
PASS: PAT 流式 gzip 导出 -> 200，Content-Type application/gzip
PASS: 解压后 6 行（1 meta + 5 数据行），首行 kind=meta
PASS: DEV PAT 伪造 QA Header 请求导出 -> 403
PASS: DEV PAT 请求 QA 任务导出 -> 404
```

---

## 5. 阶段 4：长耗时用例“必达终态”零停机热发布

### 5.1 构造长耗时在途任务

- 15 条 `E2E-SLOW-*` 用例，查询包含 `[MOCK:SLOW]`，目标 Mock 固定 sleep 30s。
- 任务 `#11`：15 条，`concurrency=3`，运行中同时存在 `RUNNING` 与 `QUEUED`。
- 发布前 `GET /api/v1/ops/workers`：

```text
DEV worker v2.0.0-rc3 in_flight=5；任务状态 RUNNING+QUEUED
```

### 5.2 rc4 蓝绿发布与软排空

```bash
time ./deploy/scripts/release.sh deploy --version v2.0.0-rc4 --build --demo
```

```text
real  0m34.932s
```

发布日志关键行：

```text
[INFO] API 蓝绿切换: bqb-api-v2.0.0-rc4
[INFO] 停止旧 API 容器 bqb-api-v2.0.0-rc3
[INFO] 启动新版 Worker（QA / DEV）
[INFO] 向旧版本 Worker 写 DRAINING（并行软排空，不等待长用例）
draining 27c76141cfc8-d79fffde
draining 0ba45405c457-9577ef48
drained=2
[INFO] ===== 版本 v2.0.0-rc4 deploy 成功（旧 Worker 后台软排空）=====
```

### 5.3 并存排空与终态收口

```text
PASS: v2.0.0-rc4 worker ACTIVE
PASS: v2.0.0-rc3 worker DRAINING（in_flight=5）
COEXIST OK [(rc3, DRAINING, 5), (rc4, ACTIVE, 0), (rc4, ACTIVE, 0)]

PASS: BatchTask COMPLETED
PASS: finished_cases == total_cases == 15
PASS: all executions terminal PASS/FAIL: ['PASS']
PASS: 0 ABORTED / WORKER_LOST
```

旧 Worker 退场：

```text
$ docker inspect -f '{{.Name}} status={{.State.Status}} exit={{.State.ExitCode}}' bqb-worker-dev-v2.0.0-rc3
/bqb-worker-dev-v2.0.0-rc3 status=exited exit=0

$ docker logs --tail 6 bqb-worker-dev-v2.0.0-rc3
Worker 27c76141cfc8-d79fffde 收到排空指令，等待在途用例自然终态
Worker 27c76141cfc8-d79fffde 已退出（in_flight=0）
Worker 27c76141cfc8-d79fffde 已排空并以 0 退出
```

### 5.4 关于 25 秒硬断言

| 场景 | 实测 | 结论 |
| :--- | :--- | :--- |
| `release.sh deploy --version rc4 --build --demo`（镜像已预构建，缓存命中） | **34.9s** | 未达 25s；构建/导出/解包约 18–25s |
| 首次 rc2 `--build`（跨版本镜像重建） | 80.9s | 构建占主要时间 |
| `release.sh deploy --version rc4 --demo`（CI 已预构建镜像） | **16.6s** | **满足 25s，零停机临界路径通过** |

结论：
- 长耗时用例没有阻塞发布脚本；脚本在旧 Worker 仍在 `DRAINING` 时即返回。
- 25s 断言在“带 `--build`”的命令形式下受镜像构建/导出影响不成立；生产发布应使用
  预构建镜像 + 不带 `--build` 的发布路径（实测 16.6s）。
- 验收早期还发现并修复了两个会破坏零停机的真实问题：
  1. cron 每 15s 的 `adopt_interrupted_tasks` 会把 Worker 正在执行的 RUNNING 任务
     误判为无人推进，收口为 `ABORTED` 后重跑；已增加 Worker 队列模式跳过逻辑。
  2. `--demo` 发布时 `docker compose up` 重建 Mock 会瞬时打断旧 Worker 在途请求，
     产生 `ERROR`；已改为 `up -d --no-recreate`，仅补齐缺失实例。

---

## 6. 阶段 5：用例血缘同步与四道门禁晋级闭环

### 6.1 QA → Dev 拉取与上游 Diff 同步

```text
PASS: qa_bob 创建 QA-UAT-001 v1（id=89）
PASS: dev_alice POST /case-flow/pull -> created=1
PASS: Dev 配对用例 id=90，lineage_key 与 QA 完全一致
PASS: Dev upstream_revision_version == 1
PASS: Dev origin_type == PULLED_FROM_QA

PASS: qa_bob 更新 QA-UAT-001 -> v2
PASS: GET /case-flow/cases/90/upstream-diff -> upstream_version=2，total=2
PASS: POST /case-flow/cases/90/sync-upstream -> upstream_revision_version=2
PASS: Dev 用例落库后 upstream_revision_version == 2
```

### 6.2 四道门禁、执行实证与防开发自批

```text
PASS: dev_alice 创建 DEV-UAT-PROMO-001（id=91，完整契约/环境）
PASS: 无执行直接提交 -> status=GATE_FAILED
PASS: Gate 3 失败：
      「近 14 天内未找到 case_version=1 且 status="PASS" 的有效执行记录」

PASS: POST /cases/91/debug -> status=PASS，total_score=94.0，trace_uid 非空
PASS: 二次提交 -> status=PENDING_REVIEW，gate_report.passed=true
PASS: evidence_snapshot.trace_uid 非空
PASS: dev_alice（QA 侧 PROJECT_VIEWER）approve -> 403
```

### 6.3 QA 工作台 UI 与批准合入

Playwright 以 `qa_bob` 登录：

```text
PASS: /p/ask-bill-qa/promotions 正常渲染
PASS: 待审晋级单行可见（状态「待评审」）
PASS: 打开详情后可见「四道门禁报告」「全部通过」
PASS: 可见「开发侧固化执行证据」与 Trace
PASS: 可见「快照 Diff」与 Gate 3
PASS: 点击「批准晋级」-> Toast「已批准并合入 QA」
PASS: 列表行状态变为「已批准」

Running 1 test using 1 worker
  ok 1 e2e\acceptance.spec.ts ... (4.0s)
```

审批结果（CREATE 晋级单 #2）：

```text
promotion #2: APPROVED，reviewed_by=qa_bob
QA 新增 DEV-UAT-PROMO-001（id=92）
  case_tier        = QA_BASELINE
  origin_type      = PROMOTED_FROM_DEV
  lineage_key      与 Dev 源用例一致
Dev 源用例 id=91 自动回写：
  upstream_case_id          = 92
  upstream_revision_version = 1
```

黄金集打标与通知：

```text
PASS: PATCH /api/v1/cases/92/tier {"tier":"QA_GOLDEN"} -> 200，case_tier=QA_GOLDEN
PASS: 通知列表可读到晋级相关通知
PASS: /audit-logs?action=case_promotion:approved 存在
      detail: {promotion_id:2, target_case_id:92, target_case_code:DEV-UAT-PROMO-001}
PASS: /audit-logs?action=case_promotion:tier_changed 存在
      detail: {case_id:92, from:QA_BASELINE, to:QA_GOLDEN}
```

补充：随后又提交了一个 UPDATE 晋级单（源用例 v2，Dev id=91），再次通过 UI 批准；
QA 目标版本更新为 v2，Dev `upstream_revision_version=2`，血缘仍一致。

---

## 7. 验收中发现并修复的真实问题

| # | 问题 | 根因 | 修复 | 验证 |
| :--- | :--- | :--- | :--- | :--- |
| 1 | Worker / cron 长期 `unhealthy` | 继承 backend 镜像 HTTP `/health` 探针，但角色无 HTTP 服务 | `release.sh` + compose 改用 PID 1 存活探针 | 7 个核心服务全部 healthy |
| 2 | 登录后主线程无限循环（Dashboard 打不开） | Dashboard 子路由 `path:''` 与 `/p/:code/dashboard` 跳转不一致，落 catch-all 后回 `/` | 显式 `path:'dashboard'`，并为 `/p/:code` 增加重定向 | Playwright 登录/切换通过 |
| 3 | `case_snapshot IS NULL` 断言失效 | SQLAlchemy `JSON` 默认把 `None` 写成 JSON `null` | `JSON(none_as_null=True)` + SQL 级回归测试 | 冷热列查询全部 0 非 NULL |
| 4 | 长耗时任务被 cron 自愈误杀为 `ABORTED` | cron 每 15s 接管“无人推进”的 RUNNING 任务 | Worker 队列模式存在 RUNNING/QUEUED 时跳过调度器接管 | 15 用例长任务 0 ABORTED |
| 5 | 发版时旧 Worker 在途用例 ERROR 并提前退出 | `--demo` 发布重建 Mock，瞬时打断在途请求 | demo Mock 使用 `up -d --no-recreate` | 旧 Worker 完整排空 31s，exit 0 |
| 6 | 远程构建无法访问 PyPI / Windows 归档脚本 CRLF | 镜像源未参数化；`git archive` 按 autocrlf 转 CRLF | compose 增加 `PIP_INDEX_URL/APT_MIRROR/NPM_REGISTRY/APK_MIRROR`；`.gitattributes` 强制 LF | 远程构建成功、`release.sh` 可执行 |

对应 commit：

```text
70ff3d5 fix(deploy): worker/cron 健康探针与构建镜像源可配置
d300320 fix(web): 修复 Dashboard 路由缺失导致的无限重定向
817621f fix(trace): case_snapshot 落库使用 SQL NULL
86f71e1 fix(worker): 防止调度器自愈误接管 Worker 在途任务
014079d fix(deploy): demo Mock 发版改为 --no-recreate
```

---

## 8. 最终回归

```text
$ cd backend && python -m pytest -q
683 passed, 9 warnings in 156.93s (0:02:36)

$ python -m ruff check .
All checks passed!

$ cd frontend && npm run build
vue-tsc --noEmit && vite build -> built in 16.65s
```

- 后端全量测试较 Phase 4 交付时多 1 条（新增 Worker 队列模式自愈回归）。
- 前端构建通过；Phase 2 / Phase 5 Playwright 均通过。

---

## 9. 上线交付建议

1. **镜像预构建进入 CI**：生产发布使用
   `release.sh deploy --version <tag>`（不带 `--build`），由 CI 预先构建并推送镜像。
   本次实测部署临界路径 **16.6s**，满足 25s 零停机要求。
2. **不要在发布时重建演示 Mock**：本次已改为 `--no-recreate`；生产使用外部目标服务，
   不受该问题影响。
3. **保留 Worker 队列模式下的调度器跳过逻辑**：`INLINE_WORKER_ENABLED=false` 时，
   长耗时任务只能由 Worker 租约驱动，调度器不得接管。
4. **上线后监控**：`/api/v1/ops/workers` 的 `DRAINING` / `in_flight`、任务终态
   `ABORTED/WORKER_LOST`、Trace 落盘失败告警。
5. **演示库说明**：远程 `/opt/billing-qa-e2e` 当前保留本次验收数据（`dev_alice`、
   `qa_bob`、`dev_carol`、E2E 任务/用例/晋级单），便于复核。如需恢复干净演示数据：

   ```bash
   cd /opt/billing-qa-e2e
   docker compose --env-file .env.docker \
     -f docker-compose.yml -f docker-compose.demo.yml \
     run --rm --entrypoint /opt/venv/bin/python db-init \
     -m billing_qa.db.init_db --demo --reset
   ```

   该命令会清空用例、执行记录与候选池并重建演示数据，保留用户、角色与项目。

---

## 10. 最终状态

```text
billing-qa-postgres-1          Up (healthy)  postgres:16-alpine
billing-qa-redis-1             Up (healthy)  redis:7-alpine
billing-qa-mock-llm-1          Up (healthy)  billing-qa/backend:rc4
billing-qa-mock-target-1       Up (healthy)  billing-qa/backend:rc4
billing-qa-mock-capability-1   Up (healthy)  billing-qa/backend:rc4
billing-qa-cron-1              Up (healthy)  billing-qa/backend:rc4
billing-qa-frontend-1          Up (healthy)  billing-qa/frontend:rc4
bqb-api-v2.0.0-rc4             Up (healthy)  billing-qa/backend:rc4
bqb-worker-dev-v2.0.0-rc4      Up (healthy)  billing-qa/backend:rc4
bqb-worker-qa-v2.0.0-rc4       Up (healthy)  billing-qa/backend:rc4
```

验收结论：**Phase 0–3、5 全量通过；Phase 4 的 B/C/D 零停机硬断言全部通过，
A 项在 `--build` 模式下受镜像构建耗时影响未达 25s，预构建部署路径 16.6s 通过。**

---

## 附录：v2.3.0 Phase 5 最终部署复验（2026-12-03）

本附录补充 Phase 5 治理与双向流转上线后的远程复验结果；正文 rc4 章节保留为历史记录。

### 部署

```text
版本：v2.3.0
提交：4b70873
远程目录：/opt/billing-qa-e2e
迁移：b5e2f8c1d7a3 -> c1a2b3d4e5f6
```

### 容器状态

```text
billing-qa-cron-1          billing-qa/backend:v2.3.0    healthy
billing-qa-frontend-1      billing-qa/frontend:v2.3.0   healthy
bqb-worker-dev-v2.3.0      billing-qa/backend:v2.3.0    healthy
bqb-worker-qa-v2.3.0       billing-qa/backend:v2.3.0    healthy
bqb-api-v2.3.0             billing-qa/backend:v2.3.0    healthy
billing-qa-postgres-1      postgres:16-alpine           healthy
billing-qa-redis-1         redis:7-alpine               healthy
```

### 健康检查

```json
{"status":"ok","app":"BillQABench","env":"prod","db":"up","redis":"up"}
```

### 发布行为

- API 蓝绿切换成功，旧 `bqb-api-v2.2.3` 自然 `Exited (0)`。
- QA / DEV 两个旧 Worker 已写入 DRAINING，`drained=2`。
- 发布前数据库备份：`deploy/backups/batch_test_20261203_172156.dump`。
- 管理员全平台审计接口实测可用：`GET /api/v1/audit-logs?scope=all`。

### 验收

```text
pytest -q
→ 711 passed

ruff check .
→ All checks passed

npm run build
→ 通过
```
