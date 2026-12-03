import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  browserTimeZone,
  schedulePayload,
  toIsoWithOffset,
  taskScheduleLabel,
} from '../../src/utils/schedule.ts'

test('datetime-local 提交时转为 ISO-8601 带偏移', () => {
  const iso = toIsoWithOffset('2026-12-05T09:30')
  assert.ok(iso)
  assert.match(iso, /^2026-12-05T09:30:00[+-]\d{2}:\d{2}$/)
  assert.equal(toIsoWithOffset(''), null)
  assert.equal(toIsoWithOffset('not-a-date'), null)
})

test('周期计划附带浏览器 IANA 时区；一次性与立即执行不带', () => {
  const base = { scheduledAt: '', time: '09:00', weekdays: [1, 3], repeatRounds: 1 }
  const daily = schedulePayload({ ...base, type: 'DAILY' })
  assert.equal(daily.schedule_time, '09:00')
  assert.equal(daily.schedule_timezone, browserTimeZone())
  const weekly = schedulePayload({ ...base, type: 'WEEKLY' })
  assert.deepEqual(weekly.schedule_weekdays, [1, 3])
  assert.equal(weekly.schedule_timezone, browserTimeZone())
  const scheduled = schedulePayload({ ...base, type: 'SCHEDULED', scheduledAt: '2026-12-05T09:30' })
  assert.equal(scheduled.schedule_timezone, null)
  assert.match(String(scheduled.scheduled_at), /^2026-12-05T09:30:00[+-]\d{2}:\d{2}$/)
  const immediate = schedulePayload({ ...base, type: 'IMMEDIATE' })
  assert.equal(immediate.schedule_timezone, null)
})

test('任务行展示：时区与浏览器不同时追加时区标注', () => {
  const task = {
    schedule_type: 'DAILY',
    schedule_time: '09:00',
    schedule_timezone: 'Asia/Shanghai',
    schedule_weekdays: null,
    scheduled_at: null,
  }
  const label = taskScheduleLabel(task as any)
  assert.ok(label.startsWith('每天 09:00'))
  if (browserTimeZone() !== 'Asia/Shanghai') assert.equal(label, '每天 09:00 (Asia/Shanghai)')
  const local = taskScheduleLabel({ ...task, schedule_timezone: browserTimeZone() } as any)
  assert.equal(local, '每天 09:00')
})
