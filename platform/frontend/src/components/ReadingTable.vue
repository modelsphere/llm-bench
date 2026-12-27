<template>
  <dl class="text-xs divide-y divide-gray-100">
    <div v-for="(row, i) in rows" :key="i"
         class="grid gap-x-4 gap-y-1 sm:grid-cols-[1fr_auto] px-3 py-2 bg-gray-50">
      <dt class="text-gray-600 break-all" :title="definitions.get(row.id)?.description">
        <code>{{ refLabel(row) }}</code>
        <span v-if="row.source" class="ml-2">{{ t('evidence.source', { source: row.source }) }}</span>
      </dt>
      <dd class="font-mono" :class="row.value == null ? 'text-amber-800' : 'text-gray-900'">{{ value(row) }}</dd>
    </div>
  </dl>
</template>

<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { Reading } from '@/utils/measurements'

defineProps<{
  rows: Reading[]
  definitions: Map<string, { description: string }>
  refLabel: (r: Reading) => string
  value: (r: Reading) => string
}>()
const { t } = useI18n()
</script>
