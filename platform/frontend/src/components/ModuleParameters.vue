<template>
  <dl class="text-xs font-mono divide-y divide-gray-100">
    <div v-for="(value, key) in params" :key="key" class="grid gap-x-4 gap-y-1 sm:grid-cols-2 py-1">
      <dt class="text-gray-600 break-all" :title="schema?.properties?.[key]?.description">{{ key }}</dt>
      <dd class="text-gray-900 sm:text-right break-all">{{ paramText(key, value) }}</dd>
    </div>
  </dl>
</template>

<script setup lang="ts">
import { paramText } from '@/utils/moduleParameters'

defineProps<{
  params: Record<string, unknown>
  schema?: Record<string, any>
}>()
</script>
