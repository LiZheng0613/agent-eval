/**
 * 入驻中心「批量申请加入团队」逐条容错提交（AUDIT-033）。
 *
 * 此前按 for 循环串行 await，任一项目失败即中断：已成功的项目仍留在选中列表里，
 * 再次提交会命中后端 dedupe 409，后续项目永远提交不到。现改为 Promise.allSettled
 * 逐条收集结果：成功项由调用方立即从选中列表移除，失败项保留并逐条提示原因。
 */
import type { JoinRequestItem } from '../types'

export interface JoinProjectSubmission {
  projectId: number
  requestedRoleId: number
  reason: string
}

export interface JoinProjectOutcome {
  /** 提交成功的项目 id（调用方应从 selectedProjects 中移除） */
  succeeded: number[]
  /** 提交失败的项目及原因（调用方应保留选中并逐条提示） */
  failed: Array<{ projectId: number; message: string }>
}

export type CreateJoinRequest = (payload: {
  target_type: 'PROJECT'
  requested_role_id: number
  project_id: number
  reason: string | null
}) => Promise<unknown>

function errorMessage(exc: unknown, fallback: string): string {
  if (exc && typeof exc === 'object' && 'message' in exc && typeof (exc as { message: unknown }).message === 'string') {
    const message = (exc as { message: string }).message
    if (message.trim()) return message
  }
  return fallback
}

/**
 * 并发提交每个选中项目的加入申请；绝不因单项失败而中断其余项目。
 * 返回成功 / 失败清单，由调用方决定如何更新选中状态与提示。
 */
export async function submitProjectJoinRequests(
  create: CreateJoinRequest,
  submissions: JoinProjectSubmission[],
): Promise<JoinProjectOutcome> {
  if (!submissions.length) return { succeeded: [], failed: [] }
  const settled = await Promise.allSettled(
    submissions.map((item) =>
      create({
        target_type: 'PROJECT',
        requested_role_id: item.requestedRoleId,
        project_id: item.projectId,
        reason: item.reason || null,
      }),
    ),
  )
  const outcome: JoinProjectOutcome = { succeeded: [], failed: [] }
  settled.forEach((result, index) => {
    const { projectId } = submissions[index]
    if (result.status === 'fulfilled') outcome.succeeded.push(projectId)
    else outcome.failed.push({ projectId, message: errorMessage(result.reason, '提交申请失败') })
  })
  return outcome
}

/** 提交后从选中列表移除已成功项目，失败项目保留。 */
export function applyJoinOutcomeToSelection(selected: number[], outcome: JoinProjectOutcome): number[] {
  const succeeded = new Set(outcome.succeeded)
  return selected.filter((id) => !succeeded.has(id))
}

/** 目录项目的 pending 标记按最新「我的申请」重算，避免过期标记导致重复提交。 */
export function pendingProjectIdsFromRequests(requests: JoinRequestItem[]): Set<number> {
  const ids = new Set<number>()
  for (const item of requests) {
    if (item.status !== 'PENDING') continue
    if (item.target_type === 'PROJECT' && typeof item.project_id === 'number') ids.add(item.project_id)
  }
  return ids
}
