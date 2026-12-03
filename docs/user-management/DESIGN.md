# 用户与权限管理系统 · 关键设计

> 目标：在「平台级账号管理」与「项目级业务权限」之间建立清晰边界，保证权限判定可审计、可演进，并与多租户 RLS 协同。
>
> 关键设计图见：[关键设计图](./DIAGRAMS.md)
>
> 界面设计见：[界面设计](./UI.md)
>
> 多租户、RLS、L2 共享资产与项目流转的完整架构见：[多租户与容器化架构设计](../MULTI_TENANT_AND_CONTAINER_DESIGN.md) 第 5 章。

---

## 0. 方案摘要

采用 **平台 + 项目两级 RBAC**：

- **平台级角色**绑定在 `sys_user_role`，负责账号、角色、审计、Worker 运维与平台共享资产。
- **项目级角色**绑定在 `project_member`，进入项目后的业务权限**只来源于当前项目角色**。
- 权限码统一为 `资源:动作`，由 `core/permissions.py` 维护；当前共 **60 个权限码**。
- JWT 只放身份（`sub`、`ver`、`jti`），每次请求重新加载账号状态与实时权限。
- 后端是唯一裁决点：路由权限依赖 + 项目上下文解析 + 对象级校验；前端只做菜单/按钮裁剪。
- 所有管理写操作与登录行为进入审计；项目业务操作按 `project_id` / `domain_id` 隔离。

---

## 1. 角色体系

### 1.1 平台级角色（`sys_role.scope = PLATFORM`）

| 角色 | code | 职责 |
| --- | --- | --- |
| 系统管理员 | `SYSTEM_ADMIN` | 全平台权限；业务域/项目管理、用户/角色、Worker 运维、全平台审计、平台共享资产 |
| 平台审计员 | `PLATFORM_AUDITOR` | 只读：`audit:read`、`user:read`、`role:read`、`ops:workers:read` |
| 普通平台成员 | `PLATFORM_MEMBER` | 新账号默认角色；无平台业务权限，进入项目后由项目角色授权 |

### 1.2 项目级角色（`project_member.role_id`）

| 角色 | code | 职责 |
| --- | --- | --- |
| 项目负责人 | `PROJECT_OWNER` | 项目全部权限：成员、令牌、配额、留存、项目配置，以及维护者的全部能力 |
| 项目维护者 | `PROJECT_MAINTAINER` | 用例审核/冻结/回滚/黄金集、模型与环境维护、密钥读取、共享环境、口径/取数维护、流转审批、项目数据清理 |
| 项目执行者 | `PROJECT_RUNNER` | 用例增改删（草稿）/导入导出/调试、任务创建/停止/导出、执行重试/标注、私有 Prompt 写、个人调测环境、候选分诊、流转发起、本人令牌 |
| 项目观察者 | `PROJECT_VIEWER` | 项目内全量只读 |

> 项目角色按 `VIEWER → RUNNER → MAINTAINER → OWNER` 逐级叠加。非平台管理员进入项目后，不再与平台角色业务权限取并集。

---

## 2. 权限模型

```text
用户 sys_user ──< sys_user_role >── 平台角色 sys_role(scope=PLATFORM)
用户 sys_user ──< project_member >── 项目角色 sys_role(scope=PROJECT) ──< sys_role_permission >── 权限 sys_permission
```

- `sys_permission.code` 全局唯一，命名固定为 `资源:动作`，由代码目录同步到数据库。
- 平台角色保存默认权限；项目角色通过 `PROJECT_ROLE_PERMISSIONS` 继承。
- `PLATFORM_ONLY_PERMISSIONS` 只允许平台管理员持有：账号、角色、审计、判分器自检、Worker 池运维。
- PAT 禁止申请平台权限、项目管理权限或 `*`；运行时生效权限 = 当前项目成员权限 ∩ token scopes。

---

## 3. 数据模型

| 表 | 作用 |
| --- | --- |
| `sys_user` | 账号、密码哈希、状态、`token_version`、首登改密、失败次数与锁定 |
| `sys_role` | 角色编码、名称、`scope=PLATFORM/PROJECT`、`data_scope`、内置标识 |
| `sys_permission` | 权限目录（60 条） |
| `sys_user_role` | 用户与平台角色关联 |
| `sys_role_permission` | 角色与权限关联 |
| `project_member` | 用户与项目角色关联；进入项目的唯一业务授权来源 |
| `sys_api_token` | 项目级 PAT：仅存 SHA-256 哈希、scopes、过期与吊销时间 |
| `sys_audit_log` | 登录、账号、角色、项目与业务写操作审计，可带 `project_id` / `domain_id` |

约束：

- `ProjectMember(project_id, user_id)` 唯一。
- `sys_user.username_lower` 唯一，登录名创建后不可改。
- 内置角色不可删除；`SYSTEM_ADMIN` 权限固定为全量。
- 审计只追加，不提供修改/删除接口。

---

## 4. 认证与会话

### 4.1 登录

- 账号来自数据库，密码使用 bcrypt（cost 12），校验在线程池执行，避免阻塞事件循环。
- 登录成功后返回 `access_token`、有效期与用户资料（角色、权限、`must_change_password`）。
- 失败登录计入 `failed_login_count`；超过阈值后在 `locked_until` 前拒绝登录。

### 4.2 JWT

```json
{
  "sub": "<user_id>",
  "username": "<username>",
  "ver": 1,
  "jti": "<uuid>",
  "iat": "...",
  "exp": "..."
}
```

- 服务端每次请求都校验账号状态与 `token_version`。
- 改密、重置密码、禁用、调整角色都会递增 `token_version`，旧 Token 下次请求立即 401。
- 浏览器下载使用 60 秒短时 `download` ticket，绑定签发时的 `project_id`，仅允许访问导出路径。

### 4.3 PAT

- 前缀 `bqb_pat_`，仅存哈希；可设置过期时间与权限子集。
- 每次鉴权实时校验用户、项目、业务域、项目成员与角色状态，成员被移除后立即失效。
- PAT 永远不具备平台管理员身份，也不能写 `PLATFORM` / `DOMAIN` 共享资产。

---

## 5. 授权执行

请求链路：

```text
JWT / PAT 认证
  → 账号状态与 token_version 校验
  → 解析 X-Project-Id / X-Project-Code（PAT 锁定单项目）
  → 加载当前项目角色与实时权限
  → require_permission / require_project_permission
  → 业务对象级校验
  → RLS 事务上下文（app.current_project_id / app.current_domain_id）
```

- 读请求要求对应 `:read`；写请求要求模块写权限之一。
- 用户、角色、审计等平台接口使用 `require_permission`。
- 项目业务接口使用 `require_project_permission` / `require_project_module_access`。
- 缺少项目上下文返回 400；认证失败 401；权限不足 403。

对象级规则（服务层强制）：

1. 不能禁用自己、不能修改自己的平台角色。
2. 至少保留一个启用状态的 `SYSTEM_ADMIN`。
3. 不能审批自己发起的用例流转单。
4. 个人调测环境访问校验创建者/项目负责人；用例冻结/删除、任务停止/删除目前只做权限码校验（除用例 review 自审外，未强制创建者归属）。
5. 密钥明文只对具备 `*:secret_read` 的用户返回，其余接口统一掩码。

---

## 6. API 与前端

### 6.1 后端接口

| 模块 | 主要接口 |
| --- | --- |
| 认证 | `POST /auth/login`、`GET /auth/me`、`POST /auth/change-password`、`POST /auth/logout`、`POST /auth/download-ticket` |
| 用户 | `GET/POST /users`、`GET/PATCH /users/{id}`、`PUT /users/{id}/roles`、`POST /users/{id}/reset-password`、`POST /users/{id}/unlock` |
| 角色 | `GET/POST /roles`、`GET/PATCH/DELETE /roles/{id}`、`PUT /roles/{id}/permissions`、`GET /roles/permissions/catalog` |
| 工作空间 | `GET /workspaces/my`、Domain/Project CRUD、项目成员与项目令牌 |
| 审计 | `GET /audit-logs`（管理员可 `scope=all`） |
| 通知 | `GET /notifications` |

### 6.2 前端

- 路由：`/admin/users`、`/admin/roles`、`/admin/audit`，分别要求 `user:read` / `role:read` / `audit:read`；`PLATFORM_AUDITOR` 具备只读权限，可查看但不可写。仅 `/admin/domains` 要求 `SYSTEM_ADMIN`。
- 页面：`frontend/src/access/UsersView.vue`、`RolesView.vue`、`AuditView.vue`、`AccessTabs.vue`。
- `stores/auth.ts` 保存用户、角色、权限，提供 `can` / `canAny` / `hasRole`。
- 项目切换与项目权限由 `/workspaces/my` 下发，前端不硬编码权限表。

---

## 7. 安全清单

- [x] 密码 bcrypt；JWT 不携带权限快照。
- [x] 改密/改角色/禁用递增 `token_version`。
- [x] 平台权限与项目权限分离，默认拒绝。
- [x] PAT 项目锁定、权限交集、人走失效。
- [x] 审计只追加，关键管理操作全覆盖。
- [x] 用户/角色/项目成员变更写审计，并在下次请求重新加载权限。
