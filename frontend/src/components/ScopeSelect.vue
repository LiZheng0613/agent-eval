<script setup lang="ts">
import { computed } from 'vue'
import { useAuthStore } from '../stores/auth'
import { useWorkspaceStore } from '../stores/workspace'
import type { AssetScope } from '../types'

const model = defineModel<AssetScope>({ required: true })
const auth = useAuthStore()
const workspace = useWorkspaceStore()

// 与后端一致：平台共享仅平台管理员；业务域共享仅同域 QA OWNER/MAINTAINER。
const canDomain = computed(
  () =>
    auth.isAdmin ||
    (workspace.currentProject?.stage === 'QA' &&
      (auth.can('project:manage') || auth.can('case_flow:promote_approve'))),
)
</script>

<template>
  <select v-model="model" class="input" title="资产作用域">
    <option value="STAGE">仅本阶段</option>
    <option v-if="canDomain" value="DOMAIN">业务域共享</option>
    <option v-if="auth.isAdmin" value="PLATFORM">平台共享</option>
  </select>
</template>
