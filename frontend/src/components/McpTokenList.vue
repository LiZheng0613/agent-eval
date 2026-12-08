<script setup lang="ts">
/**
 * MCP 令牌列表（ARCH-001 §7）：展示本人已签发的 PROJECT / USER / GLOBAL 令牌并支持吊销。
 * 明文令牌仅在签发时返回一次，此处只展示前缀。
 */
import { ref } from 'vue'
import { ApiError } from '../api/client'
import { onboardingApi } from '../api/onboarding'
import { useConfirm } from '../composables/useConfirm'
import { useToastStore } from '../stores/toast'
import type { ApiTokenItem } from '../types'

const toast = useToastStore()
const confirm = useConfirm()
const tokens = ref<ApiTokenItem[]>([])
const loading = ref(false)

async function load(): Promise<void> {
  loading.value = true
  try {
    tokens.value = await onboardingApi.tokens.list()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载令牌失败')
  } finally {
    loading.value = false
  }
}

void load()

async function revoke(token: ApiTokenItem): Promise<void> {
  // AUDIT-059：个人令牌吊销不可撤销，必须二次确认；取消时不发任何请求。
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
    await load()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '吊销失败')
  }
}

function scopeLabel(token: ApiTokenItem): string {
  if (token.scope_type === 'GLOBAL') return '全局 ae_adm_'
  if (token.scope_type === 'USER') return '个人多项目'
  return '单项目'
}

function statusOf(token: ApiTokenItem): { label: string; cls: string } {
  if (token.revoked_at) return { label: '已吊销', cls: 'bg-slate-100 text-slate-500' }
  if (token.expires_at && new Date(token.expires_at).getTime() < Date.now()) return { label: '已过期', cls: 'bg-rose-50 text-rose-600' }
  return { label: '有效', cls: 'bg-emerald-50 text-emerald-600' }
}

defineExpose({ refresh: load })
</script>

<template>
  <div class="overflow-x-auto rounded-xl border border-line bg-white">
    <table class="table-shell min-w-[620px]">
      <thead>
        <tr>
          <th class="th">名称</th>
          <th class="th w-[92px]">类型</th>
          <th class="th w-[150px]">前缀</th>
          <th class="th">权限范围</th>
          <th class="th w-[72px]">状态</th>
          <th class="th w-[64px] text-right">操作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-if="loading"><td colspan="6" class="px-3 py-5 text-center text-xs text-slate-400">加载中…</td></tr>
        <tr v-else-if="!tokens.length"><td colspan="6" class="px-3 py-5 text-center text-xs text-slate-400">暂无令牌</td></tr>
        <tr v-for="token in tokens" v-else :key="token.id">
          <td class="td">
            <p class="max-w-[200px] truncate whitespace-nowrap text-xs font-medium text-ink" :title="token.name">{{ token.name }}</p>
          </td>
          <td class="td whitespace-nowrap text-xs">{{ scopeLabel(token) }}</td>
          <td class="td whitespace-nowrap font-mono text-[11px] text-slate-600">{{ token.token_prefix }}…</td>
          <td class="td max-w-[240px] truncate font-mono text-[11px] text-slate-600" :title="token.scopes.join(', ')">{{ token.scopes.join(', ') }}</td>
          <td class="td">
            <span class="inline-flex items-center gap-1 whitespace-nowrap rounded-full px-2 py-0.5 text-[11px] font-medium" :class="statusOf(token).cls">{{ statusOf(token).label }}</span>
          </td>
          <td class="td whitespace-nowrap text-right">
            <button v-if="!token.revoked_at" type="button" class="btn-danger btn-xs" @click="revoke(token)">吊销</button>
            <span v-else class="text-[11px] text-slate-400">—</span>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
