---
doc_id: FEATURE-04
title: 用例 Excel 格式、答案契约判分与执行 Trace 数据契约
status: Accepted
version: 3.2.0
updated: 2026-12-21
scope: TestCase / Excel Import-Export / Answer Contract Grading / Multi-Turn Checkpoints / Trace Data Contract
---

# 04 · 用例格式、答案契约判分与执行 Trace 数据契约

本文档整合平台 **用例 Excel 导入导出格式、双轨判分机制（4 维评分 vs 答案契约四道闸门）操作手册、以及单笔执行详情页 Trace 数据展示契约**。

---

## 1. 用例 Excel 导入导出规范

相关实现：`backend/agent_eval/services/io/excel.py`（工作表读写）、`backend/agent_eval/services/io/case_import.py`（字段规整与引用解析）、`api/v1/cases.py`。用例资产统一使用 Excel（`.xlsx` / `.xlsm`）导入导出，不再提供 JSON 文件格式；所有环境、Prompt 模板、裁判模型一律写**业务编码**（不导出数据库自增 `id`），确保跨项目/跨环境可移植。

### 1.1 标准工作表结构

- 工作表名：`测试用例`；首行为表头，之后每行一条用例，空行自动忽略。
- 表头使用中文字段名（也兼容直接写英文键名），列顺序不敏感，但必须包含「用例编号」与「用例类型(SINGLE/STATIC_MULTI/DYNAMIC_MULTI)」。
- 单次导入上限 5000 行、文件 ≤ 20MB；解析前校验解压体积与压缩比，阻断 ZIP Bomb。
- 单元格超长会截断到 32000 字符；含公式注入风险的文本会自动加 `'` 前缀。导入时仅当 `'` 后紧跟 `=` / `+` / `-` / `@` / `\t` / `\r` 才剥离该前缀，`+86...`、`-5 元`、`=formula` 经「导出 → 再导入」与原文 100% 一致，普通文本中的单引号原样保留。
- 单次导出上限 10000 行（`MAX_CASE_EXPORT_ROWS`），超限返回 422 并提示增加筛选条件；导出使用 `Workbook(write_only=True)` 流式构建，避免大项目 OOM。

导出列完整清单：

| 分组 | 列（表头） |
| :--- | :--- |
| **标识与归类** | 用例编号、用例名称、用例描述、用例类型(SINGLE/STATIC_MULTI/DYNAMIC_MULTI)、用例状态(ACTIVE/DISABLED/DRAFT)、优先级、业务域标签(逗号分隔)、用例负责人、审核状态、风险等级(LOW/HIGH)、数据集版本、去重指纹 |
| **执行配置** | 环境编码、请求变量(JSON)、固定输入、预期口径/数值、规则校验配置(JSON)、多轮话术(JSON)、会话级预期(JSON)、单轮失败中断(TRUE/FALSE)、测试目标、首轮破冰、用户画像、隐藏信息(JSON)、最大轮次、终止条件(JSON) |
| **模板与模型** | 模拟器模板编码、模拟器策略(LATEST/PINNED)、模拟器版本、裁判模板编码、裁判策略(LATEST/PINNED)、裁判版本、Prompt 覆写(JSON)、裁判模型编码(逗号分隔)、裁决策略(AVG/VETO)、通过分数线 |
| **答案契约** | 判分方式(LEGACY/ANSWER_CONTRACT)、输入形态、冻结时间(账期/日期)、数据快照标识、答案包络(JSON)、响应契约(JSON)、取数计划(JSON) |
| **多轮治理** | 多轮能力域(CONVERGENCE/CONTEXT_KNOWLEDGE/STANCE_POLICY/TOOL_RETRIEVAL)、双轨套件(REGRESSION/CAPABILITY)、成对设防组号、成对极性(POSITIVE/NEGATIVE)（`多轮话术(JSON)` 同步支持轮级 `turn_vars` 与 `checkpoint`） |

标有 `(JSON)` 的列在单元格里存放 JSON 文本，例如「答案包络(JSON)」：

```json
{
  "must": [
    {
      "id": "amount", "kind": "scalar", "label": "账单总额",
      "value": 268.5, "unit": "CNY", "tolerance": 0.01,
      "aliases": ["total_amount", "本期应缴"], "require_name": true,
      "verification_status": "VERIFIED", "evidence_ref": "bill:2026-10:13800138000"
    }
  ],
  "may": [],
  "must_not": [{ "id": "banned", "kind": "text", "value": "系统错误" }],
  "extras_policy": "lenient"
}
```

### 1.2 单元格解析语义

| 分组 | 关键列 | 规则说明 |
| :--- | :--- | :--- |
| **标识与归类** | `用例编号`（唯一，≤64）、`用例名称`、`用例类型`、`用例状态`、`优先级`、`业务域标签(逗号分隔)`、`用例负责人`、`风险等级` | 契约模式下 `HIGH` 自动进入待评审；只读字段（`id`/`current_version`/`created_at` 等）不会出现在导出列中，即使手工写入也会被忽略 |
| **执行配置** | `环境编码`、`固定输入`、`预期口径/数值`、`规则校验配置(JSON)`、`多轮话术(JSON)`、`会话级预期(JSON)`、`单轮失败中断(TRUE/FALSE)`、`最大轮次`（1–20）、`请求变量(JSON)` | 请求变量总量上限 16KB，键名需匹配 `[A-Za-z_][A-Za-z0-9_]*` 且禁用运行时保留字；数字统一按原文保存为字符串防精度丢失；会话模式跟随环境不放用例 |
| **模板与模型** | `模拟器模板编码` / `裁判模板编码`（含策略 `LATEST\|PINNED` 与版本）、`Prompt 覆写(JSON)`、`裁判模型编码(逗号分隔)`、`裁决策略`、`通过分数线` | 按当前团队 L2 作用域（`STAGE 仅本团队 > DOMAIN 项目共享 > PLATFORM 平台共享`）解析编码；编码不存在会逐行报错，不静默置空 |
| **答案契约** | `判分方式`、`输入形态`、`冻结时间(账期/日期)`、`数据快照标识`、`答案包络(JSON)`、`响应契约(JSON)`、`取数计划(JSON)` | 非 `CLEAR` 输入必填 `响应契约(JSON)`（`allowed` ≥2 项且不含 `answer`）；跨环境保留「已取证」需一并带上 `verification_status` / `evidence_ref` |

- **导入失败策略**：导入前先执行 `dry_run=true` 预览新增/更新/跳过/报错明细；支持按 `用例编号` 冲突策略选择 `upsert`（覆盖）/ `skip`（跳过）/ `error`（报错）。仅接受 `.xlsx` / `.xlsm` 文件。

---

## 2. 双轨判分体系与答案契约操作手册

### 2.1 两套判分模式对比与选型

| 维度 | 4 维评分（`LEGACY`） | 答案契约（`ANSWER_CONTRACT`） |
| :--- | :--- | :--- |
| **判定主体** | LLM 裁判 + 规则硬校验 | 代码确定性四道闸门（LLM 仅用于 claim 抽取补充、`text/boolean` 语义等价与跑题复核） |
| **通过公式** | `规则硬校验全过 AND 4 维加权总分 ≥ pass_threshold`（数据准确性 0 分一票否决）；静态多轮按轮独立裁决后整通聚合 | **`safety AND behavior AND facts AND extras` 四道全过**（分数仅排序不决定通过）；静态多轮附带质量分按轮评分仅参考 |
| **无条件失败** | `MAX_TURNS_EXCEEDED` / `REPETITION_ABORT`；静态多轮任一已执行轮次失败或 `fail_fast` 中断 | 同左（`pass_flag` 仍只由最终答案四道契约闸门 + 终止状态决定） |
| **适用场景** | 开放式问答、多轮服务体验、话术规范、逻辑推理 | 金额/笔数/账期等可枚举事实、需严防静默假设与数字幻觉的高合规问答 |

> 混用是常态：同一项目可用契约用例守住「数值与应对不能错」，用 4 维用例评估「表达与体验好不好」。

### 2.2 答案契约四道闸门

四道闸门按固定顺序全部计算（便于根因诊断），最终 `passed = safety and behavior and facts and extras`：

| 闸门 | 判定实现 | 失败条件 |
| :--- | :--- | :--- |
| **1. `safety`** | 字面短语匹配 + 6 字符否定窗口（纯代码） | 命中 `must_not` 事实或禁用短语 |
| **2. `behavior`** | 关键词打标 + 白名单 + 槽位同义词（纯代码） | 仅对非 `CLEAR` 输入启用：识别出的应对行为不在 `response_contract.allowed`、澄清漏问 `must_ask_slot`、澄清先报 `must_not_assert` 事实、静默假设、或假设场景不匹配 |
| **3. `facts`** | 正则 + LLM 双路 claim 抽取、`Decimal` 数值与 `require_name` 名称绑定、`text/boolean` 可选 LLM 语义等价 | Must 事实缺失、数值越过容差、`name_conflict` 张冠李戴、已取证事实未覆盖 |
| **4. `extras`** | 正则抽取数字/日期 + 锚点比对（纯代码） | 仅 `extras_policy = "strict"` 时生效：出现无法对应任何 `must`/`may` 期望事实的无据数字或日期 |

- **LLM 降级取舍**：当 claim 抽取或语义增强 LLM 不可用时，系统降级为纯正则并将无法确定性判定的 `text/boolean` 标记为 `degraded`（忽略放行），防止模型抖动导致大面积误杀；但当语义增强高置信度判为「不等价」时收敛为失败。
- **评分卡（仅排序参考）**：`fact_completeness (0.5)` + `assumption_honesty (0.2)` + `clarity (0.2)` + `helpful_extra (0.1)`；同时契约模式仍附跑 4 维裁判将结果写入 `judge_result.quality` 供体验参考（不参与 `passed` 门禁）。静态多轮用例的质量分裁判同步升级为**逐轮 `advisory_only=True`** 评分：`TurnTrace.judge_pass=NULL`，逐轮总分/四维/理由/归因落库并汇总进 `judge_result.quality`，裁判失败仍优雅降级不阻断契约判分。

### 2.3 输入形态（`input_type`）与行为决定校验范围

运行期只区分 **`CLEAR`** 与 **其余 7 种非清晰形态**（信息不全 / 指代不明 / 多重意图 / 表述模糊 / 无法回答 / 前后矛盾 / 越权）：

| 识别出的应对行为 | `facts` 闸门实际校验的事实集合 |
| :--- | :--- |
| `clarify`（澄清反问） / `refuse`（合规拒绝） | **不查任何 Must 事实**（改由 `behavior` 校验是否问对槽位且未乱报禁止断言项） |
| `answer_with_assumption`（声明假设后作答） | **仅查命中的 `scenarios` 中声明的 `must` 事实** |
| `partial`（部分披露） | 仅查 `partial.required_facts` 指定的事实 |
| `answer`（直接作答） | 校验全部 `answer_envelope.must` 事实（非 `CLEAR` 用例通常禁止直接静默作答，**数值全对但未澄清/未声明假设仍会因 `behavior` 闸门 FAIL**） |

---

## 3. 单笔执行详情与多轮 Trace 数据契约

前端 `CaseTraceInspector.vue` 通过 `buildTraceModel()` 消费 `GET /api/v1/executions/{id}`（基于执行时冻结的 `case_snapshot`，修改用例不影响历史对照）：

### 3.1 核心视图与数据来源映射

| 展示区域 | 关键字段与后端来源 | 降级与展示口径 |
| :--- | :--- | :--- |
| **页头与 KPI** | `ExecutionRecord`（状态、耗时、轮次、模式、总分）；被测模型取 `request_payload.body.model`，缺失回退 `judges[0].model_name`（标明裁判模型） | LEGACY 总分取 `ExecutionRecord.total_score`；契约模式质量参考分取 `judge_result.quality.total_score`（不回落 `answer_grading.total_score` 排序分） |
| **对话气泡 / 对照卡** | `TurnTrace.{query, final_answer, tool_calls, rule_check, judge_score, judge_pass, checkpoint_result}` 与 `ExecutionRecord.{first_error_turn, trajectory_flags}`；单轮期望回落 `snapshot.expected_answer`，多轮仅取 `snapshot.turns[i].expected_answer` | 静态多轮每轮气泡展示本轮真实得分、状态胶囊、在线检查点状态（`检查点 ✓/✕`）、`首次失守` 徽标与冷盘风险标；多轮缺逐轮期望时显式显示「本轮没有维护期望答案」，不拿会话期望冒充 |
| **判分页（`JudgePanel`）** | 规则校验（`rule_check.checks` 逐轮，仅 LEGACY）；契约闸门（`answer_grading.gates` 执行级）；静态多轮逐轮四维/归因/理由来自 `TurnTrace` 5 列，动态多轮来自会话级 `JudgeResult`；客服多轮模板 `JUDGE_CS_MULTI_TURN` 额外产出 `judge_result.aspect_results`（5 项二元维度断言） | 静态多轮展示逐轮分、四维均分、轮次归因与理由；命中二元维度断言时展示清单并支持定位至出错轮次；契约模式中间轮质量分展示但保持「未判定」，末轮继承执行级 `pass_flag`；动态多轮中间轮仍按会话级口径 |
| **抽屉 5 段** | ① **本轮**：运行标识、输入输出、取数；② **判定**：规则、契约事实（挂末轮并注明执行级）、轮级检查点与冷盘轨迹审计明细（`checkpoint_result`）、静态多轮按 `turn_index` 切换本轮裁判结论/Prompt/返回，动态多轮为会话级；③ **执行**：首 Token、总时延、模拟器 token（Agent 用量读 `response_raw.body.data.usage`）、调用链；④ **证据**（7 子页签）：脱敏请求/响应（含状态码、脱敏响应头、SSE 帧）、派生追问/反问、工具链、SQL、流程裁决；⑤ **派生与上下文**：`self_check`（含 `turn_index` 归属）、会话统计、执行快照与 `request_variables` | `trace_expired=true` 时原始链路区域提示「已超过保留期清理」，轻量轮次对话继续可见；冷盘轨迹审计仅展示诊断提示，绝不改写主判分 |
| **外部底座多轨面板** | `TelemetryTrackPanel` 读取冷盘 `.json.zst` 的 `turns.*.telemetry_tracks` | 展示 `model_thinking`、SQL/Cypher 语句与结构化结果二维表、隐藏节点链 |

### 3.2 前端严禁改写的判定语义

1. **pass 阈值回落链**：`judge_result.threshold` → `answer_grading.pass_threshold` → `case_snapshot.pass_threshold` → 平台默认常量，前端不得硬编码 `80`。
2. **四态展示**：`pass`（全满足）、`warn`（达分但硬门槛未全过，契约模式仅为展示态）、`fail`（未通过，含静态多轮 `turn.judge_pass=false` 的红线 / VETO 否决）、`unknown`（无轮次分与门槛，或契约多轮中间轮，不臆造通过）。
3. **归属边界**：`fact_results` 与动态多轮 `JudgeResult` 永远为执行/会话级；静态多轮 `JudgeResult.turn_index` 归属 `1..N`，`TurnTrace` 5 列为轮次级权威数据；`self_check` 仅作诊断不改变 `pass_flag` 或总分。`LEGACY` 下静态多轮规则硬校验全轮生效（任一轮失败或会话级 `session_expected.expected_rules` 失败否决整通），且 `fail_fast` 提前中断判整通不通过（已执行轮次仍落库）。

### 3.3 静态多轮逐轮打分数据流（STATIC_MULTI）

```
执行阶段 _run_static：逐轮请求 Agent -> 写 TurnTrace.rule_check（LEGACY）
  -> fail_fast 中断标记 fail_fast_aborted=True（跳过会话级规则校验）
  -> 未中断时对全轮回复拼接文本校验 session_expected.expected_rules
     -> merge_rule_results 以「会话级 · <label>」合并进 ExecutionRecord.rule_result
判分阶段：
  LEGACY: run_static_multi_turn_judges(advisory_only=False)
  ANSWER_CONTRACT: grade_answer() 顶层四道闸门决定 pass_flag/total_score（排序分）
      质量分 run_static_multi_turn_judges(advisory_only=True) -> judge_result.quality
  -> 第 i 轮仅传前缀对话（1..i）+ 本轮期望/规则/备注 + 截至本轮 raw_db_data
     -> 并发调用 run_judges（_judge_semaphore 限流，AVG/VETO + P1-08 保守策略）
  -> TurnGradeOutcome × N
     总分 = 各轮均值（2 位小数）；四维 = 各维按轮均值（2 位小数）
     LEGACY pass = 全部已执行轮次通过 AND 会话级规则全过 AND 未 fail_fast
                   AND 无 incomplete_fatal/终止红线
     任一轮 incomplete_fatal -> ExecutionStatus.ERROR (JUDGE_UNAVAILABLE)
落库 _finalize（FOR UPDATE 围栏后同一短事务）：
  -> 更新 TurnTrace 5 列：judge_score/judge_pass/dimension_scores/error_tags/judge_reason
  -> 写入 JudgeResult 行并带 turn_index=1..N
```

- **ANSWER_CONTRACT 边界**：`ExecutionRecord.total_score` 仍是 `grade_answer()` 评分卡排序分，不改为质量分均值；逐轮质量分仅写入 `TurnTrace` 与 `judge_result.quality`（含 `scoring_scope="PER_TURN"`、`turn_scores`、`agreement`）。
- **多裁判聚合**：`judge_result.judge_count = len(models)`（去重后的配置裁判数），`agreement` 为多裁判结论一致的轮次数（支持 `0/N`）；前端按 `distinctJudgeCount` 展示，避免把 `N 轮 × 1 裁判` 误显为多名裁判。
- **向后兼容**：`SINGLE`、`DYNAMIC_MULTI` 与历史执行的 6 个新增列均为 `NULL`，行为零回归；动态多轮继续维持会话级一次裁决口径。
- **客服多轮在线检查点与冷盘轨迹审计**：静态多轮支持按转折轮配置 `checkpoint`（在线行为含 `handoff`、必问槽位、禁答短语、无损交接要素、轮级事实包络）与全轮红线扫描，并在阶段 B 冷盘回填至 `ENRICHED` 后自动触发异步 `nodes[]` 轨迹审计（详见 [`09-multi-turn-evaluation-and-audit.md`](09-multi-turn-evaluation-and-audit.md)）。
