import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  isPatTokenString,
  isPlatformAdminProfile,
  isRestrictedTokenProfile,
} from '../../src/utils/authIdentity.ts'

test('R1-A04：JWT 幂等系统管理员按 roles 判定为平台管理员', () => {
  const profile = { roles: ['SYSTEM_ADMIN', 'PLATFORM_MEMBER'], permissions: [] }
  assert.equal(isPatTokenString('eyJhbGciOiJIUzI1NiJ9.payload.sig'), false)
  assert.equal(isRestrictedTokenProfile(profile, 'eyJhbGciOiJIUzI1NiJ9.payload.sig'), false)
  assert.equal(isPlatformAdminProfile(profile, 'eyJhbGciOiJIUzI1NiJ9.payload.sig'), true)
})

test('R1-A04：ae_pat_ / ae_adm_ 前缀即使回显 SYSTEM_ADMIN 也不算平台管理员', () => {
  const profile = { roles: ['SYSTEM_ADMIN'], permissions: ['case:read'] }
  for (const token of ['ae_pat_project_123', 'ae_adm_global_456']) {
    assert.equal(isPatTokenString(token), true)
    assert.equal(isRestrictedTokenProfile(profile, token), true)
    assert.equal(isPlatformAdminProfile(profile, token), false)
  }
})

test('R1-A04：后端 is_pat / token_kind / restricted / 受限角色标记均识别为受限令牌', () => {
  const cases = [
    { roles: ['SYSTEM_ADMIN'], is_pat: true },
    { roles: ['SYSTEM_ADMIN'], token_kind: 'PAT' },
    { roles: ['SYSTEM_ADMIN'], restricted: true },
    { roles: ['SYSTEM_ADMIN'], is_restricted: true },
    { roles: [], role: 'RESTRICTED_TOKEN' },
    { roles: [], role: 'PAT' },
  ]
  for (const profile of cases) {
    assert.equal(isRestrictedTokenProfile(profile, 'jwt-token'), true)
    assert.equal(isPlatformAdminProfile(profile, 'jwt-token'), false)
  }
})

test('R1-A04：普通用户与 JWT 普通角色不被误判为受限或管理员', () => {
  const profile = { roles: ['PLATFORM_MEMBER'], role: 'PLATFORM_MEMBER' }
  assert.equal(isRestrictedTokenProfile(profile, 'jwt-token'), false)
  assert.equal(isPlatformAdminProfile(profile, 'jwt-token'), false)
})
