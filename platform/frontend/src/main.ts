import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import router from './router'
import { currentSession } from '@/stores/session'
import { i18n, currentLocale } from './i18n'
import './style.css'

// The <html lang> should match the active locale from the first paint.
document.documentElement.lang = currentLocale()

// A rolling deploy rotates the hashed chunks this page was built against, so a
// lazy route import can 404 against a new pod. Vite fires vite:preloadError
// rather than throwing; reload onto the new bundle instead of leaving the user
// on a dead page. Rate-limited so a chunk that is genuinely gone surfaces as an
// error instead of a reload loop.
const RELOAD_KEY = 'vite:preloadError:reloadedAt'
window.addEventListener('vite:preloadError', (e) => {
  const last = Number(sessionStorage.getItem(RELOAD_KEY) || 0)
  if (Date.now() - last < 10_000) return
  sessionStorage.setItem(RELOAD_KEY, String(Date.now()))
  e.preventDefault()
  window.location.reload()
})

const app = createApp(App)
app.use(createPinia())
app.use(router)
app.use(i18n)
app.mount('#app')

// Drop private views, pending forms and live log streams before switching
// identity. Keep public links (including password recovery) on their own URL.
function checkSession() {
  if (currentSession()) return
  window.removeEventListener('storage', checkSession)
  window.removeEventListener('pageshow', checkSession)
  const restricted = router.currentRoute.value.meta.auth
  app.unmount()
  if (restricted) window.location.replace('/benchmarks')
  else window.location.reload()
}
window.addEventListener('storage', checkSession)
window.addEventListener('pageshow', checkSession)
