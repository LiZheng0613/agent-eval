<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import { ApiError } from '../api/client'
import { useToastStore } from '../stores/toast'
import { useAuthStore } from '../stores/auth'
import AccessTabs from './AccessTabs.vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import DateTimePicker from '../components/DateTimePicker.vue'
import { readPageSize, savePageSize } from '../utils/pagination'
import type { AuditLog } from '../types'
import SelectButton from '../components/SelectButton.vue'

const toast = useToastStore()
const auth = useAuthStore()

const PAGE_SIZE_OPTIONS = [20, 50, 100]
const logs = ref<AuditLog[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('access.audit.pageSize', 20, PAGE_SIZE_OPTIONS))
const loading = ref(false)

const action = ref('')
const resource = ref('all')
const result = ref('all')
const scopeMode = ref<'project' | 'all'>('all')
// 平台管理视图默认全平台：具备平台级 audit:read 者（SYSTEM_ADMIN / PLATFORM_AUDITOR）均可用
const canReadPlatformAudit = computed(() => auth.canPlatform('audit:read'))
const dateFrom = ref('')
const dateTo = ref('')

const expandedId = ref<number | null>(null)

function toggleDetail(id: number): void {
  expandedId.value = expandedId.value === id ? null : id
}

function csvCell(value: unknown): string {
  const raw = value === null || value === undefined ? '' : String(value)
  const safe = /^[=+\-@\t\r]/.test(raw) ? `'${raw}` : raw
  return `"${safe.replace(/"/g, '""')}"`
}

function exportCsv(): void {
  if (!logs.value.length) {
    toast.info('当前筛选条件下没有可导出的审计日志')
    return
  }
  const header = ['时间', '操作人', '操作人ID', '动作', '资源', '资源ID', '路径', '结果', 'IP', '详情']
  const rows = logs.value.map((log) => [
    log.created_at,
    log.actor_username,
    log.actor_id ?? '',
    log.action,
    log.resource,
    log.resource_id ?? '',
    log.path ?? '',
    log.success ? '成功' : '失败',
    log.ip ?? '',
    log.detail ? JSON.stringify(log.detail) : '',
  ])
  const content = `\uFEFF${[header, ...rows].map((r) => r.map(csvCell).join(',')).join('\r\n')}`
  const blob = new Blob([content], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `audit_logs_page${page.value}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 5000)
  toast.success(`已导出当前页 ${logs.value.length} 条审计日志`)
}

function errorMessage(exc: unknown): string {
  return exc instanceof ApiError ? exc.message : '加载失败，请稍后重试'
}

function actionLabel(value: string): string {
  const labels: Record<string, string> = {
    'auth.login': '登录',
    'auth.login_failed': '登录失败',
    'auth.logout': '退出登录',
    'auth.change_password': '修改密码',
    'user.create': '新建用户',
    'user.update': '更新用户',
    'user.assign_roles': '角色变更',
    'user.reset_password': '重置密码',
    'user.unlock': '解锁账号',
    'role.create': '新建角色',
    'role.update': '更新角色',
    'role.update_permissions': '权限变更',
    'role.delete': '删除角色',
    'maintenance.cleanup.trigger': '触发数据清理',
    'maintenance.cleanup.run': '执行数据清理',
    'notification.channel.create': '新建通知渠道',
    'notification.channel.update': '更新通知渠道',
    'notification.channel.delete': '删除通知渠道',
    'case.promotion.submit': '提交用例晋级',
    'case.promotion.approve': '批准用例晋级',
    'case.promotion.reject': '拒绝用例晋级',
    'case.promotion.changes_requested': '晋级退回修改',
    'case.promotion.withdraw': '撤回用例晋级',
    'telemetry.provider.create': '新建外部底座',
    'telemetry.provider.update': '更新外部底座',
    'telemetry.provider.delete': '删除外部底座',
  }
  return labels[value] ?? value
}

function actionTone(value: string): string {
  if (value.includes('failed')) return 'rose'
  if (value.includes('create') || value.includes('login') || value.includes('unlock')) return 'green'
  if (value.includes('role') || value.includes('permission')) return 'indigo'
  return 'amber'
}

function dateLabel(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

async function load(): Promise<void> {
  loading.value = true
  try {
    const pageData = await api.auditLogs.list({
      page: page.value,
      page_size: pageSize.value,
      action: action.value || undefined,
      resource: resource.value === 'all' ? undefined : resource.value,
      success: result.value === 'all' ? undefined : result.value === 'success',
      scope: canReadPlatformAudit.value ? scopeMode.value : undefined,
      date_from: dateFrom.value ? `${dateFrom.value}T00:00:00` : undefined,
      date_to: dateTo.value ? `${dateTo.value}T23:59:59` : undefined,
    })
    if (page.value > 1 && pageData.items.length === 0 && pageData.total > 0) {
      page.value = Math.max(1, Math.ceil(pageData.total / pageSize.value))
      return await load()
    }
    logs.value = pageData.items
    total.value = pageData.total
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

function apply(): void {
  page.value = 1
  void load()
}

function reset(): void {
  action.value = ''
  resource.value = 'all'
  result.value = 'all'
  scopeMode.value = 'all'
  dateFrom.value = ''
  dateTo.value = ''
  page.value = 1
  void load()
}

function goPage(next: number): void {
  page.value = next
  void load()
}

function changePageSize(size: number): void {
  pageSize.value = size
  savePageSize('access.audit.pageSize', size)
  page.value = 1
  void load()
}

onMounted(() => {
  void load()
})
</script>

<template>
  <PageHeader
    eyebrow="ACCESS CONTROL · 访问审计"
    title="访问审计"
    description="查看登录、授权与关键系统操作记录，点击记录行展开详情。"
    class="mb-4"
  >
    <template #actions>
      <button class="btn" @click="exportCsv">导出当前页 CSV</button>
    </template>
  </PageHeader>

  <AccessTabs class="mb-4" />

  <div class="card mb-3 flex flex-wrap items-center gap-2 p-3">
    <DateTimePicker
      v-model="dateFrom"
      mode="date"
      compact
      class="!w-36"
      placeholder="开始日期"
    />
    <span class="text-xs text-slate-400">至</span>
    <DateTimePicker
      v-model="dateTo"
      mode="date"
      compact
      class="!w-36"
      placeholder="结束日期"
    />
    <input v-model="action" class="input !h-8 !w-44 !py-1 text-xs" placeholder="动作，如 user.create" title="支持分号分隔多个动作" />
    <select v-if="canReadPlatformAudit" v-model="scopeMode" class="input !h-8 !w-32 !py-1 text-xs">
      <SelectButton />
      <option value="project">当前项目</option>
      <option value="all">全平台</option>
    </select>
    <select v-model="resource" class="input !h-8 !w-32 !py-1 text-xs">
      <SelectButton />
      <option value="all">全部资源</option>
      <option value="user">用户</option>
      <option value="role">角色</option>
      <option value="auth">认证</option>
      <option value="case">用例</option>
      <option value="task">任务</option>
    </select>
    <select v-model="result" class="input !h-8 !w-28 !py-1 text-xs">
      <SelectButton />
      <option value="all">全部结果</option>
      <option value="success">成功</option>
      <option value="failed">失败</option>
    </select>
    <button class="btn btn-xs btn-primary" @click="apply">应用筛选</button>
    <button class="btn btn-xs btn-ghost" @click="reset">重置</button>
  </div>

  <div class="card overflow-hidden">
    <div class="flex items-center justify-between border-b border-line-soft px-4 py-3">
      <p class="panel-title">审计记录</p>
      <span class="text-xs text-slate-500">共 {{ total }} 条 · 保留近 180 天</span>
    </div>

    <div class="overflow-x-auto">
      <table class="table-shell min-w-[780px]">
        <thead>
          <tr>
            <th class="th w-36">时间</th>
            <th class="th w-40">操作人</th>
            <th class="th w-48">动作</th>
            <th class="th">对象</th>
            <th class="th w-20">结果</th>
            <th class="th w-32 max-lg:hidden">IP</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="log in logs" :key="log.id">
            <tr
              class="cursor-pointer"
              @click="toggleDetail(log.id)"
            >
              <td class="td whitespace-nowrap font-mono text-xs text-slate-500">{{ dateLabel(log.created_at) }}</td>
              <td class="td">
                <div class="flex items-center gap-2">
                  <span class="grid h-6 w-6 shrink-0 place-items-center rounded-md bg-indigo-50 text-[11px] font-bold text-indigo-700">{{ log.actor_username.slice(0, 1) }}</span>
                  <span class="min-w-0">
                    <span class="block truncate text-xs font-semibold text-ink-soft">{{ log.actor_username }}</span>
                    <span class="block text-[11px] text-slate-400">用户 #{{ log.actor_id ?? '—' }}</span>
                  </span>
                </div>
              </td>
              <td class="td max-w-[200px] overflow-hidden">
                <span
                  class="inline-flex max-w-full truncate rounded-md px-2 py-0.5 text-[11px] font-semibold"
                  :title="log.action"
                  :class="{
                    'bg-indigo-50 text-indigo-700': actionTone(log.action) === 'indigo',
                    'bg-emerald-50 text-emerald-700': actionTone(log.action) === 'green',
                    'bg-amber-50 text-amber-700': actionTone(log.action) === 'amber',
                    'bg-rose-50 text-rose-700': actionTone(log.action) === 'rose',
                  }"
                >
                  {{ actionLabel(log.action) }}
                </span>
              </td>
              <td class="td max-w-[320px] truncate text-xs text-slate-600" :title="`${log.resource}${log.resource_id ? ` #${log.resource_id}` : ''} ${log.path || ''}`">
                {{ log.resource }}<span v-if="log.resource_id" class="font-mono text-slate-400"> #{{ log.resource_id }}</span>
                <span v-if="log.path" class="ml-1.5 text-[11px] text-slate-400">{{ log.path }}</span>
              </td>
              <td class="td whitespace-nowrap">
                <span class="inline-flex items-center gap-1 text-xs font-semibold" :class="log.success ? 'text-emerald-600' : 'text-rose-600'">
                  <span class="h-1.5 w-1.5 rounded-full bg-current" />{{ log.success ? '成功' : '失败' }}
                </span>
              </td>
              <td class="td whitespace-nowrap font-mono text-xs text-slate-500 max-lg:hidden">{{ log.ip || '—' }}</td>
            </tr>
            <tr v-if="expandedId === log.id" class="bg-slate-50/70">
              <td colspan="6" class="px-4 py-3">
                <pre class="max-h-48 overflow-auto rounded-lg border border-line bg-white p-2.5 font-mono text-xs text-slate-700">{{ log.detail ? JSON.stringify(log.detail, null, 2) : '（无附加详情）' }}</pre>
              </td>
            </tr>
          </template>
          <tr v-if="!logs.length">
            <td colspan="6" class="px-3 py-12 text-center text-xs text-slate-400">{{ loading ? '加载中…' : '暂无审计记录' }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <PaginationBar
      :total="total"
      :page="page"
      :page-size="pageSize"
      :page-size-options="PAGE_SIZE_OPTIONS"
      :loading="loading"
      unit="条日志"
      @update:page="goPage"
      @update:page-size="changePageSize"
    />
  </div>
</template>

