import test from 'node:test'
import assert from 'node:assert/strict'
import { coordinates, highlights, measurementSummary, readingValue, verifiedWeights } from '../src/utils/measurements.ts'

const probe = { id: 1, axes: { concurrency: 8 }, phase: 'probe', status: 'completed', readings: [] }
const confirmed = { ...probe, id: 3, phase: 'confirm' }
const failed = { ...confirmed, id: 2, status: 'failed', reason: 'worker_error' }

test('same concurrency may be probed, fail confirmation, then confirm on retry', () => {
  const points = [probe, failed, confirmed]
  const extension = { stop_reason: 'converged', final_confirmation_point_id: 3 }
  const result = measurementSummary({ measurement: { version: 1, points, extension } })
  assert.equal(result.final, confirmed)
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
