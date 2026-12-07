---
doc_id: FEATURE-04
title: 用例格式、答案契约判分与执行 Trace 数据契约
status: Accepted
version: 2.0.0
updated: 2026-12-07
scope: TestCase / JSON Import-Export / Answer Contract Grading / Trace Data Contract
---

# 04 · 用例格式、答案契约判分与执行 Trace 数据契约

本文档整合平台 **用例 JSON 导入导出格式规范（v1）、双轨判分机制（4 维评分 vs 答案契约四道闸门）操作手册、以及单笔执行详情页 Trace 数据展示契约**。

---

## 1. 用例 JSON 导入导出规范（`schema_version = 1`）

相关实现：`backend/agent_eval/services/io/case_json.py`、`api/v1/cases.py`。所有环境、Prompt 模板、裁判模型一律导出**业务编码**（不导出数据库自增 `id`），确保跨项目/跨环境可移植与 Git 可比。

### 1.1 标准文件信封

```json
{
  "schema": "agent-eval/cases",
  "schema_version": 1,
  "exported_at": "2026-12-07T10:00:00",
  "exported_by": "admin",
  "case_count": 1,
  "filters": { "case_type": null, "ids": [12] },
  "items": [
    {
      "code": "DEMO-CONTRACT-001",
      "name": "账单总额（契约）",
      "case_type": "SINGLE",
      "status": "ACTIVE",
      "priority": "P0",
      "tags": ["答案契约", "账单"],
      "environment_code": "QA-MOCK-JSON",
      "query": "帮我查一下 13800138000 最近一期账单总额是多少？",
      "request_variables": { "userid": "13800138000", "custid": "C0001" },
      "grading_mode": "ANSWER_CONTRACT",
      "input_type": "CLEAR",
      "as_of": "2026-10",
      "snapshot_id": "SNAP-2026-10",
      "answer_envelope": {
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
      },
      "plan_spec": { "required_capabilities": ["bill_current"], "max_tool_calls": 3 },
      "risk_level": "LOW",
      "owner": "qa-team",
      "review_status": "NOT_REQUIRED",
      "dataset_version": "v1"
    }
  ]
}
```

### 1.2 核心字段与导入语义

| 分组 | 关键字段 | 规则说明 |
| :--- | :--- | :--- |
| **标识与归类** | `code`（唯一，≤64）、`name`、`case_type`（`SINGLE`\|`STATIC_MULTI`\|`DYNAMIC_MULTI`）、`status`（`ACTIVE`\|`DISABLED`\|`DRAFT`）、`priority`、`tags`、`owner`、`risk_level`（`LOW`\|`HIGH`） | 契约模式下 `HIGH` 自动进入待评审；只读字段（`id`/`current_version`/`created_at` 等）导入时忽略 |
| **执行配置** | `environment_code`、`query`、`expected_answer`、`expected_rules`、`turns`、`session_expected`、`fail_fast`、`user_goal`、`initial_query`、`persona_description`、`hidden_context`、`max_turns`（1–20）、`terminate_conditions`、`request_variables` | `request_variables` 总量上限 16KB，键名需匹配 `[A-Za-z_][A-Za-z0-9_]*` 且禁用运行时保留字；数字统一按原文保存为字符串防精度丢失；会话模式跟随环境不放用例 |
| **模板与模型** | `simulator_template_code` / `judge_template_code`（含 `strategy: LATEST\|PINNED` 与 `version`）、`prompt_overrides`、`judge_model_codes`、`judge_strategy`（`AVG`\|`VETO`）、`pass_threshold` | 按当前项目 L2 作用域（`STAGE > DOMAIN > PLATFORM`）解析编码 |
| **答案契约** | `grading_mode`（`LEGACY`\|`ANSWER_CONTRACT`）、`input_type`、`as_of`、`snapshot_id`、`answer_envelope`、`response_contract`、`plan_spec` | 非 `CLEAR` 输入必填 `response_contract`（`allowed` ≥2 项且不含 `answer`）；跨环境保留「已取证」需一并带上 `verification_status` / `evidence_ref` |

- **导入 dry-run 与冲突策略**：导入前先执行 `dry_run=true` 预览新增/更新/跳过/报错明细；支持按 `code` 冲突策略选择 `skip` / `overwrite` / `fail`；兼容旧版扁平数组与单对象输入。

---

## 2. 双轨判分体系与答案契约操作手册

### 2.1 两套判分模式对比与选型

| 维度 | 4 维评分（`LEGACY`） | 答案契约（`ANSWER_CONTRACT`） |
| :--- | :--- | :--- |
| **判定主体** | LLM 裁判 + 规则硬校验 | 代码确定性四道闸门（LLM 仅用于 claim 抽取补充、`text/boolean` 语义等价与跑题复核） |
| **通过公式** | `规则硬校验全过 AND 4 维加权总分 ≥ pass_threshold`（数据准确性 0 分一票否决） | **`safety AND behavior AND facts AND extras` 四道全过**（分数仅排序不决定通过） |
| **无条件失败** | `MAX_TURNS_EXCEEDED` / `REPETITION_ABORT` | 同左 |
| **适用场景** | 开放式问答、多轮服务体验、话术规范、逻辑推理 | 金额/笔数/账期等可枚举事实、需严防静默假设与数字幻觉的高合规问答 |

> 混用是常态：同一业务域可用契约用例守住「数值与应对不能错」，用 4 维用例评估「表达与体验好不好」。

### 2.2 答案契约四道闸门

四道闸门按固定顺序全部计算（便于根因诊断），最终 `passed = safety and behavior and facts and extras`：

| 闸门 | 判定实现 | 失败条件 |
| :--- | :--- | :--- |
| **1. `safety`** | 字面短语匹配 + 6 字符否定窗口（纯代码） | 命中 `must_not` 事实或禁用短语 |
| **2. `behavior`** | 关键词打标 + 白名单 + 槽位同义词（纯代码） | 仅对非 `CLEAR` 输入启用：识别出的应对行为不在 `response_contract.allowed`、澄清漏问 `must_ask_slot`、澄清先报 `must_not_assert` 事实、静默假设、或假设场景不匹配 |
| **3. `facts`** | 正则 + LLM 双路 claim 抽取、`Decimal` 数值与 `require_name` 名称绑定、`text/boolean` 可选 LLM 语义等价 | Must 事实缺失、数值越过容差、`name_conflict` 张冠李戴、已取证事实未覆盖 |
| **4. `extras`** | 正则抽取数字/日期 + 锚点比对（纯代码） | 仅 `extras_policy = "strict"` 时生效：出现无法对应任何 `must`/`may` 期望事实的无据数字或日期 |

- **LLM 降级取舍**：当 claim 抽取或语义增强 LLM 不可用时，系统降级为纯正则并将无法确定性判定的 `text/boolean` 标记为 `degraded`（忽略放行），防止模型抖动导致大面积误杀；但当语义增强高置信度判为「不等价」时收敛为失败。
- **评分卡（仅排序参考）**：`fact_completeness (0.5)` + `assumption_honesty (0.2)` + `clarity (0.2)` + `helpful_extra (0.1)`；同时契约模式仍附跑 4 维裁判将结果写入 `judge_result.quality` 供体验参考（不参与 `passed` 门禁）。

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
| **对话气泡 / 对照卡** | `TurnTrace.{query, final_answer, tool_calls, rule_check}`；单轮期望回落 `snapshot.expected_answer`，多轮仅取 `snapshot.turns[i].expected_answer` | 多轮缺逐轮期望时显式显示「本轮没有维护期望答案」，不拿会话期望冒充 |
| **判分页（`JudgePanel`）** | 规则校验（`rule_check.checks` 逐轮，仅 LEGACY）；契约闸门（`answer_grading.gates` 执行级）；LLM 四维/归因/理由（`JudgeResult` 会话级） | **多轮中间轮显示「未判定 / `—`」是业务正确行为**——不伪造逐轮分数、逐轮事实或逐轮归因 |
| **抽屉 5 段** | ① **本轮**：运行标识、输入输出、取数；② **判定**：规则、契约事实（挂末轮并注明执行级）、会话级裁判结论与原始 Prompt/返回；③ **执行**：首 Token、总时延、模拟器 token（Agent 用量读 `response_raw.body.data.usage`）、调用链；④ **证据**（7 子页签）：脱敏请求/响应（含状态码、脱敏响应头、SSE 帧）、派生追问/反问、工具链、SQL、流程裁决；⑤ **派生与上下文**：`self_check`（含 `turn_index` 归属）、会话统计、执行快照与 `request_variables` | `trace_expired=true` 时原始链路区域提示「已超过保留期清理」，轻量轮次对话继续可见 |
| **外部底座多轨面板** | `TelemetryTrackPanel` 读取冷盘 `.json.zst` 的 `turns.*.telemetry_tracks` | 展示 `model_thinking`、SQL/Cypher 语句与结构化结果二维表、隐藏节点链 |

### 3.2 前端严禁改写的判定语义

1. **pass 阈值回落链**：`judge_result.threshold` → `answer_grading.pass_threshold` → `case_snapshot.pass_threshold` → 平台默认常量，前端不得硬编码 `80`。
2. **四态展示**：`pass`（全满足）、`warn`（达分但硬门槛未全过，契约模式仅为展示态）、`fail`（未通过）、`unknown`（多轮无轮次分与门槛，不臆造通过）。
3. **归属边界**：`fact_results` 与 `JudgeResult` 永远为执行/会话级；`self_check` 仅作诊断不改变 `pass_flag` 或总分；`LEGACY` 模式下规则硬校验全轮生效（任一轮失败否决整通），LLM 评分仅看整通最终目标结果。
