<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { useEscLayer } from '../composables/useEscLayer'
import { copyText } from '../utils/clipboard'
import { useToastStore } from '../stores/toast'
import type { TemplateVarGroup, TemplateVarItem } from '../utils/templateVariables'

const props = withDefaults(
  defineProps<{
    groups: TemplateVarGroup[]
    title?: string
    subtitle?: string
    buttonLabel?: string
    /** true 时点击条目触发 insert 事件并由调用方插入编辑器；false 时直接复制到剪贴板 */
    insertable?: boolean
    align?: 'left' | 'right'
  }>(),
  {
    title: '可用变量与表达式',
    subtitle: '',
    buttonLabel: '',
    insertable: false,
    align: 'right',
  },
)

const emit = defineEmits<{
  (event: 'insert', snippet: string): void
}>()

const toast = useToastStore()
const open = ref(false)
const keyword = ref('')
const activeGroupId = ref<string>('__ALL__')
const triggerRef = ref<HTMLButtonElement | null>(null)
const panelRef = ref<HTMLDivElement | null>(null)
const panelStyle = ref<Record<string, string>>({})

const totalCount = computed(() =>
  props.groups.reduce((sum, group) => sum + group.items.length, 0),
)

const resolvedButtonLabel = computed(() => {
  if (props.buttonLabel) return props.buttonLabel
  return `可用变量 · ${totalCount.value}`
})

const filteredGroups = computed(() => {
  const q = keyword.value.trim().toLowerCase()
  const source =
    activeGroupId.value === '__ALL__'
      ? props.groups
      : props.groups.filter((g) => g.id === activeGroupId.value)
  if (!q) return source
  return source
    .map((group) => ({
      ...group,
      items: group.items.filter(
        (item) =>
          item.name.toLowerCase().includes(q) ||
          item.insert.toLowerCase().includes(q) ||
          item.desc.toLowerCase().includes(q) ||
          (item.badge ?? '').toLowerCase().includes(q),
      ),
    }))
    .filter((group) => group.items.length > 0)
})

function updatePosition(): void {
  const trigger = triggerRef.value
  if (!trigger) return
  const rect = trigger.getBoundingClientRect()
  const panelWidth = Math.min(540, window.innerWidth - 24)
  const panelHeight = 430
  const openUpward =
    window.innerHeight - rect.bottom < panelHeight + 16 && rect.top > panelHeight
  const top = openUpward
    ? Math.max(12, rect.top - panelHeight - 8)
    : Math.min(window.innerHeight - panelHeight - 12, rect.bottom + 8)
  let left = props.align === 'left' ? rect.left : rect.right - panelWidth
  left = Math.max(12, Math.min(left, window.innerWidth - panelWidth - 12))
  panelStyle.value = {
    top: `${Math.round(top)}px`,
    left: `${Math.round(left)}px`,
    width: `${Math.round(panelWidth)}px`,
  }
}

async function toggle(): Promise<void> {
  open.value = !open.value
  if (open.value) {
    activeGroupId.value = '__ALL__'
    keyword.value = ''
    await nextTick()
    updatePosition()
  }
}

async function handleSelect(item: TemplateVarItem): Promise<void> {
  if (props.insertable) {
    emit('insert', item.insert)
    open.value = false
    return
  }
  const ok = await copyText(item.insert)
  if (ok) toast.success(`已复制 ${item.insert.length > 40 ? item.name : item.insert}`)
  else toast.error('复制失败，请手动复制')
}

async function handleCopyOnly(item: TemplateVarItem): Promise<void> {
  const ok = await copyText(item.insert)
  if (ok) toast.success(`已复制 ${item.insert.length > 40 ? item.name : item.insert}`)
  else toast.error('复制失败，请手动复制')
}

function onDocClick(event: MouseEvent): void {
  if (!open.value) return
  const target = event.target as Node | null
  if (triggerRef.value?.contains(target) || panelRef.value?.contains(target)) return
  open.value = false
}

function onWindowUpdate(): void {
  if (open.value) updatePosition()
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && open.value) open.value = false
}

useEscLayer(open)

onMounted(() => {
  document.addEventListener('click', onDocClick)
  window.addEventListener('keydown', onKeydown)
  window.addEventListener('resize', onWindowUpdate)
  window.addEventListener('scroll', onWindowUpdate, true)
})

onBeforeUnmount(() => {
  document.removeEventListener('click', onDocClick)
  window.removeEventListener('keydown', onKeydown)
  window.removeEventListener('resize', onWindowUpdate)
  window.removeEventListener('scroll', onWindowUpdate, true)
})
</script>

<template>
  <span class="inline-flex items-center align-middle">
    <button
      ref="triggerRef"
      type="button"
      class="inline-flex items-center gap-1 rounded-full border border-indigo-200/80 bg-indigo-50/80 px-2 py-0.5 text-[11px] font-medium text-indigo-700 transition hover:border-indigo-300 hover:bg-indigo-100/80"
      :aria-expanded="open"
      @click.stop="toggle"
    >
      <svg class="h-3 w-3 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
        <path stroke-linecap="round" stroke-linejoin="round" d="M8 7 3 12l5 5M16 7l5 5-5 5M14 4l-4 16" />
      </svg>
      <span>{{ resolvedButtonLabel }}</span>
    </button>

    <Teleport to="body">
      <div
        v-if="open"
        ref="panelRef"
        class="fixed z-[90] flex max-h-[430px] flex-col overflow-hidden rounded-2xl border border-line bg-white shadow-[0_20px_50px_-18px_rgba(15,23,42,0.42)]"
        :style="panelStyle"
        @click.stop
      >
        <div class="flex items-start justify-between gap-2 border-b border-line-soft bg-slate-50/80 px-3.5 py-2.5">
          <div class="min-w-0">
            <p class="text-xs font-semibold text-ink">{{ title }}</p>
            <p class="mt-0.5 text-[11px] text-slate-500">
              {{ subtitle || (insertable ? '点击条目可直接插入编辑器，或点右侧按钮复制' : '点击条目即可复制占位符，粘贴到配置中即可生效') }}
            </p>
          </div>
          <button
            type="button"
            class="rounded-md p-1 text-slate-400 hover:bg-slate-200/70 hover:text-slate-700"
            aria-label="关闭"
            @click="open = false"
          >
            <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" d="M6 6l12 12M18 6 6 18" />
            </svg>
          </button>
        </div>

        <div class="space-y-2 border-b border-line-soft px-3.5 py-2">
          <input
            v-model="keyword"
            type="text"
            class="input !h-8 !py-1 text-xs"
            placeholder="搜索变量名、函数、过滤器或说明…"
          />
          <div v-if="groups.length > 1" class="flex flex-wrap gap-1">
            <button
              type="button"
              class="rounded-full px-2 py-0.5 text-[11px] font-medium transition"
              :class="activeGroupId === '__ALL__' ? 'bg-indigo-600 text-white' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/80'"
              @click="activeGroupId = '__ALL__'"
            >
              全部 ({{ totalCount }})
            </button>
            <button
              v-for="group in groups"
              :key="group.id"
              type="button"
              class="rounded-full px-2 py-0.5 text-[11px] font-medium transition"
              :class="activeGroupId === group.id ? 'bg-indigo-600 text-white' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/80'"
              @click="activeGroupId = group.id"
            >
              {{ group.label }}
            </button>
          </div>
        </div>

        <div class="flex-1 space-y-3 overflow-y-auto px-3.5 py-2.5">
          <div v-for="group in filteredGroups" :key="group.id" class="space-y-1">
            <p class="text-[10.5px] font-semibold uppercase tracking-wide text-slate-400">
              {{ group.label }}
            </p>
            <div class="space-y-1">
              <div
                v-for="item in group.items"
                :key="`${group.id}-${item.name}`"
                class="group flex items-start justify-between gap-2 rounded-xl border border-transparent bg-slate-50/80 px-2.5 py-1.5 transition hover:border-indigo-200 hover:bg-indigo-50/50"
              >
                <button
                  type="button"
                  class="min-w-0 flex-1 text-left"
                  @click="handleSelect(item)"
                >
                  <div class="flex flex-wrap items-center gap-1.5">
                    <code class="font-mono text-[11.5px] font-semibold text-indigo-700">{{ item.name }}</code>
                    <span
                      v-if="item.badge"
                      class="rounded-full border border-slate-200 bg-white px-1.5 py-0.2 text-[10px] text-slate-500"
                    >
                      {{ item.badge }}
                    </span>
                    <span v-if="item.example" class="truncate font-mono text-[10px] text-slate-400">
                      如 {{ item.example }}
                    </span>
                  </div>
                  <p class="mt-0.5 text-[11px] leading-snug text-slate-600">{{ item.desc }}</p>
                  <pre
                    v-if="item.insert.includes('\n')"
                    class="mt-1.5 max-h-36 overflow-auto rounded-lg border border-slate-200/80 bg-slate-900 px-2.5 py-2 font-mono text-[10.5px] leading-relaxed text-slate-100"
                  >{{ item.insert }}</pre>
                </button>
                <div class="flex shrink-0 items-center gap-1 pt-0.5">
                  <button
                    v-if="insertable"
                    type="button"
                    class="rounded-md border border-indigo-200 bg-white px-1.5 py-0.5 text-[10px] font-medium text-indigo-700 hover:bg-indigo-600 hover:text-white"
                    @click="handleSelect(item)"
                  >
                    插入
                  </button>
                  <button
                    type="button"
                    class="rounded-md border border-slate-200 bg-white px-1.5 py-0.5 text-[10px] text-slate-600 hover:border-slate-300 hover:text-slate-900"
                    @click="handleCopyOnly(item)"
                  >
                    复制
                  </button>
                </div>
              </div>
            </div>
          </div>
          <p v-if="!filteredGroups.length" class="py-6 text-center text-xs text-slate-400">
            没有匹配的变量或表达式
          </p>
        </div>
      </div>
    </Teleport>
  </span>
</template>
