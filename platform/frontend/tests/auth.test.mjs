import assert from 'node:assert/strict'
import { after, before, beforeEach, test } from 'node:test'
import { createPinia } from 'pinia'
import { createServer } from 'vite'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createMemoryHistory, createRouter } from 'vue-router'
import { returnPath } from '../src/utils/auth.ts'

const storage = new Map()
const profile = { id: 7, email: 'reader@example.com', username: 'reader', role: 'user' }
let server, authApi, useAuthStore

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
  useAuthStore = (await server.ssrLoadModule('/src/stores/auth.ts')).useAuthStore
  authApi = (await server.ssrLoadModule('/src/api/client.ts')).authApi
})

beforeEach(() => {
  storage.clear()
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
  storage.set('token', 'cached-session')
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
