import type { Benchmark, SubmissionDetail, SubmissionRun } from '@/api/client'

type Axes = Record<string, string | number>

export interface Reading {
  id: string
  stat?: string | null
  dimensions?: Axes
  value: number | boolean | null
  reason?: string | null
  source?: string
}

export interface MeasurementPoint {
  id: number
  axes: Axes
  phase: 'measure' | 'probe' | 'confirm'
  status: 'completed' | 'failed' | 'timed_out' | 'canceled'
  reason?: string | null
  readings: Reading[]
}

export interface Measurement {
  version: number
  points: MeasurementPoint[]
  extension?: {
    stop_reason?: string
    final_confirmation_point_id?: number | null
  }
}

export interface HistoricalEvidence {
  format: number
  points: { concurrency: number | null; readings: Reading[] }[]
  unmapped: string[]
  reported_concurrency: number | null
  confirmation: 'unknown' | null
}

export interface MeasurementBinding {
  run_id: number
  grid?: { axis: string; levels: (string | number)[] } | null
  auto_max_concurrency?: number | null
}

// Join by run ID. A module can occur twice in one benchmark, and a retry may
// repeat an axis value. The API's array order and point IDs are authoritative.
export function measurementSummary(run: SubmissionRun, bindings: MeasurementBinding[] = []) {
  const binding = bindings.find(b => b.run_id === run.id)
  const grid = binding?.grid
  const measurement = run.measurement?.version === 1 ? run.measurement : undefined
  const points = measurement?.points ?? []
  const extension = measurement?.extension
  const final = points.find(p =>
    p.id === extension?.final_confirmation_point_id &&
    p.status === 'completed' && p.phase === 'confirm'
  )
  const auto = binding?.auto_max_concurrency != null || extension?.final_confirmation_point_id !== undefined
  const reported = points.find(p => p.id === run.native_report?.reported_point_id && p.status === 'completed')
  // A native report can use a probe after a failed confirmation.
  // Scope the recorded SLO verdict to that exact point. Never compute eligibility here.
  const flag = auto && reported ? run.metrics_json?.reported_level_meets_slo : undefined
  const nativeSlo = flag === 1 || flag === true ? true : flag === 0 || flag === false ? false : null
  const completedLevels = grid?.levels.filter(level =>
    points.some(p => p.status === 'completed' && p.axes[grid.axis] === level)
  ).length ?? 0
  return {
    points,
    extension,
    final,
    auto,
    reported,
    nativeSlo,
    completedLevels,
    grid,
    unrecorded: grid?.levels.filter(level =>
      !points.some(p => p.axes[grid.axis] === level)
    ) ?? [],
    historical: run.historical_evidence?.format === 1 ? run.historical_evidence : null,
  }
}

// A short comparison row is only a view of recorded readings. Never backfill
// undeclared metrics, add up rates or select a winning point on the client.
export function highlights(readings: Reading[]) {
  const scalar = readings.filter(r => !Object.keys(r.dimensions ?? {}).length)
  const chosen: Reading[] = []
  for (const [id, stat] of [
    ['accuracy'], ['output_token_rate'], ['ttft', 'p99'], ['guidellm.tpot', 'mean'],
  ]) {
    const reading = scalar.find(r => r.id === id && (r.stat ?? undefined) === stat)
    if (reading) chosen.push(reading)
  }
  return chosen.length ? chosen : readings.slice(0, 3)
}

export function coordinates(values?: Axes) {
  return Object.entries(values ?? {}).map(([k, v]) => k + '=' + v).join(' · ')
}

export function readingValue(value: Reading['value'], unit?: string, compact = false) {
  if (value == null) return '—'
  if (typeof value === 'boolean') return String(value)
  const shown = compact ? Number(value.toPrecision(5)) : value
  return [shown === value ? shown : '≈' + shown, unit].filter(v => v != null && v !== '').join(' ')
}

// The detail API does not return historical weights. Use the definition only
// if its identity still matches the submission, never guess by module name.
export function verifiedWeights(submission: SubmissionDetail, benchmark: Benchmark) {
  const weights: Record<number, number> = {}
  if (!submission.benchmark_config_hash ||
      submission.benchmark_config_hash !== benchmark.config_hash ||
      submission.benchmark_id !== benchmark.id) return weights
  for (const run of submission.runs) {
    const mod = benchmark.modules.find(m => m.id === run.benchmark_module_id)
    if (mod && mod.module_name === run.module_name) weights[run.id] = mod.weight
  }
  return weights
}

// Show the final readings beside the inputs used by GuideLLM Auto.
// The deprecated TTFT cap takes precedence at the configured percentile.
export function searchTargets(run: SubmissionRun, point?: MeasurementPoint) {
  if (!point || run.module_name !== 'perf_guidellm_sweep') return []
  const p = run.params_json ?? {}
  const cap = p.slo_max_ttft_p99_ms ?? p.slo_max_ttft_ms
  const targets: { reading: Reading; operator: string; limit: number }[] = []
  for (const r of point.readings) {
    if (Object.keys(r.dimensions ?? {}).length) continue
    if (r.id === 'ttft' && r.stat === p.slo_ttft_percentile && Number.isFinite(cap)) {
      targets.push({ reading: r, operator: '≤', limit: cap })
    }
    if (r.id === 'output_token_rate_per_slot' && !r.stat && Number.isFinite(p.slo_min_request_output_tps)) {
      targets.push({ reading: r, operator: '≥', limit: p.slo_min_request_output_tps })
    }
  }
  return targets
}

export function progressFraction(submission: SubmissionDetail, progress: Record<number, { fraction: number }>) {
  if (submission.status !== 'running' || !submission.runs.length) return 0
  let total = 0
  for (const run of submission.runs) {
    if (['done', 'failed', 'skipped'].includes(run.status)) total += 1
    else if (run.status === 'running') total += progress[run.id]?.fraction ?? 0
  }
  return total / submission.runs.length
}
