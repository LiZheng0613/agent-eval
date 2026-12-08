/**
 * 统一审批中心展示口径：
 * 审批单状态、类型、分类与目标作用域的中文文案和视觉 tone 只在这里维护，
 * 列表、详情抽屉和页面概览共用，避免多处映射逐渐漂移。
 */
import type { ApprovalCategory, ApprovalStatus } from '../types'

export interface ApprovalStatusMeta {
  label: string
  /** 胶囊整体：描边 + 浅底 + 文字色，与项目 StatusPill 同一套视觉语言。 */
  tone: string
  /** 状态点颜色。 */
  dot: string
}

const STATUS_META: Record<ApprovalStatus, ApprovalStatusMeta> = {
  PENDING: {
    label: '待审批',
    tone: 'border-amber-200 bg-amber-50 text-amber-700',
    dot: 'bg-amber-500',
  },
  APPROVED: {
    label: '已通过',
    tone: 'border-emerald-200 bg-emerald-50 text-emerald-700',
    dot: 'bg-emerald-500',
  },
  REJECTED: {
    label: '已拒绝',
    tone: 'border-rose-200 bg-rose-50 text-rose-700',
    dot: 'bg-rose-500',
  },
  CHANGES_REQUESTED: {
    label: '退回修改',
    tone: 'border-orange-200 bg-orange-50 text-orange-700',
    dot: 'bg-orange-500',
  },
  WITHDRAWN: {
    label: '已撤回',
    tone: 'border-slate-200 bg-slate-100 text-slate-600',
    dot: 'bg-slate-400',
  },
  EXPIRED: {
    label: '已过期',
    tone: 'border-slate-200 bg-slate-100 text-slate-600',
    dot: 'bg-slate-400',
  },
  STALE: {
    label: '源已漂移',
    tone: 'border-fuchsia-200 bg-fuchsia-50 text-fuchsia-700',
    dot: 'bg-fuchsia-500',
  },
  FAILED_PRECONDITION: {
    label: '门禁未通过',
    tone: 'border-rose-200 bg-rose-50 text-rose-700',
    dot: 'bg-rose-500',
  },
}

const FALLBACK_STATUS: ApprovalStatusMeta = {
  label: '未知状态',
  tone: 'border-slate-200 bg-slate-100 text-slate-600',
  dot: 'bg-slate-400',
}

export function approvalStatusMeta(status?: string | null): ApprovalStatusMeta {
  if (!status) return FALLBACK_STATUS
  return STATUS_META[status as ApprovalStatus] ?? { ...FALLBACK_STATUS, label: status }
}

/** 审批箱：列表数据范围，不是审批单状态。 */
export const APPROVAL_BOXES = {
  incoming: {
    label: '待我审批',
    title: '待我审批',
    hint: '仅展示我有权处理、且尚未结束的审批单',
    emptyTitle: '暂无待我审批的审批单',
    emptyDescription: '当前没有需要我处理的事项；可切换到「我发起的」或「历史记录」查看其他单据。',
  },
  outgoing: {
    label: '我发起的',
    title: '我发起的',
    hint: '我提交的全部申请，含在途与已结束单据',
    emptyTitle: '还没有发起过审批',
    emptyDescription: '在资产、用例或成员治理页面提交动作后，审批单会出现在这里。',
  },
  history: {
    label: '历史记录',
    title: '历史记录',
    hint: '我发起或已处理、且已经结束的审批单',
    emptyTitle: '暂无历史记录',
    emptyDescription: '已通过、已拒绝、已撤回或已过期的审批单会归档到这里。',
  },
} as const

export type ApprovalBox = keyof typeof APPROVAL_BOXES

const KIND_LABELS: Record<string, string> = {
  ASSET_PUBLISH: '共享资产发布',
  ASSET_PROMOTE_PLATFORM: '平台共享提升',
  ENV_SHARE_IN_PROJECT: '环境转共享',
  CASE_PROMOTION: '用例晋级',
  CASE_TRANSFER: '用例下发',
  // AUDIT-062：统一 Plan A 口径——DOMAIN 展示为「项目」，PROJECT 展示为「团队」，
  // 与 OnboardingView、permissions.py 及 a0be27a 保持一致，避免同一抽屉两种叫法。
  JOIN_PROJECT: '加入团队',
  UPGRADE_PROJECT_ROLE: '团队角色升级',
  JOIN_DOMAIN: '加入项目',
  UPGRADE_DOMAIN_ROLE: '项目角色升级',
  DOMAIN_REGISTRATION: '新建项目',
  USER_REGISTRATION: '用户注册',
}

export function approvalKindLabel(kind?: string | null): string {
  if (!kind) return '—'
  return KIND_LABELS[kind] ?? kind
}

export const APPROVAL_KIND_OPTIONS: Array<{ value: string; label: string }> = Object.entries(
  KIND_LABELS,
).map(([value, label]) => ({ value, label }))

/** 列表状态筛选顺序：在途 → 需要动作 → 终态。 */
export const APPROVAL_STATUS_OPTIONS: Array<{ value: ApprovalStatus; label: string }> = (
  [
    'PENDING',
    'CHANGES_REQUESTED',
    'STALE',
    'APPROVED',
    'REJECTED',
    'WITHDRAWN',
    'EXPIRED',
    'FAILED_PRECONDITION',
  ] as ApprovalStatus[]
).map((value) => ({ value, label: STATUS_META[value].label }))

export const APPROVAL_CATEGORIES: Array<{
  value: ApprovalCategory | 'ALL'
  label: string
  description: string
}> = [
  { value: 'ALL', label: '全部', description: '全部审批类型' },
  { value: 'ASSET', label: '资产', description: '共享资产与环境的发布、提升' },
  { value: 'CASE', label: '用例流转', description: '用例晋级与下发' },
  { value: 'ACCESS', label: '成员与账号', description: '成员入组、角色升级与注册' },
]

export function approvalCategoryLabel(category?: string | null): string {
  if (!category) return '—'
  return APPROVAL_CATEGORIES.find((item) => item.value === category)?.label ?? category
}

export function approvalScopeLabel(scope?: string | null): string {
  if (scope === 'PROJECT') return '团队'
  if (scope === 'DOMAIN') return '项目'
  if (scope === 'PLATFORM') return '平台'
  return scope || '—'
}

const ACTION_LABELS: Record<string, string> = {
  'approval.submitted': '提交审批',
  'approval.resubmitted': '重新提交',
  'approval.approved': '审批通过',
  'approval.execute_failed': '执行失败',
  'approval.rejected': '审批拒绝',
  'approval.changes_requested': '退回修改',
  'approval.withdrawn': '撤回申请',
  'approval.expired': '审批过期',
  'approval.stale': '源资产漂移',
}

export function approvalActionLabel(action?: string | null): string {
  if (!action) return '—'
  return ACTION_LABELS[action] ?? action
}
