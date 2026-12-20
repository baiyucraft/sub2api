<template>
  <div class="space-y-3 rounded-xl border border-gray-200 p-4 dark:border-dark-600" data-test="adaptive-concurrency">
    <div class="flex items-start justify-between gap-4">
      <div>
        <p class="text-sm font-medium text-gray-900 dark:text-white">{{ t('admin.upstreamManagement.adaptive.adaptive_concurrency') }}</p>
        <p class="mt-1 text-xs leading-5 text-gray-500 dark:text-gray-400">
          {{ shared ? t('admin.upstreamManagement.adaptive.sharedScope') : t('admin.upstreamManagement.adaptive.accountScope') }}
          {{ t('admin.upstreamManagement.adaptive.requiresGlobal') }}
        </p>
      </div>
      <Toggle
        :model-value="model.enabled"
        :aria-label="t('admin.upstreamManagement.adaptive.adaptive_concurrency')"
        data-test="adaptive-concurrency-enabled"
        @update:model-value="model = { ...model, enabled: $event }"
      />
    </div>
    <label v-if="model.enabled" class="block">
      <span class="input-label">{{ t('admin.upstreamManagement.adaptive.start') }}</span>
      <input
        v-model.number="start"
        type="number"
        min="0"
        :max="limit"
        step="1"
        :placeholder="t('admin.upstreamManagement.adaptive.cap', { limit })"
        class="input max-w-xs"
        data-test="adaptive-concurrency-start"
        :aria-invalid="!validAdaptiveStart(model.start, limit)"
      />
      <span class="mt-1 block text-xs text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.adaptive.startHint', { limit }) }}</span>
      <span v-if="!validAdaptiveStart(model.start, limit)" role="alert" class="mt-1 block text-xs text-red-600 dark:text-red-400">
        {{ t('admin.upstreamManagement.adaptive.invalidStart', { limit }) }}
      </span>
    </label>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import Toggle from '@/components/common/Toggle.vue'
import { validAdaptiveStart, type AdaptiveConcurrency } from '@/utils/adaptiveScheduling'

defineProps<{ limit: number; shared?: boolean }>()
const model = defineModel<AdaptiveConcurrency>({ required: true })
const { t } = useI18n()
const start = computed<number | ''>({
  get: () => model.value.start || '',
  set: value => { model.value = { ...model.value, start: value === '' ? 0 : value } }
})
</script>
