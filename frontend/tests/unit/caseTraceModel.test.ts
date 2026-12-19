import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { test } from 'node:test'

// Node strip-types 不会为无扩展名的相对导入补 .ts；测试侧注册解析钩子。
registerHooks({
  resolve(specifier, context, nextResolve) {
    try {
      return nextResolve(specifier, context)
    } catch (error) {
      if (specifier.startsWith('.') && !specifier.endsWith('.ts')) {
        return nextResolve(`${specifier}.ts`, context)
      }
      throw error
    }
  },
})

const { buildTraceModel } = await import('../../src/views/components/case-trace/model.ts')

const DIMS_GOOD = {
  data_accuracy: 40,
  logic_consistency: 28,
  goal_completion: 18,
  tone_clarity: 8,
}

const DIMS_REDLINE = {
  data_accuracy: 0,
  logic_consistency: 10,
  goal_completion: 10,
  tone_clarity: 5,
}

function makeTurn(index, extra = {}) {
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

function makeDetail(overrides = {}) {
  return {
    id: 1,
    case_id: 1,
    case_version: 1,
    source: 'SANDBOX',
    status: 'PASS',
    attempt_no: 1,
    pass_flag: true,
    total_score: 90,
    turns_used: 2,
    latency_ms: 10,
    ttft_ms: null,
    simulator_tokens: 0,
    judge_tokens: 0,
    grading_mode: 'LEGACY',
    rule_result: null,
    judge_result: { threshold: 60, reason: '会话级结论' },
    error_message: null,
    case_snapshot: {
      case_type: 'STATIC_MULTI',
      turns: [
        { index: 1, query: '第 1 轮问题', expected_answer: 'T1 期望' },
        { index: 2, query: '第 2 轮问题', expected_answer: 'T2 期望' },
      ],
    },
    answer_grading: null,
    fact_results: null,
    self_check: null,
    turns: [],
    judges: [],
    ...overrides,
  }
}

test('LEGACY 静态多轮优先采纳 turn.judge_pass：红线/VETO 高分也判未通过', () => {
  const detail = makeDetail({
    pass_flag: false,
    total_score: 60,
    turns: [
      makeTurn(1, {
        judge_score: 95,
        judge_pass: false,
        dimension_scores: DIMS_REDLINE,
        error_tags: ['数值错误/数据幻觉'],
        judge_reason: 'T1 数据红线',
      }),
      makeTurn(2, {
        judge_score: 92,
        judge_pass: true,
        dimension_scores: DIMS_GOOD,
        error_tags: [],
        judge_reason: 'T2 通过',
      }),
    ],
    judges: [
      {
        id: 1,
        model_config_id: 1,
        model_name: 'J1',
        pass_flag: false,
        total_score: 95,
        dimension_scores: DIMS_REDLINE,
        error_tags: ['数值错误/数据幻觉', '未主动反问'],
        reason: 'redline',
        raw_response: {},
        judge_prompt: 'p1',
        prompt_tokens: 1,
        completion_tokens: 1,
        turn_index: 1,
        created_at: '2026-12-19T00:00:00',
      },
      {
        id: 2,
        model_config_id: 1,
        model_name: 'J1',
        pass_flag: true,
        total_score: 92,
        dimension_scores: DIMS_GOOD,
        error_tags: ['数值错误/数据幻觉', '未主动反问'],
        reason: 'ok',
        raw_response: {},
        judge_prompt: 'p2',
        prompt_tokens: 1,
        completion_tokens: 1,
        turn_index: 2,
        created_at: '2026-12-19T00:00:00',
      },
    ],
  })
  const model = buildTraceModel(detail)
  const [t1, t2] = model.turns
  assert.equal(t1.verdict, 'fail')
  assert.equal(t2.verdict, 'pass')
  assert.equal(t1.score, 95)
  assert.equal(t2.score, 92)
  assert.equal(t1.dimensions.length, 4)
  assert.equal(t1.judgeReason, 'T1 数据红线')
  assert.equal(t1.judgeReasonScope, 'turn')
  assert.deepEqual(t1.tags, ['数值错误/数据幻觉'])
  // 同一标签已归属轮次级时，会话级去重不再重复展示
  assert.deepEqual(t1.sessionTags, ['未主动反问'])
  assert.ok(!t1.sessionTags.includes('数值错误/数据幻觉'))
})

test('LEGACY 多轮 judge_pass=false：达线且仅硬门槛失败显示 warn，分数不足显示 fail', () => {
  const gateFailTurn = makeTurn(1, {
    judge_score: 90,
    judge_pass: false,
    dimension_scores: DIMS_GOOD,
    rule_check: {
      passed: false,
      checks: [{ label: '账单总额', passed: false, type: 'amount' }],
    },
  })
  const lowScoreTurn = makeTurn(2, {
    judge_score: 50,
    judge_pass: false,
    dimension_scores: DIMS_REDLINE,
  })
  const model = buildTraceModel(
    makeDetail({ pass_flag: false, turns: [gateFailTurn, lowScoreTurn] }),
  )
  assert.equal(model.turns[0].verdict, 'warn')
  assert.equal(model.turns[1].verdict, 'fail')
})

test('ANSWER_CONTRACT 静态多轮：质量分不直接定通过，末轮继承执行级结论', () => {
  const turns = [
    makeTurn(1, {
      judge_score: 88,
      judge_pass: null,
      dimension_scores: DIMS_GOOD,
      judge_reason: 'T1 质量',
    }),
    makeTurn(2, {
      judge_score: 94,
      judge_pass: null,
      dimension_scores: DIMS_GOOD,
      judge_reason: 'T2 质量',
    }),
  ]
  const base = makeDetail({
    grading_mode: 'ANSWER_CONTRACT',
    pass_flag: false,
    total_score: 55,
    turns,
    judge_result: {
      mode: 'ANSWER_CONTRACT',
      passed: false,
      quality: { total_score: 91, dimension_scores: DIMS_GOOD, judge_count: 1 },
    },
    answer_grading: {
      passed: false,
      pass_threshold: 60,
      gates: { safety: true, behavior: false, facts: true, extras: true },
      total_score: 55,
    },
  })
  const failed = buildTraceModel(base)
  assert.equal(failed.turns[0].verdict, 'unknown')
  assert.equal(failed.turns[1].verdict, 'warn')
  assert.equal(failed.turns[0].score, 88)
  assert.equal(failed.turns[1].score, 94)
  assert.equal(failed.turns[0].dimensions.length, 4)
  assert.equal(failed.turns[0].judgeReason, 'T1 质量')
  assert.equal(failed.totalScore, 91)

  const passed = buildTraceModel({ ...base, pass_flag: true })
  assert.equal(passed.turns[0].verdict, 'unknown')
  assert.equal(passed.turns[1].verdict, 'pass')

  const lowQuality = buildTraceModel({
    ...base,
    pass_flag: false,
    answer_grading: { ...base.answer_grading, pass_threshold: 95 },
  })
  assert.equal(lowQuality.turns[1].verdict, 'fail')
})

test('SINGLE 回归：无轮次分时回落执行级总分与 pass_flag', () => {
  const detail = makeDetail({
    case_snapshot: { case_type: 'SINGLE', query: '单轮问题', expected_answer: '单轮期望' },
    pass_flag: true,
    total_score: 88,
    turns: [makeTurn(1, { judge_score: undefined, judge_pass: undefined })],
  })
  const model = buildTraceModel(detail)
  assert.equal(model.singleCase, true)
  assert.equal(model.turns[0].score, 88)
  assert.equal(model.turns[0].verdict, 'pass')
  assert.equal(model.turns[0].expectedScope, 'session')
})

test('LEGACY 多轮无 judge_pass 的历史数据保持旧口径（结构化回退）', () => {
  const detail = makeDetail({
    pass_flag: false,
    turns: [
      makeTurn(1, {
        judge_score: 90,
        dimension_scores: DIMS_GOOD,
      }),
      makeTurn(2, {
        judge_score: 40,
        dimension_scores: DIMS_REDLINE,
      }),
    ],
  })
  const model = buildTraceModel(detail)
  assert.equal(model.turns[0].verdict, 'pass')
  assert.equal(model.turns[1].verdict, 'fail')
})

test('静态多轮会话级 expected_rules 检查提取到 model.sessionRules，单轮不重复计入', () => {
  const detail = makeDetail({
    pass_flag: false,
    rule_result: {
      passed: false,
      checks: [
        {
          label: '会话级 · 超套费',
          passed: false,
          type: 'amount',
          expected: '27',
          actual: '0',
          reason: '未命中会话级金额',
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
    turns: [
      makeTurn(1, { judge_score: 94, judge_pass: true, dimension_scores: DIMS_GOOD }),
      makeTurn(2, { judge_score: 94, judge_pass: true, dimension_scores: DIMS_GOOD }),
    ],
  })
  const model = buildTraceModel(detail)
  assert.equal(model.sessionRules.length, 2)
  assert.equal(model.sessionRules[0].name, '会话级 · 超套费')
  assert.equal(model.sessionRules[0].pass, false)
  assert.equal(model.sessionRules[0].expected, '27')
  assert.equal(model.sessionRules[0].actual, '0')
  assert.equal(model.sessionRules[1].pass, true)
  // 逐轮 rules 只来自 turn.rule_check，不重复塞入会话级检查
  assert.equal(model.turns[0].rules.length, 0)
  assert.equal(model.turns[1].rules.length, 0)

  const single = buildTraceModel({
    ...detail,
    case_snapshot: { case_type: 'SINGLE', query: '单轮', expected_answer: '单轮期望' },
    turns: [makeTurn(1, { judge_score: 94, judge_pass: true, dimension_scores: DIMS_GOOD })],
  })
  assert.equal(single.sessionRules.length, 0)
})

test('ANSWER_CONTRACT 多轮中间轮存在规则检查但无轮次级契约时恒为 unknown', () => {
  const detail = makeDetail({
    grading_mode: 'ANSWER_CONTRACT',
    pass_flag: true,
    turns: [
      makeTurn(1, {
        judge_score: 90,
        judge_pass: null,
        dimension_scores: DIMS_GOOD,
        rule_check: {
          passed: true,
          checks: [{ label: '中间轮规则', passed: true, type: 'amount' }],
        },
      }),
      makeTurn(2, {
        judge_score: 92,
        judge_pass: null,
        dimension_scores: DIMS_GOOD,
        rule_check: {
          passed: true,
          checks: [{ label: '末轮规则', passed: true, type: 'amount' }],
        },
      }),
    ],
    judge_result: {
      mode: 'ANSWER_CONTRACT',
      passed: true,
      quality: { total_score: 91, dimension_scores: DIMS_GOOD, judge_count: 1 },
    },
    answer_grading: {
      passed: true,
      pass_threshold: 60,
      gates: { safety: true, behavior: true, facts: true, extras: true },
      total_score: 100,
    },
  })
  const model = buildTraceModel(detail)
  assert.equal(model.turns[0].verdict, 'unknown')
  assert.equal(model.turns[1].verdict, 'pass')
})

test('ANSWER_CONTRACT 多轮中间轮带 contract_passed/contract_total 仍恒为 unknown', () => {
  const detail = makeDetail({
    grading_mode: 'ANSWER_CONTRACT',
    pass_flag: true,
    turns: [
      makeTurn(1, {
        judge_score: 90,
        judge_pass: null,
        dimension_scores: DIMS_GOOD,
        contract_passed: 3,
        contract_total: 3,
        rule_check: {
          passed: true,
          checks: [{ label: '中间轮规则', passed: true, type: 'amount' }],
        },
      }),
      makeTurn(2, {
        judge_score: 92,
        judge_pass: null,
        dimension_scores: DIMS_GOOD,
        contract_passed: 4,
        contract_total: 4,
      }),
    ],
    judge_result: {
      mode: 'ANSWER_CONTRACT',
      passed: true,
      quality: { total_score: 91, dimension_scores: DIMS_GOOD, judge_count: 1 },
    },
    answer_grading: {
      passed: true,
      pass_threshold: 60,
      gates: { safety: true, behavior: true, facts: true, extras: true },
      total_score: 100,
    },
  })
  const model = buildTraceModel(detail)
  assert.deepEqual(model.turns[0].contract, { passed: 3, total: 3 })
  assert.equal(model.turns[0].verdict, 'unknown')
  assert.equal(model.turns[1].verdict, 'pass')
})
