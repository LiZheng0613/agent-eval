import { http, platformHttp } from './client'
import type {
  ApprovalCategory,
  ApprovalDetail,
  ApprovalItem,
  ApprovalListResponse,
  ApprovalPendingMapItem,
  ApprovalStatus,
  ApprovalSummary,
  PromotionEvidenceTrace,
} from '../types'

export type {
  ApprovalCategory,
  ApprovalDetail,
  ApprovalItem,
  ApprovalListResponse,
  ApprovalPendingMapItem,
  ApprovalStatus,
  ApprovalSummary,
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
  attached_trace_uid?: string | null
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
  // R2-D16：全局审批读接口不携带无关 X-Project-Id；写/提交接口仍按需携带项目头。
  list: (
    query: Record<string, string | number | null | undefined>,
    signal?: AbortSignal,
  ) => platformHttp.get<ApprovalListResponse>(base, query, signal),
  summary: () => platformHttp.get<ApprovalSummary>(`${base}/summary`),
  pendingMap: (
    resourceType: string,
    resourceIds: number[],
    options?: { includeActionable?: boolean },
  ) =>
    platformHttp.get<{ items: Record<string, ApprovalPendingMapItem> }>(`${base}/pending-map`, {
      resource_type: resourceType,
      resource_ids_csv: resourceIds.join(','),
      include_actionable: options?.includeActionable ? true : undefined,
    }),
  detail: (id: number) => platformHttp.get<ApprovalDetail>(`${base}/${id}`),
  evidenceTrace: (id: number) =>
    platformHttp.get<PromotionEvidenceTrace>(`${base}/${id}/evidence-trace`),
  submit: (body: ApprovalSubmitBody) =>
    http.post<{ created: ApprovalItem[]; count: number }>(base, body),
  approve: (id: number, body: ApprovalDecisionBody) =>
    platformHttp.post<ApprovalDetail>(`${base}/${id}/approve`, body),
  reject: (id: number, comment: string) =>
    platformHttp.post<ApprovalDetail>(`${base}/${id}/reject`, { comment }),
  requestChanges: (id: number, comment: string) =>
    platformHttp.post<ApprovalDetail>(`${base}/${id}/request-changes`, { comment }),
  withdraw: (id: number, comment?: string | null) =>
    platformHttp.post<ApprovalDetail>(`${base}/${id}/withdraw`, { comment }),
  resubmit: (id: number, comment?: string | null) =>
    platformHttp.post<ApprovalDetail>(`${base}/${id}/resubmit`, { comment }),
}
