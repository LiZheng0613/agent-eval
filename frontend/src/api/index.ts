import { downloadFile, http } from './client'
import { approvalsApi } from './approvals'
import type {
  AuditLog,
  BatchFailureAnalytics,
  BatchTask,
  Caliber,
  CandidatePromoteResult,
  CandidateSource,
  CandidateStatus,
  Capability,
  CapabilityExecuteResult,
  CaseCandidate,
  CaseExecutionItem,
  CaseFreezePayload,
  CaseAIDraftRequest,
  CaseAIDraftResponse,
  CaseFlowSubmitResult,
  CasePayload,
  CaseReviewPayload,
  CaseTier,
  CaseRetryResult,
  CaseRevision,
  CaseTrend,
  AssetScope,
  DataSource,
  DataSourceKind,
  DatasetStatItem,
  Environment,
  EnvironmentPayload,
  EnvironmentUsage,
  EnvDebugChatPayload,
  EnvDebugChatResult,
  EnvPreviewResult,
  EnvVariable,
  EnvVariableInput,
  ExecutionAnnotationPayload,
  ExecutionDetail,
  ExecutionListItem,
  ExecutionPassRate,
  ExecutionSummary,
  ExecutionEnvironmentSummary,
  FactAtomView,
  FactStatItem,
  FactStatsOverview,
  FactVerifyPayload,
  GoldQuery,
  GraderEval,
  HealthCheckResult,
  JudgeStrategy,
  LoginResponse,
  MaintenanceCleanupPreview,
  MaintenanceCleanupResult,
  MaintenanceRetentionPolicy,
  MaintenanceRunItem,
  MessageResponse,
  ModelConfig,
  ModelConnectionType,
  ModelPayload,
  ModelRole,
  ModelTestResult,
  NotificationCatalog,
  NotificationChannel,
  NotificationDeliveryLog,
  NotificationInboxResponse,
  NotificationPreference,
  NotificationSubscription,
  NotificationSubscriptionCell,
  NotificationTestResult,
  OpenCodeCatalog,
  OpenCodeCatalogPayload,
  Page,
  Permission,
  ProbeResult,
  PromptDomainCandidate,
  PromptListItem,
  PromptTemplate,
  PromptUsage,
  PromptVersion,
  ProjectOwnerAnalysisProgress,
  RawExecution,
  RevisionDiff,
  Role,
  RoleDetail,
  RunCompare,
  SandboxRequest,
  SandboxResponse,
  SystemUser,
  SystemUserDetail,
  TaskMetrics,
  TaskMultiTurnAnalytics,
  TaskRetryCandidates,
  TaskTelemetryRefreshResult,
  TriageAssignee,
  TriageBulkPayload,
  TriageBulkResult,
  TriageCluster,
  TriageEvent,
  TriageItem,
  TriageSummary,
  TriageUpdatePayload,
  TelemetryProbePayload,
  TelemetryProbeResult,
  TelemetryProvider,
  TelemetryProviderPayload,
  TelemetryProviderType,
  TaskRunsPage,
  TaskScheduleType,
  TemplateStrategy,
  TemplateType,
  TestCase,
  UpstreamCaseList,
  UpstreamDiffResult,
  UpstreamUpdateItem,
  UserInfo,
} from '../types'

type EnvUpdate = Partial<Omit<EnvironmentPayload, 'code' | 'variables'>>
type ModelUpdate = Partial<Omit<ModelPayload, 'code'>>

export type CaseImportAction = 'created' | 'updated' | 'skipped' | 'failed'
export type CaseImportConflict = 'upsert' | 'skip' | 'error'

export interface CaseImportItem {
  row: number
  code: string | null
  action: CaseImportAction
  message: string | null
}

export interface CaseImportResult {
  total: number
  created: number
  updated: number
  skipped: number
  failed: number
  dry_run: boolean
  on_conflict: CaseImportConflict
  errors: Array<{ row: number; message: string }>
  items: CaseImportItem[]
  warnings: string[]
  case_ids: number[]
}

export interface CaseBatchDeleteQuery {
  ids?: number[]
  case_type?: string
  status?: string
  tag?: string
  environment_id?: number
  grading_mode?: string
  review_status?: string
  owner?: string
  keyword?: string
  case_tier?: string
  risk_level?: string
  exec_env_id?: number
  exec_status?: string
  lucky_pass_only?: boolean
  custom_filters?: string
  dry_run?: boolean
  confirm_full_project?: boolean
}

export interface CaseBatchDeleteResult {
  deleted: number
  missing: number[]
  matched_count?: number
  dry_run?: boolean
  message: string
}

export interface CaseBatchRestoreResult {
  restored: number
  missing: number[]
  message: string
}

export interface TaskBatchDeleteResult {
  deleted: number
  skipped: Array<{ task_id: number; reason: string }>
  missing: number[]
  message: string
}

export interface CaseExportQuery {
  ids?: number[]
  case_type?: string
  status?: string
  tag?: string
  environment_id?: number
  grading_mode?: string
  review_status?: string
  owner?: string
  keyword?: string
  case_tier?: string
  risk_level?: string
  exec_env_id?: number
  exec_status?: string
  lucky_pass_only?: boolean
  custom_filters?: string
}

export const api = {
  approvals: approvalsApi,
  // ---------------------------------------------------------------- 认证
  login: (username: string, password: string) =>
    http.post<LoginResponse>('/auth/login', { username, password }),
  me: () => http.get<UserInfo>('/auth/me'),
  changePassword: (old_password: string, new_password: string) =>
    http.post<LoginResponse>('/auth/change-password', { old_password, new_password }),
  logout: () => http.post<MessageResponse>('/auth/logout'),

  // ---------------------------------------------------------------- 系统管理
  users: {
    list: (query?: {
      keyword?: string
      status?: string
      role_id?: number
      page?: number
      page_size?: number
    }) => http.get<Page<SystemUser>>('/users', query),
    get: (id: number) => http.get<SystemUserDetail>(`/users/${id}`),
    create: (payload: {
      username: string
      display_name: string
      email?: string | null
      phone?: string | null
      password: string
      role_ids: number[]
    }) => http.post<SystemUserDetail>('/users', payload),
    update: (
      id: number,
      payload: {
        display_name?: string
        email?: string | null
        phone?: string | null
        status?: string
      },
    ) => http.patch<SystemUserDetail>(`/users/${id}`, payload),
    setRoles: (id: number, role_ids: number[]) =>
      http.put<SystemUserDetail>(`/users/${id}/roles`, { role_ids }),
    resetPassword: (id: number) =>
      http.post<{ temp_password: string; message: string }>(
        `/users/${id}/reset-password`,
      ),
    unlock: (id: number) => http.post<SystemUserDetail>(`/users/${id}/unlock`),
  },
  roles: {
    list: () => http.get<Role[]>('/roles'),
    get: (id: number) => http.get<RoleDetail>(`/roles/${id}`),
    create: (payload: {
      code: string
      name: string
      description?: string | null
      data_scope?: string
      permission_codes: string[]
      scope?: string
      dev_role_id?: number | null
      qa_role_id?: number | null
    }) => http.post<RoleDetail>('/roles', payload),
    update: (
      id: number,
      payload: {
        name?: string
        description?: string | null
        data_scope?: string
        status?: string
        dev_role_id?: number | null
        qa_role_id?: number | null
        update_derived_roles?: boolean
      },
    ) => http.patch<RoleDetail>(`/roles/${id}`, payload),
    setPermissions: (id: number, permission_codes: string[]) =>
      http.put<RoleDetail>(`/roles/${id}/permissions`, { permission_codes }),
    remove: (id: number) => http.delete<MessageResponse>(`/roles/${id}`),
    permissions: () => http.get<Permission[]>('/roles/permissions/catalog'),
  },
  auditLogs: {
    list: (query?: {
      page?: number
      page_size?: number
      actor_id?: number
      action?: string
      resource?: string
      success?: boolean
      date_from?: string
      date_to?: string
      scope?: 'all' | 'project'
    }) => http.get<Page<AuditLog>>('/audit-logs', query),
  },
  notifications: {
    inbox: (query?: {
      project_id?: number
      category?: string
      unread_only?: boolean
      since_id?: number
      page?: number
      page_size?: number
      limit?: number
    }) => http.get<NotificationInboxResponse>('/notifications', query),
    markRead: (deliveryId: number) =>
      http.post<{ ok: boolean; unread_count: number }>(`/notifications/${deliveryId}/read`),
    markAllRead: () =>
      http.post<{ ok: boolean; unread_count: number }>('/notifications/read-all'),
    catalog: () => http.get<NotificationCatalog>('/notifications/catalog'),
    preferences: () => http.get<NotificationPreference>('/notifications/preferences'),
    updatePreferences: (payload: Partial<NotificationPreference>) =>
      http.put<NotificationPreference>('/notifications/preferences', payload),
    channels: () => http.get<NotificationChannel[]>('/notifications/channels'),
    createChannel: (payload: Record<string, unknown>) =>
      http.post<NotificationChannel>('/notifications/channels', payload),
    updateChannel: (id: number, payload: Record<string, unknown>) =>
      http.patch<NotificationChannel>(`/notifications/channels/${id}`, payload),
    deleteChannel: (id: number) =>
      http.delete<{ ok: boolean }>(`/notifications/channels/${id}`),
    testChannel: (id: number) =>
      http.post<NotificationTestResult>(`/notifications/channels/${id}/test`),
    subscriptions: () => http.get<NotificationSubscription[]>('/notifications/subscriptions'),
    saveMatrix: (rows: NotificationSubscriptionCell[], replace = true) =>
      http.put<NotificationSubscription[]>('/notifications/subscriptions/matrix', { rows, replace }),
    deliveries: (query?: { delivery_kind?: string; delivery_status?: string; page?: number; page_size?: number }) =>
      http.get<NotificationDeliveryLog>('/notifications/deliveries', query),
  },

  // ---------------------------------------------------------------- 环境
  environments: {
    list: (query?: {
      keyword?: string
      is_active?: boolean
      visibility?: 'ALL' | 'SHARED' | 'PERSONAL'
      include_archived?: boolean
      page?: number
      page_size?: number
    }, signal?: AbortSignal) =>
      http.get<Page<Environment>>('/environments', query, signal),
    get: (id: number) => http.get<Environment>(`/environments/${id}`),
    create: (payload: EnvironmentPayload) => http.post<Environment>('/environments', payload),
    update: (id: number, payload: EnvUpdate) =>
      http.put<Environment>(`/environments/${id}`, payload),
    remove: (id: number) => http.delete<MessageResponse>(`/environments/${id}`),
    variables: (id: number) => http.get<EnvVariable[]>(`/environments/${id}/variables`),
    replaceVariables: (id: number, variables: EnvVariableInput[]) =>
      http.put<EnvVariable[]>(`/environments/${id}/variables`, { variables }),
    healthCheck: (id: number) =>
      http.post<HealthCheckResult>(`/environments/${id}/health-check`),
    usage: (id: number) => http.get<EnvironmentUsage>(`/environments/${id}/usage`),
    archive: (id: number) => http.post<Environment>(`/environments/${id}/archive`),
    unarchive: (id: number) => http.post<Environment>(`/environments/${id}/unarchive`),
    requestPublish: (id: number) =>
      http.post<{ created: unknown[]; count: number }>('/approvals', {
        kind: 'ENV_SHARE_IN_PROJECT',
        env_id: id,
      }),
    preview: (
      id: number,
      caseId: number,
      options?: {
        turn?: number
        session_id?: string | null
        history?: Array<{ role: 'user' | 'assistant'; content: string }>
      },
    ) =>
      http.post<EnvPreviewResult>(`/environments/${id}/preview`, {
        case_id: caseId,
        ...(options?.turn ? { turn: options.turn } : {}),
        ...(options?.session_id ? { session_id: options.session_id } : {}),
        ...(options?.history?.length ? { history: options.history } : {}),
      }),
    debugChat: (id: number, payload: EnvDebugChatPayload) =>
      http.post<EnvDebugChatResult>(`/environments/${id}/debug-chat`, payload),
  },

  // ---------------------------------------------------------- 外部运行底座
  telemetryProviders: {
    list: (query?: {
      keyword?: string
      is_active?: boolean
      provider_type?: string
      include_deprecated?: boolean
      page?: number
      page_size?: number
    }) => http.get<Page<TelemetryProvider>>('/telemetry-providers', query),
    get: (id: number) => http.get<TelemetryProvider>(`/telemetry-providers/${id}`),
    create: (payload: TelemetryProviderPayload) =>
      http.post<TelemetryProvider>('/telemetry-providers', payload),
    update: (id: number, payload: TelemetryProviderPayload) =>
      http.put<TelemetryProvider>(`/telemetry-providers/${id}`, payload),
    remove: (id: number) => http.delete<MessageResponse>(`/telemetry-providers/${id}`),
    types: () => http.get<TelemetryProviderType[]>('/telemetry-providers/provider-types'),
    probe: (payload: TelemetryProbePayload) =>
      http.post<TelemetryProbeResult>('/telemetry-providers/probe', payload),
    probeSaved: (id: number, healthPath = '/') =>
      http.post<TelemetryProbeResult>(`/telemetry-providers/${id}/probe`, {
        health_path: healthPath,
      }),
  },

  // ---------------------------------------------------------------- 模型
  models: {
    list: (query?: {
      role?: ModelRole
      connection_type?: ModelConnectionType
      is_active?: boolean
      keyword?: string
      page?: number
      page_size?: number
    }, signal?: AbortSignal) => http.get<Page<ModelConfig>>('/models', query, signal),
    get: (id: number) => http.get<ModelConfig>(`/models/${id}`),
    create: (payload: ModelPayload) => http.post<ModelConfig>('/models', payload),
    update: (id: number, payload: ModelUpdate) =>
      http.put<ModelConfig>(`/models/${id}`, payload),
    remove: (id: number) => http.delete<MessageResponse>(`/models/${id}`),
    test: (id: number) => http.post<ModelTestResult>(`/models/${id}/test`),
    opencodeCatalog: (payload: OpenCodeCatalogPayload) =>
      http.post<OpenCodeCatalog>('/models/opencode/catalog', payload),
  },

  // ---------------------------------------------------------------- Prompt 资产
  prompts: {
    list: (query?: {
      template_type?: TemplateType
      keyword?: string
      is_active?: boolean
      page?: number
      page_size?: number
    }, signal?: AbortSignal) => http.get<Page<PromptListItem>>('/prompts', query, signal),
    get: (id: number) => http.get<PromptTemplate>(`/prompts/${id}`),
    create: (payload: {
      code: string
      name: string
      template_type: TemplateType
      description?: string | null
      content: string
      changelog?: string | null
      scope?: AssetScope
    }) => http.post<PromptTemplate>('/prompts', payload),
    update: (id: number, payload: { name?: string; description?: string | null; is_active?: boolean; scope?: AssetScope }) =>
      http.put<PromptTemplate>(`/prompts/${id}`, payload),
    remove: (id: number) => http.delete<MessageResponse>(`/prompts/${id}`),
    createVersion: (id: number, content: string, changelog?: string | null) =>
      http.post<PromptTemplate>(`/prompts/${id}/versions`, { content, changelog }),
    rollback: (id: number, payload: { target_version: number; changelog?: string | null }) =>
      http.post<PromptTemplate>(`/prompts/${id}/rollback`, payload),
    fork: (id: number, payload?: { code?: string; name?: string; version?: number }) =>
      http.post<PromptTemplate>(`/prompts/${id}/fork`, payload ?? {}),
    publishToDomain: (id: number, payload?: { overwrite_existing?: boolean; changelog?: string | null }) =>
      http.post<PromptTemplate>(`/prompts/${id}/publish-to-domain`, payload ?? {}),
    requestPublish: (id: number) =>
      http.post<{ created: unknown[]; count: number }>('/approvals', {
        kind: 'ASSET_PUBLISH',
        resource_type: 'prompt_template',
        resource_id: id,
      }),
    domainCandidates: (query?: { keyword?: string }) =>
      http.get<PromptDomainCandidate[]>('/prompts/domain-candidates', query),
    resolveDefault: (templateType: TemplateType) =>
      http.get<{
        template_type: string
        default: PromptListItem | null
        candidates: PromptListItem[]
      }>('/prompts/resolve-default', { template_type: templateType }),
    getVersion: (id: number, version: number) =>
      http.get<PromptVersion>(`/prompts/${id}/versions/${version}`),
    usage: (id: number) => http.get<PromptUsage>(`/prompts/${id}/usage`),
    sandbox: (id: number, payload: SandboxRequest) =>
      http.post<SandboxResponse>(`/prompts/${id}/sandbox`, payload),
  },

  // ---------------------------------------------------------------- 用例
  cases: {
    list: (query?: {
      case_type?: string
      status?: string
      tag?: string
      environment_id?: number
      grading_mode?: string
      review_status?: string
      owner?: string
      keyword?: string
      case_tier?: string
      risk_level?: string
      exec_env_id?: number
      exec_status?: string
      lucky_pass_only?: boolean
      custom_filters?: string
      sort_by?: string
      sort_dir?: string
      page?: number
      page_size?: number
    }, signal?: AbortSignal) => http.get<Page<TestCase>>('/cases', query, signal),
    get: (id: number, signal?: AbortSignal) => http.get<TestCase>(`/cases/${id}`, undefined, signal),
    create: (payload: CasePayload) => http.post<TestCase>('/cases', payload),
    aiDraft: (payload: CaseAIDraftRequest) =>
      http.post<CaseAIDraftResponse>('/cases/ai-draft', payload),
    update: (id: number, payload: Partial<CasePayload>) =>
      http.put<TestCase>(`/cases/${id}`, payload),
    remove: (id: number) => http.delete<MessageResponse>(`/cases/${id}`),
    restore: (id: number) => http.post<TestCase>(`/cases/${id}/restore`),
    restoreBatch: (payload: {
      ids?: number[]
      select_all?: boolean
      keyword?: string
      expected_count?: number
      confirm_all?: boolean
    }) => http.post<CaseBatchRestoreResult>('/cases/batch-restore', payload),
    trash: (
      query?: { keyword?: string; page?: number; page_size?: number },
      signal?: AbortSignal,
    ) => http.get<Page<TestCase>>('/cases/trash', query, signal),
    batchDelete: (payload: CaseBatchDeleteQuery) =>
      http.post<CaseBatchDeleteResult>('/cases/batch-delete', payload),
    revisions: (id: number, includeSnapshot = false) =>
      http.get<CaseRevision[]>(`/cases/${id}/revisions`, { include_snapshot: includeSnapshot }),
    revisionDiff: (id: number, fromVersion: number, toVersion: number) =>
      http.get<RevisionDiff>(`/cases/${id}/revisions/diff`, {
        from_version: fromVersion,
        to_version: toVersion,
      }),
    rollback: (id: number, version: number, summary?: string) =>
      http.post<TestCase>(`/cases/${id}/rollback`, { version, summary }),
    executions: (
      id: number,
      query?: { status?: string; page?: number; page_size?: number },
    ) => http.get<Page<CaseExecutionItem>>(`/cases/${id}/executions`, query),
    trend: (id: number) => http.get<CaseTrend>(`/cases/${id}/trend`),
    compareRuns: (runA: number, runB: number) =>
      http.get<RunCompare>('/cases/compare/runs', { run_a: runA, run_b: runB }),
    debug: (
      id: number,
      payload?: {
        environment_id?: number | null
        enable_self_check?: boolean
        /** 未保存的草稿快照，浅合并到当前版本快照后执行 */
        case_snapshot_override?: Record<string, unknown> | null
        /** 草稿试跑：执行记录标记为 SANDBOX，不进入趋势统计 */
        draft?: boolean
      },
    ) => http.post<ExecutionDetail>(`/cases/${id}/debug`, payload ?? {}),
    facts: (id: number) => http.get<FactAtomView[]>(`/cases/${id}/facts`),
    verifyFact: (id: number, factId: string, payload: FactVerifyPayload) =>
      http.post<TestCase>(`/cases/${id}/facts/${encodeURIComponent(factId)}/verify`, payload),
    review: (id: number, payload: CaseReviewPayload) =>
      http.post<TestCase>(`/cases/${id}/review`, payload),
    freeze: (id: number, payload: CaseFreezePayload) =>
      http.post<TestCase>(`/cases/${id}/freeze`, payload),
    setTier: (id: number, tier: CaseTier) =>
      http.patch<TestCase>(`/cases/${id}/tier`, { tier }),
    export: (query: CaseExportQuery = {}) =>
      downloadFile('/cases/export', 'test_cases.xlsx', {
        format: 'xlsx',
        ids: query.ids?.length ? query.ids.join(',') : undefined,
        case_type: query.case_type,
        status: query.status,
        tag: query.tag,
        environment_id: query.environment_id,
        grading_mode: query.grading_mode,
        review_status: query.review_status,
        owner: query.owner,
        keyword: query.keyword,
        case_tier: query.case_tier,
        risk_level: query.risk_level,
        exec_env_id: query.exec_env_id,
        exec_status: query.exec_status,
        lucky_pass_only: query.lucky_pass_only,
        custom_filters: query.custom_filters,
      }),
    importFile: (file: File, options: { dryRun?: boolean; onConflict?: CaseImportConflict } = {}) => {
      const formData = new FormData()
      formData.append('file', file)
      return http.upload<CaseImportResult>('/cases/import', formData, {
        dry_run: options.dryRun ?? false,
        on_conflict: options.onConflict ?? 'upsert',
      })
    },
    /** 单用例历史执行导出（趋势报表）：xlsx 为人读报表，jsonl 不截断。 */
    exportHistory: (
      id: number,
      filename: string,
      options: { format?: 'xlsx' | 'jsonl'; include_sandbox?: boolean } = {},
    ) =>
      downloadFile(`/cases/${id}/export/executions`, filename, {
        format: options.format ?? 'xlsx',
        include_sandbox: options.include_sandbox ?? false,
      }),
  },

  // ---------------------------------------------------------------- 用例流转
  caseFlow: {
    upstreamCases: (query?: {
      tag?: string
      caliber?: string
      module?: string
      keyword?: string
      page?: number
      page_size?: number
    }) => http.get<UpstreamCaseList>('/case-flow/upstream-cases', query),
    upstreamUpdates: () =>
      http.get<UpstreamUpdateItem[]>('/case-flow/upstream-updates'),
    upstreamDiff: (caseId: number) =>
      http.get<UpstreamDiffResult>(`/case-flow/cases/${caseId}/upstream-diff`),
    ignoreUpstream: (caseId: number, reason?: string | null) =>
      http.post<{ dev_case_id: number; ignored_upstream_version: number }>(
        `/case-flow/cases/${caseId}/ignore-upstream`,
        reason?.trim() ? { reason: reason.trim() } : {},
      ),
    submitPromotions: async (payload: {
      source_case_ids: number[]
      note?: string | null
      attached_trace_uid?: string | null
    }) => {
      const data = await http.post<{ created: CaseFlowSubmitResult[] }>('/approvals', {
        kind: 'CASE_PROMOTION',
        case_ids: payload.source_case_ids,
        note: payload.note,
        attached_trace_uid: payload.attached_trace_uid,
      })
      return data.created ?? []
    },
    submitTransfer: async (payload: {
      source_case_ids: number[]
      note?: string | null
      attached_trace_uid?: string | null
    }) => {
      const data = await http.post<{ created: CaseFlowSubmitResult[] }>('/approvals', {
        kind: 'CASE_TRANSFER',
        case_ids: payload.source_case_ids,
        note: payload.note,
        attached_trace_uid: payload.attached_trace_uid,
      })
      return data.created ?? []
    },
    transferCandidate: async (
      candidateId: number,
      payload?: { note?: string | null; attached_trace_uid?: string | null },
    ) => {
      const data = await http.post<{ created: CaseFlowSubmitResult[] }>('/approvals', {
        kind: 'CASE_TRANSFER',
        candidate_id: candidateId,
        note: payload?.note,
        attached_trace_uid: payload?.attached_trace_uid,
      })
      return data.created?.[0] ?? null
    },
  },

  // ---------------------------------------------------------------- 批量任务
  tasks: {
    list: (query?: {
      status?: string
      keyword?: string
      schedule_type?: TaskScheduleType
      include_runs?: boolean
      include_case_ids?: boolean
      page?: number
      page_size?: number
    }, signal?: AbortSignal) => http.get<Page<BatchTask>>('/tasks', query, signal),
    get: (id: number, signal?: AbortSignal) => http.get<BatchTask>(`/tasks/${id}`, undefined, signal),
    /** 删除任务及其执行明细（执行中需先终止）。 */
    remove: (id: number) => http.delete<MessageResponse>(`/tasks/${id}`),
    /** 批量删除任务；执行中/等待启动的任务会跳过并返回原因。 */
    batchDelete: (ids: number[]) =>
      http.post<TaskBatchDeleteResult>('/tasks/batch-delete', { ids }),
    create: (payload: {
      name: string
      description?: string | null
      environment_id?: number | null
      case_scope?: 'SELECTED' | 'ALL_ACTIVE'
      case_ids?: number[]
      concurrency?: number
      qps_limit?: number
      retry_on_env_error?: boolean
      max_env_retries?: number
      retry_on_error?: boolean
      max_error_retries?: number
      retry_backoff_seconds?: number
      enable_self_check?: boolean
      schedule_type?: TaskScheduleType
      scheduled_at?: string | null
      schedule_time?: string | null
      schedule_weekdays?: number[]
      repeat_rounds?: number
      auto_start?: boolean
    }) => http.post<BatchTask>('/tasks', payload),
    start: (id: number) => http.post<MessageResponse>(`/tasks/${id}/start`),
    runNow: (id: number) => http.post<BatchTask>(`/tasks/${id}/run-now`),
    updateSchedule: (
      id: number,
      payload: {
        schedule_type?: TaskScheduleType
        scheduled_at?: string | null
        schedule_time?: string | null
        schedule_weekdays?: number[]
        active?: boolean
      },
    ) => http.put<BatchTask>(`/tasks/${id}/schedule`, payload),
    updateRuntime: (
      id: number,
      payload: {
        concurrency?: number
        qps_limit?: number
        retry_on_error?: boolean
        max_error_retries?: number
        retry_on_env_error?: boolean
        max_env_retries?: number
        retry_backoff_seconds?: number
        enable_self_check?: boolean
      },
    ) => http.put<BatchTask>(`/tasks/${id}/runtime-config`, payload),
    abort: (id: number) => http.post<MessageResponse>(`/tasks/${id}/abort`),
    stopPlan: (id: number) => http.post<BatchTask>(`/tasks/${id}/stop-plan`),
    retryFailed: (id: number) => http.post<MessageResponse>(`/tasks/${id}/retry-failed`),
    continueRounds: (id: number) => http.post<BatchTask>(`/tasks/${id}/continue-rounds`),
    resume: (id: number) => http.post<MessageResponse>(`/tasks/${id}/resume`),
    /** 批量重拉整个任务所有已结束执行的外部调用链（覆盖旧数据） */
    refreshTelemetry: (id: number) =>
      http.post<TaskTelemetryRefreshResult>(`/tasks/${id}/telemetry/refresh`),
    retryCase: (taskId: number, caseId: number) =>
      http.post<MessageResponse>(`/tasks/${taskId}/cases/${caseId}/retry`),
    retryCases: (taskId: number, caseIds: number[]) =>
      http.post<CaseRetryResult>(`/tasks/${taskId}/cases/retry`, { case_ids: caseIds }),
    retryCandidates: (taskId: number) =>
      http.get<TaskRetryCandidates>(`/tasks/${taskId}/retry-candidates`),
    metrics: (id: number) => http.get<TaskMetrics>(`/tasks/${id}/metrics`),
    multiTurnAnalytics: (id: number) =>
      http.get<TaskMultiTurnAnalytics>(`/tasks/${id}/multi-turn-analytics`),
    runs: (id: number, query?: { page?: number; page_size?: number }) =>
      http.get<TaskRunsPage>(`/tasks/${id}/runs`, query),
    executions: (
      id: number,
      query?: {
        status?: string
        keyword?: string
        owner?: string
        mark_status?: 'MARKED' | 'UNMARKED'
        min_score?: number
        max_score?: number
        sort?: 'score_desc' | 'score_asc' | 'latency_desc' | 'latency_asc'
        latest_per_case?: boolean
        page?: number
        page_size?: number
      },
    ) => http.get<Page<CaseExecutionItem>>(`/tasks/${id}/executions`, query),
    triageSummary: (
      id: number,
      query?: {
        range?: '24h' | '7d' | '30d'
        since?: string
        until?: string
        environment_id?: number
      },
    ) => http.get<TriageSummary>(`/tasks/${id}/triage/summary`, query),
    triageItems: (
      id: number,
      query?: {
        scope?: 'queue' | 'actionable'
        stage?: string
        assignee?: string
        issue_type?: string
        issue_type_unset?: boolean
        error_code?: string
        tag?: string
        tag_unset?: boolean
        priority?: string
        keyword?: string
        mine?: boolean
        range?: '24h' | '7d' | '30d'
        since?: string
        until?: string
        page?: number
        page_size?: number
        environment_id?: number
      },
    ) => http.get<Page<TriageItem>>(`/tasks/${id}/triage/items`, query),
    triageUpdate: (id: number, executionId: number, payload: TriageUpdatePayload) =>
      http.patch<TriageItem>(`/tasks/${id}/triage/items/${executionId}`, payload),
    triageBulk: (id: number, payload: TriageBulkPayload) =>
      http.post<TriageBulkResult>(`/tasks/${id}/triage/bulk`, payload),
    triageAssignees: (id: number) =>
      http.get<TriageAssignee[]>(`/tasks/${id}/triage/assignees`),
    triageEvents: (
      id: number,
      executionId: number,
      query?: {
        environment_id?: number
        range?: string
        since?: string
        until?: string
      },
    ) => http.get<TriageEvent[]>(`/tasks/${id}/triage/items/${executionId}/events`, query),
    triageClusters: (
      id: number,
      query?: {
        range?: '24h' | '7d' | '30d'
        since?: string
        until?: string
        environment_id?: number
      },
    ) => http.get<TriageCluster[]>(`/tasks/${id}/triage/clusters`, query),
    exportResults: (
      id: number,
      latestPerCase: boolean,
      filename: string,
      format: 'xlsx' | 'jsonl' = 'xlsx',
      includeRaw = false,
    ) =>
      downloadFile(`/tasks/${id}/export`, filename, {
        latest_per_case: latestPerCase,
        format,
        include_raw: includeRaw,
      }),
    /** 计划多轮次报表：id 可为计划根或任意子批次，后端自动解析到所属计划。 */
    exportRounds: (
      id: number,
      filename: string,
      options: {
        format?: 'xlsx' | 'jsonl'
        round_scope?: 'latest' | 'all'
        include_raw?: boolean
        include_attempts?: boolean
      } = {},
    ) =>
      downloadFile(`/tasks/${id}/export/rounds`, filename, {
        format: options.format ?? 'xlsx',
        round_scope: options.round_scope ?? 'latest',
        include_raw: options.include_raw ?? false,
        include_attempts: options.include_attempts ?? false,
      }),
  },

  // ---------------------------------------------------------------- 执行追踪
  executions: {
    list: (query?: {
      case_id?: number
      task_id?: number
      status?: string
      source?: string
      pass_flag?: boolean
      hours?: number
      page?: number
      page_size?: number
    }, signal?: AbortSignal) => http.get<Page<ExecutionListItem>>('/executions', query, signal),
    passRate: (hours = 24) =>
      http.get<ExecutionPassRate>('/executions/pass-rate', { hours }),
    summary: (query?: { hours?: number; days?: number }) =>
      http.get<ExecutionSummary>('/executions/summary', query),
    environmentSummary: (query?: { days?: number }) =>
      http.get<ExecutionEnvironmentSummary>('/executions/environment-summary', query),
    get: (id: number, signal?: AbortSignal) => http.get<ExecutionDetail>(`/executions/${id}`, undefined, signal),
    annotate: (id: number, payload: ExecutionAnnotationPayload) =>
      http.patch<ExecutionDetail>(`/executions/${id}/annotation`, payload),
    raw: (id: number) => http.get<RawExecution>(`/executions/${id}/raw`),
    refreshTelemetry: (id: number) =>
      http.post<{
        execution_id: number
        telemetry_status: string
        telemetry_attempts: number
        telemetry_next_retry_at: string | null
        message: string
      }>(`/executions/${id}/telemetry/refresh`),
  },

  // ---------------------------------------------------------------- 运营：候选池
  candidates: {
    list: (query?: {
      status?: CandidateStatus | string
      source?: CandidateSource | string
      keyword?: string
      page?: number
      page_size?: number
    }) => http.get<Page<CaseCandidate>>('/candidates', query),
    get: (id: number) => http.get<CaseCandidate>(`/candidates/${id}`),
    create: (payload: {
      source?: CandidateSource
      raw_question: string
      context?: Record<string, unknown> | null
      trace_uid?: string | null
      environment_id?: number | null
      draft?: Record<string, unknown> | null
      note?: string | null
    }) => http.post<CaseCandidate>('/candidates', payload),
    update: (
      id: number,
      payload: {
        status?: CandidateStatus
        note?: string | null
        draft?: Record<string, unknown> | null
      },
    ) => http.patch<CaseCandidate>(`/candidates/${id}`, payload),
    reject: (id: number, note?: string) =>
      http.post<CaseCandidate>(`/candidates/${id}/reject`, undefined, { note }),
    promote: (
      id: number,
      payload?: { code?: string | null; name?: string | null; case?: Record<string, unknown> | null },
    ) => http.post<CandidatePromoteResult>(`/candidates/${id}/promote`, payload ?? {}),
  },

  // ---------------------------------------------------------------- 运营：判分器自检
  grader: {
    mutants: () => http.get<{ mutants: string[] }>('/grader/mutants'),
    runEvals: (payload?: {
      snapshot?: Record<string, unknown> | null
      correct_answer?: string | null
      dataset_version?: string | null
    }) => http.post<GraderEval>('/grader/evals/run', payload ?? {}),
    evals: (query?: { grader_version?: string; page?: number; page_size?: number }) =>
      http.get<Page<GraderEval>>('/grader/evals', query),
  },

  // ---------------------------------------------------------------- 运营：业务口径
  calibers: {
    list: (query?: { keyword?: string; page?: number; page_size?: number }) =>
      http.get<Page<Caliber>>('/calibers', query),
    get: (id: number) => http.get<Caliber>(`/calibers/${id}`),
    create: (payload: {
      key: string
      name: string
      definition?: string | null
      canonical_source?: string
      owner?: string | null
      scope?: AssetScope
    }) => http.post<Caliber>('/calibers', payload),
    update: (
      id: number,
      payload: {
        name?: string
        definition?: string | null
        canonical_source?: string
        owner?: string | null
        scope?: AssetScope
      },
    ) => http.put<Caliber>(`/calibers/${id}`, payload),
    remove: (id: number) => http.delete<MessageResponse>(`/calibers/${id}`),
  },

  // ---------------------------------------------------------------- 运营：数据源
  dataSources: {
    list: (query?: {
      kind?: DataSourceKind | string
      is_active?: boolean
      page?: number
      page_size?: number
    }) => http.get<Page<DataSource>>('/data-sources', query),
    get: (id: number) => http.get<DataSource>(`/data-sources/${id}`),
    create: (payload: {
      code: string
      name: string
      kind?: DataSourceKind
      endpoint_url?: string | null
      description?: string | null
      auth_config?: Record<string, unknown> | null
      timeout_seconds?: number
      max_rows?: number
      tool_version?: string | null
      is_active?: boolean
      scope?: AssetScope
    }) => http.post<DataSource>('/data-sources', payload),
    update: (
      id: number,
      payload: Partial<{
        name: string
        kind: DataSourceKind
        endpoint_url: string | null
        description: string | null
        auth_config: Record<string, unknown> | null
        timeout_seconds: number
        max_rows: number
        tool_version: string | null
        is_active: boolean
        scope: AssetScope
      }>,
    ) => http.put<DataSource>(`/data-sources/${id}`, payload),
    remove: (id: number) => http.delete<MessageResponse>(`/data-sources/${id}`),
    probe: (id: number, payload?: { environment_id?: number | null }) =>
      http.post<ProbeResult>(`/data-sources/${id}/probe`, payload ?? {}),
  },

  // ---------------------------------------------------------------- 运营：取数能力
  capabilities: {
    list: (query?: {
      status?: string
      is_active?: boolean
      keyword?: string
      page?: number
      page_size?: number
    }) => http.get<Page<Capability>>('/capabilities', query),
    get: (id: number) => http.get<Capability>(`/capabilities/${id}`),
    create: (payload: {
      key: string
      name: string
      kind?: 'CYPHER' | 'SQL' | 'API'
      description?: string | null
      source_id?: number | null
      query_text?: string | null
      params_schema?: Array<Record<string, unknown>> | null
      param_binding?: Record<string, string> | null
      intent_patterns?: string[] | null
      lookup_queries?: Record<string, string> | null
      scope?: AssetScope
    }) => http.post<Capability>('/capabilities', payload),
    update: (
      id: number,
      payload: Partial<{
        name: string
        kind: 'CYPHER' | 'SQL' | 'API'
        description: string | null
        source_id: number | null
        query_text: string | null
        params_schema: Array<Record<string, unknown>> | null
        param_binding: Record<string, string> | null
        intent_patterns: string[] | null
        lookup_queries: Record<string, string> | null
        status: 'DRAFT' | 'CERTIFIED' | 'DEPRECATED'
        is_active: boolean
        scope: AssetScope
      }>,
    ) => http.put<Capability>(`/capabilities/${id}`, payload),
    remove: (id: number) => http.delete<MessageResponse>(`/capabilities/${id}`),
    evidence: (
      id: number,
      payload: {
        case_id: number
        environment_id?: number | null
        params?: Record<string, unknown>
        context?: Record<string, unknown>
        fact_ids?: string[]
        session_id?: string | null
        max_rows?: number | null
        timeout_seconds?: number | null
      },
    ) => http.post<CapabilityExecuteResult>(`/capabilities/${id}/evidence`, payload),
    goldQueries: (query?: {
      case_id?: number
      capability_id?: number
      page?: number
      page_size?: number
    }) => http.get<Page<GoldQuery>>('/gold-queries', query),
  },

  // ---------------------------------------------------------------- 运营：统计
  stats: {
    /** 时间窗参数：不传时后端默认只统计近 30 天（stats_default_window_days）。 */
    overview: (query?: { since?: string; until?: string; all_time?: boolean }, signal?: AbortSignal) =>
      http.get<FactStatsOverview>('/stats/overview', query, signal),
    facts: (query?: { case_id?: number; since?: string; until?: string; all_time?: boolean }) =>
      http.get<FactStatItem[]>('/stats/facts', query),
    datasets: () => http.get<DatasetStatItem[]>('/stats/datasets'),
    ownerAnalysis: (query?: { days?: number }) =>
      http.get<ProjectOwnerAnalysisProgress>('/stats/owner-analysis', query),
    batchFailures: (
      query?: {
        range?: '24h' | '7d' | '30d'
        environment_id?: number
        issue_type?: string
        keyword?: string
      },
      signal?: AbortSignal,
    ) => http.get<BatchFailureAnalytics>('/stats/batch-failures', query, signal),
  },

  // ---------------------------------------------------------------- 数据治理
  maintenance: {
    retention: () => http.get<MaintenanceRetentionPolicy>('/maintenance/retention'),
    previewCleanup: () => http.post<MaintenanceCleanupPreview>('/maintenance/cleanup/preview'),
    runCleanup: (payload: { dry_run?: boolean; categories?: string[] | null }) =>
      http.post<MaintenanceCleanupResult>('/maintenance/cleanup/run', payload),
    runs: (limit = 20) => http.get<MaintenanceRunItem[]>('/maintenance/runs', { limit }),
  },

  // ---------------------------------------------------------------- Phase 3 运维
  ops: {
    workers: () => http.get<import('../types').WorkerPoolSummary>('/ops/workers'),
    drainWorker: (workerId: string) =>
      http.post(`/ops/workers/${encodeURIComponent(workerId)}/drain`),
    drainOld: (keepVersion: string) =>
      http.post('/ops/workers/drain-old', { keep_version: keepVersion }),
    health: () =>
      http.get<{
        status: string
        app?: string
        version?: string
        env?: string
        role?: string
        db: string
        db_error?: string | null
        redis: string
        redis_mode?: string
        inline_worker?: boolean
        log_level?: string
        log_files?: number
        event_bus?: { remote_enabled?: boolean }
        cache?: Record<string, unknown>
      }>('/ops/health'),
    logStats: () =>
      http.get<{
        enabled?: boolean
        log_dir?: string
        total_files?: number
        total_bytes?: number
        compressed_files?: number
        active_log_paths?: string[]
        [key: string]: unknown
      }>('/ops/logs/stats'),
    cleanupLogs: (payload?: { dry_run?: boolean }) =>
      http.post<Record<string, unknown>>('/ops/logs/cleanup', payload ?? {}),
    runPlatformCleanup: (payload?: { dry_run?: boolean; categories?: string[] | null }) =>
      http.post<{ run_id: number; status: string; message: string }>(
        '/ops/maintenance/cleanup/run',
        payload ?? {},
      ),
    storageSummary: () =>
      http.get<{
        items: Array<{
          project_id: number
          project_code: string
          domain_code: string
          stage: string
          trace_retention_days: number
          files: number
          size_bytes: number
        }>
        total_files: number
        total_size_bytes: number
      }>('/ops/storage-summary'),
  },
}

export type {
  JudgeStrategy,
  TemplateStrategy,
}

// ------------------------------------------------------------------ 工作空间
export const workspaceApi = {
  my: (includeInactive = false) =>
    http.get<import('../types').WorkspaceTree>('/workspaces/my', { include_inactive: includeInactive }),
  createDomain: (payload: {
    code: string
    name: string
    description?: string
    provision_default_projects?: boolean
  }) => http.post('/workspaces/domains', payload),
  updateDomain: (domainId: number, payload: Record<string, unknown>) =>
    http.patch(`/workspaces/domains/${domainId}`, payload),
  listProjects: () => http.get<import('../types').WorkspaceProject[]>('/workspaces/projects'),
  createProject: (payload: {
    domain_id: number
    code: string
    name: string
    stage: 'DEV' | 'QA'
    description?: string
  }) => http.post('/workspaces/projects', payload),
  updateProject: (projectId: number, payload: Record<string, unknown>) =>
    http.patch(`/workspaces/projects/${projectId}`, payload),
  members: (projectId: number) =>
    http.get<import('../types').ProjectMemberItem[]>(`/workspaces/projects/${projectId}/members`),
  addMember: (projectId: number, payload: { user_id: number; role_code: string }) =>
    http.post(`/workspaces/projects/${projectId}/members`, payload),
  updateMember: (projectId: number, memberId: number, roleCode: string) =>
    http.patch(`/workspaces/projects/${projectId}/members/${memberId}`, { role_code: roleCode }),
  removeMember: (projectId: number, memberId: number) =>
    http.delete(`/workspaces/projects/${projectId}/members/${memberId}`),
  tokens: (projectId: number) =>
    http.get<import('../types').ProjectTokenItem[]>(`/workspaces/projects/${projectId}/tokens`),
  createToken: (projectId: number, payload: { name: string; scopes: string[]; expires_in_days?: number }) =>
    http.post(`/workspaces/projects/${projectId}/tokens`, payload),
  revokeToken: (projectId: number, tokenId: number) =>
    http.delete(`/workspaces/projects/${projectId}/tokens/${tokenId}`),
}
