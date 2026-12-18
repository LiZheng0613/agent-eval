<script setup lang="ts">
import type { CaseFacetItem, CaseFacetTagItem, CaseFieldOption } from '../../types'
import { formatFacetValue, normalizeFacetValueToken } from '../../utils/caseWorkbench'

const props = withDefaults(
  defineProps<{
    visible: boolean
    facetField: string
    facetFieldType?: string | null
    facetLabel: string
    items: CaseFacetItem[]
    tags: CaseFacetTagItem[]
    activeFacetValue: string
    activeTag: string
    total: number
    showTags: boolean
    facetOptions?: CaseFieldOption[] | null
    loading?: boolean
  }>(),
  { loading: false, facetOptions: null, facetFieldType: null },
)

/** SR-27：仅 MULTI_SELECT 字段做 JSON 数组 token 归一，避免 TEXT 'foo' 与 '["foo"]' 冲突。 */
function facetValueToken(value: string): string {
  return String(props.facetFieldType || '').toUpperCase() === 'MULTI_SELECT'
    ? normalizeFacetValueToken(value)
    : value
}

/** 左侧归类展示字段 label，而不是底层存储值。 */
function facetValueLabel(value: string): string {
  return formatFacetValue(props.facetField, value, props.facetOptions)
}

const emit = defineEmits<{
  (event: 'select-facet', value: string): void
  (event: 'select-tag', tag: string): void
}>()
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
          :class="{
            'is-active':
              facetValueToken(activeFacetValue) === facetValueToken(item.value),
          }"
          @click="
            emit(
              'select-facet',
              facetValueToken(activeFacetValue) === facetValueToken(item.value)
                ? ''
                : item.value,
            )
          "
        >
          <span class="case-explorer-dot" style="background: #6366f1" />
          <span class="case-explorer-row__name" :title="facetValueLabel(item.value)">
            {{ facetValueLabel(item.value) }}
          </span>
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
