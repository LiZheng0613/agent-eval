<script setup lang="ts">
/**
 * MCP 令牌详情：持有人再次查看完整令牌并复制，支持一键复制 mcpServers JSON。
 */
import { computed, ref } from 'vue'
import { copyText } from '../utils/clipboard'
import { formatDateTime } from '../utils/format'
import { mcpConfigScopeHint, mcpServersJson } from '../utils/mcpToken'
import BaseModal from './BaseModal.vue'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import type { ApiTokenItem } from '../types'

const props = defineProps<{ open: boolean; token: ApiTokenItem | null; secret: string }>()
const emit = defineEmits<{ (e: 'close'): void }>()
const toast = useToastStore()
const workspace = useWorkspaceStore()

const show = computed({
  get: () => props.open,
  set: (value: boolean) => {
    if (!value) emit('close')
  },
})

const copyingToken = ref(false)
const copyingJson = ref(false)

const scopeLabel = computed(() => {
  const type = props.token?.scope_type
  if (type === 'GLOBAL') return '超管全局令牌'
  if (type === 'USER') return '个人多项目令牌'
  return '单项目令牌'
})

const status = computed(() => {
  const token = props.token
  if (!token) return { label: '—', cls: 'bg-slate-100 text-slate-500' }
  if (token.revoked_at) return { label: '已吊销', cls: 'bg-slate-100 text-slate-500' }
  if (token.expires_at && new Date(token.expires_at).getTime() < Date.now()) {
    return { label: '已过期', cls: 'bg-rose-50 text-rose-600' }
  }
  return { label: '有效', cls: 'bg-emerald-50 text-emerald-600' }
})

/** 该令牌生成的连接配置可访问哪些项目；多项目配置用警示色提示误操作风险 */
const scopeHint = computed(() => {
  const token = props.token
  if (!token) return { text: '', multi: false }
  const text = mcpConfigScopeHint(token, (id) =>
    workspace.projects.find((project) => project.id === id)?.name ?? String(id),
  )
  return { text, multi: text.includes('多个项目') }
})

async function copyToken(): Promise<void> {
  if (!props.secret) return
  copyingToken.value = true
  const ok = await copyText(props.secret)
  copyingToken.value = false
  if (ok) toast.success('令牌已复制')
  else toast.error('复制失败，请手动选择文本复制')
}

async function copyJson(): Promise<void> {
  if (!props.token) return
  copyingJson.value = true
  const ok = await copyText(mcpServersJson({ ...props.token, token: props.secret }))
  copyingJson.value = false
  if (ok) toast.success('mcpServers 配置已复制')
  else toast.error('复制失败，请手动选择文本复制')
}
</script>

<template>
  <BaseModal v-model="show" title="MCP 令牌详情" subtitle="完整令牌仅在本人会话内解密展示，查看行为会写入审计日志" width="md">
    <div v-if="token" class="space-y-4">
      <div class="grid gap-3 rounded-xl border border-line-soft bg-canvas/40 p-3.5 text-[11px] sm:grid-cols-2">
        <div class="min-w-0">
          <p class="text-slate-500">名称</p>
          <p class="mt-0.5 truncate font-medium text-ink" :title="token.name">{{ token.name }}</p>
        </div>
        <div class="min-w-0">
          <p class="text-slate-500">类型</p>
          <p class="mt-0.5 font-medium text-ink">{{ scopeLabel }}</p>
        </div>
        <div class="min-w-0">
          <p class="text-slate-500">状态</p>
          <span class="mt-0.5 inline-flex items-center rounded-full px-2 py-0.5 font-medium" :class="status.cls">{{ status.label }}</span>
        </div>
        <div class="min-w-0">
          <p class="text-slate-500">有效期至</p>
          <p class="mt-0.5 text-ink">{{ token.expires_at ? formatDateTime(token.expires_at) : '长期有效' }}</p>
        </div>
        <div class="min-w-0 sm:col-span-2">
          <p class="text-slate-500">权限范围</p>
          <div class="mt-1 flex flex-wrap gap-1">
            <code
              v-for="code in token.scopes"
              :key="code"
              class="rounded border border-line-soft bg-white px-1.5 py-0.5 font-mono text-[10px] text-slate-600"
            >{{ code }}</code>
          </div>
        </div>
      </div>

      <div>
        <p class="label">完整令牌</p>
        <code class="block max-h-40 overflow-auto whitespace-pre-wrap break-all rounded-xl border border-line bg-white p-3 font-mono text-[11px] leading-relaxed text-ink">{{ secret }}</code>
        <div class="mt-2 flex flex-wrap gap-2">
          <button type="button" class="btn-primary btn-xs" :disabled="copyingToken" @click="copyToken">
            {{ copyingToken ? '复制中…' : '复制令牌' }}
          </button>
          <button type="button" class="btn btn-xs" :disabled="copyingJson" @click="copyJson">
            {{ copyingJson ? '复制中…' : '一键复制 mcpServers JSON' }}
          </button>
        </div>
        <p
          class="mt-2 rounded-lg px-2.5 py-1.5 text-[11px] leading-relaxed"
          :class="scopeHint.multi ? 'bg-amber-50 text-amber-800' : 'bg-emerald-50 text-emerald-800'"
        >
          {{ scopeHint.text }}
        </p>
      </div>

      <p class="rounded-xl border border-amber-200 bg-amber-50/70 px-3 py-2 text-[10.5px] leading-relaxed text-amber-800">
        请勿在公共场合或共享屏幕中展示令牌；若怀疑已泄露，请立即吊销并重新签发。
      </p>
    </div>
  </BaseModal>
</template>
