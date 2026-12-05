---
doc_id: REF-004
title: 用例执行详情与对话轮次数据契约
status: Accepted
version: 1.0.0
created: 2026-12-03
updated: 2026-12-05
scope: Backend / Frontend / Trace
---

# REF-004：用例执行详情与对话轮次数据契约

> 目标：将 `CaseTraceInspector.vue` 单笔执行详情页的每个展示项，逐一绑定到真实后端数据来源；明确「人工填写 / 规则计算 / LLM 产出 / 后端落库」四种生产者，以及缺数据时的降级表现。
>
> 结论先行：**界面框架已经完整，真实数据的缺口集中在「轮次级判分」与「原始报文元信息」两块**。不补这两块，多轮页面只能诚实显示「未判定 / 执行级口径」，无法出现原型里的逐轮分数、逐轮事实和响应头。

---

## 0. 一页结论

| 界面块 | 现在能否用真实数据还原 | 缺口 | 缺口性质 |
| --- | --- | --- | --- |
| 页头（用例 / 执行号 / 时间 / 模型 / 环境 / 任务） | ✅ 可以 | 被测模型名只在请求体里，取不到退裁判模型 | 数据在，字段位置不固定 |
| 页头 KPI（总分 / 轮次 / 规则 / 契约 / 归因） | ✅ 可以 | 契约模式「排序分」用质量分，口径已在界面注明 | 口径问题，不是缺数据 |
| 对话列表 / 气泡 | ✅ 可以 | — | — |
| 对照模式 | ⚠️ 部分 | 多轮缺 `turns[].expected_answer`；逐轮事实缺 | **人工数据 + 后端** |
| 判分页汇总 / 热力表 | ⚠️ 部分 | 多轮无轮次分、四维、轮次归因 | **后端** |
| 判分页行内详情 | ⚠️ 部分 | 同上；reason 只有会话级 | **后端** |
| 抽屉「本轮」 | ✅ 可以 | `finish_reason` 未落库；温度等要看被测请求体 | 字段未抽取 |
| 抽屉「判定」 | ⚠️ 部分 | 契约事实只挂最后一轮；reason 会话级 | **后端** |
| 抽屉「执行」— 性能 / 参数 | ✅ 可以 | 温度 / top_p / max_tokens 取决于被测请求体 | 上游是否发送 |
| 抽屉「执行」— 调用链 | ⚠️ 依赖环境 | `tool_calls` 依赖响应结构与 extractor；真实用例常为 null | **接口契约** |
| 抽屉「证据」— 请求 | ✅ 可以 | 头已脱敏保存 | — |
| 抽屉「证据」— 响应 | ✅ 可以 | 新执行已落库状态码与脱敏响应头；历史执行按空态降级 | — |
| 抽屉「证据」— 追问 / 反问 | ⚠️ 派生 | 追问由前后 `query` 推导；反问靠 `intent=CLARIFY` | 无独立字段，已注明 |
| 抽屉「证据」— 流程裁决 | ⚠️ 部分 | 有 prompt / raw / 会话级 reason；无逐轮 reason | **后端** |
| 抽屉「派生与上下文」— 追问自检 | ✅ 可以 | `self_check.turn_index` 已落库，可归属触发轮 | — |
| pass 阈值文案 | ✅ 一致 | 前端按 `judge_result.threshold` → `answer_grading.pass_threshold` → `case_snapshot.pass_threshold` → 常量兜底 | — |

---

## 1. 数据链路总览

```
用例编辑器 / AI 草稿
  ├─ case_snapshot.expected_answer           人工 / CASE_AUTHOR prompt
  ├─ case_snapshot.turns[].expected_answer   人工 / CASE_AUTHOR prompt（当前「可选」）
  ├─ case_snapshot.expected_rules            人工 / CASE_AUTHOR prompt
  ├─ case_snapshot.must/may/must_not         FactAtom（人工确认）
  └─ case_snapshot.pass_threshold            人工（可为空 → 后端默认 60）
                │
                ▼  执行时冻结
        ExecutionRecord.case_snapshot
                │
   ┌────────────┴─────────────┐
   ▼                          ▼
TurnTrace（每轮）          JudgeResult（执行级，1~N 个裁判）
 request_payload            total_score / dimension_scores
 response_raw               error_tags / reason / raw_response
 final_answer               judge_prompt
 rule_check（仅 LEGACY）
 tool_calls / generated_sql
                │
                ▼
ExecutionRecord（执行级）
 total_score / pass_flag / grading_mode
 rule_result / judge_result
 answer_grading / fact_results
 diagnostics / self_check
                │
                ▼  build_execution_detail()
        ExecutionDetail（API）
                │
                ▼  buildTraceModel()
         TurnVM × N（前端唯一数据源）
                │
    ┌───────────┼────────────┬─────────────┐
    ▼           ▼            ▼             ▼
 对话/对照    判分页      抽屉 5 段     页头 KPI
```

**关键事实**

1. 执行详情使用**执行时冻结的 `case_snapshot`**，之后改用例不会改变历史执行的对照结果。
2. 契约判分 `grade_answer()` 只判「最后一轮最终答案」，因此事实级结果（`fact_results`）天然只有执行级口径。
3. `TurnTrace` 表**没有** `judge_score / dimension_scores / error_tags / judge_reason / fact_results` 列；前端这些字段目前只有 Mock 提供。
4. `JudgeResult` 的 `reason / error_tags / dimension_scores` 是**会话级**，没有 `turn_index`。
5. 规则校验（`rule_check`）是真正的轮次级门槛，但只在 **LEGACY** 模式、且用例配了 `expected_rules` 时才产出。
6. `turn.evidence` 列存在，但 `executor._save_turn()` 从未写入；真实数据恒为 `null`。
7. 响应**状态码**与脱敏**响应头**已由适配器写入 `response_raw`（SSE / JSON 两条路径）；历史执行可能为空。
8. `build_expected_text()` 只拼 `snapshot.expected_answer` / `session_expected`，**不读取 `turns[].expected_answer`**。即使人工补齐逐轮期望，裁判也看不到。

---

## 2. 页头契约

| 展示项 | 前端字段 | 后端来源 | 生产者 | 现状 / 降级 |
| --- | --- | --- | --- | --- |
| 用例名 | `detail.case_name` | `test_case.name`（执行列表 join） | 人工 | 显示实时用例名，不是快照名 |
| 用例编码 | `detail.case_code` | `test_case.code` | 人工 / 生成 | 空则不显示链接 |
| 状态 pill | `detail.status` + `pass_flag` | `ExecutionRecord` | 执行器 | — |
| 草稿试跑标记 | `detail.source` | `ExecutionRecord.source` | 执行器 | 非 `DEBUG` 不显示 |
| 执行号 | `detail.id` | `ExecutionRecord.id` | 自增 | — |
| 时间 | `started_at` / `finished_at` | 同上 | 执行器 | 缺结束时间为 `—` |
| 总耗时 | `latency_ms` | 同上 | 执行器 | — |
| 模型 | `headerAgentModel` ← `request_payload.body.model/model_name/modelName`；回退 `judges[0].model_name` | 被测请求体 / `JudgeResult` | 上游接口 | 回退时明确标「裁判模型」 |
| 会话 | `turns[0].session_id` | `TurnTrace.session_id` | 上游响应 / 适配器生成 | 缺为 `—` |
| 环境 | `environment_name` | `Environment.name` | 人工 | 缺为 `—` |
| 所属任务 | `task_name` | `batch_task.name` | 人工 | 草稿试跑可为空 |
| 记录类型 | `source` | `ExecutionRecord.source` | 执行器 | — |
| 总分 KPI | `totalScoreOf()` | LEGACY：`ExecutionRecord.total_score`；契约：`judge_result.quality.total_score`（不回落 `answer_grading.total_score`，后者是评分卡排序分） | 裁判 / 契约判分 | 契约模式标签为「质量分参考 / 排序分」 |
| 轮次 KPI | `turns.length` | `TurnTrace` | — | — |
| 规则 KPI | `rule_result.checks` | `ExecutionRecord.rule_result`（LEGACY） | `evaluate_rules()` | 契约模式为空 → 不展示 |
| 契约 KPI | `answer_grading.passed / gates` | `ExecutionRecord.answer_grading` | `grade_answer()` | 非契约模式为空 |
| 归因 KPI | `judges[].error_tags` | `JudgeResult.error_tags` | 裁判 LLM | 去重后展示，归属会话级 |

---

## 3. 对话 / 对照契约

### 3.1 对话气泡

| 展示项 | 来源 | 现状 |
| --- | --- | --- |
| 用户提问 | `turn.query` | ✅ |
| Agent 回复 | `turn.final_answer` | ✅ |
| 本轮工具 chips | `turn.tool_calls[].name/tool` | ⚠️ 依赖被测响应 |
| 判定 pill / 分数 | `TurnVM.verdict / score` | 多轮 `score` 为 `—` |
| 判定 / 详情入口 | 事件 | ✅ |
| 自检块（仅命中轮） | `detail.self_check` | 单轮可定位；多轮只按执行级 |

### 3.2 对照卡

| 展示项 | 前端计算 | 数据来源 | 缺失时 |
| --- | --- | --- | --- |
| 左列「实际回复」 | `turn.answer` | `TurnTrace.final_answer` | 显示空态 |
| 右列「期望回复」 | `expectedOf()` | `snapshot.turns[i].expected_answer`；单轮回落 `snapshot.expected_answer` | 多轮不回落，显示「本轮没有维护期望答案」 |
| 期望来源标签 | `expectedSource` | 同上 | `—` |
| fact 期望 / 实际 | `mapFacts()` | `detail.fact_results` 或 `answer_grading.facts` | 挂最后一轮，注明执行级 |
| rule 期望 / 实际 | `rulesOf()` | `turn.rule_check.checks`；单轮回落 `detail.rule_result.checks` | 无规则即空 |
| 数值差异 | `valueGaps()` | 前端数值解析，仅同组「期望/实际」都可比时 | 不臆造差异 |
| 结论 / 说明 | `verdict / judgeReason` | 硬门槛 + 裁判 | 多轮无轮次 reason 时不冒充本轮 |
| 缺期望统计 | `summary.noExpect` | 前端统计 | — |

> **对照的空期望是数据缺失，不是前端 bug。** 需要用例编辑器为每一轮维护 `expected_answer`（见 §7.1）。

---

## 4. 判分页契约（`JudgePanel.vue`）

| 展示项 | 来源 | 现状 / 降级 |
| --- | --- | --- |
| 规则通过 / 总数 | `rule_check.checks`（逐轮） | ✅ LEGACY；契约模式无 |
| 契约通过 / 总数 | `answer_grading.gates`（执行级） | ✅ 但无法拆轮；逐轮 `contract_passed` 仅 Mock |
| 通过 / 部分命中 / 未通过 / 未判定 | `pass_flag + 硬门槛 + 轮次分` | ✅ 四态已贯通 |
| 总分 | 同页头总分 | 多轮行内显示 `—` |
| 四维 | `judge_result.quality.dimension_scores` / `judge.dimension_scores` | 执行级，界面注明「不拆轮次」 |
| 错误归因（轮次/会话） | `turn.error_tags`（Mock） / `judge.error_tags` | 真实只有会话级 |
| reason / 行内详情 | `turn.judge_reason`（Mock） / `judge.reason` | 真实只有会话级 |
| facts 明细 | `turn.fact_results`（Mock） / `detail.fact_results` | 真实只有最后一轮 |
| 「定位到对话」 | 前端事件 | ✅ |
| 「复制结论」 | 前端拼接 | ✅ |

---

## 5. 抽屉 5 段契约

### 5.1 本轮（`turn`）

| 展示项 | 来源 | 现状 |
| --- | --- | --- |
| 本轮结果四格（规则 / 契约 / 分数 / 归因） | `TurnVM` 派生 | ✅，缺则 `—` |
| 运行标识（会话 / 用例 / 执行 / 轮次 / 请求 ID / trace / 模型 / 温度 / 来源 / 时间） | `TurnTrace`、`request_payload`、`judge` | 请求 ID 取 `x-request-id` 头；温度取请求体；缺为「未记录」 |
| 输入（问题 / 上文 / 变量） | `turn.query`、上一轮 `query`、`snapshot.request_variables` | ✅ |
| 输出（finish_reason / 意图 / 数据块 / 图标 / SQL） | `response_raw`、`turn.intent`、`raw_db_data` | `finish_reason` 未落库 |
| 回复正文 | `final_answer` | ✅ |
| 本轮取数 | `raw_db_data` | ⚠️ 上游是否返回 |
| 期望答案 | `snapshot.turns[i].expected_answer` | ⚠️ 常缺 |

### 5.2 判定（`judge`）

| 展示项 | 来源 | 现状 |
| --- | --- | --- |
| 规则校验 | `turn.rule_check.checks` | ✅ LEGACY |
| 契约事实 | `fact_results` / `answer_grading.facts` | 执行级，挂最后一轮 |
| 质量分 + 四维 | `judge_result.quality` / `judge.dimension_scores` | 执行级 |
| LLM 综合结论 | `turn.judge_reason`（轮次）；无则显式展示「会话级结论（不归属本轮）」 | ⚠️ 真实只有会话级 |
| 错误归因（轮次 / 会话） | `turn.error_tags`（Mock）/ `judges.error_tags` | 真实只有会话级 |
| 裁决返回校验 | 前端校验四维合计 = 综合分 | ✅ |
| 裁判 Prompt / 原始返回 | `JudgeResult.judge_prompt / raw_response` | ✅ |

### 5.3 执行（`exec`）

| 展示项 | 来源 | 现状 |
| --- | --- | --- |
| 首 Token / 总时延 / 步数 / 最慢一步 | `ttft_ms`、`latency_ms`、`tool_calls` | 步数依赖调用链 |
| tokens | `simulator_*_tokens`（模拟器用户话术 token，不是被测 Agent）；Agent 用量读 `response_raw.body.data.usage` | ✅ |
| 模型与参数 | `request_payload.body`（model / temperature / max_tokens / stream / response_format） | 缺则「执行记录未保存」 |
| 环境 / 判分模式 / 会话 | `environment_name`、`grading_mode`、`session_id` | ✅ |
| 调用链（阶段分布 / 筛选 / 折叠） | `turn.tool_calls` | ⚠️ 需被测接口输出 |
| 定位（trace / 轮次 / 最慢工具 / 用例） | 同上 | ✅ |

### 5.4 证据（`evid`，7 子页签）

| 子页签 | 展示项 | 来源 | 现状 |
| --- | --- | --- | --- |
| 请求 | 输入原文、请求头、请求体、URL / method | `request_payload.{headers,body,url,method}` | ✅ 头已脱敏 |
| 响应 | 状态码、响应头、响应体、流式帧数 | `response_raw.{mode,body,frames,frame_count,status_code,headers}`、`responseHeaders` | ✅ 新执行已落库并展示；历史执行按空态降级 |
| 追问 | 上一轮 / 本轮 / 输入来源、自检 | 相邻 `query`、`input_source`、`self_check` | ✅ 派生，已注明 |
| 反问 | 是否反问、反问内容、用户回复 | `intent === 'CLARIFY'`、`final_answer`、`error_tags` | 无独立字段，已注明 |
| Agent 调用链 | 步骤、工具、耗时、args/result | `tool_calls` | ⚠️ 依赖接口 |
| SQL | 生成 SQL | `generated_sql` → `response_body.data.generated_sql` | ✅ 两处兜底 |
| 流程裁决 | 输入 / 调用 / 返回 / 校验、裁判 Prompt、原始返回 | `judges` | ✅ 会话级 |

### 5.5 派生与上下文（`context`）

| 展示项 | 来源 | 现状 |
| --- | --- | --- |
| 追问自检（状态 / 触发原因 / 结论 / prompt / raw） | `detail.self_check` | ⚠️ 无 `turn_index` |
| 会话级判定上下文（综合分 / 通过轮 / 最低轮 / 归因数 / 会话一致性） | 前端聚合 | ✅ |
| 执行快照（版本 / 尝试 / 环境 / 起止 / 模型 / 阈值） | `ExecutionDetail` | ✅，阈值口径待修 |
| 请求变量 | `case_snapshot.request_variables` | ✅ |

---

## 6. 判定语义（前端不得自行改写）

1. **pass 公式**：
   - LEGACY / RUBRIC：`硬门槛全过 且 综合分 ≥ 阈值`。
   - ANSWER_CONTRACT：只由 `answer_grading.gates` 四项全过决定（`answer_grader.py:130 passed = all(gates)`），`MAX_TURNS_EXCEEDED` / `REPETITION_ABORT` 由 `executor.py:591-595` 强制 false；质量分 `judge_result.quality` 仅作参考，不参与 pass，也不是「契约分」。
   - 前端界面文案必须按模式分支，不能对契约执行写「pass = 闸门 + 分数 ≥ 阈值」。
2. **四态**：
   - `pass`：后端 `pass_flag=true`（单轮）或门槛 + 分数都满足；
   - `warn`：达线但硬门槛未全过（部分命中）；契约模式下只是展示态，pass 仍以闸门为准；
   - `fail`：未达线或门槛未过；
   - `unknown`：多轮下既无轮次分、也无规则/契约门槛 → **不臆造通过**。
3. **分数来源**：轮次分优先 `turn.judge_score`；单轮回退执行级总分；多轮回退 `—`，绝不拿会话总分伪装轮次分。
4. **事实归属**：`fact_results` 永远只有执行级；只挂最后一轮并注明。`factsFromTurn` 只能由轮次级事实字段为真。
5. **期望归属**：单轮才允许会话级 `expected_answer` 回落；多轮只用 `turns[].expected_answer`。
6. **归因归属**：`turn.error_tags` 才算轮次级；`judge.error_tags` 是会话级，只作上下文。
7. **自检**：`self_check` 不改变 pass / 分数；单轮可归属唯一一轮，多轮只有后端提供 `turn_index` 才能归属。
8. **阈值**：来自执行记录 / 执行快照；前端按 `judge_result.threshold` → `answer_grading.pass_threshold` → `case_snapshot.pass_threshold` → 常量兜底，不再写死 80。
9. **过程偏向与最终判定（已确认口径）**：采用 4 维评分 LLM 裁决（LEGACY）时，**通过与否只认整通的最终目标结果**；对话过程中的轮次偏差（表达、中间数字、完整性等）允许存在，由裁判在整体维度上消化，不构成逐轮否决。
   - 代码依据：裁判一次看完整会话（`build_judge_variables` 拼整通 chat_history），产出**会话级** `pass / total_score`；`MAX_TURNS_EXCEEDED / REPETITION_ABORT` 直接否决。
   - 界面含义：多轮下中间轮显示「未判定」**不是缺陷，是业务正确**——过程轮本就不判 pass；轮次级只展示过程信息（规则、异常、性能），判定只认执行级。
   - 边界（保持现状）：该容忍只作用于 **LLM 评分维度**；规则硬门槛仍是全轮生效——`merge_rule_results` 汇总所有轮的 checks，任一轮失败则整通不通过（`rule_evaluator.py:332`）。若业务希望「中间轮规则失误不否决整通」，需另行确认，目前不改。

---

## 7. Prompt 改动评估

### 7.1 用例生成 Prompt：逐轮 `expected_answer`

**现状**

- `CASE_AUTHOR_DEFAULT_CONTENT`（`backend/billing_qa/db/seed.py:104`）的 Output JSON 里 `turns[].expected_answer` 没有出现；
- `services/author/service.py:540/566` 的追加强调「每轮 query 必填，expected_answer/notes **可选**」；
- `schemas/case_ai.py:49` 允许为 `null`；
- 归一化 `service.py:1224` 保留但允许为空；
- `schemas/case.py:297` 的 `TurnItem.expected_answer` 可选。

**改 Prompt 能解决什么**

- 让 AI 草稿在生成多轮用例时主动补「每轮预期答案」，提高覆盖率；
- 让用例编辑器在草稿回填时把该字段亮出来，提示人工确认。

**改 Prompt 不能解决什么**

- `build_expected_text()`（`services/engine/judge.py:61`）根本不把 `turns[].expected_answer` 喂给裁判，裁判仍无法按轮判分；
- LLM 可能编造期望值。不能用「必填」硬卡 Schema，否则生成失败率会上升。

**建议改法（Prompt + 校验，不改 Schema 必填）**

1. `CASE_AUTHOR_DEFAULT_CONTENT` 的 Hard Rules 增加：
   > 多轮用例必须为每一轮给出 `expected_answer`，写「该轮可核对的结论口径」（金额 + 口径 + 是否应澄清），不得只写「回答正确」；没有权威依据时留空并写入 `missing`。
2. Output JSON 的 `turns` 示例补 `expected_answer`。
3. `service.py` 的追加强调把「可选」改为「建议必填」，并在生成结果里对缺 `expected_answer` 的多轮草稿追加 `warnings`。
4. 编辑器（`TestCaseDrawer.vue`）对多轮缺期望显示黄色提示，不阻断保存。

> 这一项是**数据生产**改进，不能替代后端把字段送进裁判。

### 7.2 裁判 Prompt：轮次级输出

**现状**

- `JUDGE_DEFAULT_CONTENT`（`seed.py:41`）要求输出 `pass / total_score / dimension_scores / error_tags / reason`，全部是会话级；
- `coerce_judgement()` 只解析 `JUDGE_SCORE_KEYS` 这几个固定键；
- 裁判一次调用看完整 `chat_history`，天然具备按轮评价的能力，只是没有结构化输出。

**可选方案（仅评估）**

| 方案 | 改动 | 成本 | 风险 |
| --- | --- | --- | --- |
| A. Prompt 让裁判多输出 `turn_scores[] / turn_error_tags[]` | 改 `JUDGE_DEFAULT_CONTENT` + `coerce_judgement()` + 落库 | 1 次裁判调用 | 输出稳定性下降；需要 Schema 容错 |
| B. 每轮单独跑裁判 | 执行器 N 次调用 | N 倍 token / 延迟 | 轮次间口径可能不一致 |
| C. 不用 LLM，后端做逐轮确定性诊断 | `rule_check` 已存在；契约事实按轮跑 `grade_answer` 诊断 | 代码 + 每轮 claim 抽取 | 多轮语义边界要定义清楚 |

**评估结论（当前不做）**

- 逐轮评分 / 归因需要新增 `turn_grade` 或等价列，当前已确认不做；多轮继续显示「未判定 / 执行级口径」。
- 事实级 expected/actual 必须由 `envelope.grade_envelope()` 代码判定，**不要让裁判编 expected/actual**。
- 如未来只对失败轮做按需诊断，可复用 `CLAIM_EXTRACT` + `grade_envelope()`，但需单独设计开关与成本。

### 7.3 按轮事实抽取

`CLAIM_EXTRACT` prompt 已存在（`services/grading/prompts.py`）。要按轮产出 `turn.fact_results`，需要：

1. 对每一轮的 `final_answer` 调一次 `extract_claims()`；
2. 用同一个 `case_snapshot.must/may/must_not` 调 `grade_envelope()`；
3. 把结果写入轮次级字段（当前未实现，见 §8 已知限制）。

成本：每轮 1 次 claim 抽取 LLM 调用（可缓存、可降级为规则抽取）。语义风险：中间轮可能本来就不该给出最终事实，需在界面注明「轮次诊断，不代表整通通过」。

### 7.4 不建议改的

- **不要把生成的 SQL 写进回复正文**：SQL 只做证据。
- **不要为了「有数据」让裁判编 `expected`**：事实判定必须可复核。
- **不要为了凑轮次分改 `pass_flag` 语义**：整通 pass 仍由最终答案 / 契约决定，轮次分只做诊断。
- **不要强制 `expected_answer` Schema 必填**：会推高 AI 草稿失败率，改为「提示 + missing」。

---

## 8. 已知限制与实现现状

已修复 / 已对齐：

- 响应状态码与脱敏响应头：新执行的 SSE / JSON 路径均已落库。
- pass 阈值：前端按执行记录 / 快照四级回落，不再写死 80。
- `self_check.turn_index`：已落库，可归属触发轮。
- 契约总分：只认 `judge_result.quality.total_score`；`answer_grading.total_score` 是评分卡排序分，不作为质量分回落。

仍存在的限制：

| 限制 | 影响 |
| --- | --- |
| `TurnTrace` 无 `turn_grade` / `judge_score` / `dimension_scores` / `error_tags` / `fact_results` 列 | 多轮没有逐轮分数、四维与逐轮归因；界面显示 `—` 或执行级口径，不伪造 |
| 契约事实只挂最后一轮 | `fact_results` 是执行级结果，不能拆成逐轮事实 |
| `build_expected_text()` 不读取 `turns[].expected_answer` | 裁判看不到逐轮期望；对照右列仍可能为空 |
| `turn.evidence` 从未写入 | 真实数据恒为 `null` |
| `finish_reason` 未落库 | 抽屉「本轮」不展示该字段 |
| `simulator_*_tokens` 是模拟器 token | 被测 Agent 用量需读 `response_raw.body.data.usage`；未返回时显示「未记录」 |

> 逐轮判分方案已确认不做（不新增 `turn_trace.turn_grade`）；如后续需要失败归因增强，再评估「只判失败轮」的按需方案。
