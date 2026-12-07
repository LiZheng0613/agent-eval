<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../api'
import BaseModal from '../components/BaseModal.vue'
import EmptyState from '../components/EmptyState.vue'
import PageHeader from '../components/PageHeader.vue'
import type {
  CasePromotion,
  CasePromotionDetail,
  PromotionEvidenceTrace,
  PromotionGateReport,
} from '../types'
import { errorMessage } from '../utils/errors'
import { formatDateTime } from '../utils/format'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import { useConfirm } from '../composables/useConfirm'
import { usePermissions } from '../composables/usePermissions'
import { isAbortError, useLatestRequest } from '../composables/useLatestRequest'

const router = useRouter()
const toast = useToastStore()
const { canInProject } = usePermissions()
const workspace = useWorkspaceStore()
const confirm = useConfirm()

const isDevProject = computed(() => workspace.currentProject?.stage === 'DEV')
const isQaProject = computed(() => workspace.currentProject?.stage === 'QA')
const canApprove = computed(
  () => canInProject('case_flow:promote_approve') || workspace.can('case_flow:promote_approve'),
)

const STATUS_META: Record<string, { label: string; className: string }> = {
  GATE_FAILED: { label: '门禁未通过', className: 'bg-rose-50 text-rose-700' },
  PENDING_REVIEW: { label: '待评审', className: 'bg-amber-50 text-amber-700' },
  APPROVED: { label: '已批准', className: 'bg-emerald-50 text-emerald-700' },
  CHANGES_REQUESTED: { label: '退回修改', className: 'bg-orange-50 text-orange-700' },
  REJECTED: { label: '已拒绝', className: 'bg-slate-200 text-slate-600' },
  WITHDRAWN: { label: '已撤回', className: 'bg-slate-100 text-slate-600' },
}

const ACTION_META: Record<string, string> = {
  CREATE: '新建用例',
  UPDATE: '更新用例',
}

const DIRECTION_META: Record<string, { label: string; className: string }> = {
  DEV_TO_QA: { label: '开发 → 测试晋级', className: 'bg-indigo-50 text-indigo-700' },
  QA_TO_DEV: { label: '测试 → 开发下发', className: 'bg-sky-50 text-sky-700' },
}

const box = ref<'incoming' | 'outgoing'>('incoming')
const statusFilter = ref('')
const loading = ref(false)
const rows = ref<CasePromotion[]>([])
const total = ref(0)
const page = ref(1)
const PAGE_SIZE = 20

const detailOpen = ref(false)
const detailLoading = ref(false)
const detail = ref<CasePromotionDetail | null>(null)
const reviewComment = ref('')
// ARCH-001 §4.3 / §9.4：DEV→QA 更新既有 QA_GOLDEN 时的「保留黄金集」审批开关
const preserveGolden = ref(false)
const canKeepGolden = computed(
  () => canInProject('case:tier_golden') || workspace.can('case:tier_golden'),
)
const reviewSubmitting = ref(false)
const traceOpen = ref(false)
const traceLoading = ref(false)
const evidenceTrace = ref<PromotionEvidenceTrace | null>(null)

const hasEvidenceTrace = computed(
  () =>
    Boolean(detail.value?.attached_trace_uid) ||
    Boolean(detail.value?.evidence_snapshot?.trace_uid),
)

const selectedSnapshot = computed(() => detail.value?.source_snapshot ?? {})
const targetSnapshot = computed(() => detail.value?.target_snapshot ?? {})
const gateReport = computed<PromotionGateReport | null>(
  () => detail.value?.gate_report ?? null,
)

function statusMeta(status?: string | null) {
  return (
    STATUS_META[status ?? ''] ?? {
      label: status || '未知',
      className: 'bg-slate-100 text-slate-600',
    }
  )
}

function snapshotValue(snapshot: Record<string, unknown>, key: string): string {
  const value = snapshot[key]
  if (value == null || value === '') return '—'
  if (typeof value === 'string') return value
  return JSON.stringify(value, null, 2)
}

function evidenceValue(key: string): string {
  const value = detail.value?.evidence_snapshot?.[key]
  if (value == null || value === '') return '—'
  return typeof value === 'string' ? value : String(value)
}

const promotionsLatest = useLatestRequest()

async function loadPromotions(): Promise<void> {
  // R2 FINAL-38：切换筛选/分页时取消上一次未完成请求，只渲染最新结果
  const run = promotionsLatest.begin()
  loading.value = true
  try {
    const data = await api.caseFlow.promotions(
      {
        status: statusFilter.value || undefined,
        box: box.value,
        page: page.value,
        page_size: PAGE_SIZE,
      },
      run.signal,
    )
    if (!run.isLatest()) return
    rows.value = data.items
    total.value = data.total
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc)) return
    toast.error(errorMessage(exc))
  } finally {
    if (run.isLatest()) loading.value = false
  }
}

async function openDetail(row: CasePromotion): Promise<void> {
  detailOpen.value = true
  detailLoading.value = true
  detail.value = null
    reviewComment.value = ''
    preserveGolden.value = false
try {
    detail.value = await api.caseFlow.promotion(row.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    detailLoading.value = false
  }
}

async function decide(action: 'approve' | 'changes' | 'reject'): Promise<void> {
  if (!detail.value) return
  if (action === 'changes' && !reviewComment.value.trim()) {
    toast.error('退回修改必须填写评审意见')
    return
  }
  reviewSubmitting.value = true
  try {
    if (action === 'approve') {
      await api.caseFlow.approve(detail.value.id, reviewComment.value.trim() || null, preserveGolden.value && canKeepGolden.value)
      toast.success(detail.value.direction === 'QA_TO_DEV' ? '已批准并合入 DEV' : '已批准并合入 QA')
    } else if (action === 'changes') {
      await api.caseFlow.requestChanges(detail.value.id, reviewComment.value.trim())
      toast.success(detail.value.direction === 'QA_TO_DEV' ? '已退回测试修改' : '已退回开发修改')
    } else {
      await api.caseFlow.reject(detail.value.id, reviewComment.value.trim() || null)
      toast.success('已拒绝该流转单')
    }
    await Promise.all([loadPromotions(), reloadDetail()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    reviewSubmitting.value = false
  }
}

async function reloadDetail(): Promise<void> {
  if (!detail.value) return
  try {
    detail.value = await api.caseFlow.promotion(detail.value.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function openEvidenceTrace(): Promise<void> {
  if (!detail.value) return
  traceOpen.value = true
  traceLoading.value = true
  evidenceTrace.value = null
  try {
    evidenceTrace.value = await api.caseFlow.promotionEvidenceTrace(detail.value.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    traceLoading.value = false
  }
}

async function withdrawPromotion(): Promise<void> {
  if (!detail.value) return
  const ok = await confirm({
    title: '撤回流转单',
    message: `确认撤回流转单 #${detail.value.id}？`,
    detail: '撤回后该单据不再等待对方审批，可修改后重新提交。',
    confirmText: '确认撤回',
    tone: 'danger',
  })
  if (!ok) return
  try {
    await api.caseFlow.withdraw(detail.value.id)
    toast.success('已撤回流转单')
    await Promise.all([loadPromotions(), reloadDetail()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function changePage(next: number): void {
  if (next < 1) return
  page.value = next
  void loadPromotions()
}

onMounted(() => {
  box.value = 'incoming'
  void loadPromotions()
})
</script>

<template>
  <div class="space-y-4">
    <PageHeader
      eyebrow="Cases · 用例流转"
      title="晋级评审工作台"
      description="Dev 用例按四道门禁提交晋级，QA 维护者在此对照快照 Diff、门禁报告与固化执行证据完成评审。"
    >
      <template #actions>
        <button class="btn-ghost" @click="loadPromotions">刷新</button>
        <button v-if="isDevProject" class="btn-ghost" @click="router.push({ name: 'cases' })">
          返回用例资产
        </button>
        <button v-if="isQaProject" class="btn-ghost" @click="router.push({ name: 'cases' })">
          返回 QA 用例库
        </button>
      </template>
    </PageHeader>

    <div class="card flex flex-wrap items-end gap-3 px-4 py-3">
      <div class="w-44">
        <label class="label">视角</label>
        <select v-model="box" class="input" @change="page = 1; loadPromotions()">
          <option value="incoming">待我审批</option>
          <option value="outgoing">我发起的</option>
        </select>
      </div>
      <div class="w-44">
        <label class="label">状态</label>
        <select v-model="statusFilter" class="input" @change="page = 1; loadPromotions()">
          <option value="">全部</option>
          <option value="PENDING_REVIEW">待审批</option>
          <option value="GATE_FAILED">门禁未通过</option>
          <option value="APPROVED">已批准</option>
          <option value="CHANGES_REQUESTED">退回修改</option>
          <option value="REJECTED">已拒绝</option>
          <option value="WITHDRAWN">已撤回</option>
        </select>
      </div>
      <span class="text-xs text-slate-500">共 {{ total }} 条</span>
    </div>

    <div class="card overflow-hidden">
      <div class="overflow-x-auto">
        <table class="table-shell">
          <thead>
            <tr>
              <th class="th w-24">流转单</th>
              <th class="th">方向</th>
              <th class="th">状态</th>
              <th class="th">动作</th>
              <th class="th">提交人</th>
              <th class="th">评审人</th>
              <th class="th">提交时间</th>
              <th class="th w-24 text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in rows" :key="row.id">
              <td class="td font-mono text-xs">#{{ row.id }}</td>
              <td class="td text-xs">
                <span class="rounded-full px-2 py-0.5 text-[10px] font-medium" :class="DIRECTION_META[row.direction]?.className">
                  {{ DIRECTION_META[row.direction]?.label || row.direction }}
                </span>
              </td>
              <td class="td">
                <span class="rounded-full px-2 py-0.5 text-[11px] font-medium" :class="statusMeta(row.status).className">
                  {{ statusMeta(row.status).label }}
                </span>
              </td>
              <td class="td text-xs text-slate-600">{{ ACTION_META[row.action_type] ?? row.action_type }}</td>
              <td class="td text-xs text-slate-600">{{ row.submitted_by }}</td>
              <td class="td text-xs text-slate-600">{{ row.reviewed_by || '—' }}</td>
              <td class="td text-xs text-slate-500">{{ formatDateTime(row.created_at) }}</td>
              <td class="td text-right">
                <button class="btn-ghost btn-xs" @click="openDetail(row)">评审详情</button>
              </td>
            </tr>
          </tbody>
        </table>
        <EmptyState
          v-if="!loading && rows.length === 0"
          title="暂无用例流转单"
          description="DEV ↔ QA 双向流转均需先体检、再由目标团队审批合入。"
        />
      </div>
      <div class="flex items-center justify-between border-t border-line px-4 py-2 text-xs text-slate-500">
        <span>第 {{ page }} 页 · 每页 {{ PAGE_SIZE }} 条</span>
        <div class="flex gap-2">
          <button class="btn-ghost btn-xs" :disabled="page <= 1" @click="changePage(page - 1)">上一页</button>
          <button class="btn-ghost btn-xs" :disabled="page * PAGE_SIZE >= total" @click="changePage(page + 1)">下一页</button>
        </div>
      </div>
    </div>

    <BaseModal
      v-model="detailOpen"
      title="用例流转单审批"
      :subtitle="detail ? `#${detail.id} · ${DIRECTION_META[detail.direction]?.label || detail.direction} · ${ACTION_META[detail.action_type] || detail.action_type}` : ''"
      width="xl"
    >
      <div v-if="detailLoading" class="py-10 text-center text-sm text-slate-500">加载评审详情…</div>
      <div v-else-if="detail" class="space-y-4">
        <div class="flex flex-wrap items-center gap-2">
          <span class="rounded-full px-2 py-0.5 text-[11px] font-medium" :class="statusMeta(detail.status).className">
            {{ statusMeta(detail.status).label }}
          </span>
          <span class="text-xs text-slate-500">提交人：{{ detail.submitted_by }}</span>
          <span class="text-xs text-slate-500">源版本：v{{ detail.source_revision_version }}</span>
          <span v-if="detail.attached_trace_uid" class="text-xs text-slate-500">失败 Trace：<span class="font-mono">{{ detail.attached_trace_uid }}</span></span>
          <button v-if="hasEvidenceTrace" class="btn-ghost btn-xs" @click="openEvidenceTrace">
            查看附带 Trace
          </button>
          <button
            v-if="box === 'outgoing' && detail.status === 'PENDING_REVIEW'"
            class="btn-ghost btn-xs"
            @click="withdrawPromotion"
          >
            撤回流转单
          </button>
          <span v-if="detail.reviewed_by" class="text-xs text-slate-500">评审人：{{ detail.reviewed_by }}</span>
        </div>

        <div v-if="detail.submit_note" class="rounded-xl border border-line bg-slate-50 px-3 py-2 text-xs text-slate-600">
          提交说明：{{ detail.submit_note }}
        </div>

        <div v-if="gateReport" class="rounded-xl border border-line p-3">
          <div class="flex items-center justify-between">
            <p class="text-sm font-medium text-slate-800">门禁体检报告</p>
            <span class="text-xs" :class="gateReport.passed ? 'text-emerald-600' : 'text-rose-600'">
              {{ gateReport.passed ? '全部通过' : '存在失败项' }}
            </span>
          </div>
          <div class="mt-2 grid gap-2 sm:grid-cols-2">
            <div
              v-for="gate in gateReport.gates"
              :key="gate.key"
              class="rounded-lg border px-2.5 py-2 text-[11px]"
              :class="gate.passed ? 'border-emerald-200 bg-emerald-50/30' : 'border-rose-200 bg-rose-50/30'"
            >
              <p class="font-medium" :class="gate.passed ? 'text-emerald-700' : 'text-rose-700'">
                Gate {{ gate.index }} · {{ gate.name }} · {{ gate.passed ? '通过' : '失败' }}
              </p>
              <ul v-if="gate.issues.length" class="mt-1 list-disc space-y-0.5 pl-4 text-rose-600">
                <li v-for="(issue, index) in gate.issues" :key="index">{{ issue }}</li>
              </ul>
              <p v-else class="mt-1 text-slate-500">无阻断问题</p>
            </div>
          </div>
          <ul v-if="gateReport.warnings.length" class="mt-2 list-disc space-y-0.5 pl-4 text-[11px] text-amber-700">
            <li v-for="(warning, index) in gateReport.warnings" :key="index">{{ warning }}</li>
          </ul>
        </div>

        <div v-if="detail.evidence_snapshot" class="rounded-xl border border-emerald-200 bg-emerald-50/40 p-3 text-xs text-slate-700">
          <p class="font-medium text-emerald-700">开发侧固化执行证据</p>
          <div class="mt-1 grid gap-1 sm:grid-cols-2">
            <p>Trace：<span class="font-mono text-[11px]">{{ evidenceValue('trace_uid') }}</span></p>
            <p>总分：{{ evidenceValue('total_score') }}</p>
            <p>轮次：{{ evidenceValue('turns_used') }}</p>
            <p>时延：{{ evidenceValue('latency_ms') }} ms</p>
            <p>完成时间：{{ evidenceValue('finished_at') }}</p>
            <p>用例版本：v{{ evidenceValue('case_version') }}</p>
          </div>
        </div>

        <div class="grid gap-3 lg:grid-cols-2">
          <div class="rounded-xl border border-line p-3">
            <p class="text-sm font-medium text-slate-800">源项目提交快照</p>
            <dl class="mt-2 space-y-1 text-[11px] text-slate-600">
              <div v-for="key in ['code', 'name', 'case_type', 'query', 'expected_answer', 'tags']" :key="key">
                <dt class="font-medium text-slate-500">{{ key }}</dt>
                <dd class="max-h-24 overflow-auto whitespace-pre-wrap break-all font-mono">{{ snapshotValue(selectedSnapshot, key) }}</dd>
              </div>
            </dl>
          </div>
          <div class="rounded-xl border border-line p-3">
            <p class="text-sm font-medium text-slate-800">目标项目当前快照</p>
            <dl v-if="detail.target_snapshot" class="mt-2 space-y-1 text-[11px] text-slate-600">
              <div v-for="key in ['code', 'name', 'case_type', 'query', 'expected_answer', 'tags']" :key="key">
                <dt class="font-medium text-slate-500">{{ key }}</dt>
                <dd class="max-h-24 overflow-auto whitespace-pre-wrap break-all font-mono">{{ snapshotValue(targetSnapshot, key) }}</dd>
              </div>
            </dl>
            <p v-else-if="detail.target_snapshot_redacted" class="mt-2 text-xs text-amber-700">
              目标用例为 QA_GOLDEN 黄金用例，其快照与字段级 Diff 仅对具备目标项目用例读权的评审人开放；
              本次提交{{ detail.has_diff ? '包含' : '不包含' }}字段变更，{{ detail.has_semantic_diff ? '包含' : '不包含' }}业务语义变更。
            </p>
            <p v-else class="mt-2 text-xs text-slate-500">本次为新建用例，目标侧暂无基线。</p>
          </div>
        </div>

        <div class="rounded-xl border border-line">
          <div class="border-b border-line px-3 py-2 text-sm font-medium text-slate-800">
            快照 Diff（{{ detail.target_snapshot_redacted ? '已按黄金集盲测策略屏蔽' : `${detail.diff.length} 处` }}）
          </div>
          <div v-if="detail.diff.length" class="max-h-56 overflow-auto">
            <table class="table-shell">
              <thead>
                <tr>
                  <th class="th w-40">字段</th>
                  <th class="th">{{ detail.direction === 'QA_TO_DEV' ? 'DEV 当前' : 'QA 当前' }}</th>
                  <th class="th">{{ detail.direction === 'QA_TO_DEV' ? 'QA 下发' : 'DEV 提交' }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="change in detail.diff" :key="change.path">
                  <td class="td text-xs">{{ change.label }}</td>
                  <td class="td max-w-[220px] whitespace-pre-wrap break-all text-xs text-rose-700">
                    {{ change.old == null ? '—' : JSON.stringify(change.old) }}
                  </td>
                  <td class="td max-w-[220px] whitespace-pre-wrap break-all text-xs text-emerald-700">
                    {{ change.new == null ? '—' : JSON.stringify(change.new) }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else-if="detail.target_snapshot_redacted" class="px-3 py-3 text-xs text-slate-500">黄金用例目标快照已按盲测策略屏蔽。</p>
          <p v-else class="px-3 py-3 text-xs text-slate-500">本次提交与 QA 当前快照无字段差异。</p>
        </div>

        <div v-if="detail.review_comment" class="rounded-xl border border-orange-200 bg-orange-50 px-3 py-2 text-xs text-orange-800">
          评审意见：{{ detail.review_comment }}
        </div>

        <div
          v-if="
            canApprove &&
            box === 'incoming' &&
            detail.status === 'PENDING_REVIEW' &&
            detail.target_project_id === workspace.currentProject?.id
          "
          class="rounded-xl border border-line p-3"
        >
          <label class="label">评审意见</label>
          <label
            v-if="detail.direction === 'DEV_TO_QA' && detail.action_type === 'UPDATE' && detail.target_case_tier === 'QA_GOLDEN'"
            class="mb-2 flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800"
          >
            <input v-model="preserveGolden" type="checkbox" class="mt-0.5" :disabled="!canKeepGolden" />
            <span>
              目标用例属于<strong>黄金盲测集</strong>：默认合入后回落为基线集；勾选「保留黄金集」需要黄金集管理权限。
              <span v-if="!canKeepGolden" class="font-semibold">（当前无该权限）</span>
            </span>
          </label>
          <textarea v-model="reviewComment" class="input min-h-20" placeholder="批准可留空；退回修改必须填写具体原因" />
          <div class="mt-2 flex flex-wrap justify-end gap-2">
            <button class="btn-ghost" :disabled="reviewSubmitting" @click="decide('reject')">拒绝</button>
            <button class="btn-ghost" :disabled="reviewSubmitting" @click="decide('changes')">退回修改</button>
            <button class="btn-primary" :disabled="reviewSubmitting" @click="decide('approve')">
              {{ detail.direction === 'QA_TO_DEV' ? '批准接收' : '批准晋级' }}
            </button>
          </div>
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="detailOpen = false">关闭</button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="traceOpen"
      title="流转单附带 Trace"
      :subtitle="evidenceTrace ? `执行 #${evidenceTrace.execution_id} · ${evidenceTrace.project_code || ''}` : ''"
      width="xl"
    >
      <div v-if="traceLoading" class="py-10 text-center text-sm text-slate-500">正在读取跨阶段 Trace…</div>
      <div v-else-if="!evidenceTrace" class="py-8 text-center text-sm text-slate-500">
        暂无可展示的 Trace。
      </div>
      <div v-else class="space-y-3">
        <div class="grid gap-2 rounded-xl border border-line p-3 text-xs text-slate-700 sm:grid-cols-3">
          <p>用例：<span class="font-mono">{{ evidenceTrace.case_code || '—' }}</span></p>
          <p>状态：{{ evidenceTrace.status || '—' }}</p>
          <p>判定：{{ evidenceTrace.pass_flag === true ? '通过' : evidenceTrace.pass_flag === false ? '未通过' : '未判定' }}</p>
          <p>总分：{{ evidenceTrace.total_score ?? '—' }}</p>
          <p>Trace：<span class="font-mono text-[11px]">{{ evidenceTrace.trace_uid || '—' }}</span></p>
          <p>来源项目：{{ evidenceTrace.project_code || '—' }}</p>
        </div>
        <div v-if="evidenceTrace.note" class="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-700">
          {{ evidenceTrace.note }}
        </div>
        <div v-if="evidenceTrace.error_message" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {{ evidenceTrace.error_message }}
        </div>
        <div class="max-h-[420px] space-y-2 overflow-auto">
          <div
            v-for="turn in evidenceTrace.turns"
            :key="turn.turn"
            class="rounded-xl border border-line bg-slate-50/60 p-3 text-xs"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="font-semibold text-slate-700">第 {{ turn.turn }} 轮</span>
              <span class="font-mono text-[10px] text-slate-500">{{ turn.query }}</span>
            </div>
            <p class="mt-2 whitespace-pre-wrap break-all text-slate-700">{{ turn.final_answer || '（无最终回复）' }}</p>
            <details v-if="turn.request || turn.response" class="mt-2">
              <summary class="cursor-pointer text-[11px] text-slate-500">查看原始请求 / 响应</summary>
              <pre class="mono mt-1 max-h-48 overflow-auto whitespace-pre-wrap rounded-lg border border-line bg-white p-2 text-[10px] text-slate-600">{{ JSON.stringify({ request: turn.request, response: turn.response }, null, 2) }}</pre>
            </details>
          </div>
          <p v-if="!evidenceTrace.turns.length" class="py-6 text-center text-xs text-slate-500">
            该执行没有可回放的对话轮次。
          </p>
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="traceOpen = false">关闭</button>
      </template>
    </BaseModal>
  </div>
</template>
