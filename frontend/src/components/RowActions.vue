<script setup lang="ts">
import { computed } from 'vue'
import ActionMenu from './ActionMenu.vue'
import type { ActionMenuItem } from './ActionMenu.vue'

export interface RowActionItem extends ActionMenuItem {
  tone?: 'default' | 'primary' | 'danger'
}

const props = withDefaults(
  defineProps<{
    items: RowActionItem[]
    maxSlots?: number
    /**
     * 固定行内展示的动作 key（按 items 原顺序）。设置后 `maxSlots` 不再生效，
     * 未列出的动作全部收进「更多」，用于「只保留主按钮 + 更多」的列表行。
     */
    inlineKeys?: string[]
    moreLabel?: string
    size?: 'xs' | 'sm'
    align?: 'left' | 'right'
    emptyText?: string
  }>(),
  {
    maxSlots: 3,
    moreLabel: '更多',
    size: 'xs',
    align: 'right',
    emptyText: '',
  },
)

const inlineKeySet = computed(() => (props.inlineKeys ? new Set(props.inlineKeys) : null))

const inlineItems = computed(() => {
  const keys = inlineKeySet.value
  if (keys) return props.items.filter((item) => keys.has(item.key))
  if (props.items.length <= props.maxSlots) return props.items
  return props.items.slice(0, Math.max(0, props.maxSlots - 1))
})

const overflowItems = computed<ActionMenuItem[]>(() => {
  const keys = inlineKeySet.value
  let rest: RowActionItem[]
  if (keys) {
    rest = props.items.filter((item) => !keys.has(item.key))
  } else if (props.items.length <= props.maxSlots) {
    rest = []
  } else {
    rest = props.items.slice(Math.max(0, props.maxSlots - 1))
  }
  // 首项若带分组分割线，升级为菜单首项时去掉顶部多余横线
  return rest.map((item, index) =>
    index === 0 && item.dividerBefore ? { ...item, dividerBefore: false } : item,
  )
})

function buttonClass(item: RowActionItem): string {
  const tone = item.tone ?? (item.danger ? 'danger' : 'default')
  const base = tone === 'primary' ? 'btn-soft' : tone === 'danger' ? 'btn-danger' : 'btn-ghost'
  const sizeCls = props.size === 'xs' ? 'btn-xs' : ''
  return `${base} ${sizeCls} shrink-0 whitespace-nowrap`.trim()
}
</script>

<template>
  <div
    v-if="items.length"
    class="inline-flex items-center gap-1 whitespace-nowrap"
    :class="align === 'left' ? 'justify-start' : 'justify-end'"
    @click.stop
  >
    <button
      v-for="item in inlineItems"
      :key="item.key"
      type="button"
      :class="buttonClass(item)"
      :disabled="item.disabled"
      :title="item.title"
      @click.stop="item.onSelect()"
    >
      {{ item.label }}
    </button>
    <ActionMenu
      v-if="overflowItems.length"
      :items="overflowItems"
      :label="moreLabel"
      :size="size"
      :align="align"
    />
  </div>
  <span v-else-if="emptyText" class="text-[10px] text-slate-300">{{ emptyText }}</span>
</template>
