<script setup lang="ts">
import type { CaseFacetItem, CaseFacetTagItem } from '../../types'

withDefaults(
  defineProps<{
    visible: boolean
    facetField: string
    facetLabel: string
    items: CaseFacetItem[]
    tags: CaseFacetTagItem[]
    activeFacetValue: string
    activeTag: string
    total: number
    showTags: boolean
    loading?: boolean
  }>(),
  { loading: false },
)

const emit = defineEmits<{
  (event: 'select-facet', value: string): void
  (event: 'select-tag', tag: string): void
}>()

function formatValue(value: string): string {
  const labels: Record<string, string> = {
    PASS: '最近通过',
    FAIL: '最近失败',
    FLAKY: '波动',
    NEVER: '从未执行',
    QA_GOLDEN: '黄金集',
    QA_BASELINE: '基准集',
    DEV_WORKING: '开发稿',
    ACTIVE: '启用',
    DRAFT: '草稿',
    DISABLED: '停用',
    LOW: '低风险',
    HIGH: '高风险',
    SINGLE: '单轮',
    STATIC_MULTI: '静态多轮',
    DYNAMIC_MULTI: '动态多轮',
  }
  return labels[value] ?? value
}
</script>

<template>
  <aside v-if="visible" class="case-explorer">
    <div class="case-explorer__scroll">
      <div class="case-explorer__section">
        <div class="case-explorer__head">
          <span>{{ facetLabel }}</span>
          <span class="case-explorer__count">{{ total }}</span>
        </div>
        <button
          type="button"
          class="case-explorer-row"
          :class="{ 'is-active': !activeFacetValue }"
          @click="emit('select-facet', '')"
        >
          <span class="case-explorer-dot" style="background: #94a3b8" />
          <span class="case-explorer-row__name">全部用例</span>
          <span class="case-explorer-row__count">{{ total }}</span>
        </button>
        <button
          v-for="item in items"
          :key="item.value"
          type="button"
          class="case-explorer-row"
          :class="{ 'is-active': activeFacetValue === item.value }"
          @click="emit('select-facet', item.value)"
        >
          <span class="case-explorer-dot" style="background: #6366f1" />
          <span class="case-explorer-row__name" :title="item.value">{{ formatValue(item.value) }}</span>
          <span class="case-explorer-row__count">{{ item.count }}</span>
        </button>
        <div v-if="loading && !items.length" class="case-explorer-hint">聚合统计中…</div>
        <div v-else-if="!items.length" class="case-explorer-hint">当前维度暂无可聚合数据</div>
      </div>

      <div v-if="showTags" class="case-explorer__section">
        <div class="case-explorer__head">
          <span>标签筛选 (Tags)</span>
        </div>
        <div v-if="tags.length" class="case-tag-cloud">
          <button
            v-for="item in tags"
            :key="item.tag"
            type="button"
            class="case-tag-chip"
            :class="{ 'is-active': activeTag === item.tag }"
            @click="emit('select-tag', activeTag === item.tag ? '' : item.tag)"
          >
            #{{ item.tag }} <span>{{ item.count }}</span>
          </button>
        </div>
        <div v-else class="case-explorer-hint">暂无标签</div>
      </div>
    </div>
  </aside>
</template>
