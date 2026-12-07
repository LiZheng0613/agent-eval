<script setup lang="ts">
/**
 * 责任人 / 负责人模糊搜索下拉框。
 *
 * - 输入姓名或用户名时远程搜索启用账号（后端只返回 id / username / display_name）。
 * - 仍允许输入自定义名称，兼容历史「核心业务组」等非账号责任人。
 * - 项目上下文取自 props.projectId，未传时回退到当前工作空间项目。
 */
import { computed, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue'
import { onboardingApi } from '../api/onboarding'
import { useWorkspaceStore } from '../stores/workspace'
import type { UserOption } from '../types'

const props = withDefaults(
  defineProps<{
    projectId?: number | null
    placeholder?: string
    disabled?: boolean
  }>(),
  {
    projectId: null,
    placeholder: '搜索姓名 / 用户名，或输入自定义名称',
    disabled: false,
  },
)

const model = defineModel<string | null>({ default: '' })
const emit = defineEmits<{
  select: [option: UserOption]
  clear: []
}>()
const workspace = useWorkspaceStore()

const rootEl = ref<HTMLElement | null>(null)
const keyword = ref(model.value ?? '')
const open = ref(false)
const loading = ref(false)
const options = ref<UserOption[]>([])
const activeIndex = ref(-1)

const projectId = computed(() => props.projectId ?? workspace.currentProject?.id ?? null)
const canClear = computed(() => Boolean((model.value ?? '').trim()) && !props.disabled)
const listId = `user-search-options-${useId()}`

let timer: ReturnType<typeof window.setTimeout> | null = null
let requestSeq = 0

function optionLabel(option: UserOption): string {
  return (option.display_name || option.username || '').trim() || option.username
}

function optionValue(option: UserOption): string {
  return optionLabel(option)
}

async function search(value: string): Promise<void> {
  const pid = projectId.value
  if (!pid) {
    options.value = []
    return
  }
  const seq = ++requestSeq
  loading.value = true
  try {
    const rows = await onboardingApi.userOptions(pid, value.trim())
    if (seq === requestSeq) options.value = rows
  } catch {
    if (seq === requestSeq) options.value = []
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

function scheduleSearch(value: string): void {
  if (timer !== null) window.clearTimeout(timer)
  timer = window.setTimeout(() => {
    timer = null
    void search(value)
  }, 180)
}

function openDropdown(): void {
  if (props.disabled) return
  open.value = true
  activeIndex.value = -1
  if (timer !== null) window.clearTimeout(timer)
  void search(keyword.value)
}

function closeDropdown(): void {
  open.value = false
  activeIndex.value = -1
}

function select(option: UserOption): void {
  if (timer !== null) {
    window.clearTimeout(timer)
    timer = null
  }
  const value = optionValue(option)
  open.value = false
  activeIndex.value = -1
  keyword.value = value
  model.value = value
  emit('select', option)
}

function clear(): void {
  if (timer !== null) window.clearTimeout(timer)
  open.value = false
  activeIndex.value = -1
  keyword.value = ''
  model.value = ''
  options.value = []
  emit('clear')
}

function moveActive(step: number): void {
  if (!options.value.length) return
  const total = options.value.length
  activeIndex.value = (activeIndex.value + step + total) % total
}

function onFocus(): void {
  openDropdown()
}

function onClick(): void {
  if (!open.value) openDropdown()
}

function onInput(event: Event): void {
  const value = (event.target as HTMLInputElement).value
  keyword.value = value
  model.value = value
  open.value = true
  activeIndex.value = -1
  scheduleSearch(value)
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    if (!open.value) openDropdown()
    else moveActive(1)
    return
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault()
    if (!open.value) openDropdown()
    else moveActive(-1)
    return
  }
  if (event.key === 'Enter' && open.value && activeIndex.value >= 0) {
    event.preventDefault()
    const option = options.value[activeIndex.value]
    if (option) select(option)
    return
  }
  if (event.key === 'Escape' && open.value) {
    event.preventDefault()
    closeDropdown()
    return
  }
  if (event.key === 'Tab') closeDropdown()
}

function onPointerDown(event: PointerEvent): void {
  if (open.value && !rootEl.value?.contains(event.target as Node)) closeDropdown()
}

watch(
  () => model.value,
  (value) => {
    // 输入过程中不回写 keyword，避免光标跳动；仅外部重置时同步展示值。
    if (!open.value) keyword.value = value ?? ''
  },
)

onMounted(() => document.addEventListener('pointerdown', onPointerDown, true))
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onPointerDown, true)
  if (timer !== null) window.clearTimeout(timer)
})
</script>

<template>
  <div ref="rootEl" class="relative w-full">
    <div class="relative">
      <input
        v-model="keyword"
        class="input"
        :class="{ 'pr-9': canClear }"
        :placeholder="placeholder"
        :disabled="disabled"
        type="text"
        role="combobox"
        aria-autocomplete="list"
        :aria-expanded="open"
        :aria-controls="listId"
        :aria-activedescendant="activeIndex >= 0 ? `${listId}-${activeIndex}` : undefined"
        autocomplete="off"
        @focus="onFocus"
        @click="onClick"
        @input="onInput"
        @keydown="onKeydown"
      />
      <button
        v-if="canClear"
        type="button"
        class="absolute right-2 top-1/2 -translate-y-1/2 rounded-md px-1.5 text-base leading-none text-slate-400 transition hover:bg-slate-100 hover:text-slate-600"
        aria-label="清除责任人"
        tabindex="-1"
        @mousedown.prevent
        @click="clear"
      >
        ×
      </button>
    </div>

    <div
      v-if="open"
      :id="listId"
      role="listbox"
      class="absolute z-30 mt-1 max-h-60 w-full overflow-y-auto rounded-xl border border-line bg-white py-1 shadow-lg shadow-slate-900/10"
    >
      <p v-if="loading" class="px-3 py-2 text-xs text-slate-500">搜索中…</p>
      <template v-else-if="options.length">
        <button
          v-for="(option, index) in options"
          :id="`${listId}-${index}`"
          :key="option.id"
          type="button"
          role="option"
          :aria-selected="index === activeIndex"
          class="flex w-full items-center justify-between gap-3 px-3 py-2 text-left text-sm transition"
          :class="index === activeIndex ? 'bg-brand-soft text-brand-deep' : 'text-ink hover:bg-canvas'"
          @mousedown.prevent
          @click="select(option)"
          @mouseenter="activeIndex = index"
        >
          <span class="min-w-0 truncate">{{ optionLabel(option) }}</span>
          <span class="shrink-0 font-mono text-[11px] text-slate-400">@{{ option.username }}</span>
        </button>
      </template>
      <p v-else class="px-3 py-2 text-xs text-slate-500">
        未找到匹配用户，可继续输入自定义名称
      </p>
    </div>
  </div>
</template>
