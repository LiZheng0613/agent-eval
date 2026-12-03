<script setup lang="ts">
import { computed } from 'vue'
import type { AssetScope } from '../types'

const props = defineProps<{ scope: AssetScope | string | null | undefined }>()

const meta = computed(() => {
  switch (props.scope) {
    case 'PLATFORM':
      return { label: '平台共享', cls: 'bg-amber-50 text-amber-700 ring-amber-200' }
    case 'DOMAIN':
      return { label: '业务域共享', cls: 'bg-indigo-50 text-indigo-700 ring-indigo-200' }
    default:
      return { label: '仅本阶段', cls: 'bg-slate-100 text-slate-600 ring-slate-200' }
  }
})
</script>

<template>
  <span
    class="inline-flex items-center rounded-full px-2 py-0.5 text-[10px] font-medium ring-1 ring-inset"
    :class="meta.cls"
  >
    {{ meta.label }}
  </span>
</template>
