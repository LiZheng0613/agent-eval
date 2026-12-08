<script setup lang="ts">
import { reactive } from 'vue'
import type { CaseCategory } from '../../types'

const props = defineProps<{
  mode: 'create' | 'edit' | 'delete'
  category: CaseCategory | null
  categories: CaseCategory[]
  defaultParentId?: number | null
}>()

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'create', payload: { name: string; parent_id: number | null; color: string | null }): void
  (event: 'update', payload: { name: string; color: string | null }): void
  (event: 'delete', payload: { strategy: 'uncategorize' | 'move_parent' | 'move_target'; target_category_id: number | null }): void
}>()

const form = reactive({
  name: props.category?.name ?? '',
  parentId: props.category?.parent_id ?? props.defaultParentId ?? null,
  color: props.category?.color ?? '',
  strategy: 'uncategorize' as 'uncategorize' | 'move_parent' | 'move_target',
  targetCategoryId: null as number | null,
})

function submit(): void {
  if (props.mode === 'delete') {
    emit('delete', {
      strategy: form.strategy,
      target_category_id: form.strategy === 'move_target' ? form.targetCategoryId : null,
    })
    return
  }
  if (!form.name.trim()) return
  if (props.mode === 'create') {
    emit('create', {
      name: form.name.trim(),
      parent_id: form.parentId,
      color: form.color.trim() || null,
    })
  } else {
    emit('update', { name: form.name.trim(), color: form.color.trim() || null })
  }
}

function options(excludeId?: number): CaseCategory[] {
  return props.categories.filter((category) => category.id !== excludeId)
}
</script>

<template>
  <div class="case-modal-overlay" @click.self="emit('close')">
    <section class="case-modal case-modal--sm">
      <header class="case-modal__head">
        <h3>{{ mode === 'create' ? '新建分类' : mode === 'edit' ? '编辑分类' : '删除分类' }}</h3>
        <button class="case-icon-btn" @click="emit('close')">×</button>
      </header>
      <div class="case-modal__body">
        <template v-if="mode === 'delete'">
          <p class="case-muted">
            分类「{{ category?.name }}」下若仍有子分类或用例，必须选择迁移策略。
          </p>
          <label class="case-form-grid__full">
            迁移策略
            <select v-model="form.strategy">
              <option value="uncategorize">用例归为未分类</option>
              <option value="move_parent">用例迁移到父分类</option>
              <option value="move_target">用例迁移到指定分类</option>
            </select>
          </label>
          <label v-if="form.strategy === 'move_target'" class="case-form-grid__full">
            目标分类
            <select v-model="form.targetCategoryId">
              <option :value="null">请选择</option>
              <option v-for="item in options(category?.id)" :key="item.id" :value="item.id">{{ item.name }}</option>
            </select>
          </label>
        </template>
        <template v-else>
          <div class="case-form-grid">
            <label>分类名称<input v-model="form.name" placeholder="例如：账单 / 退款" /></label>
            <label v-if="mode === 'create'">
              父分类
              <select v-model="form.parentId">
                <option :value="null">根分类</option>
                <option v-for="item in options()" :key="item.id" :value="item.id">{{ item.path }} {{ item.name }}</option>
              </select>
            </label>
            <label>色点<input v-model="form.color" placeholder="#4f46e5" /></label>
          </div>
        </template>
        <div class="case-modal__actions">
          <button class="case-toolbar-btn" @click="emit('close')">取消</button>
          <button class="case-toolbar-btn case-toolbar-btn--primary" @click="submit">
            {{ mode === 'delete' ? '确认删除' : '保存' }}
          </button>
        </div>
      </div>
    </section>
  </div>
</template>