import test from 'node:test'
import assert from 'node:assert/strict'
import {
  acceptsSubmissions, benchmarkPins, benchmarkVersion, errorDetail, modulePayload, parseBfclGrid, standaloneBfcl, videoHealthPath,
} from '../src/utils/benchmark.ts'
import { arrayInput, jsonObjectInput, paramText } from '../src/utils/moduleParameters.ts'

test('video templates preserve nested JSON types and incomplete edits', () => {
  const template = { content: [{ text: '{{prompt}}' }], duration: 5, sound: false }
  assert.deepEqual(jsonObjectInput(JSON.stringify(template)), template)
  for (const raw of ['{', 'null', '"test"', '[]', '42']) assert.equal(jsonObjectInput(raw), raw)
})

const bfcl = {
  module_name: 'bfcl_v4',
  params_json: { concurrency: 2 },
  order_index: 8,
  metric_configs: [{ key: 'accuracy', role: 'score' }],
  skip_if_prev_failed: true,
  weight: 1,
  _uid: 5,
}
const benchmark = {
  id: 7, status: 'active', config_hash: 'rev1', measurement_only: true,
  sealed_digest: 'immutable', modules: [bfcl],
}

test('only video benchmarks use the health check, including older sealed versions', () => {
  const video = { module_name: 'perf_video_t2v', params_json: {} }
  assert.equal(videoHealthPath([video]), '/health')
  for (const module_name of ['perf_video_t2v', 'perf_video_flf2v', 'perf_video_r2v']) {
    assert.equal(videoHealthPath([{ module_name, params_json: {} }]), '/health')
    assert.equal(videoHealthPath([{ module_name, params_json: { health_path: '/ready' } }]), '/ready')
  }
  assert.equal(videoHealthPath([{ ...video, params_json: { health_path: '/api/ready' } }]), '/api/ready')
  assert.equal(videoHealthPath([bfcl]), undefined)
  assert.equal(videoHealthPath([video, bfcl]), undefined)
  assert.equal(videoHealthPath([]), undefined)
})

test('preview, save and clone use unweighted, independent measurement modules', () => {
  const modules = modulePayload([bfcl, bfcl], true)
  assert.deepEqual(modules[1], {
    module_name: 'bfcl_v4', params_json: { concurrency: 2 }, order_index: 1,
    weight: 0, metric_configs: [], skip_if_prev_failed: false,
  })
  assert.equal(modules[0].order_index, 0)
  const native = modulePayload([bfcl, bfcl], false)
  assert.equal(native[0].skip_if_prev_failed, false)
  assert.equal(native[1].skip_if_prev_failed, true)
  assert.equal(native[0].weight, 1)
  assert.deepEqual(native[0].metric_configs, bfcl.metric_configs)
})

test('only active, sealed measurement-only versions can receive submissions', () => {
  assert.ok(acceptsSubmissions(benchmark))
  assert.ok(!acceptsSubmissions({ ...benchmark, status: 'draft' }))
  assert.ok(!acceptsSubmissions({ ...benchmark, status: 'archived' }))
  assert.ok(!acceptsSubmissions({ ...benchmark, sealed_digest: null, is_locked: true }))
  assert.ok(acceptsSubmissions({ ...benchmark, measurement_only: false, sealed_digest: null }))
})

test('submit pins identity, mode and hashes from the version the user reviewed', () => {
  assert.deepEqual(benchmarkPins(benchmark), {
    expected_benchmark_id: 7, expected_measurement_only: true,
    expected_benchmark_config_hash: 'rev1', expected_benchmark_digest: 'immutable',
  })
  assert.deepEqual(benchmarkPins({ ...benchmark, sealed_digest: null, measurement_only: false }), {
    expected_benchmark_id: 7, expected_measurement_only: false,
    expected_benchmark_config_hash: 'rev1',
  })
})

test('grid override is specific to a single BFCL instance', () => {
  assert.ok(standaloneBfcl(benchmark))
  assert.ok(!standaloneBfcl({ modules: [bfcl, bfcl] }))
  assert.ok(!standaloneBfcl({ modules: [{ module_name: 'perf_guidellm_sweep' }] }))
})

test('BFCL grid preserves requested increasing integers without rounding or sorting', () => {
  assert.deepEqual(parseBfclGrid(' 1, 4， 128 '), [1, 4, 128])
  for (const input of ['', '1', '1,,2', '1,', '0,2', '1,129', '-1,2', '1,3,3', '2,1', '1,1.5', '1,2e1']) {
    assert.equal(parseBfclGrid(input), null, input)
  }
  const levels = Array.from({ length: 16 }, (_, i) => i + 1)
  assert.deepEqual(parseBfclGrid(levels.join(',')), levels)
  assert.equal(parseBfclGrid([...levels, 17].join(',')), null)
})

test('optional strict integer arrays submit JSON numbers or null when cleared', () => {
  const schema = { anyOf: [{ type: 'array', items: { type: 'integer' } }, { type: 'null' }] }
  assert.deepEqual(arrayInput('1\n3\n8', schema), [1, 3, 8])
  assert.equal(arrayInput('', schema), null)
  assert.deepEqual(arrayInput('2\n4.5', schema), [2, '4.5'])
  assert.deepEqual(arrayInput('01\n002', { type: 'array', items: { type: 'string' } }), ['01', '002'])
})

test('read-only parameters and validation errors do not echo credentials', () => {
  assert.equal(paramText('judge_api_key', 'example'), '••••••••')
  assert.equal(paramText('model', 'example'), 'example')
  assert.equal(paramText('concurrency_grid', [1, 2, 8]), '[1,2,8]')
  assert.equal(paramText('probe_endpoint', false), 'false')
  const detail = [{ msg: 'invalid', input: { api_key: 'example' } }]
  assert.equal(errorDetail({ response: { data: { detail } } }, 'error'), 'invalid')
  assert.equal(errorDetail({}, 'offline'), 'offline')
})

test('version display preserves existing prefixes, release labels and legacy numbers', () => {
  assert.equal(benchmarkVersion('1'), 'v1')
  assert.equal(benchmarkVersion('0.5.0-rc.1'), 'v0.5.0-rc.1')
  assert.equal(benchmarkVersion('v0.5.0-rc.1'), 'v0.5.0-rc.1')
  assert.equal(benchmarkVersion('nightly'), 'nightly')
  assert.equal(benchmarkVersion(null), '—')
})
