import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { test } from 'node:test'

import { defaultWorkbenchConfig, emptyRuntimeFilters } from '../../src/utils/caseWorkbench.ts'
import { applyFacetSelection, filterActiveCustomFields, toCaseListQuery } from '../../src/utils/caseWorkbench.ts'

test('R1-A08：编辑/复制时过滤已软删或停用的自定义字段，保留启用字段', () => {
  const values = {
    business_line: '账单分期',
    launch_batch: '旧值',
    legacy_field: '历史值',
    disabled_field: '停用值',
  }
  const fields = [
    { key: 'business_line' },
    { key: 'launch_batch', deleted_at: '2026-12-01T00:00:00' },
    { key: 'disabled_field', is_active: false },
  ]
  assert.deepEqual(filterActiveCustomFields(values, fields), {
    business_line: '账单分期',
  })
  // 字段目录尚未提供时不做破坏性过滤。
  assert.deepEqual(filterActiveCustomFields(values, undefined), values)
})

test('R1-A09：MULTI_SELECT 分面 JSON 数组文本还原为数组提交，单选值保持字符串', () => {
  const runtime = emptyRuntimeFilters()
  const multi = applyFacetSelection(runtime, 'custom:audience', '["企业","个人"]')
  assert.deepEqual(multi.customFilters.audience, ['企业', '个人'])
  const query = toCaseListQuery(defaultWorkbenchConfig(), multi, 1, 20)
  assert.equal(query.custom_filters, '{"audience":["企业","个人"]}')

  const single = applyFacetSelection(runtime, 'custom:audience', '企业')
  assert.equal(single.customFilters.audience, '企业')

  const cleared = applyFacetSelection(multi, 'custom:audience', '')
  assert.equal('audience' in cleared.customFilters, false)
})

test('R1-A09 / R1-A41 / R1-D04：工作台、路由与 facets 前端契约源码断言', () => {
  const root = fileURLToPath(new URL('../../src/', import.meta.url))
  const workbench = readFileSync(`${root}views/cases/CaseWorkbenchView.vue`, 'utf8')
  const deleteFn = workbench.slice(
    workbench.indexOf('async function deleteCaseRow'),
    workbench.indexOf('const flowMenuItems'),
  )
  assert.match(deleteFn, /await Promise\.all\(\[loadCases\(\), loadFacets\(\)\]\)/)
  assert.match(
    workbench,
    /mergeFilters\(effective\.value, runtimeFilters\)\.execEnvId/,
  )
  assert.match(
    workbench,
    /caseWorkbenchApi\.facets\(\s*effective\.value\.explorer\.facetField,\s*execEnvId,?\s*\)/,
  )
  assert.match(workbench, /key === 'exec_env_id'[\s\S]*?Promise\.all\(\[loadCases\(\), loadFacets\(\)\]\)/)

  const api = readFileSync(`${root}api/caseWorkbench.ts`, 'utf8')
  assert.match(api, /facets: \(facetField: string, execEnvId\?: number \| null\)/)
  assert.match(api, /exec_env_id: execEnvId/)

  const router = readFileSync(`${root}router.ts`, 'utf8')
  assert.match(router, /return \{ name: 'onboarding-home', replace: true \}/)
  assert.doesNotMatch(router, /return \{ name: 'onboarding', replace: true \}/)
  assert.match(router, /name: 'onboarding-home'/)
})
