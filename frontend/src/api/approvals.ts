import { http } from './client'

export type ApprovalCategory = 'ASSET' | 'CASE' | 'ACCESS'
export type ApprovalStatus =
  | 'PENDING'
  | 'APPROVED'
  | 'REJECTED'
  | 'CHANGES_REQUESTED'
  | 'WITHDRAWN'
  | 'EXPIRED'
  | 'STALE'
  | 'FAILED_PRECONDITION'

export interface ApprovalItem {
  id: number
  kind: string
  category: ApprovalCategory
  status: ApprovalStatus
  target_scope: 'PROJECT' | 'DOMAIN' | 'PLATFORM'
  source_domain_id: number | null
  source_project_id: number | null
  target_domain_id: number | null
  target_project_id: number | null
  resource_type: string
  resource_id: number | null
  resource_code: string | null
  result_resource_id: number | null
  source_version: number | null
  title: string
  summary: string | null
  submit_note: string | null
  requested_by_id: number | null
  requested_by_name: string
  reviewer_id: number | null
  reviewer_name: string | null
  review_comment: string | null
  reviewed_at: string | null
  expires_at: string | null
  last_error: string | null
  created_at: string
  updated_at: string
  deep_link: string
  actions: string[]
}

export interface ApprovalTimelineItem {
  action: string
  actor: string
  detail: Record<string, unknown>
  created_at: string
  success: boolean
}

export interface ApprovalDetail extends ApprovalItem {
  detail_json: Record<string, unknown>
  gate_report?: Record<string, unknown> | null
  source_snapshot?: Record<string, unknown>
  evidence_snapshot?: Record<string, unknown> | null
  timeline: ApprovalTimelineItem[]
}

export interface ApprovalListResponse {
  items: ApprovalItem[]
  total: number
  page: number
  page_size: number
}

export interface ApprovalSummary {
  incoming_total: number
  outgoing_pending: number
  by_category: Record<string, number>
  by_kind: Record<string, number>
}

export interface ApprovalPendingMapItem {
  id: number
  kind: string
  status: ApprovalStatus
  title: string
}

export interface ApprovalSubmitBody {
  kind: string
  note?: string | null
  resource_type?: string
  resource_id?: number
  project_id?: number
  domain_id?: number
  domain_ids?: number[]
  requested_role_id?: number
  case_ids?: number[]
  candidate_id?: number
  env_id?: number
  overwrite_existing?: boolean
  changelog?: string
  domain_code?: string
  domain_name?: string
  description?: string
  stages?: string[]
  payload?: Record<string, unknown>
}

export interface ApprovalDecisionBody {
  comment?: string | null
  break_glass?: boolean
  approved_role_id?: number | null
  preserve_golden?: boolean
  overwrite_existing?: boolean
  credential_patch?: Record<string, unknown> | null
  confirm_no_auth?: boolean
}

const base = '/approvals'

export const approvalsApi = {
  list: (query: Record<string, string | number | null | undefined>) =>
    http.get<ApprovalListResponse>(base, query),
  summary: () => http.get<ApprovalSummary>(`${base}/summary`),
  pendingMap: (resourceType: string, resourceIds: number[]) =>
    http.get<{ items: Record<string, ApprovalPendingMapItem> }>(`${base}/pending-map`, {
      resource_type: resourceType,
      resource_ids_csv: resourceIds.join(','),
    }),
  detail: (id: number) => http.get<ApprovalDetail>(`${base}/${id}`),
  evidenceTrace: (id: number) =>
    http.get<Record<string, unknown>>(`${base}/${id}/evidence-trace`),
  submit: (body: ApprovalSubmitBody) =>
    http.post<{ created: ApprovalItem[]; count: number }>(base, body),
  approve: (id: number, body: ApprovalDecisionBody) =>
    http.post<ApprovalDetail>(`${base}/${id}/approve`, body),
  reject: (id: number, comment: string) =>
    http.post<ApprovalDetail>(`${base}/${id}/reject`, { comment }),
  requestChanges: (id: number, comment: string) =>
    http.post<ApprovalDetail>(`${base}/${id}/request-changes`, { comment }),
  withdraw: (id: number, comment?: string | null) =>
    http.post<ApprovalDetail>(`${base}/${id}/withdraw`, { comment }),
  resubmit: (id: number, comment?: string | null) =>
    http.post<ApprovalDetail>(`${base}/${id}/resubmit`, { comment }),
}
