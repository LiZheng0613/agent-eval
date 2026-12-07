<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { usePermissions } from '../composables/usePermissions'

const route = useRoute()
const { canPlatform } = usePermissions()
const ALL_TABS = [
  { name: 'access-users', label: '用户管理', tab: 'users', permission: 'user:read' },
  { name: 'access-roles', label: '角色权限', tab: 'roles', permission: 'role:read' },
  { name: 'access-audit', label: '审计日志', tab: 'audit', permission: 'audit:read' },
]
const tabs = computed(() => ALL_TABS.filter((item) => canPlatform(item.permission)))
</script>

<template>
  <div class="inline-flex flex-wrap items-center gap-1 rounded-tile border border-line bg-white p-1 shadow-tile">
    <RouterLink
      v-for="item in tabs"
      :key="item.name"
      :to="{ name: item.name }"
      class="tab-btn"
      :class="{ 'tab-btn-active': route.meta.accessTab === item.tab }"
    >
      {{ item.label }}
    </RouterLink>
  </div>
</template>
