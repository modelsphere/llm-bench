import { defineStore } from 'pinia'
import { i18n } from '@/i18n'
import { ref } from 'vue'
import { submissionsApi, type SubmissionDetail, type Submission } from '@/api/client'

export const useSubmissionsStore = defineStore('submissions', () => {
  const mySubmissions = ref<Submission[]>([])
  const currentSubmission = ref<SubmissionDetail | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)
  let generation = 0
  let pollTimer: ReturnType<typeof setTimeout> | undefined

  async function fetchMine() {
    stopPolling()
    const ticket = generation
    loading.value = true
    error.value = null
    try {
      const { data } = await submissionsApi.listMine()
      if (ticket === generation) mySubmissions.value = data
    } catch (e: any) {
      if (ticket === generation) error.value = e.response?.data?.detail || i18n.global.t('storeErrors.submissions')
    } finally {
      if (ticket === generation) loading.value = false
    }
  }

  function stopPolling() {
    generation++
    clearTimeout(pollTimer)
    loading.value = false
  }

  function startPolling(id: number, intervalMs = 3000) {
    stopPolling()
    const ticket = generation
    if (currentSubmission.value?.id !== id) currentSubmission.value = null
    loading.value = !currentSubmission.value
    error.value = null

    const tick = async () => {
      try {
        const { data } = await submissionsApi.get(id)
        if (ticket !== generation) return
        currentSubmission.value = data
        error.value = null
        if (!['running', 'queued'].includes(data.status)) return
      } catch (e: any) {
        if (ticket !== generation) return
        const status = e.response?.status
        const detail = e.response?.data?.detail
        error.value = typeof detail === 'string' ? detail : i18n.global.t('storeErrors.submission')
        if ([401, 403, 404, 422].includes(status)) currentSubmission.value = null
        if (!currentSubmission.value) return
      } finally {
        if (ticket === generation) loading.value = false
      }
      pollTimer = setTimeout(tick, intervalMs)
    }
    void tick()
  }

  async function cancel(id: number) {
    const ticket = generation
    await submissionsApi.cancel(id)
    if (ticket === generation) startPolling(id)
  }

  return { mySubmissions, currentSubmission, loading, error, fetchMine, startPolling, stopPolling, cancel }
})
