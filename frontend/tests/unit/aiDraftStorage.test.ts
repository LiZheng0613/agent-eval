import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  LEGACY_AI_DRAFT_STORAGE_KEY,
  aiDraftStorageKey,
  clearAiDraftsForUser,
} from '../../src/utils/aiDraftStorage.ts'

function fakeStorage(): Storage {
  const map = new Map<string, string>()
  return {
    get length() {
      return map.size
    },
    clear: () => map.clear(),
    getItem: (key: string) => (map.has(key) ? map.get(key)! : null),
    key: (index: number) => [...map.keys()][index] ?? null,
    removeItem: (key: string) => {
      map.delete(key)
    },
    setItem: (key: string, value: string) => {
      map.set(key, value)
    },
  } as Storage
}

test('AUDIT-034：AI 草稿存储键按用户与项目隔离，不同用户 / 项目互不可见', () => {
  assert.equal(aiDraftStorageKey(1, 10), 'agent-eval:ai-draft:v2:u:1:p:10')
  assert.notEqual(aiDraftStorageKey(1, 10), aiDraftStorageKey(2, 10))
  assert.notEqual(aiDraftStorageKey(1, 10), aiDraftStorageKey(1, 20))
  // 缺少用户 / 项目上下文时使用显式占位，不再退回旧的全局固定键
  assert.equal(aiDraftStorageKey(undefined, undefined), 'agent-eval:ai-draft:v2:u:anon:p:none')
  assert.notEqual(aiDraftStorageKey(undefined, undefined), LEGACY_AI_DRAFT_STORAGE_KEY)
})

test('AUDIT-034：登出清理当前用户跨项目的全部草稿与旧固定键，不影响其他用户', () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  const storage = fakeStorage()
  Object.defineProperty(globalThis, 'localStorage', { value: storage, configurable: true, writable: true })
  try {
    storage.setItem(aiDraftStorageKey(1, 10), '{}')
    storage.setItem(aiDraftStorageKey(1, 20), '{}')
    storage.setItem(aiDraftStorageKey(2, 10), '{}')
    storage.setItem(LEGACY_AI_DRAFT_STORAGE_KEY, '{}')
    storage.setItem('agent_eval_last_project', 'ask-bill-dev')

    const removed = clearAiDraftsForUser(1)
    assert.equal(removed, 3)
    assert.equal(storage.getItem(aiDraftStorageKey(1, 10)), null)
    assert.equal(storage.getItem(aiDraftStorageKey(1, 20)), null)
    assert.equal(storage.getItem(LEGACY_AI_DRAFT_STORAGE_KEY), null)
    // 其他用户的草稿与非草稿键不受影响
    assert.equal(storage.getItem(aiDraftStorageKey(2, 10)), '{}')
    assert.equal(storage.getItem('agent_eval_last_project'), 'ask-bill-dev')
  } finally {
    if (original) Object.defineProperty(globalThis, 'localStorage', original)
    else Reflect.deleteProperty(globalThis, 'localStorage')
  }
})
