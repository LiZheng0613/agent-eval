import type { BatchTask, TaskScheduleType } from '../types'

/** 表单里的执行方式（与后端 TaskScheduleType 对应）。 */
export interface ScheduleFormValue {
  type: TaskScheduleType
  /** datetime-local 的值：YYYY-MM-DDTHH:mm */
  scheduledAt: string
  /** HH:mm */
  time: string
  /** 1=周一 … 7=周日 */
  weekdays: number[]
  /** 连续执行轮数（含第一轮），1 表示只执行一次 */
  repeatRounds: number
}

export const SCHEDULE_MODE_OPTIONS: Array<{
  value: TaskScheduleType
  label: string
  hint: string
}> = [
  { value: 'IMMEDIATE', label: '立即执行', hint: '创建后马上开跑' },
  { value: 'SCHEDULED', label: '指定时间', hint: '到点执行一次' },
  { value: 'DAILY', label: '每天定时', hint: '每天同一时刻' },
  { value: 'WEEKLY', label: '每周定时', hint: '每周固定几天' },
]

export const WEEKDAY_OPTIONS: Array<{ value: number; label: string }> = [
  { value: 1, label: '周一' },
  { value: 2, label: '周二' },
  { value: 3, label: '周三' },
  { value: 4, label: '周四' },
  { value: 5, label: '周五' },
  { value: 6, label: '周六' },
  { value: 7, label: '周日' },
]

const ROUND_SUFFIX_RE = / · 第 \d+\/\d+ 轮$/

/** 去掉任务名里的「第 k/N 轮」后缀，轮次标识交给独立徽标展示。 */
export function stripRoundSuffix(name: string): string {
  return name.replace(ROUND_SUFFIX_RE, '')
}

/** 轮次任务标识；计划行本身不是某一轮，返回 null。 */
export function roundLabel(task: BatchTask | null | undefined): string | null {
  if (!task) return null
  const total = Math.max(1, task.repeat_rounds ?? 1)
  if (total <= 1) return null
  const isRound =
    task.schedule_source_id != null || task.schedule_type === 'IMMEDIATE'
  if (!isRound) return null
  return `第 ${Math.max(1, task.round_index ?? 1)}/${total} 轮`
}

function pad(value: number): string {
  return String(value).padStart(2, '0')
}

export function toDatetimeLocal(date: Date): string {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function defaultSchedule(): ScheduleFormValue {
  const next = new Date(Date.now() + 60 * 60 * 1000)
  next.setSeconds(0, 0)
  return {
    type: 'IMMEDIATE',
    scheduledAt: toDatetimeLocal(next),
    time: '09:00',
    weekdays: [1, 2, 3, 4, 5],
    repeatRounds: 1,
  }
}

export function normalizeSchedule(value: ScheduleFormValue): ScheduleFormValue {
  return {
    type: value.type,
    scheduledAt: value.scheduledAt || defaultSchedule().scheduledAt,
    time: value.time || '09:00',
    weekdays: [...new Set(value.weekdays)].sort((a, b) => a - b),
    repeatRounds: Math.max(1, Math.min(20, Math.round(Number(value.repeatRounds) || 1))),
  }
}

export function weekdayLabels(days: number[] | null | undefined): string {
  const list = (days ?? []).map(
    (day) => WEEKDAY_OPTIONS.find((item) => item.value === day)?.label ?? `周${day}`,
  )
  return list.join('、')
}

export function scheduleSummary(value: ScheduleFormValue): string {
  const rounds = Math.max(1, value.repeatRounds || 1)
  const suffix = rounds > 1 ? ` · 连续 ${rounds} 轮` : ''
  switch (value.type) {
    case 'SCHEDULED':
      return value.scheduledAt
        ? `${value.scheduledAt.replace('T', ' ')} 执行一次${suffix}`
        : '请选择执行时间'
    case 'DAILY':
      return `每天 ${value.time || '--:--'} 执行${suffix}`
    case 'WEEKLY':
      return `${weekdayLabels(value.weekdays) || '未选择星期'} ${value.time || '--:--'} 执行${suffix}`
    default:
      return `创建后立即开始执行${suffix}`
  }
}

export function scheduleValidationError(value: ScheduleFormValue): string | null {
  if (value.type === 'SCHEDULED') {
    if (!value.scheduledAt) return '请选择指定执行时间'
    const moment = new Date(value.scheduledAt)
    if (Number.isNaN(moment.getTime())) return '执行时间格式不正确'
    if (moment.getTime() <= Date.now()) return '指定执行时间必须晚于当前时间'
  }
  if (value.type === 'DAILY' || value.type === 'WEEKLY') {
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(value.time)) return '执行时刻格式需为 HH:MM'
  }
  if (value.type === 'WEEKLY' && value.weekdays.length === 0) {
    return '每周定时至少选择一个星期'
  }
  return null
}

export function schedulePayload(value: ScheduleFormValue): {
  schedule_type: TaskScheduleType
  scheduled_at: string | null
  schedule_time: string | null
  schedule_weekdays: number[]
  schedule_timezone: string | null
} {
  const browserTz = browserTimeZone()
  if (value.type === 'SCHEDULED') {
    return {
      schedule_type: value.type,
      // P2-18：datetime-local 是浏览器本地墙钟，转成 ISO-8601 带偏移再提交，
      // 后端按偏移归一化，避免跨时区浏览器触发偏移
      scheduled_at: toIsoWithOffset(value.scheduledAt),
      schedule_time: null,
      schedule_weekdays: [],
      schedule_timezone: null,
    }
  }
  if (value.type === 'DAILY' || value.type === 'WEEKLY') {
    return {
      schedule_type: value.type,
      scheduled_at: null,
      schedule_time: value.time,
      schedule_weekdays: value.type === 'WEEKLY' ? [...value.weekdays].sort((a, b) => a - b) : [],
      // 周期时刻按浏览器所在 IANA 时区解释
      schedule_timezone: browserTz,
    }
  }
  return {
    schedule_type: 'IMMEDIATE',
    scheduled_at: null,
    schedule_time: null,
    schedule_weekdays: [],
    schedule_timezone: null,
  }
}

/** 浏览器所在 IANA 时区（如 Asia/Shanghai）；不可用时返回 null。 */
export function browserTimeZone(): string | null {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null
  } catch {
    return null
  }
}

/** datetime-local（YYYY-MM-DDTHH:mm，浏览器本地墙钟）→ ISO-8601 带偏移。 */
export function toIsoWithOffset(localValue: string): string | null {
  if (!localValue) return null
  const moment = new Date(localValue)
  if (Number.isNaN(moment.getTime())) return null
  const pad = (n: number) => String(n).padStart(2, '0')
  const offsetMinutes = -moment.getTimezoneOffset()
  const sign = offsetMinutes >= 0 ? '+' : '-'
  const abs = Math.abs(offsetMinutes)
  const offset = `${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`
  return `${moment.getFullYear()}-${pad(moment.getMonth() + 1)}-${pad(moment.getDate())}T${pad(moment.getHours())}:${pad(moment.getMinutes())}:00${offset}`
}

/** 任务行上展示的执行方式描述。 */
export function taskScheduleLabel(task: BatchTask): string {
  const tz = task.schedule_timezone && task.schedule_timezone !== browserTimeZone() ? ` (${task.schedule_timezone})` : ''
  switch (task.schedule_type) {
    case 'SCHEDULED':
      return task.scheduled_at
        ? `指定时间 ${task.scheduled_at.slice(0, 16).replace('T', ' ')}`
        : '指定时间'
    case 'DAILY':
      return `每天 ${task.schedule_time ?? '--:--'}${tz}`
    case 'WEEKLY':
      return `每${weekdayLabels(task.schedule_weekdays)} ${task.schedule_time ?? '--:--'}${tz}`
    default:
      return '立即执行'
  }
}

export function isPlanTask(task: BatchTask | null | undefined): boolean {
  if (!task) return false
  if (task.task_role) return task.task_role === 'PLAN'
  return task.schedule_type !== 'IMMEDIATE'
}

/** 历史迁移前原地执行过的一次性单轮定时任务（新版本统一以 task_role=PLAN 克隆子批次）。 */
export function isExecutedOneShotSchedule(task: BatchTask | null | undefined): boolean {
  if (!task || task.schedule_type !== 'SCHEDULED') return false
  if (task.task_role === 'PLAN') return false
  if ((task.repeat_rounds ?? 1) > 1) return false
  return (
    Boolean(task.started_at) ||
    ['RUNNING', 'COMPLETED', 'FAILED'].includes(task.status)
  )
}

/** 是否仍处于「计划等待/已停计划卡片」视图（已执行过的一次性定时任务不再回退到等待卡片）。 */
export function isPlanWaitingState(task: BatchTask | null | undefined): boolean {
  if (!task || !isPlanTask(task)) return false
  if (isExecutedOneShotSchedule(task)) return false
  return ['SCHEDULED', 'ABORTED'].includes(task.status)
}

/** 立即执行的连续多轮同样是一条计划（轮次链）。 */
export function isContinuousPlanTask(task: BatchTask | null | undefined): boolean {
  return Boolean(
    task &&
      task.schedule_source_id == null &&
      task.schedule_type === 'IMMEDIATE' &&
      (task.repeat_rounds ?? 1) > 1,
  )
}

/** 计划根任务：定时/周期计划，或立即执行的连续多轮任务。 */
export function isPlanRootTask(task: BatchTask | null | undefined): boolean {
  return Boolean(
    task &&
      task.schedule_source_id == null &&
      (isPlanTask(task) || (task.repeat_rounds ?? 1) > 1),
  )
}

/** 计划是否已被手动停止。 */
export function isPlanStopped(task: BatchTask | null | undefined): boolean {
  if (!task) return false
  if (task.schedule_type === 'DAILY' || task.schedule_type === 'WEEKLY') {
    return task.status === 'ABORTED'
  }
  if (!isPlanRootTask(task)) return false
  return !task.schedule_active && task.control_state === 'ABORTED'
}

/** 计划是否仍有可停止的内容：等待触发、执行中，或轮次链继续。 */
export function canStopPlanTask(task: BatchTask | null | undefined): boolean {
  if (!task || !isPlanRootTask(task)) return false
  if (task.available_actions) return task.available_actions.includes('stop_plan')
  if (task.schedule_type === 'DAILY' || task.schedule_type === 'WEEKLY') {
    return Boolean(task.schedule_active && task.status === 'SCHEDULED')
  }
  if (task.status === 'SCHEDULED') return Boolean(task.schedule_active)
  if (task.status === 'PENDING' || task.status === 'RUNNING') return true
  return (task.repeat_rounds ?? 1) > 1 && Boolean(task.schedule_active)
}
