<script setup lang="ts">
/**
 * 我的 MCP 令牌弹窗（ARCH-001 §7 / §10）：
 * 全员管理本人 PROJECT / USER 令牌，超管可签发 GLOBAL ae_adm_；签发后一键复制 mcpServers JSON。
 * 明文令牌仅签发时展示一次，列表只显示前缀。
 * mode="create" 时只保留签发表单（供左下角「MCP 快捷创建」与个人中心创建入口复用）。
 */
import { computed, ref, watch } from 'vue'
import { ApiError } from '../api/client'
import { onboardingApi } from '../api/onboarding'
import BaseModal from './BaseModal.vue'
import McpTokenList from './McpTokenList.vue'
import { useAuthStore } from '../stores/auth'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import type { ApiTokenItem } from '../types'
import { copyText } from '../utils/clipboard'
import SelectButton from './SelectButton.vue'

const props = withDefaults(defineProps<{ open: boolean; mode?: 'manage' | 'create' }>(), {
  mode: 'manage',
})
const emit = defineEmits<{ (e: 'close'): void; (e: 'created', token: ApiTokenItem): void }>()

const auth = useAuthStore()
const workspace = useWorkspaceStore()
const toast = useToastStore()

const show = computed({ get: () => props.open, set: (v: boolean) => { if (!v) emit('close') } })
const createOnly = computed(() => props.mode === 'create')
const title = computed(() => (createOnly.value ? 'MCP 快捷创建' : '我的 MCP 令牌'))
const subtitle = computed(() =>
  createOnly.value
    ? '填写名称、类型与权限范围即可签发；明文令牌仅展示一次'
    : '明文令牌仅签发时返回一次；列表仅显示前缀',
)
const listRef = ref<{ refresh: () => Promise<void> } | null>(null)
const issued = ref<ApiTokenItem | null>(null)
const copying = ref(false)

const scopeType = ref<'PROJECT' | 'USER' | 'GLOBAL'>('PROJECT')
const name = ref('')
const scopesText = ref('case:read')
const projectId = ref<number | null>(null)
const allowedProjectIds = ref<number[]>([])
/** 有效期输入框原文：清空时为 ""，统一解析为 null，避免把空字符串提交给后端触发 422 */
const expiresDaysText = ref('30')
const creating = ref(false)

const expiresDays = computed<number | null>(() => {
  const raw = String(expiresDaysText.value ?? '').trim()
  if (!raw) return null
  const value = Number(raw)
  return Number.isFinite(value) ? Math.floor(value) : null
})

const scopeOptions = computed(() => {
  const options: Array<{ value: 'PROJECT' | 'USER' | 'GLOBAL'; label: string; hint: string; prefix: string }> = [
    { value: 'PROJECT', label: '单项目令牌', hint: '锁定单个项目，适合 CI 与单仓自动化', prefix: 'ae_pat_' },
    { value: 'USER', label: '个人多项目令牌', hint: '覆盖本人有权访问的多个项目', prefix: 'ae_pat_' },
  ]
  if (auth.isAdmin) {
    options.push({
      value: 'GLOBAL',
      label: '超管全局令牌',
      hint: '全平台访问，强制有效期 ≤ 365 天',
      prefix: 'ae_adm_',
    })
  }
  return options
})
/** 具备令牌签发资格的项目（project:tokens:self / project:tokens:manage），PROJECT_VIEWER 只读项目不可签发 */
const eligibleProjects = computed(() =>
  workspace.projects.filter(
    (project) =>
      auth.isAdmin ||
      (project.permissions ?? []).some((code) => code === 'project:tokens:self' || code === 'project:tokens:manage'),
  ),
)
const needsProject = computed(() => scopeType.value === 'PROJECT')
const needsExpiry = computed(() => scopeType.value === 'GLOBAL')
const expiryValid = computed(
  () => !needsExpiry.value || (expiresDays.value !== null && expiresDays.value >= 1 && expiresDays.value <= 365),
)
const canIssue = computed(
  () =>
    name.value.trim().length > 0 &&
    scopesText.value.trim().length > 0 &&
    expiryValid.value &&
    (!needsProject.value || projectId.value !== null),
)
const selectedScope = computed(
  () => scopeOptions.value.find((option) => option.value === scopeType.value) ?? scopeOptions.value[0],
)
const parsedScopes = computed(() =>
  Array.from(new Set(scopesText.value.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean))),
)

/** MCP 服务完整地址：按当前站点 origin 拼接，复制即可直接使用 */
function buildMcpUrl(): string {
  return `${window.location.origin}/mcp`
}

watch(
  () => props.open,
  async (open) => {
    if (!open) return
    issued.value = null
    // 按当前角色重置令牌类型：非超管不能停留在 GLOBAL；无任何可签发项目时回退个人多项目
    if (!auth.isAdmin && scopeType.value === 'GLOBAL') scopeType.value = 'PROJECT'
    if (scopeType.value === 'PROJECT' && !eligibleProjects.value.length) scopeType.value = 'USER'
    if (needsProject.value && (projectId.value === null || !eligibleProjects.value.some((p) => p.id === projectId.value))) {
      projectId.value = eligibleProjects.value[0]?.id ?? null
    }
    if (!needsExpiry.value && (expiresDaysText.value === '' || expiresDaysText.value == null)) expiresDaysText.value = '30'
    if (!createOnly.value) listRef.value?.refresh()
  },
)

// 切换类型时补齐该类型必填的联动字段
watch(scopeType, (value) => {
  if (value === 'PROJECT' && (projectId.value === null || !eligibleProjects.value.some((p) => p.id === projectId.value))) {
    projectId.value = eligibleProjects.value[0]?.id ?? null
  }
  if (value === 'GLOBAL' && (expiresDaysText.value === '' || expiresDaysText.value == null)) {
    expiresDaysText.value = '30'
  }
})

function parseScopes(): string[] {
  return Array.from(new Set(scopesText.value.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean)))
}

function toggleAllowed(id: number): void {
  const index = allowedProjectIds.value.indexOf(id)
  if (index >= 0) allowedProjectIds.value.splice(index, 1)
  else allowedProjectIds.value.push(id)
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
      expires_in_days: needsExpiry.value && expiresDays.value !== null ? expiresDays.value : null,
    })
    issued.value = created
    name.value = ''
    if (createOnly.value) emit('created', created)
    else await listRef.value?.refresh()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '签发失败')
  } finally {
    creating.value = false
  }
}

function mcpServersJson(token: ApiTokenItem): string {
  const header: Record<string, string> = { Authorization: `Bearer ${token.token ?? '<TOKEN>'}` }
  if (token.scope_type === 'PROJECT' && token.project_id) header['X-Project-Id'] = String(token.project_id)
  return JSON.stringify({ mcpServers: { 'agent-eval': { url: buildMcpUrl(), type: 'http', headers: header } } }, null, 2)
}

async function copyJson(token: ApiTokenItem): Promise<void> {
  copying.value = true
  const ok = await copyText(mcpServersJson(token))
  copying.value = false
  if (ok) toast.success('mcpServers 配置已复制')
  else toast.error('复制失败，请手动选择文本复制')
}

function close(): void {
  show.value = false
}
</script>

<template>
  <BaseModal v-model="show" :title="title" :subtitle="subtitle" width="lg">
    <div class="space-y-5">
      <!-- 签发结果：高优先级的成功提示，支持读屏播报 -->
      <section
        v-if="issued"
        class="rounded-2xl border border-emerald-200 bg-emerald-50/80 p-4"
        role="status"
        aria-live="polite"
      >
        <div class="flex items-start gap-2.5">
          <span class="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-emerald-100 text-emerald-700">
            <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="m5 13 4 4L19 7" />
            </svg>
          </span>
          <div class="min-w-0">
            <p class="text-sm font-semibold text-emerald-800">令牌已签发，请立即保存</p>
            <p class="mt-0.5 text-[11px] leading-relaxed text-emerald-700">出于安全考虑，明文令牌仅在此处展示一次，关闭后无法再次查看。</p>
          </div>
        </div>
        <div class="mt-3 rounded-xl border border-emerald-200 bg-white p-3">
          <code class="block max-h-40 overflow-auto whitespace-pre-wrap break-all rounded-lg bg-canvas/60 p-2 font-mono text-[11px] leading-relaxed text-ink">{{ issued.token }}</code>
          <div class="mt-2 flex justify-end">
            <button type="button" class="btn-primary btn-xs" :disabled="copying" @click="copyJson(issued)">
              <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <rect x="9" y="9" width="11" height="11" rx="2" />
                <path d="M5 15V5a2 2 0 0 1 2-2h10" />
              </svg>
              {{ copying ? '复制中…' : '一键复制 mcpServers JSON' }}
            </button>
          </div>
        </div>
      </section>

      <form id="mcp-token-form" class="space-y-4" @submit.prevent="createToken">
        <fieldset class="min-w-0">
          <legend class="label">令牌类型</legend>
          <div class="grid gap-2 sm:grid-cols-3">
            <label
              v-for="opt in scopeOptions"
              :key="opt.value"
              class="relative flex cursor-pointer flex-col gap-1 rounded-xl border p-3 transition focus-within:ring-2 focus-within:ring-brand/40"
              :class="scopeType === opt.value ? 'border-brand-edge bg-brand-soft/50 ring-1 ring-brand-edge' : 'border-line-soft hover:border-line'"
            >
              <input v-model="scopeType" type="radio" name="mcp-token-scope" :value="opt.value" class="sr-only" />
              <span class="flex items-center justify-between gap-2">
                <span class="text-xs font-semibold text-ink">{{ opt.label }}</span>
                <span class="font-mono text-[10px] text-slate-500">{{ opt.prefix }}</span>
              </span>
              <span class="text-[10.5px] leading-relaxed text-slate-500">{{ opt.hint }}</span>
            </label>
          </div>
        </fieldset>

        <div class="grid gap-3 sm:grid-cols-2">
          <div class="min-w-0 sm:col-span-2">
            <label class="label" for="mcp-token-name">名称 <span class="text-rose-500">*</span></label>
            <input id="mcp-token-name" v-model="name" class="input" placeholder="ci-agent" maxlength="128" />
          </div>
          <div v-if="needsProject" class="min-w-0">
            <label class="label" for="mcp-token-project">锁定项目</label>
            <select id="mcp-token-project" v-model="projectId" class="input">
              <SelectButton />
              <option v-for="p in eligibleProjects" :key="p.id" :value="p.id">{{ p.name }} · {{ p.stage }}</option>
            </select>
          </div>
          <div v-if="needsExpiry" class="min-w-0">
            <label class="label" for="mcp-token-expiry">有效期（天） <span class="text-rose-500">*</span></label>
            <input id="mcp-token-expiry" v-model="expiresDaysText" type="number" min="1" max="365" class="input" placeholder="30" />
            <p class="hint" :class="expiryValid ? '' : 'text-rose-600'">超管全局令牌必须设置 1–365 天有效期。</p>
          </div>
          <p v-if="!needsProject && !needsExpiry" class="text-[11px] leading-relaxed text-slate-500">
            个人多项目令牌不锁定单个项目，可在下方按需限定项目范围。
          </p>
        </div>

        <!-- USER 白名单项目多选：留空跟随本人全部有权项目 -->
        <div v-if="scopeType === 'USER'" class="rounded-xl border border-line-soft bg-canvas/40 p-3">
          <div class="flex items-center justify-between gap-2">
            <p class="label !mb-0">限定项目（可选）</p>
            <span class="text-[10px] text-slate-500">已选 {{ allowedProjectIds.length }} 个</span>
          </div>
          <p class="mt-0.5 text-[10.5px] leading-relaxed text-slate-500">留空则覆盖本人全部有权项目。</p>
          <div class="mt-2 flex flex-wrap gap-1.5">
            <label
              v-for="p in eligibleProjects"
              :key="`allow-${p.id}`"
              class="flex cursor-pointer items-center gap-1.5 rounded-lg border border-line-soft bg-white px-2 py-1 text-[11px] transition hover:border-line"
              :class="allowedProjectIds.includes(p.id) ? 'border-brand-edge bg-brand-soft/50' : ''"
            >
              <input type="checkbox" class="h-3 w-3 accent-indigo-600" :checked="allowedProjectIds.includes(p.id)" @change="toggleAllowed(p.id)" />
              <span class="max-w-[140px] truncate">{{ p.name }}</span>
              <span class="text-[10px] text-slate-500">{{ p.stage }}</span>
            </label>
            <span v-if="!eligibleProjects.length" class="text-[10.5px] text-slate-500">暂无具备令牌签发资格的项目</span>
          </div>
        </div>

        <div class="min-w-0">
          <label class="label" for="mcp-token-scopes">权限范围 <span class="text-rose-500">*</span></label>
          <input id="mcp-token-scopes" v-model="scopesText" class="input font-mono" placeholder="case:read, task:read" />
          <div class="mt-1 flex flex-wrap items-center gap-1.5">
            <span class="text-[10.5px] text-slate-500">已解析 {{ parsedScopes.length }} 项 · 逗号或空格分隔</span>
            <button
              v-for="preset in ['case:read', 'task:read', 'execution:read']"
              :key="preset"
              type="button"
              class="rounded-md border border-line-soft bg-white px-1.5 py-0.5 font-mono text-[10px] text-slate-500 transition hover:border-brand-edge hover:text-brand"
              @click="scopesText = parsedScopes.includes(preset) ? scopesText : [scopesText.trim(), preset].filter(Boolean).join(', ')"
            >
              + {{ preset }}
            </button>
          </div>
        </div>

        <div class="flex items-start gap-2 rounded-xl border border-line-soft bg-canvas/60 px-3 py-2.5 text-[10.5px] leading-relaxed text-slate-500">
          <svg class="mt-0.5 h-3.5 w-3.5 shrink-0 text-slate-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="12" cy="12" r="9" />
            <path d="M12 11v5M12 8h.01" />
          </svg>
          <p>
            当前类型：<span class="font-medium text-slate-700">{{ selectedScope.label }}</span>。个人令牌自动剔除平台 / 域治理 / 项目管理权限；超管全局令牌必须声明显式 scopes 并设置有效期。
          </p>
        </div>

        <p v-if="createOnly" class="text-[10px] leading-relaxed text-slate-500">
          创建后可在「个人中心 → MCP 令牌」查看令牌列表与吊销。
        </p>
      </form>

      <template v-if="!createOnly">
        <div class="border-t border-line-soft pt-4">
          <div class="flex items-center justify-between gap-2">
            <h3 class="text-xs font-semibold text-ink">已签发令牌</h3>
            <button type="button" class="btn btn-xs" @click="listRef?.refresh()">刷新</button>
          </div>
          <McpTokenList ref="listRef" class="mt-2" />
        </div>
      </template>
    </div>

    <template #footer>
      <span class="mr-auto hidden text-[11px] text-slate-500 sm:block">{{ createOnly ? '签发后请立即复制保存明文令牌。' : '明文令牌仅展示一次。' }}</span>
      <button type="button" class="btn-ghost" @click="close">取消</button>
      <button type="submit" form="mcp-token-form" class="btn-primary" :disabled="!canIssue || creating">
        {{ creating ? '签发中…' : '签发令牌' }}
      </button>
    </template>
  </BaseModal>
</template>
