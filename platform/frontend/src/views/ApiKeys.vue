<template>
  <div class="max-w-2xl mx-auto px-4 sm:px-6 lg:px-8 py-8 space-y-6">
    <div class="bg-white rounded-xl shadow-sm border border-gray-200 p-4 sm:p-8 space-y-6">
      <div>
        <h1 class="text-xl font-bold text-gray-900">{{ $t('nav.apiKeys') }}</h1>
        <p class="text-sm text-gray-500 mt-1">
          {{ $t('apiKeys.subtitle1') }}
          <code class="px-1 py-0.5 bg-gray-100 rounded text-gray-700">Authorization: Bearer &lt;key&gt;</code>.
          {{ $t('apiKeys.subtitle2') }}
        </p>
      </div>

      <div v-if="error" role="alert" class="bg-red-50 border border-red-200 text-red-700 px-4 py-3 rounded text-sm">
        {{ error }}
      </div>

      <!-- Freshly created key — shown once -->
      <div v-if="created" class="bg-green-50 border border-green-200 rounded p-4 space-y-2">
        <p class="text-sm font-medium text-green-800">
          {{ $t('apiKeys.createdOnce') }}
        </p>
        <div class="flex items-center gap-2">
          <code class="min-w-0 flex-1 break-all select-all bg-white border border-green-200 rounded px-3 py-2 text-sm text-gray-800">{{ created.key }}</code>
          <button
            type="button"
            class="shrink-0 px-3 py-2 text-sm font-medium rounded-md bg-green-600 text-white hover:bg-green-700"
            @click="copyKey"
          >
            {{ copied ? $t('users.copied') : $t('users.copy') }}
          </button>
        </div>
        <p v-if="copyFailed" role="alert" class="text-sm text-amber-900">{{ $t('apiKeys.copyFailed') }}</p>
      </div>

      <!-- Create form -->
      <form class="flex flex-wrap items-end gap-3" @submit.prevent="create">
        <div class="min-w-0 flex-1 basis-40">
          <label for="keyname" class="block text-sm font-medium text-gray-700">{{ $t('apiKeys.newKeyName') }}</label>
          <input
            id="keyname"
            v-model="newName"
            type="text"
            required
            maxlength="100"
            placeholder="e.g. ci-pipeline"
            class="mt-1 block w-full rounded-md border-gray-300 shadow-sm focus:border-indigo-500 focus:ring-indigo-500 sm:text-sm"
          />
        </div>
        <button
          type="submit"
          :disabled="creating || !newName.trim()"
          class="py-2 px-4 border border-transparent rounded-md shadow-sm text-sm font-medium text-white bg-indigo-600 hover:bg-indigo-700 disabled:opacity-50"
        >
          {{ creating ? $t('editor.creating') : $t('apiKeys.createKey') }}
        </button>
      </form>
    </div>

    <!-- Existing keys -->
    <div class="bg-white rounded-xl shadow-sm border border-gray-200 overflow-hidden">
      <div v-if="loading" class="p-8 text-center text-sm text-gray-400">{{ $t('common.loading') }}</div>
      <div v-else-if="listError" role="alert" class="p-4 text-sm text-red-700">
        {{ listError }}
        <button type="button" class="underline ml-2" @click="load">{{ $t('common.retry') }}</button>
      </div>
      <div v-else-if="!keys.length" class="p-8 text-center text-sm text-gray-500">{{ $t('apiKeys.empty') }}</div>
      <ul v-else class="divide-y divide-gray-200 text-sm">
        <li v-for="k in keys" :key="k.id" class="px-4 sm:px-6 py-4">
          <div class="flex justify-between items-start gap-4">
            <div :id="'key-' + k.id" class="min-w-0">
              <p class="font-medium text-gray-900 break-all">{{ k.name }}</p>
              <code class="text-gray-500 text-xs">{{ k.key_prefix }}…</code>
            </div>
            <button
              type="button"
              :aria-describedby="'key-' + k.id"
              class="shrink-0 py-2 px-3 border border-red-200 rounded-md text-red-700 hover:bg-red-50"
              @click="revoke(k)"
            >
              {{ $t('apiKeys.revoke') }}
            </button>
          </div>
          <dl class="mt-3 grid sm:grid-cols-2 gap-2">
            <div>
              <dt class="text-xs text-gray-500">{{ $t('apiKeys.created') }}</dt>
              <dd>{{ formatDate(k.created_at) }}</dd>
            </div>
            <div>
              <dt class="text-xs text-gray-500">{{ $t('apiKeys.lastUsed') }}</dt>
              <dd>{{ k.last_used_at ? formatDate(k.last_used_at) : $t('apiKeys.never') }}</dd>
            </div>
          </dl>
        </li>
      </ul>
    </div>
  </div>
</template>

<script setup lang="ts">
import { authError } from '@/utils/errors'
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { apiKeysApi, type ApiKey, type ApiKeyCreated } from '@/api/client'
import { copyToClipboard } from '@/utils/clipboard'
import { formatDate } from '@/utils/submissionTime'

const { t } = useI18n()
const keys = ref<ApiKey[]>([])
const loading = ref(true)
const error = ref('')
const newName = ref('')
const creating = ref(false)
const created = ref<ApiKeyCreated | null>(null)
const copied = ref(false)
const copyFailed = ref(false)
const listError = ref('')

async function load() {
  listError.value = ''
  loading.value = true
  try {
    keys.value = (await apiKeysApi.list()).data
  } catch (e: any) {
    listError.value = authError(e, t, t('apiKeys.loadFailed'))
  } finally {
    loading.value = false
  }
}

async function create() {
  error.value = ''
  creating.value = true
  copied.value = false
  copyFailed.value = false
  try {
    created.value = (await apiKeysApi.create(newName.value.trim())).data
    newName.value = ''
    await load()
  } catch (e: any) {
    error.value = authError(e, t, t('apiKeys.createFailed'))
  } finally {
    creating.value = false
  }
}

async function copyKey() {
  if (!created.value) return
  copied.value = await copyToClipboard(created.value.key)
  copyFailed.value = !copied.value
}

async function revoke(k: ApiKey) {
  if (!confirm(t('apiKeys.revokeConfirm', { name: k.name, prefix: k.key_prefix }))) return
  error.value = ''
  try {
    await apiKeysApi.revoke(k.id)
    // If we just revoked the key we were showing, clear the one-time banner.
    if (created.value && created.value.id === k.id) created.value = null
    await load()
  } catch (e: any) {
    error.value = authError(e, t, t('apiKeys.revokeFailed'))
  }
}

onMounted(load)
</script>
