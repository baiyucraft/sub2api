<template>
  <span
    class="relative inline-flex max-w-full cursor-help flex-wrap items-baseline gap-x-1 rounded font-medium text-red-600 outline-none focus-visible:ring-2 focus-visible:ring-primary-500 dark:text-red-400"
    tabindex="0"
    :aria-label="[t('admin.dashboard.totalAccountCost'), displayedTotal, pendingLabel].filter(Boolean).join(' ')"
    :aria-describedby="open ? tooltipId : undefined"
    @mouseenter="open = true"
    @mouseleave="open = false"
    @focus="open = true"
    @blur="open = false"
    @click="open = true"
    @keydown.esc.stop="open = false"
  >
    <span v-if="displayedTotal" data-testid="account-cost-total" class="break-words tabular-nums">{{ displayedTotal }}</span>
    <span v-if="pendingLabel" class="text-amber-700 dark:text-amber-400">{{ pendingLabel }}</span>
    <span
      v-if="open"
      :id="tooltipId"
      role="tooltip"
      class="pointer-events-none absolute left-0 top-full z-30 mt-2 flex w-max max-w-[calc(100vw-2rem)] flex-wrap items-center gap-1 rounded-lg border border-gray-200 bg-white px-3 py-2 text-xs font-normal shadow-lg dark:border-dark-600 dark:bg-dark-800"
    >
      <span v-if="breakdown" class="grid w-full gap-1.5 text-gray-700 dark:text-gray-200">
        <span v-for="row in costRows" :key="row.label" class="flex flex-wrap justify-between gap-x-4">
          <span>{{ t(row.label) }}</span>
          <span class="font-medium tabular-nums">{{ row.amount === 0 && pendingLabel ? '–' : formatCost(row.amount) }}</span>
        </span>
        <span v-if="pendingLabel" class="border-t border-gray-100 pt-1.5 text-amber-700 dark:border-dark-600 dark:text-amber-400">{{ pendingLabel }}</span>
      </span>
      <template v-else>
        <span class="text-orange-500 dark:text-orange-400"><span class="sr-only">{{ t('admin.dashboard.usageAccountCost') }} </span>${{ usageCost }}</span>
        <span class="text-gray-400">+</span>
        <span class="text-amber-600 dark:text-amber-400"><span class="sr-only">{{ t('admin.dashboard.extraCost') }} </span>${{ extraCost }}</span>
      </template>
    </span>
  </span>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { UsageAccountCostBreakdown } from '@/api/admin/usage'

const props = defineProps<{
  totalCost: string
  usageCost: string
  extraCost: string
  tooltipId: string
  breakdown?: UsageAccountCostBreakdown
}>()
const { t } = useI18n()
const open = ref(false)

const pendingLabel = computed(() => {
  const count = props.breakdown?.unpriced_count ?? 0
  return count > 0 ? t('admin.upstreamCostAccounting.unpriced', { count }) : ''
})

const formatCost = (usd: number) => `$${usd.toFixed(4)}`

const displayedTotal = computed(() => {
  const breakdown = props.breakdown
  if (!breakdown) return `$${props.totalCost}`
  const { usd } = breakdown
  const total = usd.business_cost + usd.operational_cost + usd.extra_cost
  return total === 0 && pendingLabel.value ? '' : formatCost(total)
})

const costRows = computed(() => {
  const breakdown = props.breakdown
  if (!breakdown) return []
  const { usd } = breakdown
  return [
    { label: 'admin.upstreamCostAccounting.businessCost', amount: usd.business_cost },
    { label: 'admin.upstreamCostAccounting.operationalCost', amount: usd.operational_cost },
    { label: 'admin.dashboard.extraCost', amount: usd.extra_cost },
  ]
})
</script>
