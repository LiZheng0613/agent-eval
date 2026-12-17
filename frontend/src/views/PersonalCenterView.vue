<script setup lang="ts">
/**
 * ARCH-007 个人中心（/me）：收件箱、总开关与订阅矩阵、外部通道、投递记录、账号与 MCP 令牌。
 * 所有通知能力均为个人主权：不再依赖 audit:read。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import { ApiError, notifyTokenRotated, setToken } from '../api/client'
import { onboardingApi } from '../api/onboarding'
import BaseModal from '../components/BaseModal.vue'
import EmptyState from '../components/EmptyState.vue'
import PaginationBar from '../components/PaginationBar.vue'
import RowActions from '../components/RowActions.vue'
import type { RowActionItem } from '../components/RowActions.vue'
import MyMcpTokensModal from '../components/MyMcpTokensModal.vue'
import McpTokenList from '../components/McpTokenList.vue'
import PageHeader from '../components/PageHeader.vue'
import TemplateVariableTips from '../components/TemplateVariableTips.vue'
import {
  insertTemplateSnippet,
  TEMPLATE_GLOBAL_NAMES,
  WEBHOOK_TEMPLATE_GROUPS,
  type TemplateVarGroup,
  type TemplateVarItem,
} from '../utils/templateVariables'
import { useAuthStore } from '../stores/auth'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import { useNotificationStream } from '../composables/useNotificationStream'
import { formatDateTime } from '../utils/format'
import { notificationLink } from '../utils/notificationLink'
import {
  containsMaskPlaceholder,
  emptyJsonFieldValue,
  evaluateMaskedUrlEdit,
} from '../utils/notificationChannelConfig'
import type {
  ApiTokenItem,
  NotificationCatalog,
  NotificationChannel,
  NotificationChannelType,
  NotificationDeliveryItem,
  NotificationPreference,
  NotificationScopeType,
  NotificationSubscriptionCell,
} from '../types'
import SelectButton from '../components/SelectButton.vue'

type TabKey = 'inbox' | 'matrix' | 'channels' | 'deliveries' | 'security' | 'tokens'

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

const tabs: { key: TabKey; label: string; icon: string[] }[] = [
  {
    key: 'inbox',
    label: '消息收件箱',
    icon: [
      'M2.25 13.5h3.86a2.25 2.25 0 0 1 2.012 1.244l.256.512a2.25 2.25 0 0 0 2.013 1.244h3.218a2.25 2.25 0 0 0 2.013-1.244l.256-.512a2.25 2.25 0 0 1 2.013-1.244h3.859M2.25 13.5V18A2.25 2.25 0 0 0 4.5 20.25h15A2.25 2.25 0 0 0 21.75 18v-4.5M2.25 13.5l2.4-7.2A2.25 2.25 0 0 1 6.78 4.75h10.44a2.25 2.25 0 0 1 2.13 1.55l2.4 7.2',
    ],
  },
  {
    key: 'matrix',
    label: '订阅与推送开关',
    icon: [
      'M10.5 6h9.75M10.5 6a1.5 1.5 0 1 1-3 0m3 0a1.5 1.5 0 1 0-3 0M3.75 6H7.5m3 12h9.75m-9.75 0a1.5 1.5 0 0 1-3 0m3 0a1.5 1.5 0 0 0-3 0m-3.75 0H7.5m9-6h3.75m-3.75 0a1.5 1.5 0 0 1-3 0m3 0a1.5 1.5 0 0 0-3 0m-9.75 0h9.75',
    ],
  },
  {
    key: 'channels',
    label: '外部接收渠道',
    icon: [
      'M8.288 15.038a5.25 5.25 0 0 1 7.424 0M5.106 11.856c3.807-3.808 9.98-3.808 13.788 0M1.924 8.674c5.565-5.565 14.587-5.565 20.152 0M12.53 18.22l-.53.53-.53-.53a.75.75 0 0 1 1.06 0Z',
    ],
  },
  {
    key: 'deliveries',
    label: '投递记录',
    icon: [
      'M6 12 3.269 3.125A59.769 59.769 0 0 1 21.485 12 59.768 59.768 0 0 1 3.27 20.875L5.999 12Zm0 0h7.5',
    ],
  },
  {
    key: 'security',
    label: '账号安全',
    icon: [
      'M9 12.75 11.25 15 15 9.75m-3-7.036A11.959 11.959 0 0 1 3.598 6 11.99 11.99 0 0 0 3 9.749c0 5.592 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.31-.21-2.571-.598-3.751h-.152c-3.196 0-6.1-1.248-8.25-3.285Z',
    ],
  },
  {
    key: 'tokens',
    label: 'MCP 令牌',
    icon: [
      'M15.75 5.25a3 3 0 0 1 3 3m3 0a6 6 0 0 1-7.029 5.912c-.563-.097-1.159.026-1.563.43L10.5 17.25H8.25v2.25H6v2.25H2.25v-2.818c0-.597.237-1.17.659-1.591l6.499-6.499c.404-.404.527-1 .43-1.563A6 6 0 1 1 21.75 8.25Z',
    ],
  },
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

/** 页签键盘导航：左右/上下移动，Home/End 跳到首尾（WAI-ARIA Tabs 模式）。 */
function onTabKeydown(event: KeyboardEvent, index: number): void {
  let next = index
  if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = (index + 1) % tabs.length
  else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = (index - 1 + tabs.length) % tabs.length
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = tabs.length - 1
  else return
  event.preventDefault()
  const target = tabs[next]
  switchTab(target.key)
  void nextTick(() => document.getElementById(`tab-${target.key}`)?.focus())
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
const INBOX_PAGE_SIZE = 20
const inbox = ref<NotificationDeliveryItem[]>([])
const inboxTotal = ref(0)
const inboxPage = ref(1)
const unreadCount = ref(0)
const inboxLoading = ref(false)
const inboxLoadingMore = ref(false)
const inboxHasMore = computed(() => inbox.value.length < inboxTotal.value)
const inboxSentinel = ref<HTMLElement | null>(null)
const unreadOnly = ref(false)
const categoryFilter = ref('')
const projectFilter = ref<number | ''>('')
let inboxObserver: IntersectionObserver | null = null
let inboxRequestSeq = 0

function inboxQuery(page: number) {
  return {
    unread_only: unreadOnly.value,
    category: categoryFilter.value || undefined,
    project_id: projectFilter.value === '' ? undefined : Number(projectFilter.value),
    page,
    page_size: INBOX_PAGE_SIZE,
  }
}

/** 首屏 / 筛选 / 刷新：重置到第一页。 */
async function loadInbox(): Promise<void> {
  const seq = ++inboxRequestSeq
  inboxLoading.value = true
  inboxLoadingMore.value = false
  try {
    const res = await api.notifications.inbox(inboxQuery(1))
    if (seq !== inboxRequestSeq) return
    inbox.value = res.items
    inboxTotal.value = res.total
    inboxPage.value = 1
    unreadCount.value = res.unread_count
  } catch (exc) {
    if (seq === inboxRequestSeq) {
      toast.error(exc instanceof ApiError ? exc.message : '加载收件箱失败')
    }
  } finally {
    if (seq === inboxRequestSeq) inboxLoading.value = false
  }
}

/** 滚动到底部时追加下一页。 */
async function loadMoreInbox(): Promise<void> {
  if (inboxLoading.value || inboxLoadingMore.value || !inboxHasMore.value) return
  const seq = inboxRequestSeq
  const nextPage = inboxPage.value + 1
  inboxLoadingMore.value = true
  try {
    const res = await api.notifications.inbox(inboxQuery(nextPage))
    if (seq !== inboxRequestSeq) return
    if (!res.items.length) {
      // total 与实际数据瞬时不一致时停止继续加载，避免空页死循环。
      inboxTotal.value = inbox.value.length
      return
    }
    const known = new Set(inbox.value.map((item) => item.id))
    inbox.value = [...inbox.value, ...res.items.filter((item) => !known.has(item.id))]
    inboxPage.value = nextPage
    inboxTotal.value = res.total
    unreadCount.value = res.unread_count
  } catch (exc) {
    if (seq === inboxRequestSeq) {
      toast.error(exc instanceof ApiError ? exc.message : '加载更多通知失败')
    }
  } finally {
    if (seq === inboxRequestSeq) inboxLoadingMore.value = false
  }
}

/** 实时新通知只刷新头部并合并，避免把已滚动加载的列表重置回第一页。 */
async function refreshInboxHead(): Promise<void> {
  const seq = inboxRequestSeq
  try {
    const res = await api.notifications.inbox(inboxQuery(1))
    if (seq !== inboxRequestSeq) return
    const known = new Set(inbox.value.map((item) => item.id))
    const fresh = res.items.filter((item) => !known.has(item.id))
    if (fresh.length) inbox.value = [...fresh, ...inbox.value]
    inboxTotal.value = Math.max(res.total, inbox.value.length)
    unreadCount.value = res.unread_count
  } catch {
    // 实时刷新失败不打断阅读，下一次手动刷新仍会校准。
  }
}

function onInboxFilterChange(): void {
  void loadInbox()
}

// 列表底部哨兵进入视口即加载下一页；观察器随哨兵出现 / 消失自动重建。
watch(
  inboxSentinel,
  (el) => {
    inboxObserver?.disconnect()
    inboxObserver = null
    if (!el || typeof IntersectionObserver === 'undefined') return
    inboxObserver = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) void loadMoreInbox()
      },
      { rootMargin: '240px 0px' },
    )
    inboxObserver.observe(el)
  },
  { flush: 'post' },
)

onBeforeUnmount(() => inboxObserver?.disconnect())

async function markRead(item: NotificationDeliveryItem): Promise<void> {
  try {
    const res = await api.notifications.markRead(item.id)
    item.read_at = item.read_at ?? new Date().toISOString()
    unreadCount.value = res.unread_count
  } catch {
    toast.error('标记已读失败')
  }
}

/**
 * 通知是「信息」：点开即视为已读，与审批/任务是否处理完无关。
 * 处理状态由审批单自身表达，避免处理完审批后铃铛仍提示未读。
 */
async function openItem(item: NotificationDeliveryItem): Promise<void> {
  if (!item.read_at) await markRead(item)
  if (router) await router.push(notificationLink(item))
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
    SENDING: '发送中',
    FAILED: '发送失败',
    SKIPPED_QUIET: '免打扰跳过',
    DEAD: '重试耗尽',
    SKIPPED: '已跳过',
  }
  return labels[status] ?? status
}

function deliveryStatusTone(status: string): string {
  if (status === 'SENT') return 'border-emerald-200 bg-emerald-50 text-emerald-700'
  if (status === 'FAILED' || status === 'DEAD') return 'border-rose-200 bg-rose-50 text-rose-700'
  if (status === 'PENDING' || status === 'SENDING') return 'border-amber-200 bg-amber-50 text-amber-700'
  return 'border-slate-200 bg-slate-100 text-slate-600'
}

function httpTone(code: number | null): string {
  if (code === null) return 'text-slate-400'
  if (code >= 200 && code < 300) return 'text-emerald-600'
  if (code >= 400 && code < 500) return 'text-amber-600'
  if (code >= 500) return 'text-rose-600'
  return 'text-slate-600'
}

const LEVEL_ICONS: Record<string, string[]> = {
  error: ['M12 9v3.75m0 3.75h.008v.008H12v-.008ZM21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z'],
  warning: [
    'M12 9v3.75m-9.303 3.376c-.866 1.5.217 3.374 1.948 3.374h14.71c1.73 0 2.813-1.874 1.948-3.374L13.949 3.378c-.866-1.5-3.032-1.5-3.898 0L2.697 16.126ZM12 15.75h.007v.008H12v-.008Z',
  ],
  success: ['M9 12.75 11.25 15 15 9.75M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z'],
  info: [
    'M11.25 11.25l.041-.02a.75.75 0 0 1 1.063.852l-.708 2.836a.75.75 0 0 0 1.063.853l.041-.021M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z',
  ],
}

function levelIcon(level: string): string[] {
  return LEVEL_ICONS[level] ?? LEVEL_ICONS.info
}

function levelTone(level: string): string {
  if (level === 'error') return 'border-rose-200 bg-rose-50 text-rose-600'
  if (level === 'warning') return 'border-amber-200 bg-amber-50 text-amber-700'
  if (level === 'success') return 'border-emerald-200 bg-emerald-50 text-emerald-700'
  return 'border-indigo-200 bg-indigo-50 text-indigo-700'
}

useNotificationStream(
  (frame) => {
    // 新通知只合并头部；已读状态由本地操作即时更新，跨端未读数交给 onUnread。
    if (frame.type === 'notification.created') void refreshInboxHead()
    if (
      frame.type === 'notification.replay_truncated' ||
      frame.type === 'replay_truncated' ||
      frame.data?.replay_truncated === true
    ) {
      // R2-A44 / R2-D13：补推截断时以 REST 收件箱与未读数为准。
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
const matrixEventCount = computed(() =>
  (catalog.value?.groups ?? []).reduce((sum, group) => sum + group.events.length, 0),
)

function eventDefaultSubscription(
  event: { event_type: string; default_inbox?: boolean; default_websocket?: boolean },
  target: 'inbox' | 'websocket',
): boolean {
  const configured = target === 'inbox' ? event.default_inbox : event.default_websocket
  if (typeof configured === 'boolean') return configured
  // R1-A37：目录缺省时也不得把默认关闭的通过率骤降告警强制开启。
  if (event.event_type === 'quality.pass_rate_drop') return false
  return true
}

function ensureCell(eventType: string): MatrixCell {
  if (!matrix[eventType]) {
    const event = catalog.value?.groups
      .flatMap((group) => group.events)
      .find((item) => item.event_type === eventType)
    matrix[eventType] = {
      inbox: event ? eventDefaultSubscription(event, 'inbox') : true,
      websocket: event ? eventDefaultSubscription(event, 'websocket') : true,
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
        cell.inbox = eventDefaultSubscription(event, 'inbox')
        cell.websocket = eventDefaultSubscription(event, 'websocket')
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
        toast.error(`请为「${event.display_name}」选择具体团队`)
        return
      }
      if (cell.scope === 'DOMAIN' && cell.domainId === null) {
        toast.error(`请为「${event.display_name}」选择具体项目`)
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
const channelModalOpen = ref(false)
const activeChannelCount = computed(() => channelList.value.filter((channel) => channel.is_active).length)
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
/** JSON / 模板类字段的编辑文本：对象值不再直接绑到 input，避免回显成 [object Object]。 */
const channelConfigText = reactive<Record<string, string>>({})
const channelFieldRefs = reactive<Record<string, HTMLTextAreaElement | null>>({})
/** 编辑前的脱敏回显快照（R1-D10：用于区分未修改掩码与局部改写掩码 URL）。 */
const originalChannelConfig = ref<Record<string, unknown>>({})
const editingMaskedUrl = computed(
  () => channelEditingId.value !== null && containsMaskPlaceholder(originalChannelConfig.value.url),
)

/** 请求体模板提示里的示例片段常量，避免模板内嵌套花括号被误解析。 */
const TIP_EVENT_TITLE = '{{event.title}}'
const TIP_EVENT_PAYLOAD = '{{event.payload | json_encode}}'
const TIP_EVENT_BRANCH = "{% if event.event_type == 'task.completed' %}"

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

/** 读取 schema 声明的类型，兼容 anyOf / oneOf 联合类型（如 body_template: object | string）。 */
function schemaTypes(schema: Record<string, unknown>): string[] {
  const types: string[] = []
  const push = (raw: unknown): void => {
    if (typeof raw === 'string') {
      if (!types.includes(raw)) types.push(raw)
      return
    }
    if (Array.isArray(raw)) raw.forEach(push)
  }
  push(schema.type)
  for (const combiner of ['anyOf', 'oneOf'] as const) {
    const variants = schema[combiner]
    if (!Array.isArray(variants)) continue
    for (const variant of variants) {
      if (variant && typeof variant === 'object') push((variant as Record<string, unknown>).type)
    }
  }
  return types
}

/** 对象 / 数组型字段按 JSON 文本编辑（headers、body_template 等）。 */
function isJsonField(schema: Record<string, unknown>): boolean {
  const types = schemaTypes(schema)
  return types.includes('object') || types.includes('array')
}

/** 是否允许直接提交非 JSON 文本（body_template 支持整段 Jinja2 文本模板）。 */
function fieldAcceptsText(schema: Record<string, unknown>): boolean {
  return schemaTypes(schema).includes('string')
}

/** 可订阅事件：让用户在写模板前就知道有哪些 event_type 可用。 */
const subscribableEventItems = computed<TemplateVarItem[]>(() =>
  (catalog.value?.groups ?? []).flatMap((group) =>
    group.events.map((event) => ({
      name: event.event_type,
      insert: `'${event.event_type}'`,
      desc: `${event.category_label} · ${event.display_name}${event.description ? `：${event.description}` : ''}`,
      badge: event.default_level,
    })),
  ),
)

const channelTemplateGroups = computed<TemplateVarGroup[]>(() => {
  const groups: TemplateVarGroup[] = [...WEBHOOK_TEMPLATE_GROUPS]
  if (subscribableEventItems.value.length) {
    groups.splice(1, 0, {
      id: 'subscribable_events',
      label: `可订阅事件 (${subscribableEventItems.value.length})`,
      items: subscribableEventItems.value,
    })
  }
  groups.push({
    id: 'body_demo',
    label: '请求体模板示例',
    items: [
      {
        name: 'IM 卡片请求体示例',
        insert: JSON.stringify(
          {
            msgtype: 'markdown',
            markdown: {
              content:
                '### {{event.title}}\n> {{event.message}}\n\n- 事件：`{{event.event_type}}`\n- 级别：{{event.level}}\n- 项目：{{event.project_code}}',
            },
          },
          null,
          2,
        ),
        desc: '把通知标题 / 正文 / 事件类型渲染为 IM 机器人 markdown 卡片（点击一键填充）',
        badge: '模板',
      },
    ],
  })
  return groups
})

const channelTemplateVarNames = computed(() => extractDottedPlaceholders(channelConfigText.body_template ?? ''))

/** 提取模板中引用的事件变量路径（保留 event.payload.foo 这类点号层级）。 */
function extractDottedPlaceholders(text: string): string[] {
  const names: string[] = []
  const blocked = new Set(['true', 'false', 'none', 'null', 'and', 'or', 'not', 'in', 'is', 'if', 'else', 'elif'])
  const blockPattern = /\{\{([\s\S]*?)\}\}/g
  let blockMatch: RegExpExecArray | null
  while ((blockMatch = blockPattern.exec(text))) {
    const expr = (blockMatch[1].replace(/'[^']*'|"[^"]*"/g, ' ').split('|')[0] ?? '')
    const identPattern = /\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\b/g
    let identMatch: RegExpExecArray | null
    while ((identMatch = identPattern.exec(expr))) {
      const name = identMatch[1]
      const after = expr[identMatch.index + name.length]
      const root = name.split('.')[0]
      if (after === '(' || blocked.has(name.toLowerCase()) || TEMPLATE_GLOBAL_NAMES.has(root)) continue
      if (!names.includes(name)) names.push(name)
    }
  }
  return names
}

function applySchemaDefaults(): void {
  const next: Record<string, unknown> = { ...channelForm.config }
  for (const [key, schema] of Object.entries(schemaProperties.value)) {
    if (next[key] === undefined && schema && typeof schema === 'object' && 'default' in schema) {
      next[key] = (schema as Record<string, unknown>).default
    }
  }
  channelForm.config = next
}

function resetChannelFormState(): void {
  channelEditingId.value = null
  channelForm.name = ''
  channelForm.channel_type = channelTypes.value[0]?.channel_type ?? 'GENERIC_WEBHOOK'
  channelForm.is_active = true
  channelForm.config = {}
  originalChannelConfig.value = {}
  for (const key of Object.keys(channelConfigText)) delete channelConfigText[key]
  for (const key of Object.keys(channelFieldRefs)) delete channelFieldRefs[key]
}

function openCreateChannel(): void {
  resetChannelFormState()
  applySchemaDefaults()
  channelModalOpen.value = true
}

function resetChannelForm(): void {
  resetChannelFormState()
  channelModalOpen.value = false
}

function onChannelTypeChange(): void {
  channelForm.config = {}
  for (const key of Object.keys(channelConfigText)) delete channelConfigText[key]
  applySchemaDefaults()
}

function onChannelModalVisibility(open: boolean): void {
  if (!open) resetChannelFormState()
}

function editChannel(channel: NotificationChannel): void {
  channelEditingId.value = channel.id
  channelForm.name = channel.name
  channelForm.channel_type = channel.channel_type
  channelForm.is_active = channel.is_active
  originalChannelConfig.value = JSON.parse(JSON.stringify(channel.config ?? {})) as Record<string, unknown>
  channelForm.config = { ...channel.config }
  // 历史通道 / MCP 创建的通道可能缺省 method、timeout 等字段，用 schema 默认值补齐展示。
  applySchemaDefaults()
  for (const key of Object.keys(channelConfigText)) delete channelConfigText[key]
  const plugin = channelTypes.value.find((item) => item.channel_type === channel.channel_type)
  const props = (plugin?.config_schema?.properties ?? {}) as Record<string, Record<string, unknown>>
  for (const [key, schema] of Object.entries(props)) {
    if (!isJsonField(schema)) continue
    const value = channelForm.config[key]
    // 对象回显为格式化 JSON；字符串型 body_template 原样展示；空值保持空文本。
    channelConfigText[key] =
      typeof value === 'string' ? value : value === undefined || value === null ? '' : JSON.stringify(value, null, 2)
  }
  channelModalOpen.value = true
}

function setChannelFieldRef(key: string, el: unknown): void {
  channelFieldRefs[key] = (el as HTMLTextAreaElement | null) ?? null
}

function insertChannelSnippet(key: string, snippet: string): void {
  const current = channelConfigText[key] ?? ''
  const el = channelFieldRefs[key] ?? null
  // 完整模板 Demo 直接填充空编辑器，避免拼在已有内容后面。
  if (!current.trim() && snippet.trim().startsWith('{')) {
    channelConfigText[key] = snippet
    return
  }
  const { value, cursor } = insertTemplateSnippet(el, current, snippet)
  channelConfigText[key] = value
  requestAnimationFrame(() => {
    if (!el) return
    el.focus()
    el.setSelectionRange(cursor, cursor)
  })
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
  return 'text'
}

function propertyPlaceholder(key: string, schema: Record<string, unknown>): string {
  if (isSecretField(key, schema)) return '留空保持原值，回显 ***'
  if (key === 'url') return 'https://example.com/webhook'
  if (key === 'headers') return '{"Authorization": "Bearer {{event.payload.token}}"}'
  if (key === 'body_template') return '{\n  "msgtype": "markdown",\n  "markdown": { "content": "{{event.title}}" }\n}'
  return ''
}

function buildChannelConfig(): Record<string, unknown> | null {
  const config: Record<string, unknown> = { ...channelForm.config }
  for (const [key, schema] of Object.entries(schemaProperties.value)) {
    if (!isJsonField(schema)) continue
    const raw = (channelConfigText[key] ?? '').trim()
    delete config[key]
    if (!raw) {
      // 显式提交空值，保存时才能清掉旧模板 / 旧请求头；headers 提交 {} 以真实删除全部旧键。
      config[key] = emptyJsonFieldValue(key)
      continue
    }
    try {
      const parsed = JSON.parse(raw)
      if (!parsed || typeof parsed !== 'object') {
        toast.error(`「${propertyLabel(key, schema)}」必须是 JSON 对象或数组`)
        return null
      }
      config[key] = parsed
    } catch {
      if (fieldAcceptsText(schema)) {
        // body_template 等 object | string 字段允许整段 Jinja2 文本模板。
        config[key] = raw
        continue
      }
      toast.error(`「${propertyLabel(key, schema)}」不是合法 JSON，请修正后再保存`)
      return null
    }
  }
  const urlResult = evaluateMaskedUrlEdit(
    String(originalChannelConfig.value.url ?? ''),
    typeof config.url === 'string' ? config.url : '',
    channelEditingId.value !== null,
  )
  if (!urlResult.ok) {
    toast.error(urlResult.message ?? '含脱敏占位符的 URL 不支持局部修改，请重新输入完整 URL 或保持原值不变')
    return null
  }
  if (urlResult.preserve) {
    // 未修改的脱敏 URL 不回传，后端保留原存储地址。
    delete config.url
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

async function testEditingChannel(): Promise<void> {
  const target = channelList.value.find((channel) => channel.id === channelEditingId.value)
  if (!target) {
    toast.error('请先保存通道，再发送测试消息')
    return
  }
  await testChannel(target)
}

async function removeChannel(channel: NotificationChannel): Promise<void> {
  try {
    await api.notifications.deleteChannel(channel.id)
    if (channelEditingId.value === channel.id) resetChannelForm()
    channelList.value = await api.notifications.channels()
    toast.success('通道已删除')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '删除通道失败')
  }
}

function channelTypeLabel(type: string): string {
  return channelTypes.value.find((item) => item.channel_type === type)?.display_name ?? type
}

function channelRowActions(channel: NotificationChannel): RowActionItem[] {
  return [
    {
      key: 'test',
      label: '测试发送',
      tone: 'primary',
      onSelect: () => void testChannel(channel),
    },
    {
      key: 'edit',
      label: '编辑',
      onSelect: () => editChannel(channel),
    },
    {
      key: 'remove',
      label: '删除',
      tone: 'danger',
      danger: true,
      onSelect: () => void removeChannel(channel),
    },
  ]
}

// ---------------- 投递记录 ----------------
const deliveries = ref<NotificationDeliveryItem[]>([])
const deliveryTotal = ref(0)
const deliveryPage = ref(1)
const deliveryPageSize = ref(20)
const deliveryLoading = ref(false)

async function loadDeliveries(): Promise<void> {
  deliveryLoading.value = true
  try {
    const res = await api.notifications.deliveries({
      page: deliveryPage.value,
      page_size: deliveryPageSize.value,
    })
    deliveries.value = res.items
    deliveryTotal.value = res.total
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载投递记录失败')
  } finally {
    deliveryLoading.value = false
  }
}

function onDeliveryPage(next: number): void {
  deliveryPage.value = next
  void loadDeliveries()
}

function onDeliveryPageSize(size: number): void {
  deliveryPageSize.value = size
  deliveryPage.value = 1
  void loadDeliveries()
}

function channelName(id: number | null): string {
  if (id === null) return '—'
  return channelList.value.find((channel) => channel.id === id)?.name ?? `#${id}`
}

// ---------------- 账号安全 / MCP 令牌 ----------------
const tokenCreateOpen = ref(false)
const tokenList = ref<ApiTokenItem[]>([])
const tokenLoading = ref(false)
const tokenActiveCount = computed(
  () =>
    tokenList.value.filter(
      (token) => !token.revoked_at && (!token.expires_at || new Date(token.expires_at).getTime() >= Date.now()),
    ).length,
)

async function loadTokens(): Promise<void> {
  tokenLoading.value = true
  try {
    tokenList.value = await onboardingApi.tokens.list()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载 MCP 令牌失败')
  } finally {
    tokenLoading.value = false
  }
}

function closeTokenCreate(): void {
  tokenCreateOpen.value = false
  void loadTokens()
}
const pwdForm = reactive({ oldPassword: '', newPassword: '', confirmPassword: '' })
const pwdSaving = ref(false)
const pwdVisible = ref(false)
const pwdTooShort = computed(() => pwdForm.newPassword.length > 0 && pwdForm.newPassword.length < 8)
const pwdMismatch = computed(
  () => pwdForm.confirmPassword.length > 0 && pwdForm.newPassword !== pwdForm.confirmPassword,
)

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
  await Promise.all([loadInbox(), loadCatalogAndMatrix(), loadDeliveries(), loadTokens()])
  resetChannelFormState()
})
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      eyebrow="PERSONAL · 个人中心"
      title="个人中心"
      description="管理消息收件箱、通知订阅、外部接收渠道、账号安全与 MCP 令牌。"
    >
      <template #meta>
        <span class="rounded-full bg-brand-soft px-3 py-1 text-xs font-semibold text-brand">{{ auth.displayName }}</span>
        <span class="rounded-full px-3 py-1 text-xs font-semibold" :class="unreadCount ? 'bg-rose-50 text-rose-600' : 'bg-slate-100 text-slate-500'">
          {{ unreadCount }} 未读
        </span>
      </template>
    </PageHeader>

    <!-- 页签：等宽卡片 + 图标，窄屏 2 列、平板 3 列、宽屏一行 6 列；支持方向键切换 -->
    <div class="card p-1.5">
      <div
        role="tablist"
        aria-label="个人中心页签"
        class="grid grid-cols-2 gap-1 sm:grid-cols-3 lg:grid-cols-6"
      >
        <button
          v-for="(tab, index) in tabs"
          :id="`tab-${tab.key}`"
          :key="tab.key"
          type="button"
          role="tab"
          class="group flex min-w-0 items-center gap-2.5 rounded-2xl px-3 py-2.5 text-left transition duration-150"
          :class="activeTab === tab.key ? 'bg-brand-soft text-brand ring-1 ring-brand-edge' : 'text-slate-600 hover:bg-canvas hover:text-ink'"
          :aria-selected="activeTab === tab.key"
          :aria-controls="`panel-${tab.key}`"
          :tabindex="activeTab === tab.key ? 0 : -1"
          @click="switchTab(tab.key)"
          @keydown="onTabKeydown($event, index)"
        >
          <span
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl border transition"
            :class="activeTab === tab.key ? 'border-brand-edge bg-white text-brand' : 'border-line-soft bg-canvas text-slate-500 group-hover:text-ink'"
          >
            <svg
              class="h-4 w-4"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="1.7"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path v-for="d in tab.icon" :key="d" :d="d" />
            </svg>
          </span>
          <span class="min-w-0 flex-1 truncate text-xs font-semibold leading-5">{{ tab.label }}</span>
          <span
            v-if="tab.key === 'inbox' && unreadCount > 0"
            class="shrink-0 rounded-full bg-rose-500 px-1.5 py-0.5 text-[10px] font-bold leading-none text-white"
          >
            {{ unreadCount > 99 ? '99+' : unreadCount }}
          </span>
        </button>
      </div>
    </div>

    <!-- 消息收件箱 -->
    <section
      v-if="activeTab === 'inbox'"
      id="panel-inbox"
      role="tabpanel"
      aria-labelledby="tab-inbox"
      class="card overflow-hidden"
    >
      <header class="flex flex-wrap items-start justify-between gap-3 border-b border-line-soft px-5 py-4">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="panel-title">消息收件箱</h2>
            <span
              class="inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-semibold"
              :class="unreadCount ? 'border-rose-200 bg-rose-50 text-rose-600' : 'border-emerald-200 bg-emerald-50 text-emerald-700'"
            >
              <span class="h-1.5 w-1.5 rounded-full" :class="unreadCount ? 'bg-rose-500' : 'bg-emerald-500'" aria-hidden="true" />
              {{ unreadCount ? `${unreadCount} 条未读` : '已全部阅读' }}
            </span>
          </div>
          <p class="mt-1 text-xs leading-relaxed text-slate-500">任务、审批与用例变更的站内通知，实时同步。</p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button type="button" class="btn btn-xs" :disabled="inboxLoading" @click="loadInbox">
            <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M20 11a8 8 0 1 0-2.34 5.66M20 5v6h-6" />
            </svg>
            {{ inboxLoading ? '刷新中…' : '刷新' }}
          </button>
          <button type="button" class="btn-primary btn-xs" :disabled="unreadCount === 0" @click="markAllRead">全部已读</button>
        </div>
      </header>

      <div class="flex flex-wrap items-center gap-2 border-b border-line-soft bg-canvas/50 px-5 py-2.5">
        <label class="inline-flex cursor-pointer select-none items-center gap-2 rounded-lg border border-line-soft bg-white px-2.5 py-1.5 text-xs text-slate-600 transition hover:border-slate-300">
          <input v-model="unreadOnly" type="checkbox" class="h-3.5 w-3.5 accent-indigo-600" @change="onInboxFilterChange" />
          仅未读
        </label>
        <select
          v-model="categoryFilter"
          class="input !h-8 !w-auto min-w-[128px] !py-1 text-xs"
          aria-label="按通知分类筛选"
          @change="onInboxFilterChange"
        >
          <SelectButton />
          <option value="">全部分类</option>
          <option v-for="group in categoryOptions" :key="group.category" :value="group.category">{{ group.label }}</option>
        </select>
        <select
          v-model="projectFilter"
          class="input !h-8 !w-auto min-w-[132px] !py-1 text-xs"
          aria-label="按团队筛选"
          @change="onInboxFilterChange"
        >
          <SelectButton />
          <option value="">全部团队</option>
          <option v-for="project in projectOptions" :key="project.id" :value="project.id">{{ project.name }} · {{ project.stage }}</option>
        </select>
        <span class="ml-auto text-[11px] tabular-nums text-slate-500">共 {{ inboxTotal }} 条</span>
      </div>

      <div v-if="inboxLoading" class="flex items-center justify-center gap-2 px-5 py-12 text-xs text-slate-500">
        <span class="h-3.5 w-3.5 animate-spin rounded-full border-2 border-brand-edge border-t-brand" aria-hidden="true" />
        加载中…
      </div>
      <div v-else-if="inbox.length" class="divide-y divide-line-soft">
        <article
          v-for="item in inbox"
          :key="item.id"
          class="group relative flex cursor-pointer gap-3 px-5 py-3.5 transition-colors hover:bg-slate-50/70"
          :class="!item.read_at ? 'bg-brand-soft/20' : ''"
          @click="openItem(item)"
        >
          <span v-if="!item.read_at" class="absolute inset-y-0 left-0 w-0.5 bg-brand" aria-hidden="true" />
          <span class="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-xl border" :class="levelTone(item.level)">
            <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path v-for="d in levelIcon(item.level)" :key="d" :d="d" />
            </svg>
          </span>
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
              <p class="min-w-0 truncate text-[13px] font-semibold text-ink">{{ item.title }}</p>
              <span v-if="item.project_code" class="tag font-mono">{{ item.project_code }}</span>
              <span class="rounded-full border px-2 py-0.5 text-[10.5px] font-medium" :class="levelTone(item.level)">
                {{ eventDisplayName(item.event_type) }}
              </span>
            </div>
            <p class="mt-1 line-clamp-2 text-xs leading-relaxed text-slate-600">{{ item.message }}</p>
            <div class="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]">
              <span class="tabular-nums text-slate-500">{{ formatDateTime(item.created_at) }}</span>
              <button v-if="!item.read_at" type="button" class="font-medium text-brand hover:underline" @click.stop="markRead(item)">标为已读</button>
              <button type="button" class="text-slate-600 transition hover:text-ink" @click.stop="openItem(item)">查看资源 →</button>
            </div>
          </div>
        </article>
      </div>
      <EmptyState v-else title="暂无通知" description="任务完成、审批流转与用例变更会在这里提醒你。" />
      <div
        v-if="inbox.length && !inboxLoading"
        ref="inboxSentinel"
        class="flex items-center justify-center border-t border-line-soft px-5 py-3 text-[11px] text-slate-500"
      >
        <span v-if="inboxLoadingMore" class="inline-flex items-center gap-1.5">
          <span
            class="h-3 w-3 animate-spin rounded-full border-2 border-brand-edge border-t-brand"
            aria-hidden="true"
          />
          正在加载更多…
        </span>
        <button
          v-else-if="inboxHasMore"
          type="button"
          class="font-medium text-brand hover:underline"
          @click="loadMoreInbox"
        >
          加载更多
        </button>
        <span v-else>已加载全部 {{ inboxTotal }} 条通知</span>
      </div>
    </section>

    <!-- 订阅与推送开关 -->
    <div
      v-else-if="activeTab === 'matrix'"
      id="panel-matrix"
      role="tabpanel"
      aria-labelledby="tab-matrix"
      class="space-y-4"
    >
      <section class="card overflow-hidden">
        <header class="flex flex-wrap items-start justify-between gap-3 border-b border-line-soft px-5 py-4">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <h2 class="panel-title">全局总开关</h2>
              <span class="tag">个人偏好</span>
            </div>
            <p class="mt-1 text-xs leading-relaxed text-slate-500">控制站内、实时与外部推送的默认通道，保存后立即生效。</p>
          </div>
          <button type="button" class="btn-primary btn-xs" @click="savePreferences">保存总开关</button>
        </header>
        <div class="grid gap-3 px-5 py-4 md:grid-cols-3">
          <label class="flex cursor-pointer items-start justify-between gap-3 rounded-xl border border-line-soft p-3.5 transition hover:border-line">
            <span class="min-w-0">
              <span class="block text-xs font-semibold text-ink">站内通知</span>
              <span class="mt-0.5 block text-[11px] leading-relaxed text-slate-500">在站内收件箱保留消息记录</span>
            </span>
            <span class="relative mt-0.5 inline-flex h-5 w-9 shrink-0 items-center rounded-full">
              <input v-model="preferences.inbox_enabled" type="checkbox" class="peer absolute inset-0 z-10 h-full w-full cursor-pointer opacity-0" aria-label="站内通知总开关" />
              <span class="pointer-events-none absolute inset-0 rounded-full bg-slate-200 transition peer-checked:bg-brand peer-focus-visible:ring-2 peer-focus-visible:ring-brand/40" />
              <span class="pointer-events-none relative h-4 w-4 translate-x-0.5 rounded-full bg-white shadow transition peer-checked:translate-x-[18px]" />
            </span>
          </label>
          <label class="flex cursor-pointer items-start justify-between gap-3 rounded-xl border border-line-soft p-3.5 transition hover:border-line">
            <span class="min-w-0">
              <span class="block text-xs font-semibold text-ink">实时消息推送</span>
              <span class="mt-0.5 block text-[11px] leading-relaxed text-slate-500">侧边栏铃铛实时更新未读提醒</span>
            </span>
            <span class="relative mt-0.5 inline-flex h-5 w-9 shrink-0 items-center rounded-full">
              <input v-model="preferences.websocket_enabled" type="checkbox" class="peer absolute inset-0 z-10 h-full w-full cursor-pointer opacity-0" aria-label="实时消息推送总开关" />
              <span class="pointer-events-none absolute inset-0 rounded-full bg-slate-200 transition peer-checked:bg-brand peer-focus-visible:ring-2 peer-focus-visible:ring-brand/40" />
              <span class="pointer-events-none relative h-4 w-4 translate-x-0.5 rounded-full bg-white shadow transition peer-checked:translate-x-[18px]" />
            </span>
          </label>
          <label class="flex cursor-pointer items-start justify-between gap-3 rounded-xl border border-line-soft p-3.5 transition hover:border-line">
            <span class="min-w-0">
              <span class="block text-xs font-semibold text-ink">外部通道推送</span>
              <span class="mt-0.5 block text-[11px] leading-relaxed text-slate-500">开启后按下方订阅推送至外部 Webhook / 机器人</span>
            </span>
            <span class="relative mt-0.5 inline-flex h-5 w-9 shrink-0 items-center rounded-full">
              <input v-model="preferences.external_push_enabled" type="checkbox" class="peer absolute inset-0 z-10 h-full w-full cursor-pointer opacity-0" aria-label="外部通道推送总开关" />
              <span class="pointer-events-none absolute inset-0 rounded-full bg-slate-200 transition peer-checked:bg-brand peer-focus-visible:ring-2 peer-focus-visible:ring-brand/40" />
              <span class="pointer-events-none relative h-4 w-4 translate-x-0.5 rounded-full bg-white shadow transition peer-checked:translate-x-[18px]" />
            </span>
          </label>
        </div>
        <div class="flex flex-wrap items-center gap-2.5 border-t border-line-soft bg-canvas/40 px-5 py-3 text-xs">
          <span class="shrink-0 font-medium text-slate-600">免打扰时段</span>
          <input v-model="quietStart" type="time" class="input !h-8 !w-32 !py-1 text-xs" aria-label="免打扰开始时间" />
          <span class="text-slate-400">至</span>
          <input v-model="quietEnd" type="time" class="input !h-8 !w-32 !py-1 text-xs" aria-label="免打扰结束时间" />
          <span class="text-[11px] text-slate-500">留空表示不启用免打扰</span>
        </div>
      </section>

      <section class="card overflow-hidden">
        <header class="flex flex-wrap items-start justify-between gap-3 border-b border-line-soft px-5 py-4">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <h2 class="panel-title">消息类型 × 投递目标勾选矩阵</h2>
              <span class="tag">{{ matrixEventCount }} 个事件</span>
              <span class="tag">{{ activeChannelCount }} 个外部通道</span>
            </div>
            <p class="mt-1 text-xs leading-relaxed text-slate-500">逐条选择站内、实时与外部通道；作用域与阈值可按事件单独设置。</p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <button type="button" class="btn btn-xs" @click="switchTab('channels')">管理外部通道</button>
            <button type="button" class="btn-primary btn-xs" :disabled="matrixSaving || !matrixReady" @click="saveMatrix">
              {{ matrixSaving ? '保存中…' : '保存矩阵' }}
            </button>
          </div>
        </header>

        <div v-if="channelList.length === 0" class="flex flex-wrap items-center gap-2 border-b border-line-soft bg-canvas/40 px-5 py-2.5 text-[11px] text-slate-500">
          <svg class="h-4 w-4 shrink-0 text-slate-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="12" cy="12" r="9" />
            <path d="M12 11v5M12 8h.01" />
          </svg>
          尚未配置外部通道，矩阵中只会显示站内与实时两列。
          <button type="button" class="font-medium text-brand hover:underline" @click="switchTab('channels')">去配置</button>
        </div>

        <div class="max-h-[62vh] overflow-auto">
          <table class="table-shell min-w-[720px]">
            <thead class="sticky top-0 z-20 bg-white shadow-[0_1px_0_#e8e8ed]">
              <tr>
                <th class="th sticky left-0 z-30 w-[28%] bg-white">消息类型</th>
                <th class="th w-[7%] text-center">站内</th>
                <th class="th w-[7%] text-center">实时</th>
                <th v-for="channel in channelList" :key="channel.id" class="th text-center" :style="{ width: `${28 / Math.max(1, channelList.length)}%` }">{{ channel.name }}</th>
                <th class="th w-[18%]">作用域</th>
                <th class="th w-[12%]">条件阈值</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="group in catalog?.groups ?? []" :key="group.category">
                <tr class="bg-canvas/70 hover:bg-canvas/70">
                  <td :colspan="5 + channelList.length" class="bg-canvas/70 px-3 py-2">
                    <div class="flex flex-wrap items-center gap-2">
                      <span class="text-[11px] font-semibold text-slate-600">{{ group.label }}</span>
                      <span class="tag">{{ group.events.length }}</span>
                      <span class="inline-flex flex-wrap items-center gap-1.5 pl-1">
                        <button type="button" class="text-[11px] font-medium text-brand hover:underline" @click="toggleGroup(group.category, 'inbox', true)">全选站内</button>
                        <button type="button" class="text-[11px] text-slate-500 hover:text-ink" @click="toggleGroup(group.category, 'inbox', 'invert')">反选站内</button>
                        <span class="h-3 w-px bg-line" aria-hidden="true" />
                        <button type="button" class="text-[11px] font-medium text-brand hover:underline" @click="toggleGroup(group.category, 'websocket', true)">全选 WS</button>
                        <button type="button" class="text-[11px] text-slate-500 hover:text-ink" @click="toggleGroup(group.category, 'websocket', 'invert')">反选 WS</button>
                      </span>
                    </div>
                  </td>
                </tr>
                <tr v-for="event in group.events" :key="event.event_type">
                  <td class="td sticky left-0 z-10 bg-white">
                    <p class="text-xs font-medium text-ink">{{ event.display_name }}</p>
                    <p v-if="event.description" class="mt-0.5 line-clamp-2 text-[11px] leading-relaxed text-slate-500">{{ event.description }}</p>
                  </td>
                  <td class="td text-center">
                    <label class="inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-lg transition hover:bg-brand-soft/70">
                      <input
                        type="checkbox"
                        class="h-4 w-4 cursor-pointer accent-indigo-600"
                        :checked="ensureCell(event.event_type).inbox"
                        :aria-label="`${event.display_name} 站内通知`"
                        @change="ensureCell(event.event_type).inbox = ($event.target as HTMLInputElement).checked"
                      />
                    </label>
                  </td>
                  <td class="td text-center">
                    <label class="inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-lg transition hover:bg-brand-soft/70">
                      <input
                        type="checkbox"
                        class="h-4 w-4 cursor-pointer accent-indigo-600"
                        :checked="ensureCell(event.event_type).websocket"
                        :aria-label="`${event.display_name} 实时推送`"
                        @change="ensureCell(event.event_type).websocket = ($event.target as HTMLInputElement).checked"
                      />
                    </label>
                  </td>
                  <td v-for="channel in channelList" :key="channel.id" class="td text-center">
                    <label class="inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-lg transition hover:bg-brand-soft/70">
                      <input
                        type="checkbox"
                        class="h-4 w-4 cursor-pointer accent-indigo-600"
                        :checked="Boolean(ensureCell(event.event_type).channels[channel.id])"
                        :aria-label="`${event.display_name} 推送至 ${channel.name}`"
                        @change="ensureCell(event.event_type).channels[channel.id] = ($event.target as HTMLInputElement).checked"
                      />
                    </label>
                  </td>
                  <td class="td">
                    <div class="flex flex-col gap-1.5">
                      <select
                        class="input !h-8 w-full !py-0 text-xs"
                        :value="ensureCell(event.event_type).scope"
                        :aria-label="`${event.display_name} 作用域`"
                        @change="ensureCell(event.event_type).scope = ($event.target as HTMLSelectElement).value as NotificationScopeType"
                      >
                        <SelectButton />
                        <option value="ALL_ACCESSIBLE">全部有权限团队</option>
                        <option value="DOMAIN">指定项目</option>
                        <option value="PROJECT">指定团队</option>
                        <option value="OWN_ONLY">仅与我相关</option>
                      </select>
                      <select
                        v-if="ensureCell(event.event_type).scope === 'DOMAIN'"
                        class="input !h-8 w-full !py-0 text-xs"
                        :value="ensureCell(event.event_type).domainId ?? ''"
                        :aria-label="`${event.display_name} 指定项目`"
                        @change="ensureCell(event.event_type).domainId = ($event.target as HTMLSelectElement).value ? Number(($event.target as HTMLSelectElement).value) : null"
                      >
                        <SelectButton />
                        <option value="">请选择项目</option>
                        <option v-for="domain in domainOptions" :key="domain.id" :value="domain.id">{{ domain.name }}</option>
                      </select>
                      <select
                        v-if="ensureCell(event.event_type).scope === 'PROJECT'"
                        class="input !h-8 w-full !py-0 text-xs"
                        :value="ensureCell(event.event_type).projectId ?? ''"
                        :aria-label="`${event.display_name} 指定团队`"
                        @change="ensureCell(event.event_type).projectId = ($event.target as HTMLSelectElement).value ? Number(($event.target as HTMLSelectElement).value) : null"
                      >
                        <SelectButton />
                        <option value="">请选择团队</option>
                        <option v-for="project in projectOptions" :key="project.id" :value="project.id">{{ project.name }} · {{ project.stage }}</option>
                      </select>
                    </div>
                  </td>
                  <td class="td">
                    <input
                      v-if="supportsThreshold(event)"
                      class="input !h-8 w-full !py-1 text-xs"
                      type="number"
                      min="0"
                      max="100"
                      placeholder="不限"
                      :value="ensureCell(event.event_type).threshold"
                      :aria-label="`${event.display_name} 通过率阈值`"
                      @input="ensureCell(event.event_type).threshold = ($event.target as HTMLInputElement).value"
                    />
                    <span v-else class="text-[11px] text-slate-500">不适用</span>
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </div>
        <p v-if="!(catalog?.groups ?? []).length" class="px-5 py-10 text-center text-xs text-slate-500">事件目录加载中…</p>
      </section>
    </div>

    <!-- 外部接收渠道 -->
    <div
      v-else-if="activeTab === 'channels'"
      id="panel-channels"
      role="tabpanel"
      aria-labelledby="tab-channels"
      class="space-y-4"
    >
      <section class="card overflow-hidden">
        <header class="flex flex-wrap items-center justify-between gap-3 border-b border-line-soft px-5 py-4">
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-2">
              <h2 class="panel-title">已配置通道</h2>
              <span class="tag">{{ channelList.length }} 个</span>
              <span class="tag">{{ activeChannelCount }} 个启用</span>
            </div>
            <p class="mt-1 text-xs leading-relaxed text-slate-500">
              外部 Webhook / 机器人通道；点击通道卡片打开弹窗，编辑地址、请求头与请求体模板。
            </p>
          </div>
          <button type="button" class="btn-primary btn-xs shrink-0" @click="openCreateChannel">新建通道</button>
        </header>
        <div v-if="channelList.length" class="grid gap-3 p-4 md:grid-cols-2 xl:grid-cols-3">
          <article
            v-for="channel in channelList"
            :key="channel.id"
            class="rounded-xl border p-3.5 transition"
            :class="channelEditingId === channel.id && channelModalOpen ? 'border-brand-edge bg-brand-soft/30' : 'border-line-soft hover:border-line'"
          >
            <div class="flex items-start gap-2">
              <button type="button" class="min-w-0 flex-1 rounded-lg text-left" @click="editChannel(channel)">
                <span class="flex flex-wrap items-center gap-2">
                  <span class="truncate text-[13px] font-semibold text-ink">{{ channel.name }}</span>
                  <span class="tag">{{ channelTypeLabel(channel.channel_type) }}</span>
                  <span class="inline-flex items-center gap-1 text-[11px] font-medium" :class="channel.is_active ? 'text-emerald-600' : 'text-slate-500'">
                    <span class="h-1.5 w-1.5 rounded-full" :class="channel.is_active ? 'bg-emerald-500' : 'bg-slate-300'" aria-hidden="true" />
                    {{ channel.is_active ? '启用' : '停用' }}
                  </span>
                  <span v-if="channel.last_test_status" class="text-[11px]" :class="channel.last_test_status === 'SUCCESS' ? 'text-emerald-600' : 'text-rose-600'">
                    {{ channel.last_test_status === 'SUCCESS' ? '测试成功' : '测试失败' }}
                  </span>
                </span>
                <span class="mt-1 block truncate font-mono text-[11px] text-slate-500" :title="String(channel.config.url ?? '')">
                  {{ channel.config.url || '未设置目标地址' }}
                </span>
                <span v-if="channel.last_error" class="mt-1.5 block truncate text-[11px] text-rose-500" :title="channel.last_error">{{ channel.last_error }}</span>
              </button>
              <RowActions :items="channelRowActions(channel)" />
            </div>
          </article>
        </div>
        <EmptyState v-else title="尚未配置外部通道" description="添加 Webhook 或机器人通道后，可在订阅矩阵中为事件开启外部推送。">
          <button type="button" class="btn-primary btn-xs" @click="openCreateChannel">新建通道</button>
        </EmptyState>
      </section>

      <BaseModal
        v-model="channelModalOpen"
        :title="channelEditingId ? '编辑外部通道' : '新建外部通道'"
        :subtitle="channelEditingId ? `#${channelEditingId} · ${channelForm.name || '未命名通道'}` : '填写连接参数并保存后，即可在订阅矩阵中为该通道勾选事件'"
        width="xl"
        @update:model-value="onChannelModalVisibility"
      >
        <div class="space-y-5">
          <div class="grid gap-3 sm:grid-cols-2">
            <label class="block text-xs font-medium text-slate-600">
              通道类型
              <select
                v-model="channelForm.channel_type"
                class="input mt-1 w-full"
                :disabled="channelEditingId !== null"
                @change="onChannelTypeChange"
              >
                <SelectButton />
                <option v-for="type in channelTypes" :key="type.channel_type" :value="type.channel_type">{{ type.display_name }}</option>
              </select>
              <span class="mt-1 block text-[11px] font-normal text-slate-500">通道创建后不可变更类型。</span>
            </label>
            <label class="block text-xs font-medium text-slate-600">
              通道名称
              <input v-model="channelForm.name" class="input mt-1 w-full" placeholder="我的小助手" />
            </label>
          </div>

          <div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line-soft bg-white px-3.5 py-2.5">
            <label class="flex cursor-pointer items-center gap-3 text-xs text-slate-600">
              <span class="relative inline-flex h-5 w-9 shrink-0 items-center rounded-full">
                <input v-model="channelForm.is_active" type="checkbox" class="peer absolute inset-0 z-10 h-full w-full cursor-pointer opacity-0" aria-label="启用通道" />
                <span class="pointer-events-none absolute inset-0 rounded-full bg-slate-200 transition peer-checked:bg-brand peer-focus-visible:ring-2 peer-focus-visible:ring-brand/40" />
                <span class="pointer-events-none relative h-4 w-4 translate-x-0.5 rounded-full bg-white shadow transition peer-checked:translate-x-[18px]" />
              </span>
              启用通道
            </label>
            <p class="text-[11px] leading-relaxed text-slate-500">
              令牌 / 签名密钥 / 鉴权头加密存储，回显为 <code class="font-mono">***</code>；留空即保持原值。
            </p>
          </div>

          <div v-if="Object.keys(schemaProperties).length" class="space-y-4">
            <template v-for="(schema, key) in schemaProperties" :key="key">
              <label v-if="schema.type === 'boolean'" class="flex items-center gap-2 text-xs text-slate-600">
                <input v-model="channelForm.config[String(key)]" type="checkbox" class="h-3.5 w-3.5 accent-indigo-600" />
                <span>{{ propertyLabel(String(key), schema) }}</span>
              </label>

              <div v-else-if="isJsonField(schema)" class="rounded-xl border border-line-soft bg-canvas/40 p-3.5">
                <div class="flex flex-wrap items-start justify-between gap-2">
                  <div class="min-w-0">
                    <p class="text-xs font-semibold text-slate-700">
                      {{ propertyLabel(String(key), schema) }}<span v-if="schemaRequired.includes(String(key))" class="text-rose-500"> *</span>
                    </p>
                    <p v-if="schema.description" class="mt-0.5 text-[11px] leading-relaxed text-slate-500">{{ schema.description }}</p>
                  </div>
                  <TemplateVariableTips
                    v-if="String(key) === 'body_template'"
                    :groups="channelTemplateGroups"
                    title="请求体模板可用事件变量与可订阅事件"
                    subtitle="支持 event.* / recipient.* / agent_hint.* 及内置函数、过滤器；「可订阅事件」列出全部 event_type，点击插入"
                    insertable
                    @insert="insertChannelSnippet(String(key), $event)"
                  />
                  <TemplateVariableTips
                    v-else
                    :groups="WEBHOOK_TEMPLATE_GROUPS"
                    title="该字段可用事件变量与表达式"
                    subtitle="支持 event.* / recipient.* 变量及内置函数、过滤器，点击插入"
                    insertable
                    @insert="insertChannelSnippet(String(key), $event)"
                  />
                </div>
                <textarea
                  :ref="(el) => setChannelFieldRef(String(key), el)"
                  v-model="channelConfigText[String(key)]"
                  class="input mt-2 w-full font-mono text-xs leading-relaxed"
                  :rows="String(key) === 'body_template' ? 14 : 5"
                  spellcheck="false"
                  :placeholder="propertyPlaceholder(String(key), schema)"
                ></textarea>
                <p v-if="String(key) === 'headers'" class="mt-1.5 text-[11px] leading-relaxed text-slate-500">
                  删除 JSON 中的某个 key 并保存会真实移除该请求头；值保持 <code class="font-mono">***</code> 会沿用原密文，填写新值可覆盖。
                </p>
                <div v-if="String(key) === 'body_template'" class="mt-2 space-y-2">
                  <ul class="space-y-1 rounded-lg border border-indigo-100 bg-indigo-50/70 px-3 py-2 text-[11px] leading-relaxed text-indigo-800">
                    <li>留空：发送平台标准 JSON 信封（event_type / title / message / project / agent_hint）。</li>
                    <li>
                      变量：<code class="font-mono">{{ TIP_EVENT_TITLE }}</code>、<code class="font-mono">{{ TIP_EVENT_PAYLOAD }}</code>
                      等；点右上角「可用变量」查看全部事件字段。
                    </li>
                    <li>
                      条件：<code class="font-mono">{{ TIP_EVENT_BRANCH }}</code> 可按事件类型输出不同内容；
                      不确定能订阅哪些事件时，展开「可订阅事件」分组查看全部 event_type。
                    </li>
                  </ul>
                  <div v-if="channelTemplateVarNames.length" class="flex flex-wrap items-center gap-1.5 text-[11px]">
                    <span class="text-slate-400">已识别变量</span>
                    <span
                      v-for="name in channelTemplateVarNames"
                      :key="`ch-${name}`"
                      class="inline-flex items-center rounded-full border border-indigo-100 bg-indigo-50 px-2 py-0.5 text-[10.5px] text-indigo-700"
                    >
                      <code class="font-mono">{{ name }}</code>
                    </span>
                  </div>
                </div>
              </div>

              <div v-else class="block text-xs text-slate-600">
                <span>
                  {{ propertyLabel(String(key), schema) }}<span v-if="schemaRequired.includes(String(key))" class="text-rose-500"> *</span>
                </span>
                <select
                  v-if="Array.isArray(schema.enum)"
                  v-model="channelForm.config[String(key)]"
                  class="input mt-1 w-full"
                >
                  <SelectButton />
                  <option v-for="option in schema.enum" :key="String(option)" :value="option">{{ option }}</option>
                </select>
                <input
                  v-else
                  v-model="channelForm.config[String(key)]"
                  class="input mt-1 w-full"
                  :type="isSecretField(String(key), schema) ? 'password' : propertyType(schema)"
                  :placeholder="propertyPlaceholder(String(key), schema)"
                />
                <p v-if="schema.description" class="mt-1 text-[11px] leading-relaxed text-slate-500">{{ schema.description }}</p>
                <p
                  v-if="String(key) === 'url' && editingMaskedUrl"
                  class="mt-1 text-[11px] leading-relaxed text-amber-700"
                >
                  当前地址含脱敏占位符 <code class="font-mono">***</code>：保持原值不变不会修改；
                  如需更换主机或路径，请重新输入包含真实敏感参数的完整 URL，仅在原脱敏地址上局部修改会被拒绝。
                </p>
              </div>
            </template>
          </div>
          <p v-else class="rounded-xl border border-dashed border-line px-4 py-6 text-center text-xs text-slate-500">
            该通道类型暂无可配置参数。
          </p>
        </div>

        <template #footer>
          <p class="mr-auto text-[11px] text-slate-500">
            {{ channelEditingId ? '保存后将立即用于后续投递。' : '保存后可在订阅矩阵中为该通道勾选事件。' }}
          </p>
          <button v-if="channelEditingId" type="button" class="btn btn-xs" @click="testEditingChannel">测试发送</button>
          <button type="button" class="btn btn-xs" @click="resetChannelForm">取消</button>
          <button type="button" class="btn-primary btn-xs" :disabled="channelSaving" @click="saveChannel">
            {{ channelSaving ? '保存中…' : '保存通道' }}
          </button>
        </template>
      </BaseModal>
    </div>

    <!-- 投递记录 -->
    <section
      v-else-if="activeTab === 'deliveries'"
      id="panel-deliveries"
      role="tabpanel"
      aria-labelledby="tab-deliveries"
      class="card overflow-hidden"
    >
      <header class="flex flex-wrap items-center justify-between gap-3 border-b border-line-soft px-5 py-4">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="panel-title">外部推送投递记录</h2>
            <span class="tag">共 {{ deliveryTotal }} 条</span>
          </div>
          <p class="mt-1 text-xs leading-relaxed text-slate-500">查看外部通道的发送结果、HTTP 状态与重试次数。</p>
        </div>
        <button type="button" class="btn btn-xs" :disabled="deliveryLoading" @click="loadDeliveries">
          <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M20 11a8 8 0 1 0-2.34 5.66M20 5v6h-6" />
          </svg>
          {{ deliveryLoading ? '刷新中…' : '刷新' }}
        </button>
      </header>

      <div v-if="deliveries.length" class="overflow-x-auto">
        <table class="table-shell min-w-[720px]">
          <thead>
            <tr>
              <th class="th w-[25%]">事件</th>
              <th class="th w-[11%]">状态</th>
              <th class="th w-[15%]">通道</th>
              <th class="th w-[9%]">HTTP</th>
              <th class="th w-[8%]">重试</th>
              <th class="th w-[20%]">错误信息</th>
              <th class="th w-[12%]">时间</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in deliveries" :key="item.id">
              <td class="td">
                <p class="text-xs font-medium text-ink">{{ item.title }}</p>
                <p class="mt-0.5 text-[11px] text-slate-500">{{ eventDisplayName(item.event_type) }}</p>
              </td>
              <td class="td">
                <span class="inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium" :class="deliveryStatusTone(item.status)">
                  {{ deliveryStatusLabel(item.status) }}
                </span>
              </td>
              <td class="td truncate text-xs text-slate-600" :title="channelName(item.channel_id)">{{ channelName(item.channel_id) }}</td>
              <td class="td font-mono text-xs" :class="httpTone(item.http_status)">{{ item.http_status ?? '—' }}</td>
              <td class="td text-xs tabular-nums text-slate-600">{{ item.attempts }}</td>
              <td class="td truncate text-xs text-rose-500" :title="item.error_message ?? ''">{{ item.error_message ?? '—' }}</td>
              <td class="td whitespace-nowrap text-xs tabular-nums text-slate-500">{{ formatDateTime(item.created_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState v-else title="暂无外部投递记录" description="配置外部通道并开启外部推送后，投递结果会在这里展示。" />
      <PaginationBar
        v-if="deliveryTotal > 0"
        :total="deliveryTotal"
        :page="deliveryPage"
        :page-size="deliveryPageSize"
        unit="次投递"
        :loading="deliveryLoading"
        @update:page="onDeliveryPage"
        @update:page-size="onDeliveryPageSize"
      />
    </section>

    <!-- 账号安全 -->
    <div
      v-else-if="activeTab === 'security'"
      id="panel-security"
      role="tabpanel"
      aria-labelledby="tab-security"
      class="grid items-start gap-4 min-[900px]:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)]"
    >
      <section class="card overflow-hidden">
        <header class="border-b border-line-soft px-5 py-4">
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="panel-title">修改密码</h2>
            <span class="tag">账号安全</span>
          </div>
          <p class="mt-1 text-xs leading-relaxed text-slate-500">
            修改成功后当前会话会自动刷新，其他已登录会话需要使用新密码重新登录。
          </p>
        </header>
        <form class="space-y-4 px-5 py-4" @submit.prevent="changePassword">
          <div class="grid gap-3 sm:grid-cols-2">
            <div class="sm:col-span-2">
              <label for="pwd-current" class="label">原密码</label>
              <input
                id="pwd-current"
                v-model="pwdForm.oldPassword"
                :type="pwdVisible ? 'text' : 'password'"
                class="input w-full"
                autocomplete="current-password"
                placeholder="请输入当前密码"
              />
            </div>
            <div>
              <label for="pwd-new" class="label">新密码</label>
              <input
                id="pwd-new"
                v-model="pwdForm.newPassword"
                :type="pwdVisible ? 'text' : 'password'"
                class="input w-full"
                autocomplete="new-password"
                placeholder="至少 8 位"
                :aria-invalid="pwdTooShort || undefined"
                aria-describedby="pwd-rule"
              />
            </div>
            <div>
              <label for="pwd-confirm" class="label">确认新密码</label>
              <input
                id="pwd-confirm"
                v-model="pwdForm.confirmPassword"
                :type="pwdVisible ? 'text' : 'password'"
                class="input w-full"
                autocomplete="new-password"
                placeholder="再次输入新密码"
                :aria-invalid="pwdMismatch || undefined"
                aria-describedby="pwd-rule"
              />
            </div>
          </div>
          <div class="flex flex-wrap items-center justify-between gap-2">
            <button type="button" class="btn btn-xs" :aria-pressed="pwdVisible" @click="pwdVisible = !pwdVisible">
              {{ pwdVisible ? '隐藏密码' : '显示密码' }}
            </button>
            <button type="submit" class="btn-primary" :disabled="pwdSaving">
              {{ pwdSaving ? '提交中…' : '修改密码' }}
            </button>
          </div>
          <p id="pwd-rule" class="text-[11px] leading-relaxed" :class="pwdTooShort || pwdMismatch ? 'text-rose-600' : 'text-slate-500'">
            <template v-if="pwdTooShort">新密码长度至少为 8 位；</template>
            <template v-else-if="pwdMismatch">两次输入的新密码不一致；</template>
            建议混合大小写字母、数字与符号，且不要与其他平台共用。
          </p>
        </form>
      </section>

      <section class="card overflow-hidden">
        <header class="border-b border-line-soft px-5 py-4">
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="panel-title">账号信息</h2>
            <span class="tag">只读</span>
          </div>
          <p class="mt-1 text-xs leading-relaxed text-slate-500">当前登录账号与权限概览。</p>
        </header>
        <dl class="divide-y divide-line-soft text-xs">
          <div class="flex items-center justify-between gap-3 px-5 py-3">
            <dt class="text-slate-500">当前账号</dt>
            <dd class="truncate font-mono font-medium text-ink">{{ auth.username }}</dd>
          </div>
          <div class="flex items-center justify-between gap-3 px-5 py-3">
            <dt class="text-slate-500">显示名称</dt>
            <dd class="truncate font-medium text-ink">{{ auth.displayName }}</dd>
          </div>
          <div class="flex items-start justify-between gap-3 px-5 py-3">
            <dt class="shrink-0 text-slate-500">角色</dt>
            <dd class="flex flex-wrap justify-end gap-1">
              <span v-for="role in auth.roles" :key="role" class="tag">{{ role }}</span>
              <span v-if="!auth.roles.length" class="text-slate-400">—</span>
            </dd>
          </div>
          <div class="flex items-center justify-between gap-3 px-5 py-3">
            <dt class="text-slate-500">通知权限</dt>
            <dd>
              <span
                class="inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-medium"
                :class="auth.can('notification:read') ? 'border-emerald-200 bg-emerald-50 text-emerald-700' : 'border-amber-200 bg-amber-50 text-amber-700'"
              >
                <span class="h-1.5 w-1.5 rounded-full" :class="auth.can('notification:read') ? 'bg-emerald-500' : 'bg-amber-500'" aria-hidden="true" />
                {{ auth.can('notification:read') ? '已授权' : '待授权' }}
              </span>
            </dd>
          </div>
        </dl>
      </section>
    </div>

    <!-- MCP 令牌 -->
    <div
      v-else
      id="panel-tokens"
      role="tabpanel"
      aria-labelledby="tab-tokens"
      class="space-y-4"
    >
      <section class="card overflow-hidden">
        <header class="flex flex-wrap items-center justify-between gap-3 border-b border-line-soft px-5 py-4">
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-2">
              <h2 class="panel-title">我的 MCP 令牌</h2>
              <span class="tag">{{ tokenList.length }} 个</span>
              <span class="tag">{{ tokenActiveCount }} 个有效</span>
            </div>
            <p class="mt-1 text-xs leading-relaxed text-slate-500">
              点击令牌卡片可再次查看完整令牌并复制 mcpServers 配置，供外部 AI 编程助手与自动化脚本接入。
            </p>
          </div>
          <button type="button" class="btn-primary btn-xs shrink-0" @click="tokenCreateOpen = true">
            <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M12 5v14M5 12h14" />
            </svg>
            创建 MCP
          </button>
        </header>
        <McpTokenList :tokens="tokenList" :loading="tokenLoading" @revoked="loadTokens">
          <template #empty-action>
            <button type="button" class="btn-primary btn-xs" @click="tokenCreateOpen = true">创建 MCP</button>
          </template>
        </McpTokenList>
      </section>
    </div>

    <MyMcpTokensModal :open="tokenCreateOpen" mode="create" @close="closeTokenCreate" />
  </section>
</template>
