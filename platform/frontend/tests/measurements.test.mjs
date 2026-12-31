import test from 'node:test'
import assert from 'node:assert/strict'
import {
  canceledRun, concurrencyUnit, coordinates, guideDiagnostics, highlights, measurementEntries, measurementSummary,
  nativeBfclLevel, progressFraction, readingValue, runReadingValue, searchTargets, verifiedWeights,
} from '../src/utils/measurements.ts'

const probe = { id: 1, axes: { concurrency: 8 }, phase: 'probe', status: 'completed', readings: [] }
const confirmed = { ...probe, id: 3, phase: 'confirm' }
const failed = { ...confirmed, id: 2, status: 'failed', reason: 'worker_error' }

test('completed BFCL points can carry required collection issues, distinct from null readings', () => {
  const points = [2, 4].map((n, i) => ({
    id: i + 1, axes: { case_concurrency: n }, phase: 'measure', status: 'completed',
    readings: [{ id: 'accuracy', value: 0.95 }, { id: 'cache_hit_rate', value: null,
      reason: 'insufficient_coverage' }],
  }))
  const run = {
    id: 7, module_name: 'bfcl_v4', measurement: { version: 1, points },
    // See test_graded_cases_survive_missing_signals in the worker tests.
    point_diagnostics: {
      1: { collection_issues: [
        'BFCL required metric unavailable: not_collected',
        'BFCL telemetry coverage below threshold: ttft_coverage',
      ] },
      3: { collection_issues: ['other point'] },
    },
  }
  const row = measurementSummary(run, [{ run_id: 7, grid: { axis: 'case_concurrency', levels: [2, 4] } }])
  assert.equal(row.completedLevels, 2)
  assert.deepEqual([...row.collectionIssues], [[1, [
    { kind: 'required', metric: 'not_collected' },
    { kind: 'coverage', metric: 'ttft_coverage' },
  ]]])
  assert.equal(row.reported, undefined)
  assert.equal(measurementSummary({ ...run, module_name: 'other' }).collectionIssues.size, 0)
  const unknown = measurementSummary({ ...run, point_diagnostics: {
    1: { collection_issues: ['BFCL required metric unavailable: unsafe text'] },
  } })
  assert.deepEqual(unknown.collectionIssues.get(1), [{ kind: 'other', metric: '' }])
})

test('fixed overrides distinguish BFCL cases and worker counts from requests', () => {
  assert.equal(concurrencyUnit({ module_name: 'bfcl_v4' }), 'ccCases')
  assert.equal(concurrencyUnit({ module_name: 'opencompass', concurrency_override: {
    param: 'max_workers',
  } }), 'ccWorkers')
  assert.equal(concurrencyUnit({ module_name: 'perf_guidellm' }), 'ccConcurrent')
})

test('cancellation invalidates BFCL scans and interrupted runs, preserving earlier results', () => {
  const point = { id: 1, axes: { case_concurrency: 1 }, status: 'completed', readings: [] }
  const scan = {
    id: 17, module_name: 'bfcl_v4', status: 'failed', native_report: { reported_point_id: 1 },
    metrics_json: { sweep_canceled: 1, c1: { valid: 1, eligible: 1, total_tpm: 3600 } },
    measurement: { version: 1, points: [point] },
  }
  const row = measurementSummary(scan, [{ run_id: 17, grid: { axis: 'case_concurrency', levels: [1, 3] } }])
  const canceled = canceledRun('canceled', scan)
  assert.equal(canceled, true)
  assert.deepEqual(measurementEntries(scan, row, canceled), [
    { point, guide: undefined, reported: false, native: undefined },
  ])
  assert.equal(canceledRun('failed', scan), false)
  assert.equal(canceledRun('canceled', { status: 'failed', error: 'Canceled' }), true)
  assert.equal(canceledRun('canceled', {
    status: 'failed', measurement: { extension: { stop_reason: 'canceled' } },
  }), true)
  assert.equal(canceledRun('canceled', { status: 'skipped', error: 'Canceled' }), false)
  assert.equal(canceledRun('canceled', { status: 'failed', error: 'worker_error' }), false)
  assert.equal(canceledRun('canceled', { status: 'done', passed: true }), false)
})

test('GuideLLM grid measurements can finish with truncated samples independently of auto search', () => {
  const points = [1, 4].map((concurrency, i) => ({
    id: i + 1, phase: 'measure', status: 'completed', axes: { concurrency }, readings: [],
  }))
  const run = {
    id: 17, module_name: 'perf_guidellm_sweep', measurement: { version: 1, points },
    point_diagnostics: { 1: { measured_requests: 18 }, 2: { measured_requests: 1, truncated: true } },
  }
  const row = measurementSummary(run, [{ run_id: 17, grid: { axis: 'concurrency', levels: [1, 4] } }])
  assert.equal(row.auto, false)
  assert.equal(row.completedLevels, 2)
  const entries = measurementEntries(run, row, true)
  assert.equal(entries[0].guide.truncated, false)
  assert.deepEqual(entries[1].guide, {
    truncated: true, durationOnly: false, values: [{ key: 'measured_requests', value: 1 }],
  })
})

test('same concurrency may be probed, fail confirmation, then confirm on retry', () => {
  const points = [probe, failed, confirmed]
  const extension = { stop_reason: 'converged', final_confirmation_point_id: 3 }
  const result = measurementSummary({ measurement: { version: 1, points, extension } })
  assert.equal(result.final, confirmed)
  assert.equal(result.nativeSlo, null)
  assert.deepEqual(result.points.map(p => p.id), [1, 2, 3])
})

test('the native report and a completed confirm phase do not imply final confirmation', () => {
  const extension = { stop_reason: 'round_limit', final_confirmation_point_id: null }
  const result = measurementSummary({
    native_report: { reported_point_id: 1 },
    measurement: { version: 1, points: [probe, confirmed], extension },
  })
  assert.equal(result.auto, true)
  assert.equal(result.final, undefined)
})

test('distinguish a timed out BFCL level from an unrecorded one, by run ID', () => {
  const axis = 'case_concurrency'
  const result = measurementSummary({
    id: 16,
    measurement: { version: 1, points: [
      { id: 1, axes: { [axis]: 1 }, status: 'completed' },
      { id: 2, axes: { [axis]: 4 }, status: 'timed_out' },
    ] },
  }, [
    { run_id: 15, grid: { axis, levels: [2, 3] } },
    { run_id: 16, grid: { axis, levels: [1, 4, 8] } },
  ])
  assert.deepEqual(result.unrecorded, [8])
  assert.equal(result.points.length, 2)
  assert.equal(result.completedLevels, 1)
})

test('historical evidence never invents a confirmation, axis or unit', () => {
  const historical = { format: 1, confirmation: 'unknown', points: [{ concurrency: null, readings: [] }] }
  const result = measurementSummary({ historical_evidence: historical })
  assert.equal(result.historical, historical)
  assert.equal(result.final, undefined)
  assert.equal(readingValue(123.45), '123.45')
  assert.equal(coordinates(), '')
})

test('retain boolean false, zero, precision, and explicit missing values without adding other metrics', () => {
  const accuracy = { id: 'accuracy', value: 0 }
  const subset = { ...accuracy, dimensions: { task: 'foo' }, value: 1 }
  const missing = { id: 'ttft', stat: 'p99', value: null, reason: 'collection_failed' }
  assert.deepEqual(highlights([subset, missing, accuracy]), [accuracy, missing])
  assert.equal(readingValue(0.999999, 'ratio', true), '≈1 ratio')
  assert.equal(readingValue(0, 'ratio'), '0 ratio')
  assert.equal(readingValue(false, 'bool'), 'false')
  assert.equal(readingValue(null, 'ms'), '—')
  assert.equal(readingValue(0.00000000001234567, 'ms/token'), '1.234567e-11 ms/token')
})

test('only video end-to-end latency in ms is displayed in seconds, in both summary and detail', () => {
  const latency = Object.freeze({ id: 'e2e_latency', stat: 'mean', value: 135390.7193641644 })
  const success = { id: 'success_rate', value: 0.5 }
  const pixels = { id: 'video.output_pixel_rate', value: 1.82 }
  assert.deepEqual(highlights([latency, success, pixels]), [latency, success, pixels])
  for (const module of ['perf_video_t2v', 'perf_video_flf2v', 'perf_video_r2v']) {
    assert.equal(runReadingValue(module, success, 'ratio'), '0.5 ratio')
    assert.equal(runReadingValue(module, pixels, 'MPix/s', true), '1.82 MPix/s')
    assert.equal(runReadingValue(module, { ...pixels, value: null }, 'MPix/s'), '—')
    assert.equal(runReadingValue(module, latency, 'ms', true), '≈135.39 s')
    assert.equal(runReadingValue(module, latency, 'ms'), '135.3907193641644 s')
    assert.equal(runReadingValue(module, { ...latency, value: 0 }, 'ms'), '0 s')
    assert.equal(runReadingValue(module, { ...latency, value: null }, 'ms'), '—')
    assert.equal(runReadingValue(module, { ...latency, value: 1.5 }, 's'), '1.5 s')
    assert.equal(runReadingValue(module, { id: 'ttft', value: 42 }, 'ms'), '42 ms')
  }
  assert.equal(runReadingValue('perf_guidellm', latency, 'ms'), '135390.7193641644 ms')
})

test('chart weights are matched by definition and module ID, including repeated names', () => {
  const benchmark = { id: 4, config_hash: 'x', modules: [
    { id: 8, module_name: 'bfcl', weight: 0.75 },
    { id: 9, module_name: 'bfcl', weight: 0.25 },
  ] }
  const submission = { benchmark_id: 4, benchmark_config_hash: 'x', runs: [
    { id: 1, module_name: 'bfcl', benchmark_module_id: 9 },
    { id: 2, module_name: 'bfcl', benchmark_module_id: 8 },
  ] }
  assert.deepEqual(verifiedWeights(submission, benchmark), { 1: 0.25, 2: 0.75 })
  assert.deepEqual(verifiedWeights(submission, { ...benchmark, config_hash: 'y' }), {})
  assert.deepEqual(verifiedWeights(submission, { ...benchmark, id: 7 }), {})
})

test('a converged final point can miss the SLO and only the reported point carries a native verdict', () => {
  const extension = { stop_reason: 'converged', final_confirmation_point_id: 3 }
  const measurement = { version: 1, points: [probe, failed, confirmed], extension }
  const summary = (id, flag) => measurementSummary({
    measurement,
    native_report: id ? { reported_point_id: id } : null,
    metrics_json: { reported_level_meets_slo: flag },
  })
  assert.equal(summary(3, 0).final, confirmed)
  assert.equal(summary(3, 0).nativeSlo, false)
  assert.equal(summary(3, false).nativeSlo, false)
  assert.equal(summary(3, true).nativeSlo, true)
  assert.equal(summary(3, '0').nativeSlo, null)
  assert.equal(summary(3, undefined).nativeSlo, null)
  assert.equal(summary(null, 1).nativeSlo, null)
  assert.equal(summary(2, 1).nativeSlo, null)
  assert.equal(summary(2, 1).reported, undefined)
  const fallback = measurementSummary({
    measurement: { ...measurement, extension: { stop_reason: 'round_limit', final_confirmation_point_id: null } },
    native_report: { reported_point_id: 1 },
    metrics_json: { reported_level_meets_slo: 1 },
  })
  assert.equal(fallback.final, undefined)
  assert.equal(fallback.reported, probe)
  assert.equal(fallback.nativeSlo, true)
})

test('search targets pair exact stored GuideLLM inputs with matching readings only', () => {
  const ttft = { id: 'ttft', stat: 'p90', value: 999999 }
  const rate = { id: 'output_token_rate_per_slot', value: null, reason: 'collection_failed' }
  const point = { ...confirmed, readings: [
    { ...ttft, stat: 'p99' }, { ...ttft, dimensions: { task: 'a' } }, ttft, rate,
  ] }
  const params_json = { slo_ttft_percentile: 'p90', slo_max_ttft_ms: 120000, slo_min_request_output_tps: 0 }
  const run = { module_name: 'perf_guidellm_sweep', params_json }
  assert.deepEqual(searchTargets(run, point), [
    { reading: ttft, operator: '≤', limit: 120000 }, { reading: rate, operator: '≥', limit: 0 },
  ])
  assert.deepEqual(searchTargets({
    ...run, params_json: { ...params_json, slo_max_ttft_p99_ms: 500, slo_min_request_output_tps: null },
  }, point), [{ reading: ttft, operator: '≤', limit: 500 }])
  assert.deepEqual(searchTargets(run), [])
  assert.deepEqual(searchTargets({ ...run, params_json: {} }, point), [])
  assert.deepEqual(searchTargets({ ...run, module_name: 'bfcl_v4' }, point), [])
})

test('a requeued attempt cannot retain progress from an interrupted stream', () => {
  const progress = { 8: { fraction: 0.75 } }
  const submission = (status, first, second) => ({
    status, runs: [{ id: 7, status: first }, { id: 8, status: second }],
  })
  assert.equal(progressFraction(submission('running', 'done', 'running'), progress), 0.875)
  assert.equal(progressFraction(submission('queued', 'pending', 'pending'), progress), 0)
  assert.equal(progressFraction(submission('running', 'running', 'pending'), progress), 0)
  assert.equal(progressFraction(submission('running', 'failed', 'skipped'), {}), 1)
  assert.equal(progressFraction({ status: 'running', runs: [] }, progress), 0)
})

test('GuideLLM sample details stay with their point across failed confirmation and retry', () => {
  const run = {
    module_name: 'perf_guidellm_sweep',
    point_diagnostics: {
      2: { random_seed: 44, requests_per_concurrency: null, duration_cap_seconds: 5 },
      3: { random_seed: 45, measured_requests: 0, truncated: true, extra: 'do not display' },
    },
  }
  assert.equal(guideDiagnostics(run, probe), undefined)
  assert.deepEqual(guideDiagnostics(run, failed), { truncated: false, durationOnly: true, values: [
    { key: 'random_seed', value: 44 }, { key: 'duration_cap_seconds', value: 5 },
  ] })
  assert.deepEqual(guideDiagnostics(run, confirmed), { truncated: true, durationOnly: false, values: [
    { key: 'measured_requests', value: 0 }, { key: 'random_seed', value: 45 },
  ] })
})

test('BFCL execution may complete even if the native score lacks inputs or misses a rule', () => {
  const run = { module_name: 'bfcl_v4', metrics_json: {
    c1: { valid: 1, eligible: 1, total_tpm: 0 },
    c2: { valid: 0, eligible: 0 },
    c3: { valid: 0, eligible: 0, error: 'Missing required point metrics' },
    c4: { valid: 0, eligible: 0, error: 'BFCL telemetry coverage below threshold: ttft_coverage' },
    c5: { valid: 0, eligible: 0, error: 'unexpected private diagnostic' },
    c8: { valid: 1, eligible: 0, total_tpm: 4500 },
    c16: { valid: 1 },
  } }
  const point = n => ({ id: 1, status: 'completed', axes: { case_concurrency: n } })
  assert.deepEqual(nativeBfclLevel(run, point(1), false), { state: 'eligible', totalTpm: 0 })
  assert.deepEqual(nativeBfclLevel(run, point(2), false), { state: 'invalid' })
  assert.deepEqual(nativeBfclLevel(run, point(3), false), { state: 'missing' })
  assert.deepEqual(nativeBfclLevel(run, point(4), false), {
    state: 'invalid', issue: { kind: 'coverage', metric: 'ttft_coverage' },
  })
  assert.equal(nativeBfclLevel(run, point(4), true), undefined)
  assert.deepEqual(nativeBfclLevel(run, point(5), false), { state: 'invalid' })
  assert.deepEqual(nativeBfclLevel(run, point(8), false), { state: 'ineligible', totalTpm: 4500 })
  assert.equal(nativeBfclLevel(run, point(16), false), undefined)
  assert.equal(nativeBfclLevel(run, point(8), true), undefined)
  assert.equal(nativeBfclLevel(run, { ...point(3), status: 'timed_out' }, false), undefined)
  assert.equal(nativeBfclLevel({ ...run, module_name: 'other' }, point(8), false), undefined)
})
