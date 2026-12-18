<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '../../api'
import EmptyState from '../../components/EmptyState.vue'
import StatusPill from '../../components/StatusPill.vue'
import ScopeBadge from '../../components/ScopeBadge.vue'
import TemplateVariableTips from '../../components/TemplateVariableTips.vue'
import type { PromptTemplate } from '../../types'
import { formatDateTime, statusLabel, templateTypeLabel } from '../../utils/format'
import { buildPromptTemplateGroups } from '../../utils/templateVariables'
import { useAuthStore } from '../../stores/auth'
import { useWorkspaceStore } from '../../stores/workspace'
import { usePermissions } from '../../composables/usePermissions'

const props = defineProps<{ template: PromptTemplate | null; loading: boolean }>()
const emit = defineEmits<{
  (e: 'create-version'): void
  (e: 'fork'): void
  (e: 'publish-domain'): void
  (e: 'request-publish'): void
  (e: 'impact'): void
  (e: 'sync-upstream'): void
  (e: 'promote-platform'): void
  (e: 'deprecate'): void
  (e: 'view-usage'): void
  (e: 'sandbox', version?: number): void
  (e: 'rollback', version: number): void
  (e: 'edit-meta'): void
  (e: 'delete'): void
}>()

const auth = useAuthStore()

const { canInProject, canDomain } = usePermissions()
const workspace = useWorkspaceStore()
/** 发布至业务域：后端 /workspaces/my 的 can_manage_domain（QA 维护权限）或持有 domain:asset_write 的域角色 */
const canPublishDomain = computed(
  () => auth.isAdmin || Boolean(workspace.currentProject?.can_manage_domain) || canDomain('domain:asset_write'),
)
/** SR-28：按资产作用域统一写权限门控（PLATFORM 仅超管；DOMAIN 同时需要域维护权与项目 prompt:write，对齐后端双门控；STAGE 需项目 prompt:write）。 */
const canWriteTemplate = computed(() => {
  const scope = props.template?.scope_type
  if (scope === 'PLATFORM') return auth.isAdmin
  if (scope === 'DOMAIN') return canPublishDomain.value && canInProject('prompt:write')
  return canInProject('prompt:write')
})
/** 共享到项目（publish_domain）后端同样要求项目 prompt:write。 */
const canShareTemplateToDomain = computed(
  () => canPublishDomain.value && canInProject('prompt:write'),
)
const canRollbackTemplate = computed(() => {
  const scope = props.template?.scope_type
  // R1-12：回滚仅需 prompt:rollback（PLATFORM 需平台管理员、DOMAIN 需域维护权），
  // 不额外要求 prompt:write，对齐后端路由与 PromptsView 权限门控。
  return (
    canInProject('prompt:rollback') &&
    (scope === 'PLATFORM'
      ? auth.isAdmin
      : scope === 'DOMAIN'
        ? canPublishDomain.value
        : true)
  )
})

const versions = computed(() =>
  [...(props.template?.versions ?? [])].sort((a, b) => b.version - a.version),
)
const approvalPending = ref(false)
watch(
  () => props.template?.id,
  async (id) => {
    approvalPending.value = false
    if (!id || props.template?.scope_type !== 'STAGE') return
    try {
      const data = await api.approvals.pendingMap('prompt_template', [id])
      approvalPending.value = Boolean(data.items[String(id)])
    } catch {
      approvalPending.value = false
    }
  },
  { immediate: true },
)
</script>

<template>
  <section class="card flex min-h-[420px] flex-col overflow-hidden">
    <div v-if="loading" class="py-20 text-center text-sm text-slate-500">加载模板详情…</div>
    <EmptyState
      v-else-if="!template"
      title="从左侧选择一个模板"
      description="查看版本历史、引用影响，并在沙盒中试用 Prompt。"
    />
    <template v-else>
      <header class="flex flex-wrap items-start justify-between gap-3 border-b border-slate-200 px-5 py-4">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="text-base font-semibold text-slate-900">{{ template.name }}</h2>
            <span class="rounded-md bg-slate-100 px-1.5 py-0.5 text-[11px] text-slate-700">
              {{ templateTypeLabel(template.template_type) }}
            </span>
            <span v-if="template.is_builtin" class="tag border border-indigo-200 bg-indigo-50 text-indigo-600">内置</span>
            <StatusPill :status="template.is_active ? 'ACTIVE' : 'DISABLED'" size="sm" />
            <span
              v-if="template.deprecated_at"
              class="rounded-full bg-rose-50 px-1.5 py-0.5 text-[10px] font-medium text-rose-700"
              title="已下线停用；在「编辑」弹窗重新勾选启用并保存可恢复"
            >
              已下线
            </span>
          </div>
          <p class="mt-1 font-mono text-[11px] text-slate-500">{{ template.code }}</p>
          <div class="mt-1"><ScopeBadge :scope="template.scope_type" /></div>
          <p
            v-if="template.forked_from_id"
            class="mt-1 text-[11px] text-amber-700"
          >
            派生自父模板 #{{ template.forked_from_id }}<template v-if="template.forked_from_version">（基于 v{{ template.forked_from_version }}）</template>；
            共享到项目/同步上游将回写父模板目标标识。
          </p>
          <p v-if="template.description" class="mt-1 text-xs text-slate-500">{{ template.description }}</p>
        </div>
        <div class="flex flex-wrap gap-2">
          <button v-if="canInProject('prompt:write')" class="btn-primary btn-xs" @click="emit('sandbox')">沙盒试用</button>
          <button v-if="canWriteTemplate" class="btn-ghost btn-xs" @click="emit('create-version')">发布新版本</button>
          <button
            v-if="template.scope_type !== 'STAGE' && canInProject('prompt:write')"
            class="btn-ghost btn-xs"
            @click="emit('fork')"
          >
            复制到本团队
          </button>
          <span v-if="approvalPending" class="rounded-full bg-sky-50 px-1.5 py-0.5 text-[10px] font-semibold text-sky-700">审批中</span>
          <button
            v-if="template.scope_type === 'STAGE' && canShareTemplateToDomain && !approvalPending"
            class="btn-ghost btn-xs"
            @click="emit('publish-domain')"
          >
            共享到项目
          </button>
          <button
            v-else-if="template.scope_type === 'STAGE' && canInProject('prompt:write') && !approvalPending"
            class="btn-ghost btn-xs"
            @click="emit('request-publish')"
          >
            申请项目共享
          </button>
<button
        v-if="template.scope_type === 'STAGE' && template.forked_from_id && canWriteTemplate"
        class="btn-ghost btn-xs"
        :class="template.upstream_updated ? 'text-amber-700' : ''"
        :title="template.upstream_updated ? `共享源已更新至 v${template.upstream_version}，点击同步最新内容` : '本地已是最新版本'"
        @click="emit('sync-upstream')"
      >
        同步更新{{ template.upstream_updated ? '（有新版）' : '' }}
      </button>
      <button class="btn-ghost btn-xs" @click="emit('impact')">跨团队引用</button>
      <!-- 下线停用：共享模板存在活跃引用时唯一允许的下线方式（历史引用仍可解析） -->
      <button
        v-if="template.scope_type !== 'STAGE' && canWriteTemplate"
        class="btn-ghost btn-xs text-amber-700"
        title="下线停用：不再参与自动匹配与新建引用，历史用例仍可解析"
        @click="emit('deprecate')"
      >
        下线停用
      </button>
      <button
        v-if="template.scope_type === 'DOMAIN' && auth.isAdmin"
        class="btn-ghost btn-xs"
        title="系统管理员可直接共享到平台"
        @click="emit('promote-platform')"
      >
        共享到平台
      </button>
      <button class="btn-ghost btn-xs" @click="emit('view-usage')">引用明细</button>
          <button v-if="canWriteTemplate" class="btn-ghost btn-xs" @click="emit('edit-meta')">编辑</button>
          <button
            v-if="canWriteTemplate"
            class="btn-danger btn-xs"
            :disabled="template.is_builtin"
            @click="emit('delete')"
          >
            删除
          </button>
        </div>
      </header>

      <div class="grid grid-cols-2 gap-3 border-b border-slate-200 px-5 py-3 sm:grid-cols-4">
        <div>
          <p class="text-[10px] uppercase tracking-wider text-slate-500">当前版本</p>
          <p class="mt-0.5 text-lg font-semibold text-indigo-600">v{{ template.current_version }}</p>
        </div>
        <div>
          <p class="text-[10px] uppercase tracking-wider text-slate-500">引用用例</p>
          <p class="mt-0.5 text-lg font-semibold text-slate-900">{{ template.ref_count }}</p>
        </div>
        <div>
          <p class="text-[10px] uppercase tracking-wider text-slate-500">创建时间</p>
          <p class="mt-0.5 text-xs text-slate-700">{{ formatDateTime(template.created_at) }}</p>
        </div>
        <div>
          <p class="text-[10px] uppercase tracking-wider text-slate-500">更新时间</p>
          <p class="mt-0.5 text-xs text-slate-700">{{ formatDateTime(template.updated_at) }}</p>
        </div>
      </div>

      <div class="flex-1 overflow-y-auto px-5 py-4">
        <h3 class="panel-title mb-2">版本历史（{{ versions.length }}）</h3>
        <div class="space-y-2">
          <div
            v-for="version in versions"
            :key="version.id"
            class="rounded-xl border border-slate-200 bg-slate-50"
          >
            <div class="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-mono text-xs font-semibold text-indigo-600">v{{ version.version }}</span>
                <span v-if="version.version === template.current_version" class="tag">当前</span>
                <span class="text-[11px] text-slate-600">{{ version.changelog || '无变更说明' }}</span>
                <span class="text-[10px] text-slate-500">{{ version.created_by || 'system' }} · {{ formatDateTime(version.created_at) }}</span>
              </div>
              <div class="flex flex-wrap items-center gap-1.5">
                <button
                  v-if="canInProject('prompt:write')"
                  class="btn-ghost btn-xs"
                  @click="emit('sandbox', version.version)"
                >
                  用此版本试用
                </button>
                <button
                  v-if="version.version !== template.current_version && canRollbackTemplate"
                  class="btn-ghost btn-xs text-amber-700"
                  @click="emit('rollback', version.version)"
                >
                  回滚到此版本
                </button>
              </div>
            </div>
            <div v-if="version.variables?.length" class="flex flex-wrap gap-1 px-3 pb-2">
              <span v-for="variable in version.variables" :key="variable" class="tag font-mono">
                {{ variable }}
              </span>
            </div>
            <details class="border-t border-slate-200">
              <summary class="cursor-pointer px-3 py-1.5 text-[11px] text-slate-500 hover:text-slate-700">
                查看模板内容
              </summary>
              <pre class="mono max-h-64 overflow-auto whitespace-pre-wrap border-t border-slate-200 p-3 text-slate-700">{{ version.content }}</pre>
            </details>
          </div>
          <EmptyState v-if="versions.length === 0" compact title="暂无版本内容" />
        </div>

        <div class="mt-4 flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500">
          <span>模板类型：{{ statusLabel(template.template_type) }}</span>
          <TemplateVariableTips
            :groups="buildPromptTemplateGroups(template.template_type)"
            :title="`${templateTypeLabel(template.template_type)}可用变量与表达式`"
            subtitle="该类型模板支持的全部内置占位符、函数与过滤器（点击复制）"
          />
        </div>
      </div>
    </template>
  </section>
</template>
