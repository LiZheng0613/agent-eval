---
doc_id: ARCH-001
title: 三层权限体系、全资产统一协作流转、自助注册与 MCP 令牌架构设计
status: Proposed
version: 1.0.0
created: 2026-12-05
updated: 2026-12-05
superseded_by: docs/architecture/009-unified-approval-and-asset-governance.md
scope: Backend / Frontend / Database / MCP / Security
supersedes:
  - docs/user-management/DESIGN.md (RBAC 两级旧设计部分)
  - docs/MULTI_TENANT_AND_CONTAINER_DESIGN.md (工作空间权限与 PAT 旧设计部分)
---

# ARCH-001：三层权限体系、全资产统一协作流转、自助注册与 MCP 令牌架构设计

> 本文档为本仓库 `docs/architecture/` 架构设计文档的首篇基准规范。后续新增核心技术方案请统一遵循 `docs/architecture/NNN-<kebab-case>.md` 命名规范及本文档的章节结构与表达约定（详见文末附录）。
>
> **演进同步说明（[`ARCH-009`](009-unified-approval-and-asset-governance.md)）**：本平台所有审批工单（用例流转、5 类 L2 资产发布/提升、项目内环境转共享、入组/升级、新域注册、自助注册账号）已全面收敛至单一事实表 `approval_request` 与唯一 API `/api/v1/approvals/*`；原 `case_promotion` / `project_join_request` / `domain_registration_request` 表及 `DataSource` 向上发布/同步功能均已由 `ARCH-009` 裁撤替代。

---

## 1. 背景与设计目标

### 1.1 背景与核心痛点

本平台面向多 Agent 业务域（如「问账」「问计」「问因」等）的自动化评测与回归治理，每个业务域天然包含研发自测（`DEV`）与质量验收（`QA`）两个阶段空间。在未发布前的全面架构审视中，原有权限与数据治理存在五类结构性缺口：

1. **权限层级与组织模型错位**：工作空间与 L2 共享资产均为三层结构（平台 → 业务域 → 阶段项目），但 RBAC 跳过了中间的 **业务域（Domain）层**。导致 **测试主管、开发主管、领域负责人** 陷入两难——赋予平台角色会越权看到全平台未授权领域，赋予单项目角色则需跨多域 DEV/QA 反复配置，且无法自然表达同域内 DEV/QA 差异化权责与多领域总览视角。
2. **项目角色管理失真与硬编码割裂**：权限目录未按作用域隔离导致角色编辑页互相串权；项目角色人数统计漏查 `project_member` 永远显示 `0 人`；多处硬编码 4 个内置项目角色码导致无法扩展自定义角色；项目成员管理需手填数字 `user_id`、无行内改角色能力、用户详情抽屉看不到领域/项目归属。
3. **缺少用户自助注册与项目引导闭环**：无 `/auth/register` 与注册界面；新注册的零项目成员登录后被路由直接踢至 `/403 无访问权限` 形成死循环；缺少项目/领域加入申请、邀请码入驻、新业务域注册审批及「普通测试员工 → 多领域测试主管」的晋升通道。
4. **资产协作策略不统一且存在数据越权隐患**：L2 资产中仅 Prompt 支持 `Fork/Publish`，业务口径、模型、数据源、取数能力缺少统一复制与遮蔽防护；`DataSource` 物理连接与 `Capability` 查询逻辑强耦合；存在平台/域级模型与数据源密钥跨层解密、项目权限穿透 `/ops/*` 平台运维接口、项目审计混入全平台日志等 4 处真实越权隐患。
5. **MCP 令牌未按用户与全局分层**：原 PAT 强制锁定单项目且剥离管理员身份，导致多领域主管需为每个项目分别签发多把令牌，超级管理员被迫依赖静态环境变量与共享账号密码回退，无法实现 MCP 全链路按人按权限审计。

### 1.2 设计目标（Goals）

- **G1 · 三层严格隔离的 RBAC**：建立 `PLATFORM → DOMAIN → PROJECT` 三层权限体系，支持多领域主管跨多个指定业务域按 DEV/QA 差异化授权，并保证未授权领域 100% 不可见。
- **G2 · 全平台 8 类资产统一协作模型**：以业务场景为基准，统一定义每类资产的「共用态 / 独立演进态 / 双向沉淀态 / 脱敏复用态」，覆盖反复流转 5 大防线、黄金用例盲测与闭环、以及 7 大真实边界场景。
- **G3 · 数据可见性与敏感字段硬边界**：从行级、字段级（密钥与 PII）、导出、审计、通知与运维接口 6 个维度建立最小权限数据访问矩阵，根治全部现网越权漏洞。
- **G4 · 自助入驻与成长晋升闭环**：提供可配置的自助注册模块、零项目工作空间引导中心（邀请码 / 加入申请 / 新业务域注册）、以及普通员工到多领域主管的双向晋升通道与多项目总览视角。
- **G5 · 用户绑定与超管全局 MCP 令牌**：统一扩展 `sys_api_token` 支持单项目锁定（`PROJECT`）、个人多项目（`USER`）与超管全局（`GLOBAL`）三档令牌，实现 MCP 权限实时跟随三层 RBAC 且全链路按人审计。

### 1.3 非目标（Non-Goals）

- 本方案不涉及外部企业 IdP（OAuth 2.0 / OIDC / LDAP）、SMTP 邮件验证服务与 MFA 双因素认证集成（作为 `TODO(security)` 预留扩展点）。
- 本方案不重构浏览器端现有 `Authorization: Bearer <JWT>` 鉴权通道为 `HttpOnly Cookie + CSRF`（保持 API / WebSocket / MCP 通道统一，纳入后续专项评估）。

---

## 2. 核心架构总览

### 2.1 三层权限与多租户容器对齐模型

```mermaid
flowchart TB
    subgraph L0["L0 平台层 (PLATFORM / sys_user_role)"]
        SA["SYSTEM_ADMIN - 系统管理员 (全平台与全领域)"]
        PA["PLATFORM_AUDITOR - 平台审计员 (全平台只读审计与运维观测)"]
        PM["PLATFORM_MEMBER - 普通平台成员 (零业务权限底座)"]
    end

    subgraph L1["L1 业务域层 (DOMAIN / domain_member / 绑定 1..N 个指定领域)"]
        DO["DOMAIN_OWNER - 领域负责人 (DEV=Owner, QA=Owner, 域治理)"]
        DQL["DOMAIN_QA_LEAD - 测试主管 (DEV=Viewer, QA=Owner, 域共享资产写权)"]
        DDL["DOMAIN_DEV_LEAD - 开发主管 (DEV=Owner, QA=Viewer)"]
        DV["DOMAIN_VIEWER - 领域观察者 (DEV=Viewer, QA=Viewer)"]
    end

    subgraph L2["L2 项目层 (PROJECT / project_member / 绑定单个 DEV 或 QA 空间)"]
        PO["PROJECT_OWNER - 项目负责人"]
        PMN["PROJECT_MAINTAINER - 项目维护者"]
        PR["PROJECT_RUNNER - 项目执行者 (普通开发/测试)"]
        PV["PROJECT_VIEWER - 项目观察者"]
        PC["自定义项目角色 (任意组合 PROJECT 权限)"]
    end

    L0 -->|"仅 SYSTEM_ADMIN 穿透全平台"| L1
    L1 -->|"按 dev_role_id / qa_role_id 自动派生域内项目权限; 未绑定领域绝对不可见"| L2
```

### 2.2 自助注册、项目引导与主管晋升全链路

```mermaid
flowchart TD
    A["未登录访客 /login"] -->|"自助注册 (可选携带 invite 码)"| B["POST /api/v1/auth/register"]
    B -->|"策略=APPROVAL 且无邀请码"| C["账号 PENDING - 等待管理员审批"]
    B -->|"策略=OPEN 或携带有效邀请码"| D["账号 ACTIVE - 仅绑定 PLATFORM_MEMBER (零业务权限)"]
    D -->|"注册时已核销邀请码"| E["自动加入目标项目/领域并进入工作台"]
    D -->|"尚无任何项目"| F["自动引导至 /onboarding 项目中心 (不再 403)"]

    F --> G["路径 1: 输入项目或领域邀请码"]
    G -->|"POST /workspaces/invites/redeem"| E

    F --> H["路径 2: 浏览目录申请加入项目/领域 或 申请角色晋升"]
    H -->|"项目申请由负责人/域主管审批; 多域主管申请按域拆单独立审批"| E

    F --> J["路径 3: 提交新业务域与项目注册申请"]
    J -->|"平台管理员审批通过"| K["原子创建 Domain + DEV/QA 并设申请人为 DOMAIN_OWNER"]
    K --> E

    E -->|"员工晋升为多领域测试/开发主管 (一键授权或晋升审批通过)"| M["自动解锁 /domains 多领域/多项目总览视角与聚合审批箱"]
```

---

## 3. 三层权限模型设计（RBAC）

### 3.1 权限目录作用域严格隔离

`sys_permission` 新增 `scope` 列（枚举：`PLATFORM` / `DOMAIN` / `PROJECT`），三类权限互斥，并在创建/编辑角色时由服务端硬校验：**某作用域的角色绝不允许勾选其他作用域的权限码**。

| 作用域 | 功能分组 | 权限码清单 | 核心职责边界 |
| :--- | :--- | :--- | :--- |
| **`PLATFORM`** | 账号治理 | `user:read`, `user:write`, `user:reset_password` | 全平台账号查询、建号、启停、注册审批、重置密码 |
| **`PLATFORM`** | 角色权限 | `role:read`, `role:write`, `role:assign` | 三层角色定义与平台角色分配 |
| **`PLATFORM`** | 全局领域治理 | `domain:manage` | 全平台业务域管理、审批新业务域注册申请、跨用户一键分配多领域角色 |
| **`PLATFORM`** | 审计与平台运维 | `audit:read`, `grader:run`, `ops:workers:read`, `ops:workers:drain`, `ops:platform:read`, `ops:cleanup` | 全平台审计、判分器自检、Worker 运维、全平台健康/存储总览、全平台跨租户清理 |
| **`DOMAIN`** | 所属域治理 | `domain:read`, `domain:members:manage`, `domain:projects:manage`, `domain:asset_write` | 查看所负责业务域、管理本域成员/审批本域加入申请/签发域邀请码、调整本域项目配置、维护本域 L2 共享资产 |
| **`PROJECT`** | 项目治理 | `project:read`, `project:manage`, `project:members:manage`, `project:tokens:self`, `project:tokens:manage` | 项目查看、配额与留存配置、成员/入组审批/邀请码管理、本人 PAT、项目全员 PAT |
| **`PROJECT`** | 大盘与统计 | `dashboard:read`, `stats:read` | 项目大盘与运营统计 |
| **`PROJECT`** | 用例资产 | `case:read`, `case:create`, `case:update`, `case:delete`, `case:import`, `case:export`, `case:review`, `case:freeze`, `case:rollback`, `case:debug`, `case:tier_golden` | 用例全生命周期、草稿删除、审核冻结回滚、沙盒调试、QA 黄金集打标 |
| **`PROJECT`** | 用例流转 | `case_flow:pull`, `case_flow:promote_submit`, `case_flow:promote_approve` | 上游基线预览、发起流转单、审批合入流转单 |
| **`PROJECT`** | 任务与执行 | `task:read`, `task:create`, `task:stop`, `task:delete`, `task:export`, `execution:read`, `execution:retry`, `execution:export`, `execution:annotate` | 批量任务调度、执行追踪、失败重试、人工归因标注与导出 |
| **`PROJECT`** | 环境与模型 | `environment:read`, `environment:write`, `environment:secret_read`, `env:manage_shared`, `model:read`, `model:write`, `model:test`, `model:secret_read` | 环境与共享环境维护、模型接入测试与阶段级密钥读取 |
| **`PROJECT`** | 评测资产与治理 | `prompt:read`, `prompt:write`, `prompt:rollback`, `capability:read`, `capability:write`, `capability:execute`, `caliber:read`, `caliber:write`, `candidate:read`, `candidate:triage`, `candidate:promote`, `maintenance:read`, `maintenance:write` | Prompt/口径/取数资产、候选池转正与本项目数据清理 |

### 3.2 内置角色矩阵与双阶段派生机制

#### L0 平台级内置角色（`scope = "PLATFORM"`）

| 角色编码 | 名称 | 权限定义 | 锁定与保护规则 |
| :--- | :--- | :--- | :--- |
| `SYSTEM_ADMIN` | 系统管理员 | 隐式全量（穿透全部平台、领域与项目） | 不可修改权限、不可禁用、不可删除；至少保留 1 名活跃超管 |
| `PLATFORM_AUDITOR` | 平台审计员 | `audit:read`, `user:read`, `role:read`, `ops:workers:read`, `ops:platform:read` | 全平台只读审计与基础设施观测，默认无业务数据访问权 |
| `PLATFORM_MEMBER` | 普通平台成员 | 空集合（`0` 项） | 内置锁定为空权限底座，禁止误配业务权限；所有用户默认绑定 |

#### L1 业务域级内置角色（`scope = "DOMAIN"`）

`sys_role` 为领域角色增加 `dev_role_id` 与 `qa_role_id`（外键指向活跃 `PROJECT` 角色，允许为 `NULL` 表示无权进入该阶段），既消除权限重复勾选，又原生支持自定义领域角色：

| 角色编码 | 名称 | 域级治理权限 | 派生 **DEV** 角色 | 派生 **QA** 角色 | 典型适用人 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `DOMAIN_OWNER` | 领域负责人 | `domain:read`, `domain:members:manage`, `domain:projects:manage`, `domain:asset_write` | `PROJECT_OWNER` | `PROJECT_OWNER` | Agent 业务线总负责人（管 1..N 个领域） |
| `DOMAIN_QA_LEAD` | 测试主管 | `domain:read`, `domain:asset_write` | `PROJECT_VIEWER` | `PROJECT_OWNER` | 测试主管（所辖多域 QA 全权 + 域共享标准维护 + DEV 只读观测） |
| `DOMAIN_DEV_LEAD` | 开发主管 | `domain:read` | `PROJECT_OWNER` | `PROJECT_VIEWER` | 开发主管（所辖多域 DEV 全权 + QA 回归报告只读观测） |
| `DOMAIN_VIEWER` | 领域观察者 | `domain:read` | `PROJECT_VIEWER` | `PROJECT_VIEWER` | 产品经理 / 架构师 / 业务方（跨几个关注领域只读看数） |

> 灵活裁剪说明：若某团队要求开发主管对 QA 用例库完全不可见，管理员在角色权限页将 `DOMAIN_DEV_LEAD` 的「QA 派生角色」下拉改为「无访问权限（`NULL`）」即可立即生效，无需改动代码。

#### L2 项目级内置角色（`scope = "PROJECT"`）

| 角色编码 | 名称 | 核心权限增量 | 现实岗位对应 |
| :--- | :--- | :--- | :--- |
| `PROJECT_VIEWER` | 项目观察者 | 全模块在线只读 + `project:read`（可看成员与负责人名单）；**无写权、无导出、无密钥、无 PAT** | 项目只读协作方 |
| `PROJECT_RUNNER` | 项目执行者 | `VIEWER` + 用例/任务/执行/个人环境/Prompt 日常读写、调试、导出、流转提交 + **`project:tokens:self`**（仅本人 PAT） | **普通开发员工（DEV 空间）/ 普通测试员工（QA 空间）** |
| `PROJECT_MAINTAINER` | 项目维护者 | `RUNNER` + 用例审核/冻结/回滚、流转审批、模型/口径/能力维护、阶段密钥读取、本项目清理；在 QA 空间额外具备 `case:tier_golden`、`env:manage_shared` 与同域共享资产写权 | **开发骨干（DEV）/ 资深测试与 QA 审核人（QA）** |
| `PROJECT_OWNER` | 项目负责人 | `MAINTAINER` + `project:manage` + `project:members:manage` + **`project:tokens:manage`**（管理项目全员 PAT） | 单项目负责人 |

### 3.3 权限合并、实时生效与硬编码清理规则

1. **项目内有效权限计算公式（`compute_project_permissions` 唯一真相源）**：
   - `SYSTEM_ADMIN`（非受限令牌）→ 全量权限；
   - 普通用户 → `直属 ProjectMember 权限 ∪ 所属域 DomainMember 按当前 stage 派生的项目权限 ∪ (非 PAT 保留平台 audit:read) ∪ {"project:read"}`；
   - 若直属与域派生均无命中 → **Fail-Closed 直接返回 403**。
2. **彻底清除角色名硬编码**：
   - 成员增删改接口动态校验 `SysRole(scope="PROJECT"|"DOMAIN", status="ACTIVE")`，原生支持自定义项目角色与自定义领域角色；
   - `can_manage_domain_assets` 改为校验 `domain:asset_write`（域角色）或 QA 空间维护权限，不再写死 `{"PROJECT_OWNER", "PROJECT_MAINTAINER"}`；
   - 令牌接口改为校验 `project:tokens:manage` vs `project:tokens:self`，不再写死 `owner != "PROJECT_OWNER"`；
   - `case_flow` 废除内部重复的 `_project_permissions`，统一收口调用 `compute_project_permissions`。
3. **准确的人数统计与删除引用保护**：
   - `role_counts` 按作用域分表统计：`PLATFORM` 查 `sys_user_role`，`DOMAIN` 查 `domain_member`（去重人数 + 席位数），`PROJECT` 查 `project_member`（去重人数 + 席位数）；
   - 删除自定义角色前综合校验 6 处引用（`sys_user_role`、`domain_member`、`project_member`、`sys_role.dev_role_id/qa_role_id`、未吊销 `project_invite`、待审 `approval_request` 中的入组/升级单），存在引用返回 `409 Conflict`。
4. **升权零中断、降权秒失效**：
   - 新增领域/项目授权或角色升级：后端每次请求实时算权、前端刷新工作空间即刻生效，不强制踢出当前登录会话；
   - 禁用账号/角色、降权或移出成员：同步递增受影响用户 `token_version` 并同事务吊销失去成员资格项目的 PAT。

---

## 4. 全平台 8 类资产统一协作与流转模型

### 4.1 四级数据可见性与 L2 业务定位原则

判断某类资产是否应放入 **L2 三级共享（`PLATFORM / DOMAIN / STAGE`）**，遵循两条业务准则：
1. **是否为“同一把尺子”**：同域 DEV 与 QA 必须对齐的评判/业务标准，必须能共享；
2. **是否强绑定物理环境与密钥**：DEV 与 QA 指向不同服务地址/数据库/凭据的物理实例，严禁强行共享，改为“逻辑共享 + 物理分离”或“脱敏模板复用”。

由此确立全平台资产的清晰归属：
- **核心 L2 共享资产（4 类）**：
  1. `ModelConfig`（**`PLATFORM` 为主**，统一采购接入的评测模型算力，可选 `DOMAIN`/`STAGE` 覆盖）；
  2. `PromptTemplate`（**`DOMAIN` 为主**，同域 DEV/QA 共用裁判/模拟标准，`PLATFORM` 放内置兜底，`STAGE` 放调优副本）；
  3. `Caliber`（**`DOMAIN` 为主**，业务口径单一真相源，`STAGE` 放迭代草案）；
  4. `Capability`（**`DOMAIN` 为主**，白盒取证查询逻辑模板在同域复用）。
- **逻辑编码路由资产（1 类）**：
  5. `DataSource`：**业务常态归属 `STAGE`**（DEV 连开发库、QA 连测试库，配置相同逻辑 `code` 如 `BILLING_DB`），仅公共只读网关或共库场景放 `PLATFORM`/`DOMAIN` 兜底；执行域共享 `Capability` 时按 `DataSource.code` 走 `STAGE > DOMAIN > PLATFORM` 就近路由，实现**逻辑一次维护、物理库与密钥彻底隔离**。
- **严守 L3 阶段隔离 + 受控跨阶段协作资产（3 类）**：
  6. `Environment`（`STAGE` 私有，区分 `SHARED`/`PERSONAL`，配合受控单条调试代理与双向脱敏协议模板复用）；
  7. `TestCase` & `CaseCandidate`（`STAGE` 强隔离，通过 `CasePromotion` 双向受控流转）；
  8. `BatchTask` & `ExecutionRecord / TurnTrace`（严禁跨阶段共享或复制，仅随流转单挂载单笔脱敏证据）。

### 4.2 统一资产协作四态与全资产全景矩阵

所有可复用资产统一围绕 **共用态（`PLATFORM`/`DOMAIN`）↔ 独立演进态（`STAGE`）↔ 双向沉淀态（`Publish`/`Request-Publish`）↔ 点对点脱敏复用态（`DEV ↔ QA`）** 运转：

| 资产类型 | 共用态（共享标准） | 独立态（互不干扰） | DEV → QA / 向上共享机制 | QA → DEV / 直办机制 | 核心安全与冲突护栏 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **1. Prompt 模板** | `PLATFORM` 兜底 + `DOMAIN` 域标准 | 各自 `STAGE` Fork 独立调优 | 提交 `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` 审批单（`/api/v1/approvals`） | 持域写权直接 `Publish → DOMAIN`（同步完结对应待审单） | 遮蔽告警 + 回归共用；版本递增不覆写历史；`PINNED`/`LATEST` |
| **2. 业务口径 (`Caliber`)** | `DOMAIN` 域权威字典 | `STAGE` 迭代期草案 Fork | 提交 `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` 审批单 | 持域写权直接 `Publish → DOMAIN` | 同上；跨阶段引用计数防误删 |
| **3. 取数能力 (`Capability`)** | `DOMAIN` 共享查询逻辑 | `STAGE` 新探针草案 | 提交 `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` 审批单（预检 `source_code` 与认证态） | 持域写权直接 `Publish → DOMAIN` | 按 `DataSource.code` 分阶段路由；严禁跨阶段硬绑物理库 |
| **4. 模型配置 (`ModelConfig`) & 外部运行底座 (`TelemetryProvider`)** | `PLATFORM` / `DOMAIN` 共享算力与观测底座 | `STAGE` 实验配置 | 提交 `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` 审批单（拒回环地址） | 持权直接发布或审批通过时可选补密 | **更新已有共享资产强制保留目标原密钥（禁清空）**；新建缺密默认 `is_active=False`；单活角色冲突保护；下层永不可解密上级密钥 |
| **5. 数据源 (`DataSource`)** | 仅公共只读库由管理员直接建在 `PLATFORM`/`DOMAIN` | **常态按 `STAGE` 同名 `code` 独立配置** | **不支持向上发布/提升/同步**（物理库强隔离，详见 `ARCH-009`） | 仅保留从公共只读源脱敏 `Fork`、`impact`、`deprecate` | **强制清空 `endpoint_url` 与 `auth_config`**，杜绝空壳共享数据源 |
| **6. 被测环境 (`Environment`)** | 不进 L2（严守 L3） | 各自 `STAGE` (`SHARED` / `PERSONAL`) | 项目内无 `env:manage_shared` 成员可提交 `ENV_SHARE_IN_PROJECT` 审批转本项目 `SHARED`；跨阶段为免审脱敏协议拉取 | 双向免审协议模板克隆/同步 + QA `allow_dev_debug` 主动开关 | 审批页显式列变量键名与敏感变量数防私人凭据误公开；禁批量任务借用代理；剥离 `base_url` 与密钥/证书 |
| **7. 测试用例 & 候选池** | 不进 L2（严守 L3） | 各自 `STAGE` 独立编辑 | `CASE_PROMOTION`（`approval_request`）四门禁 + 审批合入 | `CASE_TRANSFER`（`approval_request`）附脱敏 Trace + 审批接收 | 同血缘首次 v1 / 后续 `UPDATE`；统一 `dedupe_key` 双向单在途锁；基线乐观锁；`QA_GOLDEN` 盲测过滤 + `preserve_golden` 审批开关 |
| **8. 批量任务 & 执行 Trace** | 严禁共享 | 严格单阶段私有 | 仅随流转审批单附脱敏通过证据快照 | 仅随流转审批单附脱敏失败 Trace | 全量记录零跨阶段泄露 |

### 4.3 用例双向反复流转与黄金用例（`QA_GOLDEN`）运转机制

用例双向流转采用类似 Git 双分支的 **「同血缘双端版本演进」** 模型，而非每次流转新建一条 v1：

```mermaid
sequenceDiagram
    participant DEV as DEV 空间 (lineage=L1)
    participant FLOW as 流转单 (单血缘双向互斥)
    participant QA as QA 空间 (lineage=L1)

    Note over DEV: DEV 调测完成 v1 -> v2
    DEV->>FLOW: 1. 首次 DEV->QA (CREATE)
    FLOW->>QA: QA 审批合入 -> 新建 QA v1 (QA_BASELINE), 绑定 lineage=L1, 剥离 DEV 个人环境

    Note over QA: 测试主管标记为 QA_GOLDEN; 后续回归失败
    QA->>FLOW: 2. QA->DEV (UPDATE, 附脱敏失败 Trace)
    FLOW->>DEV: DEV 审批合入 -> 更新为 DEV v3 (不新建!), 保留 DEV 原有环境, 仅同步业务语义

    Note over DEV: DEV 修复并调整口径 -> DEV v4
    DEV->>FLOW: 3. 再次 DEV->QA (UPDATE, 校验 QA 仍为 v1)
    FLOW->>QA: 测试主管审批合入 -> 更新为 QA v2 (保留 QA 环境), 显式决定保留 QA_GOLDEN 或回落 QA_BASELINE
```

**反复流转 5 大硬防线**：
1. **血缘唯一配对（防数据膨胀）**：同业务域内 DEV 与 QA 各最多保留 1 条同 `lineage_key` 活跃用例；仅首次流转 `CREATE (v1)`，后续任意方向往返一律 `UPDATE (vN → vN+1)` 并追加 `TestCaseRevision`。
2. **基线乐观锁（防双边静默覆盖）**：提单锁定对端版本号 `target_version_at_submit`；合入加行锁复核，若对端版本已变则硬阻断（409 基线冲突）并展示字段级 Diff。
3. **双向单在途锁 + 零变更拦截（防乒乓打架）**：统一审批表 `approval_request` 通过部分唯一索引 `ux_approval_pending_dedupe`（`dedupe_key = "CASE_FLOW:D:{domain_id}:L:{lineage_key}" WHERE status = 'PENDING'`）确保同血缘同一时刻仅允许 1 张在途流转单（不分方向）；业务语义字段无实质变化直接拒绝重复流转。
4. **语义层与本地层字段分离（防配置污染）**：流转仅同步业务语义（提问、多轮脚本、预期答案、答案契约、规则、标签、变量、取数计划、Prompt `code`）；**`UPDATE` 合入强制保留目标阶段既有 `environment_id`**，DEV 个人/私有环境永不带入 QA。
5. **黄金用例（`QA_GOLDEN`）盲测保护与闭环**：
   - 打标权严格收口于 QA 侧 `case:tier_golden`；
   - PostgreSQL RLS 保持极简只守 `project_id / domain_id`；在唯一跨空间预览接口 `list_upstream_qa_cases` 中，对不具备目标 QA 读权的纯 DEV 成员追加 `TestCase.case_tier != "QA_GOLDEN"`（同步防 `caliber=` 关键词盲猜答案）；
   - QA 可随时主动发起 `QA_GOLDEN → DEV` 缺陷下发（附脱敏失败 Trace）；后续 `DEV → QA` 更新既有黄金用例时，默认回落 `QA_BASELINE`，具备 `case:tier_golden` 的测试主管/QA 负责人可在审批合入时**显式勾选 `preserve_golden=True` 保留黄金集**。

### 4.4 环境跨阶段协作双通道（贴合真实研测高频场景）

1. **场景 A · 开发去 QA 环境单条联调（`allow_dev_debug` 代理通道）**：
   - QA 维护者 / 测试主管按需在某条 QA `SHARED` 环境开启 `allow_dev_debug = True`；
   - 同域 DEV 成员无需加入 QA 空间，在 DEV 调试工作台下拉框直接选择 `[同域 QA · 仅单条调试]` 由后端代理发单条请求；
   - **4 条铁律**：严禁用于 DEV 批量任务；严禁查看/编辑 QA 配置与任何密钥（响应经 `redact_secrets` 脱敏）；调试记录归属 DEV `SANDBOX` 不污染 QA 统计；发版封窗期一键关停。
2. **场景 B · 开发改协议后测试快速复制复用（`DEV ↔ QA` 双向脱敏模板克隆 & 协议同步）**：
   - 同域 `SHARED` 环境（及显式勾选 `share_template_in_domain=True` 的个人环境）可作为协议模板被对端只读克隆；
   - **新建克隆**：复制 `api_method / api_path / is_stream / session_mode / headers_template / body_template / extractors / pre_hook` 与非密钥变量名，**强制清空 `base_url`（IP/域名）与全部密钥/BasicAuth/mTLS 私钥**，填上本阶段 IP 和认证即可启用；
   - **已有环境同步协议**：仅覆写协议结构字段，**完整保留本阶段既有 `base_url` 与全部认证密钥**。

### 4.5 资产协作 7 大边界场景兜底清单

| 序号 | 边界场景 | 防护与化解策略 |
| :--- | :--- | :--- |
| 1 | **双端分叉后的「静默遮蔽」陷阱** | L2 派生记录 `forked_from_version`；当上游 `DOMAIN` 升版高于本地基线时高亮「上游域标准已更新」，提供 **对比 Diff / 吸收同步 / 解除独立回归共用** 三项操作 |
| 2 | **共享资产升级冲击正在回归的黄金集** | 共享资产升级强制版本递增（不覆写历史）；发布入 `DOMAIN` 前自动执行**跨阶段影响面预检**（展示影响 DEV/QA 活跃用例及 `QA_GOLDEN` 数量） |
| 3 | **跨资产依赖悬空（用例引用源私有资产）** | 流转门禁自动扫描用例引用的 `prompt_code / caliber_key / capability_key`，若仅存在于源 `STAGE` 私有空间则精准阻断并引导先发布入 `DOMAIN` |
| 4 | **含密钥资产复制旁路泄露凭据** | 严格执行「复制结构与参数，永远剥离地址与密钥」（Model API Key、DataSource `auth_config`/URL、Environment `base_url`/密钥/证书） |
| 5 | **共享资产误停用/误删导致任务崩溃** | 停用/删除 `PLATFORM` / `DOMAIN` 资产前跨全阶段检查活跃引用；存在活跃引用禁止物理删除，仅允许软废弃（`DEPRECATED`） |
| 6 | **跨业务域合规复用（A 域好资产 B 域想用）** | 严守域间隔离；由多领域主管发起 `DOMAIN → PLATFORM` 提升申请，经 `SYSTEM_ADMIN` 审批沉淀至全局共享 |
| 7 | **发版封窗期收口联调权限** | 测试主管一键关闭 QA 环境的 `allow_dev_debug`，DEV 侧单条调试代理立即失效 |

---

## 5. 数据可见性、字段级安全与现网隐患治理

### 5.1 现实岗位映射与全角色数据可见性 / 可获取性矩阵

> 岗位对应关系：**普通开发员工** = `DEV` 项目的 `PROJECT_RUNNER`；**普通测试员工** = `QA` 项目的 `PROJECT_RUNNER`；**开发骨干 / QA 审核人** = 对应阶段 `PROJECT_MAINTAINER`；**开发主管 / 测试主管** = 绑定 1..N 个业务域的 `DOMAIN_DEV_LEAD` / `DOMAIN_QA_LEAD`。

| 数据资产类型 | 零项目新用户 (`PLATFORM_MEMBER`) | 项目观察者 (`PROJECT_VIEWER`) | 普通开发 / 测试 (`PROJECT_RUNNER` · 按 DEV/QA 隔离) | 项目维护者 / 负责人 (`MAINTAINER` / `OWNER`) | 测试主管 / 开发主管 (`DOMAIN_QA_LEAD` / `DOMAIN_DEV_LEAD`) | 平台审计员 (`PLATFORM_AUDITOR`) | 系统管理员 (`SYSTEM_ADMIN`) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **业务域 / 项目目录** (`/workspaces/directory`) | 仅公开元信息（名称/编码/描述/阶段/人数/负责人展示名） | 同左 + 已加入状态 | 同左 | 同左 | 同左 | 全部元信息 | 全部（含停用） |
| **L3 业务数据**（用例/任务/执行/Trace/候选/清理） | **400/403 不可见** | 仅已加入项目在线只读；**不可批量导出** | 仅已加入项目读写与导出（导出票据锁单项目 60s） | 仅已加入项目全量读写/审核/导出 | **仅所绑定 1..N 个领域的项目**（未授权领域 403）；主责阶段全权，对端阶段只读 | **不可见业务数据**（403） | 全部项目 |
| **个人调测环境 (`PERSONAL`)** | 不可见 | 仅本人创建 | 仅本人个人环境 + 共享环境 | 本人全权；`OWNER` 可见他人元数据用于归档，**不可读他人明文密钥** | 主责阶段同 `OWNER`，对端阶段仅见共享环境 | 不可见 | 全部 |
| **L2 共享资产**（模型/Prompt/口径/数据源/能力） | 不可见 | `PLATFORM` + 当前 `DOMAIN` + 当前 `STAGE` 元数据；**密钥全掩码** | 同左；可改 `STAGE`；**密钥全掩码** | 同左；**仅可解密 `STAGE` 密钥**（QA 维护者可解密同域 `DOMAIN` 密钥，**严禁解密 `PLATFORM` 密钥**） | 可维护所辖域 `DOMAIN` 资产；**严禁解密 `PLATFORM` 密钥** | 不可见 | 全部（含 `PLATFORM` 密钥） |
| **多领域总览 & 统一审批中心** (`/domains/overview`, `/approvals`) | 审批中心仅看本人申请 | 仅自己已加入项目（≥2 项目）+ 本人申请 | 仅自己已加入项目 + 本人申请 | 仅自己负责项目 + 本项目待审 | **严格仅聚合所负责 1..N 个领域**的指标与待审（未负责领域零泄露） | 不可见业务指标 | 全平台所有领域与平台级审批 |
| **人员列表 & PII**（邮箱/手机/IP） | 仅本人 `/auth/me` | 仅本项目成员（姓名/用户名/角色，无邮箱手机 IP） | 同左 | 同左；候选搜索邮箱脱敏 `a***@xx.com`（≤20 条） | 仅所辖域/项目成员与脱敏候选搜索 | 全平台用户/角色只读 | 全平台用户管理 |
| **MCP / API Token** | 不可签发 | 不可签发 | 仅本人单项目/个人多项目 `ae_pat_` | `MAINTAINER` 仅本人；`OWNER` 可看并吊销本项目全员令牌（仅前缀） | 个人多项目 `ae_pat_` 覆盖所辖多域；主责阶段同 `OWNER` | 不可签发业务令牌 | 专属全局 `ae_adm_` + 全部令牌 |
| **审计日志 (`/audit-logs`)** | **403** | **403** | **403** | 授权时仅见**当前项目/域**日志（**绝不混入平台全局日志**） | 授权时仅见所辖域日志 | **全平台审计日志只读** | 全平台 + 单项目审计 |
| **平台运维 (`/ops/*`)** | **403** | **403** | **403** | **403** | **403** | 仅 `ops:workers:read` + `ops:platform:read` | 全平台运维与清理 |

### 5.2 同步根治的 4 处现网数据越权漏洞

1. **L2 模型明文密钥跨作用域泄露**（`api/v1/models.py`）：引入作用域感知校验 `can_reveal_asset_secret(user, asset, perm)`——`PLATFORM` 资产密钥仅 `SYSTEM_ADMIN` 可解密，`DOMAIN` 资产密钥仅 `SYSTEM_ADMIN` 与具备本域 `domain:asset_write` 且持 `perm` 者可解密，`STAGE` 资产按项目权限控制。
2. **L2 数据源凭据跨作用域泄露**（`api/v1/capabilities.py`）：`_can_read_auth` 统一切换为 `can_reveal_asset_secret(user, source, "capability:write")`。
3. **项目权限穿透平台运维接口**（`api/v1/ops.py`）：`CurrentUser` 独立保留 `platform_permissions` 并新增 `require_platform_permission(code)`（不受 `X-Project-Id` 覆盖、PAT 恒拒绝）；`/ops/storage-summary` 与 `/ops/health` 改验 `ops:platform:read`，`/ops/maintenance/cleanup/run` 改验 `ops:cleanup`（仅 `SYSTEM_ADMIN`）。
4. **审计日志越权混入平台日志 & 审计员受阻**（`api/v1/audit.py`、`services/auth/service.py`）：允许具备平台级 `audit:read` 的 `PLATFORM_AUDITOR` 访问 `scope=all`；彻底移除项目审计查询中无条件追加 `project_id IS NULL AND domain_id IS NULL` 的越权逻辑；个人环境（`PERSONAL`）明文密钥仅对 `owner_user_id == user.id` 或 `SYSTEM_ADMIN` 回显。

---

## 6. 用户自助注册、项目引导与晋升通道

### 6.1 可配置的用户自助注册模块

- **环境变量 `REGISTRATION_MODE`**（默认 `OPEN`）：
  - `OPEN`：注册即 `ACTIVE`，仅绑定零权限 `PLATFORM_MEMBER`，`must_change_password = False`，自动签发 JWT 进入目标项目或 `/onboarding`；
  - `APPROVAL`：无邀请码时初始 `PENDING`，管理员在用户管理页批准激活后方可登录；携带有效邀请码则直接激活入组；
  - `INVITE_ONLY`：必须提供有效项目/领域邀请码，注册与入组在单事务内原子完成；
  - `DISABLED`：关闭自助注册，仅管理员建号。
- **安全与防刷护栏**：
  - 公开接口 `GET /api/v1/auth/registration-config` 仅返回模式与密码规则，绝不暴露敏感配置；
  - `POST /api/v1/auth/register` 施加 IP 固定窗口限流（默认 `10 次/小时`，超限返回 `429`）；
  - 密码校验沿用 `validate_password_strength`（≥8 字符、UTF-8 ≤72 字节）与 `bcrypt` 异步哈希；
  - 严禁接受客户端传入的 `role_ids` / `status` / `is_admin` 字段；审计日志绝不记录明文密码与邀请码；
  - 移除登录页默认预填的 `admin / admin123`。

### 6.2 工作空间与项目注册引导中心（`/onboarding`）

- 零项目用户访问 `/` 自动路由至 `/onboarding`（彻底消灭 `/403` 死循环）；老用户可通过侧边栏项目切换器底部「`+ 加入 / 晋升 / 注册新项目`」随时进入。
- **三大自助路径**：
  1. **凭邀请码一键加入**：支持项目邀请码与领域邀请码，兑换接口 `POST /workspaces/invites/redeem` 施加 IP 限流（`20 次/10 分钟`）与 `SELECT ... FOR UPDATE` 原子核销防并发超发；
  2. **浏览目录申请加入项目 / 领域或申请角色晋升**：支持 `JOIN`（非成员申请加入）与 `UPGRADE`（已有成员申请升级角色），并支持一次勾选多个业务域发起「多领域主管扩权申请」（按域拆单，由各域负责人独立审批或超管批量通过；高危角色严禁免审生效）；
  3. **提交新业务域 / 项目注册申请**：填写业务域编码（实时预览 `{code}-dev` / `{code}-qa`）、名称、阶段与理由，由具备 `domain:manage` 的平台管理员审批通过后单事务自动创建 `AgentDomain` + `DEV/QA` `Project` + 将申请人绑定为 `DOMAIN_OWNER`。

### 6.3 普通员工 → 多领域主管晋升通道与多项目总览视角（`/domains`）

| 通道 | 操作路径 | 权限与会话行为 |
| :--- | :--- | :--- |
| **自上而下提拔** | 平台管理员在 `/admin/users` 用户详情抽屉中通过 `PUT /users/{id}/domain-roles` 一键为员工批量勾选多个业务域并任命为 `DOMAIN_QA_LEAD` / `DOMAIN_DEV_LEAD` / `DOMAIN_OWNER`；或在 `/domains` 领域成员抽屉按域任命 | 升权零中断直接生效，完整保留原项目数据与 PAT；降权/移除则立即递增 `token_version` 并吊销失去资格项目的 PAT |
| **自下而上晋升申请** | 员工在 `/onboarding` 发起单项目角色升级或批量多域主管申请 | 按目标域拆单审批，批准后幂等 Upsert 写入 `DomainMember` / `ProjectMember` |

- **视角自动跃迁**：用户拥有任意 `DomainMember` 或 ≥2 个项目时，侧边栏自动出现「**多项目总览**（`/domains`）」：
  - 通过 `GET /workspaces/domains/overview`（严格按 `WHERE project_id IN (<allowed_ids>)` 硬过滤）一屏横向监控所辖多个领域的用例数、最近任务通过率、运行中任务数与待审晋级数；
  - 通过 `GET /api/v1/approvals` 与 `GET /api/v1/approvals/summary` 在全局统一审批中心（`/approvals`，见 [`ARCH-009`](009-unified-approval-and-asset-governance.md)）一屏处理所辖全部领域与项目的入组、晋升、共享资产、环境转共享及用例流转审批，无需逐个切项目。

---

## 7. 用户绑定 MCP Token 与超级管理员全局 Token 体系

统一扩展 `sys_api_token` 为三档强绑定 `user_id` 的令牌，彻底取代旧版共享管理员静态口令回退（数据库仅存 SHA-256 哈希，明文仅签发返回一次）：

| `scope_type` | 令牌前缀 | 签发资格 | 作用范围 | 实时权限计算与吊销策略 |
| :--- | :--- | :--- | :--- | :--- |
| **`PROJECT`** | `ae_pat_` | 项目内具备 `project:tokens:self` 或 `project:tokens:manage` 的成员 | 锁死单个 `project_id` | `用户在该项目实时三层 RBAC 权限 ∩ token.scopes`（剔除 `PAT_FORBIDDEN_PERMISSIONS`）；人移出项目/域即秒级失效 |
| **`USER`** | `ae_pat_` | 任意已入组用户（专为多领域主管打造） | `project_id=NULL`；可选 `allowed_project_ids` 白名单，留空则跟随本人全部有权访问的领域/项目；调用时通过 `X-Project-Id`/`X-Project-Code` 指定目标 | `用户在目标项目实时三层 RBAC 权限 ∩ token.scopes`（严禁任何平台/域管理及成员/令牌管理权）；**绝不可跨入未授权领域** |
| **`GLOBAL`** | `ae_adm_` | **仅 `SYSTEM_ADMIN`**（强制设有效期，默认 30 天、上限 365 天） | `project_id=NULL`；全平台 + 全部业务域与项目，支持访问 `/users` `/roles` `/audit` `/workspaces` `/ops` `/grader` 及业务接口 | 仅当 `user_id` 仍是活跃 `SYSTEM_ADMIN` 时生效，按显式 `token.scopes` 收敛（拒绝空 scopes，支持「全平台只读巡检」与「全平台运维管理」档位）；超管降权或禁用立即 401 失效 |

- **全链路审计溯源**：每次 MCP 工具调用在 `sys_audit_log` 中精准记录真实 `actor_id` / `actor_username` 与 `token_id`。
- **自助获取体验**：侧边栏个人区提供「**我的 MCP 令牌**」弹窗（`MyMcpTokensModal.vue`），支持全员管理本人令牌、超管管理全局 `ae_adm_` 令牌，签发后直接生成一键可复制的 `mcpServers` JSON 配置片段。

---

## 8. 数据模型设计

### 8.1 实体关系总览

```mermaid
erDiagram
    SYS_USER ||--o{ SYS_USER_ROLE : "has platform roles"
    SYS_ROLE ||--o{ SYS_USER_ROLE : "assigned"
    SYS_ROLE ||--o{ SYS_ROLE_PERMISSION : "grants"
    SYS_PERMISSION ||--o{ SYS_ROLE_PERMISSION : "in catalog"
    SYS_ROLE ||--o{ SYS_ROLE : "dev_role_id / qa_role_id"

    AGENT_DOMAIN ||--o{ PROJECT : "owns DEV and QA"
    AGENT_DOMAIN ||--o{ DOMAIN_MEMBER : "has domain leads"
    SYS_USER ||--o{ DOMAIN_MEMBER : "leads domains"
    SYS_ROLE ||--o{ DOMAIN_MEMBER : "DOMAIN scope role"

    PROJECT ||--o{ PROJECT_MEMBER : "has members"
    SYS_USER ||--o{ PROJECT_MEMBER : "joins projects"
    SYS_ROLE ||--o{ PROJECT_MEMBER : "PROJECT scope role"

    SYS_USER ||--o{ SYS_API_TOKEN : "owns MCP tokens"
    PROJECT |o--o{ SYS_API_TOKEN : "optional lock"

    SYS_USER ||--o{ APPROVAL_REQUEST : "submits / reviews approvals"
    PROJECT |o--o{ APPROVAL_REQUEST : "source or target project"
    AGENT_DOMAIN |o--o{ APPROVAL_REQUEST : "source or target domain"

    PROJECT |o--o{ PROJECT_INVITE : "project invite"
    AGENT_DOMAIN |o--o{ PROJECT_INVITE : "domain invite"
```

### 8.2 存量表变更与统一审批表收口（详见 [`ARCH-009`](009-unified-approval-and-asset-governance.md)）

| 表名 | 变更内容 | 约束与说明 |
| :--- | :--- | :--- |
| `sys_permission` | 新增 `scope VARCHAR(16) NOT NULL DEFAULT 'PROJECT'` | 迁移中回填平台专有权限为 `PLATFORM`，新增域权限为 `DOMAIN` |
| `sys_role` | 新增 `dev_role_id INTEGER NULL`、`qa_role_id INTEGER NULL` | 外键 `sys_role.id (ON DELETE SET NULL)`，仅 `scope='DOMAIN'` 使用 |
| `sys_api_token` | `project_id` 改为可空；新增 `scope_type VARCHAR(16) NOT NULL DEFAULT 'PROJECT'`、`allowed_project_ids JSON NULL` | 兼容已有单项目 PAT，扩展 `USER` / `GLOBAL` 令牌 |
| `approval_request` | **全平台唯一审批表**（取代原 `case_promotion`、`project_join_request`、`domain_registration_request` 三表） | 通过统一部分唯一索引 `ux_approval_pending_dedupe (dedupe_key) WHERE status = 'PENDING'` 实现用例血缘、资产、环境、入组、域注册与账号注册的统一待审防重锁，完整 DDL 与 RLS 见 [`ARCH-009`](009-unified-approval-and-asset-governance.md#32-唯一审批表-approval_request-结构modelsapprovalpy) |

### 8.3 新增工作空间控制面表

1. **`domain_member`**：`id`, `domain_id` (FK `agent_domain.id` CASCADE), `user_id` (FK `sys_user.id` CASCADE), `role_id` (FK `sys_role.id` RESTRICT), `created_at`；唯一约束 `(domain_id, user_id)`，索引 `(user_id)`。
2. **`project_invite`**：`id`, `target_type` (`PROJECT`/`DOMAIN`), `project_id` (nullable FK), `domain_id` (nullable FK), `role_id` (FK), `label`, `code_prefix`, `code_hash` (unique SHA-256), `max_uses`, `used_count`, `expires_at`, `revoked_at`, `created_by`, `created_at`。
3. **`approval_request`**：全平台唯一审批表（统一承载 11 类审批，详见 [`ARCH-009`](009-unified-approval-and-asset-governance.md)）。

---

## 9. API 契约规范

### 9.1 认证、自助注册与个人 MCP 令牌（`/api/v1/auth`）

| 方法与路径 | 鉴权要求 | 说明 |
| :--- | :--- | :--- |
| `GET /auth/registration-config` | 公开 | 返回注册模式（`OPEN`/`APPROVAL`/`INVITE_ONLY`/`DISABLED`）与密码策略 |
| `POST /auth/register` | 公开（IP 限流） | 自助注册（可选带 `invite_code` 原子入组），强绑 `PLATFORM_MEMBER`；`APPROVAL` 模式无邀请码时同事务生成 `USER_REGISTRATION` 审批单 |
| `GET /auth/tokens` | 已登录 | 查询本人全部 MCP / API 令牌（`PROJECT` / `USER` / `GLOBAL`，仅前缀） |
| `POST /auth/tokens` | 已登录 | 签发个人单项目/多项目 `ae_pat_` 或超管全局 `ae_adm_`（仅一次返回明文） |
| `DELETE /auth/tokens/{token_id}` | 已登录 | 吊销本人令牌 |

### 9.2 平台用户与三层角色治理（`/api/v1/users`, `/api/v1/roles`）

| 方法与路径 | 鉴权要求 | 说明 |
| :--- | :--- | :--- |
| `PUT /users/{id}/domain-roles` | `PLATFORM: domain:manage` | 一键批量设置用户的多业务域角色（员工→主管自上而下提拔通道） |
| `GET /users/{id}` | `PLATFORM: user:read` | 详情新增 `domains`（领域角色列表）与 `projects`（直属项目角色列表） |
| `POST /roles` / `PATCH /roles/{id}` / `PUT /roles/{id}/permissions` | `PLATFORM: role:write` | 支持 `scope=PLATFORM/DOMAIN/PROJECT` 及 `dev_role_id/qa_role_id`，严格校验作用域隔离 |

> 自助注册 `PENDING` 账号的批准/拒绝统一收口至 `/api/v1/approvals/{id}/approve|reject`（`kind = USER_REGISTRATION`，权限 `PLATFORM: user:write`），详见 [`ARCH-009`](009-unified-approval-and-asset-governance.md#7-唯一规范-rest-apiapiv1approvals)。

### 9.3 工作空间、多领域总览与邀请码（`/api/v1/workspaces`）

| 方法与路径 | 鉴权要求 | 说明 |
| :--- | :--- | :--- |
| `GET /workspaces/my` | 已登录 | 返回三层合并后的可见领域与项目（含 `role_source`、`role_name`、域治理权限） |
| `GET /workspaces/roles?scope=PROJECT\|DOMAIN` | 已登录 | 动态获取活跃的项目或领域角色目录（含自定义角色） |
| `GET /workspaces/directory` | 已登录 | 公开业务域/项目目录（无 PII，附当前用户加入与待审状态） |
| `GET /workspaces/domains/overview` | 已登录 | **多领域/多项目总览**（仅聚合当前用户有权访问的领域/项目健康指标） |
| `GET/POST/PATCH/DELETE /workspaces/domains/{id}/members` | `domain:read` / `domain:members:manage` | 业务域成员（负责人/测试主管/开发主管/观察者）全生命周期管理 |
| `GET /workspaces/domains/{id}/member-candidates` | `domain:members:manage` | 域候选成员远程搜索（邮箱脱敏，≤20 条） |
| `GET /workspaces/projects/{id}/members` | `project:read` | 返回 `direct_members` 与 `inherited_members`（明确展示领域继承来源） |
| `GET /workspaces/projects/{id}/member-candidates` | `project:members:manage` | 项目候选成员远程搜索（邮箱脱敏，不需 `user:read`） |
| `GET/POST/DELETE .../projects/{id}/invites` & `.../domains/{id}/invites` | `members:manage` | 签发/查看/吊销项目或领域邀请码（库内仅存 SHA-256 哈希） |
| `POST /workspaces/invites/redeem` | 已登录（IP 限流） | 原子核销邀请码并加入目标项目/领域 |

> 入组/角色升级申请（`JOIN_*` / `UPGRADE_*`）、新业务域注册申请（`DOMAIN_REGISTRATION`）及聚合待审批查询统一收口至 `/api/v1/approvals/*`（见 [`ARCH-009`](009-unified-approval-and-asset-governance.md#7-唯一规范-rest-apiapiv1approvals)）。

### 9.4 用例流转增强（`/api/v1/case-flow` 与 `/api/v1/approvals`）

- 用例晋级（`CASE_PROMOTION`）与下发（`CASE_TRANSFER`）的提交、列表、详情、证据调用链、审批（含 `preserve_golden: bool = False`）、退回、拒绝、撤回统一收口至 `/api/v1/approvals/*`（详见 [`ARCH-009`](009-unified-approval-and-asset-governance.md)）；
- `/api/v1/case-flow` 聚焦上游基线预览/对比/同步：`GET /case-flow/upstream-cases` 对不具备目标 QA 读权的纯 DEV 成员自动过滤 `QA_GOLDEN`。

---

## 10. 前端信息架构与关键交互

| 页面 / 组件 | 路由 / 位置 | 核心交互设计 |
| :--- | :--- | :--- |
| **`ApprovalsView.vue`** *(ARCH-009)* | `/approvals` | **全局统一审批中心**：待我审批 / 我发起的 / 已处理三 Tab + 分类/类型/状态/域/项目筛选 + 专属审阅抽屉（资产 Diff 与可选补密、环境变量警示、用例门禁与 Trace、入组角色调整、新域与新用户详情），全站顶栏徽标与通知深链直达 |
| **`LoginView.vue`** | `/login`, `/register` | 动态读取注册配置，支持「登录 / 注册」双 Tab、支持 `?invite=CODE` 自动回填；移除硬编码预填 `admin / admin123` |
| **`OnboardingView.vue`** *(NEW)* | `/onboarding` | 零项目欢迎引导卡 + 邀请码一键兑换条 + 「加入项目 / 角色晋升 / 多领域主管申请」目录 + 「注册新业务域」表单 + 「我的申请记录」（统一调用 `/api/v1/approvals`） |
| **`DomainsView.vue`** | `/domains`（兼容 `/admin/domains`） | 升级为**多领域/多项目总览与治理中心**：顶部 KPI 汇总 + 跨领域 DEV/QA 健康卡片矩阵 + 统一审批中心快捷入口 + 领域成员与邀请码抽屉 +（超管可见）新域直接创建 |
| **`AppShell.vue` + `MyMcpTokensModal.vue`** *(NEW)* | 全局侧边栏 | 顶栏「审批中心」入口与统一待审批徽标（读 `/api/v1/approvals/summary`）；项目切换器底部增「`+ 加入 / 晋升 / 注册新项目`」；多项目/主管自动解锁「多项目总览」导航；左下角增「我的 MCP 令牌」弹窗（一键复制 `mcpServers` JSON 配置）；修复 `/access/audit` 死链 |
| **`RolesView.vue`** | `/admin/roles` | 三层角色分组（平台 / 业务域 / 项目）；严格按作用域过滤权限树；领域角色专属 `DEV`/`QA` 派生下拉配置；锁定 `SYSTEM_ADMIN` 与 `PLATFORM_MEMBER`；完整实现新建/复制/删除角色弹窗 |
| **`ProjectSettingsView.vue`** | `/p/:code/settings/project` | 成员列表区分「直属成员」与「域继承主管」；远程搜索用户加人 + 行内角色切换；内嵌本项目待审卡片（对接 `/api/v1/approvals`）与「邀请码」子 Tab；令牌区适配 `tokens:self` 与 `tokens:manage` |
| **`UsersView.vue`** | `/admin/users` | 新增「领域 / 项目数」列与 `PENDING` 待审批筛选；详情抽屉支持跳转到统一审批单完成注册审批、**批量编辑用户负责的多业务域角色**、查看直属项目归属 |
| **`ForbiddenView.vue`** | `/403` | 增加「前往项目与领域中心（`/onboarding`）」出口，彻底杜绝无项目死循环 |

---

## 11. 安全设计审查与风险矩阵

| 风险类别 | 威胁场景 | 设计防护措施 |
| :--- | :--- | :--- |
| **注册与入驻提权** | 注册请求伪造 `role_ids`/`is_admin`，或申请高危负责人角色免审生效 | 服务端硬编码仅绑 `PLATFORM_MEMBER`；高危角色禁止免审生效，必须经具备对应 `members:manage` 权限者显式审批 |
| **跨领域 IDOR** | 测试主管 A 尝试访问未授权领域 B 的项目、成员、审批或聚合指标 | `compute_project_permissions` + PostgreSQL RLS + `WHERE project_id IN (<allowed_ids>)` 三重硬隔离 |
| **项目权限穿透平台运维** | 项目成员带 `X-Project-Id` 调 `/ops/storage-summary` 或 `/ops/maintenance/cleanup/run` | `CurrentUser` 独立保存 `platform_permissions`，所有平台接口统一改用 `require_platform_permission` 且拒 PAT |
| **跨层密钥提取** | 项目维护者读取 `PLATFORM`/`DOMAIN` 模型或数据源明文密钥；借 Fork/Clone 拷贝上级密钥；负责人窥探他人 `PERSONAL` 环境密钥 | `can_reveal_asset_secret` 按作用域分层解密；所有 Fork/Clone 强制剥离密钥与地址；`PERSONAL` 密钥仅本人与超管可解 |
| **凭据与暴力爆破** | 批量注册刷库、暴力猜邀请码、明文令牌/密码落库或进日志 | `ControlStore` IP 固定窗口限流（429 + 审计）；`bcrypt` 异步哈希；邀请码与 MCP Token 仅存 SHA-256 哈希；日志严格禁落明文 |
| **黄金用例答案盲猜** | 纯 DEV 成员借 `/case-flow/upstream-cases?caliber=...` 试探 `QA_GOLDEN` 预期答案 | 服务端对无 QA 读权者硬过滤 `TestCase.case_tier != "QA_GOLDEN"` |
| **XSS / SQLi / PII 泄露** | 前端模板注入、原生弹窗、SQL 拼接、候选人搜索暴露完整邮箱手机 | Vue 模板自动转义（禁 `v-html`/`alert`/`confirm`）；全程 SQLAlchemy ORM 参数化；候选搜索邮箱脱敏且单次 ≤20 条 |

> **显式安全延后项（`TODO(security)`）**：
> - `TODO(security)`：邮箱所有权验证、OAuth 2.0/OIDC SSO、MFA 双因素认证与泄露密码库检测将在接入企业 SMTP/IdP 基础设施后专项补齐。
> - `TODO(security)`：浏览器端会话现沿用全站统一的 `Bearer JWT + jti 吊销 + token_version` 体系；如需整体迁移至 `HttpOnly Cookie + CSRF Token`，将在 API/WS/MCP 统一认证演进中评估实施。

---

## 12. 分期交付路线与验收标准

### 12.1 Phase 1（核心权限、入驻、MCP 令牌与数据安全基线）

1. **数据库与核心权限**：完成 Alembic 迁移（`sys_permission.scope`、`sys_role.dev_role_id/qa_role_id`、`sys_api_token` 扩展、`domain_member`、`project_invite` 及统一审批表 `approval_request`（见 [`ARCH-009`](009-unified-approval-and-asset-governance.md)））与 `sync_auth_seed` 三层角色初始化。
2. **三层 RBAC 与数据越权修复**：重构 `project_scope` / `authz` / `asset_scope` / `security` / `models` / `capabilities` / `environments` / `ops` / `audit` / `notifications`。
3. **自助注册、引导中心与晋升通道**：完成 `/auth/register`、`/auth/tokens`、`/workspaces/*` 入驻/审批/邀请码/新域注册/多域总览接口及 `/users/{id}/domain-roles` 一键提拔接口。
4. **MCP 令牌体系与用例流转加固**：完成 `ae_pat_`（`PROJECT`/`USER`）与 `ae_adm_`（`GLOBAL`）全链路鉴权适配；完成 `case_flow` 三层收口、双向单在途锁、零变更拦截、`UPDATE` 保留环境、`QA_GOLDEN` 盲测过滤与 `preserve_golden` 审批开关。
5. **前端全域闭环**：落地 `LoginView`、`OnboardingView`、`DomainsView`、`RolesView`、`ProjectSettingsView`、`UsersView`、`AppShell` + `MyMcpTokensModal` 与 `ForbiddenView`。

### 12.2 Phase 2（全资产统一流转与环境跨阶段协作拉齐）

1. **环境跨阶段双通道**：`allow_dev_debug` QA 环境单条脱敏调试代理 + `DEV ↔ QA` 双向脱敏协议模板克隆与保留 IP/密钥的协议同步；项目内 `PERSONAL → SHARED` 审批收口至 [`ARCH-009`](009-unified-approval-and-asset-governance.md)。
2. **全 L2 资产协作与统一审批拉齐**：为 `Prompt` / `Caliber` / `ModelConfig` / `Capability` / `TelemetryProvider` 统一脱敏 `Fork` / 持权直办 `Publish` / 遮蔽告警与上游 Diff 吸收 / 跨阶段引用影响面预检，并将所有无权申请与 `DOMAIN → PLATFORM` 提升纳入 [`ARCH-009`](009-unified-approval-and-asset-governance.md) 唯一审批表 `approval_request`；`DataSource` 仅保留管理员直接建公共只读源 + 脱敏 `Fork` + `impact` + `deprecate`（裁撤向上发布与同步）。

### 12.3 验收标准（Automated & Security Verification）

- **新增自动化套件 `backend/tests/test_rbac_and_onboarding.py`**：覆盖三层作用域隔离、自定义角色与人数统计、多领域主管跨 2 域授权与第 3 域 403 隔离、员工→主管双向晋升、注册 4 种模式、入组/邀请码/新域注册、三档 MCP Token（含 `ae_adm_` 降权失效）、4 处数据越权漏洞防回归、以及双向反复流转与 `QA_GOLDEN` 盲测与 `preserve_golden` 验收。
- **既有安全回归全绿**：`test_wp07_auth_hardening.py`、`test_multitenant_hardening_units.py`、`test_r2_wp01_security_hardening.py`、`test_tenant_isolation.py`（真实 PG RLS）及前端 `npm run build` / `vitest run` 全部通过。

---

## 附录：本仓库架构设计文档编写规范（后续文档参考基准）

1. **目录与命名**：统一存放于 `docs/architecture/`，文件名格式为 `NNN-<kebab-case-topic>.md`（如 `002-asset-fork-and-env-sync.md`），文档编号与 Frontmatter 中的 `doc_id: ARCH-NNN` 一一对应。
2. **YAML Frontmatter 必填字段**：`doc_id`、`title`、`status`（`Draft` / `Proposed` / `Accepted` / `Deprecated`）、`version`、`created`、`updated`、`scope`；若替代旧文档，显式列出 `supersedes`。
3. **标准章节骨架**：背景与目标（含 Non-Goals） → 架构总览（Mermaid 图） → 核心领域模型设计 → 数据可见性与边界矩阵 → 数据模型与迁移 → API 契约 → 前端信息架构 → 安全审查与 `TODO(security)` → 分期路线与验收标准。
4. **图表与安全约定**：优先使用 Mermaid 源码绘图（避免仅贴不可维护的静态图片）；任何涉及认证、授权、密钥、PII、跨租户数据流的设计必须单列安全风险矩阵并给出可自动化验证的验收项。
