<script setup lang="ts">
import { computed } from 'vue'
import { approvalStatusMeta } from '../../utils/approval'

const props = withDefaults(
  defineProps<{
    status: string
    size?: 'sm' | 'md'
  }>(),
  { size: 'md' },
)

const meta = computed(() => approvalStatusMeta(props.status))
</script>

<template>
  <span
    class="inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border font-medium"
    :class="[
      meta.tone,
      size === 'sm' ? 'px-2 py-0.5 text-[10px]' : 'px-2.5 py-0.5 text-[11px]',
    ]"
  >
    <span class="h-1.5 w-1.5 rounded-full" :class="meta.dot" aria-hidden="true" />
    {{ meta.label }}
  </span>
</template>
