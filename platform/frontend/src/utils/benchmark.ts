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

export function acceptsSubmissions(benchmark: Benchmark) {
  return benchmark.status === 'active' && (!benchmark.measurement_only || !!benchmark.sealed_digest)
}

export function standaloneBfcl(benchmark: Benchmark) {
  return benchmark.modules.length === 1 && benchmark.modules[0].module_name === 'bfcl_v4'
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

// Never show FastAPI's raw validation objects; their input may contain secrets.
export function errorDetail(error: unknown, fallback: string) {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  if (typeof detail === 'string') return detail || fallback
  if (!Array.isArray(detail)) return fallback
  return detail.map(d => typeof d?.msg === 'string' ? d.msg : '').filter(Boolean).join(' · ') || fallback
}
