import type { Benchmark, DraftModule, SubmissionExtraParams } from '@/api/client'

// Already saved measurement-only definitions must never inherit native defaults
// from a module descriptor, including when cloning or previewing a new version.
export function modulePayload(modules: DraftModule[], measurementOnly: boolean): DraftModule[] {
  return modules.map((m, i) => ({
    module_name: m.module_name,
    order_index: i,
    params_json: m.params_json,
    weight: measurementOnly ? 0 : m.weight,
    metric_configs: measurementOnly ? [] : m.metric_configs,
    skip_if_prev_failed: !measurementOnly && i > 0 && !!m.skip_if_prev_failed,
  }))
}

export function benchmarkPins(benchmark: Benchmark): SubmissionExtraParams {
  return {
    expected_benchmark_id: benchmark.id,
    expected_measurement_only: benchmark.measurement_only,
    ...(benchmark.config_hash && { expected_benchmark_config_hash: benchmark.config_hash }),
    ...(benchmark.sealed_digest && { expected_benchmark_digest: benchmark.sealed_digest }),
  }
}

// Older numeric releases use "1", while newer labels may already include a
// prefix or a descriptive name. Keep the stored version untouched.
export function benchmarkVersion(version?: string | null) {
  const label = String(version ?? '').trim()
  return /^\d/.test(label) ? 'v' + label : label || '—'
}

export function acceptsSubmissions(benchmark: Benchmark) {
  return benchmark.status === 'active' && (!benchmark.measurement_only || !!benchmark.sealed_digest)
}

export function standaloneBfcl(benchmark: Benchmark) {
  return benchmark.modules.length === 1 && benchmark.modules[0].module_name === 'bfcl_v4'
}

export function isVideoModule(name: string) {
  return ['perf_video', 'perf_phanmovie', 'perf_phanmovie_frames', 'perf_phanmovie_msr'].includes(name)
}

export function videoHealthPath(modules: Pick<DraftModule, 'module_name' | 'params_json'>[]) {
  if (!modules.length || !modules.every(m => isVideoModule(m.module_name))) return undefined
  // Older sealed benchmarks predate the platform's health check setting.
  return modules[0].params_json.health_path ?? '/health'
}

// Reject empty levels, fractions, duplicates and unsorted points. Never sort
// or deduplicate here because that silently changes the requested work.
export function parseBfclGrid(input: string): number[] | null {
  const levels = input.split(/[,，]/).map(part => part.trim())
  if (levels.length < 2 || levels.length > 16 || levels.some(v => !/^[0-9]+$/.test(v))) return null
  const grid = levels.map(Number)
  if (grid.some((n, i) => n < 1 || n > 128 || (i > 0 && n <= grid[i - 1]))) return null
  return grid
}

export { errorDetail } from './errors.ts'
