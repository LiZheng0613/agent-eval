<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '../../api'
import { onboardingApi } from '../../api/onboarding'
import type { ApprovalDetail, WorkspaceRole } from '../../types'
import { errorMessage } from '../../utils/errors'
import { formatDateTime } from '../../utils/format'
import { useToastStore } from '../../stores/toast'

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
const traceText = ref('')
const traceLoading = ref(false)

const KIND_META: Record<string, string> = {
  ASSET_PUBLISH: '共享资产发布',
  ASSET_PROMOTE_PLATFORM: '平台共享提升',
  ENV_SHARE_IN_PROJECT: '环境转共享',
  CASE_PROMOTION: '用例晋级',
  CASE_TRANSFER: '用例下发',
  JOIN_PROJECT: '项目入组',
  UPGRADE_PROJECT_ROLE: '项目角色升级',
  JOIN_DOMAIN: '业务域加入',
  UPGRADE_DOMAIN_ROLE: '业务域角色升级',
  DOMAIN_REGISTRATION: '新业务域注册',
  USER_REGISTRATION: '用户注册待审',
}

const detailJson = computed<Record<string, unknown>>(() => detail.value?.detail_json ?? {})
const impact = computed<Record<string, unknown>>(
  () => (detailJson.value.impact_snapshot as Record<string, unknown>) ?? {},
)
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

async function loadRoles(): Promise<void> {
  if (!isAccessRoleAdjustment.value) {
    roleOptions.value = []
    return
  }
  try {
    roleOptions.value = await onboardingApi.roles(roleScope.value)
  } catch {
    roleOptions.value = []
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
  if (!props.open || !props.approvalId) return
  loading.value = true
  confirmingApprove.value = false
  traceText.value = ''
  resetCredentialFields()
  try {
    const row = await api.approvals.detail(props.approvalId)
    detail.value = row
    comment.value = ''
    const approved = row.detail_json?.approved_role_id
    approvedRoleId.value = typeof approved === 'number' ? approved : null
    preserveGolden.value = Boolean(row.detail_json?.preserve_golden)
    overwriteExisting.value = Boolean(row.detail_json?.overwrite_existing)
    await loadRoles()
  } catch (exc) {
    detail.value = null
    toast.error(errorMessage(exc, '加载审批详情失败'))
  } finally {
    loading.value = false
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

function close(): void {
  resetCredentialFields()
  comment.value = ''
  confirmingApprove.value = false
  traceText.value = ''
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

async function act(kind: 'approve' | 'reject' | 'request_changes' | 'withdraw' | 'resubmit'): Promise<void> {
  if (!detail.value) return
  if (kind === 'approve' && !confirmingApprove.value) {
    confirmingApprove.value = true
    return
  }
  if ((kind === 'reject' || kind === 'request_changes') && !comment.value.trim()) {
    toast.error(kind === 'reject' ? '拒绝必须填写原因' : '退回修改必须填写意见')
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
  if (!detail.value) return
  traceLoading.value = true
  try {
    traceText.value = pretty(await api.approvals.evidenceTrace(detail.value.id))
  } catch (exc) {
    traceText.value = errorMessage(exc, '加载执行证据失败')
  } finally {
    traceLoading.value = false
  }
}
</script>

<template>
  <div v-if="open" class="fixed inset-0 z-40 flex justify-end bg-slate-900/30" @click.self="close">
    <aside class="h-full w-full max-w-3xl overflow-y-auto bg-white shadow-xl">
      <header class="sticky top-0 z-10 flex items-start justify-between border-b border-slate-200 bg-white px-5 py-4">
        <div>
          <div class="text-xs text-slate-500">审批单 #{{ approvalId }}</div>
          <h2 class="text-lg font-semibold text-slate-900">
            {{ detail ? KIND_META[detail.kind] ?? detail.kind : '加载中…' }}
          </h2>
          <div v-if="detail" class="mt-1 text-sm text-slate-500">{{ detail.title }}</div>
        </div>
        <button class="btn-ghost" @click="close">关闭</button>
      </header>

      <div v-if="loading" class="p-6 text-sm text-slate-500">加载中…</div>
      <div v-else-if="!detail" class="p-6 text-sm text-slate-500">审批单不存在或无权查看。</div>
      <div v-else class="space-y-5 p-5">
        <section class="grid grid-cols-2 gap-3 text-sm">
          <div><span class="text-slate-500">申请人</span><div>{{ detail.requested_by_name }}</div></div>
          <div><span class="text-slate-500">状态</span><div>{{ detail.status }}</div></div>
          <div><span class="text-slate-500">目标作用域</span><div>{{ detail.target_scope }}</div></div>
          <div><span class="text-slate-500">提交时间</span><div>{{ formatDateTime(detail.created_at) }}</div></div>
          <div class="col-span-2">
            <span class="text-slate-500">说明</span>
            <div class="whitespace-pre-wrap">{{ detail.summary || detail.submit_note || '—' }}</div>
          </div>
          <div v-if="detail.review_comment" class="col-span-2 rounded bg-slate-50 p-3">
            <div class="text-slate-500">审批意见</div>
            <div>{{ detail.review_comment }}</div>
          </div>
          <div v-if="detail.last_error" class="col-span-2 rounded bg-rose-50 p-3 text-rose-700">
            <div>执行失败：{{ detail.last_error }}</div>
          </div>
        </section>

        <!-- ASSET -->
        <section v-if="detail.category === 'ASSET'" class="space-y-3">
          <h3 class="text-sm font-semibold text-slate-800">资产影响面</h3>
          <div class="grid grid-cols-2 gap-2 text-sm md:grid-cols-4">
            <div class="card p-3"><div class="text-slate-500">总引用</div><div>{{ impact.total ?? '—' }}</div></div>
            <div class="card p-3"><div class="text-slate-500">DEV 用例</div><div>{{ impact.dev_cases ?? '—' }}</div></div>
            <div class="card p-3"><div class="text-slate-500">QA 用例</div><div>{{ impact.qa_cases ?? '—' }}</div></div>
            <div class="card p-3"><div class="text-slate-500">QA 黄金集</div><div>{{ impact.qa_golden_cases ?? '—' }}</div></div>
          </div>
          <div v-if="isAssetKind" class="rounded bg-amber-50 p-3 text-sm text-amber-800">
            覆盖更新将保留目标既有密钥；首次新建 / 平台提升的缺密模型、底座默认停用，可在通过时可选补密。
            <span v-if="detailJson.single_active_conflict" class="ml-1 font-medium text-rose-700">
              目标作用域已存在同单活角色的活跃模型，新建项将默认停用。
            </span>
          </div>
          <details v-if="targetPreview && Object.keys(targetPreview).length" class="rounded bg-slate-50 p-3 text-sm">
            <summary class="cursor-pointer text-slate-700">
              目标现有资产 Diff（{{ targetDiffRows.length }} 处变更）
            </summary>
            <div v-if="!targetDiffRows.length" class="mt-2 text-xs text-slate-500">与源资产一致，无字段差异。</div>
            <table v-else class="mt-2 w-full text-xs">
              <thead class="text-left text-slate-500">
                <tr><th class="py-1">字段</th><th class="py-1">源</th><th class="py-1">目标现有</th></tr>
              </thead>
              <tbody>
                <tr v-for="row in targetDiffRows" :key="row.key" class="border-t border-slate-200">
                  <td class="py-1 font-mono">{{ row.key }}</td>
                  <td class="max-w-[220px] break-all py-1">{{ pretty(row.source) }}</td>
                  <td class="max-w-[220px] break-all py-1">{{ pretty(row.target) }}</td>
                </tr>
              </tbody>
            </table>
          </details>
          <div v-if="variableKeys.length" class="rounded bg-slate-50 p-3 text-sm">
            <div class="font-medium text-slate-700">环境变量键名（零明文）</div>
            <div class="mt-1 flex flex-wrap gap-1">
              <span v-for="key in variableKeys" :key="key" class="rounded bg-white px-2 py-0.5 text-xs">{{ key }}</span>
            </div>
            <div v-if="secretVariableKeys.length" class="mt-2 text-rose-700">
              敏感变量 {{ secretVariableKeys.length }} 个：{{ secretVariableKeys.join('、') }}
            </div>
          </div>
          <div v-if="detail.actions.includes('approve') && (isAssetModel || isTelemetry)" class="space-y-2 rounded border border-slate-200 p-3">
            <div class="text-sm font-medium text-slate-700">可选补密（仅审批通过时写入目标资产）</div>
            <template v-if="isAssetModel">
              <input v-model="credentialApiKey" type="password" autocomplete="new-password" class="input" placeholder="新的 API Key（可留空）" />
              <input v-model="credentialServePassword" type="password" autocomplete="new-password" class="input" placeholder="新的 Serve Password（可留空）" />
            </template>
            <template v-else>
              <textarea v-model="credentialAuthConfig" class="input h-24" placeholder='新的鉴权配置 JSON（可留空）'></textarea>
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
          <details class="rounded bg-slate-50 p-3 text-sm">
            <summary class="cursor-pointer text-slate-700">查看脱敏源快照</summary>
            <pre class="mt-2 max-h-80 overflow-auto whitespace-pre-wrap text-xs">{{ pretty(detailJson.source_preview) }}</pre>
          </details>
        </section>

        <!-- CASE -->
        <section v-if="detail.category === 'CASE'" class="space-y-3">
          <div class="flex flex-wrap gap-2 text-sm">
            <span class="rounded bg-slate-100 px-2 py-0.5">方向：{{ detailJson.direction ?? '—' }}</span>
            <span class="rounded bg-slate-100 px-2 py-0.5">动作：{{ detailJson.action_type ?? '—' }}</span>
            <span class="rounded bg-slate-100 px-2 py-0.5">血缘：{{ detailJson.lineage_key ?? '—' }}</span>
          </div>
          <details open class="rounded bg-slate-50 p-3 text-sm">
            <summary class="cursor-pointer text-slate-700">四道门禁报告</summary>
            <pre class="mt-2 max-h-80 overflow-auto whitespace-pre-wrap text-xs">{{ pretty(detail.gate_report) }}</pre>
          </details>
          <details class="rounded bg-slate-50 p-3 text-sm">
            <summary class="cursor-pointer text-slate-700">源用例不可变快照</summary>
            <pre class="mt-2 max-h-80 overflow-auto whitespace-pre-wrap text-xs">{{ pretty(detail.source_snapshot) }}</pre>
          </details>
          <div class="flex items-center gap-2">
            <button class="btn-ghost" :disabled="traceLoading" @click="loadTrace">查看附带执行证据</button>
          </div>
          <pre v-if="traceText" class="max-h-80 overflow-auto whitespace-pre-wrap rounded bg-slate-900 p-3 text-xs text-slate-100">{{ traceText }}</pre>
          <label
            v-if="detail.actions.includes('approve') && detailJson.action_type === 'UPDATE' && detailJson.direction === 'DEV_TO_QA'"
            class="flex items-center gap-2 text-sm"
          >
            <input v-model="preserveGolden" type="checkbox" />
            保留目标 QA_GOLDEN（需 case:tier_golden）
          </label>
        </section>

        <!-- ACCESS -->
        <section v-if="detail.category === 'ACCESS'" class="space-y-3 text-sm">
          <div class="grid grid-cols-2 gap-3">
            <div><span class="text-slate-500">申请角色</span><div>{{ detailJson.requested_role_name ?? detailJson.requested_role_code ?? '—' }}</div></div>
            <div><span class="text-slate-500">审批角色</span><div>{{ detailJson.approved_role_code ?? '—' }}</div></div>
            <div v-if="detailJson.domain_code"><span class="text-slate-500">业务域编码</span><div>{{ detailJson.domain_code }}</div></div>
            <div v-if="detailJson.domain_name"><span class="text-slate-500">业务域名称</span><div>{{ detailJson.domain_name }}</div></div>
            <div v-if="detailJson.stages"><span class="text-slate-500">阶段</span><div>{{ (detailJson.stages as string[]).join(' / ') }}</div></div>
            <div v-if="detailJson.email_masked"><span class="text-slate-500">邮箱</span><div>{{ detailJson.email_masked }}</div></div>
            <div v-if="detailJson.phone_masked"><span class="text-slate-500">手机号</span><div>{{ detailJson.phone_masked }}</div></div>
          </div>
          <label v-if="detail.actions.includes('approve') && (detailJson.requested_role_id || detailJson.approved_role_id)" class="block">
            <span class="text-slate-500">通过时指定角色（默认沿用申请角色）</span>
            <select v-if="roleOptions.length" v-model.number="approvedRoleId" class="input mt-1">
              <option v-for="role in roleOptions" :key="role.id" :value="role.id">
                {{ role.name }}（{{ role.code }}）
              </option>
            </select>
            <input v-else v-model.number="approvedRoleId" type="number" class="input mt-1" placeholder="role_id" />
          </label>
        </section>

        <section class="space-y-2 border-t border-slate-200 pt-4">
          <textarea
            v-if="detail.actions.some((a: string) => ['approve', 'reject', 'request_changes', 'withdraw', 'resubmit'].includes(a))"
            v-model="comment"
            class="input h-24"
            placeholder="审批意见 / 拒绝原因 / 退回意见（拒绝与退回必填）"
          ></textarea>
          <div class="flex flex-wrap gap-2">
            <button
              v-if="detail.actions.includes('approve')"
              class="btn-primary"
              :disabled="submitting"
              @click="act('approve')"
            >
              {{ confirmingApprove ? '二次确认：通过并执行' : '通过' }}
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
              v-if="canRequestChanges"
              class="btn-ghost"
              :disabled="submitting"
              @click="act('request_changes')"
            >
              退回修改
            </button>
            <button
              v-if="detail.actions.includes('withdraw')"
              class="btn-ghost"
              :disabled="submitting"
              @click="act('withdraw')"
            >
              撤回
            </button>
            <button
              v-if="detail.actions.includes('resubmit')"
              class="btn-primary"
              :disabled="submitting"
              @click="act('resubmit')"
            >
              重新提交
            </button>
          </div>
        </section>

        <section class="border-t border-slate-200 pt-4">
          <h3 class="mb-2 text-sm font-semibold text-slate-800">审计时间线</h3>
          <ul class="space-y-2 text-xs text-slate-600">
            <li v-for="item in detail.timeline" :key="`${item.created_at}-${item.action}`" class="rounded bg-slate-50 p-2">
              <div class="flex justify-between">
                <span class="font-medium">{{ item.action }}</span>
                <span>{{ formatDateTime(item.created_at) }}</span>
              </div>
              <div>{{ item.actor }}</div>
            </li>
          </ul>
        </section>
      </div>
    </aside>
  </div>
</template>
