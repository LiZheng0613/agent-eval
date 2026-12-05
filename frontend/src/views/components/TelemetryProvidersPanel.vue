<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { api } from '../../api'
import BaseModal from '../../components/BaseModal.vue'
import EmptyState from '../../components/EmptyState.vue'
import type {
  AssetScope,
  TelemetryProvider,
  TelemetryProviderPayload,
  TelemetryProviderType,
} from '../../types'
import { usePermissions } from '../../composables/usePermissions'
import { useConfirm } from '../../composables/useConfirm'
import { useToastStore } from '../../stores/toast'
import { errorMessage } from '../../utils/errors'

const toast = useToastStore()
const { canInProject } = usePermissions()
const confirm = useConfirm()

const providers = ref<TelemetryProvider[]>([])
const providerTypes = ref<TelemetryProviderType[]>([])
const loading = ref(false)
const saving = ref(false)
const probingId = ref<number | null>(null)
const probeResult = ref<Record<number, { ok: boolean; message: string }>>({})
const modalOpen = ref(false)
const editing = ref<TelemetryProvider | null>(null)
const clearAuthOnSave = ref(false)

const form = reactive({
  code: '',
  name: '',
  scope: 'STAGE' as AssetScope,
  provider_type: 'GENERIC_HTTP',
  base_url: '',
  sync_timeout_seconds: 3,
  async_retry_delays: '5,15,45,120',
  auth_config: '',
  collector_config: '',
  is_active: true,
})

const canWrite = computed(() => canInProject('environment:write'))
// P2-10：已保存底座探活需要读取库内凭据（environment:secret_read），无权限时禁用避免必弹 403。
const canProbeProvider = computed(() => canInProject('environment:secret_read'))

const scopeLabel: Record<string, string> = {
  PLATFORM: '平台共享',
  DOMAIN: '业务域共享',
  STAGE: '阶段私有',
}

function pretty(value: unknown): string {
  if (value === null || value === undefined) return ''
  return JSON.stringify(value, null, 2)
}

async function load(): Promise<void> {
  loading.value = true
  try {
    const [page, types] = await Promise.all([
      api.telemetryProviders.list({ page_size: 200 }),
      api.telemetryProviders.types().catch(() => [] as TelemetryProviderType[]),
    ])
    providers.value = page.items
    providerTypes.value = types
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

function openCreate(): void {
  editing.value = null
  Object.assign(form, {
    code: '',
    name: '',
    scope: 'STAGE',
    provider_type: providerTypes.value[0]?.provider_type ?? 'GENERIC_HTTP',
    base_url: '',
    sync_timeout_seconds: 3,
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
  Object.assign(form, {
    code: provider.code,
    name: provider.name,
    scope: provider.scope_type,
    provider_type: provider.provider_type,
    base_url: provider.base_url,
    sync_timeout_seconds: provider.sync_timeout_seconds,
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

async function save(): Promise<void> {
  if (!form.code.trim() || !form.name.trim() || !form.base_url.trim()) {
    toast.error('请填写编码、名称与 base_url')
    return
  }
  let authConfig: Record<string, unknown> | null = null
  let collectorConfig: Record<string, unknown> | null = null
  let delays: number[] = []
  try {
    authConfig = parseJson(form.auth_config, 'auth_config')
    collectorConfig = parseJson(form.collector_config, 'collector_config')
    delays = form.async_retry_delays
      .split(',')
      .map((item) => Number(item.trim()))
      .filter((item) => Number.isFinite(item) && item > 0)
  } catch (exc) {
    toast.error(errorMessage(exc))
    return
  }
  const payload: TelemetryProviderPayload = {
    name: form.name.trim(),
    provider_type: form.provider_type,
    base_url: form.base_url.trim(),
    sync_timeout_seconds: Number(form.sync_timeout_seconds) || 3,
    async_retry_delays: delays.length ? delays : [5, 15, 45, 120],
    collector_config: collectorConfig,
    is_active: form.is_active,
  }
  // 编辑时留空 = 保留库中加密凭据；勾选“清空认证凭据”则显式提交 {}（P2-27）。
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
    toast.info?.(`${provider.code}：${result.message}`)
  } catch (exc) {
    probeResult.value = {
      ...probeResult.value,
      [provider.id]: { ok: false, message: errorMessage(exc) },
    }
  } finally {
    probingId.value = null
  }
}

async function remove(provider: TelemetryProvider): Promise<void> {
  if (
    !(await confirm({
      title: '删除外部运行底座',
      message: `确认删除底座 ${provider.code}？已绑定环境需先解绑。`,
    }))
  )
    return
  try {
    await api.telemetryProviders.remove(provider.id)
    toast.success('底座已删除')
    await load()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

onMounted(load)
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <p class="text-sm font-semibold text-slate-800">外部运行底座（TelemetryProvider）</p>
        <p class="mt-1 text-xs text-slate-500">
          统一托管外部观测平台地址、独立鉴权与采集配置；环境绑定后由 cron 异步回填调用链轨道。
        </p>
      </div>
      <button v-if="canWrite" class="btn-primary" @click="openCreate">新建底座</button>
    </div>

    <div v-if="loading" class="card p-6 text-sm text-slate-500">加载中…</div>
    <EmptyState v-else-if="!providers.length" title="尚未配置外部运行底座" description="点击右上角新建，或先用声明式 GENERIC_HTTP 接入。" />
    <div v-else class="card overflow-hidden">
      <table class="w-full text-left text-xs">
        <thead class="bg-slate-50 text-slate-500">
          <tr>
            <th class="px-3 py-2">编码 / 名称</th>
            <th class="px-3 py-2">作用域</th>
            <th class="px-3 py-2">类型</th>
            <th class="px-3 py-2">base_url</th>
            <th class="px-3 py-2">状态</th>
            <th class="px-3 py-2">探活</th>
            <th class="px-3 py-2 text-right">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="provider in providers" :key="provider.id" class="border-t border-slate-100">
            <td class="px-3 py-2">
              <p class="font-mono text-[11px] text-slate-700">{{ provider.code }}</p>
              <p class="text-slate-500">{{ provider.name }}</p>
            </td>
            <td class="px-3 py-2">
              <span class="rounded-full border border-indigo-100 bg-indigo-50 px-2 py-0.5 text-[10px] text-indigo-700">
                {{ scopeLabel[provider.scope_type] ?? provider.scope_type }}
              </span>
            </td>
            <td class="px-3 py-2 font-mono text-[10px] text-slate-600">{{ provider.provider_type }}</td>
            <td class="max-w-[240px] truncate px-3 py-2 font-mono text-[10px] text-slate-600">{{ provider.base_url }}</td>
            <td class="px-3 py-2">
              <span :class="provider.is_active ? 'text-emerald-600' : 'text-slate-400'">
                {{ provider.is_active ? '启用' : '停用' }}
              </span>
            </td>
            <td class="px-3 py-2">
              <span v-if="probeResult[provider.id]" :class="probeResult[provider.id].ok ? 'text-emerald-600' : 'text-rose-600'">
                {{ probeResult[provider.id].ok ? '正常' : '异常' }}
              </span>
              <span v-else class="text-slate-400">—</span>
            </td>
            <td class="px-3 py-2 text-right">
              <button
                class="mini"
                :disabled="!canProbeProvider || probingId === provider.id"
                :title="canProbeProvider ? '' : '缺少环境密钥读取权限，无法探活已保存底座'"
                @click="probe(provider)"
              >
                {{ probingId === provider.id ? '探活中…' : '探活' }}
              </button>
              <button v-if="canWrite" class="mini" @click="openEdit(provider)">编辑</button>
              <button v-if="canWrite" class="mini danger" @click="remove(provider)">删除</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <BaseModal v-model="modalOpen" :title="editing ? `编辑底座 · ${editing.code}` : '新建外部运行底座'">
      <div class="grid gap-3">
        <label class="fld"><span>编码</span>
          <input v-model="form.code" class="input" :disabled="Boolean(editing)" placeholder="gde-qa-cluster" />
        </label>
        <label class="fld"><span>名称</span><input v-model="form.name" class="input" placeholder="GDE QA 观测底座" /></label>
        <label class="fld"><span>作用域</span>
          <select v-model="form.scope" class="input" :disabled="Boolean(editing)">
            <option value="STAGE">阶段私有</option>
            <option value="DOMAIN">业务域共享</option>
            <option value="PLATFORM">平台共享</option>
          </select>
        </label>
        <label class="fld"><span>插件类型</span>
          <select v-model="form.provider_type" class="input">
            <option v-for="item in providerTypes" :key="item.provider_type" :value="item.provider_type">
              {{ item.display_name }}（{{ item.provider_type }}）
            </option>
          </select>
        </label>
        <label class="fld"><span>base_url</span><input v-model="form.base_url" class="input font-mono" placeholder="https://gde.example.com" /></label>
        <div class="grid grid-cols-2 gap-3">
          <label class="fld"><span>同步超时（秒）</span><input v-model.number="form.sync_timeout_seconds" type="number" min="0.5" step="0.5" class="input" /></label>
          <label class="fld"><span>异步退避（逗号分隔）</span><input v-model="form.async_retry_delays" class="input" placeholder="5,15,45,120" /></label>
        </div>
        <label class="fld">
          <span>auth_config（敏感字段留空 = 保留原密文）</span>
          <textarea v-model="form.auth_config" class="input mono" rows="4" placeholder='{"type":"bearer","token":"..."} 或 {"type":"basic","username":"...","password":"..."}' />
        </label>
        <label v-if="editing" class="flex items-center gap-2 text-xs text-rose-600">
          <input v-model="clearAuthOnSave" type="checkbox" class="h-4 w-4" />
          清空认证凭据（提交空 auth_config；保存后需重新配置才能探活）
        </label>
        <label class="fld">
          <span>collector_config（GENERIC_HTTP 声明式管线 / 插件参数）</span>
          <textarea v-model="form.collector_config" class="input mono" rows="8" placeholder='{"sync_session_step": {...}, "async_detail_pipeline": {...}}' />
        </label>
        <label class="flex items-center gap-2 text-sm text-slate-700">
          <input v-model="form.is_active" type="checkbox" class="h-4 w-4" /> 启用
        </label>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="modalOpen = false">取消</button>
        <button class="btn-primary" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存' }}</button>
      </template>
    </BaseModal>
  </div>
</template>

<style scoped>
.fld { display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: #4b5563; }
.mono { font-family: Consolas, monospace; font-size: 10.5px; }
.mini { margin-left: 4px; border: 1px solid #e5e7eb; background: #fff; border-radius: 6px; padding: 1px 7px; font-size: 10px; color: #6b7280; cursor: pointer; }
.mini:hover { color: #4f46e5; border-color: #c7d2fe; }
.mini.danger:hover { color: #be123c; border-color: #fecdd3; }
.mini:disabled { opacity: 0.45; cursor: default; }
</style>
