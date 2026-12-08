<script setup lang="ts">
import { computed } from 'vue'
import { useAuthStore } from '../stores/auth'
import { useWorkspaceStore } from '../stores/workspace'
import type { AssetScope } from '../types'
import SelectButton from './SelectButton.vue'

const model = defineModel<AssetScope>({ required: true })
const auth = useAuthStore()
const workspace = useWorkspaceStore()

// 与后端一致：平台共享仅平台管理员；业务域共享由后端 can_manage_domain 计算。
const canDomain = computed(
  () => auth.isAdmin || Boolean(workspace.currentProject?.can_manage_domain),
)
</script>

<template>
  <select v-model="model" class="input" title="共享范围">
    <SelectButton />
    <option value="STAGE">仅本团队</option>
    <option v-if="canDomain" value="DOMAIN">项目共享</option>
    <option v-if="auth.isAdmin" value="PLATFORM">平台共享</option>
  </select>
</template>
