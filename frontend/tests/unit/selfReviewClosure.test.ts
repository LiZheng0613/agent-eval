import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

import { isRestrictedTokenProfile } from '../../src/utils/authIdentity.ts'
import { firstAccessiblePath, firstAdminAccessPath } from '../../src/utils/accessibleRoute.ts'

const root = fileURLToPath(new URL('../../src/', import.meta.url))
const repoRoot = fileURLToPath(new URL('../../../', import.meta.url))
const read = (rel: string) => readFileSync(`${root}${rel}`, 'utf8')

test('SR-24：authIdentity 仅精确枚举受限令牌角色，不误判 PATCH_ADMIN / DISPATCHER', () => {
  for (const role of ['PATCH_ADMIN', 'DISPATCHER', 'PLATFORM_MEMBER']) {
    assert.equal(isRestrictedTokenProfile({ role }, 'jwt-token'), false, role)
  }
  for (const role of ['PAT', 'RESTRICTED_PAT', 'TOKEN']) {
    assert.equal(isRestrictedTokenProfile({ role }, 'jwt-token'), true, role)
  }
})

test('SR-24：accessibleRoute 平台入口使用 canPlatform 判定受限 PAT', () => {
  const restricted = {
    can: (code: string) => code === 'user:read' || code === 'ops:workers:read',
    canPlatform: () => false,
  }
  assert.equal(firstAdminAccessPath(restricted), null)
  assert.equal(firstAccessiblePath(restricted), '/onboarding')

  const normal = {
    can: () => false,
    canPlatform: (code: string) => code === 'user:read',
  }
  assert.equal(firstAdminAccessPath(normal), '/admin/users')
  assert.equal(firstAccessiblePath(normal), '/admin/users')
})

test('SR-22：onboarding 保留 STALE / CHANGES_REQUESTED 且 prompts 发布映射完整', () => {
  const onboarding = read('api/onboarding.ts')
  assert.doesNotMatch(onboarding, /row\.status === 'CHANGES_REQUESTED' \|\| row\.status === 'STALE'/)
  assert.match(onboarding, /prompts: 'prompt_template'/)
})

test('SR-25：审批写方法统一走 platformHttp', () => {
  const approvals = read('api/approvals.ts')
  for (const method of ['approve', 'reject', 'requestChanges', 'withdraw', 'resubmit']) {
    const pattern = new RegExp(`${method}:[\\s\\S]*?platformHttp\\.post`)
    assert.match(approvals, pattern, method)
  }
})

test('SR-26：通知截断帧同连接去重且登出重置游标', () => {
  const stream = read('composables/useNotificationStream.ts')
  assert.match(stream, /replayTruncatedNotifiedGeneration/)
  assert.match(stream, /duplicateReplayTruncated/)
  const auth = read('stores/auth.ts')
  assert.match(auth, /resetLastDelivery\(\)/)
})

test('SR-20 / SR-21 / SR-23 / SR-27 / SR-28：前端回归门控与交互契约', () => {
  const taskProcessing = read('views/components/TaskProcessingView.vue')
  assert.match(taskProcessing, /void loadSummary\(\)/)
  assert.match(taskProcessing, /environmentFilterLabel/)
  assert.match(taskProcessing, /clearCluster = false/)
  assert.match(taskProcessing, /未绑定环境/)

  const drawer = read('views/cases/CaseViewSettingsDrawer.vue')
  assert.match(drawer, /if \(event\.key !== 'Tab'\) return\s+if \(hasHigherModal\(\)\) return/)
  assert.doesNotMatch(drawer, /<aside[\s\S]*?@keydown="onDrawerKeydown"/)

  const prompts = read('views/PromptsView.vue')
  assert.doesNotMatch(prompts, /preserveSelection/)
  assert.match(prompts, /scheduleKeywordSearch/)
  assert.match(prompts, /runKeywordSearchNow/)
  assert.match(prompts, /await loadDetail\(sourceId\)/)

  const sidebar = read('views/cases/CaseExplorerSidebar.vue')
  assert.match(sidebar, /facetFieldType/)
  assert.match(sidebar, /MULTI_SELECT/)

  const testCaseDrawer = read('views/components/TestCaseDrawer.vue')
  assert.match(testCaseDrawer, /props\.fieldsLoaded/)
  assert.match(testCaseDrawer, /shouldFilterFields/)

  const center = read('views/components/PromptAssetCenter.vue')
  assert.match(center, /canWriteTemplate/)
  assert.match(center, /canRollbackTemplate/)

  const readme = readFileSync(`${repoRoot}README.md`, 'utf8')
  assert.match(readme, /12 Resources/)
  assert.doesNotMatch(readme, /11 Resources/)
})

test('Committer review: clearRuntimeFilters resets page, switchClusterTask strips focus/page, logout disconnects WS first', () => {
  const workbench = read('views/cases/CaseWorkbenchView.vue')
  assert.match(workbench, /function clearRuntimeFilters\(\): void \{[\s\S]*?page\.value = 1[\s\S]*?reloadAll\(\)/)

  const taskProcessing = read('views/components/TaskProcessingView.vue')
  assert.match(taskProcessing, /function switchClusterTask\([\s\S]*?delete nextQuery\.focus[\s\S]*?delete nextQuery\.triage_page/)

  const authStore = read('stores/auth.ts')
  assert.match(authStore, /disconnectNotificationStream\(\)\s+resetLastDelivery\(\)/)
})
