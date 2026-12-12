export interface FailureIssueMeta {
  key: string
  label: string
  short: string
  color: string
  soft: string
  badge: string
}

export const FAILURE_ISSUES: FailureIssueMeta[] = [
  { key: 'SYSTEM', label: '系统问题', short: '系统', color: '#e11d48', soft: 'bg-rose-50', badge: 'border border-rose-200 bg-rose-50 text-rose-700' },
  { key: 'ENVIRONMENT', label: '环境问题', short: '环境', color: '#d97706', soft: 'bg-amber-50', badge: 'border border-amber-200 bg-amber-50 text-amber-700' },
  { key: 'DATA', label: '数据问题', short: '数据', color: '#0284c7', soft: 'bg-sky-50', badge: 'border border-sky-200 bg-sky-50 text-sky-700' },
  { key: 'PROMPT', label: 'Prompt 问题', short: 'Prompt', color: '#7c3aed', soft: 'bg-violet-50', badge: 'border border-violet-200 bg-violet-50 text-violet-700' },
  { key: 'CASE', label: '用例问题', short: '用例', color: '#4f46e5', soft: 'bg-indigo-50', badge: 'border border-indigo-200 bg-indigo-50 text-indigo-700' },
  { key: 'UNKNOWN', label: '待定位', short: '待定位', color: '#64748b', soft: 'bg-slate-50', badge: 'border border-slate-200 bg-slate-50 text-slate-600' },
]

export const FAILURE_ISSUE_MAP = Object.fromEntries(
  FAILURE_ISSUES.map((item) => [item.key, item]),
) as Record<string, FailureIssueMeta>

export function failureIssueMeta(key: string | null | undefined): FailureIssueMeta {
  return (key && FAILURE_ISSUE_MAP[key]) || FAILURE_ISSUE_MAP.UNKNOWN
}
