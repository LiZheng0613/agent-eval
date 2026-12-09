import { computed, ref, watch } from 'vue'
import { readPageSize, savePageSize } from '../utils/pagination'

export interface ClientPagingOptions {
  /** 每页条数记忆的存储键（写入 localStorage 的 `bq.pageSize.<key>`）。 */
  storageKey: string
  defaultSize?: number
  pageSizeOptions?: number[]
}

/**
 * 纯前端分页：接口一次性返回完整数组时，用它在本地切片并复用统一的分页条。
 *
 * `source` 必须是返回响应式数组的函数（例如 `() => memberList.value.direct_members`），
 * 这样数组刷新后 total / 当前页越界回退都能自动跟随。
 */
export function useClientPaging<T>(source: () => T[], options: ClientPagingOptions) {
  const pageSizeOptions = options.pageSizeOptions ?? [10, 20, 50]
  const fallbackSize = options.defaultSize ?? pageSizeOptions[0] ?? 10
  const pageSize = ref(readPageSize(options.storageKey, fallbackSize, pageSizeOptions))
  const page = ref(1)

  const total = computed(() => source().length)
  const pageCount = computed(() =>
    Math.max(1, Math.ceil(total.value / Math.max(1, pageSize.value))),
  )
  const items = computed(() => {
    const start = (page.value - 1) * pageSize.value
    return source().slice(start, start + pageSize.value)
  })

  // 数据收缩（删除 / 重新搜索）后自动回退到最后一个合法页，避免停在空页。
  watch([total, pageSize], () => {
    if (page.value > pageCount.value) page.value = pageCount.value
  })

  function goPage(next: number): void {
    const clamped = Math.min(pageCount.value, Math.max(1, next))
    if (clamped !== page.value) page.value = clamped
  }

  function changePageSize(size: number): void {
    if (size === pageSize.value) return
    pageSize.value = size
    savePageSize(options.storageKey, size)
    page.value = 1
  }

  function reset(): void {
    page.value = 1
  }

  return {
    items,
    total,
    page,
    pageSize,
    pageCount,
    pageSizeOptions,
    goPage,
    changePageSize,
    reset,
  }
}
