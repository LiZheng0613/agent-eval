<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { useEscLayer } from '../composables/useEscLayer'

const props = withDefaults(
  defineProps<{
    text?: string
    title?: string
    width?: number
  }>(),
  {
    text: '',
    title: '',
    width: 300,
  },
)

const open = ref(false)
const triggerRef = ref<HTMLButtonElement | null>(null)
const panelRef = ref<HTMLDivElement | null>(null)
const panelStyle = ref<Record<string, string>>({})

function updatePosition(): void {
  const trigger = triggerRef.value
  if (!trigger) return
  const rect = trigger.getBoundingClientRect()
  const w = Math.min(props.width, window.innerWidth - 24)
  let left = rect.left + rect.width / 2 - w / 2
  left = Math.max(12, Math.min(left, window.innerWidth - w - 12))
  const openUpward = window.innerHeight - rect.bottom < 160 && rect.top > 160
  const top = openUpward ? Math.max(12, rect.top - 8) : rect.bottom + 8
  panelStyle.value = {
    width: `${w}px`,
    left: `${Math.round(left)}px`,
    top: `${Math.round(top)}px`,
    transform: openUpward ? 'translateY(-100%)' : 'none',
  }
}

async function toggle(): Promise<void> {
  open.value = !open.value
  if (open.value) {
    await nextTick()
    updatePosition()
  }
}

function close(): void {
  open.value = false
}

function onDocClick(event: MouseEvent): void {
  if (!open.value) return
  const target = event.target as Node | null
  if (triggerRef.value?.contains(target) || panelRef.value?.contains(target)) return
  open.value = false
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && open.value) close()
}

useEscLayer(open)

onMounted(() => {
  document.addEventListener('click', onDocClick)
  window.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('click', onDocClick)
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <span class="inline-flex align-middle">
    <button
      ref="triggerRef"
      type="button"
      class="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full border border-slate-300 bg-white text-[10px] font-semibold leading-none text-slate-500 transition hover:border-brand hover:text-brand"
      :aria-expanded="open"
      aria-label="查看说明"
      @click.stop="toggle"
    >
      ?
    </button>
    <Teleport to="body">
      <div
        v-if="open"
        ref="panelRef"
        role="tooltip"
        class="fixed z-[80] rounded-xl border border-line bg-white p-3 text-xs leading-relaxed text-slate-600 shadow-[0_16px_38px_-16px_rgba(15,23,42,0.35)]"
        :style="panelStyle"
        @click.stop
      >
        <p v-if="title" class="mb-1 font-semibold text-ink">{{ title }}</p>
        <slot>
          <p class="whitespace-pre-line">{{ text }}</p>
        </slot>
      </div>
    </Teleport>
  </span>
</template>
