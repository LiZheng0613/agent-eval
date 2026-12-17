<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { api } from '../../api'
import { onboardingApi } from '../../api/onboarding'
import RowActions from '../../components/RowActions.vue'
import PaginationBar from '../../components/PaginationBar.vue'
import type { RowActionItem } from '../../components/RowActions.vue'
import BaseModal from '../../components/BaseModal.vue'
import EmptyState from '../../components/EmptyState.vue'
import ScopeBadge from '../../components/ScopeBadge.vue'
import ScopeSelect from '../../components/ScopeSelect.vue'
import TemplateVariableTips from '../../components/TemplateVariableTips.vue'
import {
  buildTelemetryCollectorGroups,
  insertTemplateSnippet,
} from '../../utils/templateVariables'
import type {
  AssetImpact,
  AssetScope,
  TelemetryProvider,
  TelemetryProviderPayload,
  TelemetryProviderType,
} from '../../types'
import { usePermissions } from '../../composables/usePermissions'
import { useConfirm } from '../../composables/useConfirm'
import { useAuthStore } from '../../stores/auth'
import { useToastStore } from '../../stores/toast'
import { useWorkspaceStore } from '../../stores/workspace'
import { errorMessage } from '../../utils/errors'
import { readPageSize, savePageSize } from '../../utils/pagination'
import SelectButton from '../../components/SelectButton.vue'

const auth = useAuthStore()
const workspace = useWorkspaceStore()
const toast = useToastStore()
const { canInProject } = usePermissions()
const confirm = useConfirm()

const providers = ref<TelemetryProvider[]>([])
const providerTypes = ref<TelemetryProviderType[]>([])
const pendingProviderIds = ref<Record<number, boolean>>({})
/** 底座列表服务端分页。 */
const PAGE_SIZE_OPTIONS = [20, 50, 100]
const page = ref(1)
const pageSize = ref(readPageSize('settings.telemetry.pageSize', 20, PAGE_SIZE_OPTIONS))
const total = ref(0)
const loading = ref(false)
const saving = ref(false)
const probingId = ref<number | null>(null)
const draftProbing = ref(false)
const draftProbeResult = ref<{ ok: boolean; message: string } | null>(null)
const probeResult = ref<Record<number, { ok: boolean; message: string }>>({})
const modalOpen = ref(false)
const editing = ref<TelemetryProvider | null>(null)
const clearAuthOnSave = ref(false)
const impactOpen = ref(false)
const impactTarget = ref<TelemetryProvider | null>(null)
const impactData = ref<AssetImpact | null>(null)

const form = reactive({
  code: '',
  name: '',
  scope: 'STAGE' as AssetScope,
  provider_type: 'GENERIC_HTTP',
  base_url: '',
  sync_timeout_seconds: 3,
  max_concurrency: 20,
  async_retry_delays: '5,15,45,120',
  auth_config: '',
  collector_config: '',
  is_active: true,
})

const canWrite = computed(() => canInProject('environment:write'))
const canProbeProvider = computed(() => canInProject('environment:secret_read'))
const canManageDomain = computed(
  () => auth.isAdmin || Boolean(workspace.currentProject?.can_manage_domain) || canInProject('domain:asset_write'),
)

function pretty(value: unknown): string {
  if (value === null || value === undefined) return ''
  return JSON.stringify(value, null, 2)
}

function providerTypeName(code: string): string {
  return providerTypes.value.find((item) => item.provider_type === code)?.display_name ?? code
}

async function loadPendingMap(): Promise<void> {
  if (!providers.value.length) {
    pendingProviderIds.value = {}
    return
  }
  try {
    const data = await api.approvals.pendingMap(
      'telemetry_provider',
      providers.value.map((item) => item.id),
    )
    const next: Record<number, boolean> = {}
    for (const key of Object.keys(data.items)) next[Number(key)] = true
    pendingProviderIds.value = next
  } catch {
    pendingProviderIds.value = {}
  }
}

async function load(): Promise<void> {
  loading.value = true
  try {
    const [pageData, types] = await Promise.all([
      api.telemetryProviders.list({
        page: page.value,
        page_size: pageSize.value,
        include_deprecated: true,
      }),
      api.telemetryProviders.types().catch(() => [] as TelemetryProviderType[]),
    ])
    providers.value = pageData.items
    total.value = pageData.total
    // 删除 / 下线后当前页可能越界，回退到最后一页再取一次。
    if (pageData.items.length === 0 && page.value > 1) {
      page.value -= 1
      return await load()
    }
    providerTypes.value = types
    await loadPendingMap()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

function goPage(next: number): void {
  const pageCount = Math.max(1, Math.ceil(total.value / pageSize.value))
  if (next < 1 || next > pageCount || next === page.value) return
  page.value = next
  void load()
}

function changePageSize(next: number): void {
  if (next === pageSize.value) return
  pageSize.value = next
  savePageSize('settings.telemetry.pageSize', next)
  page.value = 1
  void load()
}

function openCreate(): void {
  editing.value = null
  draftProbeResult.value = null
  Object.assign(form, {
    code: '',
    name: '',
    scope: 'STAGE',
    provider_type: providerTypes.value[0]?.provider_type ?? 'GENERIC_HTTP',
    base_url: '',
    sync_timeout_seconds: 3,
    max_concurrency: 20,
    async_retry_delays: '5,15,45,120',
    auth_config: '',
    collector_config: '',
    is_active: true,
  })
  clearAuthOnSave.value = false
  modalOpen.value = true
}

function openEdit(provider: TelemetryProvider): void {
  editing.value = provider
  draftProbeResult.value = null
  Object.assign(form, {
    code: provider.code,
    name: provider.name,
    scope: provider.scope_type,
    provider_type: provider.provider_type,
    base_url: provider.base_url,
    sync_timeout_seconds: provider.sync_timeout_seconds,
    max_concurrency: provider.max_concurrency ?? 20,
    async_retry_delays: (provider.async_retry_delays ?? [5, 15, 45, 120]).join(','),
    auth_config: provider.auth_config ? pretty(provider.auth_config) : '',
    collector_config: pretty(provider.collector_config),
    is_active: provider.is_active,
  })
  clearAuthOnSave.value = false
  modalOpen.value = true
}

function parseJson(text: string, label: string): Record<string, unknown> | null {
  const trimmed = text.trim()
  if (!trimmed) return null
  try {
    const value = JSON.parse(trimmed)
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      throw new Error('必须是 JSON 对象')
    }
    return value as Record<string, unknown>
  } catch (exc) {
    throw new Error(`${label} JSON 格式错误：${exc instanceof Error ? exc.message : String(exc)}`)
  }
}

async function probeDraft(): Promise<void> {
  if (!form.base_url.trim()) {
    toast.error('请先填写服务地址')
    return
  }
  let authConfig: Record<string, unknown> | null = null
  try {
    authConfig = parseJson(form.auth_config, '鉴权配置')
  } catch (exc) {
    toast.error(errorMessage(exc))
    return
  }
  draftProbing.value = true
  draftProbeResult.value = null
  try {
    const result = await api.telemetryProviders.probe({
      provider_type: form.provider_type,
      base_url: form.base_url.trim(),
      auth_config: authConfig,
    })
    draftProbeResult.value = result
    if (result.ok) toast.success(`连通性探活正常：${result.message}`)
    else toast.error(`连通性探活异常：${result.message}`)
  } catch (exc) {
    const msg = errorMessage(exc)
    draftProbeResult.value = { ok: false, message: msg }
    toast.error(msg)
  } finally {
    draftProbing.value = false
  }
}

const telemetryCollectorGroups = buildTelemetryCollectorGroups()
const collectorTextareaRef = ref<HTMLTextAreaElement | null>(null)

function insertIntoCollectorConfig(snippet: string): void {
  const el = collectorTextareaRef.value
  const { value, cursor } = insertTemplateSnippet(el, form.collector_config, snippet)
  form.collector_config = value
  requestAnimationFrame(() => {
    if (!el) return
    el.focus()
    el.setSelectionRange(cursor, cursor)
  })
}

async function save(): Promise<void> {
  if (!form.code.trim() || !form.name.trim() || !form.base_url.trim()) {
    toast.error('请填写编码、名称与服务地址')
    return
  }
  let authConfig: Record<string, unknown> | null = null
  let collectorConfig: Record<string, unknown> | null = null
  let delays: number[] = []
  try {
    authConfig = parseJson(form.auth_config, '鉴权配置')
    collectorConfig = parseJson(form.collector_config, '采集管线配置')
    delays = form.async_retry_delays
      .split(',')
      .map((item) => Number(item.trim()))
      .filter((item) => Number.isFinite(item) && item > 0)
  } catch (exc) {
    toast.error(errorMessage(exc))
    return
  }
  const maxConcurrency = Number(form.max_concurrency)
  if (!Number.isInteger(maxConcurrency) || maxConcurrency < 1 || maxConcurrency > 1000) {
    toast.error('并发上限需为 1–1000 的整数')
    return
  }
  const payload: TelemetryProviderPayload = {
    name: form.name.trim(),
    provider_type: form.provider_type,
    base_url: form.base_url.trim(),
    sync_timeout_seconds: Number(form.sync_timeout_seconds) || 3,
    max_concurrency: maxConcurrency,
    async_retry_delays: delays.length ? delays : [5, 15, 45, 120],
    collector_config: collectorConfig,
    is_active: form.is_active,
  }
  if (clearAuthOnSave.value) {
    payload.auth_config = {}
  } else if (authConfig !== null || !editing.value) {
    payload.auth_config = authConfig
  }
  saving.value = true
  try {
    if (editing.value) {
      await api.telemetryProviders.update(editing.value.id, payload)
      toast.success('底座已更新')
    } else {
      await api.telemetryProviders.create({
        ...payload,
        code: form.code.trim(),
        scope: form.scope,
      })
      toast.success('底座已创建')
    }
    modalOpen.value = false
    // 新建底座后回到第一页，确保新记录可见（编辑保存则停留在当前页）。
    if (!editing.value) page.value = 1
    await load()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function probe(provider: TelemetryProvider): Promise<void> {
  probingId.value = provider.id
  try {
    const result = await api.telemetryProviders.probeSaved(provider.id)
    probeResult.value = { ...probeResult.value, [provider.id]: result }
    if (result.ok) toast.success(`${provider.code}：${result.message}`)
    else toast.error(`${provider.code}：${result.message}`)
  } catch (exc) {
    probeResult.value = {
      ...probeResult.value,
      [provider.id]: { ok: false, message: errorMessage(exc) },
    }
  } finally {
    probingId.value = null
  }
}

async function showImpact(provider: TelemetryProvider): Promise<void> {
  try {
    impactTarget.value = provider
    impactData.value = await onboardingApi.assets.impact('telemetry-providers', provider.id)
    impactOpen.value = true
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function forkProvider(provider: TelemetryProvider): Promise<void> {
  try {
    await onboardingApi.assets.fork('telemetry-providers', provider.id, {})
    toast.success(`已复制到本团队独立使用（源：${provider.code}）`)
    await load()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function syncUpstream(provider: TelemetryProvider): Promise<void> {
  try {
    await onboardingApi.assets.syncUpstream('telemetry-providers', provider.id)
    toast.success('已同步共享源的最新配置')
    await load()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function publishDomain(provider: TelemetryProvider): Promise<void> {
  if (
    !(await confirm({
      title: '共享到项目',
      message: `确认将底座「${provider.name}」共享给当前项目（DEV/QA 团队共用）？`,
      detail: '覆盖更新会保留目标既有 auth_config；缺密且未确认免鉴权时默认停用。',
      confirmText: '确认共享',
    }))
  ) {
    return
  }
  try {
    await onboardingApi.assets.publish('telemetry-providers', provider.id, false)
    toast.success('已共享到项目')
    await load()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function requestPublish(provider: TelemetryProvider): Promise<void> {
  if (
    !(await confirm({
      title: '申请项目共享',
      message: `确认提交底座「${provider.name}」的项目共享申请？`,
      detail: '审批通过前不会改变线上共享底座，可在审批中心撤回。',
      confirmText: '提交申请',
    }))
  ) {
    return
  }
  try {
    await onboardingApi.assets.requestPublish('telemetry-providers', provider.id)
    toast.success('已提交项目共享审批申请')
    await loadPendingMap()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function promotePlatform(provider: TelemetryProvider): Promise<void> {
  if (
    !(await confirm({
      title: '共享到平台',
      message: `确认将底座「${provider.name}」共享到平台？`,
      detail: '仅系统管理员可执行；源鉴权配置会被剥离，缺密时默认停用。',
      confirmText: '确认共享',
    }))
  ) {
    return
  }
  try {
    await onboardingApi.assets.promotePlatform('telemetry-providers', provider.id)
    toast.success('已共享到平台')
    await load()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function deprecateProvider(provider: TelemetryProvider): Promise<void> {
  if (
    !(await confirm({
      title: '下线外部观测底座',
      message: `确认下线底座「${provider.name}」？下线后新环境将不可再选择该底座。`,
      confirmText: '确认下线',
    }))
  ) {
    return
  }
  try {
    await onboardingApi.assets.deprecate('telemetry-providers', provider.id)
    toast.success('底座已下线')
    await load()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function remove(provider: TelemetryProvider): Promise<void> {
  if (
    !(await confirm({
      title: '删除外部观测底座',
      message: `确认删除底座 ${provider.code}？已绑定环境需先解绑。`,
      confirmText: '确认删除',
      icon: 'trash',
    }))
  ) {
    return
  }
  try {
    await api.telemetryProviders.remove(provider.id)
    toast.success('底座已删除')
    await load()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function providerRowActions(provider: TelemetryProvider): RowActionItem[] {
  const items: RowActionItem[] = []
  items.push({
    key: 'probe',
    label: probingId.value === provider.id ? '探活中…' : '探活',
    tone: 'primary',
    disabled: !canProbeProvider.value || probingId.value === provider.id,
    title: canProbeProvider.value ? '' : '缺少密钥读取权限，无法探活已保存底座',
    onSelect: () => void probe(provider),
  })
  if (canWrite.value) {
    items.push({
      key: 'edit',
      label: '编辑',
      onSelect: () => openEdit(provider),
    })
  }
  items.push({
    key: 'impact',
    label: '引用情况',
    title: '查看当前在 DEV / QA 团队引用该观测底座的用例数量',
    onSelect: () => void showImpact(provider),
  })
  const shareItems: RowActionItem[] = []
  if (canWrite.value && provider.scope_type !== 'STAGE') {
    shareItems.push({
      key: 'fork',
      label: '复制到本团队',
      title: '从共享底座复制一份到当前团队独立使用',
      onSelect: () => void forkProvider(provider),
    })
  }
  if (canWrite.value && provider.scope_type === 'STAGE') {
    shareItems.push({
      key: 'sync',
      label: '同步更新',
      title: '拉取源共享底座的最新配置更新到当前副本',
      onSelect: () => void syncUpstream(provider),
    })
  }
  if (canWrite.value && provider.scope_type === 'STAGE') {
    if (pendingProviderIds.value[provider.id]) {
      items.push({
        key: 'pending',
        label: '审批中',
        title: '审批中，不可重复申请',
        disabled: true,
        onSelect: () => undefined,
      })
    } else if (canManageDomain.value) {
      shareItems.push({
        key: 'publish',
        label: '共享到项目',
        title: '发布为项目共享底座，供同项目其他团队复用',
        onSelect: () => void publishDomain(provider),
      })
    } else {
      shareItems.push({
        key: 'request-publish',
        label: '申请项目共享',
        title: '提交项目共享审批，由项目负责人审核',
        onSelect: () => void requestPublish(provider),
      })
    }
  }
  if (auth.isAdmin && provider.scope_type === 'DOMAIN') {
    shareItems.push({
      key: 'promote',
      label: '共享到平台',
      title: '仅系统管理员可将项目底座共享到平台',
      onSelect: () => void promotePlatform(provider),
    })
  }
  if (shareItems.length) {
    shareItems[0].dividerBefore = true
    items.push(...shareItems)
  }
  if (canWrite.value) {
    items.push({
      key: 'deprecate',
      label: '下线停用',
      title: '标记为已下线停用，新环境不可再选',
      dividerBefore: true,
      onSelect: () => void deprecateProvider(provider),
    })
    items.push({
      key: 'remove',
      label: '删除',
      danger: true,
      onSelect: () => void remove(provider),
    })
  }
  return items
}

defineExpose({ openCreate })
onMounted(load)
</script>

<template>
  <div class="card overflow-hidden">
    <div class="flex flex-wrap items-center justify-between gap-3 border-b border-line-soft px-5 py-3.5">
      <div>
        <p class="panel-title">外部观测底座</p>
        <p class="mt-0.5 text-xs text-slate-500">
          托管外部观测平台地址、鉴权与采集管线，环境绑定后自动回填深层调用链。
        </p>
      </div>
      <button v-if="canWrite" class="btn-primary btn-xs" @click="openCreate">＋ 新建底座</button>
    </div>

    <div v-if="loading" class="p-8 text-center text-xs text-slate-500">加载中…</div>
    <EmptyState
      v-else-if="!providers.length"
      title="尚未配置外部观测底座"
      description="新建底座后即可在执行环境中绑定，用于采集模型思考与底层查询轨道。"
    />
    <div v-else class="overflow-x-auto">
      <table class="table-shell min-w-[720px]">
        <thead>
          <tr>
            <th class="th w-[20%]">编码 / 名称</th>
            <th class="th w-[10%]">作用域</th>
            <th class="th w-[14%]">插件类型</th>
            <th class="th w-[22%]">服务地址</th>
            <th class="th w-[12%]">状态</th>
            <th class="th w-[12%]">探活</th>
            <th class="th w-[10%] text-right">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="provider in providers" :key="provider.id">
            <td class="td">
              <p class="text-xs font-semibold text-ink">{{ provider.name }}</p>
              <p class="font-mono text-[11px] text-slate-500">{{ provider.code }}</p>
            </td>
            <td class="td">
              <ScopeBadge :scope="provider.scope_type" />
            </td>
            <td class="td text-xs text-slate-600">
              {{ providerTypeName(provider.provider_type) }}
              <p class="mt-0.5 text-[11px] text-slate-500">并发 {{ provider.max_concurrency }}</p>
            </td>
            <td class="td truncate font-mono text-xs text-slate-600" :title="provider.base_url">
              {{ provider.base_url }}
            </td>
            <td class="td">
              <div class="flex flex-wrap items-center gap-1">
                <span
                  class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium"
                  :class="provider.is_active ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'"
                >
                  {{ provider.is_active ? '启用' : '停用' }}
                </span>
                <span
                  v-if="provider.deprecated_at"
                  class="rounded-full bg-rose-50 px-1.5 py-0.5 text-[10px] font-medium text-rose-700"
                  title="已下线停用；在编辑弹窗勾选「启用此底座」并保存可恢复"
                >
                  已下线
                </span>
                <span
                  v-else-if="
                    provider.scope_type !== 'STAGE' &&
                    !provider.is_active &&
                    (!provider.auth_config || Object.keys(provider.auth_config).length === 0)
                  "
                  class="rounded-full bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700"
                  title="共享底座未携带原鉴权凭据，请编辑补充鉴权并勾选启用"
                >
                  待补鉴权
                </span>
              </div>
            </td>
            <td class="td text-xs">
              <span
                v-if="probeResult[provider.id]"
                :class="probeResult[provider.id].ok ? 'text-emerald-600' : 'text-rose-600'"
                :title="probeResult[provider.id].message"
              >
                {{ probeResult[provider.id].ok ? '正常' : '异常' }}
              </span>
              <span v-else class="text-slate-400">—</span>
            </td>
            <td class="td whitespace-nowrap text-right">
              <RowActions :items="providerRowActions(provider)" />
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <PaginationBar
      :total="total"
      :page="page"
      :page-size="pageSize"
      :page-size-options="PAGE_SIZE_OPTIONS"
      :loading="loading"
      unit="个底座"
      @update:page="goPage"
      @update:page-size="changePageSize"
    />

    <BaseModal v-model="modalOpen" :title="editing ? `编辑底座 · ${editing.code}` : '新建外部观测底座'" width="lg">
      <div class="grid gap-3.5">
        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">底座编码</label>
            <input v-model="form.code" class="input font-mono" :disabled="Boolean(editing)" placeholder="gde-qa-cluster" />
          </div>
          <div>
            <label class="label">底座名称</label>
            <input v-model="form.name" class="input" placeholder="QA 观测底座" />
          </div>
        </div>
        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">作用域</label>
            <ScopeSelect v-if="!editing" v-model="form.scope" />
            <div v-else class="flex h-10 items-center gap-2">
              <ScopeBadge :scope="form.scope" />
              <span class="text-xs text-slate-400">创建后不可更改</span>
            </div>
          </div>
          <div>
            <label class="label">插件类型</label>
            <select v-model="form.provider_type" class="input">
              <SelectButton />
              <option v-for="item in providerTypes" :key="item.provider_type" :value="item.provider_type">
                {{ item.display_name }}
              </option>
            </select>
          </div>
        </div>
        <div>
          <label class="label">服务地址</label>
          <input v-model="form.base_url" class="input font-mono" placeholder="https://telemetry.example.com" />
        </div>
        <div class="grid gap-3 sm:grid-cols-3">
          <div>
            <label class="label">同步超时（秒）</label>
            <input v-model.number="form.sync_timeout_seconds" type="number" min="0.5" step="0.5" class="input" />
          </div>
          <div>
            <label class="label">并发上限</label>
            <input v-model.number="form.max_concurrency" type="number" min="1" max="1000" class="input" />
            <p class="mt-1 text-[11px] text-slate-500">
              跨环境共享，仅在调用遥测接口期间占用。
            </p>
          </div>
          <div>
            <label class="label">异步重试退避（秒，逗号分隔）</label>
            <input v-model="form.async_retry_delays" class="input" placeholder="5,15,45,120" />
          </div>
        </div>
        <div>
          <label class="label">鉴权配置 JSON（编辑时留空保留原密文）</label>
          <textarea
            v-model="form.auth_config"
            class="input font-mono text-xs"
            rows="4"
            placeholder='{"type":"bearer","token":"..."} 或 {"type":"basic","username":"...","password":"..."}'
          />
        </div>
        <label v-if="editing" class="flex items-center gap-2 text-xs text-rose-600">
          <input v-model="clearAuthOnSave" type="checkbox" class="h-4 w-4" />
          清空已保存的认证凭据（保存后需重新配置才能探活）
        </label>
        <div>
          <div class="mb-1 flex flex-wrap items-center justify-between gap-2">
            <label class="label !mb-0">采集管线配置 JSON</label>
            <TemplateVariableTips
              :groups="telemetryCollectorGroups"
              title="采集管线可用变量与表达式"
              subtitle="在 sync_session_step / async_detail_pipeline 的 path、query_params、body 中均可使用；环境的底座绑定参数通过 {{ binding.<key> }} 引用"
              insertable
              @insert="insertIntoCollectorConfig"
            />
          </div>
          <textarea
            ref="collectorTextareaRef"
            v-model="form.collector_config"
            class="input font-mono text-xs"
            rows="7"
            placeholder='{"sync_session_step": {...}, "async_detail_pipeline": {...}}'
          />
        </div>
        <div v-if="draftProbeResult" class="rounded-xl border px-3 py-2 text-xs" :class="draftProbeResult.ok ? 'border-emerald-200 bg-emerald-50 text-emerald-700' : 'border-rose-200 bg-rose-50 text-rose-700'">
          {{ draftProbeResult.ok ? '连通性正常：' : '连通性异常：' }}{{ draftProbeResult.message }}
        </div>
        <label class="flex items-center gap-2 text-xs text-slate-700">
          <input v-model="form.is_active" type="checkbox" class="h-4 w-4" /> 启用此底座
        </label>
      </div>
      <template #footer>
        <button type="button" class="btn-ghost mr-auto" :disabled="draftProbing || !form.base_url.trim()" @click="probeDraft">
          {{ draftProbing ? '探活中…' : '保存前探活' }}
        </button>
        <button class="btn-ghost" @click="modalOpen = false">取消</button>
        <button class="btn-primary" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存' }}</button>
      </template>
    </BaseModal>

    <BaseModal v-model="impactOpen" title="外部观测底座影响面预检" :subtitle="impactTarget?.name || ''" width="md">
      <div v-if="impactData" class="space-y-2 text-xs text-slate-700">
        <p>影响用例总数：<strong class="text-ink">{{ impactData.total ?? 0 }}</strong> 条</p>
        <p>DEV 阶段关联用例：<strong class="text-ink">{{ impactData.dev_cases ?? 0 }}</strong> 条</p>
        <p>QA 阶段关联用例：<strong class="text-ink">{{ impactData.qa_cases ?? 0 }}</strong> 条（其中黄金集 <strong class="text-ink">{{ impactData.qa_golden_cases ?? 0 }}</strong> 条）</p>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="impactOpen = false">关闭</button>
      </template>
    </BaseModal>
  </div>
</template>
