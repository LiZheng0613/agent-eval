/**
 * MCP 令牌展示与客户端配置生成：创建结果、令牌详情共用，避免两处拼接逻辑漂移。
 */

import type { ApiTokenItem } from '../types'

export type McpTokenLike = Pick<
  ApiTokenItem,
  'token' | 'scope_type' | 'project_id' | 'allowed_project_ids'
>

/** 新建令牌默认勾选的基础只读权限：不含任何写权限，也不含密钥明文读取权限 */
export const DEFAULT_READONLY_SCOPES = [
  'case:read',
  'task:read',
  'execution:read',
  'dashboard:read',
  // A4-05：/stats/* 与 dashboard_overview 均要求 stats:read，默认只读排障令牌需包含它。
  'stats:read',
] as const

/** 密钥明文读取权限：永不默认勾选，需要用户主动展开并确认 */
export const SECRET_READ_SCOPES = ['environment:secret_read', 'model:secret_read'] as const

/** MCP 服务完整地址：按当前站点 origin 拼接 */
export function mcpEndpoint(): string {
  return typeof window === 'undefined' ? '/mcp' : `${window.location.origin}/mcp`
}

/** 该令牌生成的 MCP 配置可访问的项目 id；超管全局令牌返回空数组（全平台） */
export function mcpConfigProjectIds(token: McpTokenLike): number[] {
  if (token.scope_type === 'PROJECT') return token.project_id ? [token.project_id] : []
  if (token.scope_type === 'USER') return token.allowed_project_ids ?? []
  return []
}

/**
 * 生成 mcpServers JSON 时应写入 `X-Project-Id` 的项目：单项目令牌，或白名单仅含
 * 1 个项目的多项目令牌。写入后服务端会把连接强锁定到该项目，Agent 无法通过参数切换。
 */
export function mcpConfigBoundProjectId(token: McpTokenLike): number | null {
  const ids = mcpConfigProjectIds(token)
  return token.scope_type !== 'GLOBAL' && ids.length === 1 ? ids[0] : null
}

/** 配置可访问范围的提示文案：让用户在复制配置前就知道「这个 Agent 能操作哪些项目」 */
export function mcpConfigScopeHint(
  token: McpTokenLike,
  projectName: (id: number) => string = (id) => String(id),
): string {
  if (token.scope_type === 'GLOBAL') {
    return '超管全局令牌：可访问全平台；调用项目级工具需在参数中传 project_id / project_code（或在连接头绑定项目），请妥善保管。'
  }
  const ids = mcpConfigProjectIds(token)
  if (ids.length === 1) {
    return `该配置已绑定项目，仅可访问项目「${projectName(ids[0])}」。`
  }
  if (ids.length > 1) {
    return `当前配置可访问 ${ids.length} 个项目，存在误操作其他项目的风险；建议按项目拆分单项目令牌。`
  }
  if (token.scope_type === 'USER') {
    return '该令牌未限定项目范围（存量通配令牌），建议重新签发单项目令牌。'
  }
  return '该令牌未绑定项目，请重新签发。'
}

/** 生成可直接粘贴到 AI 编程助手的 mcpServers JSON */
export function mcpServersJson(token: McpTokenLike): string {
  const header: Record<string, string> = { Authorization: `Bearer ${token.token ?? '<TOKEN>'}` }
  const boundProjectId = mcpConfigBoundProjectId(token)
  if (boundProjectId !== null) header['X-Project-Id'] = String(boundProjectId)
  return JSON.stringify(
    { mcpServers: { 'agent-eval': { url: mcpEndpoint(), type: 'http', headers: header } } },
    null,
    2,
  )
}
