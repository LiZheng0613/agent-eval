<script setup lang="ts">
import { computed, ref } from 'vue'
import type { CaseCategory, CaseSavedView } from '../../types'

const props = defineProps<{
  categories: CaseCategory[]
  views: CaseSavedView[]
  activeCategoryId: number | null
  uncategorized: boolean
  activeViewId: number | null
  defaultViewId: number | null
  canUpdate: boolean
  visible: boolean
  width: number
}>()

const emit = defineEmits<{
  (event: 'select-category', categoryId: number | null, uncategorized?: boolean): void
  (event: 'create-category', parentId: number | null): void
  (event: 'edit-category', category: CaseCategory): void
  (event: 'delete-category', category: CaseCategory): void
  (event: 'move-category', categoryId: number, targetParentId: number | null): void
  (event: 'select-view', view: CaseSavedView): void
  (event: 'save-view'): void
  (event: 'set-default-view', viewId: number | null): void
}>()

const collapsed = ref<Record<number, boolean>>({})
const draggingId = ref<number | null>(null)

const flatCategories = computed(() => {
  const byParent = new Map<number | null, CaseCategory[]>()
  for (const category of props.categories) {
    const key = category.parent_id ?? null
    const bucket = byParent.get(key) ?? []
    bucket.push(category)
    byParent.set(key, bucket)
  }
  const rows: Array<CaseCategory & { level: number }> = []
  const walk = (parentId: number | null, level: number): void => {
    for (const category of byParent.get(parentId) ?? []) {
      rows.push({ ...category, level })
      if (!collapsed.value[category.id]) walk(category.id, level + 1)
    }
  }
  walk(null, 0)
  return rows
})

function toggleCollapse(category: CaseCategory): void {
  collapsed.value = { ...collapsed.value, [category.id]: !collapsed.value[category.id] }
}

function onDragStart(category: CaseCategory, event: DragEvent): void {
  draggingId.value = category.id
  event.dataTransfer?.setData('text/plain', String(category.id))
  if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move'
}

function onDrop(target: CaseCategory | null, event: DragEvent): void {
  event.preventDefault()
  const raw = event.dataTransfer?.getData('text/plain') || String(draggingId.value ?? '')
  const sourceId = Number(raw)
  if (!sourceId || sourceId === target?.id) return
  emit('move-category', sourceId, target?.id ?? null)
  draggingId.value = null
}

const personalViews = computed(() => props.views.filter((view) => view.scope === 'PERSONAL'))
const teamViews = computed(() => props.views.filter((view) => view.scope === 'TEAM'))
</script>

<template>
  <aside
    v-if="visible"
    class="case-workbench-sidebar"
    :style="{ width: `${width}px`, minWidth: `${width}px` }"
    @dragover.prevent
    @drop="onDrop(null, $event)"
  >
    <div class="case-workbench-sidebar__section">
      <div class="case-workbench-sidebar__title">
        <span>智能视图</span>
        <button v-if="canUpdate" class="case-icon-btn" title="新建分类" @click="emit('create-category', null)">
          ＋
        </button>
      </div>
      <button
        class="case-tree-row"
        :class="{ 'is-active': activeCategoryId === null && !uncategorized }"
        @click="emit('select-category', null, false)"
      >
        <span class="case-tree-row__dot" style="background:#94a3b8" />
        <span>全部用例</span>
      </button>
      <button
        class="case-tree-row"
        :class="{ 'is-active': uncategorized }"
        @click="emit('select-category', null, true)"
      >
        <span class="case-tree-row__dot" style="background:#f59e0b" />
        <span>未分类</span>
      </button>
    </div>

    <div class="case-workbench-sidebar__section">
      <div class="case-workbench-sidebar__title">
        <span>业务分类</span>
        <button v-if="canUpdate" class="case-icon-btn" title="新建根分类" @click="emit('create-category', null)">＋</button>
      </div>
      <div class="case-tree">
        <div
          v-for="category in flatCategories"
          :key="category.id"
          class="case-tree-row"
          :class="{ 'is-active': activeCategoryId === category.id && !uncategorized }"
          :style="{ paddingLeft: `${8 + category.level * 14}px` }"
          draggable="true"
          @dragstart="onDragStart(category, $event)"
          @drop.stop="onDrop(category, $event)"
          @click="emit('select-category', category.id, false)"
        >
          <button class="case-tree-caret" @click.stop="toggleCollapse(category)">
            {{ collapsed[category.id] ? '▸' : '▾' }}
          </button>
          <span class="case-tree-row__dot" :style="{ background: category.color || '#c7d2fe' }" />
          <span class="case-tree-row__name">{{ category.name }}</span>
          <span class="case-tree-row__count">{{ category.case_count }}</span>
          <span class="case-tree-row__actions" @click.stop>
            <button v-if="canUpdate" class="case-icon-btn" title="新建子分类" @click="emit('create-category', category.id)">＋</button>
            <button v-if="canUpdate" class="case-icon-btn" title="编辑分类" @click="emit('edit-category', category)">⋯</button>
            <button v-if="canUpdate" class="case-icon-btn" title="删除分类" @click="emit('delete-category', category)">🗑</button>
          </span>
        </div>
        <div v-if="!flatCategories.length" class="case-workbench-empty-hint">暂无分类，先新建业务分类</div>
      </div>
    </div>

    <div class="case-workbench-sidebar__section">
      <div class="case-workbench-sidebar__title">
        <span>保存视图</span>
        <button class="case-icon-btn" title="保存当前视图" @click="emit('save-view')">＋</button>
      </div>
      <div v-if="personalViews.length" class="case-view-group-label">个人</div>
      <button
        v-for="view in personalViews"
        :key="view.id"
        class="case-view-row"
        :class="{ 'is-active': view.id === activeViewId }"
        @click="emit('select-view', view)"
      >
        <span class="case-view-row__name">{{ view.name }}</span>
        <span v-if="view.id === defaultViewId" class="case-badge-soft">默认</span>
      </button>
      <div v-if="teamViews.length" class="case-view-group-label">团队</div>
      <button
        v-for="view in teamViews"
        :key="view.id"
        class="case-view-row"
        :class="{ 'is-active': view.id === activeViewId }"
        @click="emit('select-view', view)"
      >
        <span class="case-view-row__name">{{ view.name }}</span>
        <span v-if="view.id === defaultViewId" class="case-badge-soft">默认</span>
      </button>
      <div v-if="!views.length" class="case-workbench-empty-hint">可保存筛选 / 列配置 / 布局为视图</div>
    </div>
  </aside>
</template>