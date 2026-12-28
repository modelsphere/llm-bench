<template>
  <section class="rounded-md border border-gray-200 p-4 space-y-3 text-sm">
    <h3 v-if="sealed" class="font-medium">{{ $t('editor.sealedCatalog') }}</h3>
    <button v-else type="button" class="font-medium text-indigo-700 disabled:opacity-50"
      :disabled="busy || !modules.length" @click="preview">
      {{ $t('editor.previewCatalog') }}
    </button>
    <p v-if="sealed && !catalog" class="text-gray-600">{{ $t('editor.legacyCatalog') }}</p>
    <p v-if="failed" role="alert" class="text-red-700">{{ $t('editor.catalogError') }}</p>
    <details v-for="item in catalog?.instances" :key="item.instance">
      <summary class="cursor-pointer font-medium">{{ item.instance }}</summary>
      <p v-if="item.capabilities === null">{{ $t('editor.undeclaredMetrics') }}</p>
      <p v-else-if="!item.capabilities.length">{{ $t('editor.noMetrics') }}</p>
      <div v-for="(cap, index) in item.capabilities" :key="index"
        class="py-2 border-b last:border-0 break-words">
        <strong>{{ definitions.get(cap.id)?.name }}</strong> ({{ definitions.get(cap.id)?.unit }})
        <code class="ml-1 text-xs">{{ cap.id }}</code>
        <p v-if="cap.statistics.length">{{ cap.statistics.join(' · ') }}</p>
        <p v-for="(values, key) in cap.dimensions" :key="key">
          {{ key }} · {{ values.join(', ') }}
        </p>
        <p class="text-gray-600">{{ definitions.get(cap.id)?.description }} {{ cap.description }}</p>
      </div>
    </details>
  </section>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { benchmarksApi, type DraftModule, type MetricCatalog } from '@/api/client'

const props = defineProps<{
  modules: DraftModule[]
  measurementOnly: boolean
  sealed: boolean
  snapshot: MetricCatalog | null
}>()
const emit = defineEmits<{ preview: [digest: string | null] }>()
const draft = ref<MetricCatalog | null>(null)
const catalog = computed(() => props.sealed ? props.snapshot : draft.value)
const definitions = computed(() => new Map(catalog.value?.definitions.map(d => [d.id, d])))
const busy = ref(false)
const failed = ref(false)
let generation = 0
onUnmounted(() => { generation++ })

watch(() => [props.modules, props.sealed, props.measurementOnly], () => {
  generation++
  emit('preview', null)
  draft.value = null
  busy.value = failed.value = false
}, { deep: true })

async function preview() {
  const request = ++generation
  busy.value = true
  failed.value = false
  emit('preview', null)
  draft.value = null
  try {
    const { data } = await benchmarksApi.preview(props.modules, props.measurementOnly)
    if (request === generation) {
      draft.value = data.metric_catalog
      emit('preview', data.preview_digest)
    }
  } catch {
    if (request === generation) failed.value = true
  } finally {
    if (request === generation) busy.value = false
  }
}
</script>
