import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { test } from 'node:test'

import { projectNavPath } from '../../src/utils/projectNav.ts'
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
  assert.match(shell, /:to="settingsPath"/)
  // 项目内导航不再出现裸 to="/cases" / to="/tasks" 形式
  assert.doesNotMatch(shell, /to="(\/cases|\/tasks|\/prompts|\/promotions|\/ops|\/settings\/project)"/)
})

test('P0-11：登出 reset 显式清除跨 Tab 共享的「上次项目」记忆', () => {
  const store = read('stores/workspace.ts')
  assert.match(store, /function reset\(\): void \{[\s\S]*?localStorage\.removeItem\(LAST_PROJECT_KEY\)/)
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
test('P0-14：preserve_golden 复选框读取后端 target_case_tier，黄金集盲测屏蔽态有提示', () => {
  const view = read('views/PromotionsView.vue')
  assert.match(view, /detail\.target_case_tier === 'QA_GOLDEN'/)
  assert.doesNotMatch(view, /\?\.case_tier === 'QA_GOLDEN'/)
  assert.match(view, /detail\.target_snapshot_redacted/)
  assert.match(view, /detail\.has_diff/)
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

test('P1：AppShell 平台导航用 canPlatform、项目导航用 canInProject，无项目上下文不拉通知，SYSTEM_ADMIN 始终可见 /domains', () => {
  const shell = read('components/AppShell.vue')
  assert.match(shell, /\? auth\.canPlatform\(code\)/)
  assert.match(shell, /: auth\.isAdmin \|\| workspace\.canInProject\(code\)/)
  assert.match(shell, /if \(!auth\.canPlatform\('audit:read'\) \|\| !workspace\.currentProject\) return/)
  assert.match(shell, /v-if="auth\.canPlatform\('audit:read'\) && workspace\.currentProject"/)
  assert.match(shell, /item\.multiProject && !auth\.isAdmin && !workspace\.multiProjectView/)
  assert.doesNotMatch(shell, /const has = \(code: string\) => auth\.can\(code\) \|\| workspace\.can\(code\)/)
  const workspace = read('stores/workspace.ts')
  assert.match(workspace, /function canInProject\(code: string\): boolean/)
})

test('P1：OnboardingView 允许已加入项目发起晋升申请、PROJECT 申请展示项目 ID、待审建域申请可撤销', () => {
  const view = read('views/OnboardingView.vue')
  assert.match(view, /:disabled="item\.pending"/)
  assert.doesNotMatch(view, /:disabled="item\.joined"/)
  assert.match(view, /item\.target_type === 'DOMAIN' \? `领域 #\$\{item\.domain_id\}` : `项目 #\$\{item\.project_id\}`/)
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

test('P1：OpsView / SettingsView 为 DataSources、Capabilities、Models 补齐协作入口并按资源类型刷新', () => {
  const ops = read('views/OpsView.vue')
  for (const kind of ['data-sources', 'capabilities']) {
    for (const action of ['assetFork', 'assetSyncUpstream', 'assetPublish', 'assetRequestPublish', 'assetPromote', 'assetImpact', 'assetDeprecate']) {
      assert.match(ops, new RegExp(`${action}\\('${kind}', item\\)`), `${action} ${kind}`)
    }
  }
  assert.match(ops, /async function reloadAssetKind\(kind: AssetKind\)/)
  assert.match(ops, /if \(kind === 'calibers'\) await loadCalibers\(\)\s*else if \(kind === 'data-sources'\) await loadSources\(\)\s*else await loadCapabilities\(\)/)
  // 协作函数不再硬编码 loadCalibers
  const assetFns = ops.slice(ops.indexOf('async function assetFork'), ops.indexOf('function upstreamBadge'))
  assert.doesNotMatch(assetFns, /await loadCalibers\(\)/)
  // 申请发布补齐写权限守卫
  assert.match(ops, /if \(!canInProject\(ASSET_WRITE_PERM\[kind\]\)\)/)
  assert.match(ops, /item\.scope_type === 'STAGE' && canInProject\('caliber:write'\)" class="btn-ghost btn-xs" @click="assetRequestPublish/)

  const settings = read('views/SettingsView.vue')
  for (const action of ['modelFork', 'modelSyncUpstream', 'modelPublish', 'modelRequestPublish', 'modelPromote', 'modelImpact', 'modelDeprecate']) {
    assert.match(settings, new RegExp(`@click="${action}\\(item\\)"`), action)
  }
  assert.match(settings, /onboardingApi\.assets\.fork\('models', item\.id, \{\}\)/)
  assert.match(settings, /await loadModels\(\)/)
  // allow_dev_debug 开关基于当前编辑环境的 visibility，而非列表筛选器 envVisibility
  assert.match(settings, /currentStage === 'QA' && envForm\.visibility === 'SHARED'/)
  assert.doesNotMatch(settings, /envVisibility !== 'PERSONAL'/)
})

test('P1：RolesView 锁定角色只读、分母使用 scopedPermissions、派生角色变更计入未保存', () => {
  const roles = read('access/RolesView.vue')
  assert.match(roles, /const isReadOnly = computed\(\(\) => isLockedRole\.value \|\| !canWriteRole\.value\)/)
  assert.match(roles, /\{\{ totalSelected \}\} \/ \{\{ scopedPermissions\.length \}\}/)
  assert.match(roles, /\(devRoleId\.value \?\? null\) !== \(selectedRole\.value\.dev_role_id \?\? null\)/)
  assert.match(roles, /\(qaRoleId\.value \?\? null\) !== \(selectedRole\.value\.qa_role_id \?\? null\)/)
})

test('P1：UsersView 写操作按 user:write / user:reset_password / role:assign 显隐，域目录按 domain:manage 门控', () => {
  const users = read('access/UsersView.vue')
  assert.match(users, /if \(canPlatform\('domain:manage'\)\) \{\s*const directory = await onboardingApi\.directory\(\)/)
  assert.match(users, /v-if="canPlatform\('user:write'\)" class="btn btn-xs" :disabled="!selectedIds\.length \|\| saving" @click="bulkDisable"/)
  assert.match(users, /selected\.status === 'PENDING' && canPlatform\('user:write'\)/)
  assert.match(users, /v-if="canPlatform\('user:reset_password'\)" class="btn btn-xs" :disabled="saving" @click="resetPassword"/)
  assert.match(users, /selected\.status === 'LOCKED' && canPlatform\('user:write'\)"/)
  assert.match(users, /v-else-if="canPlatform\('user:write'\)"/)
  assert.match(users, /:disabled="!canPlatform\('role:assign'\)"/)
  assert.match(users, /v-else-if="canPlatform\('role:assign'\)" class="btn btn-xs btn-primary" :disabled="saving \|\| !selected" @click="saveRoles"/)
})

test('P1：MyMcpTokensModal 处理空有效期、USER 白名单多选、输出完整 /mcp URL、重开按角色重置类型', () => {
  const modal = read('components/MyMcpTokensModal.vue')
  assert.match(modal, /v-model="expiresDaysText"/)
  assert.doesNotMatch(modal, /v-model\.number="expiresDays"/)
  assert.match(modal, /expires_in_days: needsExpiry\.value && expiresDays\.value !== null \? expiresDays\.value : null/)
  assert.match(modal, /return `\$\{window\.location\.origin\}\/mcp`/)
  assert.match(modal, /toggleAllowed\(p\.id\)/)
  assert.match(modal, /allowed_project_ids: scopeType\.value === 'USER' && allowedProjectIds\.value\.length/)
  assert.match(modal, /if \(!auth\.isAdmin && scopeType\.value === 'GLOBAL'\) scopeType\.value = 'PROJECT'/)
  // 仅具备令牌签发资格的项目可被选为 PROJECT 令牌目标
  assert.match(modal, /project:tokens:self' \|\| code === 'project:tokens:manage'/)
})

test('P1：DomainsView / ProjectSettingsView 待审批角色下拉默认选中申请角色，内联改角色失败自动回滚', () => {
  const domains = read('views/admin/DomainsView.vue')
  assert.match(domains, /approved_role_id: item\.approved_role_id \?\? item\.requested_role_id/)
  const settings = read('views/ProjectSettingsView.vue')
  assert.match(settings, /approved_role_id: item\.approved_role_id \?\? item\.requested_role_id/)
  const changeRole = settings.slice(settings.indexOf('async function changeRole'), settings.indexOf('async function changeRole') + 900)
  assert.match(changeRole, /catch \(exc\) \{[\s\S]*?await load\(\)/)
})
