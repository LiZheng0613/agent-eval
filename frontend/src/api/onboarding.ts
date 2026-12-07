/**
 * ARCH-001 新增 API：自助注册、个人 MCP 令牌、入驻引导、多领域总览、聚合审批、
 * 业务域成员 / 邀请码 / 新域注册、环境跨阶段协作与 L2 资产协作。
 */
import { http } from './client'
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
  WorkspaceDirectory,
  WorkspaceRole,
  SystemUserDetail,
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

/**
 * ARCH-009 P1-05：列表接口刻意 defer(detail_json)。审批相关的角色 / 域注册字段
 * 放在详情中，这里按需并发补拉，避免列表 mapper 静默读到 0 / undefined。
 */
async function hydrateApprovalDetails(items: ApprovalItem[]): Promise<ApprovalItem[]> {
  const hydrated = await Promise.all(
    items.map(async (item) => {
      const existing = (item as ApprovalItem & { detail_json?: Record<string, unknown> }).detail_json
      if (existing) return item
      try {
        const detail = await http.get<ApprovalItem & { detail_json?: Record<string, unknown> }>(
          `/approvals/${item.id}`,
        )
        return { ...item, detail_json: detail.detail_json ?? {} }
      } catch {
        return item
      }
    }),
  )
  return hydrated
}

function toJoinRequestItem(row: ApprovalItem): JoinRequestItem {
  const detail = (row as unknown as { detail_json?: Record<string, unknown> }).detail_json ?? {}
  return {
    id: row.id,
    target_type: row.target_scope === 'DOMAIN' ? 'DOMAIN' : 'PROJECT',
    request_kind: row.kind.startsWith('UPGRADE') ? 'UPGRADE' : 'JOIN',
    project_id: row.target_project_id,
    domain_id: row.target_domain_id,
    user_id: row.requested_by_id ?? 0,
    requested_role_id: Number(detail.requested_role_id ?? 0),
    requested_role_code: detail.requested_role_code ? String(detail.requested_role_code) : undefined,
    approved_role_id: detail.approved_role_id ? Number(detail.approved_role_id) : null,
    reason: row.submit_note ?? row.summary,
    status: row.status === 'CHANGES_REQUESTED' || row.status === 'STALE'
      ? 'PENDING'
      : (row.status as JoinRequestItem['status']),
    reviewer_id: row.reviewer_id,
    review_comment: row.review_comment,
    reviewed_at: row.reviewed_at,
    created_at: row.created_at,
    display_name: row.requested_by_name,
  }
}

function toDomainRegistrationItem(row: ApprovalItem): DomainRegistrationItem {
  const detail = (row as unknown as { detail_json?: Record<string, unknown> }).detail_json ?? {}
  return {
    id: row.id,
    domain_code: String(detail.domain_code ?? row.resource_code ?? ''),
    domain_name: String(detail.domain_name ?? row.title),
    description: detail.description ? String(detail.description) : null,
    stages: Array.isArray(detail.stages) ? (detail.stages as string[]) : ['DEV', 'QA'],
    reason: row.submit_note,
    applicant_id: row.requested_by_id ?? 0,
    status: row.status === 'CHANGES_REQUESTED' || row.status === 'STALE'
      ? 'PENDING'
      : (row.status as DomainRegistrationItem['status']),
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
  const data = await http.get<{ items: ApprovalItem[] }>('/approvals', {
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
  registrationConfig: () => http.get<RegistrationConfig>('/auth/registration-config'),
  register: (payload: RegisterPayload) => http.post<RegisterResult>('/auth/register', payload),

  // ---- 个人 MCP / API 令牌 ----
  tokens: {
    list: () => http.get<ApiTokenItem[]>('/auth/tokens'),
    create: (payload: TokenCreatePayload) => http.post<ApiTokenItem & { token: string }>('/auth/tokens', payload),
    revoke: (id: number) => http.delete<{ revoked: boolean }>(`/auth/tokens/${id}`),
  },

  // ---- 工作空间引导 ----
  roles: (scope: 'PROJECT' | 'DOMAIN') =>
    http.get<WorkspaceRole[]>('/workspaces/roles', { scope }),
  directory: () => http.get<WorkspaceDirectory>('/workspaces/directory'),
  domainsOverview: () => http.get<DomainsOverview>('/workspaces/domains/overview'),
  pendingApprovals: async () => {
    const [summary, incoming] = await Promise.all([
      http.get<{ incoming_total: number }>('/approvals/summary'),
      http.get<{ items: ApprovalItem[] }>('/approvals', {
        box: 'incoming',
        category: 'ACCESS',
        status: 'PENDING',
        page_size: 200,
      }),
    ])
    const rows = await hydrateApprovalDetails(incoming.items ?? [])
    return {
      projects: rows
        .filter((row) => ['JOIN_PROJECT', 'UPGRADE_PROJECT_ROLE'].includes(row.kind))
        .map(toJoinRequestItem),
      domains: rows
        .filter((row) => ['JOIN_DOMAIN', 'UPGRADE_DOMAIN_ROLE'].includes(row.kind))
        .map(toJoinRequestItem),
      domain_registrations: rows
        .filter((row) => row.kind === 'DOMAIN_REGISTRATION')
        .map(toDomainRegistrationItem),
      total: summary.incoming_total,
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
      const data = await http.post<{ created: ApprovalItem[]; count: number }>('/approvals', {
        kind,
        project_id: payload.project_id ?? undefined,
        domain_id: payload.domain_id ?? undefined,
        domain_ids: payload.domain_ids,
        requested_role_id: payload.requested_role_id,
        note: payload.reason,
      })
      const created = await hydrateApprovalDetails(data.created ?? [])
      return { created: created.map(toJoinRequestItem), count: data.count }
    },
    mine: async () => {
      const data = await http.get<{ items: ApprovalItem[] }>('/approvals', {
        box: 'outgoing',
        category: 'ACCESS',
        page_size: 200,
      })
      return (await hydrateApprovalDetails(data.items)).map(toJoinRequestItem)
    },
    cancel: async (id: number) => {
      await http.post(`/approvals/${id}/withdraw`, {})
      return { cancelled: true }
    },
    review: async (
      id: number,
      payload: { action: 'approve' | 'reject'; approved_role_id?: number | null; comment?: string | null },
    ) => {
      if (payload.action === 'approve') {
        const detail = await http.post<ApprovalItem>(`/approvals/${id}/approve`, {
          approved_role_id: payload.approved_role_id,
          comment: payload.comment,
        })
        return toJoinRequestItem(detail)
      }
      const detail = await http.post<ApprovalItem>(`/approvals/${id}/reject`, {
        comment: payload.comment || '不同意该申请',
      })
      return toJoinRequestItem(detail)
    },
    forProject: async (projectId: number) => {
      const data = await http.get<{ items: ApprovalItem[] }>('/approvals', {
        box: 'incoming',
        category: 'ACCESS',
        project_id: projectId,
        page_size: 200,
      })
      return (await hydrateApprovalDetails(data.items)).map(toJoinRequestItem)
    },
    forDomain: async (domainId: number) => {
      const data = await http.get<{ items: ApprovalItem[] }>('/approvals', {
        box: 'incoming',
        category: 'ACCESS',
        domain_id: domainId,
        page_size: 200,
      })
      return (await hydrateApprovalDetails(data.items)).map(toJoinRequestItem)
    },
  },

  // ---- 业务域成员 ----
  domainMembers: {
    list: (domainId: number) => http.get<DomainMemberItem[]>(`/workspaces/domains/${domainId}/members`),
    candidates: (domainId: number, keyword: string) =>
      http.get<MemberCandidate[]>(`/workspaces/domains/${domainId}/member-candidates`, { keyword }),
    upsert: (domainId: number, payload: { user_id: number; role_id: number }) =>
      http.post<{ id: number; role_code: string }>(`/workspaces/domains/${domainId}/members`, payload),
    update: (domainId: number, memberId: number, payload: { role_id: number }) =>
      http.patch<{ id: number; role_code: string }>(`/workspaces/domains/${domainId}/members/${memberId}`, payload),
    remove: (domainId: number, memberId: number) =>
      http.delete<{ deleted: boolean }>(`/workspaces/domains/${domainId}/members/${memberId}`),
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
    listForDomain: (domainId: number) => http.get<InviteItem[]>(`/workspaces/domains/${domainId}/invites`),
    createForDomain: (domainId: number, payload: { role_id: number; label?: string | null; max_uses?: number; expires_in_hours?: number | null }) =>
      http.post<InviteItem>(`/workspaces/domains/${domainId}/invites`, payload),
    revokeForDomain: (domainId: number, inviteId: number) =>
      http.delete<{ revoked: boolean }>(`/workspaces/domains/${domainId}/invites/${inviteId}`),
    redeem: (code: string) => http.post<{ target_type: string; role_code: string }>('/workspaces/invites/redeem', { code }),
  },

  // ---- 新业务域注册（ARCH-009：统一走 /approvals） ----
  domainRegistrations: {
    create: async (payload: { domain_code: string; domain_name: string; description?: string | null; stages?: string[]; reason?: string | null }) => {
      const data = await http.post<{ created: ApprovalItem[] }>('/approvals', {
        kind: 'DOMAIN_REGISTRATION',
        domain_code: payload.domain_code,
        domain_name: payload.domain_name,
        description: payload.description ?? undefined,
        stages: payload.stages,
        note: payload.reason,
      })
      const [created] = await hydrateApprovalDetails(data.created)
      return toDomainRegistrationItem(created)
    },
    list: async (status?: string) => {
      const data = await http.get<{ items: ApprovalItem[] }>('/approvals', {
        box: 'outgoing',
        category: 'ACCESS',
        kind: 'DOMAIN_REGISTRATION',
        status,
        page_size: 200,
      })
      return (await hydrateApprovalDetails(data.items)).map(toDomainRegistrationItem)
    },
    cancel: async (id: number) => {
      await http.post(`/approvals/${id}/withdraw`, {})
      return { cancelled: true }
    },
    review: async (id: number, payload: { action: 'approve' | 'reject'; comment?: string | null }) => {
      const detail =
        payload.action === 'approve'
          ? await http.post<ApprovalItem>(`/approvals/${id}/approve`, { comment: payload.comment })
          : await http.post<ApprovalItem>(`/approvals/${id}/reject`, {
              comment: payload.comment || '不同意该注册申请',
            })
      return toDomainRegistrationItem(detail)
    },
  },

  // ---- 用户（审批 / 多域角色） ----
  users: {
    approve: async (id: number) => {
      const approvalId = await userRegistrationApprovalId(id)
      return http.post<SystemUserDetail>(`/approvals/${approvalId}/approve`, {})
    },
    reject: async (id: number) => {
      const approvalId = await userRegistrationApprovalId(id)
      return http.post<SystemUserDetail>(`/approvals/${approvalId}/reject`, {
        comment: '管理员拒绝该自助注册申请',
      })
    },
    setDomainRoles: (id: number, assignments: Array<{ domain_id: number; role_id: number }>) =>
      http.put<SystemUserDetail>(`/users/${id}/domain-roles`, { assignments }),
  },

  // ---- 环境跨阶段协作 ----
  environments: {
    debugTargets: () => http.get<Array<{ id: number; code: string; name: string; stage: string; project_id: number; project_code: string | null; allow_dev_debug: boolean; note: string }>>('/environments/domain-debug-targets'),
    domainTemplates: () => http.get<DomainTemplateItem[]>('/environments/domain-templates'),
    cloneTemplate: (payload: { template_id: number; code: string; name: string; description?: string | null; base_url?: string | null }) =>
      http.post('/environments/clone-template', payload),
    syncProtocol: (envId: number, templateId: number) =>
      http.post(`/environments/${envId}/sync-protocol`, { template_id: templateId }),
    domainDebugChat: (envId: number, payload: { case_id: number; query?: string }) =>
      http.post<Record<string, unknown>>(`/environments/domain-debug/${envId}/debug-chat`, payload),
  },

  // ---- L2 资产统一协作 ----
  assets: {
    impact: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'prompts' | 'telemetry-providers',
      id: number,
    ) => http.get<AssetImpact>(`/${kind}/${id}/impact`),
    fork: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'telemetry-providers',
      id: number,
      payload?: { code?: string | null; name?: string | null },
    ) => http.post(`/${kind}/${id}/fork`, payload ?? {}),
    publish: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'telemetry-providers',
      id: number,
      overwrite = false,
    ) => http.post(`/${kind}/${id}/publish-to-domain`, { overwrite_existing: overwrite }),
    requestPublish: (
      kind: 'calibers' | 'models' | 'data-sources' | 'capabilities' | 'telemetry-providers',
      id: number,
    ) => {
      if (kind === 'data-sources') {
        throw new Error('ARCH-009：DataSource 已裁撤向上发布 / 同步，仅保留 impact / fork / deprecate')
      }
      const resourceType: Record<string, string> = {
        calibers: 'caliber',
        models: 'model_config',
        capabilities: 'capability',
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
