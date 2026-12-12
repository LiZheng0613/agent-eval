import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { test } from 'node:test'

import { projectCrumbPath, projectNavPath } from '../../src/utils/projectNav.ts'
import { filterPermissionCodesByScope, rolePermissionProgress } from '../../src/utils/rolePermissionProgress.ts'
import { firstAccessiblePath } from '../../src/utils/accessibleRoute.ts'

const root = fileURLToPath(new URL('../../src/', import.meta.url))
const read = (rel: string) => readFileSync(`${root}${rel}`, 'utf8')

function reader(codes: string[]) {
  const set = new Set(codes)
  return { can: (code: string) => set.has(code) }
}

// ---------------------------------------------------------------- P0-11 ----
test('P0-11：项目内侧边栏链接显式拼接当前 Tab 的项目前缀，不再依赖 localStorage 裸路径重定向', () => {
  assert.equal(projectNavPath('/cases', 'ask-bill-dev'), '/p/ask-bill-dev/cases')
  assert.equal(projectNavPath('/', 'ask-bill-qa'), '/p/ask-bill-qa/dashboard')
  assert.equal(projectNavPath('tasks', 'ask-bill-dev'), '/p/ask-bill-dev/tasks')
  assert.equal(projectNavPath('/settings/', 'ask-bill-dev'), '/p/ask-bill-dev/settings')
  // 无当前项目上下文时保持原路径（由路由守卫决定去向）
  assert.equal(projectNavPath('/cases', null), '/cases')
  assert.equal(projectNavPath('/cases', undefined), '/cases')

  const shell = read('components/AppShell.vue')
  assert.match(shell, /:to="navPath\(item\)"/)
  assert.match(shell, /function navPath\(item: NavItem\): string/)
  assert.match(shell, /projectNavPath\(item\.path, workspace\.currentProject\?\.code\)/)
  assert.match(shell, /path: '\/settings'/)
  // 项目内导航不再出现裸 to="/cases" / to="/tasks" 形式
  assert.doesNotMatch(shell, /to="(\/cases|\/tasks|\/prompts|\/promotions|\/ops|\/settings\/project)"/)
})

test('P0-11：登出 reset 只清当前项目上下文，保留按账号隔离的「上次项目」记忆', () => {
  const store = read('stores/workspace.ts')
  const resetStart = store.indexOf('function reset(): void {')
  assert.ok(resetStart >= 0)
  const resetBody = store.slice(resetStart, store.indexOf('return {', resetStart))
  assert.match(resetBody, /currentProject\.value = null/)
  // 记忆按账号隔离后，登出不再删除，确保重新登录回到上次的项目/阶段（DEV/QA）
  assert.doesNotMatch(resetBody, /localStorage\.removeItem/)
  assert.match(store, /writeLastWorkspace\(project\.code\)/)
  assert.match(store, /readLastWorkspace\(\)/)

  const lastWorkspace = read('utils/lastWorkspace.ts')
  assert.match(lastWorkspace, /agent_eval_last_project:/)
  assert.match(lastWorkspace, /export function readLastWorkspace/)
  assert.match(lastWorkspace, /export function writeLastWorkspace/)
  assert.match(lastWorkspace, /export function resolveRestoredProject/)
})

// ---------------------------------------------------------------- P0-12 ----
test('P0-12：/audit-logs 不再属于平台前缀，项目态携带 X-Project-Id、scope=all 不携带', () => {
  const client = read('api/client.ts')
  const platformBlock = client.slice(
    client.indexOf('const PLATFORM_PATH_PREFIXES'),
    client.indexOf(']', client.indexOf('const PLATFORM_PATH_PREFIXES')),
  )
  assert.doesNotMatch(platformBlock, /'\/audit-logs'/)
  assert.match(client, /normalized\.startsWith\('\/audit-logs'\) && query\?\.scope === 'all'/)
})

test('P0-12：/admin/audit 对 PLATFORM_AUDITOR 可用——默认全平台范围并以 canPlatform(audit:read) 判定', () => {
  const audit = read('access/AuditView.vue')
  assert.match(audit, /const scopeMode = ref<'project' \| 'all'>\('all'\)/)
  assert.match(audit, /const canReadPlatformAudit = computed\(\(\) => auth\.canPlatform\('audit:read'\)\)/)
  assert.match(audit, /scope: canReadPlatformAudit\.value \? scopeMode\.value : undefined/)
  assert.match(audit, /<select v-if="canReadPlatformAudit" v-model="scopeMode"/)
  assert.doesNotMatch(audit, /auth\.isAdmin/)
  const auth = read('stores/auth.ts')
  assert.match(auth, /function canPlatform\(code: string\): boolean/)
})

// ---------------------------------------------------------------- P0-13 ----
test('P0-13：登录 / 注册激活后先加载工作空间再按首个可访问路径落地，邀请码注册直达工作台', () => {
  const login = read('views/LoginView.vue')
  const afterAuth = login.slice(login.indexOf('async function afterAuth'), login.indexOf('async function submit()'))
  assert.match(afterAuth, /await workspace\.loadWorkspaces\(\)/)
  assert.ok(afterAuth.indexOf('await workspace.loadWorkspaces()') < afterAuth.indexOf('firstAccessiblePath(auth, workspace)'))
  assert.match(login, /if \(status === 'ACTIVE'\) \{[\s\S]*?await afterAuth\(\)/)
  assert.doesNotMatch(login, /afterAuth\('\/onboarding'\)/)
  // DISABLED 隐藏注册 Tab；INVITE_ONLY 标注邀请码必填
  assert.match(login, /<button\s+v-if="!registerClosed"/)
  assert.match(login, /邀请码\{\{ registerInviteOnly \? '（必填）' : '（可选）' \}\}/)
  assert.match(login, /:required="registerInviteOnly"/)
  // 零项目普通成员仍落 /onboarding（不改变既有契约）
  assert.equal(firstAccessiblePath(reader([])), '/onboarding')
  assert.equal(firstAccessiblePath(reader([]), reader(['case:read'])), '/cases')
})

test('P0-13：零项目时保持 loaded=true 并保留 domains；加载失败标记错误态而不是重定向死循环', () => {
  const store = read('stores/workspace.ts')
  assert.match(store, /const loadError = ref<string \| null>\(null\)/)
  const loadFn = store.slice(store.indexOf('async function loadWorkspaces'), store.indexOf('function selectProjectByCode'))
  assert.match(loadFn, /loaded\.value = true/)
  assert.match(loadFn, /else clearCurrentProject\(\)/)
  assert.doesNotMatch(loadFn, /else reset\(\)/)
  const clearFn = store.slice(store.indexOf('function clearCurrentProject'), store.indexOf('async function loadWorkspaces'))
  assert.doesNotMatch(clearFn, /loaded\.value = false/)
  assert.doesNotMatch(clearFn, /domains\.value = \[\]/)
  const router = read('router.ts')
  assert.match(
    router,
    /catch \{[\s\S]*?if \(to\.name === 'forbidden' \|\| to\.name === 'onboarding-home' \|\| to\.name === 'onboarding'\) return true[\s\S]*?return \{ name: 'forbidden' \}/,
  )
})

// ---------------------------------------------------------------- P0-14 ----
test('P0-14：preserve_golden 审阅开关与黄金集保护由统一审批详情抽屉承载', () => {
  const view = read('views/components/ApprovalDetailDrawer.vue')
  assert.match(view, /preserveGolden/)
  assert.match(view, /detailJson\.action_type === 'UPDATE'/)
  assert.match(view, /preserve_golden: preserveGolden\.value/)
  assert.doesNotMatch(view, /v-html/)
  const types = read('types.ts')
  assert.match(types, /target_case_tier: CaseTier \| null/)
  assert.match(types, /target_snapshot_redacted: boolean/)
})

// ------------------------------------------------------------ 前端 P1 ----
test('P1：GovernanceShell 提供当前用户展示与退出登录，零项目用户在 /onboarding 可换号', () => {
  const shell = read('components/GovernanceShell.vue')
  assert.match(shell, /\{\{ auth\.displayName \}\}/)
  assert.match(shell, /@click="logout"/)
  assert.match(shell, /auth\.logout\(\)/)
})

test('P1：AppShell 平台导航用 canPlatform、项目导航用 canInProject，全员可拉通知，SYSTEM_ADMIN 始终可见 /domains', () => {
  const shell = read('components/AppShell.vue')
  assert.match(shell, /\? auth\.canPlatform\(code\)/)
  assert.match(shell, /: auth\.isAdmin \|\| workspace\.canInProject\(code\)/)
  assert.match(shell, /if \(!auth\.isAuthenticated\) return/)
  assert.match(shell, /useNotificationStream\(/)
  assert.doesNotMatch(shell, /auth\.canPlatform\('audit:read'\)/)
  assert.match(shell, /const showMultiProjectOverview = computed\(\s*\(\) => auth\.isAdmin \|\| workspace\.multiProjectView/)
  assert.doesNotMatch(shell, /const has = \(code: string\) => auth\.can\(code\) \|\| workspace\.can\(code\)/)
  const workspace = read('stores/workspace.ts')
  assert.match(workspace, /function canInProject\(code: string\): boolean/)
})

test('P1：OnboardingView 允许已加入项目发起晋升申请、PROJECT 申请展示项目 ID、待审建域申请可撤销', () => {
  const view = read('views/OnboardingView.vue')
  assert.match(view, /:disabled="item\.pending"/)
  assert.doesNotMatch(view, /:disabled="item\.joined"/)
  assert.match(view, /item\.target_type === 'DOMAIN' \? `项目 #\$\{item\.domain_id\}` : `团队 #\$\{item\.project_id\}`/)
  assert.match(view, /@click="cancelRegistration\(item\.id\)"/)
  assert.match(view, /onboardingApi\.domainRegistrations\.cancel\(id\)/)
})

test('P1：PromptAssetCenter 补齐影响面 / 软废弃，canPublishDomain 基于 can_manage_domain 或 domain:asset_write', () => {
  const center = read('views/components/PromptAssetCenter.vue')
  assert.match(center, /workspace\.currentProject\?\.can_manage_domain\) \|\| canDomain\('domain:asset_write'\)/)
  assert.match(center, /@click="emit\('deprecate'\)"/)
  assert.match(center, /@click="emit\('impact'\)"/)
  assert.doesNotMatch(center, /stage === 'QA' &&/)
  const prompts = read('views/PromptsView.vue')
  assert.match(prompts, /<BaseModal v-model="impactOpen" title="跨阶段影响面预检"/)
  assert.match(prompts, /impact\.qa_golden_cases/)
})

test('P1：OpsView / SettingsView 为 Capabilities、Models 补齐协作入口且 DataSource 裁撤伪发布', () => {
  const ops = read('views/OpsView.vue')
  for (const kind of ['calibers', 'capabilities']) {
    for (const action of ['assetFork', 'assetSyncUpstream', 'assetPublish', 'assetRequestPublish', 'assetImpact', 'assetDeprecate']) {
      assert.match(ops, new RegExp(`${action}\\('${kind}', item\\)`), `${action} ${kind}`)
    }
  }
  // ARCH-009：DataSource 物理库强绑定，发布 / 同步 / 提升按钮必须裁撤，仅保留 Fork / 影响面 / 软废弃。
  for (const action of ['assetSyncUpstream', 'assetPublish', 'assetRequestPublish', 'assetPromote']) {
    assert.doesNotMatch(ops, new RegExp(`${action}\\('data-sources', item\\)`), `${action} data-sources`)
  }
  assert.match(ops, /async function reloadAssetKind\(kind: AssetKind\)/)
  assert.match(ops, /if \(kind === 'calibers'\) await loadCalibers\(\)\s*else if \(kind === 'data-sources'\) await loadSources\(\)\s*else await loadCapabilities\(\)/)
  // 协作函数不再硬编码 loadCalibers
  const assetFns = ops.slice(ops.indexOf('async function assetFork'), ops.indexOf('function upstreamBadge'))
  assert.doesNotMatch(assetFns, /await loadCalibers\(\)/)
  // 申请发布补齐写权限守卫 + 直办/申请互斥
  assert.match(ops, /if \(!canInProject\(ASSET_WRITE_PERM\[kind\]\)\)/)
  assert.match(ops, /canManageDomain\.value &&\s*!isAssetPending/)
  assert.match(ops, /!canManageDomain\.value &&\s*!isAssetPending/)

  const settings = read('views/SettingsView.vue')
  assert.match(settings, /<RowActions :items="modelRowActions\(item\)" \/>/)
  const modelMenu = settings.slice(settings.indexOf('function modelRowActions'), settings.indexOf('async function loadModels'))
  for (const action of ['modelFork', 'modelSyncUpstream', 'modelPublish', 'modelRequestPublish', 'modelPromote', 'modelImpact', 'modelDeprecate']) {
    assert.match(modelMenu, new RegExp(`${action}\\(item\\)`), action)
  }
  assert.match(settings, /onboardingApi\.assets\.fork\('models', item\.id, \{\}\)/)
  assert.match(settings, /await loadModels\(\)/)
  // allow_dev_debug 开关基于当前编辑环境的 visibility，而非列表筛选器 envVisibility
  assert.match(settings, /currentStage === 'QA' && envForm\.visibility === 'SHARED'/)
  assert.doesNotMatch(settings, /envVisibility !== 'PERSONAL'/)
})

test('P1：RolesView 锁定角色只读、分母使用 scopedPermissions、派生角色变更计入未保存', () => {
  const roles = read('access/RolesView.vue')
  assert.match(roles, /const isReadOnly = computed\(\(\) => isLockedRole\.value \|\| !canWriteRole\.value \|\| !canManageSelected\.value\)/)
  assert.match(roles, /role\.grantable !== false/)
  // 分母由 rolePermissionProgress 按作用域对齐给出（普通角色 = scopedPermissions.length，超管 = 全量），见下方尾项用例
  assert.match(roles, /rolePermissionProgress\(selectedCodes\.value, permissions\.value, selectedScope\.value, \{ isAdmin: isAdminRole\.value \}\)/)
  assert.match(roles, /\{\{ totalSelected \}\} \/ \{\{ progressTotal \}\}/)
  assert.match(roles, /\(devRoleId\.value \?\? null\) !== \(selectedRole\.value\.dev_role_id \?\? null\)/)
  assert.match(roles, /\(qaRoleId\.value \?\? null\) !== \(selectedRole\.value\.qa_role_id \?\? null\)/)
})

test('P1：UsersView 写操作按 user:write / user:reset_password / role:assign 与 canManageSelected 显隐，域目录按 domain:manage 门控', () => {
  const users = read('access/UsersView.vue')
  assert.match(users, /if \(canPlatform\('domain:manage'\)\) \{\s*const directory = await onboardingApi\.directory\(\)/)
  assert.match(users, /v-if="canPlatform\('user:write'\)" class="btn btn-xs" :disabled="!selectedIds\.length \|\| saving" @click="bulkDisable"/)
  assert.match(users, /selected\.status === 'PENDING' && canPlatform\('user:write'\)/)
  assert.match(users, /v-if="canPlatform\('user:reset_password'\)" class="btn btn-xs" :disabled="saving" @click="resetPassword"/)
  assert.match(users, /selected\.status === 'LOCKED' && canPlatform\('user:write'\)"/)
  assert.match(users, /v-else-if="canPlatform\('user:write'\)"/)
  assert.match(users, /:disabled="!canPlatform\('role:assign'\)/)
  assert.match(users, /\(canPlatform\('role:assign'\) \|\| canPlatform\('domain:manage'\)\) && canManageSelected/)
  assert.match(users, /@click="saveChanges"/)
  // 抽屉不再在「负责的项目」内放置独立主按钮，避免修改平台角色后误点导致角色未保存
  assert.doesNotMatch(users, />保存项目角色<\/button>/)
  assert.match(users, /canManageSelected/)
})

test('P1：MyMcpTokensModal 处理空有效期、USER 白名单多选、输出完整 /mcp URL、重开按角色重置类型', () => {
  const modal = read('components/MyMcpTokensModal.vue')
  assert.match(modal, /v-model="expiresDaysText"/)
  assert.doesNotMatch(modal, /v-model\.number="expiresDays"/)
  // MCP-09：所有类型的令牌都提交界面上实际填写的有效期，不再对个人令牌固定提交 null
  assert.match(modal, /expires_in_days: expiresDays\.value/)
  assert.doesNotMatch(modal, /expires_in_days: needsExpiry\.value && expiresDays\.value !== null \? expiresDays\.value : null/)
  // 完整 /mcp URL 已抽到 utils/mcpToken.ts，由创建结果与令牌详情共用
  const mcpToken = read('utils/mcpToken.ts')
  assert.match(mcpToken, /window\.location\.origin\}\/mcp/)
  assert.match(modal, /import \{[^}]*mcpServersJson[^}]*\} from '\.\.\/utils\/mcpToken'/)
  assert.match(modal, /toggleAllowed\(p\.id\)/)
  // 多项目令牌必须提交非空白名单：未选项目时禁止提交
  assert.match(modal, /allowed_project_ids:\s*scopeType\.value === 'USER' \? \[\.\.\.allowedProjectIds\.value\] : null/)
  assert.match(modal, /const needsAllowedProjects = computed\(\(\) => scopeType\.value === 'USER' && allowedProjectIds\.value\.length === 0\)/)
  assert.match(modal, /!needsAllowedProjects\.value &&/)
  assert.doesNotMatch(modal, /allowed_project_ids: scopeType\.value === 'USER' && allowedProjectIds\.value\.length/)
  // 默认最小权限：只勾选基础只读权限（常量定义在 utils/mcpToken.ts）
  assert.match(modal, /selectedScopes = ref<string\[\]>\(\[\.\.\.DEFAULT_READONLY_SCOPES\]\)/)
  assert.match(modal, /import \{[^}]*DEFAULT_READONLY_SCOPES[^}]*\} from '\.\.\/utils\/mcpToken'/)
  assert.match(mcpToken, /const DEFAULT_READONLY_SCOPES = \[/)
  assert.match(mcpToken, /const SECRET_READ_SCOPES = \[/)
  // 单项目令牌置顶并标注为默认推荐
  assert.match(modal, /label: '单项目令牌（默认推荐）'/)
  assert.match(modal, /if \(!auth\.isAdmin && scopeType\.value === 'GLOBAL'\) scopeType\.value = 'PROJECT'/)
  // 仅具备令牌签发资格的项目可被选为 PROJECT 令牌目标
  assert.match(modal, /project:tokens:self' \|\| code === 'project:tokens:manage'/)
})

test('MCP-09：团队设置的令牌签发表单必须填写有效期并随请求提交', () => {
  const view = read('views/ProjectSettingsView.vue')
  assert.match(view, /v-model="tokenForm\.expiresDays"/)
  assert.match(view, /expires_in_days: expiresDays/)
  assert.match(view, /const TOKEN_EXPIRY_MAX_DAYS = 365/)
  // 有效期非法（为空、非数字、超出 1–365）时禁止提交
  assert.match(view, /expiresDays < TOKEN_EXPIRY_MIN_DAYS \|\| expiresDays > TOKEN_EXPIRY_MAX_DAYS/)
  const api = read('api/index.ts')
  assert.match(api, /createToken: \(projectId: number, payload: \{ name: string; scopes: string\[\]; expires_in_days\?: number \}\)/)
  // 细粒度权限区域提供全选 / 清空，点击按钮不触发展开折叠；选中密钥明文读取权限时给出风险提示
  assert.match(view, /@click\.stop\.prevent="selectAllTokenScopes"/)
  assert.match(view, /@click\.stop\.prevent="clearTokenScopes"/)
  assert.match(view, /function selectAllTokenScopes\(\): void \{\s*tokenForm\.scopes = \[\.\.\.SCOPES\]/)
  assert.match(view, /function clearTokenScopes\(\): void \{\s*tokenForm\.scopes = \[\]/)
  assert.match(view, /v-if="tokenHasSecretRead"/)
  // 进入页面时细粒度权限必须与默认档位一致；手动勾选后档位反向同步（一致显示档位，否则显示自定义）
  assert.match(view, /function applyTier\(\): void \{\s*tokenForm\.scopes = \[\.\.\.\(TIER_SCOPES\[tokenForm\.tier\] \?\? READ_SCOPES\)\]\s*\}\s*\/\*\*[^\n]*\*\/\s*applyTier\(\)/)
  assert.match(view, /function toggleScope[\s\S]*?syncTierWithScopes\(\)/)
  assert.match(view, /function selectAllTokenScopes[\s\S]*?syncTierWithScopes\(\)/)
  assert.match(view, /function clearTokenScopes[\s\S]*?syncTierWithScopes\(\)/)
  assert.match(view, /<option v-if="tokenForm\.tier === CUSTOM_TIER" :value="CUSTOM_TIER">自定义（已手动调整）<\/option>/)
})

test('P1：DomainsView / ProjectSettingsView 待审批角色下拉默认选中申请角色，内联改角色失败自动回滚', () => {
  const domains = read('views/admin/DomainsView.vue')
  assert.match(domains, /approved_role_id: item\.approved_role_id \?\? item\.requested_role_id/)
  const settings = read('views/ProjectSettingsView.vue')
  assert.match(settings, /approved_role_id: item\.approved_role_id \?\? item\.requested_role_id/)
  const changeRole = settings.slice(settings.indexOf('async function changeRole'), settings.indexOf('async function changeRole') + 900)
  assert.match(changeRole, /catch \(exc\) \{[\s\S]*?await load\(\)/)
})

// ------------------------------------------------------ 审计尾项 FIX-07 ----
const SCOPE_OF = (scope: string, n: number, prefix: string) =>
  Array.from({ length: n }, (_, i) => ({ code: `${prefix}:${i}`, name: `${prefix}#${i}`, module: prefix, scope }))

test('尾项 1：角色权限计数分子 <= 分母——超管全量 100%，普通角色按当前 scope 交集统计不再超过 100%', () => {
  // 平台 11 项 + 业务域 17 项 + 项目 27 项 = 全平台 55 项；SYSTEM_ADMIN 持全量 55 项
  const permissions = [...SCOPE_OF('PLATFORM', 11, 'platform'), ...SCOPE_OF('DOMAIN', 17, 'domain'), ...SCOPE_OF('PROJECT', 27, 'project')]
  const allCodes = permissions.map((item) => item.code)
  // 修复前：55 / 11 → 500%
  const admin = rolePermissionProgress(allCodes, permissions, 'PLATFORM', { isAdmin: true })
  assert.deepEqual(admin, { selected: 55, total: 55, percent: 100 })
  // 普通平台角色误带跨作用域权限码时按交集统计：仅计入 11 项平台权限中的 7 项
  const mixed = [...allCodes.slice(0, 7), ...permissions.filter((item) => item.scope !== 'PLATFORM').map((item) => item.code)]
  const member = rolePermissionProgress(mixed, permissions, 'PLATFORM', { isAdmin: false })
  assert.deepEqual(member, { selected: 7, total: 11, percent: 64 })
  assert.ok(member.selected <= member.total && member.percent <= 100)
  // PROJECT scope 同理；空权限 / 空 scope 不产生 NaN，也不超过 100
  assert.deepEqual(rolePermissionProgress([], permissions, 'PROJECT'), { selected: 0, total: 27, percent: 0 })
  assert.deepEqual(rolePermissionProgress(['project:1'], permissions, 'DOMAIN'), { selected: 0, total: 17, percent: 0 })
  assert.ok(rolePermissionProgress(allCodes, permissions, 'DOMAIN').percent <= 100)
  // 未在权限表登记的脏码不计入分子
  assert.equal(rolePermissionProgress(['ghost:1', 'platform:1'], permissions, 'PLATFORM').selected, 1)

  const roles = read('access/RolesView.vue')
  assert.match(roles, /rolePermissionProgress\(selectedCodes\.value, permissions\.value, selectedScope\.value, \{ isAdmin: isAdminRole\.value \}\)/)
  assert.match(roles, /const totalSelected = computed\(\(\) => progress\.value\.selected\)/)
  assert.match(roles, /const progressTotal = computed\(\(\) => progress\.value\.total\)/)
  assert.doesNotMatch(roles, /const totalSelected = computed\(\(\) => selectedCodes\.value\.length\)/)
})

test('尾项 1：复制角色仅保留副本作用域内的权限码，复制 SYSTEM_ADMIN 生成 PLATFORM 角色不再跨作用域 422', () => {
  const permissions = [...SCOPE_OF('PLATFORM', 11, 'platform'), ...SCOPE_OF('DOMAIN', 17, 'domain'), ...SCOPE_OF('PROJECT', 27, 'project')]
  const allCodes = permissions.map((item) => item.code)
  const copied = filterPermissionCodesByScope(allCodes, permissions, 'PLATFORM')
  assert.equal(copied.length, 11)
  assert.ok(copied.every((code) => code.startsWith('platform:')))
  assert.deepEqual(filterPermissionCodesByScope(allCodes, permissions, 'DOMAIN').slice(0, 2), ['domain:0', 'domain:1'])
  // 顺序保持、去重、丢弃未登记权限码
  assert.deepEqual(filterPermissionCodesByScope(['project:3', 'project:1', 'project:3', 'ghost'], permissions, 'PROJECT'), ['project:3', 'project:1'])

  const roles = read('access/RolesView.vue')
  const copyRole = roles.slice(roles.indexOf('function copyRole'), roles.indexOf('function toggleCreateCode'))
  assert.match(copyRole, /permission_codes: filterPermissionCodesByScope\(selectedRole\.value\.permission_codes, permissions\.value, scope\)/)
  assert.doesNotMatch(copyRole, /permission_codes: \[\.\.\.selectedRole\.value\.permission_codes\]/)
  // 提交创建前再按表单作用域裁剪一次
  const submitCreate = roles.slice(roles.indexOf('async function submitCreate'), roles.indexOf('async function confirmDelete'))
  assert.match(submitCreate, /const permissionCodes = filterPermissionCodesByScope\(createForm\.value\.permission_codes, permissions\.value, createForm\.value\.scope\)/)
  assert.match(submitCreate, /permission_codes: permissionCodes,/)
})

test('尾项 2：面包屑链接显式拼接当前 Tab 项目前缀，不再经 router.ts 裸路径重定向读 localStorage 跨 Tab 串项目', () => {
  assert.equal(projectCrumbPath('/tasks', 'ask-bill-qa'), '/p/ask-bill-qa/tasks')
  assert.equal(projectCrumbPath('/cases/12', 'ask-bill-qa'), '/p/ask-bill-qa/cases/12')
  assert.equal(projectCrumbPath('/', 'ask-bill-qa'), '/p/ask-bill-qa/dashboard')
  // 已带项目前缀 / 平台级路径原样返回；无项目上下文保持原路径（由路由守卫决定去向）
  assert.equal(projectCrumbPath('/p/ask-bill-dev/tasks', 'ask-bill-qa'), '/p/ask-bill-dev/tasks')
  assert.equal(projectCrumbPath('/admin/users', 'ask-bill-qa'), '/admin/users')
  assert.equal(projectCrumbPath('/admin', 'ask-bill-qa'), '/admin')
  assert.equal(projectCrumbPath('/tasks', null), '/tasks')

  const shell = read('components/AppShell.vue')
  assert.match(shell, /import \{ projectCrumbPath, projectNavPath \} from '\.\.\/utils\/projectNav'/)
  // 两种来源（breadcrumbStore.trail 与 route.meta.breadcrumb）都经过同一处前缀拼接；
  // breadcrumbFixed 只决定是否追加页标题，不绕过统一前缀拼接
  assert.match(
    shell,
    /const trail =[\s\S]*?breadcrumbStore\.trail\.length > 0[\s\S]*?breadcrumbStore\.trail[\s\S]*?route\.meta\.breadcrumbFixed === true[\s\S]*?\[\.\.\.parents\][\s\S]*?\[\.\.\.parents, \{ label: pageTitle\.value \}\][\s\S]*?to: projectCrumbPath\(crumb\.to, workspace\.currentProject\?\.code\)/,
  )
  assert.doesNotMatch(shell, /if \(breadcrumbStore\.trail\.length > 0\) return breadcrumbStore\.trail/)
  // 路由表中的面包屑父级仍是作用域内相对路径；AppShell 模板不得再出现裸 to="/cases" 等链接
  assert.match(read('router.ts'), /breadcrumb: \[\{ label: '批量任务', to: '\/tasks' \}\]/)
  // 用户与权限模块三个 Tab 固定同一段面包屑，切换 Tab 只换内容不换标题
  assert.equal((read('router.ts').match(/breadcrumbFixed: true/g) ?? []).length, 3)
  assert.doesNotMatch(shell, /to="(\/cases|\/tasks|\/prompts|\/promotions|\/ops|\/settings\/project)"/)
  // 兜底重定向仍只对「无项目上下文」的裸路径生效，且不会落到 /admin
  const router = read('router.ts')
  assert.match(router, /const code = readLastWorkspace\(\)\?\.code/)
})

test('尾项 3：SettingsView 可见性切为 PERSONAL 时同步关闭 allow_dev_debug，且个人环境提交恒为 false', () => {
  const settings = read('views/SettingsView.vue')
  assert.match(settings, /function syncVisibilityFlags\(\): void \{\s*if \(envForm\.visibility !== 'SHARED'\) envForm\.allow_dev_debug = false\s*\}/)
  assert.match(settings, /watch\(\s*\(\) => envForm\.visibility,\s*\(\) => syncVisibilityFlags\(\),\s*\)/)
  assert.match(settings, /allow_dev_debug: envForm\.visibility === 'SHARED' \? envForm\.allow_dev_debug : false,/)
  assert.doesNotMatch(settings, /allow_dev_debug: envForm\.allow_dev_debug,/)
})

test('尾项 4：ProjectSettingsView 待审申请在 load 时初始化 approved_role_id，内联改角色失败后重载回滚', () => {
  const settings = read('views/ProjectSettingsView.vue')
  const loadFn = settings.slice(settings.indexOf('async function load'), settings.indexOf('async function saveConfig'))
  assert.match(
    loadFn,
    /joinRequests\.value = joins\.map\(\(item\) =>\s*item\.status === 'PENDING' \? \{ \.\.\.item, approved_role_id: item\.approved_role_id \?\? item\.requested_role_id \} : item,?\s*\)/,
  )
  assert.doesNotMatch(loadFn, /joinRequests\.value = joins\s*$/m)
  // 非 PENDING 记录不被改写；审批提交仍兜底回退到 requested_role_id
  assert.match(settings, /approved_role_id: item\.approved_role_id \?\? item\.requested_role_id \}\)/)
  const changeRole = settings.slice(settings.indexOf('async function changeRole'), settings.indexOf('async function removeMember'))
  assert.match(changeRole, /catch \(exc\) \{\s*toast\.error\(exc instanceof ApiError \? exc\.message : '更新角色失败'\)\s*\/\/[^\n]*\n\s*await load\(\)\s*\}/)
  // <select> 仍以 member.role_id 为唯一真值来源（回滚即生效）
  assert.match(
    settings,
    /<select[\s\S]*?v-if="canMembers"[\s\S]*?:value="member\.role_id"[\s\S]*?@change="changeRole\(member\.id, Number\(\(\$event\.target as HTMLSelectElement\)\.value\)\)"/,
  )
})
