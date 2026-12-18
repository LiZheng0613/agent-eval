import { execFileSync } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  expect,
  request as playwrightRequest,
  type APIRequestContext,
  type APIResponse,
  type Browser,
  type BrowserContext,
  type Page,
} from '@playwright/test'

export const API_BASE = process.env.E2E_API_BASE_URL ?? 'http://127.0.0.1:8000'
export const FRONTEND_BASE = process.env.E2E_BASE_URL ?? 'http://127.0.0.1:5173'

export const DEMO = {
  admin: { username: 'admin', password: 'admin123' },
  newcomer: { username: 'newcomer_demo', password: 'Newcomer#12345' },
  auditor: { username: 'platform_auditor', password: 'Auditor#12345' },
  qaOwner: { username: 'qa_owner', password: 'CaseOwner#12345' },
  qaViewer: { username: 'qa_viewer', password: 'Viewer#12345' },
  billDirector: { username: 'bill_director', password: 'Director#12345' },
  billQaLead: { username: 'bill_qa_lead', password: 'QaLead#12345' },
  billDevLead: { username: 'bill_dev_lead', password: 'DevLead#12345' },
} as const

export type Credentials = { username: string; password: string }

export interface ApiResult<T = any> {
  status: number
  ok: boolean
  data: T
  text: string
  headers: Record<string, string>
  response: APIResponse
}

export interface ApiOptions {
  data?: unknown
  projectId?: number | null
  projectCode?: string | null
  headers?: Record<string, string>
  token?: string
}

export interface TempUser {
  id: number
  username: string
  password: string
  token?: string
  roleIds?: number[]
}

export interface TempDomain {
  id: number
  code: string
  name: string
  devProject: TempProject
  qaProject: TempProject
}

export interface TempProject {
  id: number
  code: string
  name: string
  stage: 'DEV' | 'QA'
  domainId: number
}

export interface TempEnvironment {
  id: number
  code: string
  name: string
}

export interface NetworkRecord {
  method: string
  url: string
  path: string
  headers: Record<string, string>
}

/** Collect real browser API requests (never fulfills/modifies them). */
export class NetworkRecorder {
  readonly records: NetworkRecord[] = []
  private readonly page: Page
  private readonly handler: (request: any) => void

  constructor(page: Page) {
    this.page = page
    this.handler = (request) => {
      const url = new URL(request.url())
      if (!url.pathname.startsWith('/api/')) return
      this.records.push({
        method: request.method(),
        url: request.url(),
        path: url.pathname,
        headers: request.headers(),
      })
    }
    page.on('request', this.handler)
  }

  clear(): void {
    this.records.length = 0
  }

  matching(fragment: string | RegExp): NetworkRecord[] {
    return this.records.filter((r) =>
      typeof fragment === 'string' ? r.path.includes(fragment) : fragment.test(r.path),
    )
  }

  async waitFor(fragment: string | RegExp, timeout = 15_000): Promise<NetworkRecord> {
    const deadline = Date.now() + timeout
    while (Date.now() < deadline) {
      const hit = this.matching(fragment).at(-1)
      if (hit) return hit
      await this.page.waitForTimeout(50)
    }
    throw new Error(`Timed out waiting for API request matching ${String(fragment)}`)
  }

  dispose(): void {
    this.page.off('request', this.handler)
  }
}

export const GLOBAL_LIST_REQUEST_PATHS = [
  '/api/v1/approvals',
  '/api/v1/onboarding',
  '/api/v1/workspaces/directory',
  '/api/v1/workspaces/my',
  '/api/v1/workspaces/domains/overview',
  '/api/v1/auth/me',
  '/api/v1/users',
]

/**
 * Shared real full-stack multi-tenant fixture.
 *
 * All temporary entities carry a unique run id and are created via real API
 * calls against the live backend. cleanupAll() deletes temporary data using
 * the DB cleanup helper (API deletion where available is still called first).
 */
export class MultiTenantFixture {
  readonly runId: string
  readonly prefix: string
  readonly api: APIRequestContext
  readonly projectIdByCode = new Map<string, number>()
  private readonly tokenCache = new Map<string, string>()
  private readonly roleCache = new Map<string, number>()
  private readonly contexts: BrowserContext[] = []
  private readonly uploadedUsers: TempUser[] = []
  private readonly domains: TempDomain[] = []
  private readonly environments: TempEnvironment[] = []
  private disposed = false

  constructor(runId?: string) {
    this.runId =
      runId ??
      `${Date.now().toString(36)}${Math.floor(Math.random() * 1296)
        .toString(36)
        .padStart(2, '0')}`.toLowerCase()
    this.prefix = `e2e_mt_${this.runId}_`
  }

  async init(): Promise<this> {
    this.api = await playwrightRequest.newContext({
      baseURL: API_BASE,
      extraHTTPHeaders: { Accept: 'application/json' },
    })
    return this
  }

  userName(suffix: string): string {
    const value = `${this.prefix}${suffix}`.toLowerCase()
    if (value.length > 32) {
      throw new Error(`Temporary username too long for API constraints: ${value}`)
    }
    return value
  }

  domainCode(suffix: string): string {
    const value = `e2e-mt-${this.runId}-${suffix}`.toLowerCase()
    if (value.length > 63) throw new Error(`Temporary domain code too long: ${value}`)
    return value
  }

  async request(
    method: string,
    endpoint: string,
    options: ApiOptions = {},
  ): Promise<ApiResult> {
    const pathName = endpoint.startsWith('/api/v1') ? endpoint : `/api/v1${endpoint}`
    const headers: Record<string, string> = { Accept: 'application/json', ...(options.headers ?? {}) }
    if (options.token) headers.Authorization = `Bearer ${options.token}`
    if (options.projectId !== undefined && options.projectId !== null) {
      headers['X-Project-Id'] = String(options.projectId)
    }
    if (options.projectCode) {
      headers['X-Project-Code'] = options.projectCode
    }
    const response = await this.api.fetch(`${API_BASE}${pathName}`, {
      method,
      headers,
      ...(options.data !== undefined ? { data: options.data } : {}),
    })
    const text = await response.text()
    let data: any = null
    try {
      data = text ? JSON.parse(text) : null
    } catch {
      data = text
    }
    const result: ApiResult = {
      status: response.status(),
      ok: response.ok(),
      data,
      text,
      headers: response.headers(),
      response,
    }
    return result
  }

  expectOk(result: ApiResult, message = 'API call failed'): ApiResult {
    expect(result.ok, `${message}: status=${result.status} body=${result.text.slice(0, 600)}`).toBe(true)
    return result
  }

  expectDenied(result: ApiResult, statuses: number[] = [401, 403, 404]): void {
    expect(
      statuses.includes(result.status),
      `Expected denied status ${statuses.join('/')} but got ${result.status}: ${result.text.slice(0, 400)}`,
    ).toBe(true)
  }

  async login(username: string, password: string, force = false): Promise<string> {
    const key = `${username}:${password}`
    if (!force && this.tokenCache.has(key)) return this.tokenCache.get(key)!
    const res = await this.request('POST', '/auth/login', {
      data: { username, password },
    })
    this.expectOk(res, `login ${username}`)
    const token = String(res.data.access_token)
    this.tokenCache.set(key, token)
    return token
  }

  invalidateTokenCache(username?: string): void {
    if (!username) {
      this.tokenCache.clear()
      return
    }
    for (const key of [...this.tokenCache.keys()]) {
      if (key.startsWith(`${username}:`)) this.tokenCache.delete(key)
    }
  }

  async adminToken(): Promise<string> {
    return this.login(DEMO.admin.username, DEMO.admin.password)
  }

  async rolesMap(): Promise<Map<string, number>> {
    if (this.roleCache.size) return this.roleCache
    const res = await this.request('GET', '/roles', { token: await this.adminToken() })
    this.expectOk(res, 'list roles')
    for (const role of res.data as Array<{ id: number; code: string }>) {
      this.roleCache.set(role.code, Number(role.id))
    }
    return this.roleCache
  }

  async roleId(code: string): Promise<number> {
    const map = await this.rolesMap()
    const id = map.get(code)
    if (!id) throw new Error(`Role ${code} not found`)
    return id
  }

  async createUser(
    suffix: string,
    options: { displayName?: string; password?: string; platformRole?: string | null } = {},
  ): Promise<TempUser> {
    const username = this.userName(suffix)
    const password = options.password ?? 'E2eMt#Pass12345'
    const platformRole = options.platformRole === undefined ? 'PLATFORM_MEMBER' : options.platformRole
    const roleIds = platformRole ? [await this.roleId(platformRole)] : []
    const admin = await this.adminToken()
    const res = await this.request('POST', '/users', {
      token: admin,
      data: {
        username,
        display_name: options.displayName ?? `E2E ${suffix}`,
        password,
        role_ids: roleIds,
      },
    })
    this.expectOk(res, `create user ${username}`)
    const user: TempUser = {
      id: Number(res.data.id),
      username,
      password,
      roleIds,
    }
    this.uploadedUsers.push(user)
    return user
  }

  async setPlatformRoles(user: TempUser, roleCodes: string[]): Promise<void> {
    const ids = await Promise.all(roleCodes.map((code) => this.roleId(code)))
    const res = await this.request('PUT', `/users/${user.id}/roles`, {
      token: await this.adminToken(),
      data: { role_ids: ids },
    })
    this.expectOk(res, `set platform roles ${user.username}`)
    this.invalidateTokenCache(user.username)
  }

  async createDomain(
    suffix: string,
    options: { name?: string; provisionDefaultProjects?: boolean } = {},
  ): Promise<TempDomain> {
    const code = this.domainCode(suffix)
    const name = options.name ?? `e2e_mt_${this.runId}_domain_${suffix}`
    const res = await this.request('POST', '/workspaces/domains', {
      token: await this.adminToken(),
      data: {
        code,
        name,
        description: `e2e_mt_${this.runId}_ temporary domain`,
        provision_default_projects: options.provisionDefaultProjects ?? true,
      },
    })
    this.expectOk(res, `create domain ${code}`)
    const domainId = Number(res.data.domain.id)
    const projects = (res.data.projects ?? []) as Array<{
      id: number
      code: string
      name: string
      stage: 'DEV' | 'QA'
    }>
    const dev = projects.find((p) => p.stage === 'DEV')
    const qa = projects.find((p) => p.stage === 'QA')
    if (!dev || !qa) {
      throw new Error(`Domain ${code} did not provision DEV/QA projects`)
    }
    const mapProject = (p: (typeof projects)[number]): TempProject => {
      this.projectIdByCode.set(p.code, Number(p.id))
      return {
        id: Number(p.id),
        code: p.code,
        name: p.name,
        stage: p.stage,
        domainId,
      }
    }
    const domain: TempDomain = {
      id: domainId,
      code,
      name,
      devProject: mapProject(dev),
      qaProject: mapProject(qa),
    }
    this.domains.push(domain)
    return domain
  }

  async addDomainMember(
    domainId: number,
    userId: number,
    roleCode: string,
    token?: string,
  ): Promise<ApiResult> {
    const roleId = await this.roleId(roleCode)
    const res = await this.request('POST', `/workspaces/domains/${domainId}/members`, {
      token: token ?? (await this.adminToken()),
      data: { user_id: userId, role_id: roleId },
    })
    return res
  }

  async updateDomainMember(
    domainId: number,
    memberId: number,
    roleCode: string,
    token?: string,
  ): Promise<ApiResult> {
    const roleId = await this.roleId(roleCode)
    return this.request('PATCH', `/workspaces/domains/${domainId}/members/${memberId}`, {
      token: token ?? (await this.adminToken()),
      data: { role_id: roleId },
    })
  }

  async removeDomainMember(
    domainId: number,
    memberId: number,
    token?: string,
  ): Promise<ApiResult> {
    return this.request('DELETE', `/workspaces/domains/${domainId}/members/${memberId}`, {
      token: token ?? (await this.adminToken()),
    })
  }

  async listDomainMembers(domainId: number, token?: string): Promise<any[]> {
    const res = await this.request('GET', `/workspaces/domains/${domainId}/members`, {
      token: token ?? (await this.adminToken()),
    })
    this.expectOk(res, 'list domain members')
    return res.data as any[]
  }

  async addProjectMember(
    projectId: number,
    userId: number,
    roleCode: string,
    token?: string,
  ): Promise<{ id: number; role_code: string; user_id: number }> {
    const res = await this.request('POST', `/workspaces/projects/${projectId}/members`, {
      token: token ?? (await this.adminToken()),
      data: { user_id: userId, role_code: roleCode },
    })
    this.expectOk(res, `add project member ${roleCode}`)
    return res.data
  }

  async updateProjectMember(
    projectId: number,
    memberId: number,
    roleCode: string,
    token?: string,
  ): Promise<ApiResult> {
    return this.request('PATCH', `/workspaces/projects/${projectId}/members/${memberId}`, {
      token: token ?? (await this.adminToken()),
      data: { role_code: roleCode },
    })
  }

  async removeProjectMember(
    projectId: number,
    memberId: number,
    token?: string,
  ): Promise<ApiResult> {
    return this.request('DELETE', `/workspaces/projects/${projectId}/members/${memberId}`, {
      token: token ?? (await this.adminToken()),
    })
  }

  async listProjectMembers(projectId: number, token?: string): Promise<any> {
    const res = await this.request('GET', `/workspaces/projects/${projectId}/members`, {
      token: token ?? (await this.adminToken()),
    })
    this.expectOk(res, 'list project members')
    return res.data
  }

  async createInvite(
    targetType: 'DOMAIN' | 'PROJECT',
    targetId: number,
    roleCode: string,
    options: { token?: string; maxUses?: number; expiresInHours?: number; label?: string } = {},
  ): Promise<{ id: number; code: string; role_code: string; [key: string]: any }> {
    const roleId = await this.roleId(roleCode)
    const base =
      targetType === 'DOMAIN'
        ? `/workspaces/domains/${targetId}/invites`
        : `/workspaces/projects/${targetId}/invites`
    const res = await this.request('POST', base, {
      token: options.token ?? (await this.adminToken()),
      data: {
        role_id: roleId,
        label: options.label ?? `${this.prefix}invite`,
        max_uses: options.maxUses ?? 1,
        expires_in_hours: options.expiresInHours ?? 24,
      },
    })
    this.expectOk(res, `create ${targetType} invite`)
    return res.data
  }

  async revokeInvite(
    targetType: 'DOMAIN' | 'PROJECT',
    targetId: number,
    inviteId: number,
    token?: string,
  ): Promise<ApiResult> {
    const base =
      targetType === 'DOMAIN'
        ? `/workspaces/domains/${targetId}/invites/${inviteId}`
        : `/workspaces/projects/${targetId}/invites/${inviteId}`
    return this.request('DELETE', base, { token: token ?? (await this.adminToken()) })
  }

  async redeemInvite(userToken: string, code: string): Promise<ApiResult> {
    return this.request('POST', '/workspaces/invites/redeem', {
      token: userToken,
      data: { code },
    })
  }

  async createUserToken(
    token: string,
    payload: {
      name: string
      scopes: string[]
      scope_type: 'PROJECT' | 'USER' | 'GLOBAL'
      project_id?: number | null
      allowed_project_ids?: number[] | null
      expires_in_days?: number
    },
  ): Promise<{ id: number; token: string; [key: string]: any }> {
    const res = await this.request('POST', '/auth/tokens', {
      token,
      data: { ...payload, expires_in_days: payload.expires_in_days ?? 30 },
    })
    this.expectOk(res, `create ${payload.scope_type} token`)
    return res.data
  }

  async createProjectToken(
    token: string,
    projectId: number,
    payload: { name: string; scopes: string[]; expires_in_days?: number },
  ): Promise<{ id: number; token: string; [key: string]: any }> {
    const res = await this.request('POST', `/workspaces/projects/${projectId}/tokens`, {
      token,
      data: { ...payload, expires_in_days: payload.expires_in_days ?? 30 },
    })
    this.expectOk(res, 'create project token')
    return res.data
  }

  async revokeUserToken(token: string, tokenId: number): Promise<void> {
    await this.request('DELETE', `/auth/tokens/${tokenId}`, { token })
  }

  async revokeProjectToken(token: string, projectId: number, tokenId: number): Promise<void> {
    await this.request('DELETE', `/workspaces/projects/${projectId}/tokens/${tokenId}`, { token })
  }

  async createEnvironment(
    token: string,
    projectId: number,
    data: Record<string, unknown>,
  ): Promise<TempEnvironment> {
    const res = await this.request('POST', '/environments', {
      token,
      projectId,
      data,
    })
    this.expectOk(res, `create environment ${String(data.code ?? '')}`)
    const env: TempEnvironment = {
      id: Number(res.data.id),
      code: String(res.data.code),
      name: String(res.data.name),
    }
    this.environments.push(env)
    return env
  }

  async cleanupAll(options: { verify?: boolean } = {}): Promise<void> {
    if (this.disposed) return
    this.disposed = true
    for (const context of this.contexts) {
      try {
        await context.close()
      } catch {
        // ignore already closed contexts
      }
    }
    try {
      await this.api.dispose()
    } catch {
      // ignore
    }
    const helperDir = path.dirname(fileURLToPath(import.meta.url))
    const repoRoot = path.resolve(helperDir, '..', '..', '..')
    const script = path.join(helperDir, 'cleanup_e2e_mt.py')
    const python =
      process.env.E2E_CLEANUP_PYTHON ??
      path.join(repoRoot, 'backend', '.venv', 'Scripts', 'python.exe')
    const run = (args: string[]) =>
      execFileSync(python, [script, ...args], {
        cwd: path.join(repoRoot, 'frontend'),
        encoding: 'utf8',
        stdio: ['ignore', 'pipe', 'pipe'],
      })
    const cleanupOutput = run(['--run-id', this.runId])
    if (options.verify !== false) {
      try {
        run(['--check'])
      } catch (error: any) {
        const stdout = String(error?.stdout ?? '')
        const stderr = String(error?.stderr ?? '')
        throw new Error(
          `Global e2e_mt residue check failed after cleanup ${this.runId}. ` +
            `cleanup=${cleanupOutput.trim()} check=${stdout.trim()} stderr=${stderr.trim()}`,
        )
      }
    }
  }

  /** Seed an authenticated browser page via localStorage (fast, deterministic). */
  async seedAuth(
    page: Page,
    credentials: Credentials,
    options: { projectCode?: string; token?: string } = {},
  ): Promise<string> {
    const token = options.token ?? (await this.login(credentials.username, credentials.password))
    await page.addInitScript(
      (value: { token: string; username: string; projectCode?: string }) => {
        // P3-01：每个浏览器上下文只在首个文档注入一次种子凭据；
        // 登出/换票后的 reload / goto('/login') 不得重新写回旧 token。
        if (window.sessionStorage.getItem('__e2e_mt_auth_seeded')) return
        window.sessionStorage.setItem('__e2e_mt_auth_seeded', '1')
        localStorage.setItem('agent_eval_token', value.token)
        localStorage.setItem('agent_eval_user', value.username)
        if (value.projectCode) {
          localStorage.setItem(`agent_eval_last_project:${value.username}`, value.projectCode)
        }
      },
      { token, username: credentials.username, projectCode: options.projectCode },
    )
    return token
  }

  /** Real browser UI login through /login form. */
  async loginViaUi(page: Page, credentials: Credentials): Promise<void> {
    await page.goto('/login')
    await page.locator('#username').fill(credentials.username)
    await page.locator('#password').fill(credentials.password)
    await page.getByRole('button', { name: '进入控制台' }).click()
    await expect(page).not.toHaveURL(/\/login/)
  }

  async newContext(
    browser: Browser,
    credentials: Credentials,
    options: { projectCode?: string; token?: string; useUiLogin?: boolean } = {},
  ): Promise<{ context: BrowserContext; page: Page }> {
    const context = await browser.newContext({
      baseURL: FRONTEND_BASE,
      viewport: { width: 1440, height: 900 },
    })
    const page = await context.newPage()
    this.contexts.push(context)
    if (options.useUiLogin) {
      await this.loginViaUi(page, credentials)
    } else {
      await this.seedAuth(page, credentials, {
        projectCode: options.projectCode,
        token: options.token,
      })
    }
    return { context, page }
  }

  /** Manually register a context for cleanup when created outside helper. */
  trackContext(context: BrowserContext): void {
    this.contexts.push(context)
  }
}

export async function createFixture(runId?: string): Promise<MultiTenantFixture> {
  const fixture = new MultiTenantFixture(runId)
  await fixture.init()
  return fixture
}

export function uniqueSuffix(length = 6): string {
  return Math.random().toString(36).slice(2, 2 + length).toLowerCase()
}
