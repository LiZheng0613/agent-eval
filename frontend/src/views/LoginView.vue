<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ApiError } from '../api/client'
import { onboardingApi } from '../api/onboarding'
import { firstAccessiblePath } from '../router'
import { useAuthStore } from '../stores/auth'
import { useWorkspaceStore } from '../stores/workspace'
import { APP_DESCRIPTION, APP_NAME, APP_SUBTITLE } from '../utils/branding'

const auth = useAuthStore()
const workspace = useWorkspaceStore()
const router = useRouter()
const route = useRoute()

type Tab = 'login' | 'register'
const tab = ref<Tab>(route.meta.authTab === 'register' || route.path === '/register' ? 'register' : 'login')

// ARCH-001 §6.1：移除硬编码预填 admin / admin123
const username = ref('')
const password = ref('')
const localError = ref<string | null>(null)
const info = ref<string | null>(null)

// 注册表单
const regUsername = ref('')
const regDisplayName = ref('')
const regPassword = ref('')
const regPasswordConfirm = ref('')
const showRegPassword = ref(false)
const showRegPasswordConfirm = ref(false)
const regEmail = ref('')
const inviteCode = ref(typeof route.query.invite === 'string' ? route.query.invite : '')
const registration = ref<Awaited<ReturnType<typeof onboardingApi.registrationConfig>> | null>(null)
const passwordMin = computed(() => registration.value?.password_min_length ?? 8)
const registerClosed = computed(() => registration.value?.mode === 'DISABLED')
const registerInviteOnly = computed(() => registration.value?.mode === 'INVITE_ONLY')

onMounted(async () => {
  try {
    registration.value = await onboardingApi.registrationConfig()
  } catch {
    registration.value = null
  }
  // DISABLED 模式下不存在自助注册入口：强制回到登录 Tab
  if (registration.value?.mode === 'DISABLED') {
    tab.value = 'login'
    if (route.path === '/register') void router.replace({ name: 'login' })
  }
})

async function afterAuth(target?: string): Promise<void> {
  const raw = target ?? (typeof route.query.redirect === 'string' ? route.query.redirect : '')
  // 仅允许同源相对路径跳转，防止开放重定向；未指定或根路径无权时落到首个有权限页面
  const safeRedirect = raw.startsWith('/') && !raw.startsWith('//') ? raw : ''
  // 先加载工作空间（/workspaces/my）再计算落地页：普通项目成员直接进入工作台，
  // 零项目用户才落到 /onboarding（避免误跳入驻中心）。加载失败不阻断登录流程。
  try {
    await workspace.loadWorkspaces()
  } catch {
    // 后端不可达或无权限时交给路由守卫继续处理
  }
  const landing = safeRedirect && safeRedirect !== '/' ? safeRedirect : firstAccessiblePath(auth, workspace)
  await router.replace(landing)
}

async function submit(): Promise<void> {
  localError.value = null
  info.value = null
  if (!username.value.trim() || !password.value) {
    localError.value = '请输入账号与密码'
    return
  }
  try {
    await auth.login(username.value.trim(), password.value)
    await afterAuth()
  } catch (exc) {
    localError.value = exc instanceof ApiError ? exc.message : '登录失败，请稍后重试'
  }
}

async function submitRegister(): Promise<void> {
  localError.value = null
  info.value = null
  if (!regUsername.value.trim() || !regDisplayName.value.trim() || !regPassword.value) {
    localError.value = '请填写账号、显示名与密码'
    return
  }
  if (regPassword.value !== regPassword.value.trim()) {
    localError.value = '密码首尾不能包含空白字符'
    return
  }
  if (new TextEncoder().encode(regPassword.value).length > 72) {
    localError.value = '密码过长：UTF-8 编码后不能超过 72 字节（约 24 个汉字）'
    return
  }
  if (regPassword.value.length < passwordMin.value) {
    localError.value = `密码长度不能少于 ${passwordMin.value} 位`
    return
  }
  if (regPassword.value !== regPasswordConfirm.value) {
    localError.value = '两次输入的密码不一致'
    return
  }
  if (registerInviteOnly.value && !inviteCode.value.trim()) {
    localError.value = '当前仅限邀请码注册，请填写团队或项目邀请码'
    return
  }
  try {
    const status = await auth.register({
      username: regUsername.value.trim(),
      display_name: regDisplayName.value.trim(),
      password: regPassword.value,
      email: regEmail.value.trim() || null,
      invite_code: inviteCode.value.trim() || null,
    })
    if (status === 'ACTIVE') {
      // 注册激活后同样先加载工作空间：邀请码注册已入组的用户直接进入工作台，零项目再落 /onboarding
      await afterAuth()
      return
    }
    info.value = '账号已创建，等待管理员审批后方可登录。'
    tab.value = 'login'
  } catch (exc) {
    localError.value = exc instanceof ApiError ? exc.message : '注册失败，请稍后重试'
  }
}
</script>

<template>
  <div class="relative flex min-h-screen items-center justify-center overflow-hidden bg-canvas px-4 py-10">
    <div class="pointer-events-none absolute -left-32 top-0 h-80 w-80 rounded-full bg-indigo-200/40 blur-3xl" />
    <div class="pointer-events-none absolute -right-28 bottom-0 h-80 w-80 rounded-full bg-sky-200/40 blur-3xl" />

    <div class="relative grid w-full max-w-5xl gap-8 lg:grid-cols-[1.05fr_1fr] lg:items-center">
      <div class="hidden lg:block">
        <div class="flex items-center gap-3">
          <div
            class="flex h-11 w-11 items-center justify-center rounded-[13px] bg-gradient-to-br from-indigo-500 to-indigo-600 text-lg font-bold text-white shadow-[0_12px_28px_-16px_rgba(79,70,229,0.9)]"
          >
            A
          </div>
          <div>
            <p class="text-sm font-semibold leading-tight text-ink">{{ APP_NAME }}</p>
            <p class="text-[9.5px] font-medium uppercase tracking-[0.14em] text-slate-600">
              {{ APP_SUBTITLE }}
            </p>
          </div>
        </div>

        <h1 class="mt-8 text-[34px] font-semibold leading-[1.18] tracking-[-0.03em] text-ink">
          Agent 评测<br />自动化回归平台
        </h1>
        <p class="mt-4 max-w-md text-[13px] leading-relaxed text-slate-500">
          {{ APP_DESCRIPTION }}
        </p>

        <ul class="mt-7 grid gap-2.5 text-xs text-slate-600">
          <li class="flex items-center gap-2.5 rounded-xl border border-line bg-white px-3 py-2.5 shadow-tile">
            <span class="h-1.5 w-1.5 rounded-full bg-indigo-500" aria-hidden="true" />用例版本 Diff 与一键回滚
          </li>
          <li class="flex items-center gap-2.5 rounded-xl border border-line bg-white px-3 py-2.5 shadow-tile">
            <span class="h-1.5 w-1.5 rounded-full bg-sky-500" aria-hidden="true" />WebSocket 实时批量执行大盘
          </li>
          <li class="flex items-center gap-2.5 rounded-xl border border-line bg-white px-3 py-2.5 shadow-tile">
            <span class="h-1.5 w-1.5 rounded-full bg-emerald-500" aria-hidden="true" />三层权限 · 跨团队协作 · 黄金用例盲测
          </li>
        </ul>
      </div>

      <div class="card w-full p-6 sm:p-7">
        <div class="flex gap-1 rounded-xl bg-canvas p-1 text-[12px] font-medium">
          <button
            type="button"
            class="flex-1 rounded-lg py-1.5 transition"
            :class="tab === 'login' ? 'bg-white text-ink shadow-xs' : 'text-slate-500 hover:text-ink'"
            @click="tab = 'login'; localError = null; info = null"
          >
            登录
          </button>
          <button
            v-if="!registerClosed"
            type="button"
            class="flex-1 rounded-lg py-1.5 transition"
            :class="tab === 'register' ? 'bg-white text-ink shadow-xs' : 'text-slate-500 hover:text-ink'"
            @click="tab = 'register'; localError = null; info = null"
          >
            自助注册
          </button>
        </div>

        <template v-if="tab === 'login'">
          <p class="eyebrow mt-5">Sign in · 控制台</p>
          <h2 class="mt-2 text-xl font-semibold tracking-[-0.02em] text-ink">登录 {{ APP_NAME }}</h2>
          <p class="mt-1 text-xs text-slate-500">使用平台账号进入评测控制台</p>

          <form class="mt-6 space-y-4" @submit.prevent="submit">
            <div>
              <label class="label" for="username">账号</label>
              <input
                id="username"
                v-model="username"
                class="input"
                autocomplete="username"
                placeholder="请输入账号"
                :disabled="auth.loading"
              />
            </div>
            <div>
              <label class="label" for="password">密码</label>
              <input
                id="password"
                v-model="password"
                class="input"
                type="password"
                autocomplete="current-password"
                placeholder="请输入密码"
                :disabled="auth.loading"
              />
            </div>
            <p
              v-if="info"
              class="rounded-xl border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-700"
            >
              {{ info }}
            </p>
            <p
              v-if="localError"
              class="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
            >
              {{ localError }}
            </p>
            <button type="submit" class="btn-primary w-full" :disabled="auth.loading">
              <svg
                v-if="auth.loading"
                class="h-4 w-4 animate-spin"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="2"
              >
                <path stroke-linecap="round" d="M12 3a9 9 0 1 0 9 9" />
              </svg>
              {{ auth.loading ? '登录中…' : '进入控制台' }}
            </button>
          </form>
        </template>

        <template v-else>
          <p class="eyebrow mt-5">Sign up · 自助注册</p>
          <h2 class="mt-2 text-xl font-semibold tracking-[-0.02em] text-ink">创建平台账号</h2>
          <p class="mt-1 text-xs text-slate-500">
            <template v-if="registration?.mode === 'INVITE_ONLY'">当前仅限邀请码注册：请输入负责人分享的邀请码。</template>
            <template v-else-if="registration?.mode === 'APPROVAL'">无邀请码注册的账号需管理员审批后方可登录；携带邀请码可直接激活加入。</template>
            <template v-else>注册即激活，仅绑定普通平台成员；可携带邀请码直接加入团队或项目。</template>
          </p>

          <p v-if="registerClosed" class="mt-4 rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-700">
            自助注册已关闭，请联系管理员创建账号。
          </p>

          <form v-else class="mt-6 space-y-4" @submit.prevent="submitRegister">
            <div class="grid gap-3 sm:grid-cols-2">
              <div>
                <label class="label" for="reg-username">账号</label>
                <input id="reg-username" v-model="regUsername" class="input" autocomplete="username" placeholder="字母、数字、下划线，3–32 位" />
              </div>
              <div>
                <label class="label" for="reg-display">显示名</label>
                <input id="reg-display" v-model="regDisplayName" class="input" maxlength="64" placeholder="姓名或昵称" />
              </div>
            </div>
            <div class="grid gap-3 sm:grid-cols-2">
              <div>
                <label class="label" for="reg-email">邮箱（可选）</label>
                <input id="reg-email" v-model="regEmail" class="input" type="email" autocomplete="email" placeholder="name@example.com" />
              </div>
              <div>
                <label class="label" for="reg-invite">邀请码{{ registerInviteOnly ? '（必填）' : '（可选）' }}</label>
                <input
                  id="reg-invite"
                  v-model="inviteCode"
                  class="input font-mono uppercase"
                  :required="registerInviteOnly"
                  :placeholder="registerInviteOnly ? '请输入团队 / 项目邀请码' : '团队 / 项目邀请码'"
                />
              </div>
            </div>
            <div class="grid gap-3 sm:grid-cols-2">
              <div>
                <label class="label" for="reg-password">密码</label>
                <div class="relative">
                  <input
                    id="reg-password"
                    v-model="regPassword"
                    class="input pr-10"
                    :type="showRegPassword ? 'text' : 'password'"
                    autocomplete="new-password"
                    :placeholder="`至少 ${passwordMin} 位`"
                  />
                  <button
                    type="button"
                    class="absolute inset-y-0 right-0 grid w-10 place-items-center text-slate-400 transition hover:text-ink"
                    :aria-label="showRegPassword ? '隐藏密码' : '显示密码'"
                    :title="showRegPassword ? '隐藏密码' : '显示密码'"
                    @click="showRegPassword = !showRegPassword"
                  >
                    <svg v-if="showRegPassword" class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M3 3l18 18M10.6 10.6a2 2 0 0 0 2.8 2.8M9.4 5.3A9.9 9.9 0 0 1 12 5c5 0 9 4.5 9 7 0 .9-.7 2.1-1.9 3.2M6.3 6.3C4 7.8 3 9.6 3 12c0 2.5 4 7 9 7 1.2 0 2.3-.2 3.3-.6" />
                    </svg>
                    <svg v-else class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M3 12s3.5-7 9-7 9 7 9 7-3.5 7-9 7-9-7-9-7Z" />
                      <circle cx="12" cy="12" r="2.6" />
                    </svg>
                  </button>
                </div>
              </div>
              <div>
                <label class="label" for="reg-password-confirm">确认密码</label>
                <div class="relative">
                  <input
                    id="reg-password-confirm"
                    v-model="regPasswordConfirm"
                    class="input pr-10"
                    :type="showRegPasswordConfirm ? 'text' : 'password'"
                    autocomplete="new-password"
                    placeholder="请再次输入密码"
                  />
                  <button
                    type="button"
                    class="absolute inset-y-0 right-0 grid w-10 place-items-center text-slate-400 transition hover:text-ink"
                    :aria-label="showRegPasswordConfirm ? '隐藏密码' : '显示密码'"
                    :title="showRegPasswordConfirm ? '隐藏密码' : '显示密码'"
                    @click="showRegPasswordConfirm = !showRegPasswordConfirm"
                  >
                    <svg v-if="showRegPasswordConfirm" class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M3 3l18 18M10.6 10.6a2 2 0 0 0 2.8 2.8M9.4 5.3A9.9 9.9 0 0 1 12 5c5 0 9 4.5 9 7 0 .9-.7 2.1-1.9 3.2M6.3 6.3C4 7.8 3 9.6 3 12c0 2.5 4 7 9 7 1.2 0 2.3-.2 3.3-.6" />
                    </svg>
                    <svg v-else class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M3 12s3.5-7 9-7 9 7 9 7-3.5 7-9 7-9-7-9-7Z" />
                      <circle cx="12" cy="12" r="2.6" />
                    </svg>
                  </button>
                </div>
              </div>
            </div>
            <p
              v-if="localError"
              class="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
            >
              {{ localError }}
            </p>
            <button type="submit" class="btn-primary w-full" :disabled="auth.loading">
              {{ auth.loading ? '注册中…' : '注册并进入' }}
            </button>
          </form>
        </template>
      </div>
    </div>
  </div>
</template>
