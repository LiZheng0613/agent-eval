<script setup lang="ts">
import { ref } from 'vue'
import type { CaseSavedView } from '../../types'

defineProps<{
  views: CaseSavedView[]
  activeViewId: number | null
  defaultViewId: number | null
  dirty: boolean
}>()

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'apply', view: CaseSavedView): void
  (event: 'save', payload: { name: string; scope: 'PERSONAL' | 'TEAM'; description?: string | null }): void
  (event: 'copy', id: number): void
  (event: 'delete', id: number): void
  (event: 'set-default', id: number | null): void
  (event: 'export', id: number): void
  (event: 'import', payload: Record<string, unknown>, scope: 'PERSONAL' | 'TEAM'): void
}>()

const name = ref('')
const scope = ref<'PERSONAL' | 'TEAM'>('PERSONAL')
const description = ref('')
const importText = ref('')

function submit(): void {
  if (!name.value.trim()) return
  emit('save', { name: name.value.trim(), scope: scope.value, description: description.value.trim() || null })
}

function doImport(): void {
  try {
    const parsed = JSON.parse(importText.value) as Record<string, unknown>
    emit('import', parsed, scope.value)
    importText.value = ''
  } catch {
    // 非法 JSON 由外层统一提示，这里保持输入便于修正
  }
}
</script>

<template>
  <div class="case-modal-overlay" @click.self="emit('close')">
    <section class="case-modal">
      <header class="case-modal__head">
        <h3>保存视图</h3>
        <button class="case-icon-btn" @click="emit('close')">×</button>
      </header>
      <div class="case-modal__body">
        <div class="case-form-grid">
          <label>视图名称<input v-model="name" placeholder="例如：本周关注失败用例" /></label>
          <label>
            共享范围
            <select v-model="scope">
              <option value="PERSONAL">个人</option>
              <option value="TEAM">团队</option>
            </select>
          </label>
          <label class="case-form-grid__full">说明<input v-model="description" placeholder="可选" /></label>
        </div>
        <button class="case-toolbar-btn case-toolbar-btn--primary" @click="submit">
          {{ activeViewId ? '更新当前视图' : '保存为视图' }}
        </button>
        <span v-if="dirty" class="case-badge-soft">当前配置有未保存修改</span>

        <div class="case-drawer__section-title">已保存视图</div>
        <div v-for="view in views" :key="view.id" class="case-saved-view-row">
          <button class="case-saved-view-row__name" @click="emit('apply', view)">
            {{ view.name }}
            <span class="case-badge-soft">{{ view.scope === 'TEAM' ? '团队' : '个人' }}</span>
            <span v-if="view.id === defaultViewId" class="case-badge-soft">默认</span>
          </button>
          <button class="case-icon-btn" title="设为默认" @click="emit('set-default', view.id)">★</button>
          <button class="case-icon-btn" title="复制" @click="emit('copy', view.id)">⧉</button>
          <button class="case-icon-btn" title="导出 JSON" @click="emit('export', view.id)">⇩</button>
          <button class="case-icon-btn" title="删除" @click="emit('delete', view.id)">🗑</button>
        </div>
        <button class="case-toolbar-btn" @click="emit('set-default', null)">清除个人默认视图</button>

        <div class="case-drawer__section-title">导入视图 JSON</div>
        <textarea v-model="importText" rows="4" placeholder='{"schema":"agent-eval.case-view/v1", ...}' />
        <button class="case-toolbar-btn" @click="doImport">导入</button>
      </div>
    </section>
  </div>
</template>