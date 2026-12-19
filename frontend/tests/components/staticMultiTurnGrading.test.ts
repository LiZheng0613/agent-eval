import { beforeAll, describe, expect, it } from 'vitest'
import { nextTick, reactive } from 'vue'
import { mount } from '@vue/test-utils'
import { createPinia } from 'pinia'

import JudgePanel from '../../src/views/components/case-trace/JudgePanel.vue'
import TurnDrawer from '../../src/views/components/case-trace/TurnDrawer.vue'
import { buildTraceModel } from '../../src/views/components/case-trace/model'

const GOOD_DIMS = {
  data_accuracy: 40,
  logic_consistency: 28,
  goal_completion: 18,
  tone_clarity: 8,
}

function makeTurn(index: number, extra: Record<string, unknown> = {}) {
  return {
    id: index,
    turn_index: index,
    query: `第 ${index} 轮问题`,
    input_source: 'STATIC',
    simulator_thought: null,
    simulator_status: null,
    hidden_context_released: null,
    rendered_prompt: null,
    request_payload: null,
    response_raw: null,
    final_answer: `第 ${index} 轮回答`,
    session_id: 'sess-1',
    intent: null,
    generated_sql: null,
    api_params: null,
    raw_db_data: null,
    tool_calls: null,
    evidence: null,
    ttft_ms: null,
    latency_ms: null,
    rule_check: null,
    simulator_prompt_tokens: 0,
    simulator_completion_tokens: 0,
    created_at: '2026-12-19T00:00:00',
    ...extra,
  }
}

function makeJudge(index: number, overrides: Record<string, unknown> = {}) {
  return {
    id: index,
    model_config_id: 1,
    model_name: 'Mock 主裁判(mock-judge)',
    pass_flag: true,
    total_score: 94,
    dimension_scores: GOOD_DIMS,
    error_tags: [],
    reason: '金额与底层取数一致',
    raw_response: {},
    judge_prompt: `PROMPT-${index}`,
    prompt_tokens: 10,
    completion_tokens: 5,
    turn_index: index,
    created_at: '2026-12-19T00:00:00',
    ...overrides,
  }
}

function makeDetail(overrides: Record<string, unknown> = {}) {
  return {
    id: 1,
    case_id: 1,
    case_code: 'STATIC-001',
    case_name: '静态多轮',
    case_version: 1,
    source: 'SANDBOX',
    status: 'PASS',
    attempt_no: 1,
    pass_flag: true,
    total_score: 94,
    turns_used: 2,
    latency_ms: 10,
    ttft_ms: null,
    simulator_tokens: 0,
    judge_tokens: 30,
    grading_mode: 'LEGACY',
    rule_result: null,
    judge_result: {
      threshold: 60,
      pass: true,
      reason: '聚合结论',
      scoring_scope: 'PER_TURN',
      turn_count: 2,
      judge_count: 1,
      agreement: null,
    },
    error_message: null,
    case_snapshot: {
      case_type: 'STATIC_MULTI',
      turns: [
        { index: 1, expected_answer: 'T1 期望' },
        { index: 2, expected_answer: 'T2 期望' },
      ],
    },
    answer_grading: null,
    fact_results: null,
    self_check: null,
    turns: [
      makeTurn(1, {
        judge_score: 94,
        judge_pass: true,
        dimension_scores: GOOD_DIMS,
        judge_reason: 'T1 裁判理由',
      }),
      makeTurn(2, {
        judge_score: 94,
        judge_pass: true,
        dimension_scores: GOOD_DIMS,
        judge_reason: 'T2 裁判理由',
      }),
    ],
    judges: [makeJudge(1), makeJudge(2)],
    ...overrides,
  }
}

beforeAll(() => {
  if (typeof globalThis.ResizeObserver === 'undefined') {
    globalThis.ResizeObserver = class {
      observe(): void {}
      unobserve(): void {}
      disconnect(): void {}
    } as unknown as typeof ResizeObserver
  }
  if (typeof window.matchMedia !== 'function') {
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      value: () => ({
        matches: false,
        media: '',
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => false,
      }),
    })
  }
})

function mountJudgePanel(detail: Record<string, unknown>) {
  const model = buildTraceModel(detail as never)
  return mount(JudgePanel, {
    props: {
      model,
      detail: detail as never,
      score: model.totalScore,
      pageDims: model.dimensions,
    },
  })
}

describe('静态多轮逐轮判分前端组件', () => {
  it('JudgePanel：2 轮 × 1 裁判不误显为 2 位裁判', () => {
    const detail = makeDetail()
    const wrapper = mountJudgePanel(detail)
    const text = wrapper.text()
    expect(text).toContain('评分来源')
    expect(text).toContain('单裁判')
    expect(text).not.toContain('裁判数量')
    expect(text).not.toContain('双裁判一致')
  })

  it('JudgePanel：多裁判 agreement 支持 0/N，并优先按后端 judge_count 去重', () => {
    const detail = makeDetail({
      judge_result: {
        threshold: 60,
        pass: false,
        judge_count: 2,
        agreement: 0,
        scoring_scope: 'PER_TURN',
        turn_count: 2,
      },
      pass_flag: false,
      judges: [
        makeJudge(1, { model_name: 'Judge-A', turn_index: 1 }),
        makeJudge(2, { model_name: 'Judge-B', turn_index: 1 }),
        makeJudge(3, { model_name: 'Judge-A', turn_index: 2 }),
        makeJudge(4, { model_name: 'Judge-B', turn_index: 2 }),
      ],
    })
    const wrapper = mountJudgePanel(detail)
    const text = wrapper.text()
    expect(text).toContain('双裁判一致')
    expect(text).toContain('0/2')
    expect(text).not.toContain('裁判数量')
  })

  it('JudgePanel：无 agreement 时按 distinctJudgeCount 展示裁判数量', () => {
    const detail = makeDetail({
      judge_result: {
        threshold: 60,
        pass: true,
        judge_count: 2,
        scoring_scope: 'PER_TURN',
        turn_count: 2,
      },
      judges: [
        makeJudge(1, { model_name: 'Judge-A', turn_index: 1 }),
        makeJudge(2, { model_name: 'Judge-B', turn_index: 1 }),
        makeJudge(3, { model_name: 'Judge-A', turn_index: 2 }),
        makeJudge(4, { model_name: 'Judge-B', turn_index: 2 }),
      ],
    })
    const wrapper = mountJudgePanel(detail)
    expect(wrapper.text()).toContain('裁判数量')
    expect(wrapper.text()).toContain('2')
  })

  it('JudgePanel：存在未通过轮次且无失败规则门槛时给出明确结论文案', () => {
    const detail = makeDetail({
      pass_flag: false,
      status: 'FAIL',
      judge_result: {
        threshold: 60,
        pass: false,
        scoring_scope: 'PER_TURN',
        turn_count: 2,
        turn_pass_count: 0,
        judge_count: 1,
      },
      turns: [
        makeTurn(1, {
          judge_score: 90,
          judge_pass: false,
          dimension_scores: GOOD_DIMS,
          judge_reason: 'VETO 否决',
        }),
        makeTurn(2, {
          judge_score: 92,
          judge_pass: false,
          dimension_scores: GOOD_DIMS,
          judge_reason: '红线否决',
        }),
      ],
      judges: [
        makeJudge(1, { pass_flag: false, total_score: 90, reason: 'VETO 否决' }),
        makeJudge(2, { pass_flag: false, total_score: 92, reason: '红线否决' }),
      ],
    })
    const wrapper = mountJudgePanel(detail)
    const text = wrapper.text()
    expect(text).toContain('存在未通过轮次，整通结论为「未通过」')
    expect(text).not.toContain('未看到未过的硬门槛')
  })

  it('TurnDrawer：按 turn_index 切换 T1/T2 裁判 Prompt、原始返回、模型与 Token', async () => {
    const detail = makeDetail({
      turns: [
        makeTurn(1, {
          judge_score: 94,
          judge_pass: true,
          dimension_scores: GOOD_DIMS,
          judge_reason: 'T1 裁判理由',
        }),
        makeTurn(2, {
          judge_score: 88,
          judge_pass: true,
          dimension_scores: GOOD_DIMS,
          judge_reason: 'T2 裁判理由',
        }),
      ],
      judges: [
        makeJudge(1, {
          model_name: 'Judge-T1',
          judge_prompt: 'T1-JUDGE-PROMPT-ONLY',
          raw_response: { marker: 'T1-RAW-ONLY' },
          prompt_tokens: 10,
          completion_tokens: 5,
          turn_index: 1,
        }),
        makeJudge(2, {
          model_name: 'Judge-T2',
          judge_prompt: 'T2-JUDGE-PROMPT-ONLY',
          raw_response: { marker: 'T2-RAW-ONLY' },
          prompt_tokens: 20,
          completion_tokens: 7,
          turn_index: 2,
        }),
        makeJudge(3, {
          model_name: 'Session-Judge',
          judge_prompt: 'SESSION-PROMPT-ONLY',
          raw_response: { marker: 'SESSION-RAW-ONLY' },
          turn_index: null,
        }),
      ],
    })
    const model = buildTraceModel(detail as never)
    const openRows = reactive(new Set<string>())
    const wrapper = mount(TurnDrawer, {
      props: {
        open: true,
        turn: model.turns[0] as never,
        turns: model.turns as never,
        model: model as never,
        detail: detail as never,
        section: 'judge',
        evidTab: 'judge',
        focusTag: null,
        openRows,
        onToggleRow: (key: string) => openRows.add(key),
      },
      global: {
        plugins: [createPinia()],
        stubs: { teleport: true },
      },
    })
    expect(wrapper.text()).toContain('Judge-T1')
    expect(wrapper.text()).not.toContain('Judge-T2')
    const rows = wrapper.findAll('.djrow')
    expect(rows.length).toBeGreaterThanOrEqual(2)
    await rows[0].trigger('click')
    await rows[1].trigger('click')
    await nextTick()
    expect(wrapper.html()).toContain('T1-JUDGE-PROMPT-ONLY')
    expect(wrapper.html()).toContain('T1-RAW-ONLY')
    expect(wrapper.html()).not.toContain('T2-JUDGE-PROMPT-ONLY')
    expect(wrapper.html()).not.toContain('SESSION-PROMPT-ONLY')

    await wrapper.setProps({ turn: model.turns[1] as never })
    await nextTick()
    expect(wrapper.text()).toContain('Judge-T2')
    expect(wrapper.text()).not.toContain('Judge-T1')
    expect(wrapper.html()).toContain('T2-JUDGE-PROMPT-ONLY')
    expect(wrapper.html()).toContain('T2-RAW-ONLY')
    expect(wrapper.html()).not.toContain('T1-JUDGE-PROMPT-ONLY')
  })

  it('TurnDrawer：动态多轮无轮次级裁判记录时回落到 turn_index=null 的会话级记录', async () => {
    const detail = makeDetail({
      case_snapshot: {
        case_type: 'DYNAMIC_MULTI',
        turns: [
          { index: 1, expected_answer: 'T1 期望' },
          { index: 2, expected_answer: 'T2 期望' },
        ],
      },
      turns: [makeTurn(1), makeTurn(2)],
      judges: [
        makeJudge(1, {
          model_name: 'Session-Judge',
          judge_prompt: 'SESSION-PROMPT-ONLY',
          raw_response: { marker: 'SESSION-RAW-ONLY' },
          turn_index: null,
        }),
      ],
      judge_result: {
        threshold: 60,
        pass: true,
        judge_count: 1,
        turn_count: 2,
      },
    })
    const model = buildTraceModel(detail as never)
    const openRows = reactive(new Set<string>())
    const wrapper = mount(TurnDrawer, {
      props: {
        open: true,
        turn: model.turns[0] as never,
        turns: model.turns as never,
        model: model as never,
        detail: detail as never,
        section: 'evid',
        evidTab: 'judge',
        focusTag: null,
        openRows,
        onToggleRow: (key: string) => openRows.add(key),
      },
      global: {
        plugins: [createPinia()],
        stubs: { teleport: true },
      },
    })
    expect(wrapper.text()).toContain('Session-Judge')
    const rows = wrapper.findAll('.djrow')
    expect(rows.length).toBeGreaterThanOrEqual(2)
    await rows[0].trigger('click')
    await rows[1].trigger('click')
    await nextTick()
    expect(wrapper.html()).toContain('SESSION-PROMPT-ONLY')
    expect(wrapper.html()).toContain('SESSION-RAW-ONLY')
  })

  it('JudgePanel：会话级规则失败纳入计数、失败门槛卡片与结论文案', () => {
    const detail = makeDetail({
      pass_flag: false,
      status: 'FAIL',
      rule_result: {
        passed: false,
        checks: [
          {
            label: '会话级 · 超套费',
            passed: false,
            type: 'amount',
            expected: '27',
            actual: '0',
            reason: '会话级金额未命中',
          },
          {
            label: '会话级 · 账单总额',
            passed: true,
            type: 'amount',
            expected: '268.5',
            actual: '268.5',
          },
        ],
      },
      judge_result: {
        threshold: 60,
        pass: false,
        scoring_scope: 'PER_TURN',
        turn_count: 2,
        judge_count: 1,
      },
      turns: [
        makeTurn(1, {
          judge_score: 94,
          judge_pass: true,
          dimension_scores: GOOD_DIMS,
          judge_reason: 'T1 通过',
        }),
        makeTurn(2, {
          judge_score: 94,
          judge_pass: true,
          dimension_scores: GOOD_DIMS,
          judge_reason: 'T2 通过',
        }),
      ],
      judges: [makeJudge(1), makeJudge(2)],
    })
    const wrapper = mountJudgePanel(detail)
    const text = wrapper.text()
    expect(text).toContain('规则失败 1 条')
    expect(text).toContain('规则 1/2')
    expect(text).toContain('会话级 · 超套费')
    expect(text).toContain('会话级规则')
    expect(text).toContain('期望 27')
    expect(text).toContain('实际 0')
    expect(text).toContain('会话级规则硬校验未通过')
    expect(text).not.toContain('未看到未过的硬门槛')
  })

  it('TurnDrawer：静态多轮逐轮模式某轮无裁判行时不借用会话级或他轮 Prompt/原始返回', async () => {
    const detail = makeDetail({
      pass_flag: false,
      status: 'FAIL',
      judge_result: {
        threshold: 60,
        pass: false,
        scoring_scope: 'PER_TURN',
        turn_count: 2,
        judge_count: 1,
      },
      turns: [
        makeTurn(1, {
          judge_score: 94,
          judge_pass: true,
          dimension_scores: GOOD_DIMS,
          judge_reason: 'T1 裁判理由',
        }),
        makeTurn(2, {
          judge_score: null,
          judge_pass: null,
          dimension_scores: null,
          judge_reason: null,
        }),
      ],
      judges: [
        makeJudge(1, {
          model_name: 'Judge-T1',
          judge_prompt: 'T1-JUDGE-PROMPT-ONLY',
          raw_response: { marker: 'T1-RAW-ONLY' },
          turn_index: 1,
        }),
        makeJudge(2, {
          model_name: 'Session-Judge',
          judge_prompt: 'SESSION-PROMPT-ONLY',
          raw_response: { marker: 'SESSION-RAW-ONLY' },
          turn_index: null,
        }),
      ],
    })
    const model = buildTraceModel(detail as never)
    const openRows = reactive(new Set<string>())
    const wrapper = mount(TurnDrawer, {
      props: {
        open: true,
        turn: model.turns[1] as never,
        turns: model.turns as never,
        model: model as never,
        detail: detail as never,
        section: 'judge',
        evidTab: 'judge',
        focusTag: null,
        openRows,
        onToggleRow: (key: string) => openRows.add(key),
      },
      global: {
        plugins: [createPinia()],
        stubs: { teleport: true },
      },
    })
    expect(wrapper.text()).toContain('本轮暂无裁判记录')
    expect(wrapper.text()).not.toContain('会话级结论 · 未拆分到本轮')
    expect(wrapper.text()).not.toContain('（会话级，不归属本轮）')
    expect(wrapper.html()).not.toContain('T1-JUDGE-PROMPT-ONLY')
    expect(wrapper.html()).not.toContain('SESSION-PROMPT-ONLY')

    await wrapper.setProps({ section: 'evid', evidTab: 'judge' })
    await nextTick()
    const evidText = wrapper.text()
    expect(evidText).toContain('轮次级 · 逐轮裁决')
    expect(evidText).not.toContain('整通一次裁决')
    expect(evidText).toContain('本轮暂无裁判记录')
    expect(wrapper.html()).not.toContain('T1-JUDGE-PROMPT-ONLY')
    expect(wrapper.html()).not.toContain('SESSION-PROMPT-ONLY')
    expect(wrapper.html()).not.toContain('T1-RAW-ONLY')
    expect(wrapper.html()).not.toContain('SESSION-RAW-ONLY')
  })

  it('JudgePanel：1 轮 STATIC_MULTI 逐轮通过但会话级规则失败时结论为整通未通过', () => {
    const detail = makeDetail({
      pass_flag: false,
      status: 'FAIL',
      turns_used: 1,
      case_snapshot: {
        case_type: 'STATIC_MULTI',
        turns: [{ index: 1, expected_answer: 'T1 期望' }],
      },
      rule_result: {
        passed: false,
        checks: [
          {
            label: '会话级 · 超套费',
            passed: false,
            type: 'amount',
            expected: '27',
            actual: '0',
            reason: '会话级金额未命中',
          },
        ],
      },
      judge_result: {
        threshold: 60,
        pass: false,
        scoring_scope: 'PER_TURN',
        turn_count: 1,
        judge_count: 1,
      },
      turns: [
        makeTurn(1, {
          judge_score: 94,
          judge_pass: true,
          dimension_scores: GOOD_DIMS,
          judge_reason: 'T1 通过',
        }),
      ],
      judges: [makeJudge(1, { turn_index: 1 })],
    })
    const wrapper = mountJudgePanel(detail)
    const text = wrapper.text()
    expect(text).toContain('会话级 · 超套费')
    expect(text).toContain('会话级规则硬校验未通过')
    expect(text).toContain('整通结论为「未通过」')
    expect(text).toContain('规则失败 1 条')
    expect(text).toContain('未通过门槛')
    expect(text).not.toContain('本轮通过')
  })

  it('JudgePanel：仅 1 轮轨迹且执行级否决时即使该轮 verdict=pass 也不写成本轮通过', () => {
    const detail = makeDetail({
      pass_flag: false,
      status: 'FAIL',
      turns_used: 1,
      termination_status: 'MAX_TURNS_EXCEEDED',
      turns: [
        makeTurn(1, {
          judge_score: 94,
          judge_pass: true,
          dimension_scores: GOOD_DIMS,
          judge_reason: 'T1 通过',
        }),
      ],
      judge_result: {
        threshold: 60,
        pass: false,
        scoring_scope: 'PER_TURN',
        turn_count: 1,
        judge_count: 1,
      },
      judges: [makeJudge(1, { turn_index: 1 })],
    })
    const wrapper = mountJudgePanel(detail)
    const text = wrapper.text()
    expect(text).toContain('整通未通过')
    expect(text).toContain('轮次超限')
    expect(text).not.toContain('本轮通过')
  })

  it('TurnDrawer：历史 STATIC_MULTI 会话级执行仍展示会话级裁判 Prompt、原始返回与结论', async () => {
    const detail = makeDetail({
      judge_result: {
        threshold: 60,
        pass: true,
        reason: '历史会话级结论',
        judge_count: 1,
        turn_count: 2,
      },
      turns: [makeTurn(1), makeTurn(2)],
      judges: [
        makeJudge(1, {
          model_name: 'Session-Judge',
          judge_prompt: 'SESSION-PROMPT-ONLY',
          raw_response: { marker: 'SESSION-RAW-ONLY' },
          reason: '历史会话级结论',
          turn_index: null,
        }),
      ],
    })
    const model = buildTraceModel(detail as never)
    expect(model.judges[0].turn_index).toBeNull()
    const openRows = reactive(new Set<string>())
    const wrapper = mount(TurnDrawer, {
      props: {
        open: true,
        turn: model.turns[0] as never,
        turns: model.turns as never,
        model: model as never,
        detail: detail as never,
        section: 'judge',
        evidTab: 'judge',
        focusTag: null,
        openRows,
        onToggleRow: (key: string) => openRows.add(key),
      },
      global: {
        plugins: [createPinia()],
        stubs: { teleport: true },
      },
    })
    expect(wrapper.text()).toContain('Session-Judge')
    expect(wrapper.text()).toContain('会话级结论 · 未拆分到本轮')
    expect(wrapper.text()).toContain('历史会话级结论')
    for (const row of wrapper.findAll('.djrow')) await row.trigger('click')
    await nextTick()
    expect(wrapper.html()).toContain('SESSION-PROMPT-ONLY')
    expect(wrapper.html()).toContain('SESSION-RAW-ONLY')

    await wrapper.setProps({ section: 'evid', evidTab: 'judge' })
    await nextTick()
    for (const row of wrapper.findAll('.djrow')) await row.trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('执行级 · 整通一次裁决')
    expect(wrapper.text()).not.toContain('轮次级 · 逐轮裁决')
    expect(wrapper.html()).toContain('SESSION-PROMPT-ONLY')
    expect(wrapper.html()).toContain('SESSION-RAW-ONLY')
  })
})
