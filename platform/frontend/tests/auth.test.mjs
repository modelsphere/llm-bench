import assert from 'node:assert/strict'
import { after, before, beforeEach, test } from 'node:test'
import { createPinia } from 'pinia'
import { createServer } from 'vite'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createMemoryHistory, createRouter } from 'vue-router'
import { returnPath } from '../src/utils/auth.ts'
import { authError } from '../src/utils/errors.ts'

const storage = new Map()
const profile = { id: 7, email: 'reader@example.com', username: 'reader', role: 'user' }
let server, authApi, useAuthStore, tabToken

before(async () => {
  globalThis.localStorage = {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  }
  // Transform the real store with the application's path aliases. No listeners.
  server = await createServer({
    server: { middlewareMode: true, ws: false, watch: null },
    optimizeDeps: { noDiscovery: true, include: [] },
    appType: 'custom',
  })
  tabToken = (await server.ssrLoadModule('/src/stores/session.ts')).tabToken
  useAuthStore = (await server.ssrLoadModule('/src/stores/auth.ts')).useAuthStore
  authApi = (await server.ssrLoadModule('/src/api/client.ts')).authApi
})

beforeEach(() => {
  storage.clear()
  tabToken.value = null
  authApi.login = authApi.register = async () => ({ data: { access_token: 'test-session', role: 'user' } })
  authApi.me = async () => ({ data: profile })
})

after(async () => { await server?.close() })

for (const action of ['login', 'register']) {
  test(action + ' persists the complete profile for a deep link refresh', async () => {
    const auth = useAuthStore(createPinia())
    if (action === 'login') await auth.login(profile.email, 'fixture')
    else await auth.register(profile.email, profile.username, 'fixture')
    assert.deepEqual(useAuthStore(createPinia()).user, profile)
  })
}

test('temporary profile errors can be retried without losing the session', async () => {
  const auth = useAuthStore(createPinia())
  await auth.login(profile.email, 'fixture')
  const getProfile = authApi.me
  authApi.me = async () => { throw { response: { status: 503 } } }
  await auth.fetchMe()
  assert.equal(auth.isAuthenticated, true)
  assert.deepEqual(auth.user, profile)
  assert.equal(auth.profileUnavailable, true)
  authApi.me = getProfile
  await auth.fetchMe()
  assert.equal(auth.profileUnavailable, false)
  authApi.me = async () => { throw { response: { status: 401 } } }
  await auth.fetchMe()
  assert.equal(auth.isAuthenticated, false)
  assert.equal(auth.user, null)
})

test('a late profile response cannot restore a signed-out account', async () => {
  const auth = useAuthStore(createPinia())
  await auth.login(profile.email, 'fixture')
  const pending = auth.fetchMe()
  auth.logout()
  await pending
  assert.equal(auth.user, null)
  assert.equal(localStorage.getItem('user'), null)
})

test('return paths preserve query and fragment but reject external or ambiguous destinations', () => {
  const path = '/submissions/7?from=history#run-15'
  assert.equal(returnPath(path), path)
  for (const invalid of [null, [path], '', 'https://example.com', '//example.com', '/\\example.com', '/\n/example.com']) {
    assert.equal(returnPath(invalid), undefined)
  }
})

test('reset form explains the cached session and offers recovery for incomplete links', async () => {
  storage.set('locale', 'en')
  useAuthStore(createPinia()).setToken('cached-session')
  const { default: Reset } = await server.ssrLoadModule('/src/views/ResetPassword.vue')
  const { i18n } = await server.ssrLoadModule('/src/i18n.ts')
  async function render(path) {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: Reset }],
    })
    const app = createSSRApp(Reset).use(createPinia()).use(i18n).use(router)
    await router.push(path)
    return renderToString(app)
  }
  const html = await render('/reset-password?token=test')
  assert.match(html, /current session/)
  assert.match(html, /type="password"/)
  for (const path of ['/reset-password', '/reset-password?token=a&token=b']) {
    const invalid = await render(path)
    assert.match(invalid, /href="\/forgot-password"/)
    assert.doesNotMatch(invalid, /type="password"/)
  }
})

test('a tab with a replaced session sends no requests or download links under the new identity', async () => {
  const auth = useAuthStore(createPinia())
  await auth.login(profile.email, 'fixture')
  const { api, replayDatasetsApi } = await server.ssrLoadModule('/src/api/client.ts')
  storage.set('token', 'different-session')
  let dispatched = 0
  const adapter = async config => {
    dispatched++
    return { data: {}, status: 200, config }
  }
  const result = await api.get('/submissions/me', { adapter }).catch(error => error.code)
  assert.equal(dispatched, 0)
  assert.equal(result, 'ERR_CANCELED')
  assert.equal(replayDatasetsApi.frozenDownloadUrl('example'), undefined)
  assert.equal(replayDatasetsApi.buildDownloadUrl(1, 2), undefined)
  auth.logout()
  assert.equal(localStorage.getItem('token'), 'different-session')
})

for (const status of [200, 401]) {
  test('a late HTTP ' + status + ' belongs only to the session that requested it', async () => {
    const auth = useAuthStore(createPinia())
    await auth.login(profile.email, 'fixture')
    const { api } = await server.ssrLoadModule('/src/api/client.ts')
    const adapter = async config => {
      assert.equal(config.headers.Authorization, 'Bearer test-session')
      storage.set('token', 'different-session')
      storage.set('user', JSON.stringify({ id: 19 }))
      if (status === 401) throw { config, response: { status } }
      return { data: { id: 7 }, status, config }
    }
    const result = await api.get('/auth/me', { adapter }).catch(error => error.code)
    assert.equal(localStorage.getItem('token'), 'different-session')
    assert.equal(JSON.parse(localStorage.getItem('user')).id, 19)
    assert.equal(result, 'ERR_CANCELED')
  })
}

test('an active session still handles a network error and then its own 401 normally', async () => {
  const auth = useAuthStore(createPinia())
  await auth.login(profile.email, 'fixture')
  const { api } = await server.ssrLoadModule('/src/api/client.ts')
  const failure = status => async config => { throw { config, response: { status } } }
  const calls = []
  const original = globalThis.window
  globalThis.window = {
    location: {
      pathname: '/submissions/7', search: '?from=me', hash: '#run-8',
      replace: url => calls.push(url),
    },
  }
  try {
    await assert.rejects(api.get('/auth/me', { adapter: failure(503) }))
    assert.equal(localStorage.getItem('token'), 'test-session')
    assert.deepEqual(calls, [])
    await assert.rejects(api.get('/auth/me', { adapter: failure(401) }))
    assert.equal(localStorage.getItem('token'), null)
    assert.deepEqual(calls, ['/login?redirect=' + encodeURIComponent('/submissions/7?from=me#run-8')])
  } finally {
    if (original === undefined) delete globalThis.window
    else globalThis.window = original
  }
})

test('a late 401 cannot clear a replacement token in the same tab', async () => {
  const auth = useAuthStore(createPinia())
  await auth.login(profile.email, 'fixture')
  const { api } = await server.ssrLoadModule('/src/api/client.ts')
  const adapter = async config => {
    auth.setToken('replacement')
    throw { config, response: { status: 401 } }
  }
  await assert.rejects(api.get('/auth/me', { adapter }), { code: 'ERR_CANCELED' })
  assert.equal(localStorage.getItem('token'), 'replacement')
  assert.equal(auth.user.id, 7)
})

test('a request cannot pick up a token installed after the call', async () => {
  const auth = useAuthStore(createPinia())
  await auth.login(profile.email, 'fixture')
  const { api } = await server.ssrLoadModule('/src/api/client.ts')
  let dispatchedAs
  const request = api.get('/auth/me', { adapter: async config => {
    dispatchedAs = config.headers.Authorization
    return { data: profile, status: 200, config }
  } })
  auth.setToken('replacement')
  const result = await request.catch(error => error.code)
  assert.notEqual(dispatchedAs, 'Bearer replacement')
  assert.equal(result, 'ERR_CANCELED')
})

test('credential forms translate safe field names even when older servers echo submitted data', async () => {
  const { i18n } = await server.ssrLoadModule('/src/i18n.ts')
  const { t } = i18n.global
  const response = detail => ({ response: { status: 422, data: { detail } } })
  const issue = (name, type) => ({
    type, loc: ['body', name], input: { password: 'secret' }, msg: 'rejected secret',
    ctx: { reason: 'secret' },
  })
  for (const lang of ['zh-CN', 'en']) {
    i18n.global.locale.value = lang
    const result = authError(response([
      issue('email', 'value_error'), issue('username', 'missing'),
      issue('new_password', 'string_too_long'), issue('password', 'string_too_short'),
    ]), t, 'failed')
    assert.match(result, lang === 'zh-CN' ? /邮箱地址/ : /email address/)
    assert.match(result, /3.*100/)
    assert.match(result, /8.*128/)
    assert.doesNotMatch(result, /secret|value_error|input|object Object/)
    for (const detail of ['secret', { msg: 'secret' }, [issue('secret', 'secret')], [null]]) {
      assert.equal(authError(response(detail), t, 'failed'), t('auth.validation.generic'))
    }
  }
})

test('auth forms keep normal HTTP error text and use a fallback for transport failures', () => {
  for (const status of [400, 401, 403, 409, 429]) {
    const error = { response: { status, data: { detail: 'actionable feedback' } } }
    assert.equal(authError(error, s => s, 'failed'), 'actionable feedback')
  }
  assert.equal(authError(new Error('offline'), s => s, 'failed'), 'failed')
})
