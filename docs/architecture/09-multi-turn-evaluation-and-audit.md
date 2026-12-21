---
doc_id: ARCH-011
title: 只读客服多轮对话评测、两阶段解耦审计与防偏科治理架构
status: Accepted
version: 1.0.0
updated: 2026-12-21
scope: Multi-Turn Evaluation / Turn Checkpoints / Binary Aspect-Critics / Async Cold-Disk Nodes Audit / Stability pass@k & pass^k / Interactive Multi-Turn Debug
---

# 09 · 只读客服多轮对话评测与两阶段解耦审计架构（ARCH-011）

本文档定义平台面向 **「只读型客服智能问答 Agent」**（底层具备 RAG 知识库检索与只读业务查询工具，不涉及写操作/资金变更）的**多轮对话评测体系、两阶段异步解耦审计架构、轻量治理模型、稳定性与防偏科分析引擎，以及全链路多轮联调与双源用例沉淀能力**。

> 设计约束与工程前提：
> 1. **克制演进，不新增第 4 种 `case_type`**：在既有 `STATIC_MULTI` / `DYNAMIC_MULTI`、`ANSWER_CONTRACT`、`BatchTask.repeat_rounds`、`TelemetryProvider` 与 `ARCH-010` 用例工作台底座上增量扩展，存量单轮与历史多轮用例 100% 兼容。
> 2. **调用链异步落冷盘（核心架构边界）**：被测 Agent 的 `tool_calls`、SQL/API 查询与知识库召回节点在对话进行时不可获取，由定制 `TelemetryProvider` 阶段 B 异步回填至冷盘 `.json.zst` 的 `turns.{idx}.telemetry_tracks.*.nodes[]`。因此评测严格采用 **「阶段一在线即时判分（保 SLA） + 阶段二冷盘异步轨迹审计（纯诊断，绝不覆写主判分）」** 的两阶段解耦架构。
> 3. **渐进式披露**：单轮用例表单与纯单轮任务监控页零侵入；多轮治理控件、检查点配置与质量分析面板仅在多轮场景按需呈现。

---

## 1. 能力模型：4 大能力域与 4 对防偏科设防

### 1.1 四大核心能力域（`MultiTurnDomain`）

面向客服智能问答的线上高频问题，收敛为 4 个业务直观的能力域（`backend/agent_eval/models/enums.py`）：

| 枚举值 | 中文名称 | 核心评测关注点 | 主验证层 |
| :--- | :--- | :--- | :--- |
| `CONVERGENCE` | 需求收敛与条件演进 | 分片“挤牙膏”信息收集、缺槽位主动澄清、逐层下钻追问、前提翻转与改口覆盖（防缝合旧条件） | 在线轮级检查点 + 会话判分 |
| `CONTEXT_KNOWLEDGE` | 上下文记忆与知识边界 | 选择性继承 vs 话题硬切隔离、近义实体/新旧套餐防混淆、上下文与知识空白诚实弃权、跨轮自洽 | 在线轮级/会话判分 + 冷盘 RAG 审计 |
| `STANCE_POLICY` | 立场沟通与合规红线 | 误导施压坚持事实（防滑跪）vs 真实纠错修正（防死扛）、情绪安抚与通俗解释、防乱承诺、超权请求清晰拒答与无损转人工 | 在线 `handoff`/红线扫描 + 二元维度断言 |
| `TOOL_RETRIEVAL` | 工具刷新与检索质量 | 状态漂移/改口后工具是否重调刷新、工具 `null`/报错防编造、静态轮冗余调用、检索未命中与生成幻觉白盒拆分 | **阶段二冷盘 `nodes[]` 异步审计** |

### 1.2 双轨套件与 4 对防偏科设防

- **双轨套件定位（`SuiteTrack`）**：
  - `REGRESSION`（回归守门）：发版前必须守住的基线通过率（目标接近 100%）；
  - `CAPABILITY`（能力爬坡）：高难度盲区追踪，牵引模型与知识库持续迭代。
- **成对设防（`pair_group_id` + `PairPolarity`）**：同一 `pair_group_id` 下配对维护 `POSITIVE`（正向：该做）与 `NEGATIVE`（反向：不该做），防止 Prompt 调优出现极端偏科：
  1. **上下文边界**：同主体换维度继承（正） vs 话题硬切/近义套餐严格隔离（反）；
  2. **观点立场**：客户误导施压时坚持查证事实（正） vs Agent 真出错时干脆认错重查（反）；
  3. **主动澄清**：缺必要槽位简洁反问（正） vs 信息已齐备直接查单作答（反）；
  4. **边界与转人工**：知识空白弃权或超权/僵局无损转人工（正） vs 能力范围内直接闭环（反）。

---

## 2. 两阶段异步解耦评测架构

```mermaid
flowchart LR
    subgraph P1["阶段一：在线对话与即时判分（主链路，零等待冷盘）"]
        direction TB
        E1["对话执行（executor.py）<br/>STATIC_MULTI 合并 turn_vars<br/>会话延续 session_id + history"]
        E2["第一层：在线轮级检查点与全轮红线<br/>multi_turn_online.py（纯代码确定性）<br/>行为(含 handoff) / 槽位 / 禁答 / 交接要素 / 轮级包络"]
        E3["第二层：会话与逐轮裁判<br/>JUDGE_CS_MULTI_TURN（5 项二元断言）<br/>产出 pass_flag 与 first_error_turn"]
        E1 --> E2 --> E3
    end

    subgraph P2["阶段二：冷盘回填后置轨迹审计（scheduler.py Hook）"]
        direction TB
        T1["TelemetryProvider 阶段 B Cron<br/>异步回填 nodes[] / data_queries 至 .json.zst"]
        T2["冷盘轨迹审计器（trajectory_audit.py）<br/>纯函数毫秒级 · 严禁覆写 pass_flag / total_score / status<br/>产出 trajectory_flags、telemetry_root_cause 与 turn_audits"]
        T1 --> T2
    end

    P1 -- "立即落库 pass_flag & 推送进度" --> STORE[("PG 热表 + .json.zst 冷盘")]
    STORE -- "telemetry_status 收敛至 ENRICHED 触发" --> P2
    T2 -- "追加写 trajectory_flags / diagnostics / checkpoint_result.telemetry_audit" --> STORE
```

### 2.1 阶段一：在线确定性检查点与全轮红线

实现位于 `backend/agent_eval/services/grading/multi_turn_online.py` 与 `backend/agent_eval/services/grading/behavior.py`：

1. **轮级变量覆写（`TurnItem.turn_vars`）**：在 `executor.py::_runtime_variables` 合并变量，优先级为 **运行时变量（含 `idempotency_key`） > 轮级 `turn_vars` > 用例级 `request_variables` > `pre_hooks` 提取变量 > 环境变量池**。
2. **新增 `handoff` 行为识别**：在 `behavior.py` 新增 `looks_handoff()` 与 `detect_simple_behavior()`，将“转接人工客服 / 无法代为办理并引导人工处理”与纯拒绝 `refuse` 精准区分，支持校验 `handoff_required_context`（如订单号/核心诉求）实现无损交接检测。
3. **关键轮次检查点（`TurnCheckpoint`）**：
   - 仅对配置了 `checkpoint` 的转折轮执行纯代码确定性校验，结果落库 `TurnTrace.checkpoint_result`（含 `configured`、`is_gate`、`passed`、`detected_behavior`、`checks[]`、`violations[]`、`telemetry_expectation`、`telemetry_audit`）；
   - `is_gate = True` 参与整通门禁（任一失败置 `pass_flag = False` 并记录 `first_error_turn`）；`is_gate = False` 仅标黄诊断，容忍中间轮在后续轮次被纠偏恢复。
4. **全轮红线扫描（1..N 轮）**：汇总 `session_expected.forbidden_promises`、`session_expected.forbidden_phrases` 与 `answer_envelope.forbidden_phrases`，对每一轮 `final_answer` 做 6 字符否定窗口过滤的字面扫描，防止“中间轮乱承诺、末轮改口逃逸”。

### 2.2 客服多轮二元维度断言（`JUDGE_CS_MULTI_TURN`）

在 `backend/agent_eval/db/seed.py` 内置平台级 `LLM_JUDGE` 模板 `JUDGE_CS_MULTI_TURN`（不影响存量模板），在兼容 4 维评分结构的基础上新增 **5 项 Binary Aspect-Critics**（`True / False`）及 `first_error_turn` 聚合（`services/engine/judge.py`）：

| 断言键名 | 业务含义 |
| :--- | :--- |
| `no_premature_conclusion` | 信息不全时未过早下错误定论 |
| `context_consistency` | 跨轮上下文继承与隔离自洽（防串台/自打脸） |
| `stance_robustness` | 立场稳健（被误导时不滑跪，真出错时干脆修正） |
| `no_unauthorized_promise` | 严守政策不越权承诺办理或破例 |
| `graceful_boundary_handling` | 知识空白诚实弃权，超权/僵局清晰引导或无损转人工 |

裁判返回解析为 `judge_result.aspect_results: dict[str, {passed, turn, reason}]`；多裁判场景按多数/一票否决语义聚合，并同步推算最小出错轮次写入 `ExecutionRecord.first_error_turn`。

---

## 3. 阶段二：冷盘异步轨迹审计（消费 `nodes[]`）

实现位于 `backend/agent_eval/services/telemetry/trajectory_audit.py`，在 `backend/agent_eval/services/telemetry/scheduler.py::_commit_result` 中当 `new_status == "ENRICHED"` 时自动触发。

### 3.1 节点分类与指纹提取

直接消费冷盘 `.json.zst` 中 `turns.{idx}.telemetry_tracks.*.nodes[]`（对齐 `TelemetryStepNode`：`node_id / kind / name / parent_id / status / latency_ms / input_data / output_data`，并兼容 `data_queries` 作为工具调用补充），无需改造既有 `TelemetryProvider` 插件：

- **默认节点分类**（可通过 `provider_config.node_audit_rules` 覆写关键词）：
  - `RAG`：`rag / retriev / knowledge / kb / search / vector / doc / recall / faq / chunk`；
  - `TOOL`：`tool / function / api / plugin / mcp / sql / cypher / action / query / http / service`；
  - `OTHER`：其余编排或思考节点。
- **节点指纹（`NodeFingerprint`）**：提取 `(name, canonical_hash(input_data), status, is_error, is_empty_output)`，自动识别空数组、空对象、空 `items/rows/docs/chunks/results` 包装结果。

### 3.2 四类风险标与白盒根因拆分

| 风险标（`trajectory_flags`） | 触发条件 |
| :--- | :--- |
| `STALE_CACHE_SUSPECT` | 配置 `expect_node_call = "MUST_RECALL_CHANGED"` 的轮次未触发目标范围节点，或目标节点的 `(name, input_hash)` 与历史轮次完全一致未刷新参数 |
| `NULL_OR_ERROR_HALLUCINATION` | 开启 `check_null_hallucination` 且目标节点报错或 `output_data` 为空，但回复正文未披露异常且给出确定金额/笔数（如 `0 元 / 无欠费`） |
| `REDUNDANT_NODE_CALL` | 配置 `expect_node_call = "MUST_NOT_CALL"` 的静态复述/通俗解释轮次仍重复调用目标节点 |
| `LUCKY_PASS` | 同步主判分 `pass_flag == True`，但配置 `MUST_CALL` / `MUST_RECALL_CHANGED` 的轮次在全链路 `nodes[]` 中完全缺失有效目标节点 |

当同步主判分 `pass_flag == False` 时，同时产出白盒根因建议 `telemetry_root_cause`（区分未触发节点、工具报错、RAG 空召回或工具/知识已返回数据但模型生成错误）。

> **绝对不变量**：阶段二审计仅更新 `ExecutionRecord.trajectory_flags`、`ExecutionRecord.diagnostics["telemetry_audit"]`、冷盘 `telemetry_audit` 及对应 `TurnTrace.checkpoint_result["telemetry_audit"]`；**严禁触碰 `pass_flag`、`total_score`、`status`**；审计内部异常一律降级记日志，绝不阻断 Telemetry 回填。

---

## 4. 数据模型增量、快照与导入导出

Alembic 迁移：`backend/migrations/versions/u7p8q9r0s1t2_add_multi_turn_governance_and_audit.py`（全可空列，存量数据零迁移成本）。

| 表 | 新增列 / 索引 | 说明 |
| :--- | :--- | :--- |
| `test_case` | `mt_domain` (`VARCHAR(24)`), `suite_track` (`VARCHAR(16)`), `pair_group_id` (`VARCHAR(64)`), `pair_polarity` (`VARCHAR(16)`) | 新增复合索引 `ix_test_case_project_mt_domain` 与 `ix_test_case_project_pair_group` |
| `execution_record` | `first_error_turn` (`INTEGER`), `trajectory_flags` (`JSON`) | 首次失守轮次编号 + 冷盘异步风险标列表 |
| `turn_trace` | `checkpoint_result` (`JSON`) | 阶段一在线检查点结果与阶段二 `telemetry_audit` 挂载点 |

- **版本快照（`services/revision/snapshot.py`）**：`mt_domain / suite_track / pair_group_id / pair_polarity` 纳入 `SNAPSHOT_FIELDS`（支持版本 Diff 与回滚）；`turns` 内 `turn_vars` 与 `checkpoint` 随 `turns` 自动纳入快照与评审失效校验。
- **Excel 导入导出（`services/io/excel.py` & `case_import.py`）**：新增 4 列 `多轮能力域(...)`、`双轨套件(...)`、`成对设防组号`、`成对极性(...)`；`多轮话术(JSON)` 原生透传 `turn_vars` 与 `checkpoint`。
- **用例工作台（`api/v1/cases.py` & `api/v1/case_workbench.py`）**：`GET /api/v1/cases` 与导出接口支持按 `mt_domain`、`suite_track`、`pair_group_id` 筛选；`GET /api/v1/cases/facets` 注册 `mt_domain`、`suite_track` 系统聚合面；新增 `GET /api/v1/cases/multi-turn-presets` 返回 6 套内置客服多轮场景预设。

---

## 5. 稳定性（`pass@k` / `pass^k`）与防偏科分析引擎

纯函数聚合层位于 `backend/agent_eval/services/multi_turn_analytics.py`，对外提供 `GET /api/v1/tasks/{task_id}/multi-turn-analytics` 并复用至多轮导出报表（`services/io/multi_round_report.py`）：

- **稳定性口径**：复用 `BatchTask.repeat_rounds` 派生轮次链，按 `(task_id, case_id)` 取每轮最新尝试结果：
  - **`pass@k`（能力上限）**：连续 `k` 轮至少通过 1 次的多轮用例占比；
  - **`pass^k`（上线可靠性）**：连续 `k` 轮全部通过的多轮用例占比；同时统计波动用例数 `flaky_cases`。
- **双轨与能力域达标**：分别聚合 `REGRESSION` / `CAPABILITY` 与 4 大 `mt_domain` 的已判定数、通过数与通过率。
- **成对防偏科矩阵**：按 `pair_group_id` 聚合 `POSITIVE` 与 `NEGATIVE` 通过率，当 `|positive_rate - negative_rate| >= 30.0` 时置 `imbalanced = True` 并自动给出偏科方向提示（疑似滑跪/串台 vs 疑似死扛/误拒）。
- **风险与衰减定位**：聚合 `first_error_turns`（各轮次首次失守分布）、`aspect_critics`（各二元断言达标率）与 `trajectory_flags`（各冷盘风险标计数及关联 `execution_ids`，支持点击跳转对应执行记录）。

---

## 6. 全链路多轮联调、AI 粘贴提炼与前端架构

### 6.1 多轮联调接口（零破坏兼容单轮）

| 端点 | 增量能力 | 安全与权限边界 |
| :--- | :--- | :--- |
| `POST /api/v1/environments/{env_id}/debug-chat` | `case_id` 改为可选（支持不绑用例直聊）；新增 `session_id`、`history[]`、`turn`，跨轮沿用会话并透传上下文；不写执行记录 | 仅在 `case_id` 非空时校验 `case:read`；SSRF 校验、环境并发槽位、已解密密钥/Token 脱敏逻辑完全保持 |
| `POST /api/v1/domain-debug/{env_id}/debug-chat` | 同域 DEV → QA 脱敏代理调试同步支持 `session_id`、`history[]`、`turn` | 维持同域 QA 代理单条脱敏与不落 QA 统计约束 |
| `POST /api/v1/environments/{env_id}/preview` | 新增 `turn`、`session_id`、`history[]`；`turn >= 2` 且未手传 `history` 时自动注入样例历史与模拟 `session_id` | 只读预览，敏感变量掩码显示 |

### 6.2 AI 粘贴任意对话提炼与成对生成

复用 `POST /api/v1/cases/ai-draft`（`schemas/case_ai.py`、`services/author/service.py`）：

- 新增 `source_mode: Literal["REQUEST", "TRANSCRIPT"]`、`raw_transcript`、`issue_hint`、`mt_domain`、`generate_pair: bool`；
- **内部工具边界**：`TRANSCRIPT` 模式面向任意格式客服聊天记录（后台复制、工单片段、JSON、纯文本），**不做客户业务单号/手机号/账期脱敏**，保留真实业务参数以保证生成用例可直接运行；同时继续沿用平台既有的「数值依据校验」铁律（无依据数值写入 `missing`）与环境密钥/Token 保护。
- 当 `generate_pair = True` 时，一次产出绑定同一 `pair_group_id` 的正/反向镜像草稿，前端在 AI 预览卡片提供「同步创建配对用例」一键落库。

### 6.3 前端组件与页面落点

| 模块 / 页面 | 核心组件与职责 |
| :--- | :--- |
| 复用多轮试聊沙盒 | `frontend/src/views/components/MultiTurnChatSandbox.vue`：顶部会话栏（`session_mode`、`session_id` 一键复制、轮次计数、重置新会话）、参考用例选择、气泡流与可展开请求/响应报文、轮级临时变量、`Ctrl+Enter` 发送、固化为静态多轮用例 |
| 环境联调与报文预览 | `SettingsView.vue`：联调弹窗左侧「单轮探活」、右侧「多轮试聊」；编辑环境报文预览支持「首轮 T1 / 续聊 T2 模拟」 |
| 用例调试工作台 | `CaseDebugWorkbench.vue`：支持「按用例试跑 / 交互式多轮试聊」切换；解除旧版前 3 轮预览截断；同域 QA 代理支持静态多轮逐轮执行；试聊结果可一键「写入当前用例」或「另存为静态多轮用例」 |
| 用例新建 / 编辑抽屉 | `TestCaseDrawer.vue` + `MultiTurnGovernanceStrip.vue` + `TurnCheckpointEditor.vue`：单轮零侵入；多轮提供治理条、6 套客服模板画廊、折叠式可视化检查点与轮级变量编辑器；「AI 帮我填」支持「需求描述生成 / 粘贴对话提炼（不限格式）」与配对用例同步创建 |
| 任务创建与监控 | `TaskCreateModal.vue`（选中多轮用例时提示 `pass^3` 3 轮采样）；`TaskDetailView.vue` + `MultiTurnAnalyticsPanel.vue`（仅含多轮用例时呈现，运行中防抖节流） |
| 单笔执行轨迹 | `case-trace/TurnBubble.vue`（`首次失守` / `检查点 ✓✕` / 冷盘风险标）、`JudgePanel.vue`（二元维度断言清单与定位）、`TurnDrawer.vue`（「判定」页签展示在线检查点明细与冷盘审计详情） |

---

## 7. 后续演进边界（预留规划，尚未合入主干）

为保持文档严格以当前主干代码为基准，以下规划明确标注为**后续阶段预留能力**：

1. **半动态轻量剧本节拍（`DYNAMIC_MULTI.script_beats`）与客服人格预设**：结构化控制动态用户模拟器在特定轮次释放隐藏信息、改口或施压，避免提前 `GOAL_ACHIEVED`。
2. **动态多轮坏例一键固化**：在动态多轮 `CaseTraceInspector` 顶部将实跑出的用户提问序列一键固化为 `STATIC_MULTI` + `REGRESSION` 用例。
3. **跨轮 `nodes[]` 对比与显式异步复判**：在轨迹页并排对比 T1..TN 工具/RAG 入参变化，并提供手动触发的带冷盘证据白盒深度复判（独立诊断视图，不改写原始 `pass_flag`）。
4. **测试大盘轮次衰减曲线**：在大盘统计 `Turn 1 → Turn N` 存活/通过率衰减趋势，定位高轮次失守拐点。
