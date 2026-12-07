import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const mocks = vi.hoisted(() => ({
  detail: {
    id: 501,
    kind: 'CASE_PROMOTION',
    category: 'CASE',
    status: 'PENDING',
    domain_id: 1,
    project_id: 1,
    project_name: 'ask-bill-dev',
    target_project_id: 2,
    target_project_name: 'ask-bill-qa',
    resource_type: 'test_case',
    resource_id: 11,
    result_resource_id: 22,
    requested_by_id: 1,
    requested_by_name: 'alice',
    request_note: '请合入黄金集',
    approved_by_id: null,
    approved_by_name: null,
    review_comment: null,
    reviewed_at: null,
    created_at: '2026-12-07T10:00:00',
    updated_at: '2026-12-07T10:00:00',
    actions: ['approve', 'reject', 'request_changes'],
    detail_json: {
      direction: 'DEV_TO_QA',
      action_type: 'UPDATE',
      lineage_key: 'lineage-abc',
      review_invalidated: true,
    },
    gate_report: {
      passed: true,
      summary: '5/5 门禁全部通过',
      direction: 'DEV_TO_QA',
      gates: [
        { index: 1, key: 'contract', name: '契约完整性', passed: true, issues: [] },
        { index: 2, key: 'recent_execution', name: '最新执行通过', passed: true, issues: [] },
        { index: 3, key: 'dataset_lint', name: '数据集规范检查', passed: true, issues: [] },
        { index: 4, key: 'lineage_dedupe', name: '血缘/编号冲突', passed: true, issues: [] },
        { index: 5, key: 'cross_asset', name: '跨阶段引用依赖', passed: true, issues: [] },
      ],
    },
    diff: [{ path: 'query', label: '用户提问', old: '旧提问', new: '新提问' }],
    semantic_diff: null,
    has_diff: true,
    target_case_tier: 'QA_GOLDEN',
    target_snapshot_redacted: false,
    can_preserve_golden: true,
    source_snapshot: { code: 'CASE-001', query: '新提问' },
  } as Record<string, unknown>,
  approve: vi.fn(async () => ({})),
  evidenceTrace: vi.fn(async () => ({
    trace_uid: 'trace-501',
    status: 'PASS',
    total_score: 92,
    project_code: 'ask-bill-dev',
    note: null,
    error_message: null,
    turns: [{ turn: 1, query: '你好', final_answer: '账单 100 元' }],
  })),
}))

vi.mock('../../src/api', () => ({
  api: {
    approvals: {
      detail: vi.fn(async () => mocks.detail),
      approve: mocks.approve,
      reject: vi.fn(async () => ({})),
      requestChanges: vi.fn(async () => ({})),
      withdraw: vi.fn(async () => ({})),
      resubmit: vi.fn(async () => ({})),
      evidenceTrace: mocks.evidenceTrace,
    },
  },
}))

vi.mock('../../src/api/onboarding', () => ({
  onboardingApi: {
    roles: vi.fn(async () => []),
  },
}))

import ApprovalDetailDrawer from '../../src/views/components/ApprovalDetailDrawer.vue'

describe('ApprovalDetailDrawer CASE 流转闭环视图', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('渲染 5 道门禁、字段级 Diff、评审失效提示并在 QA_GOLDEN 时展示 preserve_golden 勾选', async () => {
    const wrapper = mount(ApprovalDetailDrawer, {
      props: { approvalId: 501, open: true },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('门禁体检结果（5 道）')
    expect(wrapper.text()).toContain('本次流转包含业务语义或契约内容变更')
    expect(wrapper.text()).toContain('目标字段级 Diff（1 处差异）')
    expect(wrapper.text()).toContain('旧提问')
    expect(wrapper.text()).toContain('新提问')

    const checkbox = wrapper.find('input[type="checkbox"]')
    expect(checkbox.exists()).toBe(true)
    await checkbox.setValue(true)

    const approveBtn = wrapper.findAll('button').find((b) => b.text() === '通过')
    expect(approveBtn).toBeTruthy()
    await approveBtn!.trigger('click')
    await approveBtn!.trigger('click')
    await flushPromises()

    expect(mocks.approve).toHaveBeenCalledWith(
      501,
      expect.objectContaining({ preserve_golden: true }),
    )
  })

  it('当目标非 QA_GOLDEN 或启用黄金集盲测脱敏时隐藏 preserve_golden 与字段明文 Diff', async () => {
    mocks.detail = {
      ...mocks.detail,
      target_case_tier: 'QA_BASELINE',
      target_snapshot_redacted: true,
      diff: null,
      can_preserve_golden: false,
    }
    const wrapper = mount(ApprovalDetailDrawer, {
      props: { approvalId: 501, open: true },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('已启用黄金集盲测保护')
    expect(wrapper.text()).not.toContain('目标字段级 Diff')
    expect(wrapper.find('input[type="checkbox"]').exists()).toBe(false)
  })
})
