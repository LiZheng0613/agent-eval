import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  CURRENT_USER_KEY,
  lastWorkspaceStorageKey,
  readLastWorkspace,
  resolveRestoredProject,
  writeLastWorkspace,
} from '../../src/utils/lastWorkspace.ts'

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

function withFakeStorage(run: (storage: Storage) => void): void {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  const storage = fakeStorage()
  Object.defineProperty(globalThis, 'localStorage', {
    value: storage,
    configurable: true,
    writable: true,
  })
  try {
    run(storage)
  } finally {
    if (original) Object.defineProperty(globalThis, 'localStorage', original)
    else Reflect.deleteProperty(globalThis, 'localStorage')
  }
}

test('上次项目按账号隔离：同账号退出后保留，换账号不继承', () => {
  withFakeStorage((storage) => {
    storage.setItem(CURRENT_USER_KEY, 'alice')
    writeLastWorkspace('ask-bill-qa')
    assert.equal(readLastWorkspace()?.code, 'ask-bill-qa')
    assert.equal(storage.getItem(lastWorkspaceStorageKey('alice')), 'ask-bill-qa')

    // 模拟登出：只清当前登录账号，不删除上次项目记忆
    storage.removeItem(CURRENT_USER_KEY)
    assert.equal(readLastWorkspace('alice')?.code, 'ask-bill-qa')

    // 换另一个账号：默认读不到 alice 的项目，写入也互不影响
    storage.setItem(CURRENT_USER_KEY, 'bob')
    assert.equal(readLastWorkspace(), null)
    writeLastWorkspace('bob-dev')
    assert.equal(readLastWorkspace()?.code, 'bob-dev')
    assert.equal(readLastWorkspace('alice')?.code, 'ask-bill-qa')
  })
})

test('登录名大小写归一化，避免同一账号读写不同键', () => {
  withFakeStorage((storage) => {
    storage.setItem(CURRENT_USER_KEY, 'Alice')
    writeLastWorkspace('ask-bill-dev')
    assert.equal(storage.getItem(lastWorkspaceStorageKey('alice')), 'ask-bill-dev')
    assert.equal(readLastWorkspace('ALICE')?.code, 'ask-bill-dev')
  })
})

test('从旧版本全局键迁移到账号级键，且未登录时不迁移', () => {
  withFakeStorage((storage) => {
    storage.setItem('agent_eval_last_project', 'ask-bill-qa')
    // 没有登录账号时无法确定归属，不读取也不迁移
    assert.equal(readLastWorkspace(), null)
    assert.equal(storage.getItem('agent_eval_last_project'), 'ask-bill-qa')

    storage.setItem(CURRENT_USER_KEY, 'alice')
    assert.equal(readLastWorkspace()?.code, 'ask-bill-qa')
    assert.equal(storage.getItem('agent_eval_last_project'), null)
    assert.equal(storage.getItem(lastWorkspaceStorageKey('alice')), 'ask-bill-qa')
  })
})

test('恢复项目优先级：上次项目 → 后端 current_project_id → 第一个可访问项目', () => {
  const projects = [
    { id: 1, code: 'ask-bill-dev' },
    { id: 2, code: 'ask-bill-qa' },
  ]
  assert.equal(resolveRestoredProject(projects, 'ask-bill-qa', 1)?.code, 'ask-bill-qa')
  // 上次项目已失去权限时回退到后端当前项目
  assert.equal(resolveRestoredProject(projects, 'removed-project', 2)?.code, 'ask-bill-qa')
  // 两者都不可用时回退到第一个可访问项目
  assert.equal(resolveRestoredProject(projects, null, null)?.code, 'ask-bill-dev')
  assert.equal(resolveRestoredProject([], 'ask-bill-qa', 1), null)
})
