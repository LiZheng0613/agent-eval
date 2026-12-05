import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia } from 'pinia'

import TurnBubble from '../../src/views/components/case-trace/TurnBubble.vue'
import TurnDrawer from '../../src/views/components/case-trace/TurnDrawer.vue'
import EnvironmentAuthPipelineEditor from '../../src/views/components/EnvironmentAuthPipelineEditor.vue'

const telemetryTracks = {
  session_sync: {
    track_key: 'session_sync',
    track_label: '底座会话链 · 实时',
    status: 'READY',
    model_thinking: '实时思考摘要',
    data_queries: [],
    nodes: [],
    trace_url: null,
    raw_payload: { source: 'session' },
  },
  detail_async: {
    track_key: 'detail_async',
    track_label: '底座深度链 · 异步详情',
    status: 'READY',
    model_thinking: '深度思考：先查账再汇总',
    data_queries: [
      {
        seq: 1,
        engine: 'SQL',
        tool_name: 'query_bill',
        statement: 'SELECT amount FROM bill WHERE id = 1',
        params: { id: 1 },
        status: 'SUCCESS',
        latency_ms: 42,
        row_count: 2,
        columns: ['amount'],
        rows: [[100], [200]],
      },
      {
        seq: 2,
        engine: 'SQL',
        tool_name: 'query_bill',
        statement: 'SELECT broken',
        status: 'ERROR',
        latency_ms: 7,
        row_count: 0,
        columns: [],
        rows: [],
        error_message: 'syntax error near FROM',
      },
      {
        seq: 3,
        engine: 'CYPHER',
        tool_name: 'query_graph',
        statement: 'MATCH (n:Bill) RETURN n',
        status: 'SUCCESS',
        latency_ms: 86,
        row_count: 1,
        columns: ['n'],
        rows: [['node-a']],
      },
    ],
    nodes: [
      { node_id: 'n1', kind: 'PLAN', name: 'plan', status: 'OK' },
      {
        node_id: 'n2',
        kind: 'SQL',
        name: 'sql',
        status: 'OK',
        latency_ms: 12,
        hidden: true,
        input_data: { query: 'SELECT 1' },
        output_data: { rows: [[1]] },
      },
    ],
    trace_url: null,
    raw_payload: { source: 'detail' },
  },
}

function makeTurn() {
  return {
    index: 1,
    turn: {
      id: 1,
      turn_index: 1,
      query: '本月账单是多少',
      input_source: 'STATIC',
      simulator_thought: null,
      simulator_status: null,
      hidden_context_released: null,
      rendered_prompt: null,
      request_payload: null,
      response_raw: null,
      final_answer: '本月账单 100 元',
      session_id: 'sess-1',
      intent: 'BILL',
      generated_sql: 'SELECT 1',
      api_params: null,
      raw_db_data: { total: 100 },
      tool_calls: [{}, {}, {}],
      evidence: null,
      ttft_ms: 10,
      latency_ms: 20,
      rule_check: null,
      simulator_prompt_tokens: 0,
      simulator_completion_tokens: 0,
      created_at: '2026-12-05T12:00:00',
      telemetry_tracks: telemetryTracks,
    },
    query: '本月账单是多少',
    answer: '本月账单 100 元',
    intent: 'BILL',
    source: 'STATIC',
    sessionId: 'sess-1',
    at: '2026-12-05T12:00:00',
    ttft: 10,
    latency: 20,
    agentPromptTokens: null,
    agentCompletionTokens: null,
    agentTokens: null,
    simulatorPromptTokens: null,
    simulatorCompletionTokens: null,
    simulatorTokens: null,
    score: 100,
    verdict: 'pass',
    pass: true,
    gateOk: true,
    rules: [],
    facts: [],
    factsFromTurn: false,
    factsScope: 'none',
    contract: null,
    steps: [{}, {}, {}],
    stepsRecorded: true,
    tags: [],
    sessionTags: [],
    dimensions: [],
    judgeReason: '',
    judgeReasonScope: 'none',
    sessionJudgeReason: '',
    judgeModels: [],
    expected: '',
    expectedSource: '',
    expectedScope: 'none',
    sql: 'SELECT 1',
    request: {
      method: 'POST',
      url: '/chat',
      headers: [],
      body: {},
      hasHeaders: false,
      hasPayload: false,
    },
    requestRaw: null,
    responseBody: null,
    responseRaw: null,
    responseFrameList: [],
    responseMode: 'json',
    responseFrames: null,
    responseStatus: 200,
    responseHeaders: [],
    variables: [],
    hiddenContext: [],
    selfCheck: false,
    evidenceRows: 0,
    telemetryTracks,
  }
}

function makeModel(turn: ReturnType<typeof makeTurn>) {
  return {
    turns: [turn],
    singleCase: true,
    session: {
      turns: 1,
      passCount: 1,
      warnCount: 0,
      failCount: 0,
      unknownCount: 0,
      tagCount: 0,
      sessionTagCount: 0,
      avgLatency: 20,
      agentTokens: null,
      simulatorTokens: null,
      lowest: turn,
      sessionIds: ['sess-1'],
      consistentSession: true,
    },
    selfCheck: null,
    selfCheckSkipReason: null,
    selfCheckTurn: null,
    gradingMode: 'LEGACY',
    passLine: 80,
    passLineSource: 'default',
    totalScore: 100,
    dimensions: [],
    executionPassed: true,
    contract: {
      exists: false,
      passed: false,
      gates: [],
      facts: [],
      behavior: null,
      extras: [],
      scorecard: [],
      totalScore: null,
      degraded: false,
    },
    judges: [],
    judgeTags: [],
    sessionVariables: [],
  }
}

describe('ARCH-006 Trace components', () => {
  it('TurnBubble 保留同步步数并渲染外部多轨 SQL/Cypher 摘要', async () => {
    const turn = makeTurn()
    const wrapper = mount(TurnBubble, {
      props: { turn: turn as never, model: 'mock-model' },
    })
    const text = wrapper.text()
    expect(text).toContain('3 步')
    expect(text).toContain('外部链路：')
    expect(text).toContain('底座会话链 · 实时')
    expect(text).toContain('底座深度链 · 异步详情')
    expect(text).toContain('含思考')
    expect(text).toContain('SQL ×2')
    expect(text).toContain('Cypher ×1')

    const button = wrapper.find('.telemetry-line button')
    expect(button.exists()).toBe(true)
    await button.trigger('click')
    const emitted = wrapper.emitted('open')
    expect(emitted).toBeTruthy()
    expect(emitted?.at(-1)?.[0]).toBe('exec')
  })

  it('TurnDrawer 多轨切换渲染思考、SQL/Cypher 卡片、结果表格与错误卡片', async () => {
    const turn = makeTurn()
    const wrapper = mount(TurnDrawer, {
      props: {
        open: true,
        turn: turn as never,
        turns: [turn as never],
        model: makeModel(turn) as never,
        detail: null,
        section: 'exec',
        evidTab: 'chain',
        focusTag: null,
        openRows: new Set<string>(),
      },
      global: {
        plugins: [createPinia()],
        stubs: { teleport: true },
      },
    })
    const switcher = wrapper.findAll('.track-btn')
    expect(switcher).toHaveLength(3)
    expect(switcher[0].text()).toBe('接口响应调用链 (同步)')
    expect(switcher[1].text()).toContain('底座会话链 · 实时')
    expect(switcher[2].text()).toContain('底座深度链 · 异步详情')

    // 默认仍是原同步调用链
    expect(wrapper.text()).toContain('调用链')

    // 切到异步详情轨道
    await switcher[2].trigger('click')
    const text = wrapper.text()
    expect(text).toContain('模型思考过程')
    expect(text).toContain('深度思考：先查账再汇总')
    expect(text).toContain('SQL / Cypher 多次执行与查询结果')
    expect(text).toContain('#1')
    expect(text).toContain('#2')
    expect(text).toContain('#3')
    expect(text).toContain('SQL')
    expect(text).toContain('CYPHER')
    expect(text).toContain('SELECT amount FROM bill')
    expect(text).toContain('100')
    expect(text).toContain('200')
    expect(text).toContain('node-a')
    expect(text).toContain('syntax error near FROM')
    expect(text).toContain('完整底座调用链步骤')
    expect(text).toContain('隐藏调用')

    // 切回同步轨道，外部面板消失
    await wrapper.findAll('.track-btn')[0].trigger('click')
    expect(wrapper.text()).not.toContain('模型思考过程')
    expect(wrapper.text()).toContain('调用链')
  })

  it('P2-10 切换轨道后重置节点展开态（:key 强制重建面板）', async () => {
    const turn = makeTurn()
    const wrapper = mount(TurnDrawer, {
      props: {
        open: true,
        turn: turn as never,
        turns: [turn as never],
        model: makeModel(turn) as never,
        detail: null,
        section: 'exec',
        evidTab: 'chain',
        focusTag: null,
        openRows: new Set<string>(),
      },
      global: {
        plugins: [createPinia()],
        stubs: { teleport: true },
      },
    })
    const switchToDetail = async () => {
      const buttons = wrapper.findAll('.track-btn')
      await buttons[buttons.length - 1].trigger('click')
    }
    await switchToDetail()
    // 展开第 2 个节点
    const heads = wrapper.findAll('.tp-node-head')
    expect(heads.length).toBeGreaterThan(1)
    await heads[1].trigger('click')
    expect(wrapper.findAll('.tp-node-body').length).toBe(1)
    // 切到其它轨道再切回：展开态必须重置
    await wrapper.findAll('.track-btn')[0].trigger('click')
    await switchToDetail()
    expect(wrapper.findAll('.tp-node-body').length).toBe(0)
  })

  it('P2 非数组 rows 与 null 行防御渲染不崩溃', async () => {
    const turn = makeTurn()
    const cloned = structuredClone(telemetryTracks)
    turn.telemetryTracks = cloned
    turn.turn.telemetry_tracks = cloned
    cloned.detail_async.data_queries = [
      {
        seq: 1,
        engine: 'SQL',
        tool_name: 'sql_bad',
        statement: 'SELECT * FROM demo',
        status: 'SUCCESS',
        columns: ['id', 'name'],
        rows: [null, [1, 'ok']] as never,
      },
      {
        seq: 2,
        engine: 'SQL',
        tool_name: 'sql_obj',
        statement: 'SELECT 1',
        status: 'SUCCESS',
        columns: ['a'],
        rows: { unexpected: true } as never,
      },
    ]
    const wrapper = mount(TurnDrawer, {
      props: {
        open: true,
        turn: turn as never,
        turns: [turn as never],
        model: makeModel(turn) as never,
        detail: null,
        section: 'exec',
        evidTab: 'chain',
        focusTag: null,
        openRows: new Set<string>(),
      },
      global: {
        plugins: [createPinia()],
        stubs: { teleport: true },
      },
    })
    const buttons = wrapper.findAll('.track-btn')
    await buttons[buttons.length - 1].trigger('click')
    expect(wrapper.text()).toContain('SELECT * FROM demo')
    expect(wrapper.text()).toContain('ok')
    expect(wrapper.text()).toContain('共 0 行')
  })

  it('P2-10 异常 data_queries / nodes / columns / null 轨道项均不崩溃', async () => {
    const turn = makeTurn()
    const cloned = structuredClone(telemetryTracks) as Record<string, unknown>
    cloned.broken_null = null
    const asyncTrack = cloned.detail_async as Record<string, unknown>
    asyncTrack.data_queries = [
      null,
      {
        seq: 1,
        engine: 'SQL',
        tool_name: 'weird',
        statement: 'SELECT 1',
        status: 'SUCCESS',
        columns: 'not-array',
        rows: null,
      },
    ]
    asyncTrack.nodes = [null]
    turn.telemetryTracks = cloned as never
    turn.turn.telemetry_tracks = cloned as never
    const wrapper = mount(TurnDrawer, {
      props: {
        open: true,
        turn: turn as never,
        turns: [turn as never],
        model: makeModel(turn) as never,
        detail: null,
        section: 'exec',
        evidTab: 'chain',
        focusTag: null,
        openRows: new Set<string>(),
      },
      global: {
        plugins: [createPinia()],
        stubs: { teleport: true },
      },
    })
    const buttons = wrapper.findAll('.track-btn')
    await buttons[buttons.length - 1].trigger('click')
    expect(wrapper.text()).toContain('SELECT 1')
  })

  it('P2-18 EnvironmentAuthPipelineEditor 删除中间步骤后新增不重复且草稿不串位', async () => {
    const steps = ['login', 'create_conv', 'chat'].map((stepId, index) => ({
      step_id: `step_${index + 1}`,
      name: stepId,
      enabled: true,
      skip_if: null,
      method: 'POST' as const,
      base_url: null,
      path: '/',
      headers: {},
      cookies: {},
      forward_cookies_across_hosts: true,
      body: null,
      extract: {},
    }))
    const wrapper = mount(EnvironmentAuthPipelineEditor, {
      props: { modelValue: steps },
    })

    // 第二个步骤的 headers 草稿保持非法 JSON（不提交），验证结构变更后仍绑定原步骤。
    const textareas = wrapper.findAll('textarea')
    await textareas[4].setValue('not-json-draft')

    const deleteButtons = wrapper.findAll('button.mini.danger')
    await deleteButtons[0].trigger('click')
    let emitted = wrapper.emitted('update:modelValue')
    expect(emitted).toBeTruthy()
    let nextSteps = (emitted?.[emitted.length - 1]?.[0] ?? []) as typeof steps
    expect(nextSteps.map((step) => step.name)).toEqual(['create_conv', 'chat'])
    await wrapper.setProps({ modelValue: nextSteps })

    // 草稿仍属于 create_conv（现在位于首行），没有因删除中间步骤串到其他步骤。
    const afterDeleteTextareas = wrapper.findAll('textarea')
    expect((afterDeleteTextareas[0].element as HTMLTextAreaElement).value).toBe(
      'not-json-draft',
    )

    const addButton = wrapper
      .findAll('button')
      .find((button) => button.text().includes('添加步骤'))
    expect(addButton).toBeTruthy()
    await addButton!.trigger('click')
    emitted = wrapper.emitted('update:modelValue')
    nextSteps = (emitted?.[emitted.length - 1]?.[0] ?? []) as typeof steps
    const stepIds = nextSteps.map((step) => step.step_id)
    expect(new Set(stepIds).size).toBe(stepIds.length)
    expect(stepIds).toContain('step_4')
  })
})
