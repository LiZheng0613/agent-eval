<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { useEscLayer } from '../composables/useEscLayer'

export interface ActionMenuItem {
  key: string
  label: string
  danger?: boolean
  disabled?: boolean
  title?: string
  dividerBefore?: boolean
  onSelect: () => void
}

const props = withDefaults(
  defineProps<{
    items: ActionMenuItem[]
    label?: string
    size?: 'xs' | 'sm'
    align?: 'left' | 'right'
  }>(),
  {
    label: '更多',
    size: 'xs',
    align: 'right',
  },
)

const open = ref(false)
const triggerRef = ref<HTMLButtonElement | null>(null)
const menuRef = ref<HTMLDivElement | null>(null)
const panelStyle = ref<Record<string, string>>({})

const visibleItems = computed(() => props.items)

function updatePosition(): void {
  const trigger = triggerRef.value
  if (!trigger) return
  const rect = trigger.getBoundingClientRect()
  const menuWidth = 176
  const estHeight = Math.min(320, Math.max(48, visibleItems.value.length * 36 + 12))
  const openUpward = window.innerHeight - rect.bottom < estHeight + 12 && rect.top > estHeight
  const top = openUpward ? Math.max(8, rect.top - estHeight - 6) : rect.bottom + 6
  let left = props.align === 'left' ? rect.left : rect.right - menuWidth
  left = Math.max(8, Math.min(left, window.innerWidth - menuWidth - 8))
  panelStyle.value = {
    top: `${Math.round(top)}px`,
    left: `${Math.round(left)}px`,
    minWidth: `${menuWidth}px`,
  }
}

async function toggle(): Promise<void> {
  if (!visibleItems.value.length) return
  open.value = !open.value
  if (open.value) {
    await nextTick()
    updatePosition()
  }
}

function close(): void {
  open.value = false
}

function handleSelect(item: ActionMenuItem): void {
  if (item.disabled) return
  open.value = false
  item.onSelect()
}

function onDocClick(event: MouseEvent): void {
  if (!open.value) return
  const target = event.target as Node | null
  if (triggerRef.value?.contains(target) || menuRef.value?.contains(target)) return
  open.value = false
}

function onWindowScrollOrResize(): void {
  if (open.value) updatePosition()
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && open.value) close()
}

useEscLayer(open)

onMounted(() => {
  document.addEventListener('click', onDocClick)
  window.addEventListener('keydown', onKeydown)
  window.addEventListener('resize', onWindowScrollOrResize)
  window.addEventListener('scroll', onWindowScrollOrResize, true)
})

onBeforeUnmount(() => {
  document.removeEventListener('click', onDocClick)
  window.removeEventListener('keydown', onKeydown)
  window.removeEventListener('resize', onWindowScrollOrResize)
  window.removeEventListener('scroll', onWindowScrollOrResize, true)
})
</script>

<template>
  <div v-if="visibleItems.length" class="inline-flex">
    <button
      ref="triggerRef"
      type="button"
      class="btn-ghost shrink-0 whitespace-nowrap"
      :class="size === 'xs' ? 'btn-xs' : ''"
      :aria-expanded="open"
      aria-haspopup="menu"
      @click.stop="toggle"
    >
      <span>{{ label }}</span>
      <svg class="h-3.5 w-3.5 text-slate-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
        <path stroke-linecap="round" stroke-linejoin="round" d="m6 9 6 6 6-6" />
      </svg>
    </button>

    <Teleport to="body">
      <div
        v-if="open"
        ref="menuRef"
        role="menu"
        class="fixed z-[75] max-h-80 overflow-y-auto rounded-xl border border-line bg-white p-1 shadow-[0_14px_34px_-16px_rgba(15,23,42,0.35)]"
        :style="panelStyle"
        @click.stop
      >
        <template v-for="item in visibleItems" :key="item.key">
          <div v-if="item.dividerBefore" class="my-1 border-t border-line-soft" />
          <button
            type="button"
            role="menuitem"
            class="flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-45"
            :class="
              item.danger
                ? 'text-rose-600 hover:bg-rose-50'
                : 'text-ink-soft hover:bg-slate-50 hover:text-ink'
            "
            :disabled="item.disabled"
            :title="item.title"
            @click="handleSelect(item)"
          >
            <span class="truncate">{{ item.label }}</span>
          </button>
        </template>
      </div>
    </Teleport>
  </div>
</template>
