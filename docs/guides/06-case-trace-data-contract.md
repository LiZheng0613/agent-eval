---
doc_id: GUIDE-06
title: 用例执行详情与对话轮次数据契约
status: Accepted
version: 1.2.0
created: 2026-12-03
updated: 2026-12-21
scope: Backend / Frontend / Trace / Multi-Turn Checkpoints & Telemetry Audit
---

# 06 · 用例执行详情与对话轮次 Trace 数据契约

> 目标：将 `CaseTraceInspector.vue` 单笔执行详情页的每个展示项，逐一绑定到真实后端数据来源；明确「人工填写 / 规则计算 / LLM 产出 / 后端落库」四种生产者，以及缺数据时的降级表现。
>
> 结论先行：**原缺口「轮次级判分」已补齐**——静态多轮（`STATIC_MULTI`）现按轮独立裁决，落库 `TurnTrace` 5 个轮次判分裂与 `JudgeResult.turn_index`，前端按轮展示分数、四维、归因与裁判理由。`SINGLE`、`DYNAMIC_MULTI` 维持原有单次裁决与降级逻辑；历史执行新增列为 `NULL`。

---

## 0. 一页结论

| 界面块 | 现在能否用真实数据还原 | 缺口 | 缺口性质 |
| --- | --- | --- | --- |
| 页头（用例 / 执行号 / 时间 / 模型 / 环境 / 任务） | ✅ 可以 | 被测模型名只在请求体里，取不到退裁判模型 | 数据在，字段位置不固定 |
| 页头 KPI（总分 / 轮次 / 规则 / 契约 / 归因） | ✅ 可以 | 契约模式「排序分」用质量分，口径已在界面注明 | 口径问题，不是缺数据 |
| 对话列表 / 气泡 | ✅ 可以 | — | — |
| 对照模式 | ✅ 可以 | 多轮 `turns[].expected_answer` 与逐轮实际/得分已贯通 | — |
| 判分页汇总 / 热力表 | ✅ 可以 | 静态多轮逐轮分、四维、轮次归因、均分汇总均已落库 | 动态多轮仍为会话级口径 |
| 判分页行内详情 | ✅ 可以 | 静态多轮逐轮四维与裁判理由已落库 | — |
| 抽屉「本轮」 | ✅ 可以 | `finish_reason` 未落库；温度等要看被测请求体 | 字段未抽取 |
| 抽屉「判定」 | ✅ 可以 | 静态多轮按 `turn_index` 切换本轮裁判 Prompt/返回/理由 | 动态多轮仍会话级 |
| 抽屉「执行」— 性能 / 参数 | ✅ 可以 | 温度 / top_p / max_tokens 取决于被测请求体 | 上游是否发送 |
| 抽屉「执行」— 调用链 | ⚠️ 依赖环境 | `tool_calls` 依赖响应结构与 extractor；真实用例常为 null | **接口契约** |
| 抽屉「证据」— 请求 | ✅ 可以 | 头已脱敏保存 | — |
| 抽屉「证据」— 响应 | ✅ 可以 | 新执行已落库状态码与脱敏响应头；历史执行按空态降级 | — |
| 抽屉「证据」— 追问 / 反问 | ⚠️ 派生 | 追问由前后 `query` 推导；反问靠 `intent=CLARIFY` | 无独立字段，已注明 |
| 抽屉「证据」— 流程裁决 | ✅ 可以 | 静态多轮按 `turn_index` 过滤本轮 `JudgeResult`；动态多轮为会话级 | 动态多轮按会话级降级 |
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
TurnTrace（每轮）          JudgeResult（执行级或静态多轮逐轮，1~N 个裁判）
 request_payload            turn_index（静态多轮 1..N；会话级/单轮 NULL）
 response_raw               total_score / dimension_scores
 final_answer               error_tags / reason / raw_response
 rule_check（仅 LEGACY）    judge_prompt
 tool_calls / generated_sql
 judge_score / judge_pass
 dimension_scores / error_tags / judge_reason（静态多轮逐轮裁决）
 checkpoint_result（在线检查点 + 阶段二冷盘 telemetry_audit）
                │
                ▼
ExecutionRecord（执行级）
 total_score / pass_flag / grading_mode
 rule_result / judge_result（含可选 aspect_results）
 answer_grading / fact_results
 diagnostics / self_check
 first_error_turn / trajectory_flags（首次失守轮次 / 冷盘异步风险标）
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
3. `TurnTrace` 已新增 5 个轮次级判分列：`judge_score / judge_pass / dimension_scores / error_tags / judge_reason`，仅 `STATIC_MULTI` 静态多轮逐轮裁决写入；`SINGLE`、`DYNAMIC_MULTI` 及历史执行均为 `NULL`。事实级结果 `fact_results` 仍为执行级口径。
4. `JudgeResult` 已新增 `turn_index`：静态多轮逐轮裁决为 `1..N`（每轮 × 每裁判一行），会话级 / 单轮为 `NULL`。
5. 规则校验（`rule_check`）是真正的轮次级门槛，只在 **LEGACY** 模式、且用例配了逐轮 `expected_rules` 或会话级 `session_expected.expected_rules` 时产出；后者以 `会话级 · <label>` 合并。
6. `turn.evidence` 列存在，但 `executor._save_turn()` 从未写入；真实数据恒为 `null`。
7. 响应**状态码**与脱敏**响应头**已由适配器写入 `response_raw`（SSE / JSON 两条路径）；历史执行可能为空。
8. `build_expected_text()` 已读取静态多轮各轮 `turns[].expected_answer` / `expected_rules` / `notes`；逐轮裁决通过 `build_turn_expected_text()` / `build_turn_judge_variables()` 仅注入截至本轮的对话前缀、白盒取数与本轮期望，`session_expected` 在中间轮作背景参考、末轮作必检最终预期。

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
| 判定 pill / 分数 | `TurnVM.verdict / score` | 静态多轮逐轮真实得分与结论；单轮回落执行级总分；动态多轮无轮次分显示 `—` |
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

> **对照的空期望是数据缺失，不是前端 bug。** 需要用例编辑器为每一轮维护 `expected_answer`。

---

## 4. 判分页契约（`JudgePanel.vue`）

| 展示项 | 来源 | 现状 / 降级 |
| --- | --- | --- |
| 规则通过 / 总数 | `rule_check.checks`（逐轮） | ✅ LEGACY；契约模式无 |
| 契约通过 / 总数 | `answer_grading.gates`（执行级） | ✅ 但无法拆轮；逐轮 `contract_passed` 仅 Mock |
| 通过 / 部分命中 / 未通过 / 未判定 | `pass_flag + 硬门槛 + 轮次分` | ✅ 四态已贯通 |
| 总分 | 同页头总分 | 静态多轮逐轮显示本轮分；动态多轮行内显示 `—` |
| 四维 | `turn.dimension_scores`（静态多轮逐轮）/ `judge_result.quality.dimension_scores` / `judge.dimension_scores` | 静态多轮逐轮四维 + 均分；动态多轮注明执行级「不拆轮次」 |
| 错误归因（轮次/会话） | `turn.error_tags`（静态多轮逐轮）/ `judge.error_tags` | 静态多轮归因去重后按轮展示；动态多轮会话级 |
| reason / 行内详情 | `turn.judge_reason`（静态多轮逐轮）/ `judge.reason` | 静态多轮逐轮理由；动态多轮会话级 |
| facts 明细 | `turn.fact_results` / `detail.fact_results` | 真实只有最后一轮执行级 |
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
| 质量分 + 四维 | `turn.judge_score` / `turn.dimension_scores`（静态多轮）/ `judge_result.quality` / `judge.dimension_scores` | 静态多轮逐轮；动态多轮执行级 |
| LLM 综合结论 | `turn.judge_reason`（静态多轮逐轮）；无则显式展示「会话级结论（不归属本轮）」 | 静态多轮逐轮；动态多轮会话级 |
| 错误归因（轮次 / 会话） | `turn.error_tags` / `judges.error_tags` | 同一标签在轮次级与会话级去重 |
| 轮级检查点 & 冷盘轨迹审计 | `turn.checkpoint_result`（`passed / is_gate / detected_behavior / checks[] / violations[] / telemetry_audit`） | 仅当本轮配置检查点或冷盘命中风险标时展示；中文映射应对行为与风险标；冷盘诊断绝不覆写主判分 |
| 二元维度断言（判分页） | `judge_result.aspect_results` + `ExecutionRecord.first_error_turn` | 使用 `JUDGE_CS_MULTI_TURN` 等输出 `aspect_results` 的模板时在 `JudgePanel` 展示，失败项支持定位至出错轮 |
| 裁决返回校验 | 前端校验四维合计 = 综合分 | ✅ |
| 裁判 Prompt / 原始返回 | `JudgeResult.judge_prompt / raw_response`，按 `turn_index` 匹配当前轮 | 静态多轮逐轮切换；动态多轮会话级 |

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
| 流程裁决 | 输入 / 调用 / 返回 / 校验、裁判 Prompt、原始返回 | `judges` | ✅ 静态多轮按 `turn_index` 归属本轮；动态多轮为会话级 |

### 5.5 派生与上下文（`context`）

| 展示项 | 来源 | 现状 |
| --- | --- | --- |
| 追问自检（状态 / 触发原因 / 结论 / prompt / raw） | `detail.self_check` | ✅ `turn_index` 已落库（老数据可为空） |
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
   - `pass`：单轮按后端 `pass_flag=true`；静态多轮 `LEGACY` 优先采纳后端 `turn.judge_pass=true` 且本轮硬门槛全过；契约多轮仅末轮继承执行级 `pass_flag`，中间轮保持 `unknown`；
   - `warn`：达线但硬门槛未全过（部分命中）；静态多轮 `turn.judge_pass=false` 时仅当「达线 + 硬门槛未全过 + 数据准确性 > 0」才显示 `warn`（否则覆盖红线 / VETO 否决）；契约模式下只是展示态，pass 仍以闸门为准；
   - `fail`：未达线、门槛未过，或后端 `turn.judge_pass=false`（含数据准确性 0 分红线与 VETO 否决）；
   - `unknown`：无轮次分且无规则/契约门槛（含契约多轮中间轮、动态多轮会话级口径）→ **不臆造通过**。
3. **分数来源**：轮次分优先 `turn.judge_score`；单轮回退执行级总分；静态多轮不再回退会话总分；动态多轮回退 `—`，绝不拿会话总分伪装轮次分。整通 `total_score` 为静态多轮各轮均值（保留 2 位小数），`judge_result.dimension_scores` 为四维均值。
4. **事实归属**：`fact_results` 永远只有执行级；只挂最后一轮并注明。`factsFromTurn` 只能由轮次级事实字段为真。
5. **期望归属**：单轮才允许会话级 `expected_answer` 回落；多轮只用 `turns[].expected_answer`；逐轮裁判 Prompt 只注入本轮期望，`session_expected` 中间轮参考、末轮必检。
6. **归因归属**：`turn.error_tags` 为轮次级（静态多轮逐轮落库）；`judge.error_tags` 为会话级上下文；同一标签同时出现时优先归轮次级，会话级去重不重复展示。
7. **自检**：`self_check` 不改变 pass / 分数；静态多轮逐轮裁判理由以 `T{turn_index}` 标注失败轮次，单轮与动态多轮沿用原有归属。
8. **阈值**：来自执行记录 / 执行快照；前端按 `judge_result.threshold` → `answer_grading.pass_threshold` → `case_snapshot.pass_threshold` → 常量兜底，不再写死 80。
9. **逐轮裁决与整通聚合（静态多轮）**：
   - 逐轮独立并发调用裁判（受进程级 `_judge_semaphore()` 限流），第 `i` 轮只传截至 `i` 轮的前缀对话与白盒取数；完全兼容内置/自定义 `LLM_JUDGE` 模板、多裁判 `AVG` / `VETO` 与 P1-08 不完整保守策略；
   - `LEGACY`：`ExecutionRecord.pass_flag = 全部已执行轮次通过（裁判通过 + 本轮规则通过 + 无数据准确性 0 分红线 + 无 incomplete_fatal）且会话级 expected_rules 全过 且未触发 fail_fast 且无终止类红线`；任一轮 `incomplete_fatal` 收口为 `ERROR (JUDGE_UNAVAILABLE)`；
   - `fail_fast` 提前中断：已执行轮次照常逐轮落库，跳过 `session_expected.expected_rules`，整通 `pass_flag=false` 并在 `policy_notes` 注明原因；
   - `ANSWER_CONTRACT`：顶层 `grade_answer()` 最终答案四道闸门仍是唯一 `pass_flag` 与 `ExecutionRecord.total_score`（排序分）依据；附带四维质量分升级为逐轮 `advisory_only=True` 评分（`TurnTrace.judge_pass=None`），写入逐轮分与 `judge_result.quality`，失败优雅降级不阻断契约判分；
   - `SINGLE` / `DYNAMIC_MULTI` 保持会话级单次裁决：动态多轮中间轮不判 pass 的既有口径不变，过程信息由会话级裁判消化。

---

## 7. 已知限制与实现现状

已修复 / 已对齐：

- 响应状态码与脱敏响应头：新执行的 SSE / JSON 路径均已落库。
- pass 阈值：前端按执行记录 / 快照四级回落，不再写死 80。
- `self_check.turn_index`：已落库，可归属触发轮。
- 契约总分：只认 `judge_result.quality.total_score`；`answer_grading.total_score` 是评分卡排序分，不作为质量分回落。

仍存在的限制：

| 限制 | 影响 |
| --- | --- |
| `fact_results` 仍只挂最后一轮 | 契约事实是执行级结果，不能拆成逐轮事实 |
| 动态多轮仍为会话级单次裁决 | `TurnTrace` 逐轮判分列仅静态多轮写入；动态多轮中间轮按执行级口径展示 |
| `ANSWER_CONTRACT` 排序分仍是执行级 | 静态多轮逐轮质量分仅参考，不参与契约 `pass_flag` |
| `turn.evidence` 从未写入 | 真实数据恒为 `null` |
| `finish_reason` 未落库 | 抽屉「本轮」不展示该字段 |
| `simulator_*_tokens` 是模拟器 token | 被测 Agent 用量需读 `response_raw.body.data.usage`；未返回时显示「未记录」 |

> 静态多轮逐轮打分（迁移 `t6o7p8q9r0s1`）与只读客服多轮检查点/冷盘轨迹审计（迁移 `u7p8q9r0s1t2`）均已合入主干；前端 `TurnBubble` / `JudgePanel` / `TurnDrawer` 按轮展示分数、四维、归因、在线检查点、二元维度断言与冷盘异步诊断风险标。
