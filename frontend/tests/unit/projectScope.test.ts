import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { test } from 'node:test'

import { firstAccessiblePath } from '../../src/utils/accessibleRoute.ts'
import { viewScopeKey } from '../../src/utils/viewScope.ts'

function reader(codes: string[]) {
  const set = new Set(codes)
  return { can: (code: string) => set.has(code) }
}

test('默认落地路由：平台级权限优先级保持不变', () => {
  assert.equal(firstAccessiblePath(reader(['dashboard:read'])), '/')
  assert.equal(firstAccessiblePath(reader(['task:read'])), '/tasks')
  assert.equal(firstAccessiblePath(reader(['case:read'])), '/cases')
  assert.equal(firstAccessiblePath(reader(['prompt:read'])), '/prompts')
  assert.equal(firstAccessiblePath(reader(['stats:read'])), '/ops')
  assert.equal(firstAccessiblePath(reader(['user:read'])), '/admin/users')
  assert.equal(firstAccessiblePath(reader(['role:read'])), '/admin/roles')
  assert.equal(firstAccessiblePath(reader(['audit:read'])), '/admin/audit')
  assert.equal(firstAccessiblePath(reader(['environment:read'])), '/settings')
  // ARCH-001 §6.2：零权限用户落到入驻中心 /onboarding，不再 403
  assert.equal(firstAccessiblePath(reader([])), '/onboarding')
})

test('纯项目成员（无平台级权限）结合项目权限落到首个有权限页面而非 403', () => {
  const platform = reader([]) // /auth/me 不带项目权限
  const project = reader(['case:read'])
  // ARCH-001 §6.2：零项目、零平台权限 → 入驻中心 /onboarding（不再 403 死循环）
  assert.equal(firstAccessiblePath(platform), '/onboarding')
  assert.equal(firstAccessiblePath(platform, project), '/cases')

  const opsOnly = reader(['caliber:read'])
  assert.equal(firstAccessiblePath(platform, opsOnly), '/ops')

  const settingsOnly = reader(['model:read'])
  assert.equal(firstAccessiblePath(platform, settingsOnly), '/settings')

  // 平台权限与项目权限任一命中即可；落地顺序按路由优先级（dashboard → task → case → prompt），
  // 与权限来源无关
  assert.equal(firstAccessiblePath(reader(['prompt:read']), reader(['task:read'])), '/tasks')
  assert.equal(firstAccessiblePath(reader(['task:read']), reader(['dashboard:read'])), '/')
})

test('router.ts 与 ForbiddenView/LoginView 均把项目权限纳入默认路由计算', () => {
  const root = fileURLToPath(new URL('../../src/', import.meta.url))
  const routerSource = readFileSync(`${root}router.ts`, 'utf8')
  assert.match(routerSource, /resolveFirstAccessiblePath\(auth, workspace\)/)
  const forbidden = readFileSync(`${root}views/ForbiddenView.vue`, 'utf8')
  assert.match(forbidden, /firstAccessiblePath\(auth, workspace\)/)
  const login = readFileSync(`${root}views/LoginView.vue`, 'utf8')
  assert.match(login, /firstAccessiblePath\(auth, workspace\)/)
})

test('router-view 组件 key：跨项目同路由生成不同 key，同页 query 变化不影响 key', () => {
  const projA = viewScopeKey({ projectId: 1, routeName: 'cases' })
  const projB = viewScopeKey({ projectId: 2, routeName: 'cases' })
  assert.notEqual(projA, projB)
  assert.equal(projA, '1:cases')

  // 同一项目、同一路由：key 稳定（筛选 / 分页 query 不参与）
  assert.equal(
    viewScopeKey({ projectId: 1, routeName: 'cases' }),
    viewScopeKey({ projectId: 1, routeName: 'cases' }),
  )

  // 无项目 ID 时回退路由参数中的项目编码；再回退 platform
  assert.equal(viewScopeKey({ routeProjectCode: 'ask-bill-dev', routeName: 'cases' }), 'ask-bill-dev:cases')
  assert.equal(viewScopeKey({ routeName: 'forbidden' }), 'platform:forbidden')
  // 路由名缺失时回退路径
  assert.equal(viewScopeKey({ projectId: 3, routeName: undefined, routePath: '/p/x/y' }), '3:/p/x/y')
})

test('AppShell 为 router-view 绑定了项目级 key', () => {
  const root = fileURLToPath(new URL('../../src/', import.meta.url))
  const shell = readFileSync(`${root}components/AppShell.vue`, 'utf8')
  assert.match(shell, /<component :is="Component" :key="viewScopeKey" \/>/)
  assert.match(shell, /buildViewScopeKey\(\{\s*projectId: workspace\.currentProject\?\.id/)
})

test('业务权限误用清零：仅平台级权限保留 auth.can / auth.canAny', () => {
  const root = fileURLToPath(new URL('../../src/', import.meta.url))
  const traceInspector = readFileSync(`${root}views/components/CaseTraceInspector.vue`, 'utf8')
  assert.doesNotMatch(traceInspector, /auth\.canAny\(\['execution:annotate'/)
  assert.match(traceInspector, /canInProjectAny\(\['execution:annotate', 'execution:retry'\]\)/)
})

test('平台审计与无项目运维路由：PLATFORM_AUDITOR 与仅持平台运维权者不再落入 403，且不存在幽灵权限码', () => {
  assert.equal(
    firstAccessiblePath(reader(['audit:read', 'user:read', 'role:read', 'ops:workers:read', 'ops:platform:read'])),
    '/admin/users',
  )
  assert.equal(firstAccessiblePath(reader(['ops:workers:read'])), '/admin/ops')
  assert.equal(firstAccessiblePath(reader(['grader:run'])), '/admin/ops')

  const root = fileURLToPath(new URL('../../src/', import.meta.url))
  for (const rel of ['router.ts', 'components/AppShell.vue', 'utils/accessibleRoute.ts']) {
    const src = readFileSync(`${root}${rel}`, 'utf8')
    assert.doesNotMatch(src, /telemetry_provider:read/)
  }
})

test('AUDIT-032：零项目平台运维角色即使传入 workspace store 也落到 /admin/ops，有项目才落到 /ops', () => {
  // 生产调用方（LoginView / ForbiddenView）总是传入 workspace store 对象；
  // 判定依据必须是「是否存在可进入项目」而不是「是否传入了 store」。
  const emptyWorkspace = { can: () => false, projects: [] }
  const withProject = { can: () => false, projects: [{ id: 1 }] }
  assert.equal(firstAccessiblePath(reader(['ops:workers:read']), emptyWorkspace), '/admin/ops')
  assert.equal(firstAccessiblePath(reader(['ops:platform:read']), { can: () => false }), '/admin/ops')
  assert.equal(firstAccessiblePath(reader(['ops:workers:read']), withProject), '/ops')
  assert.equal(firstAccessiblePath(reader(['grader:run']), withProject), '/ops')
  // 不传 workspace 的历史单测口径保持不变
  assert.equal(firstAccessiblePath(reader(['ops:workers:read'])), '/admin/ops')
})

test('运营后台与平台运维按入口拆分 Tab：平台类只在 /admin/ops，项目类只在 /p/:code/ops', () => {
  const root = fileURLToPath(new URL('../../src/', import.meta.url))
  const ops = readFileSync(`${root}views/OpsView.vue`, 'utf8')
  // 以路由名判定平台入口，避免两个入口渲染同一套 Tab
  assert.match(ops, /const isPlatformOps = computed/)
  assert.match(ops, /route\.name === 'admin-ops'/)
  // 平台类 Tab：必须处于平台入口 + 持平台权限
  assert.match(ops, /if \(item\.scope === 'platform'\) \{/)
  assert.match(ops, /if \(!isPlatformOps\.value\) return false/)
  // 项目类 Tab：平台入口不展示
  assert.match(ops, /if \(isPlatformOps\.value\) return false\s*return Boolean\(workspace\.currentProject\) && canInProject\(item\.permission\)/)
  // 判分器自检后端为 require_platform_permission('grader:run')，运行按钮不能再按项目权限判定
  assert.doesNotMatch(ops, /v-if="canInProject\('grader:run'\)"/)
  assert.match(ops, /v-if="auth\.isAdmin \|\| canPlatform\('grader:run'\)"/)
  // 两个入口页头文案区分，不再共用「Ops · 运营后台」
  assert.match(ops, /Ops · 运营后台/)
  assert.match(ops, /Ops · 平台运维/)
  // 项目内只持平台权限时回落到平台运维入口，避免空页面
  assert.match(ops, /if \(!TABS\.value\.length\) \{\s*void router\.replace\(isPlatformOps\.value \? '\/403' : '\/admin\/ops'\)/)

  // 导航可见性同步收敛：「运营后台」不再被平台运维权限点亮
  const shell = readFileSync(`${root}components/AppShell.vue`, 'utf8')
  const opsNav = shell.slice(shell.indexOf("name: 'ops'"), shell.indexOf("name: 'access'"))
  assert.ok(opsNav.includes("label: '运营后台'"))
  assert.doesNotMatch(opsNav, /ops:workers:read|ops:platform:read|grader:run/)
})
