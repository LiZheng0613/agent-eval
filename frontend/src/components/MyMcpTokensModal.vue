<script setup lang="ts">
/**
 * 我的 MCP 令牌弹窗（ARCH-001 §7 / §10）：
 * 全员管理本人 PROJECT / USER 令牌，超管可签发 GLOBAL bqb_adm_；签发后一键复制 mcpServers JSON。
 * 明文令牌仅签发时展示一次，列表只显示前缀。
 */
import { computed, ref, watch } from 'vue'
import { ApiError } from '../api/client'
import { onboardingApi } from '../api/onboarding'
import BaseModal from './BaseModal.vue'
import { useAuthStore } from '../stores/auth'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import type { ApiTokenItem } from '../types'
import { copyText } from '../utils/clipboard'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ (e: 'close'): void }>()

const auth = useAuthStore()
const workspace = useWorkspaceStore()
const toast = useToastStore()

const show = computed({ get: () => props.open, set: (v: boolean) => { if (!v) emit('close') } })
const tokens = ref<ApiTokenItem[]>([])
const loading = ref(false)
const issued = ref<ApiTokenItem | null>(null)
const copying = ref(false)

const scopeType = ref<'PROJECT' | 'USER' | 'GLOBAL'>('PROJECT')
const name = ref('')
const scopesText = ref('case:read')
const projectId = ref<number | null>(null)
const allowedProjectIds = ref<number[]>([])
const expiresDays = ref<number | null>(30)
const creating = ref(false)

const scopeOptions = computed(() => {
  const options: Array<{ value: 'PROJECT' | 'USER' | 'GLOBAL'; label: string; hint: string }> = [
    { value: 'PROJECT', label: '单项目令牌', hint: '锁定单个项目（bqb_pat_）' },
    { value: 'USER', label: '个人多项目令牌', hint: '覆盖本人有权访问的多个项目（bqb_pat_）' },
  ]
  if (auth.isAdmin) options.push({ value: 'GLOBAL', label: '超管全局令牌', hint: '全平台（bqb_adm_，强制有效期 ≤ 365 天）' })
  return options
})
const needsProject = computed(() => scopeType.value === 'PROJECT')
const needsExpiry = computed(() => scopeType.value === 'GLOBAL')
const canIssue = computed(
  () => name.value.trim().length > 0 && scopesText.value.trim().length > 0 && (!needsProject.value || projectId.value !== null),
)

watch(
  () => props.open,
  async (open) => {
    if (!open) return
    issued.value = null
    if (projectId.value === null && workspace.projects.length) projectId.value = workspace.projects[0].id
    await load()
  },
)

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

function parseScopes(): string[] {
  return Array.from(new Set(scopesText.value.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean)))
}

async function createToken(): Promise<void> {
  if (!canIssue.value || creating.value) return
  creating.value = true
  try {
    const created = await onboardingApi.tokens.create({
      name: name.value.trim(),
      scopes: parseScopes(),
      scope_type: scopeType.value,
      project_id: needsProject.value ? projectId.value : null,
      allowed_project_ids: scopeType.value === 'USER' && allowedProjectIds.value.length ? allowedProjectIds.value : null,
      expires_in_days: needsExpiry.value ? (expiresDays.value ?? 30) : null,
    })
    issued.value = created
    name.value = ''
    await load()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '签发失败')
  } finally {
    creating.value = false
  }
}

async function revoke(token: ApiTokenItem): Promise<void> {
  try {
    await onboardingApi.tokens.revoke(token.id)
    toast.success('令牌已吊销')
    await load()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '吊销失败')
  }
}

function mcpServersJson(token: ApiTokenItem): string {
  const header: Record<string, string> = { Authorization: `Bearer ${token.token ?? '<TOKEN>'}` }
  if (token.scope_type === 'PROJECT' && token.project_id) header['X-Project-Id'] = String(token.project_id)
  return JSON.stringify({ mcpServers: { 'billing-qa': { url: '/mcp', type: 'http', headers: header } } }, null, 2)
}

async function copyJson(token: ApiTokenItem): Promise<void> {
  copying.value = true
  const ok = await copyText(mcpServersJson(token))
  copying.value = false
  if (ok) toast.success('mcpServers 配置已复制')
  else toast.error('复制失败，请手动选择文本复制')
}

function scopeLabel(token: ApiTokenItem): string {
  if (token.scope_type === 'GLOBAL') return '全局 bqb_adm_'
  if (token.scope_type === 'USER') return '个人多项目'
  return '单项目'
}

function statusOf(token: ApiTokenItem): { label: string; cls: string } {
  if (token.revoked_at) return { label: '已吊销', cls: 'bg-slate-100 text-slate-500' }
  if (token.expires_at && new Date(token.expires_at).getTime() < Date.now()) return { label: '已过期', cls: 'bg-rose-50 text-rose-600' }
  return { label: '有效', cls: 'bg-emerald-50 text-emerald-600' }
}
</script>

<template>
  <BaseModal v-model="show" title="我的 MCP 令牌" subtitle="明文令牌仅签发时返回一次；列表仅显示前缀" width="lg">
    <div class="space-y-5">
      <div v-if="issued" class="rounded-xl border border-emerald-200 bg-emerald-50 p-3">
        <p class="text-[11.5px] font-semibold text-emerald-700">令牌已签发，请立即保存（仅展示一次）</p>
        <pre class="mt-2 max-h-48 overflow-auto rounded-lg bg-white p-2 font-mono text-[10.5px] text-ink">{{ issued.token }}</pre>
        <button type="button" class="btn-primary mt-2" :disabled="copying" @click="copyJson(issued)">
          {{ copying ? '复制中…' : '一键复制 mcpServers JSON' }}
        </button>
      </div>

      <form class="grid gap-3 rounded-xl border border-line bg-white p-3" @submit.prevent="createToken">
        <div class="grid gap-2 md:grid-cols-3">
          <div>
            <label class="label" for="mcp-token-name">名称</label>
            <input id="mcp-token-name" v-model="name" class="input" placeholder="ci-agent" maxlength="128" />
          </div>
          <div>
            <label class="label" for="mcp-token-scope">类型</label>
            <select id="mcp-token-scope" v-model="scopeType" class="input">
              <option v-for="opt in scopeOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
            </select>
          </div>
          <div>
            <label class="label" for="mcp-token-project">锁定项目</label>
            <select v-if="needsProject" id="mcp-token-project" v-model="projectId" class="input">
              <option v-for="p in workspace.projects" :key="p.id" :value="p.id">{{ p.name }}（{{ p.stage }}）</option>
            </select>
            <input v-else id="mcp-token-project" class="input" disabled placeholder="不锁定项目" />
          </div>
        </div>
        <div class="grid gap-2 md:grid-cols-3">
          <div class="md:col-span-2">
            <label class="label" for="mcp-token-scopes">权限范围（逗号分隔，如 case:read, task:read）</label>
            <input id="mcp-token-scopes" v-model="scopesText" class="input font-mono" />
          </div>
          <div v-if="needsExpiry">
            <label class="label" for="mcp-token-expiry">有效期（天，≤ 365）</label>
            <input id="mcp-token-expiry" v-model.number="expiresDays" type="number" min="1" max="365" class="input" />
          </div>
        </div>
        <p class="text-[10px] leading-relaxed text-slate-500">
          个人令牌自动剔除平台 / 域治理 / 项目管理权限；超管全局令牌必须声明显式 scopes 并设置有效期。
        </p>
        <div class="flex justify-end">
          <button type="submit" class="btn-primary" :disabled="!canIssue || creating">{{ creating ? '签发中…' : '签发令牌' }}</button>
        </div>
      </form>

      <div class="overflow-hidden rounded-xl border border-line bg-white">
        <table class="w-full text-left text-[11.5px]">
          <thead class="bg-canvas text-[10px] uppercase tracking-wide text-slate-500">
            <tr>
              <th class="px-3 py-2">名称</th>
              <th class="px-3 py-2">类型</th>
              <th class="px-3 py-2">前缀</th>
              <th class="px-3 py-2">scopes</th>
              <th class="px-3 py-2">状态</th>
              <th class="px-3 py-2 text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="loading"><td colspan="6" class="px-3 py-4 text-center text-slate-400">加载中…</td></tr>
            <tr v-else-if="!tokens.length"><td colspan="6" class="px-3 py-4 text-center text-slate-400">暂无令牌</td></tr>
            <tr v-for="token in tokens" v-else :key="token.id" class="border-t border-line-soft">
              <td class="px-3 py-2 font-medium text-ink">{{ token.name }}</td>
              <td class="px-3 py-2">{{ scopeLabel(token) }}</td>
              <td class="px-3 py-2 font-mono text-[10px] text-slate-600">{{ token.token_prefix }}…</td>
              <td class="max-w-[220px] truncate px-3 py-2 font-mono text-[10px] text-slate-600">{{ token.scopes.join(', ') }}</td>
              <td class="px-3 py-2"><span class="rounded-full px-2 py-0.5 text-[10px] font-semibold" :class="statusOf(token).cls">{{ statusOf(token).label }}</span></td>
              <td class="px-3 py-2 text-right">
                <button v-if="!token.revoked_at" type="button" class="text-[11px] font-medium text-rose-600 hover:underline" @click="revoke(token)">吊销</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </BaseModal>
</template>
