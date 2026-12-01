<script setup lang="ts">
import { computed } from 'vue'
import RollingDigit from './RollingDigit.vue'

const props = withDefaults(
  defineProps<{
    value: number
    /** 预留的最大位数；不足的前导位隐藏但保留宽度，避免数字增长时布局跳动。 */
    maxDigits?: number
    minDigits?: number
  }>(),
  { maxDigits: 3, minDigits: 1 },
)

const numericValue = computed(() => Math.max(0, Math.floor(props.value || 0)))

const slots = computed(() => {
  const text = String(numericValue.value)
  const width = Math.max(1, props.minDigits, props.maxDigits, text.length)
  const leading = width - text.length
  return Array.from({ length: width }, (_, index) => {
    // 用位权做 key：位数增加时只在最前面加槽位，已有数字不会被 Vue 复用错位
    const place = width - 1 - index
    if (index < leading) return { key: place, hidden: true, value: 0 }
    return { key: place, hidden: false, value: Number(text[index - leading] ?? 0) }
  })
})
</script>

<template>
  <span class="rolling-number" role="img" :aria-label="String(numericValue)">
    <span
      v-for="slot in slots"
      :key="slot.key"
      class="rolling-number__slot"
      :class="{ 'is-hidden': slot.hidden }"
      aria-hidden="true"
    >
      <RollingDigit :value="slot.value" />
    </span>
  </span>
</template>

<style scoped>
.rolling-number {
  display: inline-flex;
  align-items: flex-start;
  height: 1em;
  overflow: hidden;
  vertical-align: -0.06em;
  font-variant-numeric: tabular-nums;
  line-height: 1;
}

.rolling-number__slot {
  display: inline-block;
}

.rolling-number__slot.is-hidden {
  visibility: hidden;
}
</style>
