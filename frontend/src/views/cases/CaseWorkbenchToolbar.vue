<script setup lang="ts">
import type { CaseWorkbenchConfig, CaseWorkbenchFilters, Environment } from '../../types'

defineProps<{
  config: CaseWorkbenchConfig
  environments: Environment[]
  dirty: boolean
  sidebarVisible: boolean
  canUpdate: boolean
}>()

const emit = defineEmits<{
  (event: 'update-filters', patch: Partial<CaseWorkbenchFilters>): void
  (event: 'update-config', patch: Partial<CaseWorkbenchConfig>): void
  (event: 'toggle-sidebar'): void
  (event: 'save-view'): void
  (event: 'open-fields'): void
  (event: 'create-case'): void
  (event: 'import'): void
  (event: 'export'): void
  (event: 'open-batch'): void
  (event: 'reset-filters'): void
}>()

function onKeyword(event: Event): void {
  emit('update-filters', { keyword: (event.target as HTMLInputElement).value })
}

function onEnv(event: Event): void {
  const value = (event.target as HTMLSelectElement).value
  emit('update-filters', { execEnvId: value ? Number(value) : null })
}
</script>

<template>
  <div class="case-workbench-toolbar">
    <div class="case-workbench-toolbar__row">
      <button v-if="!sidebarVisible" class="case-toolbar-btn" @click="emit('toggle-sidebar')">☰ 目录</button>
      <input
        class="case-toolbar-input"
        :value="config.filters.keyword"
        placeholder="搜索编号 / 名称 / 描述 / 负责人"
        @input="onKeyword"
      />
      <select class="case-toolbar-select" :value="config.filters.execEnvId ?? ''" title="执行环境口径" @change="onEnv">
        <option value="">全正式环境汇总</option>
        <option v-for="env in environments" :key="env.id" :value="env.id">{{ env.name }}</option>
      </select>
      <select
        class="case-toolbar-select"
        :value="config.filters.execStatus"
        title="执行状态"
        @change="emit('update-filters', { execStatus: ($event.target as HTMLSelectElement).value as CaseWorkbenchFilters['execStatus'] })"
      >
        <option value="">全部执行态</option>
        <option value="PASS">最近通过</option>
        <option value="FAIL">最近失败</option>
        <option value="FLAKY">波动</option>
        <option value="NEVER">从未执行</option>
      </select>
      <select
        class="case-toolbar-select"
        :value="config.sortBy"
        title="排序字段"
        @change="emit('update-config', { sortBy: ($event.target as HTMLSelectElement).value as CaseWorkbenchConfig['sortBy'] })"
      >
        <option value="updated_at">更新时间</option>
        <option value="code">用例编号</option>
        <option value="priority">优先级</option>
        <option value="exec_status">执行状态</option>
        <option value="pass_rate">通过率</option>
        <option value="fail_streak">连续失败</option>
        <option value="last_finished_at">最近执行</option>
      </select>
      <button
        class="case-toolbar-btn"
        :title="config.sortDir === 'desc' ? '降序' : '升序'"
        @click="emit('update-config', { sortDir: config.sortDir === 'desc' ? 'asc' : 'desc' })"
      >
        {{ config.sortDir === 'desc' ? '↓' : '↑' }}
      </button>
      <button class="case-toolbar-btn" title="重置筛选" @click="emit('reset-filters')">重置</button>
    </div>

    <div class="case-workbench-toolbar__row">
      <div class="case-segmented">
        <button
          v-for="layout in (['TABLE', 'CARD', 'SPLIT'] as const)"
          :key="layout"
          class="case-segmented__item"
          :class="{ 'is-active': config.layout === layout }"
          @click="emit('update-config', { layout })"
        >
          {{ layout === 'TABLE' ? '表格' : layout === 'CARD' ? '卡片墙' : '列表+详情' }}
        </button>
      </div>
      <div class="case-segmented">
        <button
          v-for="density in (['COMPACT', 'COMFORTABLE', 'LOOSE'] as const)"
          :key="density"
          class="case-segmented__item"
          :class="{ 'is-active': config.density === density }"
          @click="emit('update-config', { density })"
        >
          {{ density === 'COMPACT' ? '紧凑' : density === 'COMFORTABLE' ? '舒适' : '宽松' }}
        </button>
      </div>
      <select
        class="case-toolbar-select"
        :value="config.groupBy"
        title="分组"
        @change="emit('update-config', { groupBy: ($event.target as HTMLSelectElement).value })"
      >
        <option value="">不分组</option>
        <option value="category_path">按分类</option>
        <option value="case_tier">按层级</option>
        <option value="priority">按优先级</option>
        <option value="status">按状态</option>
        <option value="exec_status">按执行态</option>
      </select>
      <button class="case-toolbar-btn" @click="emit('open-fields')">字段与列</button>
      <button class="case-toolbar-btn" @click="emit('save-view')">
        保存视图<span v-if="dirty" class="case-dirty-dot" title="有未保存修改" />
      </button>
      <span class="case-toolbar-spacer" />
      <button v-if="canUpdate" class="case-toolbar-btn case-toolbar-btn--primary" @click="emit('create-case')">
        新建用例
      </button>
      <button class="case-toolbar-btn" @click="emit('import')">导入</button>
      <button class="case-toolbar-btn" @click="emit('export')">导出</button>
      <button class="case-toolbar-btn" @click="emit('open-batch')">批量执行</button>
    </div>
  </div>
</template>