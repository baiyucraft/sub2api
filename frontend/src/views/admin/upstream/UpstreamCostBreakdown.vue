<template>
  <section class="space-y-2 text-xs" data-test="upstream-cost-breakdown">
    <p v-if="!costs.reports_enabled" class="font-medium text-gray-600 dark:text-dark-200">
      {{ t('admin.upstreamCostAccounting.preview') }}
    </p>
    <dl class="grid grid-cols-2 gap-x-3 gap-y-2">
      <div v-for="metric in metrics" :key="metric.label" class="min-w-0">
        <dt class="text-gray-500 dark:text-dark-300">{{ t(`admin.upstreamCostAccounting.${metric.label}`) }}</dt>
        <dd class="font-semibold tabular-nums text-gray-900 dark:text-dark-50">
          {{ metric.value === null ? t('admin.upstreamCostAccounting.unpricedProfit') : formatAmount(metric.value) }}
        </dd>
      </div>
    </dl>
    <p class="flex flex-wrap gap-x-3 gap-y-1 text-gray-500 dark:text-dark-300">
      <span>{{ t('admin.upstreamCostAccounting.operationalAttempts', { count: costs.operational_attempts }) }}</span>
      <span v-if="costs.quota_only_count">{{ t('admin.upstreamCostAccounting.quotaOnly', { count: costs.quota_only_count }) }}</span>
      <span v-if="costs.unpriced_count" class="font-medium text-amber-700 dark:text-amber-300">{{ t('admin.upstreamCostAccounting.unpriced', { count: costs.unpriced_count }) }}</span>
      <span v-if="costs.business_retry_unpriced_count">{{ t('admin.upstreamCostAccounting.businessRetryUnpriced', { count: costs.business_retry_unpriced_count }) }}</span>
      <span v-if="costs.unattributed_count">{{ t('admin.upstreamCostAccounting.unattributed', { count: costs.unattributed_count }) }}</span>
      <span v-if="costs.coverage_started_at">{{ t('admin.upstreamCostAccounting.coverage', { time: new Date(costs.coverage_started_at).toLocaleString() }) }}</span>
    </p>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { UpstreamCostBreakdown } from '@/api/admin/upstreamConfigs'

const props = defineProps<{ costs: UpstreamCostBreakdown }>()
const { t, locale } = useI18n()
const metrics = computed(() => [
  { label: 'businessRevenue', value: props.costs.business_revenue },
  { label: 'businessCost', value: props.costs.business_cost },
  { label: 'businessRetryCost', value: props.costs.business_retry_cost },
  { label: 'operationalCost', value: props.costs.operational_cost },
  { label: 'knownTotalCost', value: props.costs.known_total_cost },
  { label: 'profitAfterOperations', value: props.costs.profit_after_operations }
])
const formatter = computed(() => new Intl.NumberFormat(locale.value, {
  style: 'currency',
  currency: 'USD',
  currencyDisplay: 'narrowSymbol',
  minimumFractionDigits: 2,
  maximumFractionDigits: 6
}))
const formatAmount = (value: number) => formatter.value.format(value)
</script>
