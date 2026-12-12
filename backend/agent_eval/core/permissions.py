"""权限目录与内置角色默认权限。

权限目录由代码维护，数据库只保存目录副本和角色绑定关系。
新增权限码后，``sync_auth_seed`` 会补进数据库并自动授予 SYSTEM_ADMIN。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class PermissionCode(StrEnum):
    DASHBOARD_READ = "dashboard:read"

    CASE_READ = "case:read"
    CASE_CREATE = "case:create"
    CASE_UPDATE = "case:update"
    CASE_DELETE = "case:delete"
    CASE_IMPORT = "case:import"
    CASE_EXPORT = "case:export"
    CASE_REVIEW = "case:review"
    CASE_FREEZE = "case:freeze"
    CASE_ROLLBACK = "case:rollback"
    CASE_DEBUG = "case:debug"

    TASK_READ = "task:read"
    TASK_CREATE = "task:create"
    TASK_STOP = "task:stop"
    TASK_DELETE = "task:delete"
    TASK_EXPORT = "task:export"
    TASK_TRIAGE = "task:triage"

    EXECUTION_READ = "execution:read"
    EXECUTION_RETRY = "execution:retry"
    EXECUTION_EXPORT = "execution:export"
    EXECUTION_ANNOTATE = "execution:annotate"

    PROMPT_READ = "prompt:read"
    PROMPT_WRITE = "prompt:write"
    PROMPT_ROLLBACK = "prompt:rollback"

    ENVIRONMENT_READ = "environment:read"
    ENVIRONMENT_WRITE = "environment:write"
    ENVIRONMENT_SECRET_READ = "environment:secret_read"

    MODEL_READ = "model:read"
    MODEL_WRITE = "model:write"
    MODEL_TEST = "model:test"
    MODEL_SECRET_READ = "model:secret_read"

    CAPABILITY_READ = "capability:read"
    CAPABILITY_WRITE = "capability:write"
    CAPABILITY_EXECUTE = "capability:execute"

    CALIBER_READ = "caliber:read"
    CALIBER_WRITE = "caliber:write"

    CANDIDATE_READ = "candidate:read"
    CANDIDATE_TRIAGE = "candidate:triage"
    CANDIDATE_PROMOTE = "candidate:promote"

    GRADER_RUN = "grader:run"
    STATS_READ = "stats:read"

    USER_READ = "user:read"
    USER_WRITE = "user:write"
    USER_RESET_PASSWORD = "user:reset_password"

    ROLE_READ = "role:read"
    ROLE_WRITE = "role:write"
    ROLE_ASSIGN = "role:assign"

    AUDIT_READ = "audit:read"

    # ---- ARCH-007 通知自服务（个人中心 / 收件箱 / 订阅矩阵） ----
    NOTIFICATION_READ = "notification:read"
    NOTIFICATION_SUBSCRIBE_SELF = "notification:subscribe_self"

    MAINTENANCE_READ = "maintenance:read"
    MAINTENANCE_WRITE = "maintenance:write"

    # ---- 项目级（两级 RBAC）----
    PROJECT_READ = "project:read"
    PROJECT_MANAGE = "project:manage"
    PROJECT_MEMBERS_MANAGE = "project:members:manage"
    PROJECT_TOKENS_MANAGE = "project:tokens:manage"
    PROJECT_TOKENS_SELF = "project:tokens:self"
    ENV_MANAGE_SHARED = "env:manage_shared"
    CASE_FLOW_PULL = "case_flow:pull"
    CASE_FLOW_PROMOTE_SUBMIT = "case_flow:promote_submit"
    CASE_FLOW_PROMOTE_APPROVE = "case_flow:promote_approve"
    CASE_TIER_GOLDEN = "case:tier_golden"
    OPS_WORKERS_READ = "ops:workers:read"
    OPS_WORKERS_DRAIN = "ops:workers:drain"
    # ---- ARCH-001 §3.1 平台级新增 ----
    DOMAIN_MANAGE = "domain:manage"
    OPS_PLATFORM_READ = "ops:platform:read"
    OPS_CLEANUP = "ops:cleanup"
    # ---- ARCH-001 §3.1 业务域级 ----
    DOMAIN_READ = "domain:read"
    DOMAIN_MEMBERS_MANAGE = "domain:members:manage"
    DOMAIN_PROJECTS_MANAGE = "domain:projects:manage"
    DOMAIN_ASSET_WRITE = "domain:asset_write"


#: 权限作用域常量（与 models.enums.PermissionScope 对齐，避免 core 依赖 models）
SCOPE_PLATFORM = "PLATFORM"
SCOPE_DOMAIN = "DOMAIN"
SCOPE_PROJECT = "PROJECT"


@dataclass(frozen=True, slots=True)
class PermissionDef:
    code: str
    name: str
    module: str
    action: str
    description: str
    sort: int
    scope: str = SCOPE_PROJECT


def _p(
    code: PermissionCode,
    name: str,
    module: str,
    action: str,
    description: str,
    sort: int,
    scope: str = SCOPE_PROJECT,
) -> PermissionDef:
    return PermissionDef(code.value, name, module, action, description, sort, scope)


PERMISSION_CATALOG: tuple[PermissionDef, ...] = (
    _p(PermissionCode.DASHBOARD_READ, "查看测试大盘", "dashboard", "read", "全局看板与统计概览", 10),
    _p(PermissionCode.CASE_READ, "查看用例", "case", "read", "查看用例资产与版本", 100),
    _p(PermissionCode.CASE_CREATE, "新建用例", "case", "create", "创建单条或批量用例", 101),
    _p(PermissionCode.CASE_UPDATE, "编辑用例", "case", "update", "编辑草稿，自动生成版本", 102),
    _p(PermissionCode.CASE_DELETE, "删除用例", "case", "delete", "仅允许删除草稿", 103),
    _p(PermissionCode.CASE_IMPORT, "导入用例", "case", "import", "从 Excel 批量导入", 104),
    _p(PermissionCode.CASE_EXPORT, "导出用例", "case", "export", "导出 Excel 用例文件", 105),
    _p(PermissionCode.CASE_REVIEW, "审核用例", "case", "review", "审核通过或驳回，不能自审", 106),
    _p(PermissionCode.CASE_FREEZE, "冻结用例", "case", "freeze", "冻结版本并锁定内容", 107),
    _p(PermissionCode.CASE_ROLLBACK, "回滚用例", "case", "rollback", "回滚到指定历史版本", 108),
    _p(PermissionCode.CASE_DEBUG, "调试用例", "case", "debug", "在沙盒环境执行单条用例", 109),
    _p(PermissionCode.TASK_READ, "查看任务", "task", "read", "查看批量任务与进度", 200),
    _p(PermissionCode.TASK_CREATE, "创建任务", "task", "create", "基于已发布用例创建任务", 201),
    _p(PermissionCode.TASK_STOP, "停止任务", "task", "stop", "中止或停止计划", 202),
    _p(PermissionCode.TASK_DELETE, "删除任务", "task", "delete", "删除任务及其记录", 203),
    _p(PermissionCode.TASK_EXPORT, "导出任务", "task", "export", "导出任务执行结果", 204),
    _p(PermissionCode.TASK_TRIAGE, "处理失败用例", "task", "triage", "对失败/异常执行做分派、推进与关闭", 205),
    _p(PermissionCode.EXECUTION_READ, "查看执行结果", "execution", "read", "查看执行追踪与 Trace", 300),
    _p(PermissionCode.EXECUTION_RETRY, "重试执行", "execution", "retry", "重试失败用例", 301),
    _p(PermissionCode.EXECUTION_EXPORT, "导出执行结果", "execution", "export", "导出执行明细", 302),
    _p(
        PermissionCode.EXECUTION_ANNOTATE,
        "标记执行结果",
        "execution",
        "annotate",
        "人工标记失败根因与问题归属",
        303,
    ),
    _p(PermissionCode.PROMPT_READ, "查看 Prompt", "prompt", "read", "查看模板与版本", 400),
    _p(PermissionCode.PROMPT_WRITE, "编辑 Prompt", "prompt", "write", "新建版本与修改模板", 401),
    _p(PermissionCode.PROMPT_ROLLBACK, "回滚 Prompt", "prompt", "rollback", "回滚模板版本", 402),
    _p(PermissionCode.ENVIRONMENT_READ, "查看环境", "environment", "read", "查看环境配置，密钥掩码", 500),
    _p(PermissionCode.ENVIRONMENT_WRITE, "编辑环境", "environment", "write", "新建或修改环境", 501),
    _p(PermissionCode.ENVIRONMENT_SECRET_READ, "查看环境密钥", "environment", "secret_read", "读取环境密钥明文", 502),
    _p(PermissionCode.MODEL_READ, "查看模型", "model", "read", "查看模型注册信息", 600),
    _p(PermissionCode.MODEL_WRITE, "编辑模型", "model", "write", "注册或修改模型配置", 601),
    _p(PermissionCode.MODEL_TEST, "测试模型", "model", "test", "执行模型连通性测试", 602),
    _p(PermissionCode.MODEL_SECRET_READ, "查看模型密钥", "model", "secret_read", "读取模型 Key 明文", 603),
    _p(PermissionCode.CAPABILITY_READ, "查看取数资产", "capability", "read", "查看取数工具与数据源", 700),
    _p(PermissionCode.CAPABILITY_WRITE, "编辑取数资产", "capability", "write", "维护取数工具与数据源", 701),
    _p(PermissionCode.CAPABILITY_EXECUTE, "执行取数探针", "capability", "execute", "执行只读取数探针", 702),
    _p(PermissionCode.CALIBER_READ, "查看业务口径", "caliber", "read", "查看业务口径", 800),
    _p(PermissionCode.CALIBER_WRITE, "编辑业务口径", "caliber", "write", "维护业务口径", 801),
    _p(PermissionCode.CANDIDATE_READ, "查看候选池", "candidate", "read", "查看用例候选", 900),
    _p(PermissionCode.CANDIDATE_TRIAGE, "候选池分诊", "candidate", "triage", "标记候选状态", 901),
    _p(PermissionCode.CANDIDATE_PROMOTE, "候选转正", "candidate", "promote", "将候选转成正式用例", 902),
    _p(PermissionCode.GRADER_RUN, "判分器自检", "grader", "run", "执行判分器自检", 1000, SCOPE_PLATFORM),
    _p(PermissionCode.STATS_READ, "查看运营统计", "stats", "read", "查看看板与统计", 1100),
    _p(PermissionCode.USER_READ, "查看用户", "user", "read", "查看账号列表与详情", 1200, SCOPE_PLATFORM),
    _p(PermissionCode.USER_WRITE, "管理用户", "user", "write", "创建、编辑、禁用账号", 1201, SCOPE_PLATFORM),
    _p(PermissionCode.USER_RESET_PASSWORD, "重置密码", "user", "reset_password", "重置用户密码", 1202, SCOPE_PLATFORM),
    _p(PermissionCode.ROLE_READ, "查看角色", "role", "read", "查看角色与权限", 1300, SCOPE_PLATFORM),
    _p(PermissionCode.ROLE_WRITE, "管理角色", "role", "write", "创建、修改角色与权限", 1301, SCOPE_PLATFORM),
    _p(PermissionCode.ROLE_ASSIGN, "分配角色", "role", "assign", "给用户分配角色", 1302, SCOPE_PLATFORM),
    _p(PermissionCode.AUDIT_READ, "查看审计日志", "audit", "read", "查看登录与操作审计", 1400, SCOPE_PLATFORM),
    _p(
        PermissionCode.NOTIFICATION_READ,
        "查看本人通知",
        "notification",
        "read",
        "查看本人收件箱、事件目录、订阅矩阵与投递记录",
        1450,
        SCOPE_PLATFORM,
    ),
    _p(
        PermissionCode.NOTIFICATION_SUBSCRIBE_SELF,
        "管理本人通知订阅",
        "notification",
        "subscribe_self",
        "管理本人总开关、外部通道与订阅矩阵",
        1451,
        SCOPE_PLATFORM,
    ),
    _p(PermissionCode.MAINTENANCE_READ, "查看数据治理", "maintenance", "read", "查看库容、保留策略与清理记录", 1500),
    _p(PermissionCode.MAINTENANCE_WRITE, "执行数据清理", "maintenance", "write", "预览或执行数据清理", 1501),
    _p(PermissionCode.PROJECT_READ, "查看团队", "project", "read", "查看所属团队与团队内资源", 1600),
    _p(PermissionCode.PROJECT_MANAGE, "管理团队", "project", "manage", "修改团队配额、留存与启停", 1601),
    _p(
        PermissionCode.PROJECT_MEMBERS_MANAGE,
        "管理团队成员",
        "project",
        "members:manage",
        "增删团队成员与团队角色",
        1602,
    ),
    _p(
        PermissionCode.PROJECT_TOKENS_MANAGE,
        "管理团队令牌",
        "project",
        "tokens:manage",
        "签发与吊销团队全员 API Token",
        1603,
    ),
    _p(
        PermissionCode.PROJECT_TOKENS_SELF,
        "签发本人令牌",
        "project",
        "tokens:self",
        "签发与吊销本人单团队 / 个人多团队 API Token",
        1604,
    ),
    _p(
        PermissionCode.ENV_MANAGE_SHARED,
        "管理共享环境",
        "environment",
        "manage_shared",
        "创建/修改 QA 共享基准环境",
        1605,
    ),
    _p(PermissionCode.CASE_FLOW_PULL, "拉取测试用例", "case_flow", "pull", "从同项目 QA 团队拉取用例子集", 1606),
    _p(
        PermissionCode.CASE_FLOW_PROMOTE_SUBMIT,
        "提交用例晋级",
        "case_flow",
        "promote_submit",
        "向同项目 QA 团队提交用例晋级",
        1607,
    ),
    _p(
        PermissionCode.CASE_FLOW_PROMOTE_APPROVE,
        "审核用例晋级",
        "case_flow",
        "promote_approve",
        "审核并合入用例晋级单",
        1608,
    ),
    _p(
        PermissionCode.CASE_TIER_GOLDEN,
        "标记黄金用例",
        "case",
        "tier_golden",
        "在 QA 团队空间标记/取消黄金用例",
        1609,
    ),
    _p(
        PermissionCode.OPS_WORKERS_READ,
        "查看 Worker 池",
        "ops",
        "workers:read",
        "查看在线与排空中 Worker",
        1610,
        SCOPE_PLATFORM,
    ),
    _p(
        PermissionCode.OPS_WORKERS_DRAIN,
        "排空 Worker",
        "ops",
        "workers:drain",
        "触发 Worker 软排空",
        1611,
        SCOPE_PLATFORM,
    ),
    # ---- ARCH-001 §3.1 平台级新增 ----
    _p(
        PermissionCode.DOMAIN_MANAGE,
        "全局项目管理",
        "domain",
        "manage",
        "全平台项目管理、审批新项目注册申请、跨用户一键分配多项目角色",
        1700,
        SCOPE_PLATFORM,
    ),
    _p(
        PermissionCode.OPS_PLATFORM_READ,
        "平台运维观测",
        "ops",
        "platform:read",
        "全平台健康 / 存储总览等平台级只读运维观测",
        1701,
        SCOPE_PLATFORM,
    ),
    _p(
        PermissionCode.OPS_CLEANUP,
        "全平台清理",
        "ops",
        "cleanup",
        "全平台跨租户数据清理",
        1702,
        SCOPE_PLATFORM,
    ),
    # ---- ARCH-001 §3.1 业务域级 ----
    _p(
        PermissionCode.DOMAIN_READ,
        "查看所属项目",
        "domain",
        "read",
        "查看所负责项目的元信息、成员与团队",
        1800,
        SCOPE_DOMAIN,
    ),
    _p(
        PermissionCode.DOMAIN_MEMBERS_MANAGE,
        "管理项目成员",
        "domain",
        "members:manage",
        "管理本项目成员、审批入组/晋升申请、签发项目邀请码",
        1801,
        SCOPE_DOMAIN,
    ),
    _p(
        PermissionCode.DOMAIN_PROJECTS_MANAGE,
        "管理项目团队",
        "domain",
        "projects:manage",
        "调整本项目 DEV/QA 团队配置",
        1802,
        SCOPE_DOMAIN,
    ),
    _p(
        PermissionCode.DOMAIN_ASSET_WRITE,
        "维护项目共享资产",
        "domain",
        "asset_write",
        "维护本项目 L2 共享资产（Prompt / 口径 / 模型 / 数据源 / 能力 / Telemetry）",
        1803,
        SCOPE_DOMAIN,
    ),
)


ALL_PERMISSION_CODES: frozenset[str] = frozenset(p.code for p in PERMISSION_CATALOG)
PERMISSION_BY_CODE: dict[str, PermissionDef] = {p.code: p for p in PERMISSION_CATALOG}


@dataclass(frozen=True, slots=True)
class BuiltinRole:
    code: str
    name: str
    description: str
    data_scope: str
    is_system: bool
    permissions: frozenset[str]
    scope: str = "PLATFORM"
    # 仅 scope='DOMAIN' 使用：派生 DEV / QA 阶段的项目角色编码；None 表示无权进入该阶段
    dev_role_code: str | None = None
    qa_role_code: str | None = None


_ALL = ALL_PERMISSION_CODES
_BUILTIN_ROLES: tuple[BuiltinRole, ...] = (
    BuiltinRole(
        code="SYSTEM_ADMIN",
        name="系统管理员",
        description="管理账号、角色、环境、模型与全局配置",
        data_scope="ALL",
        is_system=True,
        permissions=_ALL,
    ),
    BuiltinRole(
        code="PLATFORM_AUDITOR",
        name="平台审计员",
        description="只读查看全平台审计日志、账号与角色、Worker 池与平台运维观测，并支持个人通知订阅",
        data_scope="ALL",
        is_system=True,
        permissions=frozenset(
            {
                PermissionCode.AUDIT_READ.value,
                PermissionCode.USER_READ.value,
                PermissionCode.ROLE_READ.value,
                PermissionCode.OPS_WORKERS_READ.value,
                PermissionCode.OPS_PLATFORM_READ.value,
                PermissionCode.NOTIFICATION_READ.value,
                PermissionCode.NOTIFICATION_SUBSCRIBE_SELF.value,
            }
        ),
    ),
    BuiltinRole(
        code="PLATFORM_MEMBER",
        name="普通平台成员",
        description="新建账号默认角色；内置锁定为空权限底座，业务权限完全来源于项目/团队成员角色",
        data_scope="ALL",
        is_system=True,
        permissions=frozenset(
            {
                PermissionCode.NOTIFICATION_READ.value,
                PermissionCode.NOTIFICATION_SUBSCRIBE_SELF.value,
            }
        ),
    ),
)

_PROJECT_READ_PERMS = frozenset(
    {
        PermissionCode.PROJECT_READ.value,
        PermissionCode.DASHBOARD_READ.value,
        PermissionCode.CASE_READ.value,
        PermissionCode.TASK_READ.value,
        PermissionCode.EXECUTION_READ.value,
        PermissionCode.PROMPT_READ.value,
        PermissionCode.ENVIRONMENT_READ.value,
        PermissionCode.MODEL_READ.value,
        PermissionCode.CAPABILITY_READ.value,
        PermissionCode.CALIBER_READ.value,
        PermissionCode.CANDIDATE_READ.value,
        PermissionCode.STATS_READ.value,
        PermissionCode.MAINTENANCE_READ.value,
    }
)

_PROJECT_RUNNER_PERMS = _PROJECT_READ_PERMS | frozenset(
    {
        PermissionCode.CASE_CREATE.value,
        PermissionCode.CASE_UPDATE.value,
        PermissionCode.CASE_DELETE.value,
        PermissionCode.CASE_IMPORT.value,
        PermissionCode.CASE_EXPORT.value,
        PermissionCode.CASE_DEBUG.value,
        PermissionCode.TASK_CREATE.value,
        PermissionCode.TASK_STOP.value,
        PermissionCode.TASK_EXPORT.value,
        PermissionCode.TASK_TRIAGE.value,
        PermissionCode.EXECUTION_RETRY.value,
        PermissionCode.EXECUTION_EXPORT.value,
        PermissionCode.EXECUTION_ANNOTATE.value,
        PermissionCode.PROMPT_WRITE.value,
        PermissionCode.ENVIRONMENT_WRITE.value,
        PermissionCode.CAPABILITY_EXECUTE.value,
        PermissionCode.CANDIDATE_TRIAGE.value,
        PermissionCode.CANDIDATE_PROMOTE.value,
        PermissionCode.PROJECT_TOKENS_SELF.value,
        PermissionCode.CASE_FLOW_PULL.value,
        PermissionCode.CASE_FLOW_PROMOTE_SUBMIT.value,
    }
)

_PROJECT_MAINTAINER_PERMS = _PROJECT_RUNNER_PERMS | frozenset(
    {
        PermissionCode.CASE_REVIEW.value,
        PermissionCode.CASE_FREEZE.value,
        PermissionCode.CASE_ROLLBACK.value,
        PermissionCode.TASK_DELETE.value,
        PermissionCode.PROMPT_ROLLBACK.value,
        PermissionCode.ENVIRONMENT_SECRET_READ.value,
        PermissionCode.MODEL_SECRET_READ.value,
        PermissionCode.MODEL_WRITE.value,
        PermissionCode.MODEL_TEST.value,
        PermissionCode.CAPABILITY_WRITE.value,
        PermissionCode.CALIBER_WRITE.value,
        PermissionCode.MAINTENANCE_WRITE.value,
        PermissionCode.ENV_MANAGE_SHARED.value,
        PermissionCode.CASE_FLOW_PROMOTE_APPROVE.value,
        PermissionCode.CASE_TIER_GOLDEN.value,
    }
)

_PROJECT_OWNER_PERMS = _PROJECT_MAINTAINER_PERMS | frozenset(
    {
        PermissionCode.PROJECT_MANAGE.value,
        PermissionCode.PROJECT_MEMBERS_MANAGE.value,
        PermissionCode.PROJECT_TOKENS_MANAGE.value,
        PermissionCode.ENV_MANAGE_SHARED.value,
        PermissionCode.CASE_FLOW_PROMOTE_APPROVE.value,
        PermissionCode.CASE_TIER_GOLDEN.value,
    }
)

_PROJECT_ROLES: tuple[BuiltinRole, ...] = (
    BuiltinRole(
        code="PROJECT_OWNER",
        name="团队负责人",
        description="团队全部权限，含成员、令牌与团队配置管理",
        data_scope="ALL",
        is_system=True,
        permissions=_PROJECT_OWNER_PERMS,
        scope="PROJECT",
    ),
    BuiltinRole(
        code="PROJECT_MAINTAINER",
        name="团队专家",
        description="业务与环境管理、晋级审核与黄金用例维护",
        data_scope="ALL",
        is_system=True,
        permissions=_PROJECT_MAINTAINER_PERMS,
        scope="PROJECT",
    ),
    BuiltinRole(
        code="PROJECT_RUNNER",
        name="团队成员",
        description="用例/环境/任务/执行读写运行与晋级提交，仅可签发本人令牌",
        data_scope="ALL",
        is_system=True,
        permissions=_PROJECT_RUNNER_PERMS,
        scope="PROJECT",
    ),
    BuiltinRole(
        code="PROJECT_VIEWER",
        name="团队访客",
        description="团队内全量只读",
        data_scope="ALL",
        is_system=True,
        permissions=_PROJECT_READ_PERMS,
        scope="PROJECT",
    ),
)

_DOMAIN_ROLES: tuple[BuiltinRole, ...] = (
    BuiltinRole(
        code="DOMAIN_OWNER",
        name="项目负责人",
        description="所辖项目治理：成员、下属团队、共享资产；DEV/QA 均派生为团队负责人",
        data_scope="ALL",
        is_system=True,
        permissions=frozenset(
            {
                PermissionCode.DOMAIN_READ.value,
                PermissionCode.DOMAIN_MEMBERS_MANAGE.value,
                PermissionCode.DOMAIN_PROJECTS_MANAGE.value,
                PermissionCode.DOMAIN_ASSET_WRITE.value,
            }
        ),
        scope=SCOPE_DOMAIN,
        dev_role_code="PROJECT_OWNER",
        qa_role_code="PROJECT_OWNER",
    ),
    BuiltinRole(
        code="DOMAIN_QA_LEAD",
        name="测试主管",
        description="所辖项目 QA 团队负责人 + 项目共享资产维护 + DEV 团队只读观测",
        data_scope="ALL",
        is_system=True,
        permissions=frozenset(
            {
                PermissionCode.DOMAIN_READ.value,
                PermissionCode.DOMAIN_ASSET_WRITE.value,
            }
        ),
        scope=SCOPE_DOMAIN,
        dev_role_code="PROJECT_VIEWER",
        qa_role_code="PROJECT_OWNER",
    ),
    BuiltinRole(
        code="DOMAIN_DEV_LEAD",
        name="开发主管",
        description="所辖项目 DEV 团队负责人 + QA 团队只读观测",
        data_scope="ALL",
        is_system=True,
        permissions=frozenset({PermissionCode.DOMAIN_READ.value}),
        scope=SCOPE_DOMAIN,
        dev_role_code="PROJECT_OWNER",
        qa_role_code="PROJECT_VIEWER",
    ),
    BuiltinRole(
        code="DOMAIN_VIEWER",
        name="项目访客",
        description="跨关注项目只读看数",
        data_scope="ALL",
        is_system=True,
        permissions=frozenset({PermissionCode.DOMAIN_READ.value}),
        scope=SCOPE_DOMAIN,
        dev_role_code="PROJECT_VIEWER",
        qa_role_code="PROJECT_VIEWER",
    ),
)

_BUILTIN_ROLES = (*_BUILTIN_ROLES, *_PROJECT_ROLES, *_DOMAIN_ROLES)

BUILTIN_ROLES: tuple[BuiltinRole, ...] = _BUILTIN_ROLES
BUILTIN_ROLE_CODES: frozenset[str] = frozenset(r.code for r in BUILTIN_ROLES)
SYSTEM_ADMIN_CODE = "SYSTEM_ADMIN"
DEFAULT_PLATFORM_ROLE_CODE = "PLATFORM_MEMBER"
PLATFORM_AUDITOR_CODE = "PLATFORM_AUDITOR"
PROJECT_ROLE_CODES: frozenset[str] = frozenset(r.code for r in _PROJECT_ROLES)
DOMAIN_ROLE_CODES: frozenset[str] = frozenset(r.code for r in _DOMAIN_ROLES)
#: 三层作用域权限码（互斥）
PLATFORM_PERMISSION_CODES: frozenset[str] = frozenset(
    p.code for p in PERMISSION_CATALOG if p.scope == SCOPE_PLATFORM
)
DOMAIN_PERMISSION_CODES: frozenset[str] = frozenset(
    p.code for p in PERMISSION_CATALOG if p.scope == SCOPE_DOMAIN
)
PROJECT_PERMISSION_CODES: frozenset[str] = frozenset(
    p.code for p in PERMISSION_CATALOG if p.scope == SCOPE_PROJECT
)
SCOPE_PERMISSION_CODES: dict[str, frozenset[str]] = {
    SCOPE_PLATFORM: PLATFORM_PERMISSION_CODES,
    SCOPE_DOMAIN: DOMAIN_PERMISSION_CODES,
    SCOPE_PROJECT: PROJECT_PERMISSION_CODES,
}
PLATFORM_ONLY_PERMISSIONS: frozenset[str] = PLATFORM_PERMISSION_CODES
#: 任何 PAT / USER 令牌都绝不可携带的权限：全部平台级 + 全部业务域级治理 + 项目管理特权
#: + ``project:tokens:self``（令牌不得自举签发新令牌）。
#: ARCH-007 §3.3：通知自服务两项权限是个人主权能力，显式允许个人 PAT 勾选。
PAT_ALLOWED_PLATFORM_PERMISSIONS: frozenset[str] = frozenset(
    {
        PermissionCode.NOTIFICATION_READ.value,
        PermissionCode.NOTIFICATION_SUBSCRIBE_SELF.value,
    }
)
PAT_FORBIDDEN_PERMISSIONS: frozenset[str] = (
    PLATFORM_PERMISSION_CODES - PAT_ALLOWED_PLATFORM_PERMISSIONS
) | DOMAIN_PERMISSION_CODES | frozenset(
    {"project:manage", "project:members:manage", "project:tokens:manage", "project:tokens:self"}
)
#: 兼容旧引用：平台接口需独立保留在 CurrentUser.platform_permissions 中的权限集合
PROJECT_ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    r.code: r.permissions for r in _PROJECT_ROLES
}
DOMAIN_ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    r.code: r.permissions for r in _DOMAIN_ROLES
}
DOMAIN_ROLE_CODES_REQUIRING_APPROVAL: frozenset[str] = frozenset(
    {"DOMAIN_OWNER", "DOMAIN_QA_LEAD", "DOMAIN_DEV_LEAD"}
)


def role_default_permissions(code: str) -> frozenset[str]:
    for role in BUILTIN_ROLES:
        if role.code == code:
            return role.permissions
    return frozenset()


def builtin_role(code: str) -> BuiltinRole | None:
    for role in BUILTIN_ROLES:
        if role.code == code:
            return role
    return None


def permission_modules() -> list[str]:
    seen: list[str] = []
    for item in PERMISSION_CATALOG:
        if item.module not in seen:
            seen.append(item.module)
    return seen
