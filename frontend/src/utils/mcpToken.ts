/**
 * MCP 令牌展示与客户端配置生成：创建结果、令牌详情共用，避免两处拼接逻辑漂移。
 */
import type { ApiTokenItem } from '../types'

export type McpTokenLike = Pick<ApiTokenItem, 'token' | 'scope_type' | 'project_id'>

/** MCP 服务完整地址：按当前站点 origin 拼接 */
export function mcpEndpoint(): string {
  return typeof window === 'undefined' ? '/mcp' : `${window.location.origin}/mcp`
}

/** 生成可直接粘贴到 AI 编程助手的 mcpServers JSON */
export function mcpServersJson(token: McpTokenLike): string {
  const header: Record<string, string> = { Authorization: `Bearer ${token.token ?? '<TOKEN>'}` }
  if (token.scope_type === 'PROJECT' && token.project_id) header['X-Project-Id'] = String(token.project_id)
  return JSON.stringify(
    { mcpServers: { 'agent-eval': { url: mcpEndpoint(), type: 'http', headers: header } } },
    null,
    2,
  )
}
