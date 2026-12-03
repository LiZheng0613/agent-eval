<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { workspaceApi } from '../../api'
import { ApiError } from '../../api/client'
import { useToastStore } from '../../stores/toast'
import { useWorkspaceStore } from '../../stores/workspace'

const workspace = useWorkspaceStore()
const toast = useToastStore()

const form = reactive({
  code: '',
  name: '',
  description: '',
  provision_default_projects: true,
})
const saving = ref(false)
const toggling = ref<number | null>(null)

const groups = computed(() => workspace.domains)

async function toggleDomain(domain: { id: number; is_active: boolean }): Promise<void> {
  toggling.value = domain.id
  try {
    await workspaceApi.updateDomain(domain.id, { is_active: !domain.is_active })
    await workspace.loadWorkspaces(true)
    toast.success(domain.is_active ? '业务域已停用' : '业务域已启用')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '更新业务域失败')
  } finally {
    toggling.value = null
  }
}

onMounted(() => {
  void workspace.loadWorkspaces(true)
})

async function createDomain(): Promise<void> {
  if (!form.code.trim() || !form.name.trim()) {
    toast.error('请填写业务域编码与名称')
    return
  }
  saving.value = true
  try {
    await workspaceApi.createDomain({
      code: form.code.trim(),
      name: form.name.trim(),
      description: form.description.trim() || undefined,
      provision_default_projects: form.provision_default_projects,
    })
    form.code = ''
    form.name = ''
    form.description = ''
    await workspace.loadWorkspaces()
    toast.success('业务域已创建')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '创建业务域失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <section class="space-y-5">
    <header class="flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 class="text-[22px] font-semibold tracking-[-0.02em] text-ink">业务域与项目</h1>
        <p class="mt-1 text-[12px] text-slate-500">
          一键创建 Agent 业务域，并自动初始化 DEV / QA 双项目。
        </p>
      </div>
    </header>

    <div class="rounded-tile border border-line bg-white p-5 shadow-rail">
      <h2 class="text-[14px] font-semibold text-ink">新建 Agent 业务域</h2>
      <div class="mt-4 grid gap-3 sm:grid-cols-4">
        <label class="text-[12px] text-slate-600">
          编码
          <input v-model="form.code" class="input mt-1" placeholder="ask-bill" />
        </label>
        <label class="text-[12px] text-slate-600">
          名称
          <input v-model="form.name" class="input mt-1" placeholder="问账" />
        </label>
        <label class="text-[12px] text-slate-600 sm:col-span-2">
          描述
          <input v-model="form.description" class="input mt-1" placeholder="可选" />
        </label>
      </div>
      <label class="mt-3 flex items-center gap-2 text-[12px] text-slate-600">
        <input v-model="form.provision_default_projects" type="checkbox" />
        同时创建 {{ form.code || '{code}' }}-dev 与 {{ form.code || '{code}' }}-qa
      </label>
      <button class="btn-primary btn-sm mt-4" :disabled="saving" @click="createDomain">
        创建业务域
      </button>
    </div>

    <div class="grid gap-4 lg:grid-cols-2">
      <div
        v-for="group in groups"
        :key="group.domain.id"
        class="rounded-tile border border-line bg-white p-5 shadow-rail"
      >
        <div class="flex items-center justify-between">
          <div>
            <h3 class="text-[15px] font-semibold text-ink">
              {{ group.domain.name }}
              <span
                v-if="!group.domain.is_active"
                class="ml-2 rounded-full border border-rose-200 bg-rose-50 px-2 py-0.5 text-[10px] font-semibold text-rose-700"
              >
                已停用
              </span>
            </h3>
            <p class="font-mono text-[11px] text-slate-500">{{ group.domain.code }}</p>
          </div>
          <div class="flex items-center gap-2">
            <span class="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] text-slate-600">
              {{ group.projects.length }} 个项目
            </span>
            <button
              class="btn btn-xs"
              :disabled="toggling === group.domain.id"
              @click="toggleDomain(group.domain)"
            >
              {{ group.domain.is_active ? '停用' : '启用' }}
            </button>
          </div>
        </div>
        <ul class="mt-3 space-y-2 text-[12px]">
          <li
            v-for="project in group.projects"
            :key="project.id"
            class="flex items-center justify-between rounded-lg border border-line-soft px-3 py-2"
          >
            <span>
              <strong class="text-ink">{{ project.name }}</strong>
              <span class="ml-2 font-mono text-[11px] text-slate-500">{{ project.code }}</span>
            </span>
            <span
              class="rounded-full border px-2 py-0.5 text-[10px] font-semibold"
              :class="
                project.stage === 'QA'
                  ? 'border-violet-200 bg-violet-50 text-violet-700'
                  : 'border-sky-200 bg-sky-50 text-sky-700'
              "
            >
              {{ project.stage }}
            </span>
          </li>
        </ul>
      </div>
    </div>
  </section>
</template>
