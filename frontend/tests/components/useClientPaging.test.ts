import { beforeEach, describe, expect, it } from 'vitest'
import { nextTick, ref } from 'vue'

import { useClientPaging } from '../../src/composables/useClientPaging'

describe('useClientPaging 前端分页', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  it('按当前页切片，切换每页条数回到第 1 页并持久化', () => {
    const rows = ref(Array.from({ length: 25 }, (_, index) => index + 1))
    const paging = useClientPaging(() => rows.value, {
      storageKey: 'test.pageSize',
      pageSizeOptions: [10, 20],
    })

    expect(paging.total.value).toBe(25)
    expect(paging.pageCount.value).toBe(3)
    expect(paging.items.value).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])

    paging.goPage(3)
    expect(paging.items.value).toEqual([21, 22, 23, 24, 25])

    paging.changePageSize(20)
    expect(paging.page.value).toBe(1)
    expect(paging.items.value).toHaveLength(20)
    expect(localStorage.getItem('bq.pageSize.test.pageSize')).toBe('20')
  })

  it('数据收缩后自动回退到最后一个合法页，避免停在空页', async () => {
    const rows = ref(Array.from({ length: 25 }, (_, index) => index + 1))
    const paging = useClientPaging(() => rows.value, {
      storageKey: 'test.pageSize',
      pageSizeOptions: [10],
    })

    paging.goPage(3)
    expect(paging.items.value).toEqual([21, 22, 23, 24, 25])

    rows.value = rows.value.slice(0, 12)
    await nextTick()
    expect(paging.pageCount.value).toBe(2)
    expect(paging.page.value).toBe(2)
    expect(paging.items.value).toEqual([11, 12])
  })
})
