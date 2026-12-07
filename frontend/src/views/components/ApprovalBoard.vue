<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { api } from '../../api'
import EmptyState from '../../components/EmptyState.vue'
import type { ApprovalItem } from '../../types'
import { errorMessage } from '../../utils/errors'
import { formatDateTime } from '../../utils/format'
import { useToastStore } from '../../stores/toast'

const props = withDefaults(
  defineProps<{
    category?: 'ASSET' | 'CASE' | 'ACCESS'
    projectId?: number | null
    initialBox?: 'incoming' | 'outgoing' | 'history'
  }>(),
  { category: undefined, projectId: null, initialBox: 'incoming' },
)
const emit = defineEmits<{ open: [id: number] }>()
const toast = useToastStore()

const STATUS_META: Record<string, { label: string; className: string }> = {
  PENDING: { label: '待审批', className: 'bg-amber-50 text-amber-700' },
  APPROVED: { label: '已通过', className: 'bg-emerald-50 text-emerald-700' },
  REJECTED: { label: '已拒绝', className: 'bg-rose-50 text-rose-700' },
  CHANGES_REQUESTED: { label: '退回修改', className: 'bg-orange-50 text-orange-700' },
  WITHDRAWN: { label: '已撤回', className: 'bg-slate-100 text-slate-600' },
  EXPIRED: { label: '已过期', className: 'bg-slate-200 text-slate-600' },
  STALE: { label: '源已漂移', className: 'bg-fuchsia-50 text-fuchsia-700' },
  FAILED_PRECONDITION: { label: '前置门禁未通过', className: 'bg-rose-100 text-rose-700' },
}

const KIND_META: Record<string, string> = {
  ASSET_PUBLISH: '资产发布',
  ASSET_PROMOTE_PLATFORM: '平台提升',
  ENV_SHARE_IN_PROJECT: '环境转共享',
  CASE_PROMOTION: '用例晋级',
  CASE_TRANSFER: '用例下发',
  JOIN_PROJECT: '项目入组',
  UPGRADE_PROJECT_ROLE: '项目角色升级',
  JOIN_DOMAIN: '业务域加入',
  UPGRADE_DOMAIN_ROLE: '业务域角色升级',
  DOMAIN_REGISTRATION: '新域注册',
  USER_REGISTRATION: '用户注册',
}

const box = ref<'incoming' | 'outgoing' | 'history'>(props.initialBox)
const status = ref('')
const kind = ref('')
const keyword = ref('')
const page = ref(1)
const pageSize = 20
const total = ref(0)
const rows = ref<ApprovalItem[]>([])
const loading = ref(false)

function statusMeta(value: string) {
  return STATUS_META[value] ?? { label: value, className: 'bg-slate-100 text-slate-600' }
}

async function load(): Promise<void> {
  loading.value = true
  try {
    const data = await api.approvals.list({
      box: box.value,
      category: props.category ?? null,
      kind: kind.value || null,
      status: status.value || null,
      project_id: props.projectId ?? null,
      keyword: keyword.value.trim() || null,
      page: page.value,
      page_size: pageSize,
    })
    rows.value = data.items
    total.value = data.total
  } catch (exc) {
    rows.value = []
    total.value = 0
    toast.error(errorMessage(exc, '加载审批单失败'))
  } finally {
    loading.value = false
  }
}

watch([box, status, kind], () => {
  page.value = 1
  void load()
})
watch(
  () => props.projectId,
  () => {
    page.value = 1
    void load()
  },
)

onMounted(() => void load())

defineExpose({ reload: load })
</script>

<template>
  <section class="space-y-3">
    <div class="flex flex-wrap items-center gap-2">
      <select v-model="box" class="input w-32">
        <option value="incoming">待我审批</option>
        <option value="outgoing">我发起的</option>
        <option value="history">历史记录</option>
      </select>
      <select v-model="status" class="input w-36">
        <option value="">全部状态</option>
        <option v-for="(meta, key) in STATUS_META" :key="key" :value="key">
          {{ meta.label }}
        </option>
      </select>
      <select v-model="kind" class="input w-40">
        <option value="">全部类型</option>
        <option v-for="(label, key) in KIND_META" :key="key" :value="key">
          {{ label }}
        </option>
      </select>
      <input
        v-model="keyword"
        class="input w-56"
        placeholder="标题 / 编码 / 申请人"
        @keyup.enter="page = 1; void load()"
      />
      <button class="btn-ghost" :disabled="loading" @click="page = 1; void load()">
        刷新
      </button>
    </div>

    <div class="card overflow-hidden">
      <table class="w-full text-sm">
        <thead class="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-500">
          <tr>
            <th class="px-4 py-2">类型</th>
            <th class="px-4 py-2">标题</th>
            <th class="px-4 py-2">申请人</th>
            <th class="px-4 py-2">状态</th>
            <th class="px-4 py-2">提交时间</th>
            <th class="px-4 py-2"></th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="!rows.length">
            <td colspan="6" class="px-4 py-10">
              <EmptyState title="暂无审批单" description="当前筛选条件下没有可展示的审批记录。" />
            </td>
          </tr>
          <tr
            v-for="row in rows"
            :key="row.id"
            class="cursor-pointer border-t border-slate-100 hover:bg-slate-50"
            @click="emit('open', row.id)"
          >
            <td class="px-4 py-2 text-slate-600">{{ KIND_META[row.kind] ?? row.kind }}</td>
            <td class="px-4 py-2">
              <div class="font-medium text-slate-900">{{ row.title }}</div>
              <div v-if="row.resource_code" class="text-xs text-slate-500">{{ row.resource_code }}</div>
            </td>
            <td class="px-4 py-2 text-slate-600">{{ row.requested_by_name }}</td>
            <td class="px-4 py-2">
              <span class="rounded-full px-2 py-0.5 text-xs" :class="statusMeta(row.status).className">
                {{ statusMeta(row.status).label }}
              </span>
            </td>
            <td class="px-4 py-2 text-slate-500">{{ formatDateTime(row.created_at) }}</td>
            <td class="px-4 py-2 text-right">
              <button class="btn-ghost text-xs" @click.stop="emit('open', row.id)">查看</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="flex items-center justify-between text-sm text-slate-500">
      <span>共 {{ total }} 条</span>
      <div class="flex items-center gap-2">
        <button class="btn-ghost" :disabled="page <= 1 || loading" @click="page -= 1; void load()">
          上一页
        </button>
        <span>{{ page }}</span>
        <button
          class="btn-ghost"
          :disabled="page * pageSize >= total || loading"
          @click="page += 1; void load()"
        >
          下一页
        </button>
      </div>
    </div>
  </section>
</template>
