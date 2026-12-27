import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { createServer } from 'vite'
import { createRenderer, nextTick, ssrContextKey } from 'vue'

let server, page, api, i18n
before(async () => {
  globalThis.localStorage = { getItem: key => key === 'locale' ? 'en' : null }
  server = await createServer({
    server: { middlewareMode: true, ws: false, watch: null },
    optimizeDeps: { noDiscovery: true, include: [] },
    appType: 'custom',
  })
  page = (await server.ssrLoadModule('/src/views/admin/ReplayDatasets.vue')).default
  api = (await server.ssrLoadModule('/src/api/client.ts')).replayDatasetsApi
  i18n = (await server.ssrLoadModule('/src/i18n.ts')).i18n
})
after(async () => { await server?.close() })

// Run the editor's setup, lifecycle and watchers without a browser or HTTP.
async function mount(t, profiles = []) {
  t.mock.method(api, 'listProfiles', async () => ({ data: { profiles, collector_configured: true } }))
  t.mock.method(api, 'listFrozen', async () => ({ data: { frozen: [] } }))
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  const app = renderer.createApp({ ...page, render: () => null }).use(i18n)
  app.provide(ssrContextKey, {})
  const vm = app.mount({})
  t.after(() => app.unmount())
  await nextTick()
  return vm.$.setupState
}

test('probe and save use the same unsaved filters, including source type changes', async t => {
  const editor = await mount(t)
  const probe = t.mock.method(api, 'probeDraft', async () => ({ data: { matched: 2 } }))
  const save = t.mock.method(api, 'createProfile', async () => ({}))
  editor.startCreate()
  editor.editing.source_type = 'victorialogs'
  editor.editing.extra_logsql = 'foo'
  editor.editing.source_type = 'bodylog_files'
  editor.editing.source_url = '/data'
  editor.modelsText = 'alpha, beta'
  await nextTick()
  await editor.runProbe()
  assert.equal(editor.probeResult.matched, 2)
  const [source] = probe.mock.calls[0].arguments
  assert.deepEqual(source.models, ['alpha', 'beta'])
  assert.equal(source.extra_logsql, '')
  assert.ok(!('name' in source))
  await editor.save()
  const [saved] = save.mock.calls[0].arguments
  for (const key of Object.keys(source)) assert.deepEqual(saved[key], source[key])
})

test('edits clear past results and ignore late probes from another draft', async t => {
  const editor = await mount(t)
  editor.startEdit({ id: 1, models: ['old'] })
  editor.modelsText = 'new'
  t.mock.method(api, 'probeDraft', async s => ({ data: { query: s.models.join(',') } }))
  await editor.runProbe()
  assert.equal(editor.probeResult.query, 'new')
  editor.modelsText = 'changed'
  await nextTick()
  assert.equal(editor.probeResult, null)
  const pending = Promise.withResolvers()
  api.probeDraft.mock.mockImplementationOnce(() => pending.promise)
  const first = editor.runProbe()
  editor.startEdit({ id: 2, models: ['second'] })
  await nextTick()
  await editor.runProbe()
  pending.resolve({ data: { query: 'stale' } })
  await first
  assert.equal(editor.probeResult.query, 'second')
})

test('replacing an import resets provenance while preserving an explicit destination', async t => {
  const editor = await mount(t)
  editor.openImport()
  const pick = name => editor.pickImportFile({ target: { files: [{ name }] } })
  pick('first-20261215T093502Z.jsonl.gz')
  assert.equal(editor.importing.source_profile, 'first')
  pick('different.jsonl')
  assert.equal(editor.importing.name, 'different')
  assert.equal(editor.importing.source_profile, '')
  assert.equal(editor.importing.source_build_id, '')
  editor.importing.name = 'custom'
  pick('second-20261222T104551Z.jsonl')
  assert.equal(editor.importing.name, 'custom')
  assert.equal(editor.importing.source_profile, 'second')
  assert.equal(editor.importing.source_build_id, '20261222T104551Z')
})
