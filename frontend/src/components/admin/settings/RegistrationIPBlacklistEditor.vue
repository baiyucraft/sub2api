<template>
  <section class="border-t border-gray-100 pt-4 dark:border-dark-700" data-testid="ip-blacklist-editor">
    <div class="flex flex-col justify-between gap-3 sm:flex-row sm:items-start">
      <div>
        <h4 class="font-medium text-gray-900 dark:text-white">{{ t(key + 'title') }}</h4>
        <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">{{ t(key + 'hint') }}</p>
        <p class="mt-2 text-sm text-gray-700 dark:text-gray-300">
          <span v-if="list">{{ t(key + 'count', { count: list.entries.length, max: list.max }) }}</span>
          <span v-else-if="error" role="alert" class="text-red-600 dark:text-red-400">
            {{ error }}
            <button type="button" class="ml-2 underline" :disabled="busy" @click="load">{{ t('common.retry') }}</button>
          </span>
          <span v-else>{{ t('common.loading') }}</span>
        </p>
      </div>
      <button type="button" class="btn btn-primary btn-sm shrink-0" :disabled="!list || busy" data-testid="ip-manage" @click="open = true">
        {{ t(key + 'manage') }}
      </button>
    </div>

    <BaseDialog :show="open" :title="t(key + 'title')" width="wide" :show-close-button="!busy" @close="close">
      <div class="space-y-4 text-sm text-gray-700 dark:text-gray-300">
        <section>
          <label for="ip-rules" class="font-medium text-gray-900 dark:text-white">{{ t(key + 'input') }}</label>
          <p class="mt-1 text-gray-500 dark:text-gray-400">{{ t(key + 'help') }}</p>
          <textarea
            id="ip-rules"
            v-model="input"
            :disabled="busy"
            class="input mt-2 w-full font-mono text-sm"
            rows="4"
            spellcheck="false"
            :placeholder="'192.0.2.25\n198.51.100.0/24\n2001:db8::/48'"
            @input="result = null"
          />
          <div class="mt-2 flex flex-wrap items-center gap-2">
            <input ref="fileInput" type="file" accept=".txt,text/plain" hidden @change="readFile" />
            <button type="button" class="btn btn-secondary btn-sm" :disabled="busy" @click="fileInput?.click()">
              {{ t(key + 'file') }}
            </button>
            <button type="button" class="btn btn-primary btn-sm" :disabled="busy || !input.trim()" data-testid="ip-import" @click="add">
              {{ t(key + 'add') }}
            </button>
          </div>
          <p class="mt-2 text-xs text-gray-500 dark:text-gray-400">{{ t(key + 'limits') }}</p>
        </section>
        <div v-if="result" role="status" class="rounded-lg bg-gray-50 p-3 dark:bg-dark-700">
          <p class="font-medium">{{ t(key + 'result', { added: result.added, duplicates: result.duplicates, invalid: result.invalid }) }}</p>
          <ul v-if="result.issues.length" class="mt-2 max-h-32 overflow-y-auto">
            <li v-for="issue in pageItems(result.issues, issuePage)" :key="issue.line" class="break-all py-0.5" :class="issue.reason !== 'duplicate' && 'text-amber-700 dark:text-amber-400'">
              {{ t(key + 'issue', { line: issue.line, reason: t(key + 'reasons.' + issue.reason) }) }}
              <code class="ml-1">{{ lines[issue.line - 1]?.trim().slice(0, 72) }}</code>
            </li>
          </ul>
          <Pagination v-if="result.issues.length > pageSize" v-model:page="issuePage" :page-size="pageSize" :total="result.issues.length" :show-page-size-selector="false" :show-jump="false" />
        </div>
        <div v-if="error" role="alert" class="text-red-600 dark:text-red-400">
          {{ error }}
          <button type="button" class="ml-2 underline" :disabled="busy" @click="load">{{ t('common.retry') }}</button>
        </div>
        <section class="border-t border-gray-100 pt-4 dark:border-dark-700">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h4 class="font-medium">{{ t(key + 'saved', { count: filtered.length }) }}</h4>
            <input v-model="search" type="search" :aria-label="t(key + 'search')" :placeholder="t(key + 'search')" class="input w-full text-sm sm:w-64" />
          </div>
          <ul class="mt-2 max-h-60 divide-y divide-gray-100 overflow-y-auto dark:divide-dark-700">
            <li v-for="entry in pageItems(filtered, page)" :key="entry" class="flex flex-wrap items-center justify-between gap-2 py-2">
              <code class="break-all">{{ entry }}</code>
              <div v-if="removing === entry" class="flex gap-2">
                <button type="button" class="btn btn-secondary btn-sm" :disabled="busy" @click="removing = ''">{{ t('common.cancel') }}</button>
                <button type="button" class="btn btn-danger btn-sm" :disabled="busy" data-testid="ip-confirm" @click="remove(entry)">{{ t(key + 'confirm') }}</button>
              </div>
              <button v-else type="button" class="btn btn-ghost btn-sm text-red-600 dark:text-red-400" :disabled="busy" data-testid="ip-remove" @click="removing = entry">
                {{ t('common.remove') }}
              </button>
            </li>
          </ul>
          <p v-if="!filtered.length" class="py-6 text-center text-gray-500 dark:text-gray-400">{{ t(key + 'empty') }}</p>
          <Pagination v-if="filtered.length > pageSize" v-model:page="page" :page-size="pageSize" :total="filtered.length" :show-page-size-selector="false" :show-jump="false" />
        </section>
      </div>
    </BaseDialog>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { adminAPI } from '@/api'
import type { RegistrationIPBlacklist, RegistrationIPImport } from '@/api/admin/settings'
import BaseDialog from '@/components/common/BaseDialog.vue'
import Pagination from '@/components/common/Pagination.vue'
import { extractI18nErrorMessage } from '@/utils/apiError'

const { t } = useI18n()
const key = 'admin.settings.registration.ipBlacklist.'
const pageSize = 50
const maxBytes = 1024 * 1024
const list = shallowRef<RegistrationIPBlacklist | null>(null)
const result = shallowRef<RegistrationIPImport | null>(null)
const fileInput = ref<HTMLInputElement>()
const input = ref('')
const search = ref('')
const removing = ref('')
const error = ref('')
const open = ref(false)
const busy = ref(false)
const page = ref(1)
const issuePage = ref(1)
const lines = computed(() => input.value.split(/\r\n?|\n/))
const filtered = computed(() => {
  const entries = list.value?.entries ?? []
  const query = search.value.trim().toLowerCase()
  return query ? entries.filter(entry => entry.includes(query)) : entries
})

function pageItems<T>(items: T[], current: number) {
  return items.slice((current - 1) * pageSize, current * pageSize)
}

watch(search, () => { page.value = 1 })
watch([search, page], () => { removing.value = '' })

function close() {
  if (busy.value) return
  open.value = false
  removing.value = ''
}

async function run(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  removing.value = ''
  try {
    await action()
  } catch (err) {
    error.value = extractI18nErrorMessage(err, t, key + 'errors', t(key + 'failed'))
  } finally {
    busy.value = false
  }
}

function load() {
  return run(async () => {
    list.value = await adminAPI.settings.getRegistrationIPBlacklist()
    page.value = 1
  })
}

function readFile() {
  const file = fileInput.value?.files?.[0]
  if (!file || !fileInput.value) return
  fileInput.value.value = ''
  return run(async () => {
    if (file.size > maxBytes) {
      error.value = t(key + 'errors.REGISTRATION_IP_INPUT_LIMIT')
      return
    }
    try {
      const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
      if (!text.trim() || text.includes('\0')) {
        error.value = t(key + 'fileError')
        return
      }
      const combined = input.value ? input.value.replace(/\n?$/, '\n') + text : text
      if (new TextEncoder().encode(combined).length > maxBytes) {
        error.value = t(key + 'errors.REGISTRATION_IP_INPUT_LIMIT')
        return
      }
      input.value = combined
      result.value = null
    } catch {
      error.value = t(key + 'fileError')
    }
  })
}

function add() {
  return run(async () => {
    result.value = null
    if (new TextEncoder().encode(input.value).length > maxBytes) {
      error.value = t(key + 'errors.REGISTRATION_IP_INPUT_LIMIT')
      return
    }
    const saved = await adminAPI.settings.importRegistrationIPs(input.value)
    list.value = saved
    result.value = saved
    if (!saved.issues.length) input.value = ''
    search.value = ''
    page.value = issuePage.value = 1
  })
}

function remove(entry: string) {
  return run(async () => {
    list.value = await adminAPI.settings.removeRegistrationIP(entry)
    result.value = null
    page.value = Math.min(page.value, Math.max(1, Math.ceil(filtered.value.length / pageSize)))
  })
}

onMounted(load)
</script>
