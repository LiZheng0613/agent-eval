import { afterEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'

import CaseExplorerSidebar from '../../src/views/cases/CaseExplorerSidebar.vue'
import CaseDataTable from '../../src/views/cases/CaseDataTable.vue'
import CaseCardWall from '../../src/views/cases/CaseCardWall.vue'
import CaseSplitView from '../../src/views/cases/CaseSplitView.vue'
import CaseRuntimeSearchBar from '../../src/views/cases/CaseRuntimeSearchBar.vue'
import CaseViewSettingsDrawer from '../../src/views/cases/CaseViewSettingsDrawer.vue'
import CaseFieldDrawer from '../../src/views/cases/CaseFieldDrawer.vue'
import type {
  CaseColumnDescriptor,
  CaseFieldDefinition,
  CaseRuntimeFilters,
  CaseWorkbenchConfig,
  TestCase,
} from '../../src/types'
import { defaultWorkbenchConfig, emptyRuntimeFilters } from '../../src/utils/caseWorkbench'

const mounted: VueWrapper[] = []

function mountComponent(component: unknown, props: Record<string, unknown>): VueWrapper {
  const wrapper = mount(component as never, { props, attachTo: document.body })
  mounted.push(wrapper)
  return wrapper
}

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
})

function descriptor(overrides: Partial<CaseColumnDescriptor>): CaseColumnDescriptor {
  return {
    key: 'code',
    label: '用例编号',
    valueType: 'text',
    filterControl: 'text',
    supportsGrouping: false,
    supportsSorting: true,
    supportsFacet: false,
    supportsColumn: true,
    system: true,
    width: 132,
    defaultVisible: true,
    defaultPinned: true,
    ...overrides,
  }
}

function cases(): TestCase[] {
  return [
    {
      id: 101,
      code: 'BILL-REFUND-01',
      name: '跨月跨账期部分退款金额重算核验',
      description: null,
      case_type: 'SINGLE',
      status: 'ACTIVE',
      priority: 'P0',
      tags: ['退款', '对账'],
      environment_id: 1,
      request_variables: null,
      query: '退款',
      expected_answer: null,
      expected_rules: null,
      turns: null,
      session_expected: null,
      fail_fast: false,
      user_goal: null,
      initial_query: null,
      persona_description: null,
      hidden_context: null,
      max_turns: 5,
      terminate_conditions: null,
      simulator_template_id: null,
      simulator_template_strategy: 'LATEST',
      simulator_template_version: null,
      judge_template_id: null,
      judge_template_strategy: 'LATEST',
      judge_template_version: null,
      prompt_overrides: null,
      judge_model_ids: null,
      judge_strategy: 'AVG',
      pass_threshold: 60,
      current_version: 1,
      created_by: 'u',
      updated_by: 'u',
      created_at: '2026-12-01T00:00:00',
      updated_at: '2026-12-09T10:00:00',
      simulator_template_code: null,
      judge_template_code: null,
      simulator_template_name: null,
      judge_template_name: null,
      environment_name: null,
      case_tier: 'QA_GOLDEN',
      custom_fields: { business_line: '账单中心' },
      exec_stat: {
        env_scope_key: 0,
        last_execution_id: 9,
        last_status: 'FAIL',
        last_pass_flag: false,
        last_lucky_pass: false,
        pass_rate_20: 0.45,
        fail_streak: 3,
        flaky_score: 0.1,
        trend: ['P', 'F', 'F'],
        last_finished_at: '2026-12-09T09:00:00',
      },
    },
    {
      ...({} as TestCase),
      id: 102,
      code: 'BILL-TIER-04',
      name: '阶梯流量超额后次月账单出账口径',
      status: 'ACTIVE',
      priority: 'P1',
      tags: ['计费'],
      case_type: 'STATIC_MULTI',
      case_tier: 'QA_BASELINE',
      exec_stat: null,
    },
  ] as TestCase[]
}

describe('ARCH-010 v2 工作台组件', () => {
  it('CaseDataTable 多固定列按列权重计算列宽与 left，点击行跳详情且复选框不冒泡', async () => {
    const columns = [
      descriptor({ key: 'code', width: 132, pinned: true }),
      descriptor({ key: 'name', label: '用例名称', width: 260, pinned: true }),
      descriptor({ key: 'exec_status', label: '执行态', width: 132, pinned: false }),
    ]
    const wrapper = mountComponent(CaseDataTable, {
      cases: cases(),
      columns,
      density: 'COMFORTABLE',
      groupBy: '',
      selectedIds: [],
    })

    const colgroup = wrapper.findAll('colgroup col')
    expect(colgroup).toHaveLength(5)
    expect(colgroup[0].attributes('style')).toContain('width: 36px')
    expect(colgroup[1].attributes('style')).toContain('width: 161px')

    const pinnedCells = wrapper.findAll('tbody tr').at(0)!.findAll('td.is-pinned')
    expect(pinnedCells[0].attributes('style')).toContain('left: 36px')
    expect(pinnedCells[1].attributes('style')).toContain('left: 197px')

    await wrapper.findAll('tbody tr').at(0)!.trigger('click')
    expect(wrapper.emitted('open')?.[0]?.[0]).toMatchObject({ id: 101 })

    await wrapper.find('tbody input[type="checkbox"]').trigger('click')
    expect(wrapper.emitted('open')).toHaveLength(1)
    expect(wrapper.emitted('select-change')?.[0]?.[0]).toEqual([101])
  })

  it('CaseCardWall 点击卡片直接跳转详情', async () => {
    const wrapper = mountComponent(CaseCardWall, {
      cases: cases(),
      columns: [descriptor({ key: 'code' }), descriptor({ key: 'pass_rate', label: '通过率' })],
    })
    await wrapper.find('.case-card').trigger('click')
    expect(wrapper.emitted('open')?.[0]?.[0]).toMatchObject({ id: 101 })
  })

  it('CaseSplitView 仅在 SPLIT 时左右等高并排，右侧提供打开完整详情', async () => {
    const wrapper = mountComponent(CaseSplitView, {
      cases: cases(),
      columns: [descriptor({ key: 'code' }), descriptor({ key: 'name', label: '用例名称' })],
      selectedId: 101,
      density: 'COMFORTABLE',
    })
    expect(wrapper.find('.case-split-layout').exists()).toBe(true)
    expect(wrapper.findAll('.case-split-item')).toHaveLength(2)
    expect(wrapper.find('.case-split-detail').text()).toContain('近 20 次通过率')

    await wrapper.findAll('.case-split-item').at(1)!.trigger('click')
    expect(wrapper.emitted('select')?.[0]?.[0]).toBe(102)

    const open = wrapper.findAll('button').find((button) => button.text().includes('打开完整详情'))
    expect(open).toBeTruthy()
    await open!.trigger('click')
    expect(wrapper.emitted('open')?.[0]?.[0]).toMatchObject({ id: 101 })
  })

  it('CaseRuntimeSearchBar 只渲染当前视图勾选的搜索条件', () => {
    const filters: CaseRuntimeFilters = emptyRuntimeFilters()
    const wrapper = mountComponent(CaseRuntimeSearchBar, {
      filters,
      descriptors: [
        {
          key: 'keyword',
          label: '关键词搜索',
          control: 'text',
          placeholder: '搜索编号、名称或负责人…',
        },
        {
          key: 'exec_status',
          label: '执行状态',
          control: 'select',
          options: [
            { value: '', label: '全部执行态' },
            { value: 'FAIL', label: '最近失败' },
          ],
        },
      ],
      presetRules: [],
      activeTag: '',
      hasRuntimeInput: false,
    })
    expect(wrapper.findAll('.case-search-box input')).toHaveLength(1)
    expect(wrapper.findAll('select')).toHaveLength(1)
    expect(wrapper.text()).not.toContain('负责人')
  })

  it('CaseViewSettingsDrawer 收起看效果保留草稿预览，搜索条件勾选与布局切换即时更新', async () => {
    const config: CaseWorkbenchConfig = defaultWorkbenchConfig()
    const wrapper = mountComponent(CaseViewSettingsDrawer, {
      modelValue: true,
      config,
      views: [],
      activeViewId: null,
      defaultViewId: null,
      dirty: true,
      canUpdate: true,
      columnCatalog: [
        descriptor({ key: 'code' }),
        descriptor({ key: 'case_tier', label: '层级', supportsFacet: true, supportsGrouping: true }),
      ],
      filterCatalog: [
        { key: 'keyword', label: '关键词搜索', control: 'text' },
        { key: 'exec_env_id', label: '执行环境口径', control: 'select' },
        { key: 'exec_status', label: '执行状态', control: 'select' },
      ],
      saving: false,
    })

    const collapse = wrapper.findAll('button').find((button) => button.text().includes('收起看效果'))
    await collapse!.trigger('click')
    expect(wrapper.emitted('minimize')).toHaveLength(1)

    const envChip = wrapper.findAll('button').find((button) => button.text().includes('执行环境口径'))
    await envChip!.trigger('click')
    const updated = wrapper.emitted('update')?.at(-1)?.[0] as CaseWorkbenchConfig
    expect(updated.searchFields).toContain('exec_env_id')

    const cardLayout = wrapper.findAll('button').find((button) => button.text().includes('卡片墙'))
    await cardLayout!.trigger('click')
    const next = wrapper.emitted('update')?.at(-1)?.[0] as CaseWorkbenchConfig
    expect(next.layout).toBe('CARD')
  })

  it('CaseFieldDrawer 可编辑自定义字段并提交 update-field', async () => {
    const fields: CaseFieldDefinition[] = [
      {
        id: 7,
        key: 'business_line',
        label: '业务线',
        field_type: 'SELECT',
        options: [{ value: '账单中心', label: '账单中心' }],
        required: false,
        default_value: null,
        applies_to: 'ALL',
        show_in_list: true,
        sort_order: 1,
        is_system: false,
      },
    ]
    const wrapper = mountComponent(CaseFieldDrawer, { fields, canUpdate: true })
    await wrapper.find('button[title="编辑字段"]').trigger('click')
    await wrapper.find('.case-field-form__label').setValue('业务线（新）')
    await wrapper.find('.case-field-form__submit').trigger('click')

    const payload = wrapper.emitted('update-field')?.[0]?.[0] as {
      id: number
      payload: { label: string }
    }
    expect(payload.id).toBe(7)
    expect(payload.payload.label).toBe('业务线（新）')
  })

  it('保存视图更新 TEAM 视图时只有显式改范围才发送 allow_scope_change', async () => {
    const config = defaultWorkbenchConfig()
    const teamView = {
      id: 9,
      owner_user_id: null,
      scope: 'TEAM' as const,
      name: '账单中心极简卡片墙',
      description: null,
      config: { layout: 'CARD' },
      created_by: 'u',
      updated_by: 'u',
      is_default: false,
    }
    const wrapper = mountComponent(CaseViewSettingsDrawer, {
      modelValue: true,
      config,
      views: [teamView],
      activeViewId: 9,
      defaultViewId: null,
      dirty: false,
      canUpdate: true,
      columnCatalog: [descriptor({ key: 'code' })],
      filterCatalog: [{ key: 'keyword', label: '关键词搜索', control: 'text' }],
      saving: false,
    })
    const save = wrapper.findAll('button').find((button) => button.text().includes('保存并生效'))
    await save!.trigger('click')
    const payload = wrapper.emitted('save')?.[0]?.[0] as { applyScope: boolean; forceCreate: boolean }
    expect(payload.applyScope).toBe(false)
    expect(payload.forceCreate).toBe(false)
  })

  it('P0-01 新建视图走独立事件，主保存按钮显式传 forceCreate', async () => {
    const config = defaultWorkbenchConfig()
    const wrapper = mountComponent(CaseViewSettingsDrawer, {
      modelValue: true,
      config,
      views: [],
      activeViewId: 11,
      defaultViewId: null,
      dirty: false,
      canUpdate: true,
      columnCatalog: [descriptor({ key: 'code' })],
      filterCatalog: [{ key: 'keyword', label: '关键词搜索', control: 'text' }],
      identity: { name: '既有视图', description: null, scope: 'PERSONAL' },
      creatingNewView: true,
      saving: false,
    })
    const save = wrapper.findAll('button').find((button) => button.text().includes('保存并生效'))
    await save!.trigger('click')
    const payload = wrapper.emitted('save')?.[0]?.[0] as { forceCreate: boolean }
    expect(payload.forceCreate).toBe(true)

    const newView = wrapper.findAll('button').find((button) => button.text().includes('新建视图'))
    await newView!.trigger('click')
    const next = wrapper.emitted('new-view')?.[0]?.[0] as CaseWorkbenchConfig
    expect(next.layout).toBe('TABLE')
    expect(next.searchFields).toEqual([])
  })

  it('P1-05 抽屉重新打开时从草稿身份字段恢复名称 / 说明', () => {
    const wrapper = mountComponent(CaseViewSettingsDrawer, {
      modelValue: true,
      config: defaultWorkbenchConfig(),
      views: [],
      activeViewId: 11,
      defaultViewId: null,
      dirty: true,
      canUpdate: true,
      columnCatalog: [descriptor({ key: 'code' })],
      filterCatalog: [{ key: 'keyword', label: '关键词搜索', control: 'text' }],
      identity: {
        name: '本周失败排查',
        description: '只看 P0 失败',
        scope: 'PERSONAL',
      },
      saving: false,
    })
    const nameInput = wrapper.find('.case-form-grid input')
    expect((nameInput.element as HTMLInputElement).value).toBe('本周失败排查')
    const inputs = wrapper.findAll('.case-form-grid input')
    expect((inputs.at(-1)!.element as HTMLInputElement).value).toBe('只看 P0 失败')
  })

  it('P1-06 / P2-11 运行态 case_type 与自定义多选筛选发出正确值', async () => {
    const filters = emptyRuntimeFilters()
    const wrapper = mountComponent(CaseRuntimeSearchBar, {
      filters,
      descriptors: [
        {
          key: 'case_type',
          label: '用例类型',
          control: 'select',
          options: [
            { value: '', label: '全部类型' },
            { value: 'SINGLE', label: '单轮' },
          ],
        },
        {
          key: 'custom:audience',
          label: '适用人群',
          control: 'multi',
          options: [
            { value: '企业', label: '企业' },
            { value: '个人', label: '个人' },
          ],
        },
      ],
      presetRules: [],
      activeTag: '',
      hasRuntimeInput: false,
    })
    await wrapper.findAll('select').at(0)!.setValue('SINGLE')
    expect(wrapper.emitted('update-field')?.at(-1)).toEqual([
      'case_type',
      'SINGLE',
    ])

    await wrapper.find('.case-multi-trigger').trigger('click')
    const options = wrapper.findAll('.case-multi-option')
    expect(options).toHaveLength(2)
    await options[0].trigger('click')
    expect(wrapper.emitted('update-field')?.at(-1)).toEqual([
      'custom:audience',
      ['企业'],
    ])

    const updatedFilters = emptyRuntimeFilters()
    updatedFilters.customFilters.audience = ['企业']
    await wrapper.setProps({ filters: updatedFilters })
    await wrapper.findAll('.case-multi-option')[1].trigger('click')
    expect(wrapper.emitted('update-field')?.at(-1)).toEqual([
      'custom:audience',
      ['企业', '个人'],
    ])
  })

  it('R2-P2-01 多选筛选已有值时下拉选项保持选中态', async () => {
    const filters = emptyRuntimeFilters()
    filters.customFilters.audience = ['企业']
    const wrapper = mountComponent(CaseRuntimeSearchBar, {
      filters,
      descriptors: [
        {
          key: 'custom:audience',
          label: '适用人群',
          control: 'multi',
          options: [
            { value: '企业', label: '企业' },
            { value: '个人', label: '个人' },
          ],
        },
      ],
      presetRules: [],
      activeTag: '',
      hasRuntimeInput: true,
    })
    expect(wrapper.find('.case-multi-trigger').text()).toContain('企业')
    await wrapper.find('.case-multi-trigger').trigger('click')
    const options = wrapper.findAll('.case-multi-option')
    expect(options[0].attributes('aria-selected')).toBe('true')
    expect(options[1].attributes('aria-selected')).toBe('false')
  })

  it('R3-P3-02 侧栏 facets 复用 formatFacetValue，执行异常显示中文文案', () => {
    const wrapper = mountComponent(CaseExplorerSidebar, {
      visible: true,
      facetField: 'exec_status',
      facetLabel: '执行状态',
      items: [
        { value: 'ERROR', count: 3 },
        { value: 'NEVER', count: 1 },
      ],
      tags: [],
      activeFacetValue: '',
      activeTag: '',
      total: 4,
      showTags: false,
    })
    const text = wrapper.text()
    expect(text).toContain('执行异常')
    expect(text).toContain('从未执行')
    expect(text).not.toContain('ERROR')
  })

  it('自定义字段作为左侧归类维度时展示 label 而不是存储值', () => {
    const wrapper = mountComponent(CaseExplorerSidebar, {
      visible: true,
      facetField: 'custom:audience',
      facetLabel: '适用人群',
      facetOptions: [
        { value: 'ENT', label: '企业' },
        { value: 'IND', label: '个人' },
      ],
      items: [
        { value: 'ENT', count: 3 },
        { value: 'IND', count: 1 },
      ],
      tags: [],
      activeFacetValue: '',
      activeTag: '',
      total: 4,
      showTags: false,
    })
    const text = wrapper.text()
    expect(text).toContain('企业')
    expect(text).toContain('个人')
    expect(text).not.toContain('ENT')
    expect(text).not.toContain('IND')
  })

  it('自定义字段分组时，分组标题与单元格都展示选项 label', () => {
    const wrapper = mountComponent(CaseDataTable, {
      cases: cases().map((item) => ({ ...item, custom_fields: { bill: 'bill' } })),
      columns: [
        descriptor({
          key: 'custom:bill',
          label: '账单类型',
          supportsGrouping: true,
          options: [{ value: 'bill', label: '账单' }],
        }),
      ],
      density: 'COMFORTABLE',
      groupBy: 'custom:bill',
      selectedIds: [],
    })
    const text = wrapper.text()
    expect(text).toContain('账单')
    expect(text).not.toContain('bill')
  })

  it('R1-A44 视图设置抽屉支持 Esc 关闭、aria-modal 与嵌套弹层 Esc 层级', async () => {
    const wrapper = mountComponent(CaseViewSettingsDrawer, {
      modelValue: true,
      config: defaultWorkbenchConfig(),
      views: [],
      activeViewId: null,
      defaultViewId: null,
      dirty: false,
      canUpdate: true,
      columnCatalog: [descriptor({ key: 'code' })],
      filterCatalog: [{ key: 'keyword', label: '关键词搜索', control: 'text' }],
      saving: false,
    })
    const dialog = wrapper.find('[role="dialog"]')
    expect(dialog.exists()).toBe(true)
    expect(dialog.attributes('aria-modal')).toBe('true')
    expect(dialog.attributes('tabindex')).toBe('-1')

    // 上层 BaseModal / 确认框存在时，Esc 不得关闭抽屉。
    const higher = document.createElement('div')
    higher.setAttribute('role', 'dialog')
    higher.setAttribute('aria-modal', 'true')
    document.body.appendChild(higher)
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('minimize')).toBeUndefined()
    higher.remove()

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('minimize')).toHaveLength(1)
  })
})
