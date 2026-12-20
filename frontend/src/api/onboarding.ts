/**
 * ARCH-001 新增 API：自助注册、个人 MCP 令牌、入驻引导、多领域总览、聚合审批、
 * 业务域成员 / 邀请码 / 新域注册、环境跨阶段协作与 L2 资产协作。
 */
import { http, platformHttp } from './client'
import type {
  ApiTokenItem,
  AssetImpact,
  DirectoryProject,
  DomainMemberItem,
  DomainRegistrationItem,
  DomainsOverview,
  DomainTemplateItem,
  InviteItem,
  JoinRequestItem,
  MemberCandidate,
  PendingApprovals,
  ApprovalItem,
  ProjectMemberList,
  RegistrationConfig,
  RegisterResult,
  TokenScopeOption,
  TokenScopeType,
  WorkspaceDirectory,
  WorkspaceRole,
  SystemUserDetail,
  UserOption,
} from '../types'

export interface RegisterPayload {
  username: string
  display_name: string
  password: string
  email?: string | null
  phone?: string | null
  invite_code?: string | null
}

export interface TokenCreatePayload {
  name: string
  scopes: string[]
  scope_type?: 'PROJECT' | 'USER' | 'GLOBAL'
  project_id?: number | null
  allowed_project_ids?: number[] | null
  expires_in_days?: number | null
}

/** R1-A42 / R1-D11：我的申请记录只包含入组 / 升权类审批，新项目注册独立展示。 */
export const JOIN_REQUEST_KINDS = [
  'JOIN_PROJECT',
  'UPGRADE_PROJECT_ROLE',
  'JOIN_DOMAIN',
  'UPGRADE_DOMAIN_ROLE',
] as const

const JOIN_REQUEST_KIND_SET = new Set<string>(JOIN_REQUEST_KINDS)
const PROJECT_JOIN_KINDS = new Set(['JOIN_PROJECT', 'UPGRADE_PROJECT_ROLE'])
const DOMAIN_JOIN_KINDS = new Set(['JOIN_DOMAIN', 'UPGRADE_DOMAIN_ROLE'])

export function isJoinRequestKind(kind: string | null | undefined): boolean {
  return Boolean(kind && JOIN_REQUEST_KIND_SET.has(kind))
}

function isDomainJoinKind(kind: string | null | undefined): boolean {
  return Boolean(kind && DOMAIN_JOIN_KINDS.has(kind))
}

function mapJoinRequests(rows: ApprovalItem[] | null | undefined, kindFilter?: Set<string>): JoinRequestItem[] {
  const seen = new Set<number>()
  const result: JoinRequestItem[] = []
  for (const row of rows ?? []) {
    if (!row || !isJoinRequestKind(row.kind)) continue
    if (kindFilter && !kindFilter.has(row.kind)) continue
    if (seen.has(row.id)) continue
    seen.add(row.id)
    result.push(toJoinRequestItem(row))
  }
  return result
}

function toJoinRequestItem(row: ApprovalItem): JoinRequestItem {
  const detail = row.detail_summary ?? {} as Record<string, unknown>
  const targetType = isDomainJoinKind(row.kind) || row.target_scope === 'DOMAIN' ? 'DOMAIN' : 'PROJECT'
  return {
    id: row.id,
    target_type: targetType,
    request_kind: row.kind.startsWith('UPGRADE') ? 'UPGRADE' : 'JOIN',
    project_id: row.target_project_id ?? null,
    domain_id: row.target_domain_id ?? null,
    user_id: row.requested_by_id ?? 0,
    requested_role_id: Number(detail.requested_role_id ?? 0),
    requested_role_code: detail.requested_role_code ? String(detail.requested_role_code) : undefined,
    approved_role_id: detail.approved_role_id ? Number(detail.approved_role_id) : null,
    reason: row.submit_note ?? row.summary,
    status: row.status as JoinRequestItem['status'],
    reviewer_id: row.reviewer_id,
    review_comment: row.review_comment,
    reviewed_at: row.reviewed_at,
    created_at: row.created_at,
    display_name: row.requested_by_name,
  }
}

function toDomainRegistrationItem(row: ApprovalItem): DomainRegistrationItem {
  const detail = row.detail_summary ?? ({} as Record<string, unknown>)
  return {
    id: row.id,
    domain_code: String(detail.domain_code ?? row.resource_code ?? ''),
    domain_name: String(detail.domain_name ?? row.title),
    description: detail.description ? String(detail.description) : null,
    stages: Array.isArray(detail.stages) ? (detail.stages as string[]) : ['DEV', 'QA'],
    reason: row.submit_note,
    applicant_id: row.requested_by_id ?? 0,
    status: row.status,
    reviewer_id: row.reviewer_id,
    review_comment: row.review_comment,
    reviewed_at: row.reviewed_at,
    created_domain_id: row.result_resource_id,
    created_at: row.created_at,
    updated_at: row.updated_at,
    applicant_username: row.requested_by_name,
  } as DomainRegistrationItem
}

async function userRegistrationApprovalId(userId: number): Promise<number> {
  const data = await platformHttp.get<{ items: ApprovalItem[] }>('/approvals', {
    box: 'incoming',
    kind: 'USER_REGISTRATION',
    page_size: 200,
  })
  const found = data.items.find((item) => item.resource_id === userId)
  if (!found) throw new Error('该账号没有待审批的注册申请')
  return found.id
}

export const onboardingApi = {
  // ---- 自助注册 ----
  registrationConfig: () => platformHttp.get<RegistrationConfig>('/auth/registration-config'),
  register: (payload: RegisterPayload) => platformHttp.post<RegisterResult>('/auth/register', payload),

  // ---- 个人 MCP / API 令牌 ----
  tokens: {
    list: () => platformHttp.get<ApiTokenItem[]>('/auth/tokens'),
    create: (payload: TokenCreatePayload) => platformHttp.post<ApiTokenItem & { token: string }>('/auth/tokens', payload),
    revoke: (id: number) => platformHttp.delete<{ revoked: boolean }>(`/auth/tokens/${id}`),
    /** 再次查看本人令牌明文（仅持有人；后端写审计日志） */
    reveal: (id: number) => platformHttp.get<{ token: string; note: string }>(`/auth/tokens/${id}/secret`),
    scopes: (params: { scope_type: TokenScopeType; project_id?: number | null }) =>
      platformHttp.get<TokenScopeOption[]>('/auth/tokens/scopes', params),
  },

  // ---- 工作空间引导 ----
  roles: (
    scope: 'PROJECT' | 'DOMAIN',
    context?: { projectId?: number; domainId?: number },
  ) =>
    platformHttp.get<WorkspaceRole[]>('/workspaces/roles', {
      scope,
      ...(context?.projectId ? { project_id: context.projectId } : {}),
      ...(context?.domainId ? { domain_id: context.domainId } : {}),
    }),
  directory: () => platformHttp.get<WorkspaceDirectory>('/workspaces/directory'),
  /** 责任人 / 负责人模糊搜索：仅身份展示字段（项目只读成员可用）。 */
  userOptions: (projectId: number, keyword: string) =>
    http.get<UserOption[]>(`/workspaces/projects/${projectId}/user-options`, { keyword }),
  domainsOverview: () => platformHttp.get<DomainsOverview>('/workspaces/domains/overview'),
  pendingApprovals: async () => {
    const [summary, incoming] = await Promise.all([
      platformHttp.get<{ incoming_total: number; by_category?: Record<string, number> }>('/approvals/summary'),
      platformHttp.get<{ items: ApprovalItem[]; total: number }>('/approvals', {
        box: 'incoming',
        category: 'ACCESS',
        status: 'PENDING',
        page_size: 200,
      }),
    ])
    const rows = incoming.items ?? []
    return {
      projects: mapJoinRequests(
        rows.filter((row) => PROJECT_JOIN_KINDS.has(row.kind)),
      ),
      domains: mapJoinRequests(
        rows.filter((row) => DOMAIN_JOIN_KINDS.has(row.kind)),
      ),
      domain_registrations: rows
        .filter((row) => row.kind === 'DOMAIN_REGISTRATION')
        .map(toDomainRegistrationItem),
      total: summary.by_category?.ACCESS ?? incoming.total ?? summary.incoming_total,
    } as PendingApprovals
  },

  // ---- 加入 / 晋升申请（ARCH-009：统一走 /approvals） ----
  joinRequests: {
    create: async (payload: {
      target_type: 'PROJECT' | 'DOMAIN'
      requested_role_id: number
      project_id?: number | null
      domain_id?: number | null
      domain_ids?: number[]
      reason?: string | null
      request_kind?: 'JOIN' | 'UPGRADE'
    }) => {
      const upgrade = payload.request_kind === 'UPGRADE'
      const kind =
        payload.target_type === 'PROJECT'
          ? upgrade
            ? 'UPGRADE_PROJECT_ROLE'
            : 'JOIN_PROJECT'
          : upgrade
            ? 'UPGRADE_DOMAIN_ROLE'
            : 'JOIN_DOMAIN'
      const data = await platformHttp.post<{ created: ApprovalItem[]; count: number }>('/approvals', {
        kind,
        project_id: payload.project_id ?? undefined,
        domain_id: payload.domain_id ?? undefined,
        domain_ids: payload.domain_ids,
        requested_role_id: payload.requested_role_id,
        note: payload.reason,
      })
      const created = data.created ?? []
      return { created: mapJoinRequests(created), count: data.count }
    },
    mine: async () => {
      const data = await platformHttp.get<{ items: ApprovalItem[] }>('/approvals', {
        box: 'outgoing',
        category: 'ACCESS',
        page_size: 200,
      })
      // R1-A42：只保留入组/升权申请，排除 DOMAIN_REGISTRATION 新项目注册申请；
      // 同时过滤目标 id 缺失的脏行，避免渲染 `#null`。
      const valid = (data.items ?? []).filter((row) => {
        if (!isJoinRequestKind(row.kind)) return false
        if (PROJECT_JOIN_KINDS.has(row.kind)) return row.target_project_id != null
        if (DOMAIN_JOIN_KINDS.has(row.kind)) return row.target_domain_id != null
        return false
      })
      return mapJoinRequests(valid)
    },
    cancel: async (id: number) => {
      await platformHttp.post(`/approvals/${id}/withdraw`, {})
      return { cancelled: true }
    },
    review: async (
      id: number,
      payload: { action: 'approve' | 'reject'; approved_role_id?: number | null; comment?: string | null },
    ) => {
      if (payload.action === 'approve') {
        const detail = await platformHttp.post<ApprovalItem>(`/approvals/${id}/approve`, {
          approved_role_id: payload.approved_role_id,
          comment: payload.comment,
        })
        return toJoinRequestItem(detail)
      }
      const detail = await platformHttp.post<ApprovalItem>(`/approvals/${id}/reject`, {
        comment: payload.comment || '不同意该申请',
      })
      return toJoinRequestItem(detail)
    },
    forProject: async (projectId: number) => {
      const data = await platformHttp.get<{ items: ApprovalItem[] }>('/approvals', {
        box: 'incoming',
        category: 'ACCESS',
        project_id: projectId,
        page_size: 200,
      })
      return mapJoinRequests(data.items, PROJECT_JOIN_KINDS)
    },
    forDomain: async (domainId: number) => {
      const data = await platformHttp.get<{ items: ApprovalItem[] }>('/approvals', {
        box: 'incoming',
        category: 'ACCESS',
        domain_id: domainId,
        page_size: 200,
      })
      return mapJoinRequests(data.items, DOMAIN_JOIN_KINDS)
    },
  },

  // ---- 业务域成员 ----
  domainMembers: {
    list: (domainId: number) => platformHttp.get<DomainMemberItem[]>(`/workspaces/domains/${domainId}/members`),
    candidates: (domainId: number, keyword: string) =>
      platformHttp.get<MemberCandidate[]>(`/workspaces/domains/${domainId}/member-candidates`, { keyword }),
    upsert: (domainId: number, payload: { user_id: number; role_id: number }) =>
      platformHttp.post<{ id: number; role_code: string }>(`/workspaces/domains/${domainId}/members`, payload),
    update: (domainId: number, memberId: number, payload: { role_id: number }) =>
      platformHttp.patch<{ id: number; role_code: string }>(`/workspaces/domains/${domainId}/members/${memberId}`, payload),
    remove: (domainId: number, memberId: number) =>
      platformHttp.delete<{ deleted: boolean }>(`/workspaces/domains/${domainId}/members/${memberId}`),
  },

  // ---- 项目成员（直属 / 继承 + 候选搜索） ----
  projectMembers: {
    list: (projectId: number) => http.get<ProjectMemberList>(`/workspaces/projects/${projectId}/members`),
    candidates: (projectId: number, keyword: string) =>
      http.get<MemberCandidate[]>(`/workspaces/projects/${projectId}/member-candidates`, { keyword }),
    add: (projectId: number, payload: { user_id: number; role_code?: string | null; role_id?: number | null }) =>
      http.post<{ id: number; role_code: string }>(`/workspaces/projects/${projectId}/members`, payload),
    update: (projectId: number, memberId: number, payload: { role_code?: string | null; role_id?: number | null }) =>
      http.patch<{ id: number; role_code: string }>(`/workspaces/projects/${projectId}/members/${memberId}`, payload),
    remove: (projectId: number, memberId: number) =>
      http.delete<{ deleted: boolean }>(`/workspaces/projects/${projectId}/members/${memberId}`),
  },

  // ---- 邀请码 ----
  invites: {
    listForProject: (projectId: number) => http.get<InviteItem[]>(`/workspaces/projects/${projectId}/invites`),
    createForProject: (projectId: number, payload: { role_id: number; label?: string | null; max_uses?: number; expires_in_hours?: number | null }) =>
      http.post<InviteItem>(`/workspaces/projects/${projectId}/invites`, payload),
    revokeForProject: (projectId: number, inviteId: number) =>
      http.delete<{ revoked: boolean }>(`/workspaces/projects/${projectId}/invites/${inviteId}`),
    listForDomain: (domainId: number) => platformHttp.get<InviteItem[]>(`/workspaces/domains/${domainId}/invites`),
    createForDomain: (domainId: number, payload: { role_id: number; label?: string | null; max_uses?: number; expires_in_hours?: number | null }) =>
      platformHttp.post<InviteItem>(`/workspaces/domains/${domainId}/invites`, payload),
    revokeForDomain: (domainId: number, inviteId: number) =>
      platformHttp.delete<{ revoked: boolean }>(`/workspaces/domains/${domainId}/invites/${inviteId}`),
    redeem: (code: string) => platformHttp.post<{ target_type: string; role_code: string }>('/workspaces/invites/redeem', { code }),
  },

  // ---- 新业务域注册（ARCH-009：统一走 /approvals） ----
  domainRegistrations: {
    create: async (payload: { domain_code: string; domain_name: string; description?: string | null; stages?: string[]; reason?: string | null }) => {
      const data = await platformHttp.post<{ created: ApprovalItem[] }>('/approvals', {
        kind: 'DOMAIN_REGISTRATION',
        domain_code: payload.domain_code,
        domain_name: payload.domain_name,
        description: payload.description ?? undefined,
        stages: payload.stages,
        note: payload.reason,
      })
      const [created] = data.created
      return toDomainRegistrationItem(created)
    },
    list: async (status?: string) => {
      const data = await platformHttp.get<{ items: ApprovalItem[] }>('/approvals', {
        box: 'outgoing',
        category: 'ACCESS',
        kind: 'DOMAIN_REGISTRATION',
        status,
        page_size: 200,
      })
      return data.items.map(toDomainRegistrationItem)
    },
    cancel: async (id: number) => {
      await platformHttp.post(`/approvals/${id}/withdraw`, {})
      return { cancelled: true }
    },
    review: async (id: number, payload: { action: 'approve' | 'reject'; comment?: string | null }) => {
      const detail =
        payload.action === 'approve'
          ? await platformHttp.post<ApprovalItem>(`/approvals/${id}/approve`, { comment: payload.comment })
          : await platformHttp.post<ApprovalItem>(`/approvals/${id}/reject`, {
              comment: payload.comment || '不同意该注册申请',
            })
      return toDomainRegistrationItem(detail)
    },
  },

  // ---- 用户（审批 / 多域角色） ----
  users: {
    // 审批接口返回的是审批单（ApprovalItem），而非用户详情；调用方需重新拉取用户。
    approve: async (id: number) => {
      const approvalId = await userRegistrationApprovalId(id)
      return platformHttp.post<ApprovalItem>(`/approvals/${approvalId}/approve`, {})
    },
    reject: async (id: number) => {
      const approvalId = await userRegistrationApprovalId(id)
      return platformHttp.post<ApprovalItem>(`/approvals/${approvalId}/reject`, {
        comment: '管理员拒绝该自助注册申请',
      })
    },
    setDomainRoles: (id: number, assignments: Array<{ domain_id: number; role_id: number }>) =>
      platformHttp.put<SystemUserDetail>(`/users/${id}/domain-roles`, { assignments }),
  },

  // ---- 环境跨阶段协作 ----
  environments: {
    debugTargets: () => http.get<Array<{ id: number; code: string; name: string; stage: string; project_id: number; project_code: string | null; allow_dev_debug: boolean; note: string }>>('/environments/domain-debug-targets'),
    domainTemplates: () => http.get<DomainTemplateItem[]>('/environments/domain-templates'),
    cloneTemplate: (payload: { template_id: number; code: string; name: string; description?: string | null; base_url?: string | null }) =>
      http.post('/environments/clone-template', payload),
    syncProtocol: (envId: number, templateId: number) =>
      http.post(`/environments/${envId}/sync-protocol`, { template_id: templateId }),
    domainDebugChat: (
      envId: number,
      payload: {
        case_id?: number | null
        query?: string
        debug_variables?: Record<string, string> | null
        session_id?: string | null
        history?: Array<{ role: 'user' | 'assistant'; content: string }>
        turn?: number
      },
    ) =>
      http.post<Record<string, unknown>>(`/environments/domain-debug/${envId}/debug-chat`, payload),
  },

  // ---- L2 资产统一协作 ----
  assets: {
    impact: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'prompts' | 'telemetry-providers',
      id: number,
    ) => http.get<AssetImpact>(`/${kind}/${id}/impact`),
    fork: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'prompts' | 'telemetry-providers',
      id: number,
      payload?: { code?: string | null; name?: string | null },
    ) => http.post(`/${kind}/${id}/fork`, payload ?? {}),
    publish: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'prompts' | 'telemetry-providers',
      id: number,
      overwrite = false,
    ) => http.post(`/${kind}/${id}/publish-to-domain`, { overwrite_existing: overwrite }),
    requestPublish: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'prompts' | 'telemetry-providers',
      id: number,
    ) => {
      if (kind === 'data-sources') {
        throw new Error('ARCH-009：DataSource 已裁撤向上发布 / 同步，仅保留 impact / fork / deprecate')
      }
      const resourceType: Record<string, string> = {
        calibers: 'caliber',
        models: 'model_config',
        capabilities: 'capability',
        prompts: 'prompt_template',
        'telemetry-providers': 'telemetry_provider',
      }
      return http.post('/approvals', {
        kind: 'ASSET_PUBLISH',
        resource_type: resourceType[kind],
        resource_id: id,
      })
    },
    syncUpstream: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'prompts' | 'telemetry-providers',
      id: number,
    ) => http.post(`/${kind}/${id}/sync-upstream`),
    promotePlatform: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'prompts' | 'telemetry-providers',
      id: number,
    ) => http.post(`/${kind}/${id}/promote-platform`),
    deprecate: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'prompts' | 'telemetry-providers',
      id: number,
    ) => http.post(`/${kind}/${id}/deprecate`),
  },
}

/** 候选搜索结果脱敏展示（a***@xx.com 已由后端完成）。 */
export function candidateLabel(item: MemberCandidate): string {
  return `${item.display_name || item.username}（${item.username}${item.email_masked ? ' · ' + item.email_masked : ''}）`
}

export type { DirectoryProject }
