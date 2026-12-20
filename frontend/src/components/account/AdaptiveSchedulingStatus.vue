<template>
  <component
    :is="expanded ? 'section' : 'details'"
    data-test="adaptive-status"
    class="text-xs leading-5 text-gray-600 dark:text-gray-300"
    :class="expanded ? 'rounded-lg bg-gray-50 p-3 dark:bg-dark-800' : 'mt-1 w-44 whitespace-normal text-left'"
  >
    <component
      :is="expanded ? 'h4' : 'summary'"
      class="font-medium"
      :class="[{ 'cursor-pointer': !expanded }, remaining || snapshot.probe || snapshot.recent_overload ? 'text-amber-700 dark:text-amber-400' : 'text-gray-700 dark:text-gray-200']"
      @click.stop
    >
      {{ translate('sources', snapshot.source) }} · {{ t('admin.upstreamManagement.adaptive.capacity', { effective, configured }) }}
      <span v-if="snapshot.probe || deadline" class="block tabular-nums">
        <span v-if="snapshot.probe">{{ t('admin.upstreamManagement.adaptive.probing') }}</span>
        <span v-if="snapshot.probe && deadline"> · </span>
        <span v-if="deadline">{{ remaining ? t('admin.upstreamManagement.adaptive.retry', { seconds: remaining }) : t('admin.upstreamManagement.adaptive.expired') }}</span>
      </span>
    </component>
    <p v-if="snapshot.source !== 'runtime_event'" class="mt-1 text-gray-500 dark:text-gray-400">
      {{ t('admin.upstreamManagement.adaptive.projectionHint') }}
    </p>
    <dl class="mt-2 grid gap-x-4 gap-y-1 break-words" :class="expanded ? 'sm:grid-cols-2' : 'grid-cols-1'">
      <div v-for="field in fields" :key="field.key" class="flex flex-wrap justify-between gap-x-3">
        <dt class="text-gray-500 dark:text-gray-400">{{ t(`admin.upstreamManagement.adaptive.${field.key}`) }}</dt>
        <dd class="min-w-0 font-medium tabular-nums">{{ field.value }}</dd>
      </div>
    </dl>
  </component>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import type { AdaptiveSchedulingSnapshot } from '@/types'
import { adaptiveDeadline } from '@/utils/adaptiveScheduling'

const props = defineProps<{ snapshot: AdaptiveSchedulingSnapshot; model?: string; expanded?: boolean; shared?: boolean }>()
const { t, te } = useI18n()
const deadline = computed(() => adaptiveDeadline(props.snapshot))
const remaining = ref(0)
watch(deadline, (end, _, onCleanup) => {
  const tick = () => { remaining.value = Math.max(0, Math.ceil((end - Date.now()) / 1000)) }
  tick()
  if (!remaining.value) return
  const timer = setInterval(() => {
    tick()
    if (!remaining.value) clearInterval(timer)
  }, 1000)
  onCleanup(() => clearInterval(timer))
}, { immediate: true })

function translate(category: string, code: string) {
  const key = `admin.upstreamManagement.adaptive.${category}.${code}`
  return code && /^[a-z0-9_]+$/.test(code) && te(key) ? t(key) : code || '—'
}
const configured = computed(() => props.snapshot.configured_concurrency === 0
  ? t('admin.upstreamConfigs.concurrency.unlimited') : props.snapshot.configured_concurrency ?? '—')
const effective = computed(() => props.snapshot.configured_concurrency === 0 && props.snapshot.effective_concurrency === 0
  ? t('admin.upstreamConfigs.concurrency.unlimited') : props.snapshot.effective_concurrency ?? '—')
function flag(value: boolean) {
  if (value == null) return '—'
  return value ? t('admin.upstreamManagement.adaptive.yes') : t('admin.upstreamManagement.adaptive.no')
}
const fields = computed(() => {
  const s = props.snapshot
  return [
    ...(props.model ? [{ key: 'modelLabel', value: props.model }] : []),
    { key: 'route_health', value: translate('states', props.model || props.shared ? s.route_state : 'unknown') },
    { key: 'accountHealth', value: translate('states', s.account_state) },
    { key: 'reason', value: translate('reasons', s.reason) },
    { key: 'failures', value: `${s.failures ?? '—'} / ${s.samples ?? '—'}` },
    { key: 'recent_overload', value: flag(s.recent_overload) },
    { key: 'probe', value: flag(s.probe) },
    ...(props.shared || s.low_rate_first == null ? [] : [{ key: 'low_rate_first', value: flag(s.low_rate_first) }]),
    { key: 'configured', value: configured.value },
    { key: 'effective', value: effective.value }
  ]
})
</script>
