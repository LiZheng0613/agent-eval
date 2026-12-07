<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import PageHeader from '../components/PageHeader.vue'
import ApprovalBoard from './components/ApprovalBoard.vue'
import ApprovalDetailDrawer from './components/ApprovalDetailDrawer.vue'
import { useWorkspaceStore } from '../stores/workspace'

const route = useRoute()
const router = useRouter()
const workspace = useWorkspaceStore()
const projectId = computed(() => workspace.currentProject?.id ?? null)
const board = ref<InstanceType<typeof ApprovalBoard> | null>(null)
const activeId = ref<number | null>(null)
const drawerOpen = ref(false)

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
    <div class="rounded bg-slate-50 p-3 text-sm text-slate-600">
      上游基线的预览、对比、同步与忽略仍保留在原用例流转工具条；审批处置统一由本页复用审批中心完成。
    </div>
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
