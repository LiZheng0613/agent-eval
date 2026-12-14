import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'

import FailureTrendChart from '../../src/views/components/FailureTrendChart.vue'

const POINTS = [
  {
    label: '18:00',
    bucket: '2026-12-12T18:00:00',
    failures: 2,
    executions: 2,
    failure_rate: 100,
    by_issue: { SYSTEM: 2 },
  },
  {
    label: '20:00',
    bucket: '2026-12-12T20:00:00',
    failures: 1,
    executions: 2,
    failure_rate: 50,
    by_issue: { UNKNOWN: 1 },
  },
  {
    label: '22:00',
    bucket: '2026-12-12T22:00:00',
    failures: 0,
    executions: 2,
    failure_rate: 0,
    by_issue: {},
  },
]

function mountChart() {
  return mount(FailureTrendChart, {
    props: { points: POINTS, visibleIssues: ['SYSTEM', 'UNKNOWN'], metric: 'count' as const },
  })
}

describe('FailureTrendChart 横轴标签', () => {
  it('首个横轴标签左对齐、末个右对齐，避免首个标签向左覆盖纵轴刻度', () => {
    const wrapper = mountChart()
    const xLabels = wrapper
      .findAll('text')
      .filter((node) => node.attributes('y') === '181')
    expect(xLabels).toHaveLength(POINTS.length)
    expect(xLabels[0].attributes('text-anchor')).toBe('start')
    expect(xLabels[1].attributes('text-anchor')).toBe('middle')
    expect(xLabels[xLabels.length - 1].attributes('text-anchor')).toBe('end')
  })

  it('失败率高于 25% 时按数据动态缩放，纵轴覆盖 100% 且折线不冲出绘图区', () => {
    const wrapper = mount(FailureTrendChart, {
      props: {
        points: [
          { ...POINTS[0], label: '18:00', failure_rate: 100, failures: 2, executions: 2 },
        ],
        visibleIssues: ['SYSTEM'],
        metric: 'rate' as const,
      },
    })
    const texts = wrapper.findAll('text').map((node) => node.text())
    expect(texts).toContain('100%')
    const polyline = wrapper.find('polyline')
    expect(polyline.exists()).toBe(true)
    for (const point of polyline.attributes('points')!.trim().split(' ')) {
      const y = Number(point.split(',')[1])
      expect(y).toBeGreaterThanOrEqual(12)
      expect(y).toBeLessThanOrEqual(164)
    }
  })
})
