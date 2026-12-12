<script setup lang="ts">
/**
 * 我的 MCP 令牌弹窗（ARCH-001 §7 / §10）：
 * 全员管理本人 PROJECT / USER 令牌，超管可签发 GLOBAL ae_adm_；签发后一键复制 mcpServers JSON。
 * 明文令牌可随时在列表中再次查看；列表默认只显示前缀，点击「查看」按需解密。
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
import type { ApiTokenItem, TokenScopeOption } from '../types'
import { copyText } from '../utils/clipboard'
import { DEFAULT_READONLY_SCOPES, mcpConfigScopeHint, mcpServersJson } from '../utils/mcpToken'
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
    ? '填写名称、类型与权限范围即可签发；明文令牌可随时在列表中再次查看'
    : '令牌明文可随时点击「查看」再次复制；吊销后立即失效',
)
const listRef = ref<{ refresh: () => Promise<void> } | null>(null)
const issued = ref<ApiTokenItem | null>(null)
const copying = ref(false)

const scopeType = ref<'PROJECT' | 'USER' | 'GLOBAL'>('PROJECT')
const name = ref('')
/** 默认只勾选基础只读权限；写权限与密钥明文读取权限需要用户主动勾选 */
const selectedScopes = ref<string[]>([...DEFAULT_READONLY_SCOPES])
/** 高级自定义 scopes（支持 module:* 通配符），与勾选项合并提交 */
const customScopesText = ref('')
/** 后端权限目录：allowed 标记当前令牌类型 / 项目下是否可授予 */
const scopeCatalog = ref<TokenScopeOption[]>([])
const scopeLoading = ref(false)
const scopeLoadError = ref('')
const scopeSearch = ref('')
const collapsedScopeGroups = ref<string[]>([])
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
    { value: 'PROJECT', label: '单项目令牌（默认推荐）', hint: '锁定单个项目，连接配置自带项目，Agent 无法切换到其他项目', prefix: 'ae_pat_' },
    { value: 'USER', label: '个人多项目令牌', hint: '可访问多个项目，存在误操作其他项目的风险，请仅在确需跨项目时使用', prefix: 'ae_pat_' },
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
/** 个人令牌与超管全局令牌都必须设置有效期（1–365 天），不再允许签发永不过期的令牌 */
const needsExpiry = computed(() => true)
const expiryValid = computed(
  () => !needsExpiry.value || (expiresDays.value !== null && expiresDays.value >= 1 && expiresDays.value <= 365),
)
const selectedScope = computed(
  () => scopeOptions.value.find((option) => option.value === scopeType.value) ?? scopeOptions.value[0],
)

const SCOPE_GROUP_DEFS = [
  { key: 'case', label: '用例与流转', modules: ['case', 'case_flow'] },
  { key: 'task', label: '任务与执行', modules: ['task', 'execution'] },
  { key: 'asset', label: '资产与环境', modules: ['prompt', 'environment', 'model', 'capability', 'caliber'] },
  { key: 'data', label: '数据与运营', modules: ['dashboard', 'stats', 'candidate', 'maintenance'] },
  { key: 'team', label: '团队与通知', modules: ['project', 'notification'] },
  { key: 'platform', label: '平台治理', modules: ['user', 'role', 'audit', 'ops', 'grader', 'domain'] },
]

const availableScopes = computed(() => scopeCatalog.value.filter((item) => item.allowed))
const customScopeTokens = computed(() =>
  Array.from(new Set(customScopesText.value.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean))),
)
/** 高级输入框里当前类型 / 项目下不可授予的条目（含越界通配符），非空时禁止提交 */
const invalidCustomScopes = computed(() =>
  customScopeTokens.value.filter((token) => {
    const direct = scopeCatalog.value.find((item) => item.code === token)
    if (direct) return !direct.allowed
    if (!token.endsWith(':*')) return true
    const prefix = token.slice(0, -1)
    const expanded = scopeCatalog.value.filter((item) => item.code.startsWith(prefix))
    return expanded.length === 0 || !expanded.every((item) => item.allowed)
  }),
)
const parsedScopes = computed(() =>
  Array.from(
    new Set([
      ...selectedScopes.value.filter((code) => availableScopes.value.some((item) => item.code === code)),
      ...customScopeTokens.value.filter((token) => !invalidCustomScopes.value.includes(token)),
    ]),
  ),
)
/** 个人多项目令牌必须限定至少 1 个项目，不再允许「留空 = 全部有权项目」 */
const needsAllowedProjects = computed(() => scopeType.value === 'USER' && allowedProjectIds.value.length === 0)
const canIssue = computed(
  () =>
    name.value.trim().length > 0 &&
    !scopeLoading.value &&
    parsedScopes.value.length > 0 &&
    invalidCustomScopes.value.length === 0 &&
    expiryValid.value &&
    !needsAllowedProjects.value &&
    (!needsProject.value || projectId.value !== null),
)

function projectName(id: number): string {
  return workspace.projects.find((project) => project.id === id)?.name ?? String(id)
}

/** 签发结果的配置范围提示：明确告知该配置能访问哪些项目 */
const issuedScopeHint = computed(() =>
  issued.value ? mcpConfigScopeHint(issued.value, projectName) : '',
)
const issuedIsMultiProject = computed(() => (issuedScopeHint.value || '').includes('多个项目'))

function scopeMatches(item: TokenScopeOption): boolean {
  const keyword = scopeSearch.value.trim().toLowerCase()
  if (!keyword) return true
  return [item.name, item.code, item.description ?? ''].some((value) => value.toLowerCase().includes(keyword))
}

const scopeGroups = computed(() => {
  const groups: Array<{ key: string; label: string; items: TokenScopeOption[]; allSelected: boolean }> = []
  const knownModules = new Set<string>()
  for (const def of SCOPE_GROUP_DEFS) {
    def.modules.forEach((module) => knownModules.add(module))
    const items = availableScopes.value.filter((item) => def.modules.includes(item.module) && scopeMatches(item))
    if (items.length > 0) {
      groups.push({
        key: def.key,
        label: def.label,
        items,
        allSelected: items.every((item) => selectedScopes.value.includes(item.code)),
      })
    }
  }
  const others = availableScopes.value.filter((item) => !knownModules.has(item.module) && scopeMatches(item))
  if (others.length > 0) {
    groups.push({
      key: 'other',
      label: '其他权限',
      items: others,
      allSelected: others.every((item) => selectedScopes.value.includes(item.code)),
    })
  }
  return groups
})

watch(
  () => props.open,
  async (open) => {
    if (!open) return
    issued.value = null
    // 每次打开都回到最小权限默认值：仅基础只读权限，有效期默认 30 天
    selectedScopes.value = [...DEFAULT_READONLY_SCOPES]
    customScopesText.value = ''
    expiresDaysText.value = '30'
    // 按当前角色重置令牌类型：非超管不能停留在 GLOBAL；无任何可签发项目时回退个人多项目
    if (!auth.isAdmin && scopeType.value === 'GLOBAL') scopeType.value = 'PROJECT'
    if (scopeType.value === 'PROJECT' && !eligibleProjects.value.length) scopeType.value = 'USER'
    if (needsProject.value && (projectId.value === null || !eligibleProjects.value.some((p) => p.id === projectId.value))) {
      projectId.value = eligibleProjects.value[0]?.id ?? null
    }
    if (scopeType.value === 'USER' && !allowedProjectIds.value.length) {
      // 多项目令牌必须限定项目：默认勾选第一个有签发资格的项目
      allowedProjectIds.value = eligibleProjects.value.length ? [eligibleProjects.value[0].id] : []
    }
    if (!createOnly.value) listRef.value?.refresh()
    void loadScopeCatalog()
  },
)

// 切换类型时补齐该类型必填的联动字段
watch(scopeType, (value) => {
  if (value === 'PROJECT' && (projectId.value === null || !eligibleProjects.value.some((p) => p.id === projectId.value))) {
    projectId.value = eligibleProjects.value[0]?.id ?? null
  }
  if (value === 'USER' && !allowedProjectIds.value.length) {
    // 多项目令牌必须限定项目：切换类型时默认勾选第一个有签发资格的项目
    allowedProjectIds.value = eligibleProjects.value.length ? [eligibleProjects.value[0].id] : []
  }
  if (value === 'GLOBAL' && (expiresDaysText.value === '' || expiresDaysText.value == null)) {
    expiresDaysText.value = '30'
  }
})

// 类型或项目变化都会改变可授予范围，需重新拉取权限目录
watch([scopeType, projectId], () => {
  if (props.open) void loadScopeCatalog()
})

let scopeRequestSeq = 0

async function loadScopeCatalog(): Promise<void> {
  if (!props.open) return
  if (needsProject.value && projectId.value === null) {
    scopeCatalog.value = []
    scopeLoadError.value = ''
    scopeLoading.value = false
    return
  }
  const seq = ++scopeRequestSeq
  scopeLoading.value = true
  scopeLoadError.value = ''
  try {
    const rows = await onboardingApi.tokens.scopes({
      scope_type: scopeType.value,
      project_id: needsProject.value ? projectId.value : null,
    })
    if (seq !== scopeRequestSeq) return
    scopeCatalog.value = rows
    const allowed = new Set(rows.filter((row) => row.allowed).map((row) => row.code))
    selectedScopes.value = selectedScopes.value.filter((code) => allowed.has(code))
  } catch (exc) {
    if (seq !== scopeRequestSeq) return
    scopeCatalog.value = []
    scopeLoadError.value = exc instanceof ApiError ? exc.message : '权限目录加载失败'
  } finally {
    if (seq === scopeRequestSeq) scopeLoading.value = false
  }
}

function isScopeSelected(code: string): boolean {
  return selectedScopes.value.includes(code)
}

function toggleScope(code: string): void {
  selectedScopes.value = isScopeSelected(code)
    ? selectedScopes.value.filter((item) => item !== code)
    : [...selectedScopes.value, code]
}

function toggleScopeGroup(group: { items: TokenScopeOption[]; allSelected: boolean }): void {
  const codes = group.items.map((item) => item.code)
  selectedScopes.value = group.allSelected
    ? selectedScopes.value.filter((code) => !codes.includes(code))
    : Array.from(new Set([...selectedScopes.value, ...codes]))
}

function selectAllScopes(): void {
  selectedScopes.value = availableScopes.value.map((item) => item.code)
}

function clearScopes(): void {
  selectedScopes.value = []
  customScopesText.value = ''
}

function removeScope(code: string): void {
  selectedScopes.value = selectedScopes.value.filter((item) => item !== code)
  if (customScopeTokens.value.includes(code)) {
    customScopesText.value = customScopeTokens.value.filter((item) => item !== code).join(', ')
  }
}

function isScopeGroupCollapsed(key: string): boolean {
  return collapsedScopeGroups.value.includes(key)
}

function toggleScopeGroupCollapsed(key: string): void {
  collapsedScopeGroups.value = isScopeGroupCollapsed(key)
    ? collapsedScopeGroups.value.filter((item) => item !== key)
    : [...collapsedScopeGroups.value, key]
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
    // MCP-09：所有类型的令牌都提交界面上实际填写的有效期（默认 30 天）；
    // 多项目令牌必须提交非空的项目白名单。
    const created = await onboardingApi.tokens.create({
      name: name.value.trim(),
      scopes: [...parsedScopes.value],
      scope_type: scopeType.value,
      project_id: needsProject.value ? projectId.value : null,
      allowed_project_ids:
        scopeType.value === 'USER' ? [...allowedProjectIds.value] : null,
      expires_in_days: expiresDays.value,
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
            <p class="text-sm font-semibold text-emerald-800">令牌已签发</p>
            <p class="mt-0.5 text-[11px] leading-relaxed text-emerald-700">可在「我的 MCP 令牌」列表中点击「查看」再次复制完整令牌，无需重新签发。</p>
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
          <!-- 配置可访问范围：复制前明确告知该配置能操作哪些项目 -->
          <p
            class="mt-2 rounded-lg px-2.5 py-1.5 text-[11px] leading-relaxed"
            :class="issuedIsMultiProject ? 'bg-amber-50 text-amber-800' : 'bg-emerald-50 text-emerald-800'"
            role="status"
          >
            {{ issuedScopeHint }}
          </p>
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
            <p class="hint" :class="expiryValid ? '' : 'text-rose-600'">所有令牌都必须设置 1–365 天有效期，不再支持永不过期的令牌。</p>
          </div>
        </div>

        <!-- USER 白名单项目多选：必须至少选择 1 个项目 -->
        <div v-if="scopeType === 'USER'" class="rounded-xl border border-line-soft bg-canvas/40 p-3">
          <div class="flex items-center justify-between gap-2">
            <p class="label !mb-0">限定项目 <span class="text-rose-500">*</span></p>
            <span class="text-[10px] text-slate-500">已选 {{ allowedProjectIds.length }} 个</span>
          </div>
          <p class="mt-0.5 text-[10.5px] leading-relaxed" :class="needsAllowedProjects ? 'text-rose-600' : 'text-slate-500'">
            {{ needsAllowedProjects ? '多项目令牌必须至少选择 1 个项目，不再允许签发可访问全部项目的通配令牌。' : '仅可访问已选项目；只选 1 个项目时，生成的连接配置会自动绑定该项目。' }}
          </p>
          <p v-if="allowedProjectIds.length > 1" class="mt-1.5 rounded-lg bg-amber-50 px-2 py-1.5 text-[10.5px] leading-relaxed text-amber-800">
            当前配置可访问 {{ allowedProjectIds.length }} 个项目，Agent 可能误操作非目标项目；如只需操作单个项目，建议改用单项目令牌。
          </p>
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
          <div class="flex flex-wrap items-center justify-between gap-2">
            <label class="label !mb-0">权限范围 <span class="text-rose-500">*</span></label>
            <div class="flex items-center gap-2 text-[10.5px] text-slate-500">
              <span>已选 <b class="font-semibold text-ink-soft">{{ parsedScopes.length }}</b> 项</span>
              <button
                type="button"
                class="font-medium text-brand transition hover:text-brand-deep disabled:cursor-not-allowed disabled:opacity-40"
                :disabled="!availableScopes.length"
                @click="selectAllScopes"
              >全选</button>
              <button type="button" class="font-medium text-slate-500 transition hover:text-ink" @click="clearScopes">清空</button>
            </div>
          </div>

          <!-- 已选权限：勾选项 + 高级自定义共用同一组 chips -->
          <div v-if="parsedScopes.length" class="mt-1.5 flex flex-wrap gap-1.5">
            <span
              v-for="code in parsedScopes"
              :key="code"
              class="inline-flex items-center gap-1 rounded-md border border-brand-edge bg-brand-soft/40 px-1.5 py-0.5 font-mono text-[10px] text-brand-deep"
            >
              {{ code }}
              <button
                type="button"
                class="leading-none text-brand/70 transition hover:text-rose-600"
                :aria-label="`移除权限 ${code}`"
                @click="removeScope(code)"
              >×</button>
            </span>
          </div>

          <!-- 权限目录搜索 / 加载状态 -->
          <div class="mt-2 flex flex-wrap items-center gap-2">
            <label class="flex h-8 min-w-[180px] flex-1 items-center gap-1.5 rounded-lg border border-line bg-white px-2.5 text-slate-400 transition focus-within:border-brand-edge focus-within:ring-2 focus-within:ring-brand/10">
              <svg class="h-3.5 w-3.5 flex-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                <circle cx="11" cy="11" r="7" />
                <path stroke-linecap="round" d="m20 20-3.5-3.5" />
              </svg>
              <input
                v-model="scopeSearch"
                type="search"
                class="w-full border-0 bg-transparent text-[11px] text-ink outline-hidden placeholder:text-slate-400"
                placeholder="搜索权限名称或权限码"
                autocomplete="off"
              />
            </label>
            <span v-if="scopeLoading" class="text-[10.5px] text-slate-500">权限目录加载中…</span>
            <button
              v-else-if="scopeLoadError"
              type="button"
              class="text-[10.5px] font-medium text-rose-600 transition hover:underline"
              @click="loadScopeCatalog"
            >{{ scopeLoadError }} · 重试</button>
          </div>

          <!-- 按模块分组勾选 -->
          <div class="mt-2 max-h-[248px] overflow-y-auto rounded-xl border border-line-soft bg-canvas/40 p-2">
            <section
              v-for="group in scopeGroups"
              :key="group.key"
              class="border-b border-line-soft/70 py-1 last:border-b-0"
            >
              <div class="flex items-center gap-2 px-1 py-1">
                <button
                  type="button"
                  class="grid h-4 w-4 shrink-0 place-items-center rounded text-slate-400 transition hover:bg-white hover:text-slate-600"
                  :aria-expanded="!isScopeGroupCollapsed(group.key)"
                  :aria-label="`${isScopeGroupCollapsed(group.key) ? '展开' : '收起'}${group.label}`"
                  @click="toggleScopeGroupCollapsed(group.key)"
                >
                  <svg class="h-3 w-3 transition-transform duration-150" :class="isScopeGroupCollapsed(group.key) ? '-rotate-90' : ''" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                    <path stroke-linecap="round" stroke-linejoin="round" d="m6 9 6 6 6-6" />
                  </svg>
                </button>
                <span class="text-[11px] font-semibold text-ink">{{ group.label }}</span>
                <span class="text-[10px] text-slate-400">{{ group.items.filter((item) => isScopeSelected(item.code)).length }} / {{ group.items.length }}</span>
                <button
                  type="button"
                  class="ml-auto rounded px-1 py-0.5 text-[10px] font-medium text-slate-500 transition hover:bg-white hover:text-brand-deep"
                  @click="toggleScopeGroup(group)"
                >{{ group.allSelected ? '清空本组' : '全选本组' }}</button>
              </div>
              <div v-show="!isScopeGroupCollapsed(group.key)" class="grid gap-1 pb-1 sm:grid-cols-2">
                <label
                  v-for="item in group.items"
                  :key="item.code"
                  class="flex min-w-0 cursor-pointer items-start gap-1.5 rounded-lg border px-1.5 py-1 transition"
                  :class="isScopeSelected(item.code) ? 'border-brand-edge bg-white' : 'border-transparent hover:bg-white/70'"
                >
                  <input
                    type="checkbox"
                    class="mt-0.5 h-3 w-3 shrink-0 accent-indigo-600"
                    :checked="isScopeSelected(item.code)"
                    @change="toggleScope(item.code)"
                  />
                  <span class="min-w-0">
                    <span class="block truncate text-[11px] leading-tight text-ink-soft" :title="item.description ?? item.name">{{ item.name }}</span>
                    <code class="block truncate font-mono text-[9.5px] leading-tight text-slate-400" :title="item.code">{{ item.code }}</code>
                  </span>
                </label>
              </div>
            </section>
            <p v-if="!scopeGroups.length && !scopeLoading" class="px-2 py-3 text-center text-[10.5px] text-slate-500">
              {{ scopeLoadError ? '权限目录暂不可用' : scopeSearch ? '没有匹配的权限' : needsProject ? '请先选择项目' : '暂无可授予的权限' }}
            </p>
          </div>

          <!-- 高级自定义：保留自由输入能力，同时校验越权 / 越界通配符 -->
          <details class="mt-1.5 rounded-lg border border-line-soft bg-canvas/40 px-2.5 py-1.5">
            <summary class="cursor-pointer select-none text-[10.5px] text-slate-500">高级：手动补充权限码（支持 case:* 通配符）</summary>
            <input
              v-model="customScopesText"
              class="input mt-1.5 font-mono !py-1 text-[11px]"
              placeholder="case:*, task:read"
              aria-label="手动补充权限码"
            />
            <p v-if="invalidCustomScopes.length" class="mt-1 text-[10px] leading-relaxed text-rose-600">
              当前类型 / 项目下不可授予：{{ invalidCustomScopes.join(', ') }}
            </p>
            <p v-else class="mt-1 text-[10px] leading-relaxed text-slate-500">
              仅在勾选项之外确有需要时使用；通配符展开后命中的权限必须全部可授予。
            </p>
          </details>
        </div>

        <div class="flex items-start gap-2 rounded-xl border border-line-soft bg-canvas/60 px-3 py-2.5 text-[10.5px] leading-relaxed text-slate-500">
          <svg class="mt-0.5 h-3.5 w-3.5 shrink-0 text-slate-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="12" cy="12" r="9" />
            <path d="M12 11v5M12 8h.01" />
          </svg>
          <p>
            当前类型：<span class="font-medium text-slate-700">{{ selectedScope.label }}</span>。个人令牌自动剔除平台 / 域治理 / 项目管理权限，并且都必须设置有效期；默认仅勾选基础只读权限，写权限与密钥明文读取权限需要自行勾选。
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
      <span class="mr-auto hidden text-[11px] text-slate-500 sm:block">{{ createOnly ? '签发后可在令牌列表中随时查看与复制。' : '令牌明文可再次查看，请妥善保管。' }}</span>
      <button type="button" class="btn-ghost" @click="close">取消</button>
      <button type="submit" form="mcp-token-form" class="btn-primary" :disabled="!canIssue || creating">
        {{ creating ? '签发中…' : '签发令牌' }}
      </button>
    </template>
  </BaseModal>
</template>
