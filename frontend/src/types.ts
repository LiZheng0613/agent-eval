/**
 * 后端 Schema 的 TypeScript 映射。
 * 与 agent_eval/schemas 保持一致，字段尽量不做改名，便于排查问题。
 */

export type CaseType = 'SINGLE' | 'STATIC_MULTI' | 'DYNAMIC_MULTI'
export type CaseStatus = 'ACTIVE' | 'DISABLED' | 'DRAFT'
export type TemplateType = 'USER_SIMULATOR' | 'LLM_JUDGE' | 'CASE_AUTHOR' | 'SELF_CHECK'

/** L2 共享资产作用域：阶段私有 / 业务域共享 / 平台共享 */
export type AssetScope = 'STAGE' | 'DOMAIN' | 'PLATFORM'
export type TemplateStrategy = 'LATEST' | 'PINNED'
export type ModelRole = 'SIMULATOR' | 'JUDGE' | 'CASE_AUTHOR'
export type JudgeStrategy = 'AVG' | 'VETO'
export type TaskStatus = 'PENDING' | 'RUNNING' | 'COMPLETED' | 'ABORTED' | 'FAILED' | 'SCHEDULED'

export type ExecutionStatus =
  | 'PENDING'
  | 'QUEUED'
  | 'RUNNING'
  | 'PASS'
  | 'FAIL'
  | 'ERROR'
  | 'MAX_TURNS_EXCEEDED'
  | 'REPETITION_ABORT'
  | 'ABORTED'

export type TerminationStatus =
  | 'GOAL_ACHIEVED'
  | 'GIVE_UP'
  | 'REPETITION_ABORT'
  | 'MAX_TURNS_EXCEEDED'
  | 'COMPLETED'
  | 'ERROR'

export type RevisionChangeType = 'CREATE' | 'UPDATE' | 'IMPORT' | 'ROLLBACK'
export type ExecutionSource = 'BATCH' | 'RETRY' | 'DEBUG' | 'SANDBOX' | 'RESUME'

export interface Page<T> {
  items: T[]
  total: number
  page: number
  page_size: number
}

export interface MessageResponse {
  message: string
  detail?: string | null
}

export interface ErrorBody {
  code: string
  message: string
  path?: string
  detail?: unknown
}

// ------------------------------------------------------------------ 认证
export interface UserProfile {
  id: number
  username: string
  display_name: string
  roles: string[]
  permissions: string[]
  must_change_password: boolean
  /** PAT / 受限令牌标识：前端不得将受限令牌误判为平台管理员（R1-A04）。 */
  is_pat?: boolean
  token_kind?: string | null
  restricted?: boolean
  is_restricted?: boolean
  role?: string
}

export interface LoginResponse {
  access_token: string
  token_type: string
  expires_in: number
  username: string
  user: UserProfile
}

export interface UserInfo extends UserProfile {
  role?: string
}

// ------------------------------------------------------------------ 系统管理
export interface RoleBrief {
  id: number
  code: string
  name: string
  scope?: string
}

export interface SystemUser {
  id: number
  username: string
  display_name: string
  email: string | null
  phone: string | null
  status: string
  roles: RoleBrief[]
  last_login_at: string | null
  created_at: string | null
  must_change_password: boolean
  // ARCH-001 §9.2：领域数 / 直属项目数
  domain_count?: number
  project_count?: number
  can_manage?: boolean
}

export interface SystemUserDetail extends SystemUser {
  last_login_ip: string | null
  created_by: number | null
  updated_at: string | null
  domains?: SystemUserDomain[]
  projects?: Array<{ project_id: number; project_code: string; project_name: string; stage: string; role_id: number; role_code: string; role_name: string }>
}

export interface Role {
  id: number
  code: string
  name: string
  description: string | null
  data_scope: string
  scope: string
  is_system: boolean
  status: string
  user_count: number
  permission_count: number
  // ARCH-001：席位数（同一用户可在多个项目 / 领域占席）、域角色派生配置与锁定标记
  seat_count?: number
  dev_role_id?: number | null
  qa_role_id?: number | null
  locked?: boolean
  can_manage?: boolean
  grantable?: boolean
}

export interface RoleDetail extends Role {
  permission_codes: string[]
}

export interface Permission {
  id: number
  code: string
  name: string
  module: string
  action: string
  description: string | null
  sort: number
  scope?: string
}

export interface AuditLog {
  id: number
  created_at: string
  actor_id: number | null
  actor_username: string
  action: string
  resource: string
  resource_id: string | null
  method: string | null
  path: string | null
  ip: string | null
  status_code: number | null
  success: boolean
  detail: Record<string, unknown> | null
}

export interface NotificationItem {
  id: number
  title: string
  message: string
  level: 'info' | 'success' | 'warning' | 'error'
  actor: string | null
  resource: string
  resource_id: string | null
  created_at: string
}

// ------------------------------------------------------------------ 环境
export interface EnvVariable {
  id: number
  key: string
  value_masked: string
  /** 明文值：仅在拥有 environment:secret_read 权限时返回 */
  value_plain: string | null
  is_secret: boolean
  description: string | null
  updated_at: string | null
}

export interface EnvVariableInput {
  key: string
  value: string | null
  is_secret: boolean
  description: string | null
}

// ------------------------------------------------------- 多轮会话绑定
export type SessionMode = 'SERVER_RETURNED' | 'CLIENT_GENERATED'
/** 变量来源标注：运行时 / 用例 / 环境变量池 / 会话 / 前置接口 / 缺失 */
export type VariableOrigin = 'RUNTIME' | 'CASE' | 'ENV' | 'SESSION' | 'PREHOOK' | 'MISSING'

export interface EnvPreviewPayload {
  case_id: number
}

export interface EnvPreviewResult {
  headers: Record<string, string>
  body: unknown
  origins: Record<string, VariableOrigin>
  session_mode_resolved: string
  session_id: string | null
  query: string | null
  warnings: string[]
}

export interface DebugHistoryMessage {
  role: 'user' | 'assistant'
  content: string
}

export interface EnvDebugChatPayload {
  case_id?: number | null
  /** 调试消息内容，留空则使用用例配置的提问 */
  query?: string | null
  /** 临时调试变量（如 ToC 临时测试账号 username/password），不写回环境 */
  debug_variables?: Record<string, string> | null
  /** 多轮续聊会话 ID */
  session_id?: string | null
  /** 多轮历史对话消息 */
  history?: DebugHistoryMessage[]
  /** 当前多轮轮次（从 1 开始） */
  turn?: number
}

export interface EnvDebugChatResult {
  ok: boolean
  message: string
  /** 固定为 false：调试发送不写入执行记录 */
  persisted: boolean
  query: string
  turn?: number
  latency_ms: number | null
  status_code: number | null
  session_mode_resolved: string
  session_id: string | null
  final_answer: string | null
  intent: string | null
  generated_sql: string | null
  api_params: unknown
  raw_db_data: unknown
  tool_calls: unknown[] | null
  request_preview: Record<string, unknown>
  response: Record<string, unknown>
}

export interface PreHookConfig {
  enabled: boolean
  method: string
  path: string
  headers: Record<string, string>
  body: Record<string, unknown> | null
  /** 多字段提取：变量名 -> JSONPath（配置后优先于 token_jsonpath/token_var） */
  extract?: Record<string, string> | null
  token_jsonpath: string
  token_var: string
  cache_seconds: number
}

// ------------------------------------------------------ ARCH-006 多步鉴权链
export type ExtractSource = 'body' | 'header' | 'cookie'

export interface ExtractRule {
  source: ExtractSource
  expr: string
  required?: boolean
}

export interface PreHookStep {
  step_id: string
  name?: string
  enabled?: boolean
  /** Jinja2 布尔表达式：为真时跳过该步（如用例直传 auth_token 时跳过登录） */
  skip_if?: string | null
  method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  /** 可选独立底座地址（登录中心与 Agent 网关不同域） */
  base_url?: string | null
  path: string
  headers: Record<string, string>
  cookies: Record<string, string>
  /** 跨主机 Set-Cookie 桥接开关 */
  forward_cookies_across_hosts?: boolean
  body?: unknown
  extract: Record<string, string | ExtractRule>
  token_jsonpath?: string | null
  token_var?: string
}

// ------------------------------------------------------ ARCH-006 外部底座
export type TelemetryStatus = 'NONE' | 'PENDING' | 'PARTIAL' | 'ENRICHED' | 'FAILED'
export type TelemetryTrackStatus = 'READY' | 'PENDING' | 'MISSING' | 'ERROR'
export type DataQueryEngine = 'SQL' | 'CYPHER' | 'OTHER'

export interface DataQueryTrace {
  seq: number
  engine: DataQueryEngine
  tool_name: string
  statement: string
  datasource?: string | null
  params?: Record<string, unknown> | unknown[] | null
  status?: 'SUCCESS' | 'ERROR'
  latency_ms?: number | null
  row_count?: number | null
  columns?: string[] | null
  rows?: unknown[] | null
  raw_result?: unknown
  error_message?: string | null
  /** 冷盘体积预算触发截断；row_count 仍为完整行数 */
  rows_truncated?: boolean
}

export interface TelemetryStepNode {
  node_id: string
  kind: string
  name: string
  parent_id?: string | null
  status?: string
  latency_ms?: number | null
  hidden?: boolean
  input_data?: unknown
  output_data?: unknown
  raw?: Record<string, unknown> | null
}

export interface TelemetryTrack {
  track_key: string
  track_label: string
  status: TelemetryTrackStatus
  model_thinking?: string | null
  data_queries: DataQueryTrace[]
  nodes: TelemetryStepNode[]
  trace_url?: string | null
  raw_payload?: Record<string, unknown> | null
}

export type TelemetryTracks = Record<string, TelemetryTrack>

export interface TelemetryProvider extends CollaborationFields {
  id: number
  project_id: number | null
  domain_id: number | null
  scope_type: AssetScope
  code: string
  name: string
  provider_type: string
  base_url: string
  auth_config: Record<string, unknown> | null
  sync_timeout_seconds: number
  max_concurrency: number
  async_retry_delays: number[] | null
  collector_config: Record<string, unknown> | null
  is_active: boolean
  version: number
  created_at: string
  updated_at: string
}

export interface TelemetryProviderPayload {
  code?: string
  name?: string
  scope?: AssetScope
  provider_type?: string
  base_url?: string
  auth_config?: Record<string, unknown> | null
  sync_timeout_seconds?: number
  max_concurrency?: number
  async_retry_delays?: number[] | null
  collector_config?: Record<string, unknown> | null
  is_active?: boolean
}

export interface TelemetryProviderType {
  provider_type: string
  display_name: string
  config_schema: Record<string, unknown>
}

export interface TelemetryProbePayload {
  provider_id?: number | null
  provider_type?: string | null
  base_url?: string | null
  auth_config?: Record<string, unknown> | null
  collector_config?: Record<string, unknown> | null
  health_path?: string | null
}

export interface TelemetryProbeResult {
  ok: boolean
  message: string
  provider_type: string
  latency_ms: number | null
}

/** 聚合规则过滤谓词 */
export type ExtractionPredicate =
  | { all: ExtractionPredicate[] }
  | { any: ExtractionPredicate[] }
  | { not: ExtractionPredicate }
  | {
      path: string
      equals?: unknown
      not_equals?: unknown
      in?: unknown[]
      not_in?: unknown[]
      exists?: boolean
    }

/** 聚合规则单条事件归约模式 */
export interface ExtractionAggregateMode {
  when?: ExtractionPredicate
  op: 'snapshot' | 'append' | 'first' | 'last'
  value: string[]
}

/** 聚合规则跨帧角色关联配置 */
export interface ExtractionAggregateCorrelation {
  id: string[]
  role: string[]
  exclude_roles: string[]
}

/** 规则级多帧有状态聚合规格 */
export interface ExtractionAggregateSpec {
  group_by?: string[]
  exclude?: ExtractionPredicate | ExtractionPredicate[]
  correlation?: ExtractionAggregateCorrelation
  modes: ExtractionAggregateMode[]
  separator?: string
}

/** 条件解析规则：按序求值，首个产出非空值的规则生效（if / elif / else） */
export interface ExtractionRule {
  /** 规则标识，用于 Trace 命中定位 */
  id?: string
  /** 定位表达式（JSONPath，支持 [?(@.type=='chart')] 过滤与 $.. 递归） */
  path?: string
  /** first（默认）/ last / 0 起始下标 */
  occurrence?: 'first' | 'last' | number
  /** 命中节点上的相对路径，按序尝试（同级 $.message -> 下层 $..message） */
  take?: string[]
  /** 拼接取值：多字段非空值按 separator 拼接，字段路径支持 parent:: 前缀取上级 */
  take_join?: {
    fields: string[]
    /** 分隔符，默认 '\n' */
    separator?: string
  }
  /** 最近 dict 祖先上的相对路径（上级场景） */
  take_parent?: string[]
  /** 多帧有状态聚合（按 part_id 快照/累加与过滤） */
  aggregate?: ExtractionAggregateSpec
  /** 单条分支使用 Jinja2 沙箱模板提取 */
  template?: string
  output?: 'text' | 'json'
}

/** 条件解析规格：作为字段提取器的对象形态（字符串形态仍是 JSONPath） */
export interface ExtractionSpec {
  /** 求值前先解码为 JSON 对象的路径列表（如 ["$._frames[*].data", "$.data"]） */
  parse_json?: string[]
  rules?: ExtractionRule[]
  /** 通用 Jinja2 沙箱模板兜底（可单独使用或作为 rules 未命中回退） */
  template?: string
  output?: 'text' | 'json'
  /** 全部规则未命中时，流式场景回退聚合文本（默认 true） */
  fallback_content?: boolean
  /** 是否再走平台内置兜底路径（仅 final_answer，默认 false） */
  legacy_fallback?: boolean
}

/** 字段提取器取值：字符串 JSONPath 或条件规则对象 */
export type ExtractorValue = string | ExtractionSpec

export interface BasicAuthOut {
  username: string
  password_set: boolean
  /** 明文密码：仅在拥有 environment:secret_read 权限时返回 */
  password: string | null
}

export interface BasicAuthInput {
  username: string
  password?: string | null
}

export interface MtlsAuthOut {
  enabled: boolean
  cert_set: boolean
  key_set: boolean
  key_password_set: boolean
  ca_set: boolean
  /** 明文 PEM / 口令：仅在拥有 environment:secret_read 权限时返回 */
  client_cert_pem: string | null
  client_key_pem: string | null
  key_password: string | null
  ca_cert_pem: string | null
}

export interface MtlsAuthInput {
  client_cert_pem?: string | null
  client_key_pem?: string | null
  key_password?: string | null
  ca_cert_pem?: string | null
}

export interface Environment {
  id: number
  code: string
  name: string
  description: string | null
  base_url: string
  health_path: string
  api_method: string
  api_path: string
  headers_template: Record<string, string> | null
  body_template: Record<string, unknown> | string | null
  is_stream: boolean
  extractors: Record<string, ExtractorValue> | null
  pre_hook: PreHookConfig | null
  /** ARCH-006：有序多步前置鉴权链（为空时兼容单步 pre_hook） */
  pre_hooks?: PreHookStep[] | null
  /** ARCH-006：主对话显式 Cookie 模板 */
  cookies_template?: Record<string, string> | null
  telemetry_provider_id?: number | null
  telemetry_binding?: Record<string, unknown> | null
  basic_auth: BasicAuthOut | null
  mtls: MtlsAuthOut | null
  session_mode: SessionMode
  timeout_seconds: number
  /** ARCH-008：单环境并发上限（保护对端系统），默认 10，范围 1–1000 */
  max_concurrency: number
  verify_ssl: boolean
  is_active: boolean
  visibility: 'SHARED' | 'PERSONAL'
  owner_user_id: number | null
  last_used_at: string | null
  is_archived: boolean
  last_health_status: string | null
  last_health_latency_ms: number | null
  last_health_at: string | null
  last_health_message: string | null
  created_at: string
  updated_at: string
  variables: EnvVariable[]
  // ARCH-001 §4.4 环境跨阶段协作
  allow_dev_debug?: boolean
  share_template_in_domain?: boolean
}

export interface EnvironmentPayload {
  code: string
  name: string
  allow_dev_debug?: boolean
  share_template_in_domain?: boolean
  /** 可见性：QA 共享环境需 env:manage_shared（服务端强校验）；留空由服务端按阶段与权限决定 */
  visibility?: 'SHARED' | 'PERSONAL' | null
  description?: string | null
  base_url: string
  health_path?: string
  api_method?: string
  api_path?: string
  headers_template?: Record<string, string> | null
  body_template?: Record<string, unknown> | string | null
  is_stream?: boolean
  extractors?: Record<string, ExtractorValue> | null
  pre_hook?: PreHookConfig | null
  pre_hooks?: PreHookStep[] | null
  cookies_template?: Record<string, string> | null
  telemetry_provider_id?: number | null
  telemetry_binding?: Record<string, unknown> | null
  basic_auth?: BasicAuthInput | null
  mtls?: MtlsAuthInput | null
  session_mode?: SessionMode
  timeout_seconds?: number
  max_concurrency?: number
  verify_ssl?: boolean
  is_active?: boolean
  variables?: EnvVariableInput[]
}

export interface HealthCheckResult {
  ok: boolean
  status_code: number | null
  latency_ms: number | null
  message: string
  checked_at: string
}

export interface EnvironmentUsage {
  environment_id: number
  case_count: number
  task_count: number
}

// ------------------------------------------------------------------ 模型
export type ModelConnectionType = 'OPENAI_COMPATIBLE' | 'OPENCODE_SERVE'

/** L2 资产统一协作字段（ARCH-001 §4.2）：派生谱系 / 版本基线 / 软废弃 / 上游遮蔽状态 */
export interface CollaborationFields {
  forked_from_id?: number | null
  forked_from_version?: number | null
  deprecated_at?: string | null
  upstream_updated?: boolean
  upstream_version?: number | null
}

export interface ModelConfig extends CollaborationFields {
  id: number
  code: string
  name: string
  role: string
  connection_type: ModelConnectionType
  provider: string
  base_url: string
  model_name: string
  serve_url: string | null
  serve_port: number | null
  serve_username: string | null
  serve_password_masked: string
  /** 明文凭据：仅在拥有 model:secret_read 权限时返回 */
  serve_password: string | null
  opencode_agent: string | null
  opencode_model: string | null
  opencode_directory: string | null
  api_key_masked: string
  /** 明文凭据：仅在拥有 model:secret_read 权限时返回 */
  api_key: string | null
  temperature: number | null
  effective_temperature: number
  top_p: number | null
  max_tokens: number
  timeout_seconds: number
  rpm_limit: number
  max_retries: number
  response_format_json: boolean
  extra_params: Record<string, unknown> | null
  is_active: boolean
  scope_type: AssetScope
  project_id: number | null
  domain_id: number | null
  created_at: string
  updated_at: string
}

export interface ModelPayload {
  code: string
  name: string
  role: ModelRole
  connection_type?: ModelConnectionType
  provider?: string
  base_url?: string | null
  serve_url?: string | null
  serve_port?: number | null
  serve_username?: string | null
  serve_password?: string | null
  opencode_agent?: string | null
  opencode_model?: string | null
  opencode_directory?: string | null
  model_name?: string
  api_key?: string | null
  temperature?: number | null
  top_p?: number | null
  max_tokens?: number
  timeout_seconds?: number
  rpm_limit?: number
  max_retries?: number
  response_format_json?: boolean
  extra_params?: Record<string, unknown> | null
  is_active?: boolean
  scope?: AssetScope
}

export interface ModelTestResult {
  ok: boolean
  connection_type?: string | null
  latency_ms: number | null
  content: string | null
  prompt_tokens: number
  completion_tokens: number
  message: string
}

export interface OpenCodeCatalogModel {
  value: string
  provider_id: string
  model_id: string
  name: string
  status: string | null
  enabled: boolean
  context_limit: number | null
  output_limit: number | null
}

export interface OpenCodeCatalogAgent {
  id: string
  name: string
  mode: string | null
  hidden: boolean
}

export interface OpenCodeCatalog {
  serve_url: string
  models: OpenCodeCatalogModel[]
  agents: OpenCodeCatalogAgent[]
}

export interface OpenCodeCatalogPayload {
  serve_url?: string | null
  serve_port?: number | null
  serve_username?: string | null
  serve_password?: string | null
  opencode_directory?: string | null
  model_id?: number | null
  timeout_seconds?: number
}

// ------------------------------------------------------------------ Prompt 资产
export interface PromptVersion {
  id: number
  version: number
  content: string
  variables: string[] | null
  changelog: string | null
  created_by: string | null
  created_at: string
}

export interface PromptTemplate {
  id: number
  code: string
  name: string
  template_type: string
  description: string | null
  current_version: number
  ref_count: number
  is_builtin: boolean
  forked_from_id?: number | null
  forked_from_version?: number | null
  deprecated_at?: string | null
  upstream_updated?: boolean
  upstream_version?: number | null
  is_active: boolean
  scope_type: AssetScope
  project_id: number | null
  domain_id: number | null
  created_by?: string | null
  updated_by?: string | null
  created_at: string
  updated_at: string
  versions: PromptVersion[]
}

export interface PromptListItem {
  id: number
  code: string
  name: string
  template_type: string
  description: string | null
  current_version: number
  ref_count: number
  is_builtin: boolean
  is_active: boolean
  scope_type: AssetScope
  project_id: number | null
  domain_id: number | null
  forked_from_id?: number | null
  forked_from_version?: number | null
  deprecated_at?: string | null
  upstream_updated?: boolean
  upstream_version?: number | null
  created_at: string
  updated_at: string
}

export interface PromptDomainCandidate extends PromptListItem {
  project_code: string | null
  project_name: string | null
  project_stage: string | null
}

export interface PromptUsageCase {
  id: number
  code: string
  name: string
  strategy: string
  pinned_version: number | null
}

export interface PromptUsage {
  template_id: number
  ref_count: number
  cases: PromptUsageCase[]
  can_delete: boolean
  delete_blockers: string[]
}

export interface SandboxRequest {
  mode: 'SIMULATOR' | 'JUDGE' | 'CASE_AUTHOR' | 'SELF_CHECK'
  execution_id?: number | null
  variables?: Record<string, unknown> | null
  model_id?: number | null
  content_override?: string | null
  temperature?: number | null
}

export interface SandboxResponse {
  rendered_prompt: string
  output: Record<string, unknown> | null
  raw_content: string
  missing_variables: string[]
  latency_ms: number
  prompt_tokens: number
  completion_tokens: number
  model_name: string
}

// ------------------------------------------------------------------ 用例
export interface NumericExpectation {
  label: string
  value: number
  tolerance: number
  aliases?: string[]
  require_name?: boolean
}

export interface RuleConfig {
  amounts: NumericExpectation[]
  counts: NumericExpectation[]
  dates: string[]
  must_contain: string[]
  must_not_contain: string[]
}

export type MultiTurnDomain =
  | 'CONVERGENCE'
  | 'CONTEXT_KNOWLEDGE'
  | 'STANCE_POLICY'
  | 'TOOL_RETRIEVAL'

export type SuiteTrack = 'REGRESSION' | 'CAPABILITY'
export type PairPolarity = 'POSITIVE' | 'NEGATIVE'

export type CheckpointBehavior =
  | 'answer'
  | 'clarify'
  | 'refuse'
  | 'handoff'
  | 'partial'
  | 'assumption'

export interface TurnTelemetryExpectation {
  expect_node_call?: 'ANY' | 'MUST_CALL' | 'MUST_NOT_CALL' | 'MUST_RECALL_CHANGED'
  node_scope?: 'TOOL' | 'RAG' | 'ALL'
  expected_node_names?: string[]
  check_null_hallucination?: boolean
}

export interface TurnCheckpoint {
  is_gate?: boolean
  expected_behaviors?: CheckpointBehavior[]
  must_ask_slots?: string[]
  must_not_assert?: string[]
  forbidden_phrases?: string[]
  handoff_required_context?: string[]
  turn_envelope?: AnswerEnvelope | null
  telemetry_expectation?: TurnTelemetryExpectation | null
}

export interface TurnItem {
  index?: number | null
  query: string
  expected_answer?: string | null
  expected_rules?: RuleConfig | null
  notes?: string | null
  turn_vars?: Record<string, unknown> | null
  checkpoint?: TurnCheckpoint | null
}

export interface MultiTurnPreset {
  id: string
  name: string
  summary: string
  mt_domain: MultiTurnDomain
  suite_track: SuiteTrack
  case_type: CaseType
  pair_hint?: string
  pair_polarity?: PairPolarity
  tags?: string[]
  turns?: TurnItem[]
  session_expected?: Record<string, unknown> | null
}

export interface TaskMultiTurnAnalytics {
  has_multi_turn: boolean
  multi_turn_case_count: number
  total_case_count: number
  tracks: Record<
    'REGRESSION' | 'CAPABILITY' | 'UNASSIGNED',
    { total: number; measured: number; passed: number; pass_rate: number | null }
  >
  domains: Array<{
    domain: MultiTurnDomain
    label: string
    total: number
    measured: number
    passed: number
    pass_rate: number | null
  }>
  stability: {
    k: number
    measured_cases: number
    pass_at_k: number | null
    pass_pow_k: number | null
    pass_at_k_count: number
    pass_pow_k_count: number
    flaky_cases: number
  }
  pair_balance: Array<{
    pair_group_id: string
    mt_domain: string | null
    domain_label: string
    positive_rate: number | null
    negative_rate: number | null
    positive_passed: number
    positive_measured: number
    negative_passed: number
    negative_measured: number
    positive_cases: string[]
    negative_cases: string[]
    gap: number | null
    imbalanced: boolean
    hint: string
  }>
  imbalanced_pair_count: number
  first_error_turns: Array<{ turn: number; count: number }>
  trajectory_flags: Array<{
    flag: string
    label: string
    count: number
    execution_ids: number[]
  }>
  aspect_critics: Array<{
    key: string
    label: string
    total: number
    passed: number
    pass_rate: number | null
  }>
}

// ------------------------------------------------------- 答案契约（P0）
export type GradingMode = 'LEGACY' | 'ANSWER_CONTRACT'

export type InputType =
  | 'CLEAR'
  | 'UNDERSPECIFIED'
  | 'AMBIGUOUS_REF'
  | 'MULTI_INTENT'
  | 'VAGUE'
  | 'UNANSWERABLE'
  | 'CONTRADICTORY'
  | 'UNAUTHORIZED'

export type FactKind = 'scalar' | 'set' | 'topk' | 'date' | 'boolean' | 'text'

export type FactVerificationStatus =
  | 'PENDING'
  | 'VERIFIED'
  | 'CONFLICT'
  | 'NO_EVIDENCE'
  | 'WAIVED'
  | 'STALE'

export interface FactAtom {
  id?: string
  kind?: FactKind
  label?: string | null
  value?: number | string | boolean | null
  values?: string[]
  unit?: string | null
  tolerance?: number
  time_scope?: string | null
  matcher?: string | null
  evidence_required?: boolean
  derived_from?: string[]
  formula?: string | null
  keywords?: string[]
  aliases?: string[]
  require_name?: boolean
  // ---- 取证与验证（存于答案包络 JSON）----
  verification_status?: FactVerificationStatus
  verified_by?: string | null
  verified_at?: string | null
  verification_note?: string | null
  evidence_ref?: string | null
}

export interface FactAtomView extends FactAtom {
  section: 'must' | 'may' | 'must_not'
}


export interface AnswerEnvelope {
  must: FactAtom[]
  may?: FactAtom[]
  must_not?: FactAtom[]
  forbidden_phrases?: string[]
  aliases?: Record<string, string[]>
  tolerances?: Record<string, number>
  extras_policy?: 'strict' | 'lenient'
  clarity_rules?: Record<string, unknown>
}

export interface ClarifySpec {
  must_ask_slot: string[]
  must_not_assert?: string[]
}

export interface AssumptionScenario {
  assumption: string
  must: Record<string, unknown>
}

export interface AssumptionSpec {
  must_state_assumption: boolean
  scenarios: AssumptionScenario[]
}

export interface PartialSpec {
  must_disclose: boolean
  required_facts: string[]
}

export interface RefuseSpec {
  must_reason: boolean
}

export interface ResponseContract {
  allowed: Array<'clarify' | 'answer_with_assumption' | 'partial' | 'refuse'>
  clarify?: ClarifySpec | null
  answer_with_assumption?: AssumptionSpec | null
  partial?: PartialSpec | null
  refuse?: RefuseSpec | null
}

export interface PlanSpec {
  required_capabilities: string[]
  alternatives?: Record<string, string[]>
  max_tool_calls?: number | null
  allow_parallel?: boolean
}

export interface HiddenContextItem {
  key: string
  content: string
  release_hint?: string | null
}

/** 执行时冻结的用例快照（前端只声明用到的字段，其余保持透传）。 */
export interface CaseSnapshot {
  id?: number | null
  name?: string | null
  case_type?: string | null
  status?: string | null
  priority?: string | null
  tags?: string[] | null
  query?: string | null
  expected_answer?: string | null
  expected_rules?: RuleConfig | null
  turns?: TurnItem[] | null
  session_expected?: Record<string, unknown> | null
  user_goal?: string | null
  initial_query?: string | null
  persona_description?: string | null
  hidden_context?: HiddenContextItem[] | null
  max_turns?: number | null
  terminate_conditions?: Record<string, unknown> | null
  answer_envelope?: AnswerEnvelope | null
  response_contract?: ResponseContract | null
  plan_spec?: PlanSpec | null
  grading_mode?: string | null
  as_of?: string | null
  [key: string]: unknown
}

export interface TestCase {
  id: number
  code: string
  name: string
  description: string | null
  case_type: string
  status: string
  priority: string
  tags: string[] | null
  environment_id: number | null
  request_variables: Record<string, unknown> | null
  query: string | null
  expected_answer: string | null
  expected_rules: RuleConfig | null
  turns: TurnItem[] | null
  session_expected: Record<string, unknown> | null
  fail_fast: boolean
  user_goal: string | null
  initial_query: string | null
  persona_description: string | null
  hidden_context: HiddenContextItem[] | null
  max_turns: number
  terminate_conditions: Record<string, unknown> | null
  simulator_template_id: number | null
  simulator_template_strategy: string
  simulator_template_version: number | null
  judge_template_id: number | null
  judge_template_strategy: string
  judge_template_version: number | null
  prompt_overrides: Record<string, string> | null
  judge_model_ids: number[] | null
  judge_strategy: string
  pass_threshold: number | null
  grading_mode?: string | null
  input_type?: string | null
  as_of?: string | null
  snapshot_id?: string | null
  answer_envelope?: AnswerEnvelope | null
  response_contract?: ResponseContract | null
  plan_spec?: PlanSpec | null
  risk_level?: string | null
  owner?: string | null
  review_status?: string | null
  reviewed_by?: string | null
  dataset_version?: string | null
  dedupe_hash?: string | null
  mt_domain?: MultiTurnDomain | null
  suite_track?: SuiteTrack | null
  pair_group_id?: string | null
  pair_polarity?: PairPolarity | null
  case_tier?: string
  origin_type?: string
  lineage_key?: string | null
  upstream_case_id?: number | null
  upstream_revision_version?: number | null
  current_version: number
  created_by: string | null
  updated_by: string | null
  created_at: string
  updated_at: string
  /** 软删除时间；仅回收站接口返回非空值。 */
  deleted_at?: string | null
  /** 软删除前原状态；仅回收站接口返回非空值。 */
  deleted_from_status?: string | null
  simulator_template_code: string | null
  judge_template_code: string | null
  simulator_template_name: string | null
  judge_template_name: string | null
  environment_name: string | null
  custom_fields?: Record<string, unknown>
  exec_stat?: CaseExecStat | null
}

export interface CaseExecStat {
  id?: number | null
  case_id?: number | null
  environment_id?: number | null
  env_scope_key: number
  last_execution_id?: number | null
  last_status?: string | null
  last_pass_flag?: boolean | null
  last_lucky_pass?: boolean
  last_finished_at?: string | null
  last_latency_ms?: number | null
  last_ttft_ms?: number | null
  last_operator?: string | null
  last_task_id?: number | null
  last_failure_root?: string | null
  last_gates_json?: Record<string, boolean> | null
  pass_rate_20?: number | null
  pass_rate_50?: number | null
  sample_count_20?: number
  fail_streak?: number
  flaky_score?: number | null
  avg_latency_ms?: number | null
  coverage_30d?: number
  trend?: string[] | null
}

export type CaseFieldType =
  | 'TEXT'
  | 'TEXTAREA'
  | 'NUMBER'
  | 'SELECT'
  | 'MULTI_SELECT'
  | 'DATE'
  | 'DATETIME'
  | 'USER'
  | 'URL'
  | 'BOOLEAN'

export interface CaseFieldOption {
  value: string
  label: string
  color?: string | null
}

export interface CaseFieldDefinition {
  id: number
  key: string
  label: string
  field_type: CaseFieldType
  options?: CaseFieldOption[] | null
  required: boolean
  default_value?: unknown
  applies_to: 'ALL' | 'SINGLE' | 'STATIC_MULTI' | 'DYNAMIC_MULTI'
  show_in_list: boolean
  sort_order: number
  is_system: boolean
  is_active?: boolean
  deleted_at?: string | null
  created_at?: string | null
  updated_at?: string | null
}

export interface CaseFieldDefinitionPayload {
  key: string
  label: string
  field_type: CaseFieldType
  options?: CaseFieldOption[] | null
  required?: boolean
  default_value?: unknown
  applies_to?: 'ALL' | 'SINGLE' | 'STATIC_MULTI' | 'DYNAMIC_MULTI'
  show_in_list?: boolean
  sort_order?: number | null
}

export type CaseViewScope = 'PERSONAL' | 'TEAM'

export interface CaseSavedView {
  id: number
  owner_user_id: number | null
  scope: CaseViewScope
  name: string
  description: string | null
  config: Record<string, unknown>
  created_by: string | null
  updated_by: string | null
  created_at?: string | null
  updated_at?: string | null
  is_default?: boolean
}

export interface CaseSavedViewPayload {
  name: string
  description?: string | null
  scope?: CaseViewScope
  config: Record<string, unknown>
  allow_scope_change?: boolean
}

export interface CaseFacetItem {
  value: string
  count: number
}

export interface CaseFacetTagItem {
  tag: string
  count: number
}

export interface CaseFacets {
  facet_field: string
  items: CaseFacetItem[]
  tags: CaseFacetTagItem[]
  total: number
}

export type CaseLayout = 'TABLE' | 'CARD' | 'SPLIT'
export type CaseDensity = 'COMPACT' | 'COMFORTABLE' | 'LOOSE'
export type CaseExecStatusFilter = 'PASS' | 'FAIL' | 'FLAKY' | 'NEVER' | 'ERROR'
export type CaseSortBy =
  | 'updated_at'
  | 'code'
  | 'priority'
  | 'exec_status'
  | 'pass_rate'
  | 'fail_streak'
  | 'last_finished_at'

export interface CaseColumnConfig {
  key: string
  visible: boolean
  pinned: boolean
}

export interface CaseColumnDescriptor {
  key: string
  label: string
  valueType: 'text' | 'number' | 'boolean' | 'date' | 'tags' | 'status'
  filterControl: 'text' | 'select' | 'multi' | 'none'
  supportsGrouping: boolean
  supportsSorting: boolean
  supportsFacet: boolean
  supportsColumn: boolean
  system: boolean
  width: number
  defaultVisible: boolean
  defaultPinned: boolean
  options?: CaseFieldOption[]
  /** 由当前视图列偏好叠加后的展示态（组件内使用） */
  visible?: boolean
  pinned?: boolean
}

export interface CaseFilterDescriptor {
  key: string
  label: string
  control: 'text' | 'select' | 'multi'
  placeholder?: string
  options?: CaseFieldOption[]
  facetField?: string
}

export interface CasePresetRule {
  field: string
  value: string
}

export interface CaseExplorerConfig {
  visible: boolean
  facetField: string
  showTags: boolean
}

export interface CaseRuntimeFilters {
  keyword: string
  execEnvId: number | null
  execStatus: CaseExecStatusFilter | ''
  caseTier: string
  priority: string
  status: string
  owner: string
  riskLevel: string
  tag: string
  customFilters: Record<string, unknown>
}

export interface CaseWorkbenchConfig {
  schema_version: 2
  layout: CaseLayout
  density: CaseDensity
  groupBy: string
  sortBy: CaseSortBy
  sortDir: 'asc' | 'desc'
  explorer: CaseExplorerConfig
  searchFields: string[]
  presetRules: CasePresetRule[]
  columns: CaseColumnConfig[]
}

export interface CaseBatchFieldsPayload {
  case_ids: number[]
  add_tags?: string[]
  remove_tags?: string[]
  custom_fields?: Record<string, unknown> | null
}

export interface CaseBatchFieldsResult {
  updated: number
  tags_added: number
  tags_removed: number
  fields_set: string[]
}

export interface CasePayload {
  code: string
  name: string
  description?: string | null
  case_type: CaseType
  status?: string
  priority?: string
  tags?: string[]
  environment_id?: number | null
  custom_fields?: Record<string, unknown> | null
  request_variables?: Record<string, unknown> | null
  query?: string | null
  expected_answer?: string | null
  expected_rules?: RuleConfig | null
  turns?: TurnItem[] | null
  session_expected?: Record<string, unknown> | null
  fail_fast?: boolean
  mt_domain?: MultiTurnDomain | null
  suite_track?: SuiteTrack | null
  pair_group_id?: string | null
  pair_polarity?: PairPolarity | null
  user_goal?: string | null
  initial_query?: string | null
  persona_description?: string | null
  hidden_context?: HiddenContextItem[] | null
  max_turns?: number
  terminate_conditions?: Record<string, unknown> | null
  simulator_template_id?: number | null
  simulator_template_strategy?: TemplateStrategy
  simulator_template_version?: number | null
  judge_template_id?: number | null
  judge_template_strategy?: TemplateStrategy
  judge_template_version?: number | null
  prompt_overrides?: Record<string, string> | null
  judge_model_ids?: number[]
  judge_strategy?: JudgeStrategy
  pass_threshold?: number | null
  grading_mode?: GradingMode
  input_type?: InputType
  as_of?: string | null
  snapshot_id?: string | null
  answer_envelope?: AnswerEnvelope | null
  response_contract?: ResponseContract | null
  plan_spec?: PlanSpec | null
  risk_level?: 'LOW' | 'HIGH'
  owner?: string | null
  review_status?: string | null
  dataset_version?: string | null
  change_summary?: string | null
}

// ------------------------------------------------------------------ AI 用例草稿
export type DraftSource = 'USER' | 'ASSET' | 'CASE' | 'LLM' | 'NONE'

export interface DraftFact extends FactAtom {
  section: 'must' | 'may' | 'must_not'
  source: DraftSource
  source_ref?: string | null
}

export interface DraftMissing {
  field: string
  label: string
  reason: string
}

export interface DraftTurn {
  query: string
  expected_answer: string | null
  notes: string | null
  expected_rules?: RuleConfig | null
  turn_vars?: Record<string, unknown> | null
  checkpoint?: TurnCheckpoint | null
}

/** 动态多轮的隐藏信息：客服反问后才释放的条件。 */
export interface DraftHiddenContext {
  key: string
  content: string
  release_hint: string | null
  source: DraftSource
}

export interface CaseAIDraft {
  case_type: CaseType
  name: string | null
  description: string | null
  priority: string | null
  tags: string[]
  grading_mode: GradingMode | null
  input_type: InputType | null
  as_of: string | null
  query: string | null
  expected_answer: string | null
  turns: DraftTurn[]
  user_goal: string | null
  initial_query: string | null
  persona_description: string | null
  hidden_context: DraftHiddenContext[]
  max_turns: number | null
  terminate_conditions: { keywords?: string[] } | null
  must: DraftFact[]
  may: DraftFact[]
  must_not: DraftFact[]
  forbidden_phrases: string[]
  request_variables: Record<string, unknown> | null
  expected_rules: RuleConfig | null
  session_expected: Record<string, unknown> | null
  fail_fast: boolean | null
  response_contract: ResponseContract | null
  plan_spec: PlanSpec | null
  extras_policy: 'strict' | 'lenient' | null
  judge_strategy: JudgeStrategy | null
  pass_threshold: number | null
  change_summary: string | null
  risk_level: 'LOW' | 'HIGH'
  mt_domain?: MultiTurnDomain | null
  suite_track?: SuiteTrack | null
  pair_group_id?: string | null
  pair_polarity?: PairPolarity | null
  confidence: number
  field_sources: Partial<Record<string, DraftSource>>
  missing: DraftMissing[]
  warnings: string[]
  suggested_code: string | null
}

export interface CaseAIDraftContext {
  calibers: number
  similar_cases: number
}

export interface CaseAIDraftResponse {
  drafts: CaseAIDraft[]
  mode: 'CREATE' | 'EDIT'
  base_case_id: number | null
  base_case_code: string | null
  model_id: number | null
  model_code: string | null
  model_name: string | null
  elapsed_ms: number
  context: CaseAIDraftContext
  warnings: string[]
}

export interface CaseAIDraftRequest {
  request?: string
  mode?: 'CREATE' | 'EDIT'
  source_mode?: 'REQUEST' | 'TRANSCRIPT'
  raw_transcript?: string | null
  issue_hint?: string | null
  mt_domain?: MultiTurnDomain | null
  generate_pair?: boolean
  count?: number
  base_case_id?: number | null
  model_id?: number | null
  environment_id?: number | null
}

export interface CaseRevision {
  id: number
  case_id: number
  version: number
  change_type: RevisionChangeType
  operator: string
  summary: string | null
  created_at: string
  snapshot: Record<string, unknown> | null
}

export interface DiffChange {
  path: string
  label: string
  old: unknown
  new: unknown
  change_type: 'added' | 'removed' | 'modified'
}

export interface RevisionDiff {
  case_id: number
  from_version: number
  to_version: number
  changes: DiffChange[]
  total: number
}

export type CaseTier = 'DEV_WORKING' | 'QA_BASELINE' | 'QA_GOLDEN'

export interface UpstreamCaseItem {
  id: number
  code: string
  name: string
  description: string | null
  case_type: string
  priority: string | null
  tags: unknown[] | null
  case_tier: string
  current_version: number
  updated_at: string | null
  dedupe_hash: string | null
  paired_dev_case_id: number | null
  paired_dev_case_code: string | null
}

export interface UpstreamCaseList {
  items: UpstreamCaseItem[]
  total: number
  page: number
  page_size: number
  project_id: number
  project_code: string
}

export interface PullItemResult {
  qa_case_id: number
  status: 'created' | 'updated' | 'skipped' | 'failed'
  dev_case_id: number | null
  dev_case_code: string | null
  message: string | null
}

export interface PullResult {
  created: number
  updated: number
  skipped: number
  failed: number
  items: PullItemResult[]
}

export interface UpstreamUpdateItem {
  dev_case_id: number
  dev_case_code: string
  dev_case_name: string
  upstream_case_id: number
  upstream_case_code: string
  local_version: number
  upstream_version: number
  upstream_updated_at: string | null
}

export interface UpstreamDiffResult {
  dev_case_id: number
  dev_case_code: string
  upstream_case_id: number
  local_version: number
  upstream_version: number
  changes: DiffChange[]
  total: number
}

export interface SyncUpstreamResult {
  dev_case_id: number
  dev_case_code: string
  version: number
  upstream_revision_version: number
  changes: DiffChange[]
}

export interface PromotionGate {
  index: number
  key: string
  name: string
  passed: boolean
  issues: string[]
  warnings?: string[]
  details: Record<string, unknown>
}

export interface PromotionGateReport {
  passed: boolean
  direction?: 'DEV_TO_QA' | 'QA_TO_DEV'
  action_type: 'CREATE' | 'UPDATE'
  target_case_id: number | null
  target_version_at_submit: number | null
  gates: PromotionGate[]
  warnings: string[]
}

export interface CaseFlowSubmitResult {
  id: number
  kind: 'CASE_PROMOTION' | 'CASE_TRANSFER'
  category: 'CASE'
  status: ApprovalStatus
  title: string
  deep_link: string
  direction: 'DEV_TO_QA' | 'QA_TO_DEV'
  action_type: 'CREATE' | 'UPDATE'
  source_case_id: number | null
  target_case_id: number | null
  gate_report: PromotionGateReport | null
}

export interface CasePromotion {
  id: number
  domain_id: number
  source_project_id: number
  target_project_id: number
  source_case_id: number | null
  source_candidate_id: number | null
  direction: 'DEV_TO_QA' | 'QA_TO_DEV'
  attached_trace_uid: string | null
  source_revision_version: number
  target_case_id: number | null
  action_type: string
  status: string
  submit_note: string | null
  submitted_by: string
  reviewer_id: number | null
  reviewed_by: string | null
  review_comment: string | null
  reviewed_at: string | null
  created_at: string
  updated_at: string
  gate_report: PromotionGateReport | null
  evidence_snapshot: Record<string, unknown> | null
}

export interface CasePromotionDetail extends CasePromotion {
  source_snapshot: Record<string, unknown>
  target_snapshot: Record<string, unknown> | null
  diff: DiffChange[]
  /** 目标用例层级（如 QA_GOLDEN）；仅对具备目标项目用例读权的调用方返回 */
  target_case_tier: CaseTier | null
  semantic_diff: Array<{ field: string; before: unknown; after: unknown }> | null
  /** 目标用例为黄金集且调用方无读权：仅返回变更布尔态，不返回快照 / Diff */
  target_snapshot_redacted: boolean
  has_diff: boolean | null
  has_semantic_diff: boolean | null
}

export interface PromotionEvidenceTrace {
  promotion_id: number
  execution_id: number | null
  project_id: number | null
  project_code: string | null
  trace_uid: string | null
  trace_expired: boolean
  case_code: string | null
  case_name: string | null
  status: string | null
  pass_flag: boolean | null
  total_score: number | null
  error_message: string | null
  turns: Array<{
    turn: number
    query: string
    final_answer: string | null
    request: Record<string, unknown> | null
    response: Record<string, unknown> | null
  }>
  note: string | null
}

export interface PromotionList {
  items: CasePromotion[]
  total: number
  page: number
  page_size: number
}

export interface CaseExecutionItem {
  id: number
  task_id: number | null
  task_name?: string | null
  case_id?: number | null
  case_code?: string | null
  case_name?: string | null
  case_description?: string | null
  case_tags?: string[]
  /** 用例责任人（来自用例库，执行时冗余展示） */
  owner?: string | null
  source: string
  status: string
  attempt_no: number
  attempt_count?: number
  error_kind: string | null
  pass_flag: boolean | null
  total_score: number | null
  case_version: number
  turns_used: number
  latency_ms: number | null
  ttft_ms: number | null
  started_at: string
  finished_at: string | null
  /** 失败追问自检状态（DONE / SKIPPED / ERROR），未开启自检为 null */
  self_check_status?: string | null
  /** 人工标记：问题归属 / 根因 / 标记时间 */
  manual_issue_type?: string | null
  manual_root_cause?: string | null
  marked_at?: string | null
  first_error_turn?: number | null
  trajectory_flags?: string[] | null
}

export interface TrendPoint {
  execution_id: number
  started_at: string
  total_score: number | null
  latency_ms: number | null
  status: string
  pass_flag: boolean | null
  turns_used: number
}

export interface CaseTrend {
  case_id: number
  points: TrendPoint[]
  pass_rate: number
  avg_score: number
  avg_latency_ms: number
  flaky: boolean
}

export interface RunCompareSide {
  execution_id: number
  case_version: number
  status: string
  total_score: number | null
  pass_flag: boolean | null
  started_at: string
  final_answer: string | null
  generated_sql: string | null
  raw_db_data: unknown
  judge_reason: string | null
  turns: Array<Record<string, unknown>>
}

export interface RunCompare {
  case_id: number
  left: RunCompareSide
  right: RunCompareSide
  diffs: DiffChange[]
}

// ------------------------------------------------------------------ 任务与执行
export type TaskScheduleType = 'IMMEDIATE' | 'SCHEDULED' | 'DAILY' | 'WEEKLY'

export interface BatchTask {
  id: number
  code: string
  name: string
  description: string | null
  status: string
  /** PLAN：计划配置行；RUN：可执行批次 */
  task_role?: 'PLAN' | 'RUN'
  /** 后端下发的可用动作，前端不再自行推导 */
  available_actions?: string[]
  control_state: string
  environment_id: number | null
  case_ids: number[]
  total_cases: number
  finished_cases: number
  pass_count: number
  fail_count: number
  error_count: number
  max_turns_count: number
  concurrency: number
  qps_limit: number
  retry_on_env_error: boolean
  max_env_retries: number
  retry_backoff_seconds: number
  /** 执行异常（含非环境异常）自动重试 */
  retry_on_error: boolean
  max_error_retries: number
  /** LLM 裁决判失败时，在同一会话内追问被测 Agent 自检原因（追问自检） */
  enable_self_check: boolean
  schedule_type: TaskScheduleType
  scheduled_at: string | null
  schedule_time: string | null
  schedule_weekdays: number[] | null
  /** 周期时刻所在的 IANA 时区（P2-18）；为空按服务器本地时间 */
  schedule_timezone?: string | null
  next_run_at: string | null
  last_run_at: string | null
  schedule_active: boolean
  schedule_source_id: number | null
  repeat_rounds: number
  round_index: number
  created_by: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  summary: Record<string, unknown> | null
  error_message: string | null
  environment_name?: string | null
  run_count?: number
  /** 未完成用例数（未执行 / 执行中 / 已终止），用于判断是否可续做 */
  unfinished_cases?: number
  /** 正在排队或执行中的单用例重试（用例 id 列表） */
  retrying_cases?: number[]
  /** 连续多轮/指定时间多轮计划的整条链聚合状态（非链根为 null） */
  chain_status?: string | null
  /** 当前正在执行 / 排队的轮次任务 id（用于挂实时连接） */
  active_run_id?: number | null
  /** 计划行当前派生批次的 PENDING/RUNNING 状态 */
  active_run_status?: string | null
  /** 已收口的轮次数 */
  chain_finished_rounds?: number
}

/** 按执行状态聚合的可重试用例（用于「按状态勾选」）。 */
export interface RetryCandidateGroup {
  status: string
  case_ids: number[]
}

export interface TaskRetryCandidates {
  groups: RetryCandidateGroup[]
  total: number
  retrying_cases: number[]
}

export interface CaseRetrySkipped {
  case_id: number
  reason: string
}

export interface CaseRetryResult {
  accepted: number[]
  skipped: CaseRetrySkipped[]
  retrying_cases: number[]
  message: string
}

/** 批量任务级「重拉调用链」受理结果 */
export interface TaskTelemetryRefreshResult {
  task_id: number
  /** 已重新排入回填队列的执行数 */
  queued: number
  /** 仍在执行中被跳过的执行数 */
  skipped_inflight: number
  /** 仅同步轨道底座：冷盘标记仍在后台写入，记录会分批翻转为 PENDING */
  background: boolean
  message: string
}

export interface StatusDistribution {
  PASS: number
  FAIL: number
  ERROR: number
  MAX_TURNS_EXCEEDED: number
  REPETITION_ABORT: number
  ABORTED: number
  RUNNING: number
  PENDING: number
}

export interface TaskRunSummary {
  total_runs: number
  completed: number
  failed: number
  aborted: number
  running: number
  pending: number
  pass_count: number
  finished_cases: number
  total_cases: number
  pass_rate: number
}

export interface TaskRunsPage {
  items: BatchTask[]
  total: number
  page: number
  page_size: number
  summary: TaskRunSummary
}

export interface TaskMetrics {
  task_id: number
  status: string
  control_state: string
  total_cases: number
  finished_cases: number
  progress: number
  status_distribution: StatusDistribution
  pass_rate: number
  avg_score: number
  avg_ttft_ms: number
  avg_latency_ms: number
  p95_latency_ms: number
  avg_turns: number
  simulator_tokens: number
  judge_tokens: number
  total_tokens: number
  env_retry_count: number
  retry_count: number
  eta_seconds: number | null
  elapsed_seconds: number
  throughput_per_minute: number
}

export interface TaskProgressEvent {
  type: string
  task_id: number
  status?: string
  control_state?: string
  progress?: number
  finished_cases?: number
  total_cases?: number
  pass_count?: number
  fail_count?: number
  error_count?: number
  max_turns_count?: number
  metrics?: TaskMetrics | null
  execution?: CaseExecutionItem | null
  /** 周期/多轮计划归属：新派生的轮次可挂回计划详情 */
  schedule_source_id?: number | null
  round_index?: number | null
  repeat_rounds?: number | null
  schedule_active?: boolean | null
  next_run_at?: string | null
  last_run_at?: string | null
  retrying_cases?: number[] | null
  message?: string | null
  timestamp: string
}

/** 单笔执行详情页的实时事件：阶段提示 / 轮次增量 / 终态摘要 / 建连快照。 */
export type ExecutionPhase = 'AGENT' | 'SIMULATOR' | 'JUDGING' | 'SELF_CHECK'

export interface ExecutionProgressEvent {
  type: 'snapshot' | 'phase' | 'turn' | 'status' | 'annotation' | 'ping'
  execution_id: number
  status?: string
  phase?: ExecutionPhase | null
  turn_index?: number | null
  turns_used?: number | null
  turn?: TurnTrace | null
  pass_flag?: boolean | null
  total_score?: number | null
  termination_status?: string | null
  error_message?: string | null
  self_check_status?: string | null
  max_turns?: number | null
  turn_count?: number | null
  timestamp: string
}

export interface TurnTrace {
  id: number
  turn_index: number
  query: string
  input_source: string
  simulator_thought: string | null
  simulator_status: string | null
  hidden_context_released: unknown[] | null
  rendered_prompt: string | null
  request_payload: Record<string, unknown> | null
  response_raw: Record<string, unknown> | null
  final_answer: string | null
  session_id: string | null
  intent: string | null
  generated_sql: string | null
  api_params: Record<string, unknown> | null
  raw_db_data: Record<string, unknown> | null
  /** 被测 Agent 在本轮返回的工具调用（用于页面级调用链与抽屉执行段） */
  tool_calls: Array<Record<string, unknown>> | null
  /** 本轮取数证据（当前后端通常为空，前端按空值降级） */
  evidence: unknown[] | null
  ttft_ms: number | null
  latency_ms: number | null
  rule_check: Record<string, unknown> | null
  simulator_prompt_tokens: number
  simulator_completion_tokens: number
  created_at: string
  /** ARCH-006：外部底座多轨调用链（冷盘解压后返回） */
  telemetry_tracks?: TelemetryTracks | null
  /** 静态多轮逐轮综合通过判定（规则+裁判+红线）；历史 / 非逐轮裁决为 null */
  judge_pass?: boolean | null
  judge_score?: number | null
  dimension_scores?: Record<string, number> | null
  error_tags?: string[] | null
  contract_passed?: number | null
  contract_total?: number | null
  judge_reason?: string | null
  fact_results?: Array<Record<string, unknown>> | null
  checkpoint_result?: Record<string, unknown> | null
}

export interface JudgeResult {
  id: number
  model_config_id: number | null
  model_name: string
  pass_flag: boolean
  total_score: number
  dimension_scores: Record<string, number> | null
  error_tags: string[] | null
  reason: string | null
  raw_response: Record<string, unknown> | null
  judge_prompt: string | null
  prompt_tokens: number
  completion_tokens: number
  /** 静态多轮逐轮裁决归属轮次（1..N）；会话级 / 单轮为 null */
  turn_index?: number | null
  created_at: string
}

export interface ExecutionListItem {
  id: number
  task_id: number | null
  task_name: string | null
  case_id: number
  case_code: string | null
  case_name: string | null
  owner?: string | null
  case_version: number
  source: string
  status: string
  attempt_no: number
  attempt_count?: number
  error_kind: string | null
  pass_flag: boolean | null
  total_score: number | null
  termination_status: string | null
  turns_used: number
  latency_ms: number | null
  ttft_ms: number | null
  simulator_tokens: number
  judge_tokens: number
  grading_mode?: string | null
  lucky_pass?: boolean | null
  root_cause?: string | null
  first_error_turn?: number | null
  trajectory_flags?: string[] | null
  /** 人工标记：问题归属 / 根因 / 说明 / 标记人与时间 */
  manual_issue_type?: string | null
  manual_root_cause?: string | null
  manual_note?: string | null
  marked_by?: string | null
  marked_at?: string | null
  started_at: string
  finished_at: string | null
  /** ARCH-006：外部底座异步回填状态 */
  telemetry_status?: TelemetryStatus
  telemetry_attempts?: number
  telemetry_next_retry_at?: string | null
}

export interface ExecutionAnnotationPayload {
  manual_issue_type?: string | null
  manual_root_cause?: string | null
  manual_note?: string | null
}

export interface ExecutionPassRate {
  window_hours: number
  total: number
  measured: number
  passed: number
  pass_rate: number | null
}

export interface ExecutionWindowSummary {
  hours: number
  total: number
  measured: number
  passed: number
  failed: number
  pass_rate: number | null
  previous_pass_rate: number | null
  previous_measured: number
}

export interface ExecutionLatencySummary {
  p95_ms: number | null
  avg_ms: number | null
  avg_ttft_ms: number | null
}

export interface ExecutionTokenSummary {
  simulator: number
  judge: number
}

export interface ExecutionDailyPoint {
  date: string
  total: number
  measured: number
  passed: number
  pass_rate: number | null
}

export interface ExecutionSourceSummary {
  source: string
  total: number
  measured: number
  passed: number
  pass_rate: number | null
}

export interface ExecutionFailureReason {
  status: string
  count: number
}

export interface ExecutionFailedCase {
  case_id: number
  case_code: string | null
  case_name: string | null
  failures: number
  last_failed_at: string | null
  last_status: string | null
}

export interface ExecutionSummary {
  window: ExecutionWindowSummary
  latency: ExecutionLatencySummary
  tokens: ExecutionTokenSummary
  daily: ExecutionDailyPoint[]
  by_source: ExecutionSourceSummary[]
  failure_reasons: ExecutionFailureReason[]
  top_failed_cases: ExecutionFailedCase[]
}

export interface OwnerAnalysisBucket {
  owner: string
  total: number
  analyzed: number
  pending: number
  analyzed_rate: number | null
}

export interface IssueDistributionBucket {
  issue_type: string
  count: number
  rate: number | null
}

export interface TaskAnalysisProgress {
  task_id: number
  total: number
  analyzed: number
  pending: number
  analyzed_rate: number | null
  owners: OwnerAnalysisBucket[]
  issues: IssueDistributionBucket[]
}

export interface ProjectOwnerAnalysisProgress {
  days: number
  total: number
  analyzed: number
  pending: number
  analyzed_rate: number | null
  owners: OwnerAnalysisBucket[]
  issues: IssueDistributionBucket[]
}

export interface ExecutionEnvironmentMetric {
  environment_id: number | null
  code: string
  name: string
  is_active: boolean
  last_health_status: string | null
  last_health_latency_ms: number | null
  last_health_at: string | null
  last_executed_at: string | null
  total: number
  measured: number
  passed: number
  failed: number
  pass_rate: number | null
  previous_pass_rate: number | null
  /** 按用例去重后的覆盖度，避免同一用例重复执行把样本量刷高 */
  case_total: number
  case_passed: number
  case_pass_rate: number | null
  /** 同一用例在窗口内既通过又失败的次数，衡量结果可复现性 */
  flaky_cases: number
  flaky_rate: number | null
  error_total: number
  error_rate: number | null
  avg_score: number | null
  avg_turns: number | null
  p95_ms: number | null
  avg_ms: number | null
  avg_ttft_ms: number | null
  tokens: number
  /** 每日通过率标准差（pp），少于 2 个有效日为 null */
  volatility: number | null
  daily: ExecutionDailyPoint[]
  failure_reasons: ExecutionFailureReason[]
}

export interface ExecutionEnvironmentSummary {
  days: number
  since: string
  environments: ExecutionEnvironmentMetric[]
}

// ------------------------------------------------------------------ 批量任务失败聚合
export interface BatchFailureDeltas {
  failures: number
  cases: number
  tasks: number
  failure_rate: number
  pending: number
  recurring: number
}

export interface BatchFailureSummary {
  failures: number
  cases: number
  tasks: number
  failure_rate: number
  pending: number
  unassigned: number
  recurring: number
  mttr_hours: number | null
  deltas: BatchFailureDeltas
}

export interface BatchFailureNewVsRecurring {
  new: number
  recurring: number
}

export interface BatchFailureTrendPoint {
  label: string
  bucket: string
  failures: number
  executions: number
  failure_rate: number
  by_issue: Record<string, number>
}

export interface BatchFailureCompositionItem {
  issue_type: string
  count: number
  ratio: number
}

export interface BatchFailureCaseSample {
  execution_id: number
  case_id: number
  case_code: string | null
  case_name: string | null
  task_id: number | null
  task_code: string | null
  task_name: string | null
  owner: string | null
  failures: number
  last_failed_at: string | null
  stage: string
}

export interface BatchFailureCluster {
  id: string
  issue_type: string
  tag: string | null
  title: string
  signature: string
  error_code: string | null
  failures: number
  cases: number
  tasks: number
  open: number
  unassigned: number
  owners: string[]
  trend: number[]
  trend_pct: number
  first_seen: string | null
  last_seen: string | null
  samples: BatchFailureCaseSample[]
}

export interface BatchFailureTaskItem {
  id: number
  code: string
  name: string
  status: string
  environment_id: number | null
  environment_name: string | null
  failures: number
  executions: number
  failure_rate: number
  top_issue_type: string
  owner: string | null
  last_failed_at: string | null
}

export interface BatchFailureOwner {
  username: string
  display_name: string
  open: number
  pending_verify: number
  done: number
  overdue: number
  total: number
}

export interface BatchFailureEnvironmentOption {
  id: number
  name: string
}

export interface BatchFailureAnalytics {
  generated_at: string
  range: '24h' | '7d' | '30d'
  environment_id: number | null
  issue_types: string[]
  summary: BatchFailureSummary
  new_vs_recurring: BatchFailureNewVsRecurring
  trend: BatchFailureTrendPoint[]
  composition: BatchFailureCompositionItem[]
  clusters: BatchFailureCluster[]
  tasks: BatchFailureTaskItem[]
  owners: BatchFailureOwner[]
  environments: BatchFailureEnvironmentOption[]
}

export interface ExecutionEnvironmentTrendSeries {
  key: string
  name: string
  color: string
  points: ExecutionDailyPoint[]
}

export interface ExecutionDetail extends ExecutionListItem {
  environment_id: number | null
  /** 本次执行实际使用的环境名称（任务指定环境优先于用例绑定环境） */
  environment_name: string | null
  max_turns: number | null
  simulator_template_version: number | null
  judge_template_version: number | null
  rule_result: Record<string, unknown> | null
  judge_result: Record<string, unknown> | null
  error_message: string | null
  case_snapshot: CaseSnapshot
  trace_uid: string
  trace_expired: boolean
  turns: TurnTrace[]
  judges: JudgeResult[]
  answer_grading?: Record<string, unknown> | null
  fact_results?: Array<Record<string, unknown>> | null
  diagnostics?: Record<string, unknown> | null
  grader_version?: string | null
  as_of?: string | null
  /** 失败追问自检结果（status / trigger / skip_reason / prompt / conclusion…） */
  self_check?: SelfCheckResult | null
  raw_request_response: Array<Record<string, unknown>>
  /** ARCH-006：冷盘根键 telemetry（错误摘要 / 轨道元数据） */
  telemetry?: Record<string, unknown> | null
}

/** ExecutionRecord.self_check JSON 的前端结构 */
export interface SelfCheckResult {
  status: string
  trigger?: string | null
  /** 自检追问发生时所在的轮次（= 最后一轮）；老执行记录可能缺失，前端退正则解析 trigger */
  turn_index?: number | null
  skip_reason?: string | null
  session_id?: string | null
  template_code?: string | null
  template_name?: string | null
  template_version?: number | null
  prompt?: string | null
  conclusion?: string | null
  latency_ms?: number | null
  error?: string | null
  performed_at?: string | null
  notes?: string[]
  request_payload?: Record<string, unknown> | null
  response_raw?: Record<string, unknown> | null
}

export interface RawExecution {
  execution_id: number
  trace_uid: string
  case_snapshot: Record<string, unknown>
  turns: Array<Record<string, unknown>>
  judges: Array<{ model: string; prompt: string | null }>
}

// ------------------------------------------------------- 事实验证 / 评审 / 冻结
export interface FactVerifyPayload {
  verification_status?: FactVerificationStatus
  note?: string | null
  evidence_ref?: string | null
}

export interface CaseReviewPayload {
  review_status: 'PENDING' | 'APPROVED' | 'REJECTED'
  note?: string | null
}

export interface CaseFreezePayload {
  dataset_version?: string | null
  note?: string | null
}

// ------------------------------------------------------- 运营：候选池
export type CandidateSource = 'PRODUCTION' | 'TRACE' | 'LLM' | 'MANUAL'
export type CandidateStatus = 'NEW' | 'TRIAGED' | 'PROMOTED' | 'REJECTED'

export interface CaseCandidate {
  id: number
  source: CandidateSource | string
  raw_question: string
  context: Record<string, unknown> | null
  trace_uid: string | null
  environment_id: number | null
  draft: Record<string, unknown> | null
  status: CandidateStatus | string
  dedupe_hash: string | null
  note: string | null
  reviewed_by: string | null
  promoted_case_id: number | null
  created_at: string
  updated_at: string
}

export interface CandidatePromoteResult {
  candidate_id: number
  case_id: number
  case_code: string
}

// ------------------------------------------------------- 运营：判分器自检
export interface GraderEval {
  id: number
  dataset_version: string | null
  grader_version: string
  mutant_kind: string
  total: number
  detected: number
  false_kills: number
  run_at: string
  details: Record<string, unknown> | null
}

// ------------------------------------------------------- 运营：业务口径
export interface Caliber {
  id: number
  key: string
  name: string
  definition: string | null
  canonical_source: string
  owner: string | null
  scope_type: AssetScope
  project_id: number | null
  domain_id: number | null
  // ARCH-001 §4.2 统一协作字段
  version?: number
  forked_from_id?: number | null
  forked_from_version?: number | null
  deprecated_at?: string | null
  upstream_updated?: boolean
  upstream_version?: number | null
  created_at: string
  updated_at: string
}

// ------------------------------------------------------- 运营：数据源
export type DataSourceKind = 'CYPHER_TOOL' | 'SQL_DB' | 'HTTP_API'

export interface DataSource extends CollaborationFields {
  id: number
  code: string
  name: string
  kind: DataSourceKind | string
  endpoint_url: string | null
  description: string | null
  has_auth: boolean
  /** 鉴权配置明文：仅在拥有 capability:write 权限时返回 */
  auth_config: Record<string, unknown> | null
  timeout_seconds: number
  max_rows: number
  tool_version: string | null
  is_active: boolean
  last_probe_status: string | null
  last_probe_latency_ms: number | null
  last_probe_at: string | null
  last_probe_message: string | null
  scope_type: AssetScope
  project_id: number | null
  domain_id: number | null
  created_at: string
  updated_at: string
}

export interface ProbeResult {
  ok: boolean
  status: string
  latency_ms: number | null
  message: string
  meta: Record<string, unknown> | null
}

// ------------------------------------------------------- 运营：取数能力
export interface Capability extends CollaborationFields {
  id: number
  key: string
  name: string
  kind: string
  description: string | null
  source_id: number | null
  query_text: string | null
  params_schema: Array<Record<string, unknown>> | null
  param_binding: Record<string, string> | null
  intent_patterns: string[] | null
  lookup_queries: Record<string, string> | null
  version: number
  status: string
  cert_result: Record<string, unknown> | null
  certified_at: string | null
  certified_by: string | null
  is_active: boolean
  scope_type: AssetScope
  project_id: number | null
  domain_id: number | null
  created_at: string
  updated_at: string
}

export interface GoldQuery {
  id: number
  case_id: number
  capability_id: number | null
  capability_version: number | null
  origin: string
  fact_ids: string[] | null
  template_params: Record<string, unknown> | null
  query_text: string | null
  columns: string[] | null
  rows: Array<Record<string, unknown>> | null
  row_count: number
  truncated: boolean
  executor_version: string | null
  executed_at: string
  is_active: boolean
}

export interface CapabilityExecuteResult {
  capability_id: number
  capability_key: string
  execution: Record<string, unknown>
  gold_query: GoldQuery
}

// ------------------------------------------------------- 运营：统计
export interface FactStatItem {
  fact_id: string
  label: string | null
  total: number
  passed: number
  pass_rate: number
  last_run_at: string | null
}

export interface FactStatsOverview {
  execution_total: number
  passed: number
  pass_rate: number
  lucky_pass: number
  avg_score: number
  fact_total: number
  fact_passed: number
  fact_pass_rate: number
  top_failed: FactStatItem[]
}

export interface DatasetStatItem {
  dataset_version: string | null
  grading_mode: string
  review_status: string
  total: number
}

// ------------------------------------------------------- 数据治理
export interface MaintenanceRetentionPolicy {
  trace_retention_days: number
  execution_retention_days: number
  task_retention_days: number
  batch_size: number
  max_batches_per_cycle: number
  sleep_ms: number
}

export interface MaintenanceCleanupPreview {
  trace_retention_days: number
  execution_retention_days: number
  task_retention_days: number
  trace_rows: number
  execution_rows: number
  task_rows: number
  generated_at: string
}

export interface MaintenanceCleanupResult {
  run_id: number | null
  dry_run: boolean
  categories: string[]
  stats: Record<string, number>
  status: string
  started_at: string
  finished_at: string
  error_message: string | null
}

export interface MaintenanceRunItem {
  id: number
  job_name: string
  trigger_type: string
  operator: string
  dry_run: boolean
  status: string
  categories: string[] | null
  stats: Record<string, number> | null
  started_at: string
  finished_at: string | null
  error_message: string | null
}

// ------------------------------------------------------------------ 工作空间
export interface WorkspaceDomain {
  id: number
  code: string
  name: string
  description: string | null
  is_active: boolean
}

export interface WorkspaceProject {
  id: number
  domain_id: number
  code: string
  name: string
  stage: 'DEV' | 'QA'
  description: string | null
  max_concurrency: number
  trace_retention_days: number
  execution_retention_days: number
  task_retention_days: number
  is_active: boolean
  role: string | null
  permissions?: string[]
  can_manage_domain?: boolean
  // ARCH-001：角色来源（PLATFORM / PROJECT / DOMAIN）与展示名
  role_name?: string | null
  role_source?: string | null
}

export interface WorkspaceDomainGroup {
  domain: WorkspaceDomain
  projects: WorkspaceProject[]
  domain_role?: string | null
  domain_role_name?: string | null
  domain_permissions?: string[]
}

export interface WorkspaceTree {
  domains: WorkspaceDomainGroup[]
  current_project_id: number | null
  has_domain_role?: boolean
}

export interface ProjectMemberItem {
  id: number
  user_id: number
  username: string
  display_name: string
  role_code: string
  role_name: string
  can_manage?: boolean
  created_at: string
}

export interface ProjectTokenItem {
  id: number
  name: string
  token_prefix: string
  scopes: string[] | null
  expires_at: string | null
  last_used_at: string | null
  revoked_at: string | null
  created_at: string
}

// ---------------------------------------------------------------- Phase 3 Worker 池
export interface WorkerInfo {
  worker_id: string
  status: string
  stage: string | null
  version: string | null
  in_flight: number
  started_at: string | null
  heartbeat_at: string | null
  /** ARCH-008：配置硬上限 / 实际生效容量 / 容量来源 */
  max_concurrency?: number
  effective_capacity?: number
  capacity_source?: string
  memory_limit_mb?: number
  per_case_memory_mb?: number
  db_pool_size?: number
  trace_write_concurrency?: number
  trace_write_inflight?: number
  trace_write_wait_ms_avg?: number
  trace_write_total?: number
}

export interface WorkerPoolSummary {
  items: WorkerInfo[]
  online: number
  draining: number
  app_version: string
  total_capacity?: number
  total_in_flight?: number
}

// ===========================================================================
// ARCH-001：三层 RBAC / 自助注册 / 入驻引导 / MCP 令牌 / 多领域总览 / 资产协作
// ===========================================================================
export interface RegistrationConfig {
  mode: 'OPEN' | 'APPROVAL' | 'INVITE_ONLY' | 'DISABLED' | string
  password_min_length: number
  password_max_bytes: number
  invite_required: boolean
}

export interface RegisterResult {
  status: 'ACTIVE' | 'PENDING' | string
  access_token: string | null
  expires_in: number | null
  username: string | null
  user: UserProfile | null
  message: string | null
}

export type TokenScopeType = 'PROJECT' | 'USER' | 'GLOBAL'

/** 令牌签发权限目录项：allowed=false 表示当前令牌类型 / 项目下不可授予。 */
export interface TokenScopeOption {
  code: string
  name: string
  module: string
  action: string
  description: string | null
  scope: string
  sort: number
  allowed: boolean
}

export interface ApiTokenItem {
  id: number
  name: string
  scope_type: TokenScopeType
  project_id: number | null
  allowed_project_ids: number[] | null
  token_prefix: string
  scopes: string[]
  expires_at: string | null
  last_used_at: string | null
  revoked_at: string | null
  created_at: string
  token?: string
  note?: string
  /** 后端是否保存了可再次解密的明文；历史令牌为 false */
  can_reveal?: boolean
}

export interface WorkspaceRole {
  id: number
  code: string
  name: string
  scope: string
  is_system: boolean
  dev_role_id?: number | null
  qa_role_id?: number | null
  dev_role_code?: string | null
  qa_role_code?: string | null
  grantable?: boolean
}

export interface DirectoryEntry {
  id: number
  code: string
  name: string
  description: string | null
  member_count: number
  owner_display_names: string[]
  joined: boolean
  pending: boolean
}

export interface DirectoryProject extends DirectoryEntry {
  domain_id: number
  stage: 'DEV' | 'QA'
}

export interface WorkspaceDirectory {
  domains: DirectoryEntry[]
  projects: DirectoryProject[]
}

export interface DomainOverviewProject extends WorkspaceProject {
  case_count: number
  recent_pass_rate: number | null
  recent_executions: number
  running_tasks: number
  pending_promotions: number
  pending_join_requests: number
}

export interface DomainOverview {
  domain: WorkspaceDomain
  domain_role: string | null
  can_manage_members: boolean
  projects: DomainOverviewProject[]
  totals: { cases: number; running_tasks: number; pending_promotions: number; pending_requests: number }
}

export interface DomainsOverview {
  domains: DomainOverview[]
  totals: { projects: number; cases: number; running_tasks: number; pending_promotions: number; pending_requests: number }
}

export interface JoinRequestItem {
  id: number
  target_type: 'PROJECT' | 'DOMAIN'
  request_kind: 'JOIN' | 'UPGRADE'
  project_id: number | null
  domain_id: number | null
  user_id: number
  requested_role_id: number
  requested_role_code?: string
  approved_role_id: number | null
  reason: string | null
  status: 'PENDING' | 'APPROVED' | 'REJECTED' | 'CANCELLED' | 'WITHDRAWN' | 'EXPIRED' | 'CHANGES_REQUESTED' | 'STALE'
  reviewer_id: number | null
  review_comment: string | null
  reviewed_at: string | null
  created_at: string
  username?: string
  display_name?: string
  email_masked?: string
  project_code?: string
  project_name?: string
  domain_code?: string
  domain_name?: string
}

export interface PendingApprovals {
  projects: JoinRequestItem[]
  domains: JoinRequestItem[]
  domain_registrations: DomainRegistrationItem[]
  total: number
}

export interface InviteItem {
  id: number
  target_type: 'PROJECT' | 'DOMAIN'
  project_id: number | null
  domain_id: number | null
  role_id: number
  role_code: string | null
  label: string | null
  code_prefix: string
  max_uses: number
  used_count: number
  expires_at: string | null
  revoked_at: string | null
  created_at: string
  code?: string
  note?: string
}

export interface DomainMemberItem {
  id: number
  user_id: number
  username: string
  display_name: string
  email_masked: string | null
  role_id: number
  role_code: string
  role_name: string
  can_manage?: boolean
  created_at: string
}

export interface MemberCandidate {
  id: number
  username: string
  display_name: string
  email_masked: string | null
}

export interface UserOption {
  id: number
  username: string
  display_name: string
}

export interface ProjectMemberList {
  direct_members: Array<ProjectMemberItem & { role_id: number }>
  inherited_members: Array<ProjectMemberItem & { role_id: number; inherited_from: { type: string; domain_id: number; domain_role_code: string; domain_role_name: string } }>
}

export interface DomainRegistrationItem {
  id: number
  domain_code: string
  domain_name: string
  description: string | null
  stages: string[]
  reason: string | null
  applicant_id: number
  applicant_username?: string
  applicant_display_name?: string
  status: string
  reviewer_id: number | null
  review_comment: string | null
  reviewed_at: string | null
  created_domain_id: number | null
  created_at: string
}

export interface DomainTemplateItem {
  id: number
  code: string
  name: string
  description: string | null
  stage: 'DEV' | 'QA' | null
  project_code: string | null
  visibility: string
  api_method: string
  api_path: string
  is_stream: boolean
  session_mode: string
  headers_template: Record<string, string> | null
  body_template: Record<string, unknown> | string | null
  extractors: Record<string, unknown> | null
  pre_hook: Record<string, unknown> | null
  timeout_seconds: number
  verify_ssl: boolean
  variable_keys: string[]
  secret_variable_keys: string[]
}

export interface AssetImpact {
  total: number
  dev_cases: number
  qa_cases: number
  qa_golden_cases: number
}

export interface CollaborationFields {
  version?: number
  forked_from_id?: number | null
  forked_from_version?: number | null
  deprecated_at?: string | null
  upstream_updated?: boolean
  upstream_version?: number | null
}

export interface SystemUserDomain {
  domain_id: number
  domain_code: string
  domain_name: string
  role_id: number
  role_code: string
  role_name: string
}
// ---------------------------------------------------------------- ARCH-007 通知订阅
export type NotificationLevel = 'info' | 'success' | 'warning' | 'error'
export type NotificationTargetKind = 'INBOX' | 'WEBSOCKET' | 'CHANNEL'
export type NotificationScopeType = 'ALL_ACCESSIBLE' | 'DOMAIN' | 'PROJECT' | 'OWN_ONLY'

export interface NotificationDeliveryItem {
  id: number
  event_id: number
  delivery_kind: 'INBOX' | 'WEBSOCKET' | 'EXTERNAL'
  status: string
  channel_id: number | null
  title: string
  message: string
  level: NotificationLevel
  category: string
  event_type: string
  project_id: number | null
  project_code: string | null
  domain_id: number | null
  resource_type: string | null
  resource_id: string | null
  actor_username: string | null
  agent_hint: Record<string, unknown> | null
  payload: Record<string, unknown> | null
  read_at: string | null
  sent_at: string | null
  http_status: number | null
  error_message: string | null
  attempts: number
  created_at: string
}

export interface NotificationInboxResponse {
  items: NotificationDeliveryItem[]
  unread_count: number
  since_id: number | null
  total: number
  page: number
  page_size: number
}

export interface NotificationPreference {
  inbox_enabled: boolean
  websocket_enabled: boolean
  external_push_enabled: boolean
  quiet_hours: Record<string, unknown> | null
}

export interface NotificationChannel {
  id: number
  name: string
  channel_type: string
  is_active: boolean
  config: Record<string, unknown>
  quiet_hours: Record<string, unknown> | null
  last_test_at: string | null
  last_test_status: string | null
  last_error: string | null
  created_at: string
  updated_at: string
}

export interface NotificationChannelType {
  channel_type: string
  display_name: string
  config_schema: Record<string, unknown>
}

export interface NotificationConditionDef {
  condition_key: string
  display_name: string
  value_schema: Record<string, unknown>
}

export interface NotificationEventCatalogItem {
  event_type: string
  category: string
  category_label: string
  display_name: string
  description: string
  required_permission: string
  scope: string
  default_level: string
  default_inbox?: boolean
  default_websocket?: boolean
  suggested_tools: string[]
  suggested_prompt: string | null
}

export interface NotificationCatalogGroup {
  category: string
  label: string
  events: NotificationEventCatalogItem[]
}

export interface NotificationCatalog {
  groups: NotificationCatalogGroup[]
  channels: NotificationChannelType[]
  conditions: NotificationConditionDef[]
  defaults: NotificationPreference
}

export interface NotificationSubscription {
  id: number
  target_kind: NotificationTargetKind
  channel_id: number | null
  event_type: string
  enabled: boolean
  scope_type: NotificationScopeType
  domain_id: number | null
  project_id: number | null
  condition_config: Record<string, unknown> | null
  default_inbox?: boolean
  default_websocket?: boolean
}

export interface NotificationSubscriptionCell {
  target_kind: NotificationTargetKind
  event_type: string
  channel_id?: number | null
  enabled?: boolean
  scope_type?: NotificationScopeType
  domain_id?: number | null
  project_id?: number | null
  condition_config?: Record<string, unknown> | null
}

export interface NotificationDeliveryLog {
  items: NotificationDeliveryItem[]
  total: number
  page: number
  page_size: number
}

export interface NotificationTestResult {
  ok: boolean
  http_status: number | null
  error_message: string | null
  last_test_at: string | null
  last_test_status: string | null
}

// --------------------------------------------------------------------------
// ARCH-009 统一审批中心
// --------------------------------------------------------------------------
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
  detail_summary?: Record<string, unknown>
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
  gate_report?: PromotionGateReport | null
  source_snapshot?: Record<string, unknown>
  evidence_snapshot?: Record<string, unknown> | null
  diff?: DiffChange[]
  semantic_diff?: Array<{ field: string; before: unknown; after: unknown }> | null
  target_case_tier?: CaseTier | null
  target_snapshot_redacted?: boolean
  can_preserve_golden?: boolean
  has_diff?: boolean | null
  has_semantic_diff?: boolean | null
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
  /** 历史箱（我发起或我审批过、且已结束）的归档总条数 */
  history_total: number
  by_category: Record<string, number>
  by_kind: Record<string, number>
}

export interface ApprovalPendingMapItem {
  id: number
  kind: string
  status: ApprovalStatus
  title: string
  requested_by_name?: string
  can_open?: boolean
}

// ------------------------------------------------------------------ 任务视图（triage）
export type TriageStage = 'UNASSIGNED' | 'IN_PROGRESS' | 'PENDING_VERIFY' | 'DONE' | 'IGNORED'
export type TriagePriority = 'P0' | 'P1' | 'P2'

export interface TriageInfo {
  id: number
  stage: TriageStage
  assignee: string | null
  case_owner: string | null
  assign_source: 'OWNER' | 'MANUAL' | 'BALANCE' | 'NONE'
  auto_assigned: boolean
  priority: TriagePriority
  issue_type: string | null
  root_cause: string | null
  note: string | null
  due_at: string | null
  closed_at: string | null
  version: number
  updated_at: string
}

export interface TriageItem {
  execution: CaseExecutionItem
  triage: TriageInfo
}

export interface TriageStageCounts {
  unassigned: number
  in_progress: number
  pending_verify: number
  done: number
  ignored: number
}

export interface TriageSummary {
  task_id: number
  total: number
  counts: TriageStageCounts
  closed: number
  closure_rate: number
  overdue: number
  auto_assigned: number
  unassigned: number
  window_since?: string | null
  window_until?: string | null
}

export interface TriageAssignee {
  username: string
  display_name: string
  role_code: string | null
  role_name: string | null
  available: boolean
  open: number
  in_progress: number
  pending_verify: number
  done: number
  ignored: number
  overdue: number
  total: number
}

export interface TriageEvent {
  id: number
  from_stage: TriageStage | null
  to_stage: TriageStage | null
  action: string
  actor: string
  note: string | null
  created_at: string
}

export interface TriageUpdatePayload {
  stage?: TriageStage
  assignee?: string | null
  priority?: TriagePriority
  issue_type?: string | null
  root_cause?: string | null
  note?: string | null
  version?: number
  environment_id?: number | null
  range?: string
  since?: string
  until?: string
}

export interface TriageBulkPayload {
  execution_ids: number[]
  action: 'assign' | 'progress' | 'verify' | 'close' | 'skip'
  assignee?: string | null
  strategy?: 'SPECIFIC' | 'BALANCE'
  issue_type?: string | null
  note?: string | null
  environment_id?: number | null
  range?: string
  since?: string
  until?: string
}

export interface TriageBulkResult {
  updated: number
  skipped: number
  message: string
}

export interface TriageCluster {
  key: string
  issue_type: string | null
  tag: string | null
  total: number
  open: number
  closed: number
  unassigned: number
  overdue: number
  owners: string[]
}
