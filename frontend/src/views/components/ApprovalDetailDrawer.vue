<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../../api'
import { onboardingApi } from '../../api/onboarding'
import type { ApprovalDetail, PromotionEvidenceTrace, WorkspaceRole } from '../../types'
import {
  approvalActionLabel,
  approvalKindLabel,
  approvalScopeLabel,
} from '../../utils/approval'
import { useBackdropDismiss } from '../../composables/useBackdropDismiss'
import { isConfirmOpen } from '../../composables/useConfirm'
import { hasOpenEscLayer } from '../../composables/useEscLayer'
import { isAbortError, useLatestRequest } from '../../composables/useLatestRequest'
import { errorMessage } from '../../utils/errors'
import { formatDateTime } from '../../utils/format'
import { useToastStore } from '../../stores/toast'
import ApprovalStatusPill from './ApprovalStatusPill.vue'
import SelectButton from '../../components/SelectButton.vue'

const props = defineProps<{ approvalId: number | null; open: boolean }>()
const emit = defineEmits<{ close: []; changed: [id: number] }>()
const toast = useToastStore()

const detail = ref<ApprovalDetail | null>(null)
const loading = ref(false)
const submitting = ref(false)
const comment = ref('')
const confirmingApprove = ref(false)
const approvedRoleId = ref<number | null>(null)
const preserveGolden = ref(false)
const overwriteExisting = ref(false)
const confirmNoAuth = ref(false)
const credentialApiKey = ref('')
const credentialServePassword = ref('')
const credentialAuthConfig = ref('')
const traceData = ref<PromotionEvidenceTrace | null>(null)
const traceError = ref('')
const traceLoading = ref(false)
const panelRef = ref<HTMLElement | null>(null)
const commentRef = ref<HTMLTextAreaElement | null>(null)
let lastFocused: HTMLElement | null = null
const detailLatest = useLatestRequest()
const traceLatest = useLatestRequest()
let bodyOverflowBeforeLock = ''
let bodyOverflowLocked = false

const detailJson = computed<Record<string, unknown>>(() => detail.value?.detail_json ?? {})
const impact = computed<Record<string, unknown>>(
  () => (detailJson.value.impact_snapshot as Record<string, unknown>) ?? {},
)
const impactMetrics = computed(() => [
  { label: '总引用', value: impact.value.total ?? '—' },
  { label: 'DEV 用例', value: impact.value.dev_cases ?? '—' },
  { label: 'QA 用例', value: impact.value.qa_cases ?? '—' },
  { label: 'QA 黄金集', value: impact.value.qa_golden_cases ?? '—' },
])
const variableKeys = computed<string[]>(() => {
  const value = detailJson.value.variable_keys
  return Array.isArray(value) ? value.map(String) : []
})
const secretVariableKeys = computed<string[]>(() => {
  const value = detailJson.value.secret_variable_keys
  return Array.isArray(value) ? value.map(String) : []
})
const isAssetKind = computed(
  () =>
    detail.value?.kind === 'ASSET_PUBLISH' ||
    detail.value?.kind === 'ASSET_PROMOTE_PLATFORM',
)
const isAssetModel = computed(
  () => isAssetKind.value && detail.value?.resource_type === 'model_config',
)
const isTelemetry = computed(
  () => isAssetKind.value && detail.value?.resource_type === 'telemetry_provider',
)
const canRequestChanges = computed(() => detail.value?.actions.includes('request_changes') ?? false)
const targetPreview = computed<Record<string, unknown>>(
  () => (detailJson.value.target_existing_preview as Record<string, unknown>) ?? {},
)
const targetDiffRows = computed(() => {
  const source = (detailJson.value.source_preview as Record<string, unknown>) ?? {}
  const target = targetPreview.value
  const keys = Array.from(new Set([...Object.keys(source), ...Object.keys(target)])).sort()
  return keys
    .filter((key) => JSON.stringify(source[key]) !== JSON.stringify(target[key]))
    .map((key) => ({
      key,
      source: source[key],
      target: target[key],
    }))
})
const roleOptions = ref<WorkspaceRole[]>([])
const isAccessRoleAdjustment = computed(
  () =>
    detail.value?.kind === 'JOIN_PROJECT' ||
    detail.value?.kind === 'UPGRADE_PROJECT_ROLE' ||
    detail.value?.kind === 'JOIN_DOMAIN' ||
    detail.value?.kind === 'UPGRADE_DOMAIN_ROLE',
)
const roleScope = computed<'PROJECT' | 'DOMAIN'>(() =>
  detail.value?.target_scope === 'DOMAIN' ? 'DOMAIN' : 'PROJECT',
)
const drawerTitle = computed(() => (detail.value ? approvalKindLabel(detail.value.kind) : '加载中…'))
const ACTION_KEYS = ['approve', 'reject', 'request_changes', 'withdraw', 'resubmit'] as const
const hasAnyAction = computed(
  () => detail.value?.actions.some((action) => (ACTION_KEYS as readonly string[]).includes(action)) ?? false,
)

async function loadRoles(isLatest: () => boolean = () => true): Promise<void> {
  if (!isLatest()) return
  if (!isAccessRoleAdjustment.value) {
    roleOptions.value = []
    return
  }
  const scope = roleScope.value
  const projectId = detail.value?.target_project_id ?? undefined
  const domainId = detail.value?.target_domain_id ?? undefined
  try {
    const fetched = await onboardingApi.roles(scope, { projectId, domainId })
    if (!isLatest()) return
    roleOptions.value = fetched.filter((role) => role.grantable !== false)
  } catch {
    if (isLatest()) roleOptions.value = []
  }
}

function pretty(value: unknown): string {
  if (value === null || value === undefined) return '—'
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

async function load(): Promise<void> {
  if (!props.open || !props.approvalId) {
    detailLatest.cancel()
    traceLatest.cancel()
    detail.value = null
    loading.value = false
    traceLoading.value = false
    approvedRoleId.value = null
    roleOptions.value = []
    preserveGolden.value = false
    overwriteExisting.value = false
    traceData.value = null
    traceError.value = ''
    resetCredentialFields()
    return
  }
  const requestedId = props.approvalId
  const isCurrent = () =>
    props.open && props.approvalId === requestedId
  const run = detailLatest.begin()
  traceLatest.cancel()
  traceLoading.value = false
  traceData.value = null
  traceError.value = ''
  detail.value = null
  approvedRoleId.value = null
  roleOptions.value = []
  preserveGolden.value = false
  overwriteExisting.value = false
  loading.value = true
  confirmingApprove.value = false
  resetCredentialFields()
  try {
    const row = await api.approvals.detail(requestedId)
    if (!run.isLatest() || !isCurrent()) return
    detail.value = row
    comment.value = ''
    const approved = row.detail_json?.approved_role_id
    approvedRoleId.value = typeof approved === 'number' ? approved : null
    preserveGolden.value = Boolean(row.detail_json?.preserve_golden)
    overwriteExisting.value = Boolean(row.detail_json?.overwrite_existing)
    await loadRoles(() => run.isLatest() && isCurrent())
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc) || !isCurrent()) return
    detail.value = null
    toast.error(errorMessage(exc, '加载审批详情失败'))
  } finally {
    if (run.isLatest()) loading.value = false
  }
}

function resetCredentialFields(): void {
  credentialApiKey.value = ''
  credentialServePassword.value = ''
  credentialAuthConfig.value = ''
  confirmNoAuth.value = false
  overwriteExisting.value = false
}

watch(
  () => [props.open, props.approvalId],
  () => void load(),
  { immediate: true },
)

const { onBackdropPointerDown, onBackdropClick } = useBackdropDismiss(close)

watch(
  () => props.open,
  (open) => {
    if (open) {
      lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null
      void nextTick(() => panelRef.value?.focus())
    } else {
      lastFocused?.focus()
      lastFocused = null
    }
  },
)

function onKeydown(event: KeyboardEvent): void {
  if (!props.open || event.key !== 'Escape') return
  // 确认弹窗或内层弹层叠在上方时，Esc 先交给它们处理。
  if (isConfirmOpen() || hasOpenEscLayer()) return
  close()
}

/** 抽屉内保持 Tab 焦点闭环，避免焦点跑回被遮罩覆盖的列表。 */
function onPanelKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Tab') return
  const panel = panelRef.value
  if (!panel) return
  const focusable = Array.from(
    panel.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])',
    ),
  ).filter((element) => element.getClientRects().length > 0)
  if (!focusable.length) return
  const first = focusable[0]
  const last = focusable[focusable.length - 1]
  const active = document.activeElement
  if (event.shiftKey && (active === first || active === panel)) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && active === last) {
    event.preventDefault()
    first.focus()
  }
}

function setBodyScrollLock(locked: boolean): void {
  if (locked) {
    if (!bodyOverflowLocked) {
      bodyOverflowBeforeLock = document.body.style.overflow
      bodyOverflowLocked = true
    }
    document.body.style.overflow = 'hidden'
  } else if (bodyOverflowLocked) {
    document.body.style.overflow = bodyOverflowBeforeLock
    bodyOverflowLocked = false
  }
}

watch(() => props.open, setBodyScrollLock, { immediate: true })

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  setBodyScrollLock(false)
  detailLatest.cancel()
  traceLatest.cancel()
})

function close(): void {
  resetCredentialFields()
  comment.value = ''
  confirmingApprove.value = false
  traceData.value = null
  traceError.value = ''
  emit('close')
}

function credentialPatch(): Record<string, unknown> | null {
  const patch: Record<string, unknown> = {}
  if (credentialApiKey.value.trim()) patch.api_key = credentialApiKey.value.trim()
  if (credentialServePassword.value.trim()) patch.serve_password = credentialServePassword.value.trim()
  if (isTelemetry.value && credentialAuthConfig.value.trim()) {
    try {
      patch.auth_config = JSON.parse(credentialAuthConfig.value)
    } catch {
      throw new Error('鉴权配置必须是合法 JSON')
    }
  }
  return Object.keys(patch).length ? patch : null
}

function focusComment(): void {
  const target = commentRef.value
  if (!target) return
  target.scrollIntoView({ block: 'center', behavior: 'smooth' })
  target.focus({ preventScroll: true })
}

async function act(kind: 'approve' | 'reject' | 'request_changes' | 'withdraw' | 'resubmit'): Promise<void> {
  if (
    !detail.value ||
    !props.open ||
    props.approvalId == null ||
    detail.value.id !== props.approvalId
  ) {
    return
  }
  if (kind === 'approve' && !confirmingApprove.value) {
    confirmingApprove.value = true
    return
  }
  if ((kind === 'reject' || kind === 'request_changes') && !comment.value.trim()) {
    toast.error(kind === 'reject' ? '拒绝必须填写原因' : '退回修改必须填写意见')
    focusComment()
    return
  }
  submitting.value = true
  try {
    const id = detail.value.id
    if (kind === 'approve') {
      await api.approvals.approve(id, {
        comment: comment.value.trim() || null,
        approved_role_id: approvedRoleId.value,
        preserve_golden: preserveGolden.value,
        overwrite_existing: overwriteExisting.value,
        confirm_no_auth: confirmNoAuth.value,
        credential_patch: credentialPatch(),
      })
      toast.success('审批已通过并执行')
    } else if (kind === 'reject') {
      await api.approvals.reject(id, comment.value.trim())
      toast.success('已拒绝该审批单')
    } else if (kind === 'request_changes') {
      await api.approvals.requestChanges(id, comment.value.trim())
      toast.success('已退回修改')
    } else if (kind === 'withdraw') {
      await api.approvals.withdraw(id, comment.value.trim() || null)
      toast.success('已撤回审批单')
    } else {
      await api.approvals.resubmit(id, comment.value.trim() || null)
      toast.success('已重新提交')
    }
    emit('changed', id)
    await load()
  } catch (exc) {
    toast.error(errorMessage(exc, '审批操作失败'))
  } finally {
    submitting.value = false
    confirmingApprove.value = false
  }
}

async function loadTrace(): Promise<void> {
  if (!detail.value || !props.open || props.approvalId !== detail.value.id) return
  const traceForId = detail.value.id
  const run = traceLatest.begin()
  traceLoading.value = true
  traceError.value = ''
  try {
    const data = await api.approvals.evidenceTrace(traceForId)
    if (
      !run.isLatest() ||
      !props.open ||
      props.approvalId !== traceForId ||
      detail.value?.id !== traceForId
    ) {
      return
    }
    traceData.value = data
  } catch (exc) {
    if (
      !run.isLatest() ||
      isAbortError(exc) ||
      !props.open ||
      props.approvalId !== traceForId ||
      detail.value?.id !== traceForId
    ) {
      return
    }
    traceData.value = null
    traceError.value = errorMessage(exc, '加载执行证据失败')
  } finally {
    if (run.isLatest()) traceLoading.value = false
  }
}

const caseGates = computed(() => detail.value?.gate_report?.gates ?? [])
const caseDiffs = computed(() => detail.value?.diff ?? [])
const timeline = computed(() => detail.value?.timeline ?? [])
const canShowPreserveGolden = computed(
  () =>
    !!detail.value?.actions.includes('approve') &&
    detailJson.value.action_type === 'UPDATE' &&
    detailJson.value.direction === 'DEV_TO_QA' &&
    detail.value?.target_case_tier === 'QA_GOLDEN',
)
</script>

<template>
  <div
    v-if="open"
    class="approval-overlay fixed inset-0 z-50 bg-slate-950/25 backdrop-blur-[2px]"
    @pointerdown="onBackdropPointerDown"
    @click="onBackdropClick"
  >
    <aside
      ref="panelRef"
      tabindex="-1"
      role="dialog"
      aria-modal="true"
      :aria-label="detail ? `审批详情：${detail.title}` : '审批详情'"
      class="approval-panel absolute right-0 top-0 flex h-full w-full max-w-3xl flex-col overflow-hidden rounded-l-tile border-l border-line bg-white shadow-tile-lift outline-none"
      @keydown="onPanelKeydown"
    >
      <header class="flex items-start justify-between gap-3 border-b border-slate-200 px-5 py-4">
        <div class="min-w-0">
          <h2 class="truncate text-base font-semibold text-slate-900">{{ drawerTitle }}</h2>
          <p class="mt-1 truncate text-xs text-slate-500">
            审批单 #{{ approvalId }}<template v-if="detail"> · {{ detail.title }}</template>
          </p>
        </div>
        <div class="flex shrink-0 items-center gap-2">
          <ApprovalStatusPill v-if="detail" :status="detail.status" />
          <button
            type="button"
            class="rounded-lg p-1.5 text-slate-500 transition hover:bg-slate-100 hover:text-slate-800"
            aria-label="关闭审批详情"
            @click="close"
          >
            <svg
              class="h-5 w-5"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              aria-hidden="true"
            >
              <path stroke-linecap="round" d="M6 6l12 12M18 6 6 18" />
            </svg>
          </button>
        </div>
      </header>

      <div class="min-h-0 flex-1 space-y-6 overflow-y-auto px-5 py-5">
        <div v-if="loading" class="flex items-center gap-2 py-10 text-sm text-slate-500">
          <span
            class="h-3.5 w-3.5 animate-spin rounded-full border-2 border-brand-edge border-t-brand"
            aria-hidden="true"
          />
          加载中…
        </div>
        <div v-else-if="!detail" class="py-10 text-center text-sm text-slate-500">
          审批单不存在或无权查看。
        </div>
        <div v-else class="space-y-6">
          <section class="space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h3 class="text-xs font-semibold uppercase tracking-wider text-indigo-600">
                基础信息
              </h3>
              <span v-if="detail.reviewer_name" class="text-[10.5px] text-slate-500">
                审批人 · {{ detail.reviewer_name }}
              </span>
            </div>
            <dl class="grid grid-cols-2 gap-x-4 gap-y-3 text-sm sm:grid-cols-3">
              <div>
                <dt class="text-[11px] text-slate-500">申请人</dt>
                <dd class="mt-0.5 font-medium text-slate-800">
                  {{ detail.requested_by_name || '—' }}
                </dd>
              </div>
              <div>
                <dt class="text-[11px] text-slate-500">目标作用域</dt>
                <dd class="mt-0.5 text-slate-800">{{ approvalScopeLabel(detail.target_scope) }}</dd>
              </div>
              <div>
                <dt class="text-[11px] text-slate-500">提交时间</dt>
                <dd class="mt-0.5 tabular-nums text-slate-800">
                  {{ formatDateTime(detail.created_at) }}
                </dd>
              </div>
              <div v-if="detail.reviewed_at">
                <dt class="text-[11px] text-slate-500">审批时间</dt>
                <dd class="mt-0.5 tabular-nums text-slate-800">
                  {{ formatDateTime(detail.reviewed_at) }}
                </dd>
              </div>
              <div v-if="detail.expires_at">
                <dt class="text-[11px] text-slate-500">过期时间</dt>
                <dd class="mt-0.5 tabular-nums text-slate-800">
                  {{ formatDateTime(detail.expires_at) }}
                </dd>
              </div>
            </dl>
            <div
              v-if="detail.summary || detail.submit_note"
              class="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-sm leading-relaxed text-slate-700"
            >
              <p class="text-[11px] font-medium text-slate-500">说明</p>
              <p class="mt-1 whitespace-pre-wrap">{{ detail.summary || detail.submit_note }}</p>
            </div>
            <div
              v-if="detail.review_comment"
              class="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-sm"
            >
              <p class="text-[11px] text-slate-500">审批意见</p>
              <p class="mt-1 whitespace-pre-wrap text-slate-700">{{ detail.review_comment }}</p>
            </div>
            <div
              v-if="detail.last_error"
              class="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700"
            >
              执行失败：{{ detail.last_error }}
            </div>
          </section>

          <!-- ASSET -->
          <section v-if="detail.category === 'ASSET'" class="space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h3 class="text-xs font-semibold uppercase tracking-wider text-indigo-600">
                资产影响面
              </h3>
              <span class="text-[10.5px] text-slate-500">共享资产变更会影响下列引用范围</span>
            </div>
            <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
              <div
                v-for="metric in impactMetrics"
                :key="metric.label"
                class="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2"
              >
                <p class="text-[10.5px] text-slate-500">{{ metric.label }}</p>
                <p class="mt-1 text-lg font-semibold tabular-nums text-ink">{{ metric.value }}</p>
              </div>
            </div>
            <div
              v-if="isAssetKind"
              class="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-800"
            >
              覆盖更新将保留目标既有密钥；首次新建 / 平台提升的缺密模型、底座默认停用，可在通过时可选补密。
              <span v-if="detailJson.single_active_conflict" class="ml-1 font-medium text-rose-700">
                目标作用域已存在同单活角色的活跃模型，新建项将默认停用。
              </span>
            </div>
            <details
              v-if="targetPreview && Object.keys(targetPreview).length"
              class="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-sm"
            >
              <summary class="cursor-pointer select-none text-slate-700">
                目标现有资产 Diff（{{ targetDiffRows.length }} 处变更）
              </summary>
              <div v-if="!targetDiffRows.length" class="mt-2 text-xs text-slate-500">
                与源资产一致，无字段差异。
              </div>
              <table v-else class="mt-2 w-full table-fixed text-xs">
                <thead class="text-left text-slate-500">
                  <tr>
                    <th class="w-[24%] py-1 font-medium">字段</th>
                    <th class="w-[38%] py-1 font-medium">源</th>
                    <th class="w-[38%] py-1 font-medium">目标现有</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in targetDiffRows" :key="row.key" class="border-t border-line-soft">
                    <td class="break-all py-1 font-mono">{{ row.key }}</td>
                    <td class="break-all py-1">{{ pretty(row.source) }}</td>
                    <td class="break-all py-1">{{ pretty(row.target) }}</td>
                  </tr>
                </tbody>
              </table>
            </details>
            <div v-if="variableKeys.length" class="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-sm">
              <p class="font-medium text-slate-700">环境变量键名（零明文）</p>
              <div class="mt-1.5 flex flex-wrap gap-1">
                <span
                  v-for="key in variableKeys"
                  :key="key"
                  class="inline-flex rounded-md border border-line bg-white px-2 py-0.5 text-xs text-slate-600"
                >
                  {{ key }}
                </span>
              </div>
              <p v-if="secretVariableKeys.length" class="mt-2 text-xs text-rose-700">
                敏感变量 {{ secretVariableKeys.length }} 个：{{ secretVariableKeys.join('、') }}
              </p>
            </div>
            <div
              v-if="detail.actions.includes('approve') && (isAssetModel || isTelemetry)"
              class="space-y-2 rounded-xl border border-slate-200 bg-slate-50 p-3"
            >
              <p class="text-sm font-medium text-slate-700">可选补密（仅审批通过时写入目标资产）</p>
              <template v-if="isAssetModel">
                <input
                  v-model="credentialApiKey"
                  type="password"
                  autocomplete="new-password"
                  class="input"
                  placeholder="新的 API Key（可留空）"
                />
                <input
                  v-model="credentialServePassword"
                  type="password"
                  autocomplete="new-password"
                  class="input"
                  placeholder="新的 Serve Password（可留空）"
                />
              </template>
              <template v-else>
                <textarea
                  v-model="credentialAuthConfig"
                  class="input h-24"
                  placeholder="新的鉴权配置 JSON（可留空）"
                ></textarea>
                <label class="flex items-center gap-2 text-sm">
                  <input v-model="confirmNoAuth" type="checkbox" />
                  确认该底座免鉴权，允许启用
                </label>
              </template>
            </div>
            <label
              v-if="detail.actions.includes('approve') && isAssetKind && Boolean(detailJson.target_exists)"
              class="flex items-center gap-2 text-sm"
            >
              <input v-model="overwriteExisting" type="checkbox" />
              覆盖更新目标既有共享资产
            </label>
            <details class="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-sm">
              <summary class="cursor-pointer select-none text-slate-700">查看脱敏源快照</summary>
              <pre class="mt-2 max-h-80 overflow-auto whitespace-pre-wrap text-xs">{{
                pretty(detailJson.source_preview)
              }}</pre>
            </details>
          </section>

          <!-- CASE -->
          <section v-if="detail.category === 'CASE'" class="space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h3 class="text-xs font-semibold uppercase tracking-wider text-indigo-600">
                流转信息
              </h3>
              <span class="text-[10.5px] text-slate-500">
                {{ detailJson.direction === 'QA_TO_DEV' ? 'QA → DEV 下发' : 'DEV → QA 晋级' }}
              </span>
            </div>
            <div class="flex flex-wrap gap-1.5 text-[11px]">
              <span class="inline-flex rounded-md border border-line-soft bg-white px-2 py-0.5 text-slate-700">
                方向：{{ detailJson.direction === 'QA_TO_DEV' ? 'QA → DEV 下发' : 'DEV → QA 晋级' }}
              </span>
              <span class="inline-flex rounded-md border border-line-soft bg-white px-2 py-0.5 text-slate-700">
                动作：{{ detailJson.action_type === 'UPDATE' ? '更新既有用例' : '新建用例' }}
              </span>
              <span
                v-if="detail.target_case_tier"
                class="inline-flex rounded-md border border-amber-200 bg-amber-50 px-2 py-0.5 text-amber-700"
              >
                目标层级：{{ detail.target_case_tier === 'QA_GOLDEN' ? '黄金集' : '基准集' }}
              </span>
              <span class="inline-flex rounded-md border border-line-soft bg-white px-2 py-0.5 font-mono text-slate-600">
                血缘：{{ detailJson.lineage_key ?? '—' }}
              </span>
            </div>

            <div
              v-if="detailJson.review_invalidated"
              class="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-800"
            >
              本次流转包含业务语义或契约内容变更，合入后已自动退回待评审并清空目标数据集冻结版本。
            </div>

            <div class="space-y-2 rounded-xl border border-slate-200 bg-slate-50 p-3">
              <div class="flex items-center justify-between gap-2 text-xs font-semibold text-slate-700">
                <span>门禁体检结果（{{ caseGates.length }} 道）</span>
                <span
                  class="rounded-full border px-2 py-0.5 text-[11px] font-medium"
                  :class="
                    detail.gate_report?.passed
                      ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                      : 'border-rose-200 bg-rose-50 text-rose-700'
                  "
                >
                  {{ detail.gate_report?.passed ? '门禁通过' : '门禁未通过' }}
                </span>
              </div>
              <div v-if="caseGates.length" class="grid gap-2 sm:grid-cols-2">
                <div
                  v-for="gate in caseGates"
                  :key="gate.key"
                  class="rounded-xl border bg-white px-3 py-2 text-xs"
                  :class="gate.passed ? 'border-emerald-200' : 'border-rose-200'"
                >
                  <div class="flex items-center gap-1.5 font-medium">
                    <svg
                      v-if="gate.passed"
                      class="h-3.5 w-3.5 flex-none text-emerald-600"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="2"
                      aria-hidden="true"
                    >
                      <circle cx="12" cy="12" r="9" />
                      <path stroke-linecap="round" stroke-linejoin="round" d="m8.5 12 2.5 2.5 4.5-5" />
                    </svg>
                    <svg
                      v-else
                      class="h-3.5 w-3.5 flex-none text-rose-600"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="2"
                      aria-hidden="true"
                    >
                      <circle cx="12" cy="12" r="9" />
                      <path stroke-linecap="round" d="m9 9 6 6m0-6-6 6" />
                    </svg>
                    <span :class="gate.passed ? 'text-emerald-700' : 'text-rose-700'">
                      Gate {{ gate.index }} · {{ gate.name }} · {{ gate.passed ? '通过' : '失败' }}
                    </span>
                  </div>
                  <ul
                    v-if="gate.issues?.length"
                    class="mt-1 list-disc space-y-0.5 pl-5 text-[11px] text-rose-600"
                  >
                    <li v-for="(issue, index) in gate.issues" :key="index">{{ issue }}</li>
                  </ul>
                  <ul
                    v-if="gate.warnings?.length"
                    class="mt-1 list-disc space-y-0.5 pl-5 text-[11px] text-amber-700"
                  >
                    <li v-for="(warning, index) in gate.warnings" :key="index">{{ warning }}</li>
                  </ul>
                </div>
              </div>
              <p v-else class="text-xs text-slate-500">暂无门禁明细。</p>
            </div>

            <div
              v-if="detail.target_snapshot_redacted"
              class="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-800"
            >
              目标为 QA 黄金用例且当前账号不具备 QA 用例读权，已启用黄金集盲测保护（隐藏目标快照与字段级 Diff，是否存在内容差异：{{ detail.has_diff ? '是' : '否' }}）。
            </div>
            <div
              v-else-if="detailJson.action_type === 'UPDATE'"
              class="space-y-2 rounded-xl border border-slate-200 bg-slate-50 p-3"
            >
              <div class="text-xs font-semibold text-slate-700">
                目标字段级 Diff（{{ caseDiffs.length }} 处差异）
              </div>
              <p v-if="!caseDiffs.length" class="text-xs text-slate-500">
                与目标空间当前版本完全一致。
              </p>
              <div v-else class="max-h-64 overflow-auto rounded-xl border border-line bg-white">
                <table class="w-full table-fixed text-xs">
                  <thead class="bg-slate-50 text-left text-slate-500">
                    <tr>
                      <th class="w-[24%] px-2.5 py-1.5 font-medium">字段</th>
                      <th class="w-[38%] px-2.5 py-1.5 font-medium">目标当前值</th>
                      <th class="w-[38%] px-2.5 py-1.5 font-medium">本次流转新值</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="change in caseDiffs" :key="change.path" class="border-t border-line-soft">
                      <td class="px-2.5 py-1.5 align-top">
                        <div class="font-medium text-slate-700">{{ change.label }}</div>
                        <div class="break-all font-mono text-[10px] text-slate-400">{{ change.path }}</div>
                      </td>
                      <td class="whitespace-pre-wrap break-all px-2.5 py-1.5 text-rose-700">
                        {{ pretty(change.old) }}
                      </td>
                      <td class="whitespace-pre-wrap break-all px-2.5 py-1.5 text-emerald-700">
                        {{ pretty(change.new) }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>

            <details class="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-sm">
              <summary class="cursor-pointer select-none text-slate-700">源用例不可变快照</summary>
              <pre class="mt-2 max-h-80 overflow-auto whitespace-pre-wrap text-xs">{{
                pretty(detail.source_snapshot)
              }}</pre>
            </details>

            <div class="flex items-center gap-2">
              <button class="btn-ghost btn-xs" :disabled="traceLoading" @click="loadTrace">
                {{ traceLoading ? '加载证据中…' : '查看附带执行证据' }}
              </button>
            </div>
            <div v-if="traceError" class="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
              {{ traceError }}
            </div>
            <div
              v-else-if="traceData"
              class="space-y-2 rounded-xl border border-slate-200 bg-slate-50 p-3 text-xs"
            >
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-mono text-indigo-600">Trace {{ traceData.trace_uid ?? '—' }}</span>
                <span v-if="traceData.status" class="rounded-md border border-line bg-white px-1.5 py-0.5 font-medium text-slate-700">
                  {{ traceData.status }}
                </span>
                <span
                  v-if="traceData.total_score !== null && traceData.total_score !== undefined"
                  class="text-slate-600"
                >
                  得分：{{ traceData.total_score }}
                </span>
                <span v-if="traceData.project_code" class="text-slate-500">来源：{{ traceData.project_code }}</span>
              </div>
              <p v-if="traceData.note" class="text-amber-700">{{ traceData.note }}</p>
              <p v-if="traceData.error_message" class="text-rose-700">错误：{{ traceData.error_message }}</p>
              <div
                v-for="turn in traceData.turns"
                :key="turn.turn"
                class="space-y-1 rounded-xl border border-line bg-white p-2"
              >
                <div class="font-semibold text-slate-600">第 {{ turn.turn }} 轮</div>
                <div class="text-slate-800"><span class="text-slate-500">问：</span>{{ turn.query }}</div>
                <div class="text-slate-700"><span class="text-slate-500">答：</span>{{ turn.final_answer ?? '—' }}</div>
              </div>
            </div>

            <label
              v-if="canShowPreserveGolden"
              class="flex items-start gap-2 rounded-xl border border-amber-200 bg-amber-50/70 px-3 py-2 text-xs text-amber-900"
            >
              <input
                v-model="preserveGolden"
                type="checkbox"
                class="mt-0.5"
                :disabled="detail.can_preserve_golden === false"
              />
              <span>
                保留目标 QA_GOLDEN 层级（内容变更仍会退回待评审并清空数据集冻结版本）
                <span v-if="detail.can_preserve_golden === false" class="mt-0.5 block text-rose-700">
                  当前账号缺少目标 QA 项目的 case:tier_golden 权限，合入后将回落为 QA_BASELINE。
                </span>
              </span>
            </label>
          </section>

          <!-- ACCESS -->
          <section v-if="detail.category === 'ACCESS'" class="space-y-3 text-sm">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h3 class="text-xs font-semibold uppercase tracking-wider text-indigo-600">
                成员与账号信息
              </h3>
              <span class="text-[10.5px] text-slate-500">
                {{ approvalScopeLabel(detail.target_scope) }}范围授权
              </span>
            </div>
            <dl class="grid grid-cols-2 gap-x-4 gap-y-3">
              <div>
                <dt class="text-[11px] text-slate-500">申请角色</dt>
                <dd class="mt-0.5 text-slate-800">
                  {{ detailJson.requested_role_name ?? detailJson.requested_role_code ?? '—' }}
                </dd>
              </div>
              <div>
                <dt class="text-[11px] text-slate-500">审批角色</dt>
                <dd class="mt-0.5 text-slate-800">{{ detailJson.approved_role_code ?? '—' }}</dd>
              </div>
              <div v-if="detailJson.domain_code">
                <dt class="text-[11px] text-slate-500">项目编码</dt>
                <dd class="mt-0.5 text-slate-800">{{ detailJson.domain_code }}</dd>
              </div>
              <div v-if="detailJson.domain_name">
                <dt class="text-[11px] text-slate-500">项目名称</dt>
                <dd class="mt-0.5 text-slate-800">{{ detailJson.domain_name }}</dd>
              </div>
              <div v-if="detailJson.stages">
                <dt class="text-[11px] text-slate-500">初始团队</dt>
                <dd class="mt-0.5 text-slate-800">{{ (detailJson.stages as string[]).join(' / ') }}</dd>
              </div>
              <div v-if="detailJson.email_masked">
                <dt class="text-[11px] text-slate-500">邮箱</dt>
                <dd class="mt-0.5 text-slate-800">{{ detailJson.email_masked }}</dd>
              </div>
              <div v-if="detailJson.phone_masked">
                <dt class="text-[11px] text-slate-500">手机号</dt>
                <dd class="mt-0.5 text-slate-800">{{ detailJson.phone_masked }}</dd>
              </div>
            </dl>
            <label
              v-if="detail.actions.includes('approve') && (detailJson.requested_role_id || detailJson.approved_role_id)"
              class="block"
            >
              <span class="text-[11px] text-slate-500">通过时指定角色（默认沿用申请角色）</span>
              <select v-if="roleOptions.length" v-model.number="approvedRoleId" class="input mt-1">
                <SelectButton />
                <option v-for="role in roleOptions" :key="role.id" :value="role.id">
                  {{ role.name }}（{{ role.code }}）
                </option>
              </select>
              <input
                v-else
                v-model.number="approvedRoleId"
                type="number"
                class="input mt-1"
                placeholder="role_id"
              />
            </label>
          </section>

          <section class="space-y-3">
            <h3 class="text-xs font-semibold uppercase tracking-wider text-indigo-600">
              审计时间线
            </h3>
            <ol v-if="timeline.length" class="space-y-3">
              <li
                v-for="(item, index) in timeline"
                :key="`${item.created_at}-${item.action}`"
                class="relative pl-6"
              >
                <span
                  class="absolute left-0 top-0.5 flex h-3.5 w-3.5 items-center justify-center rounded-full border"
                  :class="
                    item.success
                      ? 'border-emerald-200 bg-emerald-50'
                      : 'border-rose-200 bg-rose-50'
                  "
                  aria-hidden="true"
                >
                  <span
                    class="h-1.5 w-1.5 rounded-full"
                    :class="item.success ? 'bg-emerald-500' : 'bg-rose-500'"
                  />
                </span>
                <span
                  v-if="index < timeline.length - 1"
                  class="absolute bottom-[-14px] left-[6px] top-4 w-px bg-line"
                  aria-hidden="true"
                />
                <div class="flex flex-wrap items-baseline justify-between gap-1">
                  <span class="text-xs font-medium text-slate-800">
                    {{ approvalActionLabel(item.action) }}
                  </span>
                  <span class="text-[10.5px] tabular-nums text-slate-500">
                    {{ formatDateTime(item.created_at) }}
                  </span>
                </div>
                <p class="mt-0.5 text-[11px] text-slate-500">{{ item.actor || '系统' }}</p>
              </li>
            </ol>
            <p v-else class="mt-2 text-xs text-slate-500">暂无审计记录。</p>
          </section>

          <section v-if="hasAnyAction" class="space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h3 class="text-xs font-semibold uppercase tracking-wider text-indigo-600">
                审批意见
              </h3>
              <span class="text-[10.5px] text-slate-500">拒绝与退回修改必填</span>
            </div>
            <textarea
              id="approval-comment"
              ref="commentRef"
              v-model="comment"
              class="input h-24 resize-y"
              aria-label="审批意见"
              placeholder="审批意见 / 拒绝原因 / 退回意见"
            ></textarea>
          </section>
        </div>
      </div>

      <footer
        v-if="detail"
        class="flex items-center justify-between gap-2 border-t border-slate-200 px-5 py-3"
      >
        <p class="text-[11px] text-slate-500">
          {{
            hasAnyAction
              ? '通过后立即执行合入/授权；拒绝与退回修改必须填写意见。'
              : '当前状态下没有可执行的审批操作。'
          }}
        </p>
        <div class="flex flex-wrap justify-end gap-2">
          <template v-if="hasAnyAction">
            <button
              v-if="detail.actions.includes('withdraw')"
              class="btn-ghost"
              :disabled="submitting"
              @click="act('withdraw')"
            >
              撤回
            </button>
            <button
              v-if="canRequestChanges"
              class="btn-ghost"
              :disabled="submitting"
              @click="act('request_changes')"
            >
              退回修改
            </button>
            <button
              v-if="detail.actions.includes('reject')"
              class="btn-danger"
              :disabled="submitting"
              @click="act('reject')"
            >
              拒绝
            </button>
            <button
              v-if="detail.actions.includes('approve')"
              class="btn-primary"
              :disabled="submitting"
              @click="act('approve')"
            >
              {{ confirmingApprove ? '二次确认：通过并执行' : '通过' }}
            </button>
            <button
              v-if="detail.actions.includes('resubmit')"
              class="btn-primary"
              :disabled="submitting"
              @click="act('resubmit')"
            >
              重新提交
            </button>
          </template>
          <button v-else class="btn-ghost" @click="close">关闭</button>
        </div>
      </footer>
    </aside>
  </div>
</template>

<style scoped>
.approval-overlay {
  animation: approval-fade-in 0.18s ease-out;
}

.approval-panel {
  animation: approval-slide-in 0.3s cubic-bezier(0.22, 0.68, 0, 1);
}

@keyframes approval-fade-in {
  from {
    opacity: 0;
  }
  to {
    opacity: 1;
  }
}

@keyframes approval-slide-in {
  from {
    transform: translateX(100%);
    opacity: 0.6;
  }
  to {
    transform: translateX(0);
    opacity: 1;
  }
}

@media (prefers-reduced-motion: reduce) {
  .approval-overlay {
    animation-duration: 0.14s !important;
  }

  .approval-panel {
    animation: approval-fade-in 0.14s ease-out !important;
  }
}
</style>
