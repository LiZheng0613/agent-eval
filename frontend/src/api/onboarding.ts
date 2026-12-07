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
  pendingApprovals: () => http.get<PendingApprovals>('/workspaces/approvals/pending'),

  // ---- 加入 / 晋升申请 ----
  joinRequests: {
    create: (payload: {
      target_type: 'PROJECT' | 'DOMAIN'
      requested_role_id: number
      project_id?: number | null
      domain_id?: number | null
      domain_ids?: number[]
      reason?: string | null
    }) => http.post<{ created: JoinRequestItem[]; count: number }>('/workspaces/join-requests', payload),
    mine: () => http.get<JoinRequestItem[]>('/workspaces/join-requests/my'),
    cancel: (id: number) => http.delete<{ cancelled: boolean }>(`/workspaces/join-requests/${id}`),
    review: (id: number, payload: { action: 'approve' | 'reject'; approved_role_id?: number | null; comment?: string | null }) =>
      http.post<JoinRequestItem>(`/workspaces/join-requests/${id}/review`, payload),
    forProject: (projectId: number) => http.get<JoinRequestItem[]>(`/workspaces/projects/${projectId}/join-requests`),
    forDomain: (domainId: number) => http.get<JoinRequestItem[]>(`/workspaces/domains/${domainId}/join-requests`),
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

  // ---- 新业务域注册 ----
  domainRegistrations: {
    create: (payload: { domain_code: string; domain_name: string; description?: string | null; stages?: string[]; reason?: string | null }) =>
      http.post<DomainRegistrationItem>('/workspaces/domain-registrations', payload),
    list: (status?: string) => http.get<DomainRegistrationItem[]>('/workspaces/domain-registrations', { status }),
    cancel: (id: number) => http.delete<{ cancelled: boolean }>(`/workspaces/domain-registrations/${id}`),
    review: (id: number, payload: { action: 'approve' | 'reject'; comment?: string | null }) =>
      http.post<DomainRegistrationItem>(`/workspaces/domain-registrations/${id}/review`, payload),
  },

  // ---- 用户（审批 / 多域角色） ----
  users: {
    approve: (id: number) => http.post<SystemUserDetail>(`/users/${id}/approve`),
    reject: (id: number) => http.post<SystemUserDetail>(`/users/${id}/reject`),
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
    ) => http.post(`/${kind}/${id}/request-publish`),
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
