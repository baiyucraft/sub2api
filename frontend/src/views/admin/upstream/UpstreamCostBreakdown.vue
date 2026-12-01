<template>
  <section class="cost-summary" data-test="upstream-cost-breakdown">
    <header class="mb-3 flex flex-wrap items-center gap-x-3 gap-y-1">
      <h3 class="text-sm font-semibold text-gray-900 dark:text-dark-50">
        {{ t('admin.upstreamCostAccounting.summary') }}
      </h3>
      <span v-if="!costs.reports_enabled" class="rounded-md bg-amber-50 px-2 py-0.5 text-xs font-medium text-amber-800 dark:bg-amber-950/40 dark:text-amber-300">
        {{ t('admin.upstreamCostAccounting.preview') }}
      </span>
    </header>
    <div class="cost-metrics">
      <dl class="cost-headline rounded-lg bg-gray-50 dark:bg-dark-800">
        <dt>{{ t('admin.upstreamCostAccounting.totalCost') }}</dt>
        <dd class="text-lg font-semibold text-gray-900 dark:text-dark-50" :title="formatExact(costs.total_cost)">
          {{ formatAmount(costs.total_cost) }}
        </dd>
      </dl>
      <dl class="cost-headline rounded-lg bg-gray-50 dark:bg-dark-800">
        <dt>{{ t('admin.upstreamCostAccounting.profitAfterOperations') }}</dt>
        <dd
          class="text-lg font-semibold"
          :class="costs.profit_after_operations < 0 ? 'text-red-700 dark:text-red-400' : 'text-gray-900 dark:text-dark-50'"
          :title="formatExact(costs.profit_after_operations)"
        >
          {{ formatAmount(costs.profit_after_operations) }}
        </dd>
      </dl>
      <dl class="cost-components">
        <div v-for="metric in components" :key="metric.label" class="min-w-0">
          <dt>{{ t(`admin.upstreamCostAccounting.${metric.label}`) }}</dt>
          <dd class="text-sm font-semibold text-gray-900 dark:text-dark-50" :title="formatExact(metric.value)">
            {{ formatAmount(metric.value) }}
          </dd>
          <dd v-if="metric.label === 'businessCost' && costs.business_retry_cost > 0" class="text-xs text-gray-500 dark:text-dark-300">
            {{ t('admin.upstreamCostAccounting.retryIncluded', { amount: formatAmount(costs.business_retry_cost) }) }}
          </dd>
        </div>
      </dl>
    </div>
    <p v-if="costs.operational_attempts || costs.quota_only_count || costs.coverage_started_at"
       class="mt-3 flex flex-wrap gap-x-4 gap-y-1 border-t border-gray-100 pt-2 text-xs text-gray-500 dark:border-dark-700 dark:text-dark-300">
      <span>{{ t('admin.upstreamCostAccounting.operationalAttempts', { count: formatCount(costs.operational_attempts) }) }}</span>
      <span v-if="costs.quota_only_count">{{ t('admin.upstreamCostAccounting.quotaOnly', { count: formatCount(costs.quota_only_count) }) }}</span>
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
const components = computed(() => [
  { label: 'businessRevenue', value: props.costs.business_revenue },
  { label: 'businessCost', value: props.costs.business_cost },
  { label: 'operationalCost', value: props.costs.operational_cost }
])
const currencyOptions = {
  style: 'currency',
  currency: 'USD',
  currencyDisplay: 'narrowSymbol',
  minimumFractionDigits: 2
} as const
const displayFormatter = computed(() => new Intl.NumberFormat(locale.value, currencyOptions))
const exactFormatter = computed(() => new Intl.NumberFormat(locale.value, { ...currencyOptions, maximumFractionDigits: 12 }))
const countFormatter = computed(() => new Intl.NumberFormat(locale.value))
const formatCount = (value: number) => countFormatter.value.format(value)
const formatExact = (value: number) => exactFormatter.value.format(value)
const formatAmount = (value: number) => Math.abs(value) > 0 && Math.abs(value) < 0.005
  ? formatExact(value)
  : displayFormatter.value.format(value)
</script>

<style scoped>
.cost-summary {
  container-type: inline-size;
}

.cost-metrics,
.cost-components {
  display: grid;
  gap: 0.625rem;
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.cost-headline {
  padding: 0.625rem 0.75rem;
}

.cost-components {
  grid-column: 1 / -1;
  padding: 0.125rem 0.75rem;
}

.cost-metrics dt {
  @apply text-xs leading-snug text-gray-600 dark:text-dark-300;
}

.cost-metrics dd {
  @apply mt-0.5 break-words tabular-nums;
}

@container (min-width: 28rem) {
  .cost-components {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@container (min-width: 48rem) {
  .cost-metrics {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1.1fr) minmax(0, 2.65fr);
    align-items: stretch;
  }

  .cost-components {
    grid-column: auto;
    align-items: start;
    padding-top: 0.625rem;
  }
}
</style>
