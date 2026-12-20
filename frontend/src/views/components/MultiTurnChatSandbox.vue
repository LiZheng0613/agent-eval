<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { api } from '../../api'
import { onboardingApi } from '../../api/onboarding'
import JsonViewer from '../../components/JsonViewer.vue'
import SelectButton from '../../components/SelectButton.vue'
import TraceIcon from './case-trace/TraceIcon.vue'
import type { DebugHistoryMessage, EnvDebugChatResult, TestCase, TurnItem } from '../../types'
import { copyText } from '../../utils/clipboard'
import { errorMessage } from '../../utils/errors'
import { formatMs } from '../../utils/format'
import { useToastStore } from '../../stores/toast'

interface SandboxTurn {
  turn: number
  query: string
  answer: string
  ok: boolean
  message: string
  statusCode: number | null
  latencyMs: number | null
  sessionId: string | null
  sessionMode: string
  intent: string | null
  requestPreview: Record<string, unknown>
  response: Record<string, unknown>
  rawDbData: unknown
  variables: Record<string, string> | null
  expanded: boolean
}

interface VarRow {
  key: string
  value: string
}

const props = withDefaults(
  defineProps<{
    environmentId: number | null
    environmentName?: string
    sessionMode?: string
    /** 可选参考用例列表（在环境管理弹窗中可选带入请求变量与首轮提问） */
    cases?: TestCase[]
    /** 默认绑定的用例 id */
    defaultCaseId?: number | null
    /** 固定使用某条用例的 id（如在用例调试工作台内） */
    lockedCaseId?: number | null
    /** 是否走 DEV → QA 同域代理调试接口 */
    proxyMode?: boolean
    /** 是否显示「写入当前用例 turns」按钮 */
    allowApplyToCase?: boolean
    /** 是否显示「另存为静态多轮用例」按钮 */
    allowSaveNewCase?: boolean
    /** 聊天区最大高度样式 */
    bodyHeightClass?: string
  }>(),
  {
    environmentName: '',
    sessionMode: 'SERVER_RETURNED',
    cases: () => [],
    defaultCaseId: null,
    lockedCaseId: null,
    proxyMode: false,
    allowApplyToCase: false,
    allowSaveNewCase: true,
    bodyHeightClass: 'h-[420px]',
  },
)

const emit = defineEmits<{
  (e: 'apply-turns', turns: TurnItem[]): void
  (e: 'save-as-case', payload: { turns: TurnItem[]; environmentId: number | null }): void
}>()

const toast = useToastStore()

const selectedCaseId = ref<number | null>(props.lockedCaseId ?? props.defaultCaseId ?? null)
const sessionId = ref<string | null>(null)
const resolvedMode = ref<string>(props.sessionMode || 'SERVER_RETURNED')
const turns = ref<SandboxTurn[]>([])
const draftQuery = ref('')
const sending = ref(false)
const showVars = ref(false)
const varRows = ref<VarRow[]>([])
const scrollEl = ref<HTMLElement | null>(null)

watch(
  () => [props.environmentId, props.proxyMode],
  () => {
    resetSession(false)
  },
)

watch(
  () => props.lockedCaseId,
  (val) => {
    if (val != null) selectedCaseId.value = val
  },
)

watch(
  () => props.sessionMode,
  (val) => {
    if (val && !turns.value.length) resolvedMode.value = val
  },
)

const caseOptions = computed(() => [
  { label: '不绑定用例（直接开聊）', value: '' },
  ...(props.cases ?? []).map((item) => ({
    label: `${item.code} · ${item.name}`,
    value: String(item.id),
  })),
])

const selectedCaseIdStr = computed({
  get: () => (selectedCaseId.value ? String(selectedCaseId.value) : ''),
  set: (value: string) => {
    const parsed = value ? Number(value) : null
    selectedCaseId.value = parsed && Number.isFinite(parsed) ? parsed : null
    const matched = (props.cases ?? []).find((c) => c.id === selectedCaseId.value)
    if (matched && !turns.value.length && !draftQuery.value.trim()) {
      draftQuery.value =
        matched.query || matched.initial_query || matched.turns?.[0]?.query || ''
    }
  },
})

const nextTurnNo = computed(() => turns.value.length + 1)

const activeVarCount = computed(
  () => varRows.value.filter((row) => row.key.trim()).length,
)

function buildDebugVariables(): Record<string, string> | null {
  const result: Record<string, string> = {}
  for (const row of varRows.value) {
    const key = row.key.trim()
    if (key) result[key] = row.value
  }
  return Object.keys(result).length ? result : null
}

function addVarRow(): void {
  varRows.value.push({ key: '', value: '' })
  showVars.value = true
}

function removeVarRow(index: number): void {
  varRows.value.splice(index, 1)
}

function buildHistory(): DebugHistoryMessage[] {
  const history: DebugHistoryMessage[] = []
  for (const item of turns.value) {
    history.push({ role: 'user', content: item.query })
    history.push({ role: 'assistant', content: item.answer })
  }
  return history
}

async function scrollToBottom(): Promise<void> {
  await nextTick()
  if (scrollEl.value) {
    scrollEl.value.scrollTop = scrollEl.value.scrollHeight
  }
}

async function sendMessage(): Promise<void> {
  if (!props.environmentId) {
    toast.error('请先选择执行环境')
    return
  }
  const query = draftQuery.value.trim()
  if (!query || sending.value) return

  const currentTurn = nextTurnNo.value
  const history = buildHistory()
  const debugVariables = buildDebugVariables()
  const caseId = props.lockedCaseId ?? selectedCaseId.value ?? undefined

  sending.value = true
  try {
    let res: EnvDebugChatResult
    if (props.proxyMode) {
      const raw = await onboardingApi.environments.domainDebugChat(props.environmentId, {
        case_id: caseId ?? null,
        query,
        debug_variables: debugVariables,
        session_id: sessionId.value,
        history,
        turn: currentTurn,
      })
      res = raw as unknown as EnvDebugChatResult
    } else {
      res = await api.environments.debugChat(props.environmentId, {
        case_id: caseId ?? null,
        query,
        debug_variables: debugVariables,
        session_id: sessionId.value,
        history,
        turn: currentTurn,
      })
    }

    if (res.session_id) {
      sessionId.value = res.session_id
    }
    if (res.session_mode_resolved) {
      resolvedMode.value = res.session_mode_resolved
    }

    turns.value.push({
      turn: currentTurn,
      query,
      answer: res.final_answer ?? (res.ok ? '（被测接口未返回回复正文）' : res.message),
      ok: Boolean(res.ok),
      message: res.message || '',
      statusCode: res.status_code ?? null,
      latencyMs: res.latency_ms ?? null,
      sessionId: res.session_id ?? sessionId.value,
      sessionMode: res.session_mode_resolved || resolvedMode.value,
      intent: res.intent ?? null,
      requestPreview: res.request_preview || {},
      response: res.response || {},
      rawDbData: res.raw_db_data ?? null,
      variables: debugVariables,
      expanded: false,
    })
    draftQuery.value = ''
    await scrollToBottom()
    if (!res.ok) {
      toast.error(`第 ${currentTurn} 轮调用失败：${res.message}`)
    }
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    sending.value = false
  }
}

function resetSession(notify = true): void {
  turns.value = []
  sessionId.value = null
  resolvedMode.value = props.sessionMode || 'SERVER_RETURNED'
  if (notify) toast.info('已重置会话，下一条消息将开启新 session')
}

async function copySessionId(): Promise<void> {
  if (!sessionId.value) return
  const ok = await copyText(sessionId.value)
  if (ok) toast.success('已复制 session_id')
}

function exportTurnsPayload(): TurnItem[] {
  return turns.value.map((item) => ({
    index: item.turn,
    query: item.query,
    expected_answer: '',
    notes: item.answer ? `试聊参考回复：${item.answer.slice(0, 120)}` : undefined,
    turn_vars: item.variables && Object.keys(item.variables).length ? item.variables : undefined,
  }))
}

function onApplyToCase(): void {
  if (!turns.value.length) return
  emit('apply-turns', exportTurnsPayload())
}

function onSaveNewCase(): void {
  if (!turns.value.length) return
  emit('save-as-case', {
    turns: exportTurnsPayload(),
    environmentId: props.environmentId,
  })
}

function onKeydown(event: KeyboardEvent): void {
  if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
    event.preventDefault()
    void sendMessage()
  }
}
</script>

<template>
  <div class="flex flex-col overflow-hidden rounded-2xl border border-line bg-white shadow-sm">
    <!-- 顶部会话状态条 -->
    <div class="flex flex-wrap items-center gap-2 border-b border-line-soft bg-slate-50/80 px-4 py-2.5">
      <div class="flex min-w-0 items-center gap-2">
        <span class="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-lg bg-brand-soft text-brand">
          <TraceIcon name="bot" :size="13" />
        </span>
        <span class="truncate text-xs font-semibold text-ink">
          {{ environmentName || '多轮试聊沙盒' }}
        </span>
        <span class="rounded-full border border-line bg-white px-2 py-0.5 text-[10px] font-medium text-ink-muted">
          {{ resolvedMode === 'CLIENT_GENERATED' ? '客户端会话' : '服务端返回会话' }}
        </span>
        <span
          v-if="proxyMode"
          class="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-medium text-amber-700"
        >
          QA 代理脱敏
        </span>
      </div>

      <div class="ml-auto flex flex-wrap items-center gap-2">
        <!-- Session ID 实时回显 -->
        <button
          v-if="sessionId"
          type="button"
          class="inline-flex max-w-[200px] items-center gap-1.5 rounded-lg border border-brand-edge bg-brand-soft/60 px-2 py-1 font-mono text-[11px] text-brand-deep transition hover:bg-brand-soft"
          :title="`点击复制完整 session_id：${sessionId}`"
          @click="copySessionId"
        >
          <span class="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" />
          <span class="truncate">{{ sessionId }}</span>
        </button>
        <span
          v-else
          class="rounded-lg border border-dashed border-line-strong px-2 py-1 font-mono text-[11px] text-ink-faint"
        >
          首轮待建立 session
        </span>

        <span class="rounded-full bg-slate-200/70 px-2 py-0.5 font-mono text-[10px] font-semibold text-ink-soft">
          已聊 {{ turns.length }} 轮
        </span>

        <button
          type="button"
          class="rounded-lg border border-line bg-white px-2.5 py-1 text-[11px] font-medium text-ink-soft transition hover:border-line-strong hover:text-ink disabled:opacity-40"
          :disabled="!turns.length && !sessionId"
          @click="resetSession()"
        >
          重置新会话
        </button>

        <button
          v-if="allowApplyToCase"
          type="button"
          class="rounded-lg border border-brand-edge bg-brand-soft px-2.5 py-1 text-[11px] font-medium text-brand-deep transition hover:bg-brand hover:text-white disabled:opacity-40"
          :disabled="!turns.length"
          @click="onApplyToCase"
        >
          写入当前用例
        </button>

        <button
          v-if="allowSaveNewCase"
          type="button"
          class="rounded-lg bg-brand px-2.5 py-1 text-[11px] font-medium text-white transition hover:bg-brand-deep disabled:opacity-40"
          :disabled="!turns.length"
          @click="onSaveNewCase"
        >
          固化为静态多轮用例
        </button>
      </div>
    </div>

    <!-- 可选参考用例绑定行（非锁定模式且有可选用例时） -->
    <div
      v-if="!lockedCaseId && cases.length"
      class="flex flex-wrap items-center gap-2 border-b border-line-soft bg-white px-4 py-2 text-xs"
    >
      <span class="shrink-0 text-[11px] font-medium text-ink-muted">参考用例变量</span>
      <div class="w-72 max-w-full">
        <select v-model="selectedCaseIdStr" class="input !py-1.5 text-xs">
          <SelectButton />
          <option v-for="opt in caseOptions" :key="opt.value" :value="opt.value">
            {{ opt.label }}
          </option>
        </select>
      </div>
      <span class="text-[11px] text-ink-faint">
        可选：带入用例级请求变量，发送时不落执行记录
      </span>
    </div>

    <!-- 中部多轮对话气泡流 -->
    <div
      ref="scrollEl"
      class="flex-1 space-y-4 overflow-y-auto bg-canvas/55 px-4 py-4"
      :class="bodyHeightClass"
    >
      <div
        v-if="!turns.length && !sending"
        class="flex h-full flex-col items-center justify-center text-center"
      >
        <div class="mb-3 flex h-11 w-11 items-center justify-center rounded-2xl border border-line bg-white text-brand shadow-xs">
          <TraceIcon name="bot" :size="20" />
        </div>
        <p class="text-sm font-medium text-ink">开始多轮交互调试</p>
        <p class="mt-1 max-w-md text-xs leading-relaxed text-ink-muted">
          自动延续 <code class="font-mono text-brand-deep">session_id</code> 与
          <code class="font-mono text-brand-deep">history</code> 上下文，可逐轮验证多轮会话记忆、改口追问与模板渲染；聊出典型路径后可一键固化为静态多轮回归用例。
        </p>
      </div>

      <template v-for="item in turns" :key="item.turn">
        <!-- 轮次分隔线 -->
        <div class="flex items-center gap-2">
          <span class="rounded-md bg-white px-2 py-0.5 font-mono text-[10px] font-semibold text-ink-muted ring-1 ring-line">
            T{{ item.turn }}
          </span>
          <span v-if="item.intent" class="rounded-full bg-brand-soft px-2 py-0.5 text-[10px] font-medium text-brand-deep">
            {{ item.intent }}
          </span>
          <span class="h-px flex-1 bg-line-soft" />
          <span class="font-mono text-[10px] text-ink-faint">
            {{ item.latencyMs != null ? formatMs(item.latencyMs) : '—' }}
            <template v-if="item.statusCode"> · HTTP {{ item.statusCode }}</template>
          </span>
        </div>

        <!-- 用户气泡（右侧） -->
        <div class="flex justify-end gap-2.5">
          <div class="max-w-[78%] rounded-2xl rounded-tr-sm bg-brand px-3.5 py-2.5 text-[13px] leading-relaxed text-white shadow-xs">
            <p class="whitespace-pre-wrap break-words">{{ item.query }}</p>
            <div v-if="item.variables" class="mt-1.5 flex flex-wrap gap-1 border-t border-white/20 pt-1.5">
              <span
                v-for="(val, key) in item.variables"
                :key="key"
                class="rounded bg-white/15 px-1.5 py-0.5 font-mono text-[10px] text-white/90"
              >
                {{ key }}={{ val }}
              </span>
            </div>
          </div>
          <div class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-brand-soft text-brand">
            <TraceIcon name="user" :size="13" />
          </div>
        </div>

        <!-- Agent 气泡（左侧） -->
        <div class="flex items-start gap-2.5">
          <div class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-line bg-white text-ink-soft">
            <TraceIcon name="bot" :size="13" />
          </div>
          <div class="min-w-0 max-w-[82%] flex-1 rounded-2xl rounded-tl-sm border border-line bg-white px-3.5 py-2.5 shadow-xs">
            <div class="mb-1.5 flex flex-wrap items-center gap-2">
              <span class="text-xs font-semibold text-ink">Agent</span>
              <span
                class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                :class="
                  item.ok
                    ? 'bg-emerald-50 text-emerald-700 ring-1 ring-emerald-200/80'
                    : 'bg-rose-50 text-rose-700 ring-1 ring-rose-200/80'
                "
              >
                {{ item.ok ? '成功' : '失败' }}
              </span>
              <span
                v-if="item.sessionId"
                class="max-w-[160px] truncate font-mono text-[10px] text-ink-faint"
                :title="item.sessionId"
              >
                sid: {{ item.sessionId }}
              </span>
              <button
                type="button"
                class="ml-auto text-[11px] font-medium text-brand transition hover:text-brand-deep"
                @click="item.expanded = !item.expanded"
              >
                {{ item.expanded ? '收起报文 ▲' : '报文与提取 ▼' }}
              </button>
            </div>

            <p class="whitespace-pre-wrap break-words text-[13px] leading-relaxed text-ink-soft">
              {{ item.answer }}
            </p>

            <!-- 按需展开的报文与响应详情 -->
            <div v-if="item.expanded" class="mt-3 space-y-2.5 border-t border-line-soft pt-2.5">
              <div>
                <p class="mb-1 text-[10px] font-semibold uppercase tracking-wide text-ink-muted">
                  请求报文（第 {{ item.turn }} 轮）
                </p>
                <div class="max-h-48 overflow-auto rounded-xl border border-line-soft bg-slate-50/80 p-2">
                  <JsonViewer :value="item.requestPreview" />
                </div>
              </div>
              <div>
                <p class="mb-1 text-[10px] font-semibold uppercase tracking-wide text-ink-muted">
                  响应与提取结果
                </p>
                <div class="max-h-48 overflow-auto rounded-xl border border-line-soft bg-slate-50/80 p-2">
                  <JsonViewer :value="item.response" />
                </div>
              </div>
            </div>
          </div>
        </div>
      </template>

      <!-- 发送中等待气泡 -->
      <div v-if="sending" class="flex items-center gap-2.5">
        <div class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-line bg-white text-brand">
          <TraceIcon name="bot" :size="13" />
        </div>
        <div class="inline-flex items-center gap-2 rounded-2xl border border-line bg-white px-3.5 py-2 text-xs text-ink-muted shadow-xs">
          <span class="h-2 w-2 animate-pulse rounded-full bg-brand" />
          正在发送第 {{ nextTurnNo }} 轮请求…
        </div>
      </div>
    </div>

    <!-- 轮级临时变量折叠区 -->
    <div v-if="showVars" class="border-t border-line-soft bg-slate-50/70 px-4 py-2.5">
      <div class="mb-2 flex items-center justify-between">
        <span class="text-[11px] font-medium text-ink-soft">
          本轮临时变量（覆盖用例变量，可用于测试轮间切账号/参数）
        </span>
        <button
          type="button"
          class="text-[11px] font-medium text-brand hover:text-brand-deep"
          @click="addVarRow"
        >
          + 添加变量
        </button>
      </div>
      <div v-if="!varRows.length" class="text-[11px] text-ink-faint">
        暂无临时变量，点击右上角「+ 添加变量」按需注入。
      </div>
      <div v-else class="space-y-1.5">
        <div v-for="(row, idx) in varRows" :key="idx" class="flex items-center gap-2">
          <input
            v-model="row.key"
            type="text"
            placeholder="变量名（如 user_id）"
            class="w-40 rounded-lg border border-line bg-white px-2.5 py-1 font-mono text-xs text-ink focus:border-brand focus:outline-none"
          />
          <input
            v-model="row.value"
            type="text"
            placeholder="变量值"
            class="flex-1 rounded-lg border border-line bg-white px-2.5 py-1 font-mono text-xs text-ink focus:border-brand focus:outline-none"
          />
          <button
            type="button"
            class="rounded-lg px-2 py-1 text-xs text-ink-faint transition hover:bg-rose-50 hover:text-rose-600"
            @click="removeVarRow(idx)"
          >
            移除
          </button>
        </div>
      </div>
    </div>

    <!-- 底部发送栏 -->
    <div class="border-t border-line bg-white px-4 py-3">
      <div class="flex items-end gap-2.5">
        <div class="flex-1">
          <textarea
            v-model="draftQuery"
            rows="2"
            :disabled="sending || !environmentId"
            placeholder="输入本轮提问…（Ctrl + Enter 发送，自动延续当前多轮 session 与历史上下文）"
            class="w-full resize-none rounded-xl border border-line bg-slate-50/50 px-3 py-2 text-[13px] leading-relaxed text-ink transition placeholder:text-ink-faint focus:border-brand focus:bg-white focus:outline-none disabled:opacity-50"
            @keydown="onKeydown"
          />
          <div class="mt-1.5 flex items-center justify-between">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg px-2 py-0.5 text-[11px] font-medium transition"
              :class="
                showVars || activeVarCount
                  ? 'bg-brand-soft text-brand-deep'
                  : 'text-ink-muted hover:bg-slate-100 hover:text-ink'
              "
              @click="showVars = !showVars"
            >
              轮级变量
              <span v-if="activeVarCount" class="rounded-full bg-brand px-1.5 text-[10px] text-white">
                {{ activeVarCount }}
              </span>
            </button>
            <span class="text-[10px] text-ink-faint">第 {{ nextTurnNo }} 轮 · 不落正式统计</span>
          </div>
        </div>

        <button
          type="button"
          :disabled="sending || !environmentId || !draftQuery.trim()"
          class="mb-5 inline-flex h-10 shrink-0 items-center justify-center rounded-xl bg-brand px-4 text-xs font-semibold text-white shadow-xs transition hover:bg-brand-deep disabled:cursor-not-allowed disabled:opacity-45"
          @click="sendMessage"
        >
          {{ sending ? '发送中…' : `发送 T${nextTurnNo}` }}
        </button>
      </div>
    </div>
  </div>
</template>
