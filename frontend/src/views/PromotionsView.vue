<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import PageHeader from '../components/PageHeader.vue'
import ApprovalBoard from './components/ApprovalBoard.vue'
import ApprovalDetailDrawer from './components/ApprovalDetailDrawer.vue'
import { api } from '../api'
import type { UpstreamDiffResult, UpstreamUpdateItem } from '../types'
import { errorMessage } from '../utils/errors'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'

const route = useRoute()
const router = useRouter()
const workspace = useWorkspaceStore()
const toast = useToastStore()
const projectId = computed(() => workspace.currentProject?.id ?? null)
const board = ref<InstanceType<typeof ApprovalBoard> | null>(null)
const activeId = ref<number | null>(null)
const drawerOpen = ref(false)
const upstreamUpdates = ref<UpstreamUpdateItem[]>([])
const upstreamLoading = ref(false)
const upstreamDiff = ref<UpstreamDiffResult | null>(null)
const selectedUpstreamId = ref<number | null>(null)

async function loadUpstreamUpdates(): Promise<void> {
  upstreamLoading.value = true
  try {
    upstreamUpdates.value = await api.caseFlow.upstreamUpdates()
  } catch (exc) {
    upstreamUpdates.value = []
    toast.error(errorMessage(exc, '加载上游基线失败'))
  } finally {
    upstreamLoading.value = false
  }
}

async function previewUpstreamDiff(): Promise<void> {
  if (!selectedUpstreamId.value) return
  try {
    upstreamDiff.value = await api.caseFlow.upstreamDiff(selectedUpstreamId.value)
  } catch (exc) {
    upstreamDiff.value = null
    toast.error(errorMessage(exc, '加载上游 Diff 失败'))
  }
}

async function syncSelectedUpstream(): Promise<void> {
  if (!selectedUpstreamId.value) return
  try {
    await api.caseFlow.syncUpstream(selectedUpstreamId.value)
    toast.success('已同步上游基线')
    await loadUpstreamUpdates()
    upstreamDiff.value = null
  } catch (exc) {
    toast.error(errorMessage(exc, '同步上游失败'))
  }
}

async function ignoreSelectedUpstream(): Promise<void> {
  if (!selectedUpstreamId.value) return
  try {
    await api.caseFlow.ignoreUpstream(selectedUpstreamId.value)
    toast.success('已忽略该上游版本')
    await loadUpstreamUpdates()
    upstreamDiff.value = null
  } catch (exc) {
    toast.error(errorMessage(exc, '忽略上游失败'))
  }
}

onMounted(() => void loadUpstreamUpdates())

function openDetail(id: number): void {
  activeId.value = id
  drawerOpen.value = true
  void router.replace({ query: { ...route.query, id: String(id) } })
}

function closeDetail(): void {
  drawerOpen.value = false
}

function changed(): void {
  board.value?.reload()
}
</script>

<template>
  <div class="space-y-4">
    <PageHeader
      title="用例流转"
      subtitle="DEV ↔ QA 晋级 / 下发的四道门禁、快照 Diff 与执行证据统一在审批中心处置"
    />
    <section class="card space-y-3 p-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 class="text-sm font-semibold text-slate-800">上游基线同步工具条</h2>
          <p class="text-xs text-slate-500">预览 QA 上游更新、对比字段 Diff，并选择同步或忽略；审批处置仍由下方审批中心统一完成。</p>
        </div>
        <button class="btn-ghost btn-xs" :disabled="upstreamLoading" @click="loadUpstreamUpdates">
          {{ upstreamLoading ? '刷新中…' : '刷新上游更新' }}
        </button>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <select v-model.number="selectedUpstreamId" class="input w-72">
          <option :value="null">选择存在上游更新的用例</option>
          <option v-for="item in upstreamUpdates" :key="item.dev_case_id" :value="item.dev_case_id">
            #{{ item.dev_case_id }} · {{ item.dev_case_code }} · 上游 v{{ item.upstream_version }} / 本地 v{{ item.local_version }}
          </option>
        </select>
        <button class="btn-ghost btn-xs" :disabled="!selectedUpstreamId" @click="previewUpstreamDiff">对比 Diff</button>
        <button class="btn-ghost btn-xs" :disabled="!selectedUpstreamId" @click="syncSelectedUpstream">同步上游</button>
        <button class="btn-ghost btn-xs" :disabled="!selectedUpstreamId" @click="ignoreSelectedUpstream">忽略该版本</button>
        <span class="text-xs text-slate-500">共 {{ upstreamUpdates.length }} 条上游更新</span>
      </div>
      <pre v-if="upstreamDiff" class="max-h-56 overflow-auto rounded bg-slate-900 p-3 text-xs text-slate-100">{{ JSON.stringify(upstreamDiff, null, 2) }}</pre>
    </section>
    <ApprovalBoard
      ref="board"
      category="CASE"
      :project-id="projectId"
      @open="openDetail"
    />
    <ApprovalDetailDrawer
      :approval-id="activeId"
      :open="drawerOpen"
      @close="closeDetail"
      @changed="changed"
    />
  </div>
</template>
