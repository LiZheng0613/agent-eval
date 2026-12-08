import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  buildColumnCatalog,
  clampSidebarWidth,
  defaultWorkbenchConfig,
  emptyFilters,
  isWorkbenchDirty,
  moveColumn,
  serializeWorkbenchConfig,
  toCaseListQuery,
} from '../../src/utils/caseWorkbench.ts'

test('工作台默认配置稳定，筛选为空且默认表格布局', () => {
  const config = defaultWorkbenchConfig()
  assert.equal(config.layout, 'TABLE')
  assert.equal(config.density, 'COMFORTABLE')
  assert.deepEqual(config.filters, emptyFilters())
  assert.ok(config.columns.some((column) => column.key === 'exec_status'))
})

test('自定义字段会追加为 custom:key 列且默认按 show_in_list 显隐', () => {
  const columns = buildColumnCatalog([
    {
      id: 1,
      key: 'business_line',
      label: '业务线',
      field_type: 'SELECT',
      required: false,
      applies_to: 'ALL',
      show_in_list: true,
      sort_order: 0,
      is_system: false,
    },
    {
      id: 2,
      key: 'launch_batch',
      label: '上线批次',
      field_type: 'TEXT',
      required: false,
      applies_to: 'ALL',
      show_in_list: false,
      sort_order: 10,
      is_system: false,
    },
  ])
  assert.deepEqual(columns.at(-2)?.key, 'custom:business_line')
  assert.equal(columns.at(-2)?.visible, true)
  assert.equal(columns.at(-1)?.visible, false)
})

test('列调序不会越界，脏状态仅在快照存在时判断', () => {
  const config = defaultWorkbenchConfig()
  const reordered = moveColumn(config.columns, 'code', -1)
  assert.equal(reordered[0]?.key, 'code')
  const moved = moveColumn(config.columns, 'code', 1)
  assert.equal(moved[1]?.key, 'code')
  assert.equal(isWorkbenchDirty(config, null), false)
  const snapshot = serializeWorkbenchConfig(config)
  assert.equal(isWorkbenchDirty(config, snapshot), false)
  config.filters.execStatus = 'FAIL'
  assert.equal(isWorkbenchDirty(config, snapshot), true)
})

test('列表查询契约包含分类 / 执行环境 / 排序参数并剔除空值', () => {
  const config = defaultWorkbenchConfig()
  config.filters.categoryId = 12
  config.filters.execEnvId = 3
  config.filters.execStatus = 'FLAKY'
  config.filters.customFilters = { business_line: '账单' }
  config.sortBy = 'pass_rate'
  config.sortDir = 'asc'
  const query = toCaseListQuery(config, 2, 50)
  assert.equal(query.page, 2)
  assert.equal(query.category_id, 12)
  assert.equal(query.include_descendants, true)
  assert.equal(query.exec_env_id, 3)
  assert.equal(query.exec_status, 'FLAKY')
  assert.equal(query.custom_filters, '{"business_line":"账单"}')
  assert.equal(query.sort_by, 'pass_rate')
  assert.equal(query.sort_dir, 'asc')
  assert.equal(query.uncategorized, undefined)
})

test('侧栏宽度限制在 200..420 之间', () => {
  assert.equal(clampSidebarWidth(120), 200)
  assert.equal(clampSidebarWidth(600), 420)
  assert.equal(clampSidebarWidth(260.4), 260)
})