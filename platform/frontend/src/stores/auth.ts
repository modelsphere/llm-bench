import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { authApi } from '@/api/client'
import { currentSession, tabToken } from '@/stores/session'

interface User {
  id: number
  email: string
  username: string
  role: 'super_admin' | 'admin' | 'service' | 'user'
}

export const useAuthStore = defineStore('auth', () => {
  const token = tabToken
  const user = ref<User | null>(JSON.parse(localStorage.getItem('user') || 'null'))

  const isAuthenticated = computed(() => !!token.value)
  // super_admin is strictly above admin, so it passes every admin gate.
  const isAdmin = computed(() => user.value?.role === 'admin' || user.value?.role === 'super_admin')
  const isSuperAdmin = computed(() => user.value?.role === 'super_admin')

  const profileUnavailable = ref(false)

  // Replace just the token, keeping the current user. Used after change-password,
  // which invalidates older tokens and hands back a fresh one for this session.
  function setToken(newToken: string) {
    if (!currentSession()) return
    token.value = newToken
    localStorage.setItem('token', newToken)
  }

  async function fetchMe() {
    const session = token.value
    if (!session) return
    try {
      const { data } = await authApi.me()
      if (token.value !== session || !currentSession()) return
      user.value = { id: data.id, email: data.email, username: data.username, role: data.role as User['role'] }
      localStorage.setItem('user', JSON.stringify(user.value))
      profileUnavailable.value = false
    } catch (e: any) {
      if (token.value !== session || e.code === 'ERR_CANCELED') return
      if (e.response?.status === 401) logout()
      else profileUnavailable.value = true
    }
  }

  async function startSession(accessToken: string) {
    // The identity endpoint requires the new token. Cache only a real profile.
    if (!currentSession()) return
    user.value = null
    localStorage.removeItem('user')
    setToken(accessToken)
    await fetchMe()
    if (!token.value) throw new Error('Session rejected')
  }

  async function login(email: string, password: string) {
    const { data } = await authApi.login({ email, password })
    await startSession(data.access_token)
  }

  async function register(email: string, username: string, password: string) {
    const { data } = await authApi.register({ email, username, password })
    await startSession(data.access_token)
  }

  function logout() {
    if (currentSession()) {
      localStorage.removeItem('token')
      localStorage.removeItem('user')
    }
    profileUnavailable.value = false
    token.value = null
    user.value = null
  }

  return { token, user, profileUnavailable, isAuthenticated, isAdmin, isSuperAdmin, setToken, login, register, logout, fetchMe }
})
