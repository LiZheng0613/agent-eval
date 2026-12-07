---
doc_id: DESIGN-CASE-FLOW-CLOSURE
title: 用例资产流转闭环设计
status: Accepted
version: 1.0.0
updated: 2026-12-08
scope: Case Assets / CASE_PROMOTION / CASE_TRANSFER / Approval Center / Review & Freeze
---

# 用例资产流转闭环设计

> 本文是设计草案，用于指导「用例资产」页面流转操作的闭环改造。
> 正式落地后，需要同步更新 `docs/architecture/02`、`docs/guides/05`、`docs/guides/11` 等权威文档。

---

## 1. 背景

当前用例资产页面已经具备两类流转入口：

- **QA → DEV**：下发用例给开发，走 `CASE_TRANSFER`，提交三道体检，DEV 审批后合入。
- **DEV → QA**：申请晋级，走 `CASE_PROMOTION`，提交五道门禁，QA 审批后合入。

后端审批主链路已经具备：

- 唯一审批表 `approval_request`；
- 统一 8 状态机；
- 同血缘双向在途锁；
- 基线乐观锁；
- 禁自审；
- 退回/撤回/重提；
- 重提重跑门禁；
- 审批通过原子合入；
- 审计与通知。

但从「用例资产」页面视角看，仍存在以下断点：

1. 提交成功后，前端结果弹窗读取旧状态 `PENDING_REVIEW` / `GATE_FAILED`，与后端 `PENDING` / `FAILED_PRECONDITION` 不一致，门禁结果无法正确展示。
2. 用例列表没有展示“审批中”，用户无法判断哪些用例已有在途流转单，重复提交只能靠后端 409 拦截。
3. 提交后跳转 `/approvals?category=CASE` 默认进入 `incoming`，而 `incoming` 排除自己发起的单据，提交人看不到刚提交的单。
4. 跨阶段 CREATE 会把源阶段的 `review_status`、`dataset_version`、`status`、`owner` 等本地字段复制到目标阶段，可能绕过目标阶段评审/冻结。
5. UPDATE 合入保留目标 `review_status` 和 `dataset_version`，内容变更后旧评审仍然有效，形成“旧评审背书新内容”。
6. DEV 侧「等待测试下发」是死入口：直接拉取和上游同步已永久停用，但页面仍保留一个只报错的菜单。
7. 候选坏例转交被拒绝或撤回后，候选状态停留在 `TRIAGED`，状态不回收。
8. 上游版本忽略没有审计记录；上游 Diff 会把阶段本地字段算进差异，噪声较大。

---

## 2. 与现有设计文档的关系

### 2.1 遵循的既有设计

本方案严格遵循：

- `docs/architecture/02-unified-approval-and-asset-governance.md`
  - 唯一审批表 `approval_request`；
  - 11 类审批类型；
  - 统一 8 状态机；
  - `CASE_PROMOTION` / `CASE_TRANSFER` 两个方向；
  - 同血缘在途锁、基线乐观锁、禁自审；
  - `/case-flow/pull` 与 `/case-flow/cases/{id}/sync-upstream` 永久停用；
  - `QA_GOLDEN` 更新默认回落 `QA_BASELINE`，持 `case:tier_golden` 可勾 `preserve_golden`。
- `docs/guides/05-answer-contract-operations.md`
  - 评审通过后才能冻结；
  - 修改契约内容/事实内容会自动退回评审，防止“旧审批背书新内容”；
  - `HIGH` 风险自动进入待评审。
- `docs/architecture/06-notifications-and-mcp-integration.md`
  - 继续复用 `approval.*` 通知事件；
  - 不新增通知事件、不新增审批类型。
- `docs/README.md`
  - 文档红线：代码即基准，表数量、权限数、事件数、MCP 工具数必须与主干实现一致。

### 2.2 本方案明确不做的事

- **不新增第 12 类审批 `CASE_REQUEST`**。
  - 当前 doc 明确是 11 类审批；新增类型需要同步修改 `02`、`06`、MCP 数量、前端 `KIND_META`、demo 数据和测试。
  - 本轮维持“QA 主动下发”为唯一合规路径，DEV 侧只做只读说明或 QA 基线查看。
- **不恢复直接拉取 / 直接覆盖同步**。
  - 保持 `/case-flow/pull`、`/sync-upstream` 永久停用。
- **不改变普通用例编辑的已知边界**。
  - 继续沿用 `docs/guides/05` 的评审失效字段集合，不顺势扩大 `hidden_context`、`terminate_conditions`、`persona_description`、`simulator_*`、`judge_*`、`pass_threshold`、`fail_fast` 的自动退回范围。

### 2.3 需要补充到权威文档的内容

| 文档 | 补充内容 |
| :--- | :--- |
| `02-unified-approval-and-asset-governance.md` | 阶段本地字段清单；CASE UPDATE 评审失效；`POST /approvals` 返回 CASE 门禁摘要；Case 页 `pending-map`；门禁数量 4→5；`box` 取值统一 |
| `05-answer-contract-operations.md` | 明确“流转 UPDATE 同样触发评审失效”；保持已知边界表 |
| `11-demo-dataset.md` | 若调整 CREATE 本地字段规则，需要同步 demo 克隆逻辑和评审/冻结数量 |

---

## 3. 目标与范围

### 3.1 目标

1. 每次流转发起都有明确结果：成功进入审批、门禁失败、失败原因。
2. 每张在途单都可见、可追踪、可直达审批详情。
3. 审批通过后目标用例状态确定，符合目标阶段的评审/冻结规则。
4. 旧评审不会背书新内容。
5. 所有分支（通过、拒绝、退回、撤回、过期、漂移、门禁失败）都可解释、可重试、可审计。

### 3.2 范围内

- 用例资产列表页流转操作；
- 用例详情页流转操作；
- 审批中心 CASE 列表/详情；
- `POST /approvals` 的 CASE 提交结果；
- `pending-map` 在 Case 资产页的使用；
- 跨阶段 CREATE / UPDATE 的字段归属；
- 候选坏例状态回收；
- 上游更新忽略审计；
- 批量流转状态过滤。

### 3.3 范围外

- 新增 `CASE_REQUEST` 审批类型；
- 恢复直接拉取、直接覆盖同步；
- 改变普通用例编辑的已知评审失效边界；
- 重做审批中心整体信息架构；
- 改变 QA_GOLDEN 的权限模型。

---

## 4. 设计原则

| 原则 | 说明 |
| :--- | :--- |
| 审批单是唯一事实源 | 流转状态只存 `approval_request`，不新增用例表的“流转状态”字段 |
| 阶段本地字段不跨阶段 | `review_status`、`dataset_version`、`status`、`owner`、`snapshot_id`、`dedupe_hash` 等由目标阶段维护 |
| 提交即反馈 | 提交接口直接返回审批单状态与门禁摘要 |
| 在途互斥可见 | 前端用 `pending-map` 展示“审批中”，后端继续做同血缘锁 |
| 旧评审不背书新内容 | UPDATE 合入时按内容字段判断是否重置评审 |
| 流转审批 ≠ 用例评审/冻结 | 晋级到 QA 只代表进入 QA 基线，仍需 QA 走 `/review`、`/freeze` |
| 不新增审批类型 | 继续使用 `CASE_PROMOTION` / `CASE_TRANSFER`，保持 11 类模型 |

---

## 5. 目标状态模型

### 5.1 用例自身状态

```text
status:          ACTIVE / DRAFT / DISABLED
review_status:   NOT_REQUIRED / PENDING / APPROVED / REJECTED
dataset_version: null / v1 / ...
case_tier:       DEV_WORKING / QA_BASELINE / QA_GOLDEN
```

### 5.2 流转审批状态

```text
PENDING
  ├─ APPROVED
  ├─ REJECTED
  ├─ CHANGES_REQUESTED → PENDING（resubmit，重跑门禁）
  ├─ WITHDRAWN
  ├─ STALE → PENDING（resubmit，重跑门禁）
  └─ EXPIRED
FAILED_PRECONDITION（提交门禁失败，终态；修正用例后重新发起）
```

### 5.3 字段归属

| 字段类型 | 字段 | 跨阶段规则 |
| :--- | :--- | :--- |
| 业务语义 | `name`、`description`、`tags`、`priority`、`query`、`turns`、`user_goal`、`expected_answer`、`expected_rules`、`answer_envelope`、`response_contract`、`plan_spec`、`as_of`、`grading_mode`、`input_type`、`simulator_template_id`、`judge_template_id` 等 | 随流转同步 |
| 阶段本地 | `status`、`review_status`、`reviewed_by`、`dataset_version`、`owner`、`snapshot_id`、`dedupe_hash`、`environment_id`、`code` | CREATE 重置；UPDATE 保留目标值 |

> `environment_id` 在 CREATE 时使用 `_remap_references` 映射到目标阶段同 code 环境；UPDATE 时保留目标既有环境。

---

## 6. 端到端闭环流程

### 6.1 QA → DEV 下发

```text
QA 选用例
  → 提交 CASE_TRANSFER
  → 三道体检（契约与域资产 / 目标环境对齐 / 血缘查重）
  → 门禁失败：生成 FAILED_PRECONDITION，前端展示失败 gate
  → 门禁通过：生成 PENDING，进入 DEV 审批箱
  → DEV 审批人通过
  → CREATE / UPDATE DEV 用例
      - CREATE：重置阶段本地字段
      - UPDATE：保留目标环境、状态、负责人、评审/冻结状态
  → 回写 DEV 用例 upstream_case_id / upstream_revision_version
  → 候选坏例置 PROMOTED
  → 审计 + 通知
```

### 6.2 DEV → QA 晋级

```text
DEV 选用例
  → 提交 CASE_PROMOTION
  → 五道门禁（契约 / 模板 / 14 天 PASS 实证 / 血缘查重 / 跨资产私有依赖）
  → 门禁失败：生成 FAILED_PRECONDITION，前端展示失败 gate
  → 门禁通过：生成 PENDING，进入 QA 审批箱
  → QA 审批人通过
  → CREATE / UPDATE QA 用例
      - CREATE：重置阶段本地字段
      - UPDATE：保留目标环境、状态、负责人、评审/冻结状态
  → 内容变更时自动退回评审
  → 可选 preserve_golden
  → 同步 GoldQuery
  → 回写 DEV 源用例 upstream_case_id / upstream_revision_version
  → 审计 + 通知
```

### 6.3 QA 侧评审 / 冻结

```text
QA 用例进入 QA_BASELINE
  → QA 评审人打开用例详情
  → 事实取证（Must 事实 VERIFIED / WAIVED）
  → /cases/{id}/review → APPROVED
  → /cases/{id}/freeze → dataset_version
```

流转审批通过不等于用例评审通过；两套动作保持职责分离。

### 6.4 DEV 上游更新

```text
QA 用例更新
  → DEV 用例 upstream_revision_version < QA current_version
  → DEV 列表“上游有更新”
  → 查看字段级 Diff
  → 保留本地调测稿（忽略本次更新）
  → 或等待 QA 再次发起下发
```

---

## 7. 详细设计

### 7.1 统一提交结果契约

#### 问题

前端结果弹窗按 `PENDING_REVIEW` / `GATE_FAILED` 判断，后端实际是：

- `PENDING`
- `FAILED_PRECONDITION`

且 `POST /approvals` 当前只返回：

```json
{
  "id": 123,
  "kind": "CASE_PROMOTION",
  "category": "CASE",
  "status": "PENDING",
  "title": "...",
  "deep_link": "/approvals?id=123"
}
```

没有 `gate_report`，导致前端无法展示门禁明细。

#### 设计

`POST /api/v1/approvals` 对 `category=CASE` 的 `created[]` 增加字段：

```json
{
  "id": 123,
  "kind": "CASE_PROMOTION",
  "category": "CASE",
  "status": "PENDING",
  "title": "用例晋级申请 · CASE-001",
  "deep_link": "/approvals?id=123",
  "direction": "DEV_TO_QA",
  "action_type": "UPDATE",
  "source_case_id": 45,
  "target_case_id": 67,
  "gate_report": {
    "passed": true,
    "gates": [
      {
        "index": 1,
        "key": "CONTRACT",
        "name": "契约完整性",
        "passed": true,
        "issues": [],
        "warnings": []
      }
    ],
    "warnings": []
  }
}
```

非 `CASE` 类型保持原响应，属于向后兼容的增量字段。

#### 前端类型

```ts
export interface CaseFlowSubmitResult {
  id: number
  kind: 'CASE_PROMOTION' | 'CASE_TRANSFER'
  status: ApprovalStatus
  title: string
  deep_link: string
  direction: 'DEV_TO_QA' | 'QA_TO_DEV'
  action_type: 'CREATE' | 'UPDATE'
  source_case_id: number | null
  target_case_id: number | null
  gate_report: PromotionGateReport | null
}
```

#### 展示规则

| 状态 | 展示 | 后续动作 |
| :--- | :--- | :--- |
| `PENDING` | 绿色「已进入评审」 | 「查看审批」→ `/approvals?id=<id>` |
| `FAILED_PRECONDITION` | 红色「门禁未通过」 | 展示失败 gate 与 issue；提示修正用例后重新发起 |
| 其他 | 按状态映射 | 根据状态显示 |

`FAILED_PRECONDITION` 是终态，不提供“去评审”。

### 7.2 跨阶段 CREATE 的字段重置

#### 问题

当前 CREATE 只排除：

```text
id / project_id / code / current_version / deleted_at
```

因此会把源阶段的 `review_status`、`dataset_version`、`status`、`owner`、`snapshot_id`、`dedupe_hash` 复制到目标阶段。

#### 设计

新增共享常量：

```python
STAGE_LOCAL_FIELDS = {
    "status",
    "review_status",
    "reviewed_by",
    "dataset_version",
    "owner",
    "snapshot_id",
    "dedupe_hash",
    "environment_id",
    "code",
}
```

CREATE 时：

1. 从快照中剔除 `STAGE_LOCAL_FIELDS`；
2. `code` 使用目标编号；
3. `status` 建议设为 `ACTIVE`（待产品确认）；
4. `review_status` 规则：
   - `risk_level == HIGH` → `PENDING`
   - 其他 → `NOT_REQUIRED`
5. `reviewed_by = None`；
6. `dataset_version = None`；
7. `snapshot_id = None`、`dedupe_hash = None`；
8. `environment_id` 使用 `_remap_references` 映射后的目标环境。

> 不在 CREATE 时强制把 `ANSWER_CONTRACT` 设为 `PENDING`。
> 这与 `docs/guides/05` 现有规则一致：只有 `HIGH` 自动进入待评审；需要冻结时再走评审。

#### 预期效果

- QA→DEV 不再把 QA 的冻结/评审状态带到 DEV；
- DEV→QA 不再因为 DEV 曾冻结而直接生成 `APPROVED + dataset_version` 的 QA 用例；
- 新 QA 用例必须重新走 QA 评审/冻结。

### 7.3 UPDATE 合入的评审失效

#### 问题

UPDATE 合入保留 `review_status` 和 `dataset_version`，内容变了但旧评审仍有效。

#### 设计

复用普通编辑的评审失效字段集合：

```python
REVIEW_INVALIDATING_FIELDS = {
    "grading_mode",
    "input_type",
    "as_of",
    "query",
    "expected_answer",
    "expected_rules",
    "turns",
    "session_expected",
    "user_goal",
    "initial_query",
    "max_turns",
    "answer_envelope",
    "response_contract",
    "plan_spec",
}
```

在 UPDATE 合入时：

```python
before = build_snapshot(target_case)
_apply_snapshot(target_case, snapshot, include_code=False)
after = build_snapshot(target_case)

if review_invalidated(before, after) and target_case.review_status == "APPROVED":
    target_case.review_status = "PENDING"
    target_case.reviewed_by = None
    target_case.dataset_version = None
```

同时：

- 在审批详情 `detail_json` 中写入 `review_invalidated: true`；
- 在 revision 摘要中写「内容变更，评审结论自动退回待评审」；
- 写审计 `case_promotion:review_invalidated`。

#### 与 `preserve_golden` 的关系

遵循现有 doc：

- `case_tier` 仍按 `preserve_golden` 处理；
- 勾选 `preserve_golden` 且持 `case:tier_golden` → 保留 `QA_GOLDEN`；
- 未勾选 → 回落 `QA_BASELINE`；
- 无论是否保留黄金集，`review_status` 都退回 `PENDING`，`dataset_version` 清空。

> 不因评审失效强制覆盖 `preserve_golden`，避免与 `docs/architecture/02` 冲突。

#### 与普通编辑的关系

普通编辑已有相同逻辑：

- `backend/agent_eval/api/v1/cases.py`：`_AUTO_RETURN_FIELDS`
- `docs/guides/05`：“修改契约内容/事实内容会自动退回评审”

本方案把该常量抽到共享模块，流转 UPDATE 复用同一套字段，避免两套口径漂移。

### 7.4 在途状态展示与重复提交拦截

#### 后端

复用现有接口：

```http
GET /api/v1/approvals/pending-map?resource_type=test_case&resource_ids_csv=1,2,3
```

返回：

```json
{
  "items": {
    "1": {
      "id": 123,
      "kind": "CASE_PROMOTION",
      "status": "PENDING",
      "title": "用例晋级申请 · CASE-001"
    }
  }
}
```

#### 前端 CasesView

```ts
const pendingMap = ref<Record<number, ApprovalPendingMapItem>>({})

async function loadPending(ids: number[]) {
  if (!ids.length) return
  const data = await api.approvals.pendingMap('test_case', ids)
  pendingMap.value = { ...pendingMap.value, ...data.items }
}
```

改造点：

1. `loadCases()` 成功后加载当前页 pending；
2. 行内显示徽标：
   - `CASE_TRANSFER` → 「下发审批中」
   - `CASE_PROMOTION` → 「晋级审批中」
3. 行菜单：
   - 有待审单时，流转项禁用；
   - 增加「查看审批」→ `/approvals?id=<approvalId>`；
4. 批量流转：
   - `flowActionableIds = selectedIds.filter(id => !pendingMap[id])`；
   - 自动跳过在途用例，并 toast 提示数量；
5. 提交成功后刷新 `loadCases()`、`loadPending()`、`loadUpstreamUpdates()`。

#### 前端 CaseDetailView

- 加载详情后调用 `pendingMap('test_case', [id])`；
- 有待审单时显示横幅，禁用「申请晋级 / 下发用例给开发」，提供「查看审批」；
- 提交成功后刷新详情和 pending 状态。

### 7.5 提交后导航

#### 问题

当前统一跳：

```text
/approvals?category=CASE
```

默认进入 `incoming`，而 `incoming` 排除自己发起的单据：

```python
ApprovalRequest.requested_by_id != int(user.id)
```

提交人看不到自己刚提交的单。

#### 设计

- `ApprovalsView` 支持 `box` 查询参数：`incoming / outgoing / history`；
- `ApprovalBoard` 增加受控 `box` 属性，路由变化时重新加载；
- 提交成功后：
  - 有结果弹窗时：显示「查看我发起的」→ `/approvals?category=CASE&box=outgoing`；
  - 单条下发可直接跳 `/approvals?category=CASE&box=outgoing&id=<id>`；
  - 审批详情 `deep_link` 保持 `/approvals?id=<id>`。

### 7.6 审批人直达入口

在 `CasesView` 的 `flowMenuItems` 中增加：

```ts
if (canApprovePromotion.value) {
  items.push({
    key: 'case_approvals',
    label: '查看流转审批',
    onSelect: () => router.push('/approvals?category=CASE&box=incoming'),
  })
}
```

可选增强：用 `api.approvals.summary()` 显示待办数量徽标。

### 7.7 DEV 侧上游更新

#### 本轮收口方式

维持「QA 主动下发」为唯一合规路径：

1. 删除或替换「等待测试下发」死入口：
   - 改为「流转说明」信息项；或
   - 改为「QA 基线用例」只读入口，使用已有 `api.caseFlow.upstreamCases()` 展示 QA 基线。
2. 本轮不新增 `CASE_REQUEST` 审批类型。

#### 忽略上游版本增强

`POST /case-flow/cases/{id}/ignore-upstream` 增加可选参数：

```json
{
  "reason": "本地已按最新口径联调，暂不覆盖"
}
```

后端写审计：

```text
action: case_upstream:ignored
detail: {
  upstream_case_id: ...,
  ignored_version: ...,
  reason: ...
}
```

前端 Diff 弹窗增加“忽略原因（可选）”输入。

#### Diff 过滤

`get_upstream_diff` 过滤阶段本地字段：

- `environment_id`
- `review_status`
- `reviewed_by`
- `status`
- `owner`
- `dataset_version`
- `snapshot_id`
- `dedupe_hash`
- `code`

避免“环境不同、负责人不同”被当成业务差异。

### 7.8 候选坏例状态回收

#### 问题

转交时直接置 `TRIAGED`，只有审批通过才置 `PROMOTED`；拒绝/撤回后永久停留 `TRIAGED`。

#### 设计

1. `transfer_candidate_to_dev` 只有 `report["passed"]` 时才置 `TRIAGED`；门禁失败保持 `NEW`。
2. `CaseFlowHandler` 增加：

```python
async def on_reject(...):
    candidate.status = "REJECTED"

async def on_withdraw(...):
    candidate.status = "NEW"
```

3. `ApprovalService.withdraw` 调用 handler 的 `on_withdraw`；
4. `ApprovalService.reject` 已有 `on_reject` 调用链，补齐即可；
5. 写审计 `case_candidate:returned`。

### 7.9 批量流转状态过滤

- 晋级：仅允许 `status=ACTIVE`；
- 下发：建议仅允许 `ACTIVE`（待产品确认）；
- 统一排除 `pendingMap` 中的在途用例；
- 批量操作前列出被跳过的数量和原因，让用户确认。

### 7.10 编号冲突预检

当前审批时才报“目标空间已存在编号”，但用例编号不可编辑，用户无法按提示修复。

#### 设计

- 在 `_run_gates` / `_run_transfer_gates` 的 CREATE 分支预检目标编号；
- 门禁 issue 写成可操作提示：
  「目标空间已存在编号 CASE-001，请复制为新用例并修改编号后重新提交」；
- 前端门禁失败弹窗提供「复制为新用例」跳转。

---

## 8. API 变更

### 8.1 `POST /api/v1/approvals`

CASE 类型响应增加：

- `direction`
- `action_type`
- `source_case_id`
- `target_case_id`
- `gate_report`

非 CASE 类型不变。

### 8.2 `POST /api/v1/case-flow/cases/{case_id}/ignore-upstream`

请求体增加可选字段：

```json
{
  "reason": "string | null"
}
```

响应不变：

```json
{
  "dev_case_id": 1,
  "ignored_upstream_version": 3
}
```

### 8.3 复用现有接口

- `GET /api/v1/approvals/pending-map`：Case 资产页待审徽标；
- `GET /api/v1/approvals/{id}`：审批详情与门禁报告；
- `GET /api/v1/case-flow/upstream-cases`：DEV 只读 QA 基线（若采用只读入口）；
- `GET /api/v1/case-flow/upstream-updates`：DEV 上游更新检测；
- `GET /api/v1/case-flow/cases/{id}/upstream-diff`：字段级 Diff。

---

## 9. 前端改动

| 文件 | 改动 |
| :--- | :--- |
| `frontend/src/api/index.ts` | `CaseFlowSubmitResult`；`submitPromotions` / `submitTransfer` 返回新类型；`ignoreUpstream` 支持 reason；`pendingMap` 封装 |
| `frontend/src/types.ts` | 新增 `CaseFlowSubmitResult`；如有需要补充 `PromotionGateReport` |
| `frontend/src/views/CasesView.vue` | 结果弹窗状态/门禁修复；pending 徽标；批量流转过滤；审批入口；提交后导航；上游 Diff 忽略原因 |
| `frontend/src/views/CaseDetailView.vue` | 结果提示修复；pending 横幅；禁用重复提交；上游 Diff 忽略原因 |
| `frontend/src/views/ApprovalsView.vue` | 支持 `box` 查询参数 |
| `frontend/src/views/components/ApprovalBoard.vue` | `box` 受控同步 |
| `frontend/src/views/components/ApprovalDetailDrawer.vue` | 可选：展示评审失效提示、目标用例跳转 |

---

## 10. 后端改动

| 文件/函数 | 改动 |
| :--- | :--- |
| `api/v1/approvals.py` | `POST /approvals` 返回 CASE 门禁摘要 |
| `services/approvals/service.py` | `serialize_submitted`；`withdraw` 调用 `on_withdraw` |
| `services/approvals/handlers/case_flow.py` | 候选 `on_reject` / `on_withdraw` |
| `services/case_flow/service.py` | CREATE 字段重置；UPDATE 评审失效；候选状态；忽略审计；Diff 过滤；编号预检 |
| `api/v1/cases.py` | 复用共享 `REVIEW_INVALIDATING_FIELDS` |
| `services/revision/snapshot.py` 或新生命周期模块 | `STAGE_LOCAL_FIELDS`、`review_invalidated` 辅助函数 |
| `models/enums.py` | 不改（不新增审批类型） |

---

## 11. 数据兼容与存量修复

1. 核心方案不需要新增数据库列；`pending-map`、`gate_report` 均复用现有结构。
2. API 响应是增量字段，旧客户端不受影响。
3. 历史数据可能存在“跨阶段复制了 review_status / dataset_version”的脏状态，建议提供只读审计脚本：

```text
backend/scripts/audit_case_flow_local_state.py
```

扫描条件：

- `origin_type in ('PULLED_FROM_QA', 'PROMOTED_FROM_DEV')`
- `review_status = 'APPROVED'`
- `reviewed_by IS NULL` 或 `dataset_version IS NOT NULL`

输出待修复清单；确认后再用 `--fix` 重置为：

- `review_status = 'PENDING'`
- `reviewed_by = NULL`
- `dataset_version = NULL`

不要默认自动执行。

4. `FAILED_PRECONDITION` 历史审批单保留，作为门禁失败审计记录；前端标注为终态，不提供“去评审”。

---

## 12. 文档同步清单

| 文档 | 修改 |
| :--- | :--- |
| `docs/architecture/02-unified-approval-and-asset-governance.md` | §1.1 TestCase 行补充阶段本地字段；§3 补充 CASE UPDATE 评审失效；§3 门禁数量 4→5；§4.1 POST 响应说明；§4.1 `box` 取值统一为 `incoming/outgoing/history`；§4.2 补充 Case 资产页 pending-map |
| `docs/guides/05-answer-contract-operations.md` | 补充“流转 UPDATE 同样触发评审失效”；保留已知边界表 |
| `docs/guides/11-demo-dataset.md` | 如果 CREATE 本地字段规则变化，更新 demo 克隆逻辑说明与评审/冻结数量 |
| `docs/architecture/06-notifications-and-mcp-integration.md` | 本轮不改；未来新增审批类型时才需要改 11 类、事件数和 MCP 数量 |

---

## 13. 测试计划

### 13.1 后端

`test_case_flow_promotion.py`：

- [ ] 提交成功返回 `PENDING` 且带 `gate_report`；
- [ ] 门禁失败返回 `FAILED_PRECONDITION` 且 `gate_report.passed=false`；
- [ ] CREATE 不继承源阶段 `review_status` / `dataset_version` / `status` / `owner` / `snapshot_id` / `dedupe_hash`；
- [ ] CREATE 的 `review_status` 仅 `HIGH` 风险为 `PENDING`；
- [ ] UPDATE 修改契约字段后 `review_status` 变 `PENDING`、`dataset_version` 清空；
- [ ] UPDATE 仅改名称/标签不重置评审；
- [ ] `preserve_golden` 保留黄金集，但评审仍失效；
- [ ] `pending-map` 能查到在途用例；
- [ ] 忽略上游写审计；
- [ ] 候选门禁失败保持 `NEW`；
- [ ] 候选拒绝置 `REJECTED`、撤回置 `NEW`。

`test_unified_approvals.py`：

- [ ] CASE 提交响应契约；
- [ ] `withdraw` 触发 `on_withdraw`；
- [ ] 状态机与 8 状态一致。

### 13.2 前端

- [ ] 提交成功/失败两种结果弹窗；
- [ ] 门禁失败展示失败 gate 和 issue；
- [ ] 用例列表“审批中”徽标和禁用；
- [ ] 批量流转跳过在途用例；
- [ ] 提交后跳转 `box=outgoing`；
- [ ] 审批人入口可达；
- [ ] 详情页重复提交被拦截；
- [ ] 上游 Diff 忽略原因输入。

---

## 14. 验收标准

- [ ] 提交后立即看到审批单状态和门禁结果；
- [ ] 门禁失败能看到失败 gate 和 issue，修正后可重新发起；
- [ ] 用例列表/详情能看到“审批中”，不能重复提交；
- [ ] 提交后能一键进入“我发起的”或具体审批单；
- [ ] 审批通过后目标用例的评审/冻结状态符合目标阶段规则；
- [ ] 流转更新契约后旧评审自动失效；
- [ ] `preserve_golden` 行为与 `docs/architecture/02` 一致；
- [ ] 拒绝/撤回/退回/过期都有明确状态和后续入口；
- [ ] 上游更新有明确的“查看 Diff、忽略、等待 QA 再下发”分支；
- [ ] 候选坏例状态随审批结果回收；
- [ ] 文档与代码口径一致：门禁数量、`box` 取值、pending-map 覆盖范围。

---

## 15. 实施顺序

| 阶段 | 内容 | 目的 |
| :--- | :--- | :--- |
| Phase 1 | 7.1 提交契约、7.2 CREATE 字段重置、7.3 UPDATE 评审失效 | 修 P0，先保证状态正确 |
| Phase 2 | 7.4 在途展示、7.5 导航、7.6 审批入口 | 让用户能看见、能到达、不能重复提交 |
| Phase 3 | 7.7 上游分支、7.8 候选状态、7.9 批量过滤、7.10 编号冲突 | 补齐治理完整性 |
| Phase 4 | 存量审计脚本、demo 数据同步、文档更新 | 处理存量与口径 |

---

## 16. 待确认决策

1. **跨阶段 CREATE 的 `status` 默认值**
   - 推荐统一 `ACTIVE`；
   - 或继承源 `status`（停用/草稿也带过去）。

2. **下发是否只允许 `ACTIVE` 用例**
   - 推荐只允许 `ACTIVE`；
   - 或允许 `DRAFT`，方便 QA 提前下发给 DEV 联调。

3. **`preserve_golden` 与评审失效的组合**
   - 推荐：保留黄金集，但 `review_status=PENDING`、`dataset_version` 清空；
   - 备选：内容变更强制回落 `QA_BASELINE`（需要改 `02`）。

4. **DEV 主动申请下发**
   - 本轮推荐不做，维持 QA 主动下发；
   - 如要做，单独立项新增 `CASE_REQUEST`，并同步修改 `02`/`06` 的 11 类审批模型。

---

## 17. 最终评审决策与落地增补（已实施）

1. **决策 1（跨阶段 `CREATE` `status`）**：统一重置为 `ACTIVE`；同时清空 `owner`、`reviewed_by`、`dataset_version`、`snapshot_id`、`dedupe_hash`，`review_status` 按目标风险等级置为 `PENDING`（`HIGH`）或 `NOT_REQUIRED`。
2. **决策 2（源状态准入）**：`DEV -> QA`（`CASE_PROMOTION`）仅允许 `ACTIVE`；`QA -> DEV`（`CASE_TRANSFER`）允许 `ACTIVE` 与 `DRAFT`，拦截 `DISABLED`。
3. **决策 3（`preserve_golden` 与评审失效）**：勾选 `preserve_golden`（需 `case:tier_golden`）仅在目标已是 `QA_GOLDEN` 且提交后展示；保留 `QA_GOLDEN` 层级，但契约/语义字段变更（`REVIEW_INVALIDATING_FIELDS`）仍强制重置 `review_status = PENDING`、`reviewed_by = None`、`dataset_version = None`，并审计 `case_promotion:review_invalidated`。
4. **决策 4（DEV 菜单与冗余入口）**：移除 DEV 下失效的「等待测试下发」菜单项；在途锁横幅与角标直跳 `/approvals?category=CASE&id=...`，不另设重复跳转菜单。
5. **决策 5（在途角标 & 冻结准入）**：`pending-map` 默认覆盖 `PENDING`/`CHANGES_REQUESTED`/`STALE`（同源项目 `case:read` 成员可见，`include_actionable` 可区分可操作在途）；`CaseDetailView` / `CaseDebugWorkbench` 冻结按钮放开至所有 `review_status === 'APPROVED'` 用例；补齐软删用例自动置在途流转为 `STALE`、Gate 4 软删 `code` 碰撞提示、Gate 5 `judge_model_ids` 预检映射、未转正坏例 `resubmit` 与撤回/驳回状态回收。
