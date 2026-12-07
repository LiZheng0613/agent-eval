<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import PageHeader from '../components/PageHeader.vue'
import ApprovalBoard from './components/ApprovalBoard.vue'
import ApprovalDetailDrawer from './components/ApprovalDetailDrawer.vue'

const route = useRoute()
const router = useRouter()

const category = ref<'ALL' | 'ASSET' | 'CASE' | 'ACCESS'>('ALL')
const board = ref<InstanceType<typeof ApprovalBoard> | null>(null)
const activeId = ref<number | null>(null)
const drawerOpen = ref(false)

function parseId(): number | null {
  const raw = route.query.id
  const value = Array.isArray(raw) ? raw[0] : raw
  const id = Number(value)
  return Number.isFinite(id) && id > 0 ? id : null
}

function openDetail(id: number): void {
  activeId.value = id
  drawerOpen.value = true
  void router.replace({ query: { ...route.query, id: String(id) } })
}

function closeDetail(): void {
  drawerOpen.value = false
  const query = { ...route.query }
  delete query.id
  void router.replace({ query })
}

watch(
  () => route.query.id,
  () => {
    const id = parseId()
    if (id && id !== activeId.value) {
      activeId.value = id
      drawerOpen.value = true
    }
  },
  { immediate: true },
)

function changed(): void {
  board.value?.reload()
}
</script>

<template>
  <div class="space-y-4">
    <PageHeader title="审批中心" subtitle="全平台唯一审批入口：资产发布、用例流转、成员与账号治理" />

    <div class="flex flex-wrap items-center gap-2">
      <button
        v-for="item in [
          { value: 'ALL', label: '全部' },
          { value: 'ASSET', label: '资产' },
          { value: 'CASE', label: '用例流转' },
          { value: 'ACCESS', label: '成员与账号' },
        ]"
        :key="item.value"
        class="rounded-full px-3 py-1 text-sm"
        :class="category === item.value ? 'bg-slate-900 text-white' : 'bg-slate-100 text-slate-600'"
        @click="category = item.value as typeof category"
      >
        {{ item.label }}
      </button>
    </div>

    <ApprovalBoard
      ref="board"
      :category="category === 'ALL' ? undefined : category"
      :initial-box="'incoming'"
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
