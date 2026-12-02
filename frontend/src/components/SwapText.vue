<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    text?: string | number | null
    tag?: string
  }>(),
  { text: '', tag: 'span' },
)

/** 文本变化时换 key 重挂载，播放一次「淡入 + 上浮」；文字是 WebSocket 同步来的，不做位移动画会显得突兀。 */
const value = computed(() => (props.text === null || props.text === undefined ? '' : String(props.text)))
</script>

<template>
  <component :is="tag" class="swap-text">
    <span :key="value" class="swap-text__item">{{ value }}</span>
  </component>
</template>

<style scoped>
.swap-text {
  display: inline-block;
}

.swap-text__item {
  display: inline-block;
  animation: swap-text-in 180ms cubic-bezier(0.22, 0.61, 0.36, 1);
}

@keyframes swap-text-in {
  from {
    opacity: 0;
    transform: translateY(2px);
  }
  to {
    opacity: 1;
    transform: none;
  }
}
</style>
