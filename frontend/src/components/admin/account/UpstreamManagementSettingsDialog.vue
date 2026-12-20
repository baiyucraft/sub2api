<template>
  <BaseDialog :show="show" :title="probeOnly ? t('admin.upstreamManagement.probeSettings.title') : t('admin.upstreamManagement.settings.title')" width="wide" @close="closeDialog">
    <div v-if="loading" class="flex min-h-64 items-center justify-center text-sm text-gray-500 dark:text-gray-400">
      <Icon name="refresh" size="md" class="mr-2 animate-spin" />
      {{ t('common.loading') }}
    </div>

    <div v-else class="space-y-6">
      <section v-if="!probeOnly" class="rounded-2xl border border-gray-200 p-5 dark:border-dark-700">
        <fieldset class="mb-5 space-y-3" data-test="scheduling-protection-platforms" aria-describedby="protection-platform-hint">
          <legend class="font-semibold text-gray-900 dark:text-white">{{ t('admin.upstreamManagement.protection.platforms') }}</legend>
          <div class="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
            <label v-for="platform in CONCRETE_PLATFORM_OPTIONS" :key="platform.value" :class="['flex min-w-0 cursor-pointer items-center gap-2.5 rounded-lg border px-3 py-2.5 text-sm transition-colors focus-within:ring-2 focus-within:ring-primary-500', draft.scheduling_protection_platforms.includes(platform.value) ? 'border-primary-500 bg-primary-50 dark:bg-primary-950/20' : 'border-gray-200 hover:bg-gray-50 dark:border-dark-600 dark:hover:bg-dark-800']">
              <input v-model="draft.scheduling_protection_platforms" type="checkbox" :value="platform.value" :data-test="`protection-platform-${platform.value}`" class="shrink-0" />
              <PlatformIcon :platform="platform.value" size="sm" class="shrink-0" />
              <span class="min-w-0 break-words font-medium text-gray-700 dark:text-gray-200">{{ platform.label }}</span>
            </label>
          </div>
          <p id="protection-platform-hint" class="text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.protection.platformsHint') }}</p>
          <p v-if="!draft.scheduling_protection_platforms.length" role="status" data-test="protection-platforms-empty" class="rounded-lg bg-gray-50 px-3 py-2 text-xs text-gray-600 dark:bg-dark-800 dark:text-gray-300">{{ t('admin.upstreamManagement.protection.platformsEmpty') }}</p>
        </fieldset>
        <label class="block max-w-md space-y-2">
          <span class="font-semibold text-gray-900 dark:text-white">{{ t('admin.upstreamManagement.protection.globalPriority') }}</span>
          <select v-model="draft.scheduling_priority" class="input" data-test="global-scheduling-priority">
            <option value="cache_first">{{ t('admin.upstreamManagement.protection.priorities.cache_first') }}</option>
            <option value="ttft_first">{{ t('admin.upstreamManagement.protection.priorities.ttft_first') }}</option>
          </select>
        </label>
        <p class="mt-2 text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.protection.sharedMetrics') }}</p>
      </section>
      <section v-if="!probeOnly" class="space-y-4 rounded-2xl border border-gray-200 p-5 dark:border-dark-700" data-test="adaptive-settings">
        <div class="flex items-start justify-between gap-4">
          <div>
            <h4 class="font-semibold text-gray-900 dark:text-white">{{ t('admin.upstreamManagement.adaptive.title') }}</h4>
            <p class="mt-1 text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.adaptive.description') }}</p>
          </div>
          <Toggle v-model="draft.adaptive_scheduling.enabled" data-test="adaptive-enabled" :aria-label="t('admin.upstreamManagement.adaptive.title')" />
        </div>
        <div class="grid gap-x-6 gap-y-3 border-t border-gray-200 pt-4 dark:border-dark-700 sm:grid-cols-2">
          <div v-for="key in adaptiveFeatures" :key="key" class="flex items-start justify-between gap-3">
            <div>
              <p class="text-sm font-medium text-gray-800 dark:text-gray-200">{{ t(`admin.upstreamManagement.adaptive.${key}`) }}</p>
              <p class="mt-1 text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t(`admin.upstreamManagement.adaptive.hints.${key}`) }}</p>
            </div>
            <Toggle
              v-model="draft.adaptive_scheduling[key]"
              :disabled="!draft.adaptive_scheduling.enabled"
              :data-test="`adaptive-${key}`"
              :aria-label="t(`admin.upstreamManagement.adaptive.${key}`)"
            />
          </div>
        </div>
        <details class="border-t border-gray-200 pt-3 dark:border-dark-700">
          <summary class="cursor-pointer text-sm font-medium">{{ t('admin.upstreamManagement.adaptive.advanced') }}</summary>
          <div class="mt-3 grid gap-3 sm:grid-cols-3">
            <label v-for="(max, key) in adaptiveDurations" :key="key" class="space-y-1.5">
              <span class="text-sm">{{ t(`admin.upstreamManagement.adaptive.${key}`) }}</span>
              <input v-model.number="draft.adaptive_scheduling[key]" :data-test="`adaptive-${key}`" type="number" min="1" :max="max" step="1" class="input" />
              <span class="block text-xs text-gray-500 dark:text-gray-400">1–{{ max }}</span>
            </label>
          </div>
        </details>
        <p v-if="!adaptiveValid" role="alert" class="text-sm text-red-600 dark:text-red-400">{{ t('admin.upstreamManagement.adaptive.invalid') }}</p>
      </section>
      <section v-if="!probeOnly" class="rounded-2xl border border-gray-200 bg-gray-50/70 p-5 dark:border-dark-700 dark:bg-dark-800/60">
        <div class="flex items-start justify-between gap-5">
          <div class="min-w-0">
            <div class="flex items-center gap-1.5">
              <h4 class="text-base font-semibold text-gray-900 dark:text-white">{{ t('admin.upstreamManagement.ttftGuard.title') }}</h4>
              <HelpTooltip trigger="click" width-class="w-96">
                <div class="space-y-2 pr-5">
                  <p>{{ t('admin.upstreamManagement.ttftGuard.tip.definition') }}</p>
                  <p>{{ t('admin.upstreamManagement.ttftGuard.tip.scope') }}</p>
                  <ul class="list-disc space-y-1 pl-4">
                    <li>{{ t('admin.upstreamManagement.ttftGuard.tip.normal') }}</li>
                    <li>{{ t('admin.upstreamManagement.ttftGuard.tip.fast') }}</li>
                    <li>{{ t('admin.upstreamManagement.ttftGuard.tip.immediate') }}</li>
                    <li>{{ t('admin.upstreamManagement.ttftGuard.tip.recovery') }}</li>
                  </ul>
                </div>
              </HelpTooltip>
            </div>
            <p class="mt-1 max-w-2xl text-sm leading-6 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.ttftGuard.description') }}</p>
          </div>
          <Toggle v-model="draft.ttft_guard.enabled" :aria-label="t('admin.upstreamManagement.ttftGuard.enabled')" />
        </div>

        <div class="mt-5 grid gap-4 sm:grid-cols-2">
          <label class="space-y-1.5">
            <span class="text-sm font-medium text-gray-700 dark:text-gray-200">{{ t('admin.upstreamManagement.ttftGuard.threshold') }}</span>
            <input v-model.number="draft.ttft_guard.degradation_ttft_seconds" type="number" min="5" max="300" class="input" />
            <span class="block text-xs text-gray-400">5–300</span>
          </label>
          <label class="space-y-1.5">
            <span class="text-sm font-medium text-gray-700 dark:text-gray-200">{{ t('admin.upstreamManagement.ttftGuard.minSamples') }}</span>
            <input v-model.number="draft.ttft_guard.min_samples" type="number" min="2" max="20" class="input" />
            <span class="block text-xs text-gray-400">2–20</span>
          </label>
        </div>
      </section>

      <section v-if="!probeOnly" data-test="cache-guard-settings" class="rounded-2xl border border-violet-200 bg-violet-50/50 p-5 dark:border-violet-900/60 dark:bg-violet-950/20">
        <h4 class="text-base font-semibold text-gray-900 dark:text-white">{{ t('admin.upstreamManagement.cacheGuard.title') }}</h4>
        <p class="mt-1 text-sm leading-6 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.cacheGuard.description') }}</p>
        <div class="mt-5 grid gap-4 sm:grid-cols-2">
          <label class="space-y-1.5">
            <span class="text-sm font-medium text-gray-700 dark:text-gray-200">{{ t('admin.upstreamManagement.cacheGuard.mode') }}</span>
            <select v-model="draft.cache_guard.mode" data-test="cache-guard-mode" class="input">
              <option value="disabled">{{ t('admin.upstreamManagement.cacheGuard.modes.disabled') }}</option>
              <option value="observe">{{ t('admin.upstreamManagement.cacheGuard.modes.observe') }}</option>
              <option value="protect">{{ t('admin.upstreamManagement.cacheGuard.modes.protect') }}</option>
            </select>
          </label>
          <label v-for="field in cacheNumericFields" :key="field.key" class="space-y-1.5">
            <span class="text-sm font-medium text-gray-700 dark:text-gray-200">{{ t(`admin.upstreamManagement.cacheGuard.${field.key}`) }}</span>
            <input v-model.number="draft.cache_guard[field.key]" :data-test="`cache-guard-${field.key}`" type="number" :min="field.min" :max="field.max" :step="field.step || 1" class="input" />
          </label>
          <label class="space-y-1.5">
            <span class="text-sm font-medium text-gray-700 dark:text-gray-200">{{ t('admin.upstreamManagement.cacheGuard.session_window_migration_threshold_percent') }}</span>
            <input v-model.number="sessionWindowMigrationThreshold" data-test="cache-guard-session_window_migration_threshold_percent" type="number" min="0" max="100" step="0.1" :placeholder="t('admin.upstreamManagement.cacheGuard.sessionWindowThresholdPlaceholder')" class="input" />
            <span class="block text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.cacheGuard.sessionWindowThresholdHint') }}</span>
          </label>
        </div>
        <p class="mt-3 text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.cacheGuard.sampleHint', { count: draft.cache_guard.min_valid_requests }) }}</p>
        <p class="mt-1 text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.cacheGuard.recoveryHint', { count: draft.cache_guard.recovery_min_sessions }) }}</p>
        <p class="mt-1 text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.cacheGuard.evidenceExpiryHint') }}</p>
        <p class="mt-1 text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.cacheGuard.sessionHint') }}</p>
        <p v-if="!cacheGuardValid" role="alert" class="mt-2 text-sm text-red-600 dark:text-red-400">{{ t('admin.upstreamManagement.cacheGuard.invalid') }}</p>
      </section>

      <section v-if="!probeOnly" class="rounded-2xl border border-amber-200 bg-amber-50/60 p-5 dark:border-amber-900/60 dark:bg-amber-950/20">
        <div class="flex items-start gap-3">
          <div class="min-w-0 flex-1">
            <h4 class="text-base font-semibold text-gray-900 dark:text-white">{{ t('admin.upstreamManagement.retryStatusCodes.title') }}</h4>
            <p class="mt-1 text-sm leading-6 text-gray-600 dark:text-gray-300">{{ t('admin.upstreamManagement.retryStatusCodes.description') }}</p>
          </div>
        </div>
        <label class="mt-4 block max-w-xl space-y-1.5">
          <span class="text-sm font-medium text-gray-700 dark:text-gray-200">{{ t('admin.upstreamManagement.retryStatusCodes.label') }}</span>
          <input v-model="poolModeRetryStatusCodesInput" data-test="pool-mode-retry-status-codes" type="text" class="input" :placeholder="DEFAULT_POOL_MODE_RETRY_STATUS_CODES.join(', ')" />
          <span class="block text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.retryStatusCodes.hint', { default: DEFAULT_POOL_MODE_RETRY_STATUS_CODES.join(', ') }) }}</span>
          <span v-if="retryStatusCodesError" class="block text-sm text-red-600 dark:text-red-400">{{ retryStatusCodesError }}</span>
        </label>
      </section>

      <section v-if="probeOnly" class="rounded-2xl border border-gray-200 bg-white p-5 dark:border-dark-700 dark:bg-dark-900/60">
        <div>
          <h4 class="text-base font-semibold text-gray-900 dark:text-white">{{ t('admin.upstreamManagement.probeModels.title') }}</h4>
          <p class="mt-1 text-sm leading-6 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.probeModels.description') }}</p>
        </div>
        <label class="mt-5 block max-w-xs space-y-1.5">
          <span class="flex items-center gap-1.5 text-sm font-medium text-gray-700 dark:text-gray-200">
            {{ t('admin.upstreamManagement.probeModels.interval') }}
            <HelpTooltip width-class="w-72">
              <span>{{ t('admin.upstreamManagement.probeModels.intervalTip') }}</span>
            </HelpTooltip>
          </span>
          <div class="relative">
            <input
              v-model.number="probeIntervalMinutes"
              data-test="probe-interval-minutes"
              type="number"
              min="1"
              max="60"
              step="any"
              class="input pr-14"
            />
            <span class="pointer-events-none absolute inset-y-0 right-3 flex items-center text-xs text-gray-400 dark:text-dark-400">
              {{ t('admin.upstreamManagement.probeModels.minutes') }}
            </span>
          </div>
          <span class="block text-xs text-gray-400 dark:text-dark-500">{{ t('admin.upstreamManagement.probeModels.intervalRange') }}</span>
        </label>
        <div class="mt-5 grid gap-x-4 gap-y-5 sm:grid-cols-2 lg:grid-cols-3">
          <div v-for="platform in platforms" :key="platform.id" class="min-w-0 space-y-2">
            <label class="block space-y-1.5">
              <span class="block text-sm font-medium text-gray-700 dark:text-gray-200">{{ platform.label }}</span>
              <Select
                v-model="draft.probe_models[platform.id]"
                :options="candidateOptions[platform.id] || []"
                searchable
                creatable
                :creatable-prefix="t('admin.upstreamManagement.probeModels.useCustom')"
                :search-placeholder="t('admin.upstreamManagement.probeModels.search')"
                :placeholder="t('admin.upstreamManagement.probeModels.placeholder')"
              />
              <span v-if="!platform.probe_supported" class="block text-xs text-gray-400 dark:text-dark-500">{{ platform.probe_reason }}</span>
            </label>
            <label v-if="platform.probe_supported" class="flex items-center justify-between gap-2">
              <span class="text-xs text-gray-600 dark:text-gray-300">{{ t('admin.upstreamManagement.probeModels.platformInterval') }}</span>
              <span class="relative block w-28 shrink-0">
                <input
                  v-model.number="platformIntervalMinutes[platform.id]"
                  :data-test="`probe-interval-minutes-${platform.id}`"
                  :aria-label="t('admin.upstreamManagement.probeModels.platformIntervalLabel', { platform: platform.label })"
                  :aria-invalid="!isValidPlatformInterval(platformIntervalMinutes[platform.id]) || undefined"
                  :placeholder="String(probeIntervalMinutes || '')"
                  type="number"
                  min="1"
                  max="60"
                  step="any"
                  class="input pr-12"
                />
                <span class="pointer-events-none absolute inset-y-0 right-3 flex items-center text-xs text-gray-400 dark:text-dark-400">
                  {{ t('admin.upstreamManagement.probeModels.minutes') }}
                </span>
              </span>
            </label>
          </div>
        </div>
        <p v-if="!platformIntervalsValid" role="alert" class="mt-3 text-xs text-red-600 dark:text-red-400">
          {{ t('admin.upstreamManagement.probeModels.platformIntervalInvalid') }}
        </p>
        <div class="mt-6 border-t border-gray-200 pt-5 dark:border-dark-700">
          <h5 class="text-sm font-semibold text-gray-900 dark:text-white">{{ t('admin.upstreamManagement.confidenceProbe.title') }}</h5>
          <p class="mt-1 text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.confidenceProbe.description') }}</p>
          <label class="mt-4 block max-w-xs space-y-1.5">
            <span class="text-sm font-medium text-gray-700 dark:text-gray-200">{{ t('admin.upstreamManagement.confidenceProbe.timeout') }}</span>
            <input
              v-model.number="confidenceTimeoutSeconds"
              data-test="confidence-probe-timeout-seconds"
              aria-describedby="confidence-probe-timeout-hint"
              type="number"
              :min="MIN_CONFIDENCE_TIMEOUT_SECONDS"
              :max="MAX_CONFIDENCE_TIMEOUT_SECONDS"
              step="1"
              class="input"
            />
            <span id="confidence-probe-timeout-hint" class="block text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.confidenceProbe.timeoutHint') }}</span>
          </label>
        </div>
        <div class="mt-6 border-t border-gray-200 pt-5 dark:border-dark-700">
          <div class="flex items-start justify-between gap-5">
            <div class="min-w-0">
              <h5 class="text-sm font-semibold text-gray-900 dark:text-white">{{ t('admin.upstreamManagement.probeGuard.title') }}</h5>
              <p class="mt-1 text-xs leading-5 text-gray-500 dark:text-gray-400">{{ t('admin.upstreamManagement.probeGuard.description') }}</p>
            </div>
            <Toggle v-model="draft.probe_guard.enabled" :aria-label="t('admin.upstreamManagement.probeGuard.enabled')" />
          </div>
          <div class="mt-4 grid gap-4 sm:grid-cols-2">
            <label class="space-y-1.5">
              <span class="text-sm font-medium text-gray-700 dark:text-gray-200">{{ t('admin.upstreamManagement.probeGuard.suspendAfterFailures') }}</span>
              <input v-model.number="draft.probe_guard.suspend_after_failures" type="number" min="1" max="20" class="input" />
              <span class="block text-xs text-gray-400">1–20</span>
            </label>
            <label class="space-y-1.5">
              <span class="text-sm font-medium text-gray-700 dark:text-gray-200">{{ t('admin.upstreamManagement.probeGuard.recoverySuccesses') }}</span>
              <input v-model.number="draft.probe_guard.recovery_successes" type="number" min="1" max="20" class="input" />
              <span class="block text-xs text-gray-400">1–20</span>
            </label>
          </div>
        </div>
        <div class="mt-6 border-t border-gray-200 pt-5 dark:border-dark-700">
          <CustomErrorCodeSelector
            v-model="draft.probe_guard.custom_error_codes"
            v-model:enabled="draft.probe_guard.custom_error_codes_enabled"
            :title="t('admin.upstreamManagement.probeGuard.customErrorCodesTitle')"
            :hint="t('admin.upstreamManagement.probeGuard.customErrorCodesHint')"
            :warning="t('admin.upstreamManagement.probeGuard.customErrorCodesWarning')"
            :input-placeholder="t('admin.upstreamManagement.probeGuard.enterErrorCode')"
            :none-selected-text="t('admin.upstreamManagement.probeGuard.noneSelected')"
            :add-label="t('common.add')"
            :remove-label="t('common.remove')"
            :confirm-429-message="t('admin.upstreamManagement.probeGuard.customErrorCodes429Warning')"
            :confirm-529-message="t('admin.upstreamManagement.probeGuard.customErrorCodes529Warning')"
            :invalid-error-message="t('admin.accounts.invalidErrorCode')"
            :duplicate-error-message="t('admin.accounts.errorCodeExists')"
            @error="appStore.showError"
            @info="appStore.showInfo"
          />
          <p class="mt-2 text-xs leading-5 text-gray-500 dark:text-gray-400">
            {{ t('admin.upstreamManagement.probeGuard.appendHint') }}
          </p>
        </div>
      </section>

    </div>

    <template #footer>
      <div class="flex w-full justify-end gap-3">
        <button type="button" class="btn btn-secondary" :disabled="saving" @click="closeDialog">{{ t('common.cancel') }}</button>
        <button type="button" class="btn btn-primary" :disabled="loading || saving || !valid" @click="save">
          <Icon v-if="saving" name="refresh" size="sm" class="mr-1.5 animate-spin" />
          {{ t('common.save') }}
        </button>
      </div>
    </template>
  </BaseDialog>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import upstreamManagementAPI, { type AdaptiveSchedulingSettings, type ProbePlatformDescriptor, type UpstreamManagementSettings, type UpstreamCacheGuardSettings } from '@/api/admin/upstreamManagement'
import { useAppStore } from '@/stores/app'
import { extractApiErrorMessage } from '@/utils/apiError'
import BaseDialog from '@/components/common/BaseDialog.vue'
import HelpTooltip from '@/components/common/HelpTooltip.vue'
import Toggle from '@/components/common/Toggle.vue'
import Select, { type SelectOption } from '@/components/common/Select.vue'
import Icon from '@/components/icons/Icon.vue'
import PlatformIcon from '@/components/common/PlatformIcon.vue'
import { CONCRETE_PLATFORM_OPTIONS } from '@/constants/platforms'
import { schedulingProtectionPlatforms } from '@/utils/schedulingProtection'
import CustomErrorCodeSelector from '@/components/account/CustomErrorCodeSelector.vue'

const props = defineProps<{ show: boolean; probeOnly?: boolean }>()
const emit = defineEmits<{ (event: 'close'): void; (event: 'saved', value: UpstreamManagementSettings): void }>()
const { t } = useI18n()
const probeOnly = computed(() => props.probeOnly === true)
const appStore = useAppStore()

const platforms = ref<ProbePlatformDescriptor[]>([])
const legacyPlatforms: ProbePlatformDescriptor[] = [
  { id: 'openai', label: 'OpenAI', models: [], probe_supported: true },
  { id: 'anthropic', label: 'Anthropic', models: [], probe_supported: true },
  { id: 'gemini', label: 'Gemini', models: [], probe_supported: true }
]
type SettingsDraft = UpstreamManagementSettings & {
  adaptive_scheduling: AdaptiveSchedulingSettings
  cache_guard: UpstreamCacheGuardSettings
  scheduling_protection_platforms: string[]
}
const adaptiveFeatures = ['route_health', 'account_breaker', 'recent_overload', 'low_rate_first', 'adaptive_concurrency'] as const
const adaptiveDurations = { route_cooldown_seconds: 300, account_cooldown_seconds: 900, overload_seconds: 86400 }
const DEFAULT_CONFIDENCE_TIMEOUT_SECONDS = 60
const MIN_CONFIDENCE_TIMEOUT_SECONDS = 30
const MAX_CONFIDENCE_TIMEOUT_SECONDS = 90
const defaults: SettingsDraft = {
  adaptive_scheduling: {
    enabled: true, route_health: true, account_breaker: true, recent_overload: true,
    low_rate_first: false, adaptive_concurrency: false,
    route_cooldown_seconds: 15, account_cooldown_seconds: 60, overload_seconds: 60
  },
  scheduling_priority: 'cache_first',
  scheduling_protection_platforms: ['openai'],
  cache_guard: { mode: 'disabled', group_ids: [], threshold_percent: 75, window_minutes: 60, min_valid_requests: 20, recovery_threshold_percent: 80, cooldown_minutes: 10, trial_percent: 10, protection_evidence_expiry_minutes: 15, session_window_migration_threshold_percent: null, recovery_min_sessions: 3 },
  ttft_guard: { enabled: false, degradation_ttft_seconds: 20, min_samples: 5 },
  probe_guard: {
    enabled: true,
    suspend_after_failures: 3,
    recovery_successes: 3,
    custom_error_codes_enabled: false,
    custom_error_codes: []
  },
  probe_models: { openai: 'gpt-4o-mini', anthropic: 'claude-3-5-haiku-latest', gemini: 'gemini-2.0-flash' },
  probe_interval_seconds: 300,
  pool_mode_retry_status_codes: [401, 403, 429]
}
const draft = reactive<SettingsDraft>(structuredClone(defaults))
const adaptiveValid = computed(() => Object.entries(adaptiveDurations).every(([key, max]) => {
  const value = draft.adaptive_scheduling[key as keyof typeof adaptiveDurations]
  return Number.isInteger(value) && value >= 1 && value <= max
}))
const sessionWindowMigrationThreshold = computed<number | ''>({
  get: () => draft.cache_guard.session_window_migration_threshold_percent ?? '',
  set: value => { draft.cache_guard.session_window_migration_threshold_percent = value === '' ? null : value }
})
const cacheNumericFields: { key: Exclude<keyof UpstreamCacheGuardSettings, 'mode' | 'group_ids' | 'session_window_migration_threshold_percent'>; min: number; max: number; step?: number }[] = [
  { key: 'threshold_percent', min: 0, max: 100, step: 0.1 },
  { key: 'window_minutes', min: 5, max: 1440 },
  { key: 'min_valid_requests', min: 1, max: 100000 },
  { key: 'recovery_threshold_percent', min: 0, max: 100, step: 0.1 },
  { key: 'cooldown_minutes', min: 1, max: 1440 },
  { key: 'trial_percent', min: 1, max: 100 },
  { key: 'recovery_min_sessions', min: 1, max: 100 },
  { key: 'protection_evidence_expiry_minutes', min: 1, max: 1440 }
]
const cacheGuardValid = computed(() => {
  const guard = draft.cache_guard
  return ['disabled', 'observe', 'protect'].includes(guard.mode) &&
    guard.group_ids.every(id => Number.isInteger(id) && id > 0) &&
    cacheNumericFields.every(field => Number.isFinite(guard[field.key]) && guard[field.key] >= field.min && guard[field.key] <= field.max && (field.step === 0.1 || Number.isInteger(guard[field.key]))) &&
    (guard.session_window_migration_threshold_percent == null || (Number.isFinite(guard.session_window_migration_threshold_percent) && guard.session_window_migration_threshold_percent >= 0 && guard.session_window_migration_threshold_percent <= 100)) &&
    guard.recovery_threshold_percent > guard.threshold_percent
})
const probeIntervalMinutes = ref<number | ''>(5)
const platformIntervalMinutes = ref<Record<string, number | ''>>({})
const confidenceTimeoutSeconds = ref(DEFAULT_CONFIDENCE_TIMEOUT_SECONDS)
const candidates = reactive<Record<string, string[]>>({})
const loading = ref(false)
let loadGeneration = 0
const saving = ref(false)
const poolModeRetryStatusCodesInput = ref('')
const retryStatusCodesError = ref('')
const DEFAULT_POOL_MODE_RETRY_STATUS_CODES = [401, 403, 429]

const candidateOptions = computed<Record<string, SelectOption[]>>(() => Object.fromEntries(
  Object.entries(candidates).map(([platform, values]) => [platform, values.map(value => ({ value, label: value }))])
))

const isValidInterval = (value: number | '') => typeof value === 'number' && Number.isFinite(value) && value >= 1 && value <= 60
const isValidPlatformInterval = (value: number | '' | undefined) => value === undefined || value === '' || isValidInterval(value)
const platformIntervalsValid = computed(() => Object.values(platformIntervalMinutes.value).every(isValidPlatformInterval))

// Two decimal places keep minutes concise and round-trip every whole second.
const intervalMinutesDisplay = (seconds: number) => Number((seconds / 60).toFixed(2))

const valid = computed(() => {
  const threshold = Number(draft.ttft_guard.degradation_ttft_seconds)
  const samples = Number(draft.ttft_guard.min_samples)
  const confidenceTimeout = Number(confidenceTimeoutSeconds.value)
  const suspendAfterFailures = Number(draft.probe_guard.suspend_after_failures)
  const recoverySuccesses = Number(draft.probe_guard.recovery_successes)
  const customCodes = draft.probe_guard.custom_error_codes || []
  parsePoolModeRetryStatusCodes()
  return Number.isFinite(threshold) && threshold >= 5 && threshold <= 300 &&
    Number.isInteger(samples) && samples >= 2 && samples <= 20 &&
    isValidInterval(probeIntervalMinutes.value) &&
    (!probeOnly.value || platformIntervalsValid.value) &&
    (!probeOnly.value || (Number.isInteger(confidenceTimeout) && confidenceTimeout >= MIN_CONFIDENCE_TIMEOUT_SECONDS && confidenceTimeout <= MAX_CONFIDENCE_TIMEOUT_SECONDS)) &&
    Number.isInteger(suspendAfterFailures) && suspendAfterFailures >= 1 && suspendAfterFailures <= 20 &&
    Number.isInteger(recoverySuccesses) && recoverySuccesses >= 1 && recoverySuccesses <= 20 &&
    customCodes.every(code => Number.isInteger(code) && code >= 100 && code <= 599) &&
    platforms.value.filter(platform => platform.probe_supported).every(platform => {
      const value = draft.probe_models[platform.id]?.trim() || ''
      return value.length > 0 && value.length <= 120
    }) && parsePoolModeRetryStatusCodes() !== null && (probeOnly.value || (cacheGuardValid.value && adaptiveValid.value))
})

function parsePoolModeRetryStatusCodes(): number[] | null {
  retryStatusCodesError.value = ''
  const raw = poolModeRetryStatusCodesInput.value.trim()
  if (!raw) return []
  const values = raw.split(',').map(value => value.trim()).filter(Boolean)
  const parsed: number[] = []
  for (const value of values) {
    if (!/^\d+$/.test(value)) {
      retryStatusCodesError.value = t('admin.upstreamManagement.retryStatusCodes.invalid')
      return null
    }
    const code = Number(value)
    if (!Number.isInteger(code) || code < 100 || code > 599) {
      retryStatusCodesError.value = t('admin.upstreamManagement.retryStatusCodes.invalid')
      return null
    }
    parsed.push(code)
  }
  return Array.from(new Set(parsed)).sort((a, b) => a - b)
}

async function load() {
  const request = ++loadGeneration
  loading.value = true
  try {
    const [settings, options] = await Promise.all([
      (probeOnly.value ? upstreamManagementAPI.getProbeSettings() : upstreamManagementAPI.getSettings()),
      upstreamManagementAPI.getProbeModelCandidates()
    ])
    if (request !== loadGeneration || !props.show) return
    draft.adaptive_scheduling = { ...defaults.adaptive_scheduling, ...settings.adaptive_scheduling }
    draft.cache_guard = { ...defaults.cache_guard, ...settings.cache_guard, group_ids: [...(settings.cache_guard?.group_ids || [])] }
    draft.cache_guard.session_window_migration_threshold_percent = settings.cache_guard?.session_window_migration_threshold_percent ?? null
    draft.cache_guard.recovery_min_sessions = settings.cache_guard?.recovery_min_sessions ?? defaults.cache_guard.recovery_min_sessions
    Object.assign(draft.ttft_guard, settings.ttft_guard)
    draft.scheduling_priority = settings.scheduling_priority ?? 'cache_first'
    draft.scheduling_protection_platforms = schedulingProtectionPlatforms(settings)
    Object.assign(draft.probe_guard, settings.probe_guard || defaults.probe_guard)
    draft.probe_models = { ...defaults.probe_models, ...(settings.probe_models || {}) }
    draft.probe_interval_seconds = settings.probe_interval_seconds ?? defaults.probe_interval_seconds
    confidenceTimeoutSeconds.value = settings.confidence_probe_timeout_seconds ?? DEFAULT_CONFIDENCE_TIMEOUT_SECONDS
    if (settings.confidence_probe?.enabled && !settings.confidence_probe.model_selection_version) {
      draft.probe_models.openai = 'gpt-6.1-sol'
    }
    const loadedRetryStatusCodes = settings.pool_mode_retry_status_codes?.length ? settings.pool_mode_retry_status_codes : DEFAULT_POOL_MODE_RETRY_STATUS_CODES
    draft.pool_mode_retry_status_codes = [...loadedRetryStatusCodes]
    poolModeRetryStatusCodesInput.value = loadedRetryStatusCodes.join(', ')
    retryStatusCodesError.value = ''
    probeIntervalMinutes.value = Math.max(1, Math.min(60, intervalMinutesDisplay(draft.probe_interval_seconds)))
    platformIntervalMinutes.value = Object.fromEntries(Object.entries(settings.probe_interval_seconds_by_platform || {}).map(
      ([platform, seconds]) => [platform, intervalMinutesDisplay(seconds)]
    ))
    platforms.value = options.platforms?.length ? options.platforms : legacyPlatforms
    for (const platform of platforms.value) {
      candidates[platform.id] = options.candidates[platform.id] || platform.models || []
      if (draft.probe_models[platform.id] === undefined) draft.probe_models[platform.id] = candidates[platform.id][0] || ''
    }
  } catch (error) {
    if (request !== loadGeneration || !props.show) return
    appStore.showError(extractApiErrorMessage(error, t('admin.upstreamManagement.settings.loadFailed')))
    emit('close')
  } finally {
    if (request === loadGeneration) loading.value = false
  }
}

async function save() {
  if (!valid.value) {
    appStore.showError(t('admin.upstreamManagement.settings.invalid'))
    return
  }
  saving.value = true
  try {
    const retryStatusCodes = parsePoolModeRetryStatusCodes()
    if (!retryStatusCodes) return
    const previousRetryStatusCodes = draft.pool_mode_retry_status_codes || DEFAULT_POOL_MODE_RETRY_STATUS_CODES
    const retryChanged = JSON.stringify(previousRetryStatusCodes) !== JSON.stringify(retryStatusCodes)
    if (retryChanged) {
      const confirmed = window.confirm(retryStatusCodes.length === 0
        ? t('admin.upstreamManagement.retryStatusCodes.clearConfirm')
        : t('admin.upstreamManagement.retryStatusCodes.overwriteConfirm'))
      if (!confirmed) return
    }
    const payload: UpstreamManagementSettings = {
      ...(probeOnly.value ? {} : {
        adaptive_scheduling: { ...draft.adaptive_scheduling },
        scheduling_priority: draft.scheduling_priority,
        scheduling_protection_platforms: [...draft.scheduling_protection_platforms].sort()
      }),
      ttft_guard: { ...draft.ttft_guard },
      probe_guard: {
        enabled: Boolean(draft.probe_guard.enabled),
        suspend_after_failures: Number(draft.probe_guard.suspend_after_failures),
        recovery_successes: Number(draft.probe_guard.recovery_successes),
        custom_error_codes_enabled: Boolean(draft.probe_guard.custom_error_codes_enabled),
        custom_error_codes: Array.from(new Set(draft.probe_guard.custom_error_codes || [])).sort((a, b) => a - b)
      },
      probe_models: Object.fromEntries(Object.entries(draft.probe_models).map(([platform, model]) => [platform, model.trim()])),
      probe_interval_seconds: Math.round(Number(probeIntervalMinutes.value) * 60),
      ...(probeOnly.value ? {
        probe_interval_seconds_by_platform: Object.fromEntries(Object.entries(platformIntervalMinutes.value).flatMap(
          ([platform, minutes]) => minutes === '' ? [] : [[platform, Math.round(minutes * 60)]]
        )),
        confidence_probe_timeout_seconds: Number(confidenceTimeoutSeconds.value)
      } : {}),
      ...(probeOnly.value ? {} : { pool_mode_retry_status_codes: retryStatusCodes, cache_guard: { ...draft.cache_guard, session_window_migration_threshold_percent: draft.cache_guard.session_window_migration_threshold_percent == null ? null : Number(draft.cache_guard.session_window_migration_threshold_percent), recovery_min_sessions: Number(draft.cache_guard.recovery_min_sessions), group_ids: [...new Set(draft.cache_guard.group_ids)].sort((a, b) => a - b) } })
    }
    const saved = probeOnly.value
      ? await upstreamManagementAPI.updateProbeSettings(payload)
      : await upstreamManagementAPI.updateSettings(payload)
    appStore.showSuccess(t('admin.upstreamManagement.saved'))
    emit('saved', saved)
    emit('close')
  } catch (error) {
    appStore.showError(extractApiErrorMessage(error, t('admin.upstreamManagement.saveFailed')))
  } finally {
    saving.value = false
  }
}

function closeDialog() {
  if (!saving.value) emit('close')
}

watch(() => props.show, visible => {
  if (visible) load()
  else { ++loadGeneration; loading.value = false }
}, { immediate: true })
</script>
