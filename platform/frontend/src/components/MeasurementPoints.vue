<template>
  <section class="p-4 text-sm space-y-2 border-b border-gray-100" data-testid="measurement-points">
    <h4 class="font-semibold text-gray-900">{{ t('evidence.points') }}</h4>
    <template v-if="summary.points.length">
      <div v-if="summary.auto && !canceled" class="rounded px-3 py-2 space-y-1"
           :class="!summary.final || summary.nativeSlo === false ? 'bg-amber-50 text-amber-950' : 'bg-slate-50 text-slate-800'">
        <p>
          {{ summary.final ? t('evidence.confirmed', { id: summary.final.id, axes: coordinates(summary.final.axes) }) : t('evidence.unconfirmed') }}
          <span v-if="summary.extension?.stop_reason"> · {{ reason(summary.extension.stop_reason) }}</span>
        </p>
        <p v-if="summary.reported && summary.nativeSlo != null && summary.reported.id === summary.final?.id" class="font-medium">
          {{ t(summary.nativeSlo ? 'evidence.reportMet' : 'evidence.reportMiss', { id: summary.reported.id }) }}
        </p>
        <p v-if="summary.final && (summary.nativeSlo == null || summary.final.id !== summary.reported?.id)">
          {{ t('evidence.sloUnchecked') }}
        </p>
        <div v-if="targets.length" class="pt-1 text-xs">
          <p class="font-medium">{{ t('evidence.searchTargets') }}</p>
          <p v-for="{ reading, operator, limit } in targets" :key="reading.id" class="mt-1 break-words">
            <code>{{ refLabel(reading) }}</code> {{ operator }} {{ readingValue(limit, definitions.get(reading.id)?.unit) }}
            · {{ t('evidence.observed') }} <strong>{{ value(reading) }}</strong>
          </p>
        </div>
      </div>
      <p v-if="summary.grid" class="text-gray-700">
        {{ t('evidence.requested') }} · {{ summary.grid.axis }} = {{ summary.grid.levels.join(', ') }}
        <span v-if="summary.unrecorded.length" class="text-amber-800">
          · {{ t('evidence.unrecorded', { levels: summary.unrecorded.join(', ') }) }}
        </span>
      </p>
      <p v-if="run.module_name === 'bfcl_v4'" class="text-gray-700 text-xs">
        {{ t('evidence.bfclConcurrency') }} {{ t('evidence.bfclTiming') }}
      </p>
      <p v-if="entries.some(row => row.native)" class="text-gray-700 text-xs">{{ t('evidence.bfclSelection') }}</p>
      <p class="text-gray-500 text-xs">{{ t('evidence.expand') }}</p>
      <details v-for="{ point, guide, native, reported } in entries" :key="point.id" class="rounded border border-gray-200">
        <summary class="px-3 py-2 cursor-pointer hover:bg-gray-50">
          <span class="font-medium text-gray-800">#{{ point.id }} · {{ t('evidence.phase.' + point.phase) }}</span>
          <span v-if="coordinates(point.axes)" class="font-mono text-xs break-all"> · {{ coordinates(point.axes) }}</span>
          <span class="text-xs font-medium" :class="point.status === 'completed' ? 'text-slate-600' : 'text-red-700'">
            · {{ t('evidence.status.' + point.status) }}
            <template v-if="pointReason(point)"> · {{ pointReason(point) }}</template>
          </span>
          <span v-if="point.id === summary.final?.id" class="text-xs font-medium text-slate-700"> · {{ t('evidence.final') }}</span>
          <span v-if="reported" class="text-xs font-medium text-indigo-700"> · {{ t('evidence.reported') }}</span>
          <span v-if="guide?.truncated" class="text-xs font-medium text-amber-800">
            · {{ t('evidence.truncated') }}
          </span>
          <span v-if="native" class="text-xs"
                :class="native.state === 'eligible' ? 'text-slate-700' : 'text-amber-800'">
            · {{ t('evidence.bfclLevel.' + native.state) }}
            <template v-if="native.issue"> · {{ t('evidence.collection.' + native.issue.kind, { metric: native.issue.metric }) }}</template>
            <code v-if="native.totalTpm != null"> · total_tpm = {{ native.totalTpm }}</code>
          </span>
          <span v-if="missing(point)" class="text-xs text-amber-800"> · {{ t('evidence.missing', { count: missing(point) }) }}</span>
          <span v-for="(issue, index) in summary.collectionIssues.get(point.id)" :key="index"
                class="block mt-1 text-xs text-amber-800 break-words">
            {{ t('evidence.collection.' + issue.kind, { metric: issue.metric }) }}
          </span>
          <span v-if="point.readings.length" class="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs text-gray-600">
            <span v-for="(r, i) in highlights(point.readings)" :key="i" class="break-all">
              {{ refLabel(r) }}
              <strong class="text-gray-800">{{ value(r, true) }}</strong>
            </span>
          </span>
        </summary>
        <p v-if="guide && (guide.values.length || guide.durationOnly)" class="flex flex-wrap gap-x-4 gap-y-1 px-3 pb-2 text-xs text-gray-700">
          <span v-if="guide.durationOnly">{{ t('evidence.durationOnly') }}</span>
          <span v-for="item in guide.values" :key="item.key">
            {{ t('evidence.conditions.' + item.key, { value: item.value }) }}
          </span>
        </p>
        <ReadingTable v-if="point.readings.length" :rows="point.readings" :definitions="definitions" :ref-label="refLabel" :value="value" />
        <p v-else class="px-3 pb-2 text-gray-500 text-xs">{{ t('evidence.noReadings') }}</p>
      </details>
    </template>
    <template v-else-if="summary.historical">
      <p class="text-amber-900 bg-amber-50 rounded px-3 py-2">
        {{ t('evidence.historical') }}
        <span v-if="summary.historical.reported_concurrency != null">
          {{ t('evidence.historicalReported', { level: summary.historical.reported_concurrency }) }}
        </span>
        <span v-if="summary.historical.confirmation === 'unknown'">{{ t('evidence.unknownConfirmation') }}</span>
      </p>
      <details v-for="(point, index) in summary.historical.points" :key="index" class="rounded border border-gray-200">
        <summary class="cursor-pointer px-3 py-2 text-gray-800 hover:bg-gray-50">
          {{ point.concurrency == null ? t('evidence.unknownAxis') : 'concurrency=' + point.concurrency }}
          · {{ t('evidence.readingCount', { count: point.readings.length }) }}
        </summary>
        <ReadingTable :rows="point.readings" :definitions="definitions" :ref-label="refLabel" :value="value" />
      </details>
      <p v-if="summary.historical.unmapped.length" class="break-words text-xs text-gray-600">
        {{ t('evidence.unmapped') }} · {{ summary.historical.unmapped.join(', ') }}
      </p>
    </template>
    <p v-else-if="run.measurement || run.historical_evidence" class="text-amber-800">{{ t('evidence.unsupported') }}</p>
    <p v-else class="text-gray-600">{{ t('evidence.noPoints') }}</p>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { SubmissionDetail, SubmissionRun } from '@/api/client'
import {
  coordinates, highlights, measurementEntries, measurementSummary, readingValue, runReadingValue,
  searchTargets, type Reading, type MeasurementPoint,
} from '@/utils/measurements'
import ReadingTable from './ReadingTable.vue'

const props = defineProps<{
  run: SubmissionRun
  manifest: SubmissionDetail['measurement_manifest']
  measurementOnly: boolean
  canceled: boolean
}>()
const { t, te } = useI18n()
const summary = computed(() => measurementSummary(props.run, props.manifest?.bindings))
const entries = computed(() => measurementEntries(props.run, summary.value, props.measurementOnly || props.canceled))
const targets = computed(() => searchTargets(props.run, summary.value.final))
const definitions = computed(() => new Map(props.manifest?.catalog?.definitions.map(d => [d.id, d])))
function reason(code: string) {
  const key = 'evidence.reasons.' + code
  return te(key) ? t(key) : code
}
function pointReason(point: MeasurementPoint) {
  const code = point.reason === 'timeout' ? 'timed_out' : point.reason
  return code && code !== point.status ? reason(code) : ''
}
function missing(point: MeasurementPoint) {
  return point.readings.filter(r => r.value == null).length
}
function refLabel(r: Reading) {
  return [r.id, r.stat, coordinates(r.dimensions)].filter(Boolean).join(' · ')
}
function value(r: Reading, compact = false) {
  if (r.value == null && r.reason) return reason(r.reason)
  return runReadingValue(props.run.module_name, r, definitions.value.get(r.id)?.unit, compact, !!props.run.videos?.length)
}
</script>
