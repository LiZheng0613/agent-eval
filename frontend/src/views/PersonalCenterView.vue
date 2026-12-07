<script setup lang="ts">
/**
 * ARCH-007 个人中心（/me）：收件箱、总开关与订阅矩阵、外部通道、投递记录、账号与 MCP 令牌。
 * 所有通知能力均为个人主权：不再依赖 audit:read。
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import { ApiError, notifyTokenRotated, setToken } from '../api/client'
import ActionMenu from '../components/ActionMenu.vue'
import type { ActionMenuItem } from '../components/ActionMenu.vue'
import MyMcpTokensModal from '../components/MyMcpTokensModal.vue'
import PageHeader from '../components/PageHeader.vue'
import TemplateVariableTips from '../components/TemplateVariableTips.vue'
import { WEBHOOK_TEMPLATE_GROUPS } from '../utils/templateVariables'
import { useAuthStore } from '../stores/auth'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import { useNotificationStream } from '../composables/useNotificationStream'
import { formatDateTime } from '../utils/format'
import type {
  NotificationCatalog,
  NotificationChannel,
  NotificationChannelType,
  NotificationDeliveryItem,
  NotificationPreference,
  NotificationScopeType,
  NotificationSubscriptionCell,
} from '../types'

type TabKey = 'inbox' | 'matrix' | 'channels' | 'deliveries' | 'security'

interface MatrixCell {
  inbox: boolean
  websocket: boolean
  channels: Record<number, boolean>
  scope: NotificationScopeType
  domainId: number | null
  projectId: number | null
  threshold: string
  conditions: Record<string, unknown>
}

const auth = useAuthStore()
const workspace = useWorkspaceStore()
const toast = useToastStore()
const route = useRoute()
const router = useRouter()

const tabs: { key: TabKey; label: string }[] = [
  { key: 'inbox', label: '消息收件箱' },
  { key: 'matrix', label: '订阅与推送开关' },
  { key: 'channels', label: '外部接收渠道' },
  { key: 'deliveries', label: '投递记录' },
  { key: 'security', label: '账号安全与 MCP 令牌' },
]
function resolveTab(raw: unknown): TabKey {
  const val = Array.isArray(raw) ? raw[0] : raw
  return typeof val === 'string' && tabs.some((item) => item.key === val)
    ? (val as TabKey)
    : 'inbox'
}
const activeTab = ref<TabKey>(
  resolveTab(route?.query?.tab ?? new URLSearchParams(window.location.search).get('tab')),
)

function switchTab(next: TabKey): void {
  activeTab.value = next
  if (route && router) {
    const query = { ...route.query }
    if (next === 'inbox') delete query.tab
    else query.tab = next
    void router.replace({ query })
  }
  if (next === 'deliveries') void loadDeliveries()
}

if (route) {
  watch(
    () => route.query.tab,
    (val) => {
      activeTab.value = resolveTab(val)
    },
  )
}

// ---------------- 收件箱 ----------------
const inbox = ref<NotificationDeliveryItem[]>([])
const unreadCount = ref(0)
const inboxLoading = ref(false)
const unreadOnly = ref(false)
const categoryFilter = ref('')
const projectFilter = ref<number | ''>('')
const sinceId = ref<number | null>(null)

async function loadInbox(): Promise<void> {
  inboxLoading.value = true
  try {
    const res = await api.notifications.inbox({
      unread_only: unreadOnly.value,
      category: categoryFilter.value || undefined,
      project_id: projectFilter.value === '' ? undefined : Number(projectFilter.value),
      limit: 50,
    })
    inbox.value = res.items
    unreadCount.value = res.unread_count
    sinceId.value = res.items.length ? res.items[0].id : sinceId.value
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载收件箱失败')
  } finally {
    inboxLoading.value = false
  }
}

async function markRead(item: NotificationDeliveryItem): Promise<void> {
  try {
    const res = await api.notifications.markRead(item.id)
    item.read_at = item.read_at ?? new Date().toISOString()
    unreadCount.value = res.unread_count
  } catch {
    toast.error('标记已读失败')
  }
}

async function markAllRead(): Promise<void> {
  try {
    const res = await api.notifications.markAllRead()
    unreadCount.value = res.unread_count
    for (const item of inbox.value) item.read_at = item.read_at ?? new Date().toISOString()
  } catch {
    toast.error('全部已读失败')
  }
}

function itemLink(item: NotificationDeliveryItem): string {
  const prefix = item.project_code ? `/p/${item.project_code}` : ''
  if (item.event_type.startsWith('task.')) return `${prefix}/tasks/${item.resource_id ?? ''}`
  if (item.event_type.includes('case_promotion') || item.event_type.includes('case_transfer')) {
    return '/approvals?category=CASE'
  }
  if (item.event_type.startsWith('telemetry.')) {
    const execId = Number(item.resource_id)
    if (Number.isFinite(execId) && execId > 0) {
      return `${prefix}/traces/${execId}?execution=${execId}`
    }
    return `${prefix}/settings?tab=telemetry`
  }
  return '/me'
}

const eventLabelMap = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {}
  for (const group of catalog.value?.groups ?? []) {
    for (const ev of group.events) {
      map[ev.event_type] = ev.display_name
    }
  }
  return map
})

function eventDisplayName(eventType: string): string {
  return eventLabelMap.value[eventType] ?? eventType
}

function deliveryStatusLabel(status: string): string {
  const labels: Record<string, string> = {
    SENT: '已发送',
    PENDING: '待发送',
    FAILED: '发送失败',
    SKIPPED: '已跳过',
  }
  return labels[status] ?? status
}

useNotificationStream(
  (frame) => {
    if (
      frame.type === 'notification.created' ||
      frame.type === 'notification.read' ||
      frame.type === 'notification.read_all'
    ) {
      void loadInbox()
    }
  },
  { onUnread: (count) => { unreadCount.value = count } },
)

// ---------------- 目录 / 偏好 / 矩阵 ----------------
const catalog = ref<NotificationCatalog | null>(null)
const preferences = reactive<NotificationPreference>({
  inbox_enabled: true,
  websocket_enabled: true,
  external_push_enabled: false,
  quiet_hours: null,
})
const quietStart = ref('')
const quietEnd = ref('')
const matrix = reactive<Record<string, MatrixCell>>({})
const matrixSaving = ref(false)
// N-02：目录未成功加载（为空 / 请求失败）时禁止保存，避免以空 rows + replace=true
// 清空用户已有订阅。
const matrixReady = computed(() => (catalog.value?.groups?.length ?? 0) > 0)

function ensureCell(eventType: string): MatrixCell {
  if (!matrix[eventType]) {
    const event = catalog.value?.groups
      .flatMap((group) => group.events)
      .find((item) => item.event_type === eventType)
    matrix[eventType] = {
      inbox: event?.default_inbox ?? true,
      websocket: event?.default_websocket ?? true,
      channels: {},
      scope: 'ALL_ACCESSIBLE',
      domainId: null,
      projectId: null,
      threshold: '',
      conditions: {},
    }
  }
  return matrix[eventType]
}

function supportsThreshold(event: { category: string; event_type: string }): boolean {
  return (
    event.category === 'TASK' ||
    event.category === 'QUALITY' ||
    event.event_type.startsWith('task.') ||
    event.event_type.startsWith('quality.')
  )
}

function conditionConfigFor(cell: MatrixCell, event: { category: string; event_type: string }): Record<string, unknown> | null {
  const conditions: Record<string, unknown> = { ...cell.conditions }
  if (supportsThreshold(event)) {
    if (cell.threshold !== '' && Number.isFinite(Number(cell.threshold))) {
      conditions.pass_rate_below = Number(cell.threshold)
    } else {
      delete conditions.pass_rate_below
    }
  } else {
    delete conditions.pass_rate_below
  }
  return Object.keys(conditions).length ? conditions : null
}

async function loadCatalogAndMatrix(): Promise<void> {
  try {
    const [cat, prefs, subs, channels] = await Promise.all([
      api.notifications.catalog(),
      api.notifications.preferences(),
      api.notifications.subscriptions(),
      api.notifications.channels(),
    ])
    catalog.value = cat
    Object.assign(preferences, prefs)
    const quiet = (prefs.quiet_hours ?? {}) as Record<string, unknown>
    quietStart.value = typeof quiet.start === 'string' ? quiet.start : ''
    quietEnd.value = typeof quiet.end === 'string' ? quiet.end : ''
    channelList.value = channels
    // 先按事件目录的下发默认值初始化（未保存过矩阵的新用户也能正确显示默认开启）。
    for (const group of cat.groups) {
      for (const event of group.events) {
        const cell = ensureCell(event.event_type)
        cell.inbox = event.default_inbox ?? true
        cell.websocket = event.default_websocket ?? true
        cell.channels = {}
        cell.scope = 'ALL_ACCESSIBLE'
        cell.domainId = null
        cell.projectId = null
        cell.threshold = ''
        cell.conditions = {}
      }
    }
    // 再用用户已保存的显式行覆盖（包含 enabled=false 的显式退订行）。
    for (const row of subs) {
      const cell = ensureCell(row.event_type)
      cell.scope = row.scope_type
      cell.domainId = row.domain_id ?? null
      cell.projectId = row.project_id ?? null
      cell.conditions = { ...(row.condition_config ?? {}) }
      cell.threshold =
        row.condition_config && typeof row.condition_config.pass_rate_below === 'number'
          ? String(row.condition_config.pass_rate_below)
          : ''
      if (row.target_kind === 'INBOX') cell.inbox = Boolean(row.enabled)
      if (row.target_kind === 'WEBSOCKET') cell.websocket = Boolean(row.enabled)
      if (row.target_kind === 'CHANNEL' && row.channel_id) {
        cell.channels[row.channel_id] = Boolean(row.enabled)
      }
    }
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载订阅配置失败')
  }
}

function toggleGroup(category: string, target: 'inbox' | 'websocket', mode: true | 'invert'): void {
  const group = catalog.value?.groups.find((item) => item.category === category)
  if (!group) return
  for (const event of group.events) {
    const cell = ensureCell(event.event_type)
    cell[target] = mode === 'invert' ? !cell[target] : true
  }
}

async function savePreferences(): Promise<void> {
  try {
    const quiet_hours =
      quietStart.value && quietEnd.value
        ? { enabled: true, start: quietStart.value, end: quietEnd.value }
        : null
    const res = await api.notifications.updatePreferences({
      inbox_enabled: preferences.inbox_enabled,
      websocket_enabled: preferences.websocket_enabled,
      external_push_enabled: preferences.external_push_enabled,
      quiet_hours,
    })
    Object.assign(preferences, res)
    toast.success('总开关已保存')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '保存总开关失败')
  }
}

async function saveMatrix(): Promise<void> {
  // N-02：强制拦截空目录保存，绝不能拿空 rows + replace=true 清空订阅。
  const events = (catalog.value?.groups ?? []).flatMap((group) => group.events)
  if (!matrixReady.value || events.length === 0) {
    toast.error('事件目录尚未加载成功，已阻止保存以避免清空现有订阅')
    return
  }
  matrixSaving.value = true
  try {
    const rows: NotificationSubscriptionCell[] = []
    for (const event of events) {
      const cell = ensureCell(event.event_type)
      if (cell.scope === 'PROJECT' && cell.projectId === null) {
        toast.error(`请为「${event.display_name}」选择具体项目`)
        return
      }
      if (cell.scope === 'DOMAIN' && cell.domainId === null) {
        toast.error(`请为「${event.display_name}」选择具体业务域`)
        return
      }
      const base = {
        event_type: event.event_type,
        scope_type: cell.scope,
        domain_id: cell.scope === 'DOMAIN' ? cell.domainId : null,
        project_id: cell.scope === 'PROJECT' ? cell.projectId : null,
        condition_config: conditionConfigFor(cell, event),
      }
      // 完整提交矩阵：未勾选也显式写入 enabled=false，取消勾选才能真正退订。
      rows.push({ ...base, target_kind: 'INBOX', enabled: cell.inbox })
      rows.push({ ...base, target_kind: 'WEBSOCKET', enabled: cell.websocket })
      for (const channel of channelList.value) {
        rows.push({
          ...base,
          target_kind: 'CHANNEL',
          channel_id: channel.id,
          enabled: Boolean(cell.channels[channel.id]),
        })
      }
    }
    await api.notifications.saveMatrix(rows, true)
    await loadCatalogAndMatrix()
    toast.success('订阅矩阵已保存')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '保存订阅矩阵失败')
  } finally {
    matrixSaving.value = false
  }
}

// ---------------- 外部通道 ----------------
const channelList = ref<NotificationChannel[]>([])
const channelEditingId = ref<number | null>(null)
const channelSaving = ref(false)
const channelForm = reactive<{
  name: string
  channel_type: string
  is_active: boolean
  config: Record<string, unknown>
}>({
  name: '',
  channel_type: 'GENERIC_WEBHOOK',
  is_active: true,
  config: {},
})
const channelConfigText = reactive<Record<string, string>>({})

const channelTypes = computed<NotificationChannelType[]>(() => catalog.value?.channels ?? [])
const activeSchema = computed<Record<string, unknown>>(() => {
  const type = channelTypes.value.find((item) => item.channel_type === channelForm.channel_type)
  return (type?.config_schema ?? {}) as Record<string, unknown>
})
const schemaProperties = computed<Record<string, Record<string, unknown>>>(() => {
  const props = activeSchema.value.properties
  return (props && typeof props === 'object' ? props : {}) as Record<string, Record<string, unknown>>
})
const schemaRequired = computed<string[]>(() => {
  const required = activeSchema.value.required
  return Array.isArray(required) ? required.map(String) : []
})

function resetChannelForm(): void {
  channelEditingId.value = null
  channelForm.name = ''
  channelForm.channel_type = channelTypes.value[0]?.channel_type ?? 'GENERIC_WEBHOOK'
  channelForm.is_active = true
  channelForm.config = {}
  for (const key of Object.keys(channelConfigText)) delete channelConfigText[key]
}

function editChannel(channel: NotificationChannel): void {
  channelEditingId.value = channel.id
  channelForm.name = channel.name
  channelForm.channel_type = channel.channel_type
  channelForm.is_active = channel.is_active
  channelForm.config = { ...channel.config }
  for (const key of Object.keys(channelConfigText)) delete channelConfigText[key]
  const plugin = channelTypes.value.find((item) => item.channel_type === channel.channel_type)
  const props = (plugin?.config_schema?.properties ?? {}) as Record<string, Record<string, unknown>>
  for (const [key, schema] of Object.entries(props)) {
    if (schema.type === 'object') {
      channelConfigText[key] = JSON.stringify(channelForm.config[key] ?? {}, null, 2)
    }
  }
}

function propertyLabel(key: string, schema: Record<string, unknown>): string {
  return typeof schema.title === 'string' ? schema.title : key
}

function isSecretField(key: string, schema: Record<string, unknown>): boolean {
  return Boolean(schema['x-secret']) || /token|secret|password|key/i.test(key)
}

function propertyType(schema: Record<string, unknown>): string {
  const raw = schema.type
  if (raw === 'number' || raw === 'integer') return 'number'
  if (raw === 'boolean') return 'checkbox'
  return 'text'
}

function buildChannelConfig(): Record<string, unknown> | null {
  const config: Record<string, unknown> = { ...channelForm.config }
  for (const [key, schema] of Object.entries(schemaProperties.value)) {
    if (schema.type !== 'object') continue
    const raw = channelConfigText[key]
    if (raw === undefined || raw.trim() === '') {
      config[key] = {}
      continue
    }
    try {
      const parsed = JSON.parse(raw)
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        toast.error(`「${propertyLabel(key, schema)}」必须是 JSON 对象`)
        return null
      }
      config[key] = parsed
    } catch {
      toast.error(`「${propertyLabel(key, schema)}」不是合法 JSON，请修正后再保存`)
      return null
    }
  }
  return config
}

async function saveChannel(): Promise<void> {
  if (!channelForm.name.trim()) {
    toast.error('请填写通道名称')
    return
  }
  const config = buildChannelConfig()
  if (config === null) return
  channelSaving.value = true
  try {
    if (channelEditingId.value !== null) {
      await api.notifications.updateChannel(channelEditingId.value, {
        name: channelForm.name,
        is_active: channelForm.is_active,
        config,
      })
      toast.success('通道已更新')
    } else {
      await api.notifications.createChannel({
        name: channelForm.name,
        channel_type: channelForm.channel_type,
        is_active: channelForm.is_active,
        config,
      })
      toast.success('通道已创建')
    }
    channelList.value = await api.notifications.channels()
    resetChannelForm()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '保存通道失败')
  } finally {
    channelSaving.value = false
  }
}

async function testChannel(channel: NotificationChannel): Promise<void> {
  try {
    const res = await api.notifications.testChannel(channel.id)
    if (res.ok) toast.success(`通道「${channel.name}」测试成功`)
    else toast.error(res.error_message || '通道测试失败')
    channelList.value = await api.notifications.channels()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '通道测试失败')
  }
}

async function removeChannel(channel: NotificationChannel): Promise<void> {
  try {
    await api.notifications.deleteChannel(channel.id)
    channelList.value = await api.notifications.channels()
    toast.success('通道已删除')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '删除通道失败')
  }
}

function channelMenuItems(channel: NotificationChannel): ActionMenuItem[] {
  return [
    {
      key: 'edit',
      label: '编辑',
      onSelect: () => editChannel(channel),
    },
    {
      key: 'test',
      label: '测试发送',
      onSelect: () => void testChannel(channel),
    },
    {
      key: 'remove',
      label: '删除',
      danger: true,
      dividerBefore: true,
      onSelect: () => void removeChannel(channel),
    },
  ]
}

// ---------------- 投递记录 ----------------
const deliveries = ref<NotificationDeliveryItem[]>([])
const deliveryTotal = ref(0)
const deliveryPage = ref(1)

async function loadDeliveries(): Promise<void> {
  try {
    const res = await api.notifications.deliveries({ page: deliveryPage.value, page_size: 20 })
    deliveries.value = res.items
    deliveryTotal.value = res.total
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载投递记录失败')
  }
}

// ---------------- 账号安全 ----------------
const tokensOpen = ref(false)
const pwdForm = reactive({ oldPassword: '', newPassword: '', confirmPassword: '' })
const pwdSaving = ref(false)

async function changePassword(): Promise<void> {
  if (pwdForm.newPassword.length < 8) {
    toast.error('新密码长度至少为 8 位')
    return
  }
  if (pwdForm.newPassword !== pwdForm.confirmPassword) {
    toast.error('两次输入的新密码不一致')
    return
  }
  pwdSaving.value = true
  try {
    const res = await api.changePassword(pwdForm.oldPassword, pwdForm.newPassword)
    if (res?.access_token) {
      setToken(res.access_token)
      auth.token = res.access_token
    }
    if (res?.user) {
      auth.applyProfile(res.user)
    }
    notifyTokenRotated()
    pwdForm.oldPassword = ''
    pwdForm.newPassword = ''
    pwdForm.confirmPassword = ''
    toast.success('密码修改成功，当前会话已自动刷新')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '修改密码失败')
  } finally {
    pwdSaving.value = false
  }
}

const categoryOptions = computed(() => catalog.value?.groups ?? [])
const domainOptions = computed(() => workspace.domains.map((group) => group.domain))
const projectOptions = computed(() => workspace.domains.flatMap((group) => group.projects))

onMounted(async () => {
  const queryTab = new URLSearchParams(window.location.search).get('tab') as TabKey | null
  if (queryTab && tabs.some((item) => item.key === queryTab)) {
    activeTab.value = queryTab
  }
  if (!workspace.loaded) await workspace.loadWorkspaces().catch(() => undefined)
  await Promise.all([loadInbox(), loadCatalogAndMatrix(), loadDeliveries()])
  resetChannelForm()
})
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      eyebrow="PERSONAL · 个人中心"
      title="个人中心"
      description="管理消息收件箱、通知订阅、外部接收渠道与账号安全。"
    >
      <template #meta>
        <span class="rounded-full bg-brand-soft px-3 py-1 text-xs font-semibold text-brand">{{ auth.displayName }}</span>
        <span class="rounded-full bg-rose-50 px-3 py-1 text-xs font-semibold text-rose-600">{{ unreadCount }} 未读</span>
      </template>
    </PageHeader>

    <div class="inline-flex flex-wrap items-center gap-1 rounded-tile border border-line bg-white p-1 shadow-tile">
      <button
        v-for="tab in tabs"
        :key="tab.key"
        type="button"
        class="tab-btn"
        :class="{ 'tab-btn-active': activeTab === tab.key }"
        @click="switchTab(tab.key)"
      >
        {{ tab.label }}
      </button>
    </div>

    <!-- 消息收件箱 -->
    <div v-if="activeTab === 'inbox'" class="card p-5">
      <div class="flex flex-wrap items-center gap-2.5">
        <label class="flex shrink-0 items-center gap-1.5 text-xs text-slate-600">
          <input v-model="unreadOnly" type="checkbox" @change="loadInbox" /> 仅未读
        </label>
        <select v-model="categoryFilter" class="input !w-40 !py-1.5 text-xs" @change="loadInbox">
          <option value="">全部分类</option>
          <option v-for="group in categoryOptions" :key="group.category" :value="group.category">{{ group.label }}</option>
        </select>
        <select v-model="projectFilter" class="input !w-48 !py-1.5 text-xs" @change="loadInbox">
          <option value="">全部项目</option>
          <option v-for="project in projectOptions" :key="project.id" :value="project.id">{{ project.name }}</option>
        </select>
        <button type="button" class="btn btn-xs ml-auto" @click="markAllRead">全部已读</button>
        <button type="button" class="btn btn-xs" @click="loadInbox">刷新</button>
      </div>
      <p v-if="inboxLoading" class="py-8 text-center text-xs text-slate-400">加载中…</p>
      <div v-else-if="inbox.length" class="mt-3 divide-y divide-line-soft">
        <article v-for="item in inbox" :key="item.id" class="py-3">
          <div class="flex items-start gap-2.5">
            <span v-if="!item.read_at" class="mt-1.5 h-2 w-2 shrink-0 rounded-full bg-rose-500"></span>
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-2">
                <p class="text-[13px] font-semibold text-ink">{{ item.title }}</p>
                <span v-if="item.project_code" class="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] text-slate-600">{{ item.project_code }}</span>
                <span class="rounded px-1.5 py-0.5 text-[11px] font-medium" :class="{
                  'bg-rose-50 text-rose-600': item.level === 'error',
                  'bg-amber-50 text-amber-700': item.level === 'warning',
                  'bg-emerald-50 text-emerald-700': item.level === 'success',
                  'bg-indigo-50 text-indigo-700': item.level === 'info',
                }">{{ eventDisplayName(item.event_type) }}</span>
              </div>
              <p class="mt-1 text-xs leading-relaxed text-slate-600">{{ item.message }}</p>
              <div class="mt-1.5 flex flex-wrap items-center gap-3 text-[11px]">
                <span class="text-slate-400">{{ formatDateTime(item.created_at) }}</span>
                <button v-if="!item.read_at" type="button" class="font-medium text-brand hover:underline" @click="markRead(item)">标为已读</button>
                <RouterLink :to="itemLink(item)" class="text-slate-600 hover:text-ink">查看资源</RouterLink>
              </div>
            </div>
          </div>
        </article>
      </div>
      <p v-else class="py-8 text-center text-xs text-slate-400">暂无通知</p>
    </div>

    <!-- 订阅与推送开关 -->
    <div v-else-if="activeTab === 'matrix'" class="space-y-4">
      <div class="card p-5">
        <h2 class="panel-title">全局总开关</h2>
        <div class="mt-3 grid gap-3 md:grid-cols-3">
          <label class="flex cursor-pointer items-start justify-between gap-3 rounded-xl border border-line-soft p-3.5 hover:border-line">
            <div>
              <span class="text-xs font-semibold text-ink">站内通知</span>
              <p class="mt-0.5 text-[11px] text-slate-500">在站内收件箱保留消息记录</p>
            </div>
            <input v-model="preferences.inbox_enabled" type="checkbox" class="mt-0.5" />
          </label>
          <label class="flex cursor-pointer items-start justify-between gap-3 rounded-xl border border-line-soft p-3.5 hover:border-line">
            <div>
              <span class="text-xs font-semibold text-ink">实时消息推送</span>
              <p class="mt-0.5 text-[11px] text-slate-500">侧边栏铃铛实时更新未读提醒</p>
            </div>
            <input v-model="preferences.websocket_enabled" type="checkbox" class="mt-0.5" />
          </label>
          <label class="flex cursor-pointer items-start justify-between gap-3 rounded-xl border border-line-soft p-3.5 hover:border-line">
            <div>
              <span class="text-xs font-semibold text-ink">外部通道推送</span>
              <p class="mt-0.5 text-[11px] text-slate-500">开启后按下方订阅推送至外部 Webhook / 机器人</p>
            </div>
            <input v-model="preferences.external_push_enabled" type="checkbox" class="mt-0.5" />
          </label>
        </div>
        <div class="mt-4 flex flex-wrap items-center gap-2.5 text-xs">
          <span class="shrink-0 text-slate-600">免打扰时段</span>
          <input v-model="quietStart" type="time" class="input !w-32 !py-1.5 text-xs" />
          <span class="text-slate-400">至</span>
          <input v-model="quietEnd" type="time" class="input !w-32 !py-1.5 text-xs" />
          <button type="button" class="btn-primary btn-xs ml-auto" @click="savePreferences">保存总开关</button>
        </div>
      </div>

      <div class="card p-5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <h2 class="panel-title">消息类型 × 投递目标勾选矩阵</h2>
          <div class="flex items-center gap-3">
            <button type="button" class="text-xs text-slate-500 hover:text-ink" @click="activeTab = 'channels'">管理外部通道</button>
            <button type="button" class="btn-primary btn-xs" :disabled="matrixSaving || !matrixReady" @click="saveMatrix">{{ matrixSaving ? '保存中…' : '保存矩阵' }}</button>
          </div>
        </div>
        <div v-for="group in catalog?.groups ?? []" :key="group.category" class="mt-4">
          <div class="flex flex-wrap items-center gap-2.5 border-b border-line-soft pb-1.5">
            <p class="text-xs font-semibold text-ink">{{ group.label }}</p>
            <button type="button" class="text-[11px] font-medium text-brand hover:underline" @click="toggleGroup(group.category, 'inbox', true)">全选站内</button>
            <button type="button" class="text-[11px] text-slate-500 hover:text-ink" @click="toggleGroup(group.category, 'inbox', 'invert')">反选站内</button>
            <button type="button" class="text-[11px] font-medium text-brand hover:underline" @click="toggleGroup(group.category, 'websocket', true)">全选 WS</button>
            <button type="button" class="text-[11px] text-slate-500 hover:text-ink" @click="toggleGroup(group.category, 'websocket', 'invert')">反选 WS</button>
          </div>
          <div class="mt-2 overflow-x-auto">
            <table class="table-shell">
              <thead>
                <tr>
                  <th class="th">消息类型</th>
                  <th class="th w-16">站内</th>
                  <th class="th w-20">实时</th>
                  <th v-for="channel in channelList" :key="channel.id" class="th">{{ channel.name }}</th>
                  <th class="th w-52">作用域</th>
                  <th class="th w-28">条件阈值</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="event in group.events" :key="event.event_type">
                  <td class="td">
                    <p class="text-xs font-medium text-ink">{{ event.display_name }}</p>
                    <p v-if="event.description" class="mt-0.5 text-[11px] text-slate-500">{{ event.description }}</p>
                  </td>
                  <td class="td">
                    <input
                      type="checkbox"
                      :checked="ensureCell(event.event_type).inbox"
                      @change="ensureCell(event.event_type).inbox = ($event.target as HTMLInputElement).checked"
                    />
                  </td>
                  <td class="td">
                    <input
                      type="checkbox"
                      :checked="ensureCell(event.event_type).websocket"
                      @change="ensureCell(event.event_type).websocket = ($event.target as HTMLInputElement).checked"
                    />
                  </td>
                  <td v-for="channel in channelList" :key="channel.id" class="td">
                    <input
                      type="checkbox"
                      :checked="Boolean(ensureCell(event.event_type).channels[channel.id])"
                      @change="ensureCell(event.event_type).channels[channel.id] = ($event.target as HTMLInputElement).checked"
                    />
                  </td>
                  <td class="td">
                    <div class="flex flex-col gap-1.5">
                      <select
                        class="input !w-44 !py-1 text-xs"
                        :value="ensureCell(event.event_type).scope"
                        @change="ensureCell(event.event_type).scope = ($event.target as HTMLSelectElement).value as NotificationScopeType"
                      >
                        <option value="ALL_ACCESSIBLE">全部有权限项目</option>
                        <option value="DOMAIN">指定域</option>
                        <option value="PROJECT">指定项目</option>
                        <option value="OWN_ONLY">仅与我相关</option>
                      </select>
                      <select
                        v-if="ensureCell(event.event_type).scope === 'DOMAIN'"
                        class="input !w-44 !py-1 text-xs"
                        :value="ensureCell(event.event_type).domainId ?? ''"
                        @change="ensureCell(event.event_type).domainId = ($event.target as HTMLSelectElement).value ? Number(($event.target as HTMLSelectElement).value) : null"
                      >
                        <option value="">请选择业务域</option>
                        <option v-for="domain in domainOptions" :key="domain.id" :value="domain.id">{{ domain.name }}</option>
                      </select>
                      <select
                        v-if="ensureCell(event.event_type).scope === 'PROJECT'"
                        class="input !w-44 !py-1 text-xs"
                        :value="ensureCell(event.event_type).projectId ?? ''"
                        @change="ensureCell(event.event_type).projectId = ($event.target as HTMLSelectElement).value ? Number(($event.target as HTMLSelectElement).value) : null"
                      >
                        <option value="">请选择项目</option>
                        <option v-for="project in projectOptions" :key="project.id" :value="project.id">{{ project.name }}</option>
                      </select>
                    </div>
                  </td>
                  <td class="td">
                    <input
                      v-if="supportsThreshold(event)"
                      class="input !w-24 !py-1 text-xs"
                      type="number"
                      min="0"
                      max="100"
                      placeholder="不限"
                      :value="ensureCell(event.event_type).threshold"
                      @input="ensureCell(event.event_type).threshold = ($event.target as HTMLInputElement).value"
                    />
                    <span v-else class="text-[11px] text-slate-400">不适用</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
        <p v-if="!(catalog?.groups ?? []).length" class="py-6 text-center text-xs text-slate-400">事件目录加载中…</p>
      </div>
    </div>

    <!-- 外部接收渠道 -->
    <div v-else-if="activeTab === 'channels'" class="grid gap-4 lg:grid-cols-2">
      <div class="card p-5">
        <div class="flex items-center justify-between">
          <h2 class="panel-title">已配置通道</h2>
          <button type="button" class="btn btn-xs" @click="resetChannelForm">新建通道</button>
        </div>
        <div v-if="channelList.length" class="mt-3 space-y-2.5">
          <div
            v-for="channel in channelList"
            :key="channel.id"
            class="cursor-pointer rounded-xl border border-line-soft p-3.5 transition hover:border-brand-edge/70 hover:bg-[#fafaff]"
            @click="editChannel(channel)"
          >
            <div class="flex flex-wrap items-center gap-2">
              <p class="text-[13px] font-semibold text-ink">{{ channel.name }}</p>
              <span class="tag">{{ channel.channel_type }}</span>
              <span class="text-[11px] font-medium" :class="channel.is_active ? 'text-emerald-600' : 'text-slate-400'">{{ channel.is_active ? '启用' : '停用' }}</span>
              <span v-if="channel.last_test_status" class="text-[11px]" :class="channel.last_test_status === 'SUCCESS' ? 'text-emerald-600' : 'text-rose-600'">
                {{ channel.last_test_status === 'SUCCESS' ? '测试成功' : '测试失败' }}
              </span>
            </div>
            <div class="mt-2 flex justify-end" @click.stop>
              <ActionMenu :items="channelMenuItems(channel)" />
            </div>
            <p v-if="channel.last_error" class="mt-1.5 text-[11px] text-rose-500">{{ channel.last_error }}</p>
          </div>
        </div>
        <p v-else class="py-8 text-center text-xs text-slate-400">尚未配置外部通道</p>
      </div>

      <div class="card p-5">
        <h2 class="panel-title">{{ channelEditingId ? '编辑通道' : '新建通道' }}</h2>
        <div class="mt-3 space-y-3">
          <label class="block text-xs text-slate-600">
            通道类型
            <select
              v-model="channelForm.channel_type"
              class="input mt-1 w-full"
              :disabled="channelEditingId !== null"
              @change="channelForm.config = {}"
            >
              <option v-for="type in channelTypes" :key="type.channel_type" :value="type.channel_type">{{ type.display_name }}</option>
            </select>
          </label>
          <label class="block text-xs text-slate-600">
            通道名称
            <input v-model="channelForm.name" class="input mt-1 w-full" placeholder="我的小助手" />
          </label>
          <label class="flex items-center gap-2 text-xs text-slate-600">
            <input v-model="channelForm.is_active" type="checkbox" /> 启用
          </label>
          <div v-for="(schema, key) in schemaProperties" :key="key" class="block text-xs text-slate-600">
            <template v-if="schema.type === 'boolean'">
              <label class="flex items-center gap-2">
                <input v-model="channelForm.config[key]" type="checkbox" />
                <span>{{ propertyLabel(key, schema) }}</span>
              </label>
            </template>
            <template v-else>
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span>{{ propertyLabel(key, schema) }}<span v-if="schemaRequired.includes(key)" class="text-rose-500"> *</span></span>
                <TemplateVariableTips
                  v-if="schema.type === 'object' && channelForm.channel_type === 'WEBHOOK'"
                  :groups="WEBHOOK_TEMPLATE_GROUPS"
                  title="Webhook 模板可用变量与表达式"
                  subtitle="支持 event.*、recipient.*、agent_hint.* 及内置函数/过滤器，点击插入"
                  insertable
                  @insert="
                    channelConfigText[key] =
                      (channelConfigText[key] ??
                        (typeof channelForm.config[key] === 'string'
                          ? (channelForm.config[key] as string)
                          : JSON.stringify(channelForm.config[key] ?? {}, null, 2))) + $event
                  "
                />
              </div>
              <textarea
                v-if="schema.type === 'object'"
                class="input mt-1 w-full font-mono text-xs"
                rows="3"
                :value="channelConfigText[key] ?? (typeof channelForm.config[key] === 'string' ? channelForm.config[key] : JSON.stringify(channelForm.config[key] ?? {}, null, 2))"
                @input="channelConfigText[key] = ($event.target as HTMLTextAreaElement).value"
              ></textarea>
              <input
                v-else
                v-model="channelForm.config[key]"
                class="input mt-1 w-full"
                :type="isSecretField(key, schema) ? 'password' : propertyType(schema)"
                :placeholder="isSecretField(key, schema) ? '留空保持原值，回显 ***' : ''"
              />
            </template>
          </div>
          <button type="button" class="btn-primary w-full" :disabled="channelSaving" @click="saveChannel">
            {{ channelSaving ? '保存中…' : '保存通道' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 投递记录 -->
    <div v-else-if="activeTab === 'deliveries'" class="card overflow-hidden">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-line-soft px-5 py-3.5">
        <h2 class="panel-title">外部推送投递记录（共 {{ deliveryTotal }} 条）</h2>
        <div class="flex gap-2">
          <button type="button" class="btn btn-xs" :disabled="deliveryPage <= 1" @click="deliveryPage -= 1; loadDeliveries()">上一页</button>
          <button type="button" class="btn btn-xs" :disabled="deliveryPage * 20 >= deliveryTotal" @click="deliveryPage += 1; loadDeliveries()">下一页</button>
        </div>
      </div>
      <div v-if="deliveries.length" class="overflow-x-auto">
        <table class="table-shell">
          <thead>
            <tr>
              <th class="th">事件</th>
              <th class="th">状态</th>
              <th class="th">HTTP</th>
              <th class="th">重试</th>
              <th class="th">错误信息</th>
              <th class="th">时间</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in deliveries" :key="item.id">
              <td class="td text-xs font-medium text-ink">{{ item.title }}</td>
              <td class="td text-xs">{{ deliveryStatusLabel(item.status) }}</td>
              <td class="td font-mono text-xs">{{ item.http_status ?? '—' }}</td>
              <td class="td text-xs">{{ item.attempts }}</td>
              <td class="td max-w-xs truncate text-xs text-rose-500" :title="item.error_message ?? ''">{{ item.error_message ?? '—' }}</td>
              <td class="td whitespace-nowrap text-xs text-slate-500">{{ formatDateTime(item.created_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="py-10 text-center text-xs text-slate-400">暂无外部投递记录</p>
    </div>

    <!-- 账号安全与 MCP 令牌 -->
    <div v-else class="grid gap-4 lg:grid-cols-2">
      <div class="card p-5">
        <h2 class="panel-title">修改密码</h2>
        <div class="mt-3 space-y-3">
          <input v-model="pwdForm.oldPassword" type="password" class="input w-full" placeholder="原密码" />
          <input v-model="pwdForm.newPassword" type="password" class="input w-full" placeholder="新密码（至少 8 位）" />
          <input v-model="pwdForm.confirmPassword" type="password" class="input w-full" placeholder="确认新密码" />
          <button type="button" class="btn-primary w-full" :disabled="pwdSaving" @click="changePassword">{{ pwdSaving ? '提交中…' : '修改密码' }}</button>
        </div>
      </div>
      <div class="card p-5">
        <h2 class="panel-title">个人 MCP 令牌</h2>
        <p class="mt-1 text-xs leading-relaxed text-slate-500">
          签发个人或项目级安全令牌，供外部 AI 编程助手与自动化脚本接入平台能力。
        </p>
        <button type="button" class="btn-primary btn-xs mt-3" @click="tokensOpen = true">管理我的 MCP 令牌</button>
        <dl class="mt-5 space-y-2 border-t border-line-soft pt-4 text-xs">
          <div class="flex justify-between"><dt class="text-slate-500">当前账号</dt><dd class="font-medium text-ink">{{ auth.username }}</dd></div>
          <div class="flex justify-between"><dt class="text-slate-500">角色</dt><dd class="font-medium text-ink">{{ auth.roles.join('、') || '—' }}</dd></div>
          <div class="flex justify-between"><dt class="text-slate-500">通知权限</dt><dd class="font-medium text-ink">{{ auth.can('notification:read') ? '已授权' : '待授权' }}</dd></div>
        </dl>
      </div>
    </div>

    <MyMcpTokensModal :open="tokensOpen" @close="tokensOpen = false" />
  </section>
</template>
