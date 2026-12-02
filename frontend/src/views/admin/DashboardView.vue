<template>
  <AppLayout>
    <div class="space-y-6">
      <!-- Loading State -->
      <div v-if="loading && !stats" class="flex items-center justify-center py-12">
        <LoadingSpinner />
      </div>

      <template v-else-if="stats">
        <!-- Row 1: Core Stats -->
        <div class="grid grid-cols-2 gap-4 lg:grid-cols-4">
          <!-- Total API Keys -->
          <div class="card p-4">
            <div class="flex items-center gap-3">
              <div class="rounded-lg bg-blue-100 p-2 dark:bg-blue-900/30">
                <Icon name="key" size="md" class="text-blue-600 dark:text-blue-400" :stroke-width="2" />
              </div>
              <div>
                <p class="text-xs font-medium text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.apiKeys') }}
                </p>
                <p class="text-xl font-bold text-gray-900 dark:text-white">
                  {{ stats.total_api_keys }}
                </p>
                <p class="text-xs text-green-600 dark:text-green-400">
                  {{ stats.active_api_keys }} {{ t('common.active') }}
                </p>
              </div>
            </div>
          </div>

          <!-- Service Accounts -->
          <div class="card p-4">
            <div class="flex items-center gap-3">
              <div class="rounded-lg bg-purple-100 p-2 dark:bg-purple-900/30">
                <Icon name="server" size="md" class="text-purple-600 dark:text-purple-400" :stroke-width="2" />
              </div>
              <div>
                <p class="text-xs font-medium text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.accounts') }}
                </p>
                <p class="text-xl font-bold text-gray-900 dark:text-white">
                  {{ stats.total_accounts }}
                </p>
                <p class="text-xs">
                  <span class="text-green-600 dark:text-green-400"
                    >{{ stats.normal_accounts }} {{ t('common.active') }}</span
                  >
                  <span v-if="stats.error_accounts > 0" class="ml-1 text-red-500"
                    >{{ stats.error_accounts }} {{ t('common.error') }}</span
                  >
                </p>
              </div>
            </div>
          </div>

          <!-- Today Requests -->
          <div class="card p-4">
            <div class="flex items-center gap-3">
              <div class="rounded-lg bg-green-100 p-2 dark:bg-green-900/30">
                <Icon name="chart" size="md" class="text-green-600 dark:text-green-400" :stroke-width="2" />
              </div>
              <div>
                <p class="text-xs font-medium text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.todayRequests') }}
                </p>
                <p class="text-xl font-bold text-gray-900 dark:text-white">
                  {{ stats.today_requests }}
                </p>
                <p class="text-xs text-gray-500 dark:text-gray-400">
                  {{ t('common.total') }}: {{ formatNumber(stats.total_requests) }}
                </p>
              </div>
            </div>
          </div>

          <!-- New Users Today -->
          <div class="card p-4">
            <div class="flex items-center gap-3">
              <div class="rounded-lg bg-emerald-100 p-2 dark:bg-emerald-900/30">
                <Icon name="userPlus" size="md" class="text-emerald-600 dark:text-emerald-400" :stroke-width="2" />
              </div>
              <div>
                <p class="text-xs font-medium text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.users') }}
                </p>
                <p class="text-xl font-bold text-emerald-600 dark:text-emerald-400">
                  +{{ stats.today_new_users }}
                </p>
                <p class="text-xs text-gray-500 dark:text-gray-400">
                  {{ t('common.total') }}: {{ formatNumber(stats.total_users) }}
                </p>
              </div>
            </div>
          </div>
        </div>

        <!-- Row 2: Token Stats -->
        <div class="grid grid-cols-2 gap-4 lg:grid-cols-4">
          <!-- Today Tokens -->
          <div class="card p-4">
            <div class="flex items-center gap-3">
              <div class="rounded-lg bg-amber-100 p-2 dark:bg-amber-900/30">
                <Icon name="cube" size="md" class="text-amber-600 dark:text-amber-400" :stroke-width="2" />
              </div>
              <div>
                <p class="text-xs font-medium text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.todayTokens') }}
                </p>
                <p class="text-xl font-bold text-gray-900 dark:text-white">
                  {{ formatTokens(stats.today_tokens) }}
                </p>
                <p class="text-xs">
                  <span
                    class="text-green-600 dark:text-green-400"
                    :title="t('admin.dashboard.actual')"
                    >${{ formatCost(stats.today_actual_cost) }}</span
                  >
                  <span class="text-gray-400 dark:text-gray-500"> / </span>
                  <AccountCostAmount
                    tooltip-id="today-account-cost-breakdown"
                    :total-cost="formatCost(combinedAccountCost('today'))"
                    :usage-cost="formatCost(usageAccountCost('today'))"
                    :extra-cost="formatCost(extraCost('today'))"
                  />
                  <span class="text-gray-400 dark:text-gray-500"> · </span>
                  <span
                    class="text-gray-400 dark:text-gray-500"
                    :title="t('admin.dashboard.standard')"
                    >${{ formatCost(stats.today_cost) }}</span
                  >
                </p>
              </div>
            </div>
          </div>

          <!-- Total Tokens -->
          <div class="card p-4">
            <div class="flex items-center gap-3">
              <div class="rounded-lg bg-indigo-100 p-2 dark:bg-indigo-900/30">
                <Icon name="database" size="md" class="text-indigo-600 dark:text-indigo-400" :stroke-width="2" />
              </div>
              <div>
                <p class="text-xs font-medium text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.totalTokens') }}
                </p>
                <p class="text-xl font-bold text-gray-900 dark:text-white">
                  {{ formatTokens(stats.total_tokens) }}
                </p>
                <p class="text-xs">
                  <span
                    class="text-green-600 dark:text-green-400"
                    :title="t('admin.dashboard.actual')"
                    >${{ formatCost(stats.total_actual_cost) }}</span
                  >
                  <span class="text-gray-400 dark:text-gray-500"> / </span>
                  <AccountCostAmount
                    tooltip-id="total-account-cost-breakdown"
                    :total-cost="formatCost(combinedAccountCost('total'))"
                    :usage-cost="formatCost(usageAccountCost('total'))"
                    :extra-cost="formatCost(extraCost('total'))"
                  />
                  <span class="text-gray-400 dark:text-gray-500"> · </span>
                  <span
                    class="text-gray-400 dark:text-gray-500"
                    :title="t('admin.dashboard.standard')"
                    >${{ formatCost(stats.total_cost) }}</span
                  >
                </p>
              </div>
            </div>
          </div>

          <!-- Performance (RPM/TPM) -->
          <div class="card p-4">
            <div class="flex items-center gap-3">
              <div class="rounded-lg bg-violet-100 p-2 dark:bg-violet-900/30">
                <Icon name="bolt" size="md" class="text-violet-600 dark:text-violet-400" :stroke-width="2" />
              </div>
              <div class="flex-1">
                <p class="text-xs font-medium text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.performance') }}
                </p>
                <div class="flex items-baseline gap-2">
                  <p class="text-xl font-bold text-gray-900 dark:text-white">
                    {{ formatTokens(stats.rpm) }}
                  </p>
                  <span class="text-xs text-gray-500 dark:text-gray-400">RPM</span>
                </div>
                <div class="flex items-baseline gap-2">
                  <p class="text-sm font-semibold text-violet-600 dark:text-violet-400">
                    {{ formatTokens(stats.tpm) }}
                  </p>
                  <span class="text-xs text-gray-500 dark:text-gray-400">TPM</span>
                </div>
              </div>
            </div>
          </div>

          <!-- Avg Response Time -->
          <div class="card p-4">
            <div class="flex items-center gap-3">
              <div class="rounded-lg bg-rose-100 p-2 dark:bg-rose-900/30">
                <Icon name="clock" size="md" class="text-rose-600 dark:text-rose-400" :stroke-width="2" />
              </div>
              <div>
                <p class="text-xs font-medium text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.avgResponse') }}
                </p>
                <p class="text-xl font-bold text-gray-900 dark:text-white">
                  {{ formatDuration(stats.average_duration_ms) }}
                </p>
                <p class="text-xs text-gray-500 dark:text-gray-400">
                  {{ stats.active_users }} {{ t('admin.dashboard.activeUsers') }}
                </p>
              </div>
            </div>
          </div>
        </div>

        <!-- Quick Actions -->
        <div class="card p-4">
          <div class="mb-3 flex items-center justify-between">
            <h2 class="text-sm font-semibold text-gray-900 dark:text-white">
              {{ t('admin.dashboard.quickActions') }}
            </h2>
          </div>
          <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
            <button
              v-if="canUseBatchImage"
              type="button"
              class="group flex items-center gap-3 rounded-lg bg-gray-50 p-3 text-left transition-colors hover:bg-sky-50 dark:bg-dark-800/50 dark:hover:bg-sky-900/20"
              @click="router.push('/batch-image')"
            >
              <span class="flex h-10 w-10 flex-shrink-0 items-center justify-center rounded-lg bg-sky-100 text-sky-600 dark:bg-sky-900/30 dark:text-sky-400">
                <Icon name="sparkles" size="md" :stroke-width="2" />
              </span>
              <span class="min-w-0 flex-1">
                <span class="block text-sm font-medium text-gray-900 dark:text-white">
                  {{ t('admin.dashboard.batchImage') }}
                </span>
                <span class="block text-xs text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.batchImageDesc') }}
                </span>
              </span>
              <Icon name="chevronRight" size="sm" class="text-gray-400 group-hover:text-sky-500" />
            </button>
            <button
              type="button"
              class="group flex items-center gap-3 rounded-lg bg-gray-50 p-3 text-left transition-colors hover:bg-emerald-50 dark:bg-dark-800/50 dark:hover:bg-emerald-900/20"
              @click="router.push('/admin/groups')"
            >
              <span class="flex h-10 w-10 flex-shrink-0 items-center justify-center rounded-lg bg-emerald-100 text-emerald-600 dark:bg-emerald-900/30 dark:text-emerald-400">
                <Icon name="grid" size="md" :stroke-width="2" />
              </span>
              <span class="min-w-0 flex-1">
                <span class="block text-sm font-medium text-gray-900 dark:text-white">
                  {{ t('admin.dashboard.groupPricing') }}
                </span>
                <span class="block text-xs text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.groupPricingDesc') }}
                </span>
              </span>
              <Icon name="chevronRight" size="sm" class="text-gray-400 group-hover:text-emerald-500" />
            </button>
            <button
              type="button"
              class="group flex items-center gap-3 rounded-lg bg-gray-50 p-3 text-left transition-colors hover:bg-orange-50 dark:bg-dark-800/50 dark:hover:bg-orange-900/20"
              @click="showExtraCostsDialog = true"
            >
              <span class="flex h-10 w-10 flex-shrink-0 items-center justify-center rounded-lg bg-orange-100 text-orange-600 dark:bg-orange-900/30 dark:text-orange-400">
                <Icon name="calculator" size="md" :stroke-width="2" />
              </span>
              <span class="min-w-0 flex-1">
                <span class="block text-sm font-medium text-gray-900 dark:text-white">
                  {{ t('admin.dashboard.extraCosts') }}
                </span>
                <span class="block text-xs text-gray-500 dark:text-gray-400">
                  {{ t('admin.dashboard.extraCostsDesc') }}
                </span>
              </span>
              <Icon name="chevronRight" size="sm" class="text-gray-400 group-hover:text-orange-500" />
            </button>
          </div>
        </div>

        <!-- Charts Section -->
        <div class="space-y-6">
          <!-- Date Range Filter -->
          <div class="card p-4">
            <div class="flex flex-wrap items-center gap-4">
              <div class="flex items-center gap-2">
                <span class="text-sm font-medium text-gray-700 dark:text-gray-300"
                  >{{ t('admin.dashboard.timeRange') }}:</span
                >
                <DateRangePicker
                  v-model:start-date="startDate"
                  v-model:end-date="endDate"
                  @change="onDateRangeChange"
                />
              </div>
              <div class="flex items-center gap-1">
                <button @click="refreshDashboard" :disabled="refreshing" class="btn btn-secondary">
                  {{ t('common.refresh') }}
                </button>
                <HelpTooltip
                  v-if="snapshotTimes.length"
                  trigger="adaptive"
                  width-class="w-80"
                  trigger-class="!ml-0"
                >
                  <template #trigger>
                    <button
                      type="button"
                      :aria-label="t('common.snapshotDetails')"
                      class="grid h-9 w-9 place-items-center rounded-lg text-gray-500 transition-colors hover:bg-gray-100 hover:text-primary-600 focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary-500 dark:text-gray-400 dark:hover:bg-dark-700 dark:hover:text-primary-400"
                    >
                      <Icon name="infoCircle" size="sm" aria-hidden="true" />
                    </button>
                  </template>
                  <div class="pr-5">
                    <p class="font-semibold">{{ t('common.snapshotDetails') }}</p>
                    <dl class="mt-2 space-y-1.5 border-t border-white/10 pt-2">
                      <div v-for="{ label, timestamp } in snapshotTimes" :key="label" class="flex flex-wrap items-baseline justify-between gap-x-3">
                        <dt class="text-gray-300">{{ t(label) }}</dt>
                        <dd class="shrink-0 tabular-nums">
                          <time :datetime="timestamp">{{ formatDateTime(timestamp) }}</time>
                        </dd>
                      </div>
                    </dl>
                  </div>
                </HelpTooltip>
              </div>
              <div class="ml-auto flex items-center gap-2">
                <span class="text-sm font-medium text-gray-700 dark:text-gray-300"
                  >{{ t('admin.dashboard.granularity') }}:</span
                >
                <div class="w-28">
                  <Select
                    v-model="granularity"
                    :options="granularityOptions"
                    @change="loadBucketedCharts()"
                  />
                </div>
              </div>
            </div>
          </div>

          <!-- Charts Grid -->
          <div class="grid grid-cols-1 gap-6 lg:grid-cols-2">
            <div>
              <ModelDistributionChart
                :model-stats="modelStats"
                :enable-ranking-view="true"
                :ranking-items="rankingItems"
                :ranking-total-actual-cost="rankingTotalActualCost"
                :ranking-total-requests="rankingTotalRequests"
                :ranking-total-tokens="rankingTotalTokens"
                :loading="modelsRequest.loading.value && !modelStats.length"
                :ranking-loading="rankingRequest.loading.value && !rankingItems.length"
                :ranking-error="rankingError && !rankingItems.length"
                :start-date="startDate"
                :end-date="endDate"
                @ranking-click="goToUserUsage"
                @update:view="setDistributionView"
              />
            </div>
            <div>
              <TokenUsageTrend :trend-data="trendData" :loading="trendRequest.loading.value && !trendData.length" />
            </div>
          </div>
          <div v-if="upstreamCosts || costRequest.loading.value" class="card p-4">
            <UpstreamCostBreakdown v-if="upstreamCosts" :costs="upstreamCosts" />
            <LoadingSpinner v-else size="md" />
          </div>

          <!-- User Usage Trend (Full Width) -->
          <div class="card p-4">
            <div class="mb-4 flex items-center justify-between gap-3">
              <h3 class="text-sm font-semibold text-gray-900 dark:text-white">{{ t('admin.dashboard.recentUsage') }} (Top 12)</h3>
              <div class="flex gap-1" role="group" :aria-label="t('admin.dashboard.recentUsage')">
                <button v-for="metric in (['tokens', 'actual_cost'] as const)" :key="metric" type="button"
                  class="rounded px-2 py-1 text-xs" :class="userTrendMetric === metric ? 'bg-blue-600 text-white' : 'text-gray-600 dark:text-gray-300'"
                  :aria-pressed="userTrendMetric === metric" @click="setUserTrendMetric(metric)">
                  {{ t(metric === 'tokens' ? 'admin.dashboard.tokens' : 'admin.dashboard.actualSpending') }}
                </button>
              </div>
            </div>
            <div class="h-64">
              <div v-if="userTrendRequest.loading.value && !userTrendChartData" class="flex h-full items-center justify-center">
                <LoadingSpinner size="md" />
              </div>
              <div
                v-else-if="userTrendError && !userTrendChartData"
                class="flex h-full items-center justify-center text-sm text-red-500 dark:text-red-400"
              >
                {{ t('admin.dashboard.userTrendLoadFailed') }}
              </div>
              <Line v-else-if="userTrendChartData" :data="userTrendChartData" :options="lineOptions" />
              <div
                v-else
                class="flex h-full items-center justify-center text-sm text-gray-500 dark:text-gray-400"
              >
                {{ t('admin.dashboard.noDataAvailable') }}
              </div>
            </div>
            <p v-if="userTrendError && userTrendChartData" class="text-xs text-red-500 dark:text-red-400">
              {{ t('admin.dashboard.userTrendLoadFailed') }}
            </p>
          </div>
        </div>
      </template>
      <button v-else class="btn btn-secondary" @click="refreshDashboard">
        {{ t('common.refresh') }}
      </button>
    </div>
    <ExtraCostsDialog
      :show="showExtraCostsDialog"
      @close="showExtraCostsDialog = false"
      @changed="refreshDashboard"
    />
  </AppLayout>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { useAppStore } from '@/stores/app'

const { t } = useI18n()
import { adminAPI } from '@/api/admin'
import type { ReportRequestOptions, ReportSnapshotMode } from '@/api/admin/dashboard'
import { formatDateTime } from '@/utils/format'
import type {
  DashboardStats,
  TrendDataPoint,
  ModelStat,
  UserUsageTrendPoint,
  UserSpendingRankingItem
} from '@/types'
import type { UpstreamCostBreakdown as UpstreamCostTotals } from '@/api/admin/upstreamConfigs'
import UpstreamCostBreakdown from './upstream/UpstreamCostBreakdown.vue'
import AppLayout from '@/components/layout/AppLayout.vue'
import LoadingSpinner from '@/components/common/LoadingSpinner.vue'
import HelpTooltip from '@/components/common/HelpTooltip.vue'
import Icon from '@/components/icons/Icon.vue'
import DateRangePicker from '@/components/common/DateRangePicker.vue'
import Select from '@/components/common/Select.vue'
import ModelDistributionChart from '@/components/charts/ModelDistributionChart.vue'
import TokenUsageTrend from '@/components/charts/TokenUsageTrend.vue'
import ExtraCostsDialog from '@/components/admin/usage/ExtraCostsDialog.vue'
import AccountCostAmount from '@/components/admin/usage/AccountCostAmount.vue'
import { useBatchImageAccess } from '@/composables/useBatchImageAccess'

import {
  Chart as ChartJS,
  CategoryScale,
  LinearScale,
  PointElement,
  LineElement,
  Tooltip,
  Legend,
  Filler
} from 'chart.js'
import { Line } from 'vue-chartjs'

// Register Chart.js components
ChartJS.register(
  CategoryScale,
  LinearScale,
  PointElement,
  LineElement,
  Tooltip,
  Legend,
  Filler
)

const appStore = useAppStore()
const router = useRouter()
const { canUseBatchImage, refreshBatchImageAccess } = useBatchImageAccess()
const stats = ref<DashboardStats | null>(null)
const statsGeneratedAt = ref<string>()
const costGeneratedAt = ref<string>()
const trendGeneratedAt = ref<string>()
const modelsGeneratedAt = ref<string>()
const rankingGeneratedAt = ref<string>()
const userTrendGeneratedAt = ref<string>()
const refreshing = ref(false)
const userTrendError = ref(false)
const rankingError = ref(false)
const distributionView = ref<'model_distribution' | 'spending_ranking'>('model_distribution')
const snapshotTimes = computed(() => [
  { label: 'admin.dashboard.title', timestamp: statsGeneratedAt.value },
  distributionView.value === 'spending_ranking'
    ? { label: 'admin.dashboard.spendingRankingTitle', timestamp: rankingGeneratedAt.value }
    : { label: 'admin.dashboard.modelDistribution', timestamp: modelsGeneratedAt.value },
  { label: 'admin.dashboard.tokenUsageTrend', timestamp: trendGeneratedAt.value },
  { label: 'admin.upstreamCostAccounting.summary', timestamp: costGeneratedAt.value },
  { label: 'admin.dashboard.recentUsage', timestamp: userTrendGeneratedAt.value }
].filter(({ timestamp }) => timestamp))
const showExtraCostsDialog = ref(false)

// Chart data
const trendData = ref<TrendDataPoint[]>([])
const upstreamCosts = ref<UpstreamCostTotals | null>(null)
const modelStats = ref<ModelStat[]>([])
const userTrend = ref<UserUsageTrendPoint[]>([])
const userTrendMetric = ref<'tokens' | 'actual_cost'>('tokens')
const rankingItems = ref<UserSpendingRankingItem[]>([])
const rankingTotalActualCost = ref(0)
const rankingTotalRequests = ref(0)
const rankingTotalTokens = ref(0)
const rankingLimit = 12

const usageAccountCost = (scope: 'today' | 'total'): number => {
  if (!stats.value) return 0
  const statsWithExtra = stats.value as DashboardStats & {
    today_usage_account_cost?: number
    total_usage_account_cost?: number
  }
  const value = scope === 'today' ? statsWithExtra.today_usage_account_cost : statsWithExtra.total_usage_account_cost
  return Number.isFinite(value) ? Number(value) : Number(stats.value[scope === 'today' ? 'today_account_cost' : 'total_account_cost'] || 0)
}

const extraCost = (scope: 'today' | 'total'): number => {
  if (!stats.value) return 0
  const statsWithExtra = stats.value as DashboardStats & {
    today_extra_cost?: number
    total_extra_cost?: number
  }
  const value = scope === 'today' ? statsWithExtra.today_extra_cost : statsWithExtra.total_extra_cost
  return Number.isFinite(value) ? Number(value) : 0
}

const combinedAccountCost = (scope: 'today' | 'total'): number => {
  if (!stats.value) return 0
  const statsWithExtra = stats.value as DashboardStats & {
    today_total_account_cost?: number
    total_total_account_cost?: number
    today_combined_account_cost?: number
    total_combined_account_cost?: number
  }
  const explicit = scope === 'today'
    ? (statsWithExtra.today_total_account_cost ?? statsWithExtra.today_combined_account_cost)
    : (statsWithExtra.total_total_account_cost ?? statsWithExtra.total_combined_account_cost)
  return Number.isFinite(explicit) ? Number(explicit) : usageAccountCost(scope) + extraCost(scope)
}

// Helper function to format date in local timezone
const formatLocalDate = (date: Date): string => {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
}

const getLast24HoursRangeDates = (): { start: string; end: string } => {
  const end = new Date()
  const start = new Date(end.getTime() - 24 * 60 * 60 * 1000)
  return {
    start: formatLocalDate(start),
    end: formatLocalDate(end)
  }
}

// Date range
const granularity = ref<'day' | 'hour'>('hour')
const defaultRange = getLast24HoursRangeDates()
const startDate = ref(defaultRange.start)
const endDate = ref(defaultRange.end)
let selectedPreset: string | null = 'last24Hours'

// Granularity options for Select component
const granularityOptions = computed(() => [
  { value: 'day', label: t('admin.dashboard.day') },
  { value: 'hour', label: t('admin.dashboard.hour') }
])

// Dark mode detection
const isDarkMode = computed(() => {
  return document.documentElement.classList.contains('dark')
})

// Chart colors
const chartColors = computed(() => ({
  text: isDarkMode.value ? '#e5e7eb' : '#374151',
  grid: isDarkMode.value ? '#374151' : '#e5e7eb'
}))

// Line chart options (for user trend chart)
const lineOptions = computed(() => ({
  responsive: true,
  maintainAspectRatio: false,
  interaction: {
    intersect: false,
    mode: 'index' as const
  },
  plugins: {
    legend: {
      position: 'top' as const,
      labels: {
        color: chartColors.value.text,
        usePointStyle: true,
        pointStyle: 'circle',
        padding: 15,
        font: {
          size: 11
        }
      }
    },
    tooltip: {
      itemSort: (a: any, b: any) => {
        const aValue = typeof a?.raw === 'number' ? a.raw : Number(a?.parsed?.y ?? 0)
        const bValue = typeof b?.raw === 'number' ? b.raw : Number(b?.parsed?.y ?? 0)
        return bValue - aValue
      },
      callbacks: {
        label: (context: any) => {
          return `${context.dataset.label}: ${formatUserTrendValue(Number(context.raw))}`
        }
      }
    }
  },
  scales: {
    x: {
      grid: {
        color: chartColors.value.grid
      },
      ticks: {
        color: chartColors.value.text,
        font: {
          size: 10
        }
      }
    },
    y: {
      grid: {
        color: chartColors.value.grid
      },
      ticks: {
        color: chartColors.value.text,
        font: {
          size: 10
        },
        callback: (value: string | number) => formatUserTrendValue(Number(value))
      }
    }
  }
}))

// User trend chart data
const userTrendChartData = computed(() => {
  if (!userTrend.value?.length) return null

  const getDisplayName = (point: UserUsageTrendPoint): string => {
    const username = point.username?.trim()
    if (username) {
      return username
    }

    const email = point.email?.trim()
    if (email) {
      return email
    }

    return t('admin.redeem.userPrefix', { id: point.user_id })
  }

  // Group by user_id to avoid merging different users with the same display name
  const userGroups = new Map<number, { name: string; data: Map<string, number> }>()
  const allDates = new Set<string>()

  userTrend.value.forEach((point) => {
    allDates.add(point.date)
    const key = point.user_id
    if (!userGroups.has(key)) {
      userGroups.set(key, { name: getDisplayName(point), data: new Map() })
    }
    userGroups.get(key)!.data.set(point.date, userTrendMetric.value === 'tokens' ? point.tokens : point.actual_cost)
  })

  const sortedDates = Array.from(allDates).sort()
  const colors = [
    '#3b82f6',
    '#10b981',
    '#f59e0b',
    '#ef4444',
    '#8b5cf6',
    '#ec4899',
    '#14b8a6',
    '#f97316',
    '#6366f1',
    '#84cc16',
    '#06b6d4',
    '#a855f7'
  ]

  const datasets = Array.from(userGroups.values()).map((group, idx) => ({
    label: group.name,
    data: sortedDates.map((date) => group.data.get(date) || 0),
    borderColor: colors[idx % colors.length],
    backgroundColor: `${colors[idx % colors.length]}20`,
    fill: false,
    tension: 0.3
  }))

  return {
    labels: sortedDates,
    datasets
  }
})

// Format helpers
const formatUserTrendValue = (value: number): string =>
  userTrendMetric.value === 'tokens' ? formatTokens(value) : `$${formatCost(value)}`

const formatTokens = (value: number | undefined): string => {
  if (value === undefined || value === null) return '0'
  if (value >= 1_000_000_000) {
    return `${(value / 1_000_000_000).toFixed(2)}B`
  } else if (value >= 1_000_000) {
    return `${(value / 1_000_000).toFixed(2)}M`
  } else if (value >= 1_000) {
    return `${(value / 1_000).toFixed(2)}K`
  }
  return value.toLocaleString()
}

const toFiniteNumber = (value: unknown): number => {
  const numberValue = Number(value)
  return Number.isFinite(numberValue) ? numberValue : 0
}

const formatNumber = (value: number | null | undefined): string => {
  return toFiniteNumber(value).toLocaleString()
}

const formatCost = (value: number | null | undefined): string => {
  const safeValue = toFiniteNumber(value)
  if (safeValue >= 1000) {
    return (safeValue / 1000).toFixed(2) + 'K'
  } else if (safeValue >= 1) {
    return safeValue.toFixed(2)
  } else if (safeValue >= 0.01) {
    return safeValue.toFixed(3)
  }
  return safeValue.toFixed(4)
}

const formatDuration = (ms: number): string => {
  if (ms >= 1000) {
    return `${(ms / 1000).toFixed(2)}s`
  }
  return `${Math.round(ms)}ms`
}

const goToUserUsage = (item: UserSpendingRankingItem) => {
  void router.push({
    path: '/admin/usage',
    query: {
      user_id: String(item.user_id),
      start_date: startDate.value,
      end_date: endDate.value
    }
  })
}

// Date range change handler
const onDateRangeChange = (range: {
  startDate: string
  endDate: string
  preset: string | null
}) => {
  selectedPreset = range.preset
  // Auto-select granularity based on date range
  const start = new Date(range.startDate)
  const end = new Date(range.endDate)
  const daysDiff = Math.ceil((end.getTime() - start.getTime()) / (1000 * 60 * 60 * 24))

  // If range is 1 day, use hourly granularity
  if (daysDiff <= 1) {
    granularity.value = 'hour'
  } else {
    granularity.value = 'day'
  }

  reloadSelectedDates()
}

function createReportRequest() {
  const loading = ref(false)
  let current: AbortController | undefined
  const cancel = () => {
    current?.abort()
    current = undefined
    loading.value = false
  }
  const run = async <T>(
    mode: ReportSnapshotMode,
    load: (options: ReportRequestOptions) => Promise<T>,
    apply: (result: T) => void,
    fail: () => void = () => { appStore.showError(t('admin.dashboard.failedToLoad')) }
  ) => {
    cancel()
    const controller = new AbortController()
    current = controller
    loading.value = true
    try {
      const result = await load({ signal: controller.signal, snapshotMode: mode })
      if (!controller.signal.aborted) apply(result)
    } catch {
      if (!controller.signal.aborted) fail()
    } finally {
      if (current === controller) {
        current = undefined
        loading.value = false
      }
    }
  }
  return { loading, run, cancel }
}

const basicRequest = createReportRequest()
const trendRequest = createReportRequest()
const costRequest = createReportRequest()
const modelsRequest = createReportRequest()
const rankingRequest = createReportRequest()
const userTrendRequest = createReportRequest()
const loading = basicRequest.loading

const selectedDates = () => ({ start_date: startDate.value, end_date: endDate.value })
const snapshotSections = {
  include_stats: false,
  include_trend: false,
  include_model_stats: false,
  include_upstream_costs: false,
  include_upstream_cost_trend: false
}

const loadBasicStats = (mode: ReportSnapshotMode) => basicRequest.run(
  mode,
  options => adminAPI.dashboard.getStats(options),
  response => {
    stats.value = response
    statsGeneratedAt.value = response.snapshot_generated_at || response.stats_updated_at
  }
)

const loadTrend = (mode: ReportSnapshotMode) => trendRequest.run(
  mode,
  options => adminAPI.dashboard.getSnapshotV2({
    ...selectedDates(),
    ...snapshotSections,
    granularity: granularity.value,
    include_trend: true
  }, options),
  response => {
    trendData.value = response.trend || []
    trendGeneratedAt.value = response.snapshot_generated_at || response.generated_at
  }
)

const loadCost = (mode: ReportSnapshotMode) => costRequest.run(
  mode,
  options => adminAPI.dashboard.getSnapshotV2({
    ...selectedDates(),
    ...snapshotSections,
    include_upstream_costs: true
  }, options),
  response => {
    upstreamCosts.value = response.upstream_costs ?? null
    costGeneratedAt.value = response.snapshot_generated_at || response.generated_at
  }
)

const loadModels = (mode: ReportSnapshotMode) => modelsRequest.run(
  mode,
  options => adminAPI.dashboard.getModelStats(selectedDates(), options),
  response => {
    modelStats.value = response.models || []
    modelsGeneratedAt.value = response.snapshot_generated_at
  }
)

const setUserTrendMetric = (metric: 'tokens' | 'actual_cost') => {
  if (userTrendMetric.value === metric) return
  userTrendMetric.value = metric
  userTrend.value = []
  userTrendGeneratedAt.value = undefined
  void loadUsersTrend('prefer')
}

const loadUsersTrend = (mode: ReportSnapshotMode) => {
  userTrendError.value = false
  return userTrendRequest.run(
    mode,
    options => adminAPI.dashboard.getUserUsageTrend({
      ...selectedDates(),
      granularity: granularity.value,
      limit: 12,
      metric: userTrendMetric.value
    }, options),
    response => {
      userTrend.value = response.trend || []
      userTrendGeneratedAt.value = response.snapshot_generated_at
    },
    () => { userTrendError.value = true }
  )
}

const loadUserSpendingRanking = (mode: ReportSnapshotMode) => {
  rankingError.value = false
  return rankingRequest.run(
    mode,
    options => adminAPI.dashboard.getUserSpendingRanking({
      ...selectedDates(),
      limit: rankingLimit
    }, options),
    response => {
      rankingItems.value = response.ranking || []
      rankingTotalActualCost.value = response.total_actual_cost || 0
      rankingTotalRequests.value = response.total_requests || 0
      rankingTotalTokens.value = response.total_tokens || 0
      rankingGeneratedAt.value = response.snapshot_generated_at
    },
    () => {
      rankingError.value = true
      if (rankingItems.value.length) appStore.showError(t('admin.dashboard.failedToLoad'))
    }
  )
}

const clearRanking = () => {
  rankingRequest.cancel()
  rankingItems.value = []
  rankingTotalActualCost.value = 0
  rankingTotalRequests.value = 0
  rankingTotalTokens.value = 0
  rankingGeneratedAt.value = undefined
}

const setDistributionView = (view: typeof distributionView.value) => {
  distributionView.value = view
  if (view === 'spending_ranking') {
    void loadUserSpendingRanking('prefer')
  } else {
    rankingRequest.cancel()
  }
}

const loadBucketedCharts = (mode: ReportSnapshotMode = 'prefer') => {
  if (mode === 'prefer') {
    trendData.value = []
    trendGeneratedAt.value = undefined
    userTrend.value = []
    userTrendGeneratedAt.value = undefined
  }
  return Promise.all([loadTrend(mode), loadUsersTrend(mode)])
}

const loadDateRange = (mode: ReportSnapshotMode = 'prefer') => (
  Promise.all([
    loadBucketedCharts(mode),
    loadCost(mode),
    loadModels(mode),
    distributionView.value === 'spending_ranking' ? loadUserSpendingRanking(mode) : undefined
  ])
)

const reloadSelectedDates = () => {
  upstreamCosts.value = null
  costGeneratedAt.value = undefined
  modelStats.value = []
  modelsGeneratedAt.value = undefined
  clearRanking()
  void loadDateRange()
}

let disposed = false
let currentDay = defaultRange.end
let midnightTimer: number | undefined

const syncDashboardDay = () => {
  if (midnightTimer !== undefined) window.clearTimeout(midnightTimer)
  const now = new Date()
  const nextDay = new Date(now)
  nextDay.setHours(24, 0, 0, 0)
  midnightTimer = window.setTimeout(syncDashboardDay, nextDay.getTime() - now.getTime())

  const today = formatLocalDate(now)
  if (document.hidden || currentDay === today) return
  currentDay = today
  const relativeWindow = selectedPreset === 'today' || selectedPreset === 'last24Hours'
  if (relativeWindow) {
    startDate.value = selectedPreset === 'today' ? today : getLast24HoursRangeDates().start
    endDate.value = today
  }
  const hadCards = stats.value !== null
  void loadBasicStats('prefer').then(() => {
    if (!disposed && !hadCards && stats.value) reloadSelectedDates()
  })
  if (hadCards && relativeWindow) reloadSelectedDates()
}

const refreshDashboard = async () => {
  if (refreshing.value) return
  refreshing.value = true
  try {
    if (stats.value) {
      await Promise.all([loadBasicStats('refresh'), loadDateRange('refresh')])
    } else {
      await loadBasicStats('refresh')
      if (!disposed && stats.value) await loadDateRange('refresh')
    }
  } finally {
    refreshing.value = false
  }
}

onMounted(async () => {
  document.addEventListener('visibilitychange', syncDashboardDay)
  syncDashboardDay()
  void refreshBatchImageAccess()
  await loadBasicStats('prefer')
  if (!disposed && stats.value) void loadDateRange()
})

onUnmounted(() => {
  disposed = true
  document.removeEventListener('visibilitychange', syncDashboardDay)
  if (midnightTimer !== undefined) window.clearTimeout(midnightTimer)
  for (const request of [basicRequest, trendRequest, costRequest, modelsRequest, rankingRequest, userTrendRequest]) {
    request.cancel()
  }
})
</script>

<style scoped>
</style>
