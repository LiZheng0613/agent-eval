<script setup lang="ts">
/**
 * MCP 令牌卡片列表（与「外部接收渠道」统一布局）：
 * 卡片点击查看完整令牌，支持吊销；可受控传入令牌集合（父级展示统计），也可自行加载。
 */
import { computed, ref } from 'vue'
import { ApiError } from '../api/client'
import { onboardingApi } from '../api/onboarding'
import { useConfirm } from '../composables/useConfirm'
import { useToastStore } from '../stores/toast'
import { formatDateTime } from '../utils/format'
import EmptyState from './EmptyState.vue'
import McpTokenDetailModal from './McpTokenDetailModal.vue'
import RowActions from './RowActions.vue'
import type { RowActionItem } from './RowActions.vue'
import type { ApiTokenItem } from '../types'

const props = defineProps<{ tokens?: ApiTokenItem[]; loading?: boolean }>()
const emit = defineEmits<{ (e: 'revoked', token: ApiTokenItem): void }>()

const toast = useToastStore()
const confirm = useConfirm()

const internalTokens = ref<ApiTokenItem[]>([])
const internalLoading = ref(false)
const revealingId = ref<number | null>(null)
const detailOpen = ref(false)
const detailToken = ref<ApiTokenItem | null>(null)
const detailSecret = ref('')

// 父级传入 tokens 即受控模式（由父级负责加载/刷新）；否则自行加载
const controlled = computed(() => props.tokens !== undefined)
const rows = computed(() => props.tokens ?? internalTokens.value)
const busy = computed(() => props.loading ?? internalLoading.value)

async function load(): Promise<void> {
  if (controlled.value) return
  internalLoading.value = true
  try {
    internalTokens.value = await onboardingApi.tokens.list()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载令牌失败')
  } finally {
    internalLoading.value = false
  }
}

void load()

async function viewToken(token: ApiTokenItem): Promise<void> {
  if (token.can_reveal === false) {
    toast.error('该令牌为历史版本，无法再次查看明文，请吊销后重新签发')
    return
  }
  if (revealingId.value !== null) return
  revealingId.value = token.id
  try {
    const res = await onboardingApi.tokens.reveal(token.id)
    detailToken.value = token
    detailSecret.value = res.token
    detailOpen.value = true
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '查看令牌失败')
  } finally {
    revealingId.value = null
  }
}

async function revoke(token: ApiTokenItem): Promise<void> {
  // 个人令牌吊销不可撤销，必须二次确认；取消时不发任何请求。
  const confirmed = await confirm({
    title: '吊销个人令牌',
    message: `确定吊销令牌「${token.name}」吗？`,
    detail: '吊销后使用该令牌的 MCP / API 客户端会立即失去访问权限，且无法恢复。',
    confirmText: '吊销',
    tone: 'danger',
    icon: 'warning',
  })
  if (!confirmed) return
  try {
    await onboardingApi.tokens.revoke(token.id)
    toast.success('令牌已吊销')
    emit('revoked', token)
    await load()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '吊销失败')
  }
}

function closeDetail(): void {
  detailOpen.value = false
  detailSecret.value = ''
  detailToken.value = null
}

function scopeLabel(token: ApiTokenItem): string {
  if (token.scope_type === 'GLOBAL') return '超管全局'
  if (token.scope_type === 'USER') return '个人多项目'
  return '单项目'
}

function statusOf(token: ApiTokenItem): { label: string; dot: string; text: string } {
  if (token.revoked_at) return { label: '已吊销', dot: 'bg-slate-300', text: 'text-slate-500' }
  if (token.expires_at && new Date(token.expires_at).getTime() < Date.now()) {
    return { label: '已过期', dot: 'bg-rose-500', text: 'text-rose-600' }
  }
  return { label: '有效', dot: 'bg-emerald-500', text: 'text-emerald-600' }
}

function rowActions(token: ApiTokenItem): RowActionItem[] {
  const actions: RowActionItem[] = [
    {
      key: 'view',
      label: revealingId.value === token.id ? '查看中…' : '查看',
      tone: 'primary',
      disabled: token.can_reveal === false || revealingId.value === token.id,
      title: token.can_reveal === false ? '历史令牌无法再次查看明文，请吊销后重新签发' : '查看并复制完整令牌',
      onSelect: () => void viewToken(token),
    },
  ]
  if (!token.revoked_at) {
    actions.push({
      key: 'revoke',
      label: '吊销',
      tone: 'danger',
      danger: true,
      onSelect: () => void revoke(token),
    })
  }
  return actions
}
defineExpose({ refresh: load })

</script>

<template>
  <div>
    <div v-if="busy && !rows.length" class="px-5 py-10 text-center text-xs text-slate-400">加载中…</div>
    <div v-else-if="rows.length" class="grid gap-3 p-4 md:grid-cols-2 xl:grid-cols-3">
      <article
        v-for="token in rows"
        :key="token.id"
        class="rounded-xl border p-3.5 transition"
        :class="detailToken?.id === token.id && detailOpen ? 'border-brand-edge bg-brand-soft/30' : 'border-line-soft hover:border-line'"
      >
        <div class="flex items-start gap-2">
          <button type="button" class="min-w-0 flex-1 rounded-lg text-left" @click="viewToken(token)">
            <span class="flex flex-wrap items-center gap-2">
              <span class="truncate text-[13px] font-semibold text-ink">{{ token.name }}</span>
              <span class="tag">{{ scopeLabel(token) }}</span>
              <span class="inline-flex items-center gap-1 text-[11px] font-medium" :class="statusOf(token).text">
                <span class="h-1.5 w-1.5 rounded-full" :class="statusOf(token).dot" aria-hidden="true" />
                {{ statusOf(token).label }}
              </span>
            </span>
            <span class="mt-1 block truncate font-mono text-[11px] text-slate-500" :title="token.token_prefix">{{ token.token_prefix }}…</span>
            <span class="mt-1 block truncate text-[11px] text-slate-500" :title="token.scopes.join(', ')">
              {{ token.scopes.length ? token.scopes.join(', ') : '未声明权限' }}
            </span>
            <span class="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10.5px] text-slate-400">
              <span>{{ token.expires_at ? `有效期至 ${formatDateTime(token.expires_at)}` : '长期有效' }}</span>
              <span>{{ token.last_used_at ? `最近使用 ${formatDateTime(token.last_used_at)}` : '从未使用' }}</span>
            </span>
          </button>
          <RowActions :items="rowActions(token)" />
        </div>
      </article>
    </div>
    <EmptyState v-else title="暂无 MCP 令牌" description="创建令牌后即可让外部 AI 编程助手与自动化脚本接入。">
      <slot name="empty-action" />
    </EmptyState>

    <McpTokenDetailModal
      :open="detailOpen"
      :token="detailToken"
      :secret="detailSecret"
      @close="closeDetail"
    />
  </div>
</template>
