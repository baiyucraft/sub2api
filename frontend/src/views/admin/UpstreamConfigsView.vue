<template>
  <AppLayout>
    <TablePageLayout>
      <template #filters>
        <div class="flex flex-col justify-between gap-4 lg:flex-row lg:items-center">
          <div class="flex flex-1 flex-wrap items-center gap-3">
            <div class="relative w-full sm:w-72">
              <Icon
                name="search"
                size="md"
                class="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400 dark:text-dark-500"
              />
              <input
                v-model="search"
                class="input pl-10"
                type="text"
                :placeholder="t('admin.upstreamConfigs.searchPlaceholder')"
                @input="debouncedReload"
                @keyup.enter="reloadFromFirstPage"
              />
            </div>

            <div class="w-full sm:w-44">
              <Select
                v-model="provider"
                :options="providerFilterOptions"
                @change="reloadFromFirstPage"
              />
            </div>
          </div>

          <div class="flex w-full flex-shrink-0 flex-wrap items-center justify-end gap-2 lg:w-auto">
            <button
              type="button"
              class="btn btn-secondary"
              data-test="open-sync-runs"
              @click="openSyncRuns"
            >
              <Icon name="clock" size="sm" class="mr-2" />
              {{ t('admin.upstreamConfigs.actions.syncRuns') }}
            </button>
            <button
              type="button"
              class="btn btn-secondary"
              data-test="open-upstream-events"
              @click="openEvents"
            >
              <Icon name="bell" size="sm" class="mr-2" />
              {{ t('admin.upstreamConfigs.actions.events') }}
            </button>
            <button
              type="button"
              class="btn btn-secondary"
              data-test="open-cost-trend"
              @click="openTrend()"
            >
              <Icon name="trendingUp" size="sm" class="mr-2" />
              {{ t('admin.upstreamConfigs.actions.costTrend') }}
            </button>
            <button
              type="button"
              class="btn btn-secondary"
              data-test="open-rate-trend"
              @click="openRateTrend()"
            >
              <Icon name="trendingUp" size="sm" class="mr-2" />
              {{ t('admin.upstreamConfigs.actions.rateTrend') }}
            </button>
            <button
              type="button"
              class="btn btn-secondary px-3"
              data-test="open-upstream-settings"
              :title="t('admin.upstreamConfigs.actions.settings')"
              :aria-label="t('admin.upstreamConfigs.actions.settings')"
              @click="openSettings"
            >
              <Icon name="cog" size="md" />
            </button>
            <button
              type="button"
              class="btn btn-secondary"
              :disabled="syncingAll"
              :title="t('admin.upstreamConfigs.actions.syncAll')"
              @click="handleSyncAll"
            >
              <Icon name="sync" size="md" :class="syncingAll ? 'mr-2 animate-spin' : 'mr-2'" />
              {{ t('admin.upstreamConfigs.actions.syncAll') }}
            </button>
            <button
              type="button"
              class="btn btn-secondary px-3"
              :disabled="loading"
              :title="t('common.refresh')"
              @click="loadConfigs"
            >
              <Icon name="refresh" size="md" :class="loading ? 'animate-spin' : ''" />
            </button>
            <div ref="columnDropdownRef" class="relative">
              <button
                type="button"
                class="btn btn-secondary"
                :title="t('admin.upstreamConfigs.columnSettings')"
                @click="showColumnDropdown = !showColumnDropdown"
              >
                <Icon name="grid" size="md" class="mr-2" />
                <span class="hidden md:inline">{{ t('admin.upstreamConfigs.columnSettings') }}</span>
              </button>
              <div
                v-if="showColumnDropdown"
                class="absolute right-0 top-full z-50 mt-1 max-h-80 w-48 overflow-y-auto rounded-lg border border-gray-200 bg-white py-1 shadow-lg dark:border-dark-600 dark:bg-dark-800"
              >
                <button
                  v-for="column in toggleableColumns"
                  :key="column.key"
                  type="button"
                  class="flex w-full items-center justify-between px-4 py-2 text-left text-sm text-gray-700 hover:bg-gray-100 dark:text-gray-300 dark:hover:bg-dark-700"
                  @click="toggleColumn(column.key)"
                >
                  <span>{{ column.label }}</span>
                  <Icon
                    v-if="isColumnVisible(column.key)"
                    name="check"
                    size="sm"
                    class="text-primary-500"
                    :stroke-width="2"
                  />
                </button>
              </div>
            </div>
            <button type="button" class="btn btn-primary" @click="openCreate">
              {{ t('admin.upstreamConfigs.actions.create') }}
            </button>
          </div>
        </div>
      </template>

      <template #table>
        <DataTable
          :columns="columns"
          :data="configs"
          :loading="loading"
          row-key="id"
          :estimate-row-height="72"
          server-side-sort
          :default-sort-key="sortColumn"
          :default-sort-order="sortOrder"
          :sort-storage-key="SORT_STORAGE_KEY"
          @sort="handleSort"
        >
          <template #header-upstream_concurrency>
            <span :title="t('admin.upstreamConfigs.concurrency.headerTitle')">
              {{ t('admin.upstreamConfigs.columns.upstreamConcurrency') }}
            </span>
          </template>

          <template #cell-id="{ row }">
            <span class="font-mono text-xs text-gray-500 dark:text-dark-400">{{ row.id }}</span>
          </template>

          <template #cell-name="{ row }">
            <div class="min-w-0">
              <button
                v-if="canOpenUpstreamDashboard(row)"
                type="button"
                class="block max-w-full truncate text-left font-medium text-sky-700 underline-offset-2 transition-colors hover:text-sky-900 hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-500 focus-visible:ring-offset-2 dark:text-sky-300 dark:hover:text-sky-200 dark:focus-visible:ring-offset-dark-900"
                :title="t('admin.upstreamConfigs.actions.openDashboard')"
                :aria-label="`${row.name} · ${t('admin.upstreamConfigs.actions.openDashboard')}`"
                data-test="upstream-dashboard-link"
                @click="openUpstreamDashboard(row)"
              >
                {{ row.name }}
              </button>
              <div v-else class="font-medium text-gray-900 dark:text-gray-100">{{ row.name }}</div>
            </div>
          </template>

          <template #cell-provider="{ row }">
            <span
              :class="[
                'inline-flex items-center rounded-full px-2.5 py-1 text-xs font-medium',
                providerBadgeClass(row.provider)
              ]"
            >
              {{ providerLabel(row.provider) }}
            </span>
          </template>

          <template #cell-urls="{ row }">
            <div class="max-w-[340px] space-y-1 font-mono text-xs text-gray-700 dark:text-gray-300">
              <div class="flex min-w-0 items-center gap-2" :title="row.site_url">
                <span class="w-7 flex-none font-sans text-gray-400 dark:text-dark-500">{{ t('admin.upstreamConfigs.address.site') }}</span>
                <span class="truncate">{{ row.site_url }}</span>
              </div>
              <div v-if="row.api_url" class="flex min-w-0 items-center gap-2" :title="row.api_url">
                <span class="w-7 flex-none font-sans text-gray-400 dark:text-dark-500">{{ t('admin.upstreamConfigs.address.api') }}</span>
                <span class="truncate">{{ row.api_url }}</span>
              </div>
            </div>
          </template>

          <template #cell-balance="{ row }">
            <div class="min-w-[120px]" :title="balanceTitle(row)">
              <div
                :class="[
                  'text-sm font-semibold tabular-nums',
                  isLowBalance(row)
                    ? 'text-red-600 dark:text-red-400'
                    : 'text-gray-900 dark:text-gray-100'
                ]"
              >
                {{ formatUpstreamBalance(row) }}
              </div>
              <div v-if="upstreamTotalAmountCNY(row) !== null" class="mt-0.5 text-xs text-gray-500 dark:text-dark-400">
                {{ t(row.provider === 'newapi' ? 'admin.upstreamConfigs.balance.totalQuota' : 'admin.upstreamConfigs.balance.totalRecharged', { amount: formatAccountingUSD(upstreamTotalAmountCNY(row)) }) }}
              </div>
              <button
                v-if="isLowBalance(row)"
                type="button"
                class="mt-0.5 inline-flex items-center gap-1 text-xs font-medium text-red-600 underline-offset-2 hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-red-500 focus-visible:ring-offset-1 dark:text-red-400"
                :title="t('admin.upstreamConfigs.balance.lowBalanceHint')"
                @click.stop="openUpstreamDashboard(row)"
              >
                <Icon name="exclamationTriangle" size="xs" />
                {{ t('admin.upstreamConfigs.balance.lowBalance') }}
              </button>
              <div v-else-if="isBalanceUnavailable(row)" class="mt-0.5 text-xs font-medium text-amber-600 dark:text-amber-400">
                {{ t('admin.upstreamConfigs.balance.unavailable') }}
              </div>
              <div
                v-if="upstreamBalanceError(row)"
                class="mt-0.5 max-w-[160px] truncate text-xs text-amber-600 dark:text-amber-400"
                :title="upstreamBalanceError(row) || ''"
              >
                {{ upstreamBalanceError(row) }}
              </div>
            </div>
          </template>

          <template #cell-upstream_concurrency="{ row }">
            <div
              class="min-w-[112px]"
              data-test="upstream-concurrency"
              :title="upstreamConcurrencyTitle(row)"
            >
              <div
                :class="[
                  'text-sm tabular-nums',
                  upstreamConcurrencyTextClass(row)
                ]"
              >
                {{ upstreamConcurrencyLabel(row) }}
              </div>
              <AdaptiveSchedulingStatus v-if="row.adaptive_scheduling" :snapshot="row.adaptive_scheduling" shared />
            </div>
          </template>

          <template #cell-rates="{ row }">
            <div class="min-w-[145px] text-xs tabular-nums">
              <div class="text-gray-700 dark:text-gray-300">
                {{ t('admin.upstreamConfigs.rates.rateMultiplier', { value: rateRangeLabel(rateMultiplierRange(row)) }) }}
              </div>
              <div v-if="supportsImagePricingProvider(row.provider)" class="mt-1 text-gray-500 dark:text-dark-400">
                {{ t('admin.upstreamConfigs.rates.imageKeys', { supported: imagePricingSummary(row).supported, total: imagePricingSummary(row).total }) }}
              </div>
            </div>
          </template>

          <template #cell-scheduling="{ row }">
            <div class="flex min-w-[44px] items-center" @click.stop>
              <Toggle
                :model-value="row.scheduling_enabled !== false"
                :disabled="schedulingUpdatingIds.has(row.id)"
                :aria-label="t('admin.upstreamConfigs.scheduling.toggleLabel', { name: row.name })"
                :title="row.scheduling_enabled !== false
                  ? t('admin.upstreamConfigs.scheduling.enabledHint')
                  : t('admin.upstreamConfigs.scheduling.disabledHint')"
                data-test="upstream-scheduling-toggle"
                @update:model-value="handleSchedulingChange(row, $event)"
              />
            </div>
          </template>

          <template #cell-auth_mode="{ row }">
            <span class="inline-flex items-center gap-1.5 text-sm text-gray-700 dark:text-gray-300">
              <Icon :name="row.auth_mode === 'manual_jwt' ? 'key' : 'login'" size="sm" class="text-gray-400" />
              {{ authModeLabel(row.auth_mode) }}
            </span>
          </template>

          <template #cell-credentials="{ row }">
            <div class="flex flex-col gap-1 text-xs text-gray-600 dark:text-dark-300">
              <span v-for="line in credentialLines(row)" :key="line.label" class="inline-flex items-center gap-1.5">
                <Icon
                  :name="line.ok ? 'checkCircle' : 'exclamationCircle'"
                  size="xs"
                  :class="line.ok ? 'text-emerald-500' : 'text-amber-500'"
                />
                {{ line.label }}
              </span>
            </div>
          </template>

          <template #cell-last_success_at="{ row }">
            <div class="min-w-[160px]">
              <div class="text-sm text-gray-700 dark:text-gray-300">{{ formatTime(row.last_success_at) }}</div>
              <div
                v-if="row.last_error"
                class="mt-1 max-w-[240px] truncate text-xs text-red-500 dark:text-red-400"
                :title="row.last_error"
              >
                {{ row.last_error }}
              </div>
            </div>
          </template>

          <template #cell-actions="{ row }">
            <div class="flex min-w-[300px] items-start gap-1" @click.stop>
              <button
                type="button"
                class="table-action-button hover:text-primary-600 dark:hover:text-primary-400"
                data-test="edit-upstream"
                :title="t('common.edit')"
                :aria-label="t('common.edit')"
                @click="openEdit(row)"
              >
                <Icon name="edit" size="sm" />
                <span>{{ t('common.edit') }}</span>
              </button>
              <button
                type="button"
                class="table-action-button hover:text-emerald-600 dark:hover:text-emerald-400"
                data-test="sync-upstream"
                :disabled="syncingAll || isActionBusy(row.id, 'sync')"
                :title="t('admin.upstreamConfigs.actions.syncKeys')"
                :aria-label="t('admin.upstreamConfigs.actions.syncKeys')"
                @click="handleSync(row)"
              >
                <Icon name="sync" size="sm" :class="isActionBusy(row.id, 'sync') ? 'animate-spin' : ''" />
                <span>{{ t('admin.upstreamConfigs.actions.syncKeys') }}</span>
              </button>
              <button
                type="button"
                class="table-action-button hover:text-blue-600 dark:hover:text-blue-400"
                data-test="row-cost-trend"
                :title="t('admin.upstreamConfigs.actions.costTrend')"
                :aria-label="t('admin.upstreamConfigs.actions.costTrend')"
                @click="openTrend(row)"
              >
                <Icon name="trendingUp" size="sm" />
                <span>{{ t('admin.upstreamConfigs.actions.costTrend') }}</span>
              </button>
              <button
                type="button"
                class="table-action-button hover:text-violet-600 dark:hover:text-violet-400"
                data-test="row-key-management"
                :title="t('admin.upstreamConfigs.actions.keyManagement')"
                :aria-label="t('admin.upstreamConfigs.actions.keyManagement')"
                @click="openKeyPlatforms(row)"
              >
                <Icon name="key" size="sm" />
                <span>{{ t('admin.upstreamConfigs.actions.keyManagement') }}</span>
              </button>
              <button
                type="button"
                class="table-action-button hover:text-gray-900 dark:hover:text-white"
                data-test="more-upstream-actions"
                :title="t('admin.upstreamConfigs.actions.more')"
                :aria-label="t('admin.upstreamConfigs.actions.more')"
                @click="openActionMenu(row, $event)"
              >
                <Icon name="more" size="sm" />
                <span>{{ t('admin.upstreamConfigs.actions.more') }}</span>
              </button>
            </div>
          </template>

          <template #empty>
            <div class="flex flex-col items-center py-10 text-center">
              <Icon name="server" size="xl" class="mb-3 text-gray-400 dark:text-dark-500" />
              <p class="text-sm font-medium text-gray-900 dark:text-gray-100">
                {{ t('admin.upstreamConfigs.emptyTitle') }}
              </p>
              <p class="mt-1 text-sm text-gray-500 dark:text-dark-400">
                {{ t('admin.upstreamConfigs.emptyDescription') }}
              </p>
              <button type="button" class="btn btn-primary mt-4" @click="openCreate">
                {{ t('admin.upstreamConfigs.actions.create') }}
              </button>
            </div>
          </template>
        </DataTable>
      </template>

      <template #pagination>
        <Pagination
          v-if="pagination.total > 0"
          :page="pagination.page"
          :total="pagination.total"
          :page-size="pagination.page_size"
          @update:page="handlePageChange"
          @update:pageSize="handlePageSizeChange"
        />
      </template>
    </TablePageLayout>

    <BaseDialog
      :show="dialogOpen"
      :title="editing ? t('admin.upstreamConfigs.dialog.editTitle') : t('admin.upstreamConfigs.dialog.createTitle')"
      width="wide"
      :close-on-escape="!saving"
      :show-close-button="!saving"
      @close="handleDialogClose"
    >
      <form id="upstream-config-form" class="max-h-[68vh] space-y-6 overflow-y-auto pr-1" @submit.prevent="saveConfig">
        <section class="space-y-4">
          <div class="border-b border-gray-200 pb-2 dark:border-dark-700">
            <h3 class="text-sm font-semibold text-gray-900 dark:text-gray-100">{{ t('admin.upstreamConfigs.sections.basicInfo') }}</h3>
          </div>
          <div class="grid gap-4 md:grid-cols-2">
            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.name') }}</span>
              <input v-model.trim="form.name" class="input" data-test="upstream-name-input" required />
            </label>
            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.provider') }}</span>
              <Select :model-value="form.provider" :options="providerEditOptions" data-test="upstream-provider-input" @update:model-value="changeProvider" />
              <span v-if="form.provider === 'kedaya' && editing?.provider === 'sub2api'" class="block text-xs text-gray-500 dark:text-dark-400">
                {{ t('admin.upstreamConfigs.fields.kedayaConversionHint') }}
              </span>
            </label>
            <label class="space-y-1 md:col-span-2">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.siteUrl') }}</span>
              <input v-if="form.provider === 'kedaya'" :value="KEDAYA_SITE_URL" class="input font-mono text-sm" data-test="upstream-site-url-input" readonly />
              <input v-else v-model.trim="form.site_url" class="input font-mono text-sm" data-test="upstream-site-url-input" required placeholder="https://example.com" />
            </label>
            <label class="space-y-1 md:col-span-2">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.apiUrl') }}</span>
              <input
                v-model.trim="form.api_url"
                class="input font-mono text-sm"
                data-test="upstream-api-url-input"
                placeholder="https://api.example.com/v1"
              />
              <span class="block text-xs text-gray-500 dark:text-dark-400">
                {{ t('admin.upstreamConfigs.fields.apiUrlHint') }}
              </span>
            </label>
          </div>
        </section>

        <section class="space-y-4">
          <div class="border-b border-gray-200 pb-2 dark:border-dark-700">
            <h3 class="text-sm font-semibold text-gray-900 dark:text-gray-100">
              {{ t('admin.upstreamConfigs.sections.schedulerConcurrency') }}
            </h3>
          </div>
          <div class="rounded-xl border border-sky-200 bg-sky-50/70 p-4 dark:border-sky-900/60 dark:bg-sky-950/20">
            <div class="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
              <div class="max-w-xl">
                <p class="text-sm font-semibold text-sky-950 dark:text-sky-100">
                  {{ t('admin.upstreamConfigs.concurrency.sharedTitle') }}
                </p>
                <p class="mt-1 text-xs leading-5 text-sky-800/80 dark:text-sky-200/75">
                  {{ t('admin.upstreamConfigs.concurrency.sharedHint') }}
                </p>
              </div>
              <div class="inline-flex self-start rounded-lg border border-sky-200 bg-white p-1 shadow-sm dark:border-sky-900/70 dark:bg-dark-800">
                <button
                  type="button"
                  data-test="scheduler-concurrency-auto"
                  :class="[
                    'rounded-md px-3 py-2 text-sm font-medium transition-colors',
                    form.concurrency_mode === 'auto'
                      ? 'bg-sky-600 text-white shadow-sm'
                      : 'text-gray-600 hover:bg-sky-50 dark:text-gray-300 dark:hover:bg-sky-950/40'
                  ]"
                  @click="form.concurrency_mode = 'auto'"
                >
                  {{ t('admin.upstreamConfigs.concurrency.autoMode') }}
                </button>
                <button
                  type="button"
                  data-test="scheduler-concurrency-override"
                  :class="[
                    'rounded-md px-3 py-2 text-sm font-medium transition-colors',
                    form.concurrency_mode === 'override'
                      ? 'bg-sky-600 text-white shadow-sm'
                      : 'text-gray-600 hover:bg-sky-50 dark:text-gray-300 dark:hover:bg-sky-950/40'
                  ]"
                  @click="form.concurrency_mode = 'override'"
                >
                  {{ t('admin.upstreamConfigs.concurrency.overrideMode') }}
                </button>
              </div>
            </div>

            <div class="mt-4 grid gap-3 sm:grid-cols-3">
              <div class="rounded-lg border border-white/80 bg-white/80 px-3 py-2.5 dark:border-dark-700 dark:bg-dark-800/80">
                <span class="block text-[11px] font-medium uppercase tracking-wide text-gray-400 dark:text-dark-400">
                  {{ t('admin.upstreamConfigs.concurrency.currentSource') }}
                </span>
                <strong class="mt-1 block text-sm text-gray-900 dark:text-gray-100">
                  {{ schedulerConcurrencyDraftSourceLabel() }}
                </strong>
              </div>
              <div class="rounded-lg border border-white/80 bg-white/80 px-3 py-2.5 dark:border-dark-700 dark:bg-dark-800/80">
                <span class="block text-[11px] font-medium uppercase tracking-wide text-gray-400 dark:text-dark-400">
                  {{ t('admin.upstreamManagement.adaptive.configured') }}
                </span>
                <strong class="mt-1 block text-sm tabular-nums text-gray-900 dark:text-gray-100">
                  {{ schedulerConcurrencyDraftEffectiveLabel() }}
                </strong>
              </div>
              <label v-if="form.concurrency_mode === 'override'" class="space-y-1 sm:col-span-1">
                <span class="input-label">{{ t('admin.upstreamConfigs.concurrency.overrideValue') }}</span>
                <input
                  v-model.number="form.scheduler_concurrency_override"
                  type="number"
                  min="1"
                  max="1000000"
                  step="1"
                  required
                  class="input tabular-nums"
                  data-test="scheduler-concurrency-override-input"
                />
                <span class="block text-xs text-gray-500 dark:text-dark-400">
                  {{ t('admin.upstreamConfigs.concurrency.overrideRange') }}
                </span>
              </label>
              <div v-else class="rounded-lg border border-white/80 bg-white/80 px-3 py-2.5 text-xs leading-5 text-gray-600 dark:border-dark-700 dark:bg-dark-800/80 dark:text-gray-300">
                {{ t('admin.upstreamConfigs.concurrency.autoResolutionHint') }}
              </div>
            </div>
          </div>
          <AdaptiveConcurrencyField
            v-if="draftSharedLimit > 0"
            v-model="adaptiveConcurrency"
            :limit="draftSharedLimit"
            shared
          />
          <p v-else-if="form.concurrency_mode === 'auto'" class="text-xs text-gray-500 dark:text-gray-400" data-test="adaptive-unlimited">
            {{ t('admin.upstreamManagement.adaptive.unlimitedHint') }}
          </p>
        </section>

        <section class="space-y-4">
          <div class="border-b border-gray-200 pb-2 dark:border-dark-700">
            <h3 class="text-sm font-semibold text-gray-900 dark:text-gray-100">{{ t('admin.upstreamConfigs.sections.connectionAndAuth') }}</h3>
          </div>
          <div class="grid gap-4 md:grid-cols-2">
            <div class="space-y-1 md:col-span-2">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.proxy') }}</span>
              <ProxySelector v-model="form.proxy_id" :proxies="proxies" :disabled="loadingProxies" />
            </div>

            <div v-if="form.provider !== 'other'" class="space-y-2 md:col-span-2">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.authMode') }}</span>
              <div class="inline-flex rounded-lg border border-gray-200 p-1 dark:border-dark-700" data-test="upstream-auth-mode-control">
                <button
                  v-for="option in authModeOptions"
                  :key="String(option.value)"
                  type="button"
                  :class="[
                    'rounded-md px-4 py-2 text-sm font-medium transition-colors',
                    form.auth_mode === option.value
                      ? 'bg-primary-600 text-white'
                      : 'text-gray-600 hover:bg-gray-100 dark:text-dark-300 dark:hover:bg-dark-700'
                  ]"
                  :data-test="`upstream-auth-mode-${option.value}`"
                  @click="form.auth_mode = option.value as UpstreamAuthMode"
                >
                  {{ option.label }}
                </button>
              </div>
            </div>

          <template v-if="isSub2APIProvider(form.provider) && form.auth_mode === 'user_login'">
            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.loginEmail') }}</span>
              <input
                v-model.trim="form.email"
                class="input"
                data-test="upstream-email-input"
                type="email"
                autocomplete="username"
                :required="form.provider === 'kedaya' ? !kedayaLoginStatus.has_login_email : !editing"
              />
            </label>
            <label v-if="form.provider === 'sub2api'" class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.loginPassword') }}</span>
              <input
                v-model="form.password"
                class="input"
                data-test="upstream-password-input"
                type="password"
                autocomplete="new-password"
                :required="!editing"
                :placeholder="editing ? t('admin.upstreamConfigs.fields.keepPasswordPlaceholder') : ''"
              />
            </label>
          </template>

          <template v-if="form.provider === 'newapi' && form.auth_mode === 'user_login'">
            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.loginUsername') }}</span>
              <input
                v-model.trim="form.username"
                class="input"
                data-test="upstream-username-input"
                type="text"
                autocomplete="username"
                :required="!editing"
              />
            </label>
            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.loginPassword') }}</span>
              <input
                v-model="form.password"
                class="input"
                data-test="upstream-password-input"
                type="password"
                autocomplete="new-password"
                :required="!editing"
                :placeholder="editing ? t('admin.upstreamConfigs.fields.keepPasswordPlaceholder') : ''"
              />
            </label>
          </template>

          <template v-if="form.provider === 'newapi' && form.auth_mode === 'cookie'">
            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.newapiUserId') }}</span>
              <input
                v-model.trim="form.newapi_user_id"
                class="input font-mono"
                data-test="upstream-newapi-user-id-input"
                inputmode="numeric"
                :required="!editing"
                :placeholder="editing ? t('admin.upstreamConfigs.fields.keepUserIdPlaceholder') : ''"
              />
            </label>
            <label class="space-y-1 md:col-span-2">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.cookie') }}</span>
              <textarea
                v-model.trim="form.cookie"
                class="input min-h-[92px] font-mono text-xs"
                data-test="upstream-newapi-cookie-input"
                :required="!editing"
                :placeholder="editing ? t('admin.upstreamConfigs.fields.keepCookiePlaceholder') : ''"
              ></textarea>
            </label>
          </template>

          <template v-if="form.provider === 'newapi' && form.auth_mode === 'access_token'">
            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.newapiUserId') }}</span>
              <input
                v-model.trim="form.newapi_user_id"
                class="input font-mono"
                data-test="upstream-newapi-user-id-input"
                inputmode="numeric"
                :placeholder="editing ? t('admin.upstreamConfigs.fields.keepUserIdPlaceholder') : ''"
              />
            </label>
            <label class="space-y-1 md:col-span-2">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.newapiAccessToken') }}</span>
              <textarea
                v-model.trim="form.newapi_access_token"
                class="input min-h-[92px] font-mono text-xs"
                data-test="upstream-newapi-access-token-input"
                :required="!editing"
                :placeholder="editing ? t('admin.upstreamConfigs.fields.keepNewapiAccessTokenPlaceholder') : ''"
              ></textarea>
            </label>
            <p class="md:col-span-2 -mt-2 text-xs text-gray-500 dark:text-dark-400">
              {{ t('admin.upstreamConfigs.fields.newapiAccessTokenHint') }}
            </p>
          </template>

          <template v-if="isSub2APIProvider(form.provider) && form.auth_mode === 'manual_jwt'">
            <div class="md:col-span-2 flex flex-wrap items-center justify-between gap-2 border-l-2 border-blue-500 bg-blue-50 px-3 py-2.5 text-xs text-blue-800 dark:bg-blue-900/20 dark:text-blue-200">
              <span class="inline-flex items-center gap-2">
                <Icon name="key" size="sm" />
                {{ t('admin.upstreamConfigs.tokenAssistant.inlineHint') }}
              </span>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                data-test="open-token-assistant"
                @click="openTokenAssistant"
              >
                <Icon name="clipboard" size="sm" class="mr-1.5" />
                {{ t('admin.upstreamConfigs.tokenAssistant.open') }}
              </button>
            </div>
            <label class="space-y-1 md:col-span-2">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.accessToken') }}</span>
              <textarea
                v-model.trim="form.access_token"
                class="input min-h-[92px] font-mono text-xs"
                data-test="upstream-access-token-input"
                :required="(form.provider === 'kedaya' ? !kedayaHasSavedJWT : !editing) && !form.refresh_token"
                :placeholder="(form.provider === 'kedaya' ? kedayaLoginStatus.has_access_token : editing) ? t('admin.upstreamConfigs.fields.keepAccessTokenPlaceholder') : ''"
              ></textarea>
            </label>
            <label class="space-y-1 md:col-span-2">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.refreshToken') }}</span>
              <textarea
                v-model.trim="form.refresh_token"
                class="input min-h-[92px] font-mono text-xs"
                data-test="upstream-refresh-token-input"
                :required="(form.provider === 'kedaya' ? !kedayaHasSavedJWT : !editing) && !form.access_token"
                :placeholder="(form.provider === 'kedaya' ? kedayaLoginStatus.has_refresh_token : editing) ? t('admin.upstreamConfigs.fields.keepRefreshTokenPlaceholder') : ''"
              ></textarea>
            </label>
          </template>
          <label v-if="form.provider === 'kedaya'" class="space-y-1 md:col-span-2">
            <span class="input-label">{{ t('admin.upstreamConfigs.fields.loginPassword') }}</span>
            <input
              v-model="form.kedaya_password"
              class="input"
              data-test="upstream-kedaya-password-input"
              type="password"
              autocomplete="new-password"
              :required="!kedayaLoginStatus.has_kedaya_password"
              :placeholder="kedayaLoginStatus.has_kedaya_password ? t('admin.upstreamConfigs.fields.keepPasswordPlaceholder') : ''"
            />
            <span class="block text-xs text-gray-500 dark:text-dark-400">
              {{ t('admin.upstreamConfigs.fields.kedayaPasswordHint') }}
            </span>
          </label>
          </div>

          <div v-if="form.provider !== 'other'" class="flex gap-2 border-l-2 border-amber-500 bg-amber-50 px-3 py-2.5 text-xs text-amber-800 dark:bg-amber-900/20 dark:text-amber-200">
            <Icon name="shield" size="sm" class="mt-0.5 flex-shrink-0" />
            <p>{{ t('admin.upstreamConfigs.sensitiveHint') }}</p>
          </div>
        </section>

        <section class="space-y-4">
          <div class="border-b border-gray-200 pb-2 dark:border-dark-700">
            <h3 class="text-sm font-semibold text-gray-900 dark:text-gray-100">{{ t('admin.upstreamConfigs.sections.costSettings') }}</h3>
          </div>
          <div class="grid gap-4 md:grid-cols-2">
            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.rechargeRate') }}</span>
              <input v-model.number="form.recharge_rate" class="input tabular-nums" data-test="recharge-rate-input" type="number" min="0.0001" max="100" step="0.0001" required />
              <span class="block text-xs text-gray-500 dark:text-dark-400">{{ t('admin.upstreamConfigs.fields.rechargeRateHint') }}</span>
            </label>
            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.fields.balanceToCnyRate') }}</span>
              <input v-model.number="form.balance_to_cny_rate" class="input tabular-nums" data-test="balance-to-cny-rate-input" type="number" min="0.0001" step="0.0001" :placeholder="t('admin.upstreamConfigs.fields.balanceToCnyRatePlaceholder')" />
              <span class="block text-xs text-gray-500 dark:text-dark-400">{{ t('admin.upstreamConfigs.fields.balanceToCnyRateHint') }}</span>
            </label>
          </div>
        </section>
      </form>

      <template #footer>
        <div class="flex justify-end gap-2">
          <button type="button" class="btn btn-secondary" :disabled="saving" @click="handleDialogClose">
            {{ t('common.cancel') }}
          </button>
          <button type="submit" form="upstream-config-form" class="btn btn-primary" :disabled="saving">
            <Icon v-if="saving" name="refresh" size="sm" class="mr-2 animate-spin" />
            {{ saving ? t('admin.upstreamConfigs.actions.saving') : t('common.save') }}
          </button>
        </div>
      </template>
    </BaseDialog>

    <BaseDialog
      :show="tokenAssistantOpen"
      :title="t('admin.upstreamConfigs.tokenAssistant.title')"
      width="wide"
      @close="closeTokenAssistant"
    >
      <div class="max-h-[65vh] overflow-y-auto pr-1">
        <div class="space-y-4">
          <div class="flex gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800 dark:border-amber-900/50 dark:bg-amber-900/20 dark:text-amber-200">
            <Icon name="shield" size="sm" class="mt-0.5 flex-shrink-0" />
            <p>{{ t('admin.upstreamConfigs.tokenAssistant.securityHint') }}</p>
          </div>

          <div class="flex flex-wrap items-center justify-between gap-3">
            <div class="text-sm text-gray-700 dark:text-gray-300">
              {{ t('admin.upstreamConfigs.tokenAssistant.loginPageHint') }}
            </div>
            <button
              type="button"
              class="btn btn-secondary"
              data-test="open-upstream-login"
              @click="openUpstreamLogin"
            >
              <Icon name="externalLink" size="sm" class="mr-2" />
              {{ t('admin.upstreamConfigs.tokenAssistant.openLoginPage') }}
            </button>
          </div>

          <label class="space-y-1">
            <span class="input-label">{{ t('admin.upstreamConfigs.tokenAssistant.pasteLabel') }}</span>
            <textarea
              v-model="tokenPaste"
              class="input min-h-[150px] font-mono text-xs"
              data-test="token-paste-input"
              spellcheck="false"
              :placeholder="t('admin.upstreamConfigs.tokenAssistant.pastePlaceholder')"
              @input="syncTokenSelections"
            ></textarea>
          </label>

          <div v-if="hasParsedTokenCandidates" class="grid gap-4 md:grid-cols-2">
            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.tokenAssistant.accessCandidate') }}</span>
              <select
                v-model="selectedAccessTokenId"
                class="input"
                data-test="access-token-candidate"
              >
                <option value="">{{ t('admin.upstreamConfigs.tokenAssistant.doNotApply') }}</option>
                <option v-for="candidate in accessTokenCandidates" :key="candidate.id" :value="candidate.id">
                  {{ tokenCandidateLabel(candidate) }}
                </option>
              </select>
            </label>

            <label class="space-y-1">
              <span class="input-label">{{ t('admin.upstreamConfigs.tokenAssistant.refreshCandidate') }}</span>
              <select
                v-model="selectedRefreshTokenId"
                class="input"
                data-test="refresh-token-candidate"
              >
                <option value="">{{ t('admin.upstreamConfigs.tokenAssistant.doNotApply') }}</option>
                <option v-for="candidate in parsedTokenResult.refreshCandidates" :key="candidate.id" :value="candidate.id">
                  {{ tokenCandidateLabel(candidate) }}
                </option>
              </select>
            </label>
          </div>

          <div v-if="selectedAccessTokenMeta" class="flex gap-2 rounded-lg border border-gray-200 bg-gray-50 p-3 text-xs text-gray-700 dark:border-dark-700 dark:bg-dark-800 dark:text-dark-200">
            <Icon
              :name="selectedAccessTokenMeta.expired ? 'exclamationTriangle' : 'infoCircle'"
              size="sm"
              :class="selectedAccessTokenMeta.expired ? 'mt-0.5 flex-shrink-0 text-amber-500' : 'mt-0.5 flex-shrink-0 text-blue-500'"
            />
            <p>{{ tokenExpiryDescription(selectedAccessTokenMeta) }}</p>
          </div>

          <div v-else-if="tokenPaste.trim() && !hasParsedTokenCandidates" class="flex gap-2 rounded-lg border border-red-200 bg-red-50 p-3 text-xs text-red-700 dark:border-red-900/50 dark:bg-red-900/20 dark:text-red-200">
            <Icon name="exclamationCircle" size="sm" class="mt-0.5 flex-shrink-0" />
            <p>{{ t('admin.upstreamConfigs.tokenAssistant.noTokenFound') }}</p>
          </div>
        </div>
      </div>

      <template #footer>
        <div class="flex justify-end gap-2">
          <button type="button" class="btn btn-secondary" @click="closeTokenAssistant">
            {{ t('common.cancel') }}
          </button>
          <button
            type="button"
            class="btn btn-primary"
            data-test="apply-token-candidates"
            :disabled="!canApplyTokenCandidates"
            @click="applyTokenCandidates"
          >
            {{ t('admin.upstreamConfigs.tokenAssistant.apply') }}
          </button>
        </div>
      </template>
    </BaseDialog>

    <UpstreamActionMenu
      :show="actionMenu.show"
      :anchor-el="actionMenu.anchorEl"
      :config="actionMenu.config"
      width="normal"
      @close="closeActionMenu"
      @test="handleTest"
      @rate-trend="openRateTrend"
      @delete="askDelete"
    />

    <BaseDialog
      :show="keyPlatformsDialogOpen"
      :title="t('admin.upstreamConfigs.keyManagement.title')"
      width="extra-wide"
      :close-on-escape="!keyPlatformSaving && !keyCredentialDialogKey && !keyCredentialSaving"
      :show-close-button="!keyPlatformSaving && !keyCredentialSaving"
      @close="closeKeyPlatformsDialog"
    >
      <div class="space-y-4" data-test="key-management-dialog">
        <div class="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div class="min-w-0">
            <p class="text-sm font-medium text-gray-900 dark:text-gray-100">
              {{ keyPlatformsConfig?.name || '' }}
            </p>
            <p class="mt-1 text-xs leading-5 text-gray-500 dark:text-dark-400">
              {{ t('admin.upstreamConfigs.keyManagement.description') }}
            </p>
          </div>
          <button
            type="button"
            class="btn btn-secondary flex-none px-3"
            data-test="refresh-key-platforms"
            :disabled="keyPlatformsLoading || keyPlatformSaving || keyCredentialSaving"
            :title="t('common.refresh')"
            @click="loadKeyPlatforms"
          >
            <Icon name="refresh" size="md" :class="keyPlatformsLoading ? 'animate-spin' : ''" />
          </button>
        </div>

        <div class="flex flex-col gap-3 border-b border-gray-200 pb-3 dark:border-dark-700 sm:flex-row sm:items-center sm:justify-between">
          <div class="inline-flex w-fit rounded border border-gray-200 bg-gray-50 p-1 dark:border-dark-700 dark:bg-dark-800" role="tablist">
            <button
              v-if="supportsImagePricingProvider(keyPlatformsConfig?.provider)"
              type="button"
              role="tab"
              :aria-selected="keyManagementTab === 'imagePricing'"
              :class="keyManagementTabClass('imagePricing')"
              data-test="key-management-image-tab"
              @click="keyManagementTab = 'imagePricing'"
            >
              <Icon name="sparkles" size="sm" />
              {{ t('admin.upstreamConfigs.keyManagement.tabs.imagePricing', { count: imagePricingKeyCount }) }}
            </button>
            <button
              type="button"
              role="tab"
              :aria-selected="keyManagementTab === 'platforms'"
              :class="keyManagementTabClass('platforms')"
              data-test="key-management-platform-tab"
              @click="keyManagementTab = 'platforms'"
            >
              <Icon name="key" size="sm" />
              {{ t('admin.upstreamConfigs.keyManagement.tabs.platforms') }}
              <span
                v-if="pendingCredentialCount"
                class="rounded bg-amber-100 px-1.5 text-xs tabular-nums text-amber-800 dark:bg-amber-900/40 dark:text-amber-200"
                :aria-label="t('admin.upstreamConfigs.keyManagement.credentials.pendingCount', { count: pendingCredentialCount })"
              >{{ pendingCredentialCount }}</span>
            </button>
          </div>

          <div v-if="keyManagementTab === 'imagePricing'" class="flex flex-1 flex-col gap-2 sm:max-w-xl sm:flex-row sm:justify-end">
            <div class="relative min-w-0 sm:w-64">
              <Icon name="search" size="sm" class="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
              <input
                v-model.trim="keyManagementSearch"
                type="search"
                class="input h-9 pl-9 text-sm"
                data-test="key-management-search"
                :placeholder="t('admin.upstreamConfigs.keyManagement.searchPlaceholder')"
              />
            </div>
            <Select
              v-model="imagePricingFilter"
              :options="imagePricingFilterOptions"
              data-test="key-management-filter"
              class="sm:w-40"
            />
          </div>
        </div>

        <DataTable
          v-if="keyManagementTab === 'platforms'"
          :columns="keyPlatformColumns"
          :data="keyPlatformKeys"
          :loading="keyPlatformsLoading"
          :row-key="keyManagementRowKey"
          :estimate-row-height="72"
        >
          <template #cell-key="{ row }">
            <div class="min-w-[180px]">
              <div class="font-medium text-gray-900 dark:text-gray-100">
                {{ row.name || t('admin.upstreamConfigs.keyPlatforms.unnamedKey') }}
              </div>
              <div class="mt-1 font-mono text-xs text-gray-500 dark:text-dark-400">
                <span v-if="row.id > 0">#{{ row.id }}</span>
                <span v-else>{{ t('admin.upstreamConfigs.keyManagement.credentials.remoteId', { id: row.remote_key_id }) }}</span>
                <span v-if="row.key_masked"> · {{ row.key_masked }}</span>
                <span v-else-if="row.key_status?.suffix"> · ••••{{ row.key_status.suffix }}</span>
              </div>
              <div v-if="row.credential_status" class="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                <span
                  v-if="row.credential_status !== 'bound'"
                  class="rounded bg-amber-50 px-1.5 py-0.5 text-amber-800 dark:bg-amber-900/30 dark:text-amber-200"
                  data-test="key-credential-status"
                >{{ t(`admin.upstreamConfigs.keyManagement.credentials.${row.credential_status}`) }}</span>
                <button
                  v-if="row.remote_key_id && isSub2APIProvider(keyPlatformsConfig?.provider)"
                  type="button"
                  class="font-medium text-primary-700 hover:underline disabled:opacity-50 dark:text-primary-300"
                  :data-test="`key-credential-bind-${row.remote_key_id}`"
                  :disabled="keyCredentialSaving || keyPlatformSaving || keyBaseUrlSaving"
                  @click="openKeyCredentialDialog(row)"
                >{{ t(row.credential_status === 'bound' ? 'admin.upstreamConfigs.keyManagement.credentials.replace' : 'admin.upstreamConfigs.keyManagement.credentials.bind') }}</button>
              </div>
            </div>
          </template>

          <template #cell-group="{ row }">
            <div v-if="row.upstream_group_id || row.upstream_group_name" class="min-w-[130px] text-sm text-gray-700 dark:text-gray-300">
              <div>{{ row.upstream_group_name || t('admin.upstreamConfigs.keyPlatforms.unnamedGroup') }}</div>
              <div v-if="row.upstream_group_id" class="mt-1 text-xs text-gray-500 dark:text-dark-400">#{{ row.upstream_group_id }}</div>
            </div>
            <span v-else class="text-sm text-gray-500 dark:text-dark-400">
              {{ t('admin.upstreamConfigs.keyPlatforms.unassignedGroup') }}
            </span>
          </template>

          <template #cell-detected_platform="{ row }">
            <div class="min-w-[210px] space-y-1.5">
              <PlatformBadge
                v-if="normalizeKeyPlatform(row.detected_platform)"
                :platform="normalizeKeyPlatform(row.detected_platform)"
                :label="keyPlatformLabel(row.detected_platform)"
              />
              <span
                v-else-if="unsupportedDetectedPlatform(row)"
                class="text-xs font-medium text-amber-700 dark:text-amber-300"
              >
                {{ t('admin.upstreamConfigs.keyPlatforms.unsupportedPlatform', { platform: unsupportedDetectedPlatform(row) }) }}
              </span>
              <span v-else class="text-sm text-gray-500 dark:text-dark-400">
                {{ t('admin.upstreamConfigs.keyPlatforms.notDetected') }}
              </span>

              <div
                v-if="keyPlatformEvidenceHasDiagnostics(row)"
                class="space-y-0.5 text-[11px] leading-4 text-gray-500 dark:text-dark-400"
                :title="keyPlatformEvidenceDiagnosticTitle(row)"
                :data-test="`key-platform-diagnostics-${row.id}`"
              >
                <div v-if="keyPlatformEvidenceGroup(row)">
                  {{ t('admin.upstreamConfigs.keyPlatforms.diagnostics.group') }}:
                  {{ keyPlatformEvidenceGroup(row) }}
                </div>
                <div v-if="keyPlatformEvidenceReason(row)">
                  {{ t('admin.upstreamConfigs.keyPlatforms.diagnostics.reason') }}:
                  {{ keyPlatformEvidenceReasonLabel(row) }}
                </div>
                <div v-if="keyPlatformEvidenceMatchMode(row)">
                  {{ t('admin.upstreamConfigs.keyPlatforms.diagnostics.matchMode') }}:
                  {{ keyPlatformEvidenceMatchModeLabel(row) }}
                </div>
                <div v-if="keyPlatformEvidencePricingCount(row) !== null">
                  {{ t('admin.upstreamConfigs.keyPlatforms.diagnostics.pricingMatches') }}:
                  {{ keyPlatformEvidencePricingCount(row) }}
                </div>
                <div
                  v-if="keyPlatformEvidenceModels(row).length"
                  class="truncate"
                  :title="keyPlatformEvidenceModels(row).join(', ')"
                >
                  {{ t('admin.upstreamConfigs.keyPlatforms.diagnostics.models') }}:
                  {{ keyPlatformEvidenceModels(row).join(', ') }}
                </div>
              </div>
            </div>
          </template>

          <template #cell-platform="{ row }">
            <div class="min-w-[150px] space-y-1.5">
              <Select
                :model-value="keyPlatformSelection(row)"
                :options="keyPlatformOptions"
                :placeholder="t('admin.upstreamConfigs.keyPlatforms.unassignedPlatform')"
                :disabled="row.id <= 0 || isKeyPlatformUpdating(row.id)"
                :data-test="`key-platform-select-${row.id}`"
                @change="handleKeyPlatformChange(row, $event)"
              >
                <template #selected="{ option }">
                  <PlatformBadge
                    v-if="option"
                    :platform="String(option.value)"
                    :label="String(option.label)"
                  />
                  <span v-else>{{ t('admin.upstreamConfigs.keyPlatforms.unassignedPlatform') }}</span>
                </template>
                <template #option="{ option, selected }">
                  <PlatformBadge :platform="String(option.value)" :label="String(option.label)" />
                  <Icon
                    v-if="selected"
                    name="check"
                    size="sm"
                    class="text-primary-500"
                    data-test="selected-platform-check"
                    :stroke-width="2"
                  />
                </template>
              </Select>
              <p
                v-if="keyPlatformStatus(row) === 'conflict'"
                class="text-xs font-medium text-red-600 dark:text-red-400"
              >
                {{ t('admin.upstreamConfigs.keyPlatforms.conflict') }}
              </p>
            </div>
          </template>

          <template #cell-source="{ row }">
            <span class="text-sm text-gray-600 dark:text-dark-300">
              {{ keyPlatformSourceLabel(row.platform_source) }}
            </span>
          </template>

          <template #cell-bound_account_count="{ row }">
            <span class="text-sm font-medium tabular-nums text-gray-900 dark:text-gray-100">
              {{ normalizedBoundAccountCount(row.bound_account_count) }}
            </span>
          </template>

          <template #cell-status="{ row }">
            <span :class="keyPlatformStatusClass(row)">
              {{ keyPlatformStatusLabel(row) }}
            </span>
          </template>

          <template #cell-base_url="{ row }">
            <div v-if="row.id > 0" class="min-w-[180px] text-xs">
              <div class="truncate text-gray-700 dark:text-gray-300" :title="row.base_url || ''">{{ row.base_url || t('admin.upstreamConfigs.keyPlatforms.inheritBaseUrl') }}</div>
              <button type="button" class="mt-1 text-primary-600 hover:underline" @click="editKeyBaseURL(row)">{{ row.base_url ? t('common.edit') : t('common.set') }}</button>
              <button v-if="row.base_url" type="button" class="ml-2 text-red-600 hover:underline" @click="clearKeyBaseURL(row)">{{ t('common.clear') }}</button>
            </div>
          </template>

          <template #empty>
            <div class="flex flex-col items-center py-10 text-center">
              <Icon name="key" size="xl" class="mb-3 text-gray-400 dark:text-dark-500" />
              <p class="text-sm font-medium text-gray-900 dark:text-gray-100">
                {{ t('admin.upstreamConfigs.keyPlatforms.empty') }}
              </p>
            </div>
          </template>
        </DataTable>

        <DataTable
          v-else
          :columns="imagePricingColumns"
          :data="filteredImagePricingKeys"
          :loading="keyPlatformsLoading"
          :row-key="keyManagementRowKey"
          :estimate-row-height="76"
          data-test="image-pricing-table"
        >
          <template #cell-key="{ row }">
            <div class="min-w-[210px]">
              <div class="flex min-w-0 items-center gap-2">
                <span class="truncate font-medium text-gray-900 dark:text-gray-100">
                  {{ row.name || t('admin.upstreamConfigs.keyPlatforms.unnamedKey') }}
                </span>
                <PlatformBadge
                  v-if="normalizeKeyPlatform(row.platform)"
                  :platform="normalizeKeyPlatform(row.platform)"
                  :label="keyPlatformLabel(row.platform)"
                />
              </div>
              <div class="mt-1 font-mono text-xs text-gray-500 dark:text-dark-400">
                #{{ row.id }}<span v-if="row.key_status?.suffix"> · ••••{{ row.key_status.suffix }}</span>
              </div>
            </div>
          </template>

          <template #cell-group="{ row }">
            <div v-if="row.upstream_group_id || row.upstream_group_name" class="min-w-[150px] text-sm text-gray-700 dark:text-gray-300">
              <div class="truncate">{{ row.upstream_group_name || t('admin.upstreamConfigs.keyPlatforms.unnamedGroup') }}</div>
              <div v-if="row.upstream_group_id" class="mt-1 font-mono text-xs text-gray-500 dark:text-dark-400">#{{ row.upstream_group_id }}</div>
            </div>
            <span v-else class="text-sm text-gray-500 dark:text-dark-400">{{ t('admin.upstreamConfigs.keyPlatforms.unassignedGroup') }}</span>
          </template>

          <template #cell-final_cost="{ row }">
            <div class="grid min-w-[330px] grid-cols-3 gap-2 tabular-nums">
              <div v-for="tier in imagePriceTiers" :key="tier.key" class="min-w-0 border-l border-gray-200 pl-3 first:border-l-0 first:pl-0 dark:border-dark-700">
                <div class="text-[11px] font-medium uppercase text-gray-400 dark:text-dark-500">{{ tier.label }}</div>
                <div class="mt-1 truncate font-mono text-sm font-semibold text-gray-900 dark:text-gray-100" :title="formatImageCost(row.image_pricing?.[tier.key])">
                  {{ formatImageCost(row.image_pricing?.[tier.key]) }}
                </div>
              </div>
            </div>
          </template>

          <template #cell-pricing_status="{ row }">
            <div class="min-w-[130px]">
              <span :class="imagePricingStatusClass(row.image_pricing)">
                {{ imagePricingStatusLabel(row.image_pricing) }}
              </span>
              <div v-if="row.image_pricing?.observed_at" class="mt-1 text-xs text-gray-500 dark:text-dark-400">
                {{ formatTime(row.image_pricing.observed_at) }}
              </div>
            </div>
          </template>

          <template #empty>
            <div class="flex flex-col items-center py-10 text-center">
              <Icon name="sparkles" size="xl" class="mb-3 text-gray-400 dark:text-dark-500" />
              <p class="text-sm font-medium text-gray-900 dark:text-gray-100">{{ t('admin.upstreamConfigs.keyManagement.imagePricing.empty') }}</p>
              <p class="mt-1 text-xs text-gray-500 dark:text-dark-400">{{ t('admin.upstreamConfigs.keyManagement.imagePricing.emptyHint') }}</p>
            </div>
          </template>
        </DataTable>
      </div>

      <template #footer>
        <div class="flex justify-end">
          <button
            type="button"
            class="btn btn-secondary"
            :disabled="keyPlatformSaving || keyCredentialSaving"
            @click="closeKeyPlatformsDialog"
          >
            {{ t('common.close') }}
          </button>
        </div>
      </template>
    </BaseDialog>

    <BaseDialog
      :show="keyCredentialDialogKey !== null"
      :title="t('admin.upstreamConfigs.keyManagement.credentials.title')"
      width="normal"
      :close-on-escape="!keyCredentialSaving"
      :show-close-button="!keyCredentialSaving"
      @close="closeKeyCredentialDialog"
    >
      <form id="upstream-key-credential-form" class="space-y-3" data-test="key-credential-form" @submit.prevent="saveKeyCredential">
        <p class="text-sm font-medium text-gray-900 dark:text-gray-100">
          {{ keyCredentialDialogKey?.name || t('admin.upstreamConfigs.keyPlatforms.unnamedKey') }}
          <span class="ml-1 text-xs font-normal text-gray-500 dark:text-dark-400">{{ t('admin.upstreamConfigs.keyManagement.credentials.remoteId', { id: keyCredentialDialogKey?.remote_key_id }) }}</span>
        </p>
        <div>
          <label class="input-label" for="upstream-key-credential-input">
            {{ t('admin.upstreamConfigs.keyManagement.credentials.label') }}
          </label>
          <input
            id="upstream-key-credential-input"
            v-model="keyCredentialValue"
            class="input mt-1 font-mono text-sm"
            data-test="key-credential-input"
            type="password"
            autocomplete="new-password"
            :spellcheck="false"
            :disabled="keyCredentialSaving"
            aria-describedby="upstream-key-credential-hint"
            required
          />
          <p id="upstream-key-credential-hint" class="mt-2 text-xs leading-5 text-gray-500 dark:text-dark-400">
            {{ t('admin.upstreamConfigs.keyManagement.credentials.hint') }}
          </p>
        </div>
      </form>
      <template #footer>
        <div class="flex justify-end gap-2">
          <button type="button" class="btn btn-secondary" :disabled="keyCredentialSaving" @click="closeKeyCredentialDialog">
            {{ t('common.cancel') }}
          </button>
          <button type="submit" form="upstream-key-credential-form" class="btn btn-primary" :disabled="keyCredentialSaving || !keyCredentialValue.trim()">
            <Icon v-if="keyCredentialSaving" name="refresh" size="sm" class="mr-2 animate-spin" />
            {{ keyCredentialSaving ? t('admin.upstreamConfigs.actions.saving') : t('common.save') }}
          </button>
        </div>
      </template>
    </BaseDialog>
    <Teleport to="body">
      <TotpStepUpDialog :controller="keyCredentialStepUp" @keydown.tab.stop />
    </Teleport>

    <BaseDialog
      :show="keyBaseUrlDialogOpen"
      :title="t('admin.upstreamConfigs.keyPlatforms.baseUrlDialog.title')"
      width="normal"
      :close-on-escape="!keyBaseUrlSaving"
      :show-close-button="!keyBaseUrlSaving"
      @close="closeKeyBaseURLDialog"
    >
      <form data-test="key-base-url-form" class="space-y-4" @submit.prevent="saveKeyBaseURL">
        <div>
          <label class="input-label" for="key-base-url-input">
            {{ t('admin.upstreamConfigs.keyPlatforms.baseUrlDialog.label') }}
          </label>
          <input
            id="key-base-url-input"
            v-model.trim="keyBaseUrlValue"
            class="input mt-1 font-mono text-sm"
            data-test="key-base-url-input"
            type="url"
            required
            autocomplete="url"
            :placeholder="t('admin.upstreamConfigs.keyPlatforms.baseUrlDialog.placeholder')"
          />
          <p class="mt-2 text-xs leading-5 text-gray-500 dark:text-dark-400">
            {{ t('admin.upstreamConfigs.keyPlatforms.baseUrlDialog.hint') }}
          </p>
        </div>
      </form>

      <template #footer>
        <div class="flex justify-end gap-2">
          <button type="button" class="btn btn-secondary" :disabled="keyBaseUrlSaving" @click="closeKeyBaseURLDialog()">
            {{ t('common.cancel') }}
          </button>
          <button type="submit" form="key-base-url-form" class="btn btn-primary" :disabled="keyBaseUrlSaving">
            <Icon v-if="keyBaseUrlSaving" name="refresh" size="sm" class="mr-2 animate-spin" />
            {{ keyBaseUrlSaving ? t('admin.upstreamConfigs.actions.saving') : t('common.save') }}
          </button>
        </div>
      </template>
    </BaseDialog>

    <BaseDialog
      :show="operationsDrawerMode !== null"
      :title="operationsDrawerTitle"
      :width="operationsDialogWidth"
      :close-on-escape="!settingsSaving"
      :show-close-button="!settingsSaving"
      @close="closeOperationsDrawer"
    >
      <div v-if="operationsDrawerSubtitle" class="mb-4 text-xs text-gray-500 dark:text-dark-400">
        {{ operationsDrawerSubtitle }}
      </div>
      <template v-if="operationsDrawerMode === 'syncRuns'">
        <div class="mb-4 flex items-center justify-between gap-3">
          <button
            v-if="selectedSyncRun"
            type="button"
            class="btn btn-secondary btn-sm"
            data-test="back-to-sync-runs"
            @click="selectedSyncRun = null"
          >
            <Icon name="arrowLeft" size="sm" class="mr-1.5" />
            {{ t('common.back') }}
          </button>
          <span v-else class="text-xs text-gray-500 dark:text-dark-400">
            {{ t('admin.upstreamConfigs.operations.syncRunsHint') }}
          </span>
          <button type="button" class="btn btn-secondary btn-sm ml-auto" :disabled="operationLoading.syncRuns" @click="loadSyncRuns">
            <Icon name="refresh" size="sm" :class="operationLoading.syncRuns ? 'mr-1.5 animate-spin' : 'mr-1.5'" />
            {{ t('common.refresh') }}
          </button>
        </div>
      </template>

      <template v-else-if="operationsDrawerMode === 'events'">
        <div class="mb-4 flex flex-wrap items-center gap-3">
          <label class="min-w-[220px] flex-1">
            <span class="sr-only">{{ t('admin.upstreamConfigs.operations.selectUpstream') }}</span>
            <Select v-model="selectedOperationsConfigId" :options="operationConfigOptions" data-test="events-upstream-select" @change="handleOperationsConfigChange('events')" />
          </label>
          <button type="button" class="btn btn-secondary btn-sm" :disabled="operationLoading.events" @click="loadEventsAndIncidents">
            <Icon name="refresh" size="sm" :class="operationLoading.events ? 'mr-1.5 animate-spin' : 'mr-1.5'" />
            {{ t('common.refresh') }}
          </button>
        </div>
      </template>

      <template v-else-if="operationsDrawerMode === 'trend'">
        <div class="mb-4 flex flex-wrap items-center justify-between gap-3">
          <label class="min-w-[220px] flex-1">
            <span class="sr-only">{{ t('admin.upstreamConfigs.operations.selectUpstream') }}</span>
            <Select v-model="selectedOperationsConfigId" :options="operationConfigOptions" data-test="trend-upstream-select" @change="handleOperationsConfigChange('trend')" />
          </label>
          <div class="inline-flex rounded-lg border border-gray-200 p-1 dark:border-dark-700" data-test="trend-range-control">
            <button
              v-for="range in trendRanges"
              :key="range"
              type="button"
              :class="[
                'min-w-12 rounded-md px-3 py-1.5 text-xs font-medium transition-colors',
                trendRange === range
                  ? 'bg-primary-600 text-white'
                  : 'text-gray-600 hover:bg-gray-100 dark:text-dark-300 dark:hover:bg-dark-700'
              ]"
              :data-test="`trend-range-${range}`"
              @click="setTrendRange(range)"
            >
              {{ range }}
            </button>
          </div>
        </div>
      </template>

      <template v-else-if="operationsDrawerMode === 'rateTrend'">
        <div class="mb-4 flex flex-wrap items-center gap-3">
          <label class="min-w-[220px] flex-1">
            <span class="sr-only">{{ t('admin.upstreamConfigs.operations.selectUpstream') }}</span>
            <Select v-model="selectedOperationsConfigId" :options="operationConfigOptions" data-test="rate-trend-upstream-select" @change="handleOperationsConfigChange('rateTrend')" />
          </label>
          <label class="min-w-[220px] flex-1">
            <span class="sr-only">{{ t('admin.upstreamConfigs.operations.selectKey') }}</span>
            <Select v-model="selectedRateKeyId" :options="rateKeyOptions" data-test="rate-trend-key-select" @change="loadKeyRateTrend()" />
          </label>
          <div class="inline-flex rounded-lg border border-gray-200 p-1 dark:border-dark-700" data-test="rate-trend-range-control">
            <button
              v-for="range in trendRanges"
              :key="range"
              type="button"
              :class="[
                'min-w-12 rounded-md px-3 py-1.5 text-xs font-medium transition-colors',
                rateTrendRange === range
                  ? 'bg-primary-600 text-white'
                  : 'text-gray-600 hover:bg-gray-100 dark:text-dark-300 dark:hover:bg-dark-700'
              ]"
              :data-test="`rate-trend-range-${range}`"
              @click="setRateTrendRange(range)"
            >
              {{ range }}
            </button>
          </div>
        </div>
      </template>

      <template v-if="operationsDrawerMode === 'syncRuns'">
        <div v-if="operationLoading.syncRuns" class="drawer-state">{{ t('common.loading') }}</div>
        <div v-else-if="selectedSyncRun" class="space-y-4" data-test="sync-run-detail">
          <div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <div class="metric-block"><span>{{ t('admin.upstreamConfigs.operations.success') }}</span><strong>{{ selectedSyncRun.success_configs }}</strong></div>
            <div class="metric-block"><span>{{ t('admin.upstreamConfigs.operations.partial') }}</span><strong>{{ selectedSyncRun.partial_configs }}</strong></div>
            <div class="metric-block"><span>{{ t('admin.upstreamConfigs.operations.failed') }}</span><strong>{{ selectedSyncRun.failed_configs }}</strong></div>
            <div class="metric-block"><span>{{ t('admin.upstreamConfigs.operations.duration') }}</span><strong>{{ syncRunDuration(selectedSyncRun) }}</strong></div>
          </div>
          <div v-for="record in selectedSyncRun.results || []" :key="record.id" class="operation-row">
            <div class="flex items-start justify-between gap-3">
              <div>
                <div class="font-medium text-gray-900 dark:text-gray-100">{{ record.config_name }}</div>
                <div class="mt-1 text-xs text-gray-500 dark:text-dark-400">{{ record.stage || record.provider }} · {{ record.duration_ms }}ms</div>
              </div>
              <span :class="statusBadgeClass(record.status)">{{ statusLabel(record.status) }}</span>
            </div>
            <p v-if="record.safe_message" class="mt-2 text-sm text-red-600 dark:text-red-400">{{ record.safe_message }}</p>
            <div class="mt-2 text-xs text-gray-500 dark:text-dark-400">
              {{ t('admin.upstreamConfigs.operations.syncRecordSummary', {
                remote: record.remote_key_count,
                persisted: record.persisted_key_count,
                accounts: record.updated_account_count
              }) }}
            </div>
            <p v-if="syncCredentialSummary(record)" class="mt-1 text-xs text-amber-700 dark:text-amber-300">
              {{ syncCredentialSummary(record) }}
            </p>
            <p v-if="record.model_sync_failed" class="mt-1 text-xs text-amber-700 dark:text-amber-300">
              {{ t('admin.upstreamConfigs.operations.modelSyncFailures', { count: record.model_sync_failed }) }}
            </p>
          </div>
          <div v-if="!(selectedSyncRun.results || []).length" class="drawer-state">{{ t('admin.upstreamConfigs.operations.emptySyncResults') }}</div>
        </div>
        <div v-else class="space-y-3">
          <button
            v-for="run in syncRuns"
            :key="run.id"
            type="button"
            class="operation-row block w-full text-left hover:border-primary-300 dark:hover:border-primary-700"
            :data-test="`sync-run-${run.id}`"
            @click="openSyncRunById(run.id)"
          >
            <div class="flex items-start justify-between gap-3">
              <div>
                <div class="font-medium text-gray-900 dark:text-gray-100">#{{ run.id }} · {{ syncTriggerLabel(run.trigger) }}</div>
                <div class="mt-1 text-xs text-gray-500 dark:text-dark-400">{{ formatTime(run.started_at) }}</div>
              </div>
              <span :class="statusBadgeClass(run.status)">{{ statusLabel(run.status) }}</span>
            </div>
            <div class="mt-2 text-xs text-gray-500 dark:text-dark-400">
              {{ t('admin.upstreamConfigs.operations.syncRunSummary', {
                total: run.total_configs,
                success: run.success_configs,
                partial: run.partial_configs,
                failed: run.failed_configs
              }) }}
            </div>
          </button>
          <div v-if="!syncRuns.length" class="drawer-state">{{ t('admin.upstreamConfigs.operations.emptySyncRuns') }}</div>
          <button v-if="syncRuns.length < syncRunsTotal" type="button" class="btn btn-secondary w-full" @click="loadMoreSyncRuns">
            {{ t('admin.upstreamConfigs.operations.loadMore') }}
          </button>
        </div>
      </template>

      <template v-else-if="operationsDrawerMode === 'events'">
        <div v-if="operationLoading.events" class="drawer-state">{{ t('common.loading') }}</div>
        <div v-else class="space-y-5">
          <section v-if="incidents.length" class="space-y-3">
            <h3 class="section-title">{{ t('admin.upstreamConfigs.operations.openIncidents') }}</h3>
            <div v-for="incident in incidents" :key="incident.id" class="operation-row border-red-200 bg-red-50/40 dark:border-red-900/50 dark:bg-red-900/10">
              <div class="flex items-start justify-between gap-3">
                <div class="font-medium text-red-700 dark:text-red-300">{{ upstreamIncidentTypeLabel(incident.type) }}</div>
                <span :class="statusBadgeClass(incident.status)">{{ statusLabel(incident.status) }}</span>
              </div>
              <div class="mt-2 text-xs text-gray-600 dark:text-dark-300">{{ formatIncidentMetric(incident) }}</div>
            </div>
          </section>
          <section class="space-y-3">
            <h3 class="section-title">{{ t('admin.upstreamConfigs.operations.recentEvents') }}</h3>
            <div v-for="event in events" :key="event.id" class="operation-row">
              <div class="flex items-start justify-between gap-3">
                <div>
                  <div class="font-medium text-gray-900 dark:text-gray-100">{{ upstreamEventTypeLabel(event.type) }}</div>
                  <p class="mt-1 text-sm text-gray-600 dark:text-dark-300">{{ upstreamEventDescription(event) }}</p>
                </div>
                <span :class="severityBadgeClass(event.severity)">{{ upstreamSeverityLabel(event.severity) }}</span>
              </div>
              <div class="mt-2 text-xs text-gray-500 dark:text-dark-400">{{ formatTime(event.created_at) }}</div>
            </div>
            <div v-if="!events.length" class="drawer-state">{{ t('admin.upstreamConfigs.operations.emptyEvents') }}</div>
            <button v-if="events.length < eventsTotal" type="button" class="btn btn-secondary w-full" @click="loadMoreEvents">
              {{ t('admin.upstreamConfigs.operations.loadMore') }}
            </button>
          </section>
          <section class="space-y-3">
            <h3 class="section-title">{{ t('admin.upstreamConfigs.operations.balanceHistory') }}</h3>
            <div v-for="snapshot in balanceHistory" :key="snapshot.id" class="operation-row">
              <div class="flex items-center justify-between gap-3">
                <span class="font-medium text-gray-900 dark:text-gray-100">{{ formatAccountingUSD(snapshot.balance_cny ?? null) }}</span>
                <span class="text-xs text-gray-500 dark:text-dark-400">{{ formatTime(snapshot.observed_at) }}</span>
              </div>
              <div class="mt-1 text-xs text-gray-500 dark:text-dark-400">
                {{ snapshot.currency_source || '-' }} · {{ snapshot.currency_rate_source || '-' }}
              </div>
              <div v-if="snapshot.provider === 'newapi' && snapshot.used_cny != null" class="mt-1 text-xs text-gray-500 dark:text-dark-400">
                {{ t('admin.upstreamConfigs.balance.totalUsed', { amount: formatAccountingUSD(snapshot.used_cny) }) }}
              </div>
              <div v-else-if="isSub2APIProvider(snapshot.provider) && snapshot.total_recharged_cny != null" class="mt-1 text-xs text-gray-500 dark:text-dark-400">
                {{ t('admin.upstreamConfigs.balance.totalRecharged', { amount: formatAccountingUSD(snapshot.total_recharged_cny) }) }}
              </div>
            </div>
            <div v-if="!balanceHistory.length" class="drawer-state">{{ t('admin.upstreamConfigs.operations.emptyBalanceHistory') }}</div>
            <button v-if="balanceHistory.length < balanceHistoryTotal" type="button" class="btn btn-secondary w-full" @click="loadMoreBalanceHistory">
              {{ t('admin.upstreamConfigs.operations.loadMore') }}
            </button>
          </section>
        </div>
      </template>

      <template v-else-if="operationsDrawerMode === 'trend'">
        <div class="space-y-4">
          <div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <div class="metric-block"><span>{{ t('admin.upstreamConfigs.operations.requests') }}</span><strong>{{ trendRequests }}</strong></div>
            <div class="metric-block"><span>{{ t('admin.upstreamConfigs.operations.upstreamCost') }}</span><strong>{{ formatAccountingUSD(trendTotals.upstreamCost) }}</strong></div>
            <div class="metric-block"><span>{{ t('admin.upstreamConfigs.operations.billedCost') }}</span><strong>{{ formatAccountingUSD(trendTotals.billedCost) }}</strong></div>
            <div class="metric-block"><span>{{ t('admin.upstreamConfigs.operations.grossProfit') }}</span><strong>{{ formatAccountingUSD(trendTotals.grossProfit) }}</strong></div>
          </div>
          <UpstreamCostBreakdown v-if="trendCosts" :costs="trendCosts" />
          <UpstreamCostTrendChart :points="usageTrend?.points || []" :loading="operationLoading.trend" />
          <p v-if="usageTrend?.legacy_attributed_requests" class="text-xs text-amber-600 dark:text-amber-400">
            {{ t('admin.upstreamConfigs.operations.legacyAttributed', { count: usageTrend.legacy_attributed_requests }) }}
          </p>
        </div>
      </template>

      <template v-else-if="operationsDrawerMode === 'rateTrend'">
        <div v-if="!selectedRateKeyId" class="drawer-state">{{ t('admin.upstreamConfigs.operations.emptyRateKeys') }}</div>
        <UpstreamKeyRateTrendPanel v-else :trend="keyRateTrend" :loading="operationLoading.rateTrend" />
      </template>

      <template v-else-if="operationsDrawerMode === 'settings'">
        <div v-if="operationLoading.settings" class="drawer-state">{{ t('common.loading') }}</div>
        <div v-else-if="!settingsLoaded" class="drawer-state" data-test="upstream-settings-unavailable">
          {{ t('admin.upstreamConfigs.messages.loadSettingsFailed') }}
        </div>
        <form v-else class="space-y-5" data-test="upstream-settings-form" @submit.prevent="saveUpstreamSettings">
          <label class="block space-y-2">
            <span class="input-label">{{ t('admin.upstreamConfigs.settings.lowBalanceThreshold') }}</span>
            <input
              v-model.number="settingsForm.balance_low_threshold_cny"
              class="input tabular-nums"
              data-test="low-balance-threshold-input"
              type="number"
              min="0"
              step="0.01"
              required
            />
            <span class="block text-xs text-gray-500 dark:text-dark-400">{{ t('admin.upstreamConfigs.settings.lowBalanceThresholdHint') }}</span>
          </label>
          <label class="flex cursor-pointer items-start gap-3 border-t border-gray-200 pt-5 dark:border-dark-700">
            <input
              v-model="settingsForm.sub2api_not_in_cn_confirmed"
              type="checkbox"
              class="mt-0.5 h-4 w-4 rounded border-gray-300 text-primary-600 focus:ring-primary-500 dark:border-dark-600 dark:bg-dark-800"
              data-test="sub2api-not-in-cn-confirmed"
            />
            <span class="min-w-0">
              <span class="block text-sm font-medium text-gray-900 dark:text-gray-100">{{ t('admin.upstreamConfigs.settings.sub2apiNotInCNConfirmed') }}</span>
              <span class="mt-1 block text-xs leading-5 text-gray-500 dark:text-dark-400">{{ t('admin.upstreamConfigs.settings.sub2apiNotInCNConfirmedHint') }}</span>
            </span>
          </label>
          <div class="space-y-2 border-t border-gray-200 pt-5 dark:border-dark-700">
            <div>
              <span class="input-label">{{ t('admin.upstreamConfigs.settings.costGroups') }}</span>
              <span class="mt-1 block text-xs text-gray-500 dark:text-dark-400">{{ t('admin.upstreamConfigs.settings.costGroupsHint') }}</span>
            </div>
            <Select
              v-model="settingsForm.cost_included_group_ids"
              :options="costGroupOptions"
              multiple
              searchable
              :placeholder="t('admin.upstreamConfigs.settings.noGroupsSelected')"
              :empty-text="t('admin.upstreamConfigs.settings.noGroups')"
              data-test="cost-groups-select"
            >
              <template #selected>
                <span data-test="cost-groups-selected-summary">
                  {{ settingsForm.cost_included_group_ids?.length
                    ? t('admin.upstreamConfigs.settings.selectedGroups', { count: settingsForm.cost_included_group_ids.length })
                    : t('admin.upstreamConfigs.settings.noGroupsSelected') }}
                </span>
              </template>
              <template #option="{ option, selected }">
                <div class="flex min-w-0 flex-1 items-center gap-2" :title="String(option.title || option.label)">
                  <Icon v-if="selected" name="check" size="sm" class="shrink-0 text-primary-500" />
                  <span class="min-w-0 flex-1 truncate text-left">
                    {{ option.label }} <span class="text-xs text-gray-400">#{{ option.value }}</span>
                  </span>
                  <PlatformBadge
                    v-if="option.platform"
                    :platform="String(option.platform)"
                    class="shrink-0"
                  />
                  <span
                    v-if="!option.deleted"
                    :class="[
                      'shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium',
                      option.isExclusive
                        ? 'bg-violet-100 text-violet-700 dark:bg-violet-900/30 dark:text-violet-300'
                        : 'bg-gray-100 text-gray-600 dark:bg-dark-700 dark:text-dark-300'
                    ]"
                  >
                    {{ groupTypeLabel(option.isExclusive) }}
                  </span>
                  <span
                    v-if="!option.deleted && option.status !== 'active'"
                    class="shrink-0 text-[10px] text-amber-600 dark:text-amber-400"
                  >{{ t('admin.upstreamConfigs.settings.inactiveGroup') }}</span>
                </div>
              </template>
            </Select>
          </div>
          <div class="flex justify-end">
            <button type="submit" class="btn btn-primary" :disabled="settingsSaving">
              <Icon v-if="settingsSaving" name="refresh" size="sm" class="mr-2 animate-spin" />
              {{ t('common.save') }}
            </button>
          </div>
        </form>
      </template>
    </BaseDialog>

    <ConfirmDialog
      :show="deleteDialogOpen"
      :title="t('admin.upstreamConfigs.delete.title')"
      :message="deleteDialogMessage"
      :confirm-text="t('common.delete')"
      :cancel-text="t('common.cancel')"
      :danger="true"
      @confirm="confirmDelete"
      @cancel="cancelDelete"
    />
    <ConfirmDialog
      :show="pendingKeyPlatformConflict !== null"
      :title="t('admin.upstreamConfigs.keyPlatforms.disableBindingsTitle')"
      :message="t('admin.upstreamConfigs.keyPlatforms.disableBindingsMessage', {
        count: pendingKeyPlatformConflict?.boundAccountCount || 0,
        platform: keyPlatformLabel(pendingKeyPlatformConflict?.platform)
      })"
      :confirm-text="t('admin.upstreamConfigs.keyPlatforms.disableBindingsConfirm')"
      :cancel-text="t('common.cancel')"
      :danger="true"
      @confirm="confirmKeyPlatformConflict"
      @cancel="cancelKeyPlatformConflict"
    />
    <ConfirmDialog
      :show="pendingKeyBaseUrlClear !== null"
      :title="t('admin.upstreamConfigs.keyPlatforms.baseUrlDialog.clearTitle')"
      :message="t('admin.upstreamConfigs.keyPlatforms.baseUrlDialog.clearMessage')"
      :confirm-text="t('common.clear')"
      :cancel-text="t('common.cancel')"
      :danger="true"
      @confirm="confirmClearKeyBaseURL"
      @cancel="cancelClearKeyBaseURL"
    />
  </AppLayout>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute } from 'vue-router'
import AppLayout from '@/components/layout/AppLayout.vue'
import TablePageLayout from '@/components/layout/TablePageLayout.vue'
import DataTable from '@/components/common/DataTable.vue'
import Pagination from '@/components/common/Pagination.vue'
import BaseDialog from '@/components/common/BaseDialog.vue'
import ConfirmDialog from '@/components/common/ConfirmDialog.vue'
import TotpStepUpDialog from '@/components/auth/TotpStepUpDialog.vue'
import Select, { type SelectOption } from '@/components/common/Select.vue'
import Toggle from '@/components/common/Toggle.vue'
import AdaptiveConcurrencyField from '@/components/account/AdaptiveConcurrencyField.vue'
import AdaptiveSchedulingStatus from '@/components/account/AdaptiveSchedulingStatus.vue'
import { adaptiveConcurrencyChange, readAdaptiveConcurrency, validAdaptiveStart } from '@/utils/adaptiveScheduling'
import PlatformBadge from '@/components/common/PlatformBadge.vue'
import ProxySelector from '@/components/common/ProxySelector.vue'
import Icon from '@/components/icons/Icon.vue'
import UpstreamActionMenu from './upstream/UpstreamActionMenu.vue'
import UpstreamCostTrendChart from './upstream/UpstreamCostTrendChart.vue'
import UpstreamCostBreakdown from './upstream/UpstreamCostBreakdown.vue'
import type { UpstreamCostBreakdown as UpstreamCostTotals } from '@/api/admin/upstreamConfigs'
import UpstreamKeyRateTrendPanel from './upstream/UpstreamKeyRateTrendPanel.vue'
import type { Column } from '@/components/common/types'
import { getPersistedPageSize } from '@/composables/usePersistedPageSize'
import { isStepUpBlocked, isStepUpCancelled, stepUpBlockReason, useStepUp } from '@/composables/useStepUp'
import { adminAPI } from '@/api/admin'
import upstreamAPI, {
  type UpstreamAuthMode,
  type UpstreamConfig,
  type UpstreamConfigSortBy,
  type UpstreamConfigSortOrder,
  type UpstreamBalanceSnapshot,
  type UpstreamEvent,
  type UpstreamIncident,
  type UpstreamProvider,
  type UpstreamSettings,
  type UpstreamSyncRun,
  type UpstreamSyncResult,
  type UpstreamTrendRange,
  type UpstreamUsageTrend,
  type UpstreamKey,
  type UpstreamKeyImagePricing,
  type UpstreamKeyPlatform,
  type UpstreamPlatformEvidence,
  type UpstreamKeyRateCatalogItem,
  type UpstreamKeyRateTrend
} from '@/api/admin/upstreamConfigs'
import { useAppStore } from '@/stores/app'
import type { AdminGroup, Proxy } from '@/types'
import { extractApiErrorCode, extractApiErrorMetadata } from '@/utils/apiError'
import { filterRealProxies } from '@/utils/proxy'
import {
  parseUpstreamTokenPaste,
  type ParsedTokenCandidate
} from '@/utils/upstreamTokenParser'

type RowAction = 'test' | 'sync'
type OperationsDrawerMode = 'syncRuns' | 'events' | 'trend' | 'rateTrend' | 'settings'
type RateRange = { min: number; max: number } | null
type KeyManagementTab = 'imagePricing' | 'platforms'
type ImagePricingFilter = 'supported' | 'all' | 'issues'
type UpstreamConfigSortColumn =
  | 'id'
  | 'name'
  | 'provider'
  | 'balance'
  | 'upstream_concurrency'
  | 'scheduling'
  | 'auth_mode'
  | 'last_success_at'

const ALWAYS_VISIBLE_COLUMNS = new Set(['id', 'name', 'actions'])
const HIDDEN_COLUMNS_KEY = 'upstream-config-hidden-columns'
const HIDDEN_COLUMNS_VERSION_KEY = 'upstream-config-hidden-columns-version'
const HIDDEN_COLUMNS_CURRENT_VERSION = '1'
const DEFAULT_HIDDEN_COLUMNS = ['rates']
const SORT_STORAGE_KEY = 'upstream-config-sort'
const DEFAULT_SORT_COLUMN: UpstreamConfigSortColumn = 'id'
const DEFAULT_SORT_ORDER: UpstreamConfigSortOrder = 'asc'
const SORTABLE_COLUMN_TO_API: Record<UpstreamConfigSortColumn, UpstreamConfigSortBy> = {
  id: 'id',
  name: 'name',
  provider: 'provider',
  balance: 'balance_cny',
  upstream_concurrency: 'upstream_concurrency',
  scheduling: 'scheduling_enabled',
  auth_mode: 'auth_mode',
  last_success_at: 'last_success_at'
}
const SORTABLE_COLUMN_KEYS = new Set<UpstreamConfigSortColumn>(
  Object.keys(SORTABLE_COLUMN_TO_API) as UpstreamConfigSortColumn[]
)

const { t } = useI18n()
const route = useRoute()
const appStore = useAppStore()

const configs = ref<UpstreamConfig[]>([])
const operationConfigs = ref<UpstreamConfig[]>([])
const operationConfigsLoaded = ref(false)
const loading = ref(false)
const saving = ref(false)
const syncingAll = ref(false)
const dialogOpen = ref(false)
const editing = ref<UpstreamConfig | null>(null)
const deletingConfig = ref<UpstreamConfig | null>(null)
const deleteDialogOpen = ref(false)
const deleteDialogMessage = computed(() => {
  const config = deletingConfig.value
  const accountCount = config ? boundAccountCountForConfig(config) : 0
  if (accountCount > 0) {
    return t('admin.upstreamConfigs.delete.cascadeMessage', {
      name: config?.name || '',
      accountCount,
      keyCount: config?.keys?.length || 0
    })
  }
  return t('admin.upstreamConfigs.delete.message', { name: config?.name || '' })
})
const tokenAssistantOpen = ref(false)
const busyAction = ref<{ id: number; action: RowAction } | null>(null)
const actionMenu = reactive<{ show: boolean; anchorEl: HTMLElement | null; config: UpstreamConfig | null }>({
  show: false,
  anchorEl: null,
  config: null
})
const keyPlatformsDialogOpen = ref(false)
const keyPlatformsConfig = ref<UpstreamConfig | null>(null)
const keyPlatformKeys = ref<UpstreamKey[]>([])
const keyPlatformsLoading = ref(false)
const keyManagementTab = ref<KeyManagementTab>('platforms')
const keyManagementSearch = ref('')
const imagePricingFilter = ref<ImagePricingFilter>('supported')
const keyBaseUrlDialogOpen = ref(false)
const keyBaseUrlEditingKey = ref<UpstreamKey | null>(null)
const keyBaseUrlValue = ref('')
const keyBaseUrlSaving = ref(false)
const keyCredentialDialogKey = ref<UpstreamKey | null>(null)
const keyCredentialValue = ref('')
const keyCredentialSaving = ref(false)
const keyCredentialStepUp = useStepUp()
const keyCredentialAbort = new AbortController()
const pendingKeyBaseUrlClear = ref<UpstreamKey | null>(null)
const updatingKeyPlatformIds = ref<Set<number>>(new Set())
const keyPlatformSelections = reactive<Record<number, UpstreamKeyPlatform | null>>({})
const pendingKeyPlatformConflict = ref<{
  key: UpstreamKey
  platform: UpstreamKeyPlatform
  boundAccountCount: number
} | null>(null)
let keyPlatformsRequestGeneration = 0
const search = ref('')
const provider = ref<string>('')
const proxies = ref<Proxy[]>([])
const loadingProxies = ref(false)
const tokenPaste = ref('')
const selectedAccessTokenId = ref('')
const selectedRefreshTokenId = ref('')
const operationsDrawerMode = ref<OperationsDrawerMode | null>(null)
const operationLoading = reactive<Record<OperationsDrawerMode, boolean>>({
  syncRuns: false,
  events: false,
  trend: false,
  rateTrend: false,
  settings: false
})
const selectedOperationsConfigId = ref<number | null>(null)
const syncRuns = ref<UpstreamSyncRun[]>([])
const syncRunsTotal = ref(0)
const selectedSyncRun = ref<UpstreamSyncRun | null>(null)
const events = ref<UpstreamEvent[]>([])
const eventsTotal = ref(0)
const incidents = ref<UpstreamIncident[]>([])
const balanceHistory = ref<UpstreamBalanceSnapshot[]>([])
const balanceHistoryTotal = ref(0)
const trendRange = ref<UpstreamTrendRange>('24h')
const trendRanges: UpstreamTrendRange[] = ['24h', '7d', '30d']
const usageTrend = ref<UpstreamUsageTrend | null>(null)
const rateTrendRange = ref<UpstreamTrendRange>('24h')
const rateTrendKeys = ref<UpstreamKeyRateCatalogItem[]>([])
const selectedRateKeyId = ref<number | null>(null)
const keyRateTrend = ref<UpstreamKeyRateTrend | null>(null)
const upstreamSettings = ref<UpstreamSettings>({ balance_low_threshold_cny: 0, sub2api_not_in_cn_confirmed: false, cost_included_group_ids: [] })
const settingsForm = reactive<UpstreamSettings>({ balance_low_threshold_cny: 0, sub2api_not_in_cn_confirmed: false, cost_included_group_ids: [] })
const costGroups = ref<AdminGroup[]>([])
const costGroupOptions = computed<SelectOption[]>(() => {
  const knownIds = new Set(costGroups.value.map((group) => group.id))
  const options: SelectOption[] = costGroups.value.map((group) => ({
    value: group.id,
    label: group.name,
    title: group.name,
    platform: group.platform,
    isExclusive: group.is_exclusive,
    status: group.status
  }))

  for (const groupId of settingsForm.cost_included_group_ids || []) {
    if (knownIds.has(groupId)) continue
    options.push({
      value: groupId,
      label: t('admin.upstreamConfigs.settings.deletedGroup'),
      title: `${t('admin.upstreamConfigs.settings.deletedGroup')} #${groupId}`,
      deleted: true
    })
  }

  return options
})
const settingsLoaded = ref(false)
const settingsHasCostGroupSelection = ref(false)
const settingsSaving = ref(false)
const schedulingUpdatingIds = reactive(new Set<number>())
const operationGeneration: Record<OperationsDrawerMode, number> = {
  syncRuns: 0,
  events: 0,
  trend: 0,
  rateTrend: 0,
  settings: 0
}

const pagination = reactive({
  page: 1,
  page_size: getPersistedPageSize(),
  total: 0
})

function normalizeSortColumn(value: unknown): UpstreamConfigSortColumn {
  return typeof value === 'string' && SORTABLE_COLUMN_KEYS.has(value as UpstreamConfigSortColumn)
    ? value as UpstreamConfigSortColumn
    : DEFAULT_SORT_COLUMN
}

function normalizeSortOrder(value: unknown): UpstreamConfigSortOrder {
  return value === 'desc' ? 'desc' : DEFAULT_SORT_ORDER
}

function readPersistedSortState(): { key: UpstreamConfigSortColumn; order: UpstreamConfigSortOrder } {
  if (typeof window === 'undefined') return { key: DEFAULT_SORT_COLUMN, order: DEFAULT_SORT_ORDER }
  try {
    const raw = localStorage.getItem(SORT_STORAGE_KEY)
    if (!raw) return { key: DEFAULT_SORT_COLUMN, order: DEFAULT_SORT_ORDER }
    const parsed = JSON.parse(raw) as { key?: unknown; order?: unknown }
    if (typeof parsed.key !== 'string' || !SORTABLE_COLUMN_KEYS.has(parsed.key as UpstreamConfigSortColumn)) {
      return { key: DEFAULT_SORT_COLUMN, order: DEFAULT_SORT_ORDER }
    }
    return {
      key: parsed.key as UpstreamConfigSortColumn,
      order: normalizeSortOrder(parsed.order)
    }
  } catch {
    return { key: DEFAULT_SORT_COLUMN, order: DEFAULT_SORT_ORDER }
  }
}

const initialSortState = readPersistedSortState()
const sortColumn = ref<UpstreamConfigSortColumn>(initialSortState.key)
const sortOrder = ref<UpstreamConfigSortOrder>(initialSortState.order)

const KEDAYA_SITE_URL = 'https://kedaya.ai'

const form = reactive({
  name: '',
  provider: 'sub2api' as UpstreamProvider,
  site_url: '',
  api_url: '',
  auth_mode: 'user_login' as UpstreamAuthMode,
  proxy_id: null as number | null,
  email: '',
  username: '',
  password: '',
  kedaya_password: '',
  cookie: '',
  newapi_access_token: '',
  newapi_user_id: '',
  access_token: '',
  refresh_token: '',
  recharge_rate: 1,
  balance_to_cny_rate: null as number | null,
  concurrency_mode: 'auto' as 'auto' | 'override',
  scheduler_concurrency_override: 100 as number | null
})

let searchTimeout: ReturnType<typeof setTimeout> | null = null
let configsRequestGeneration = 0

const allColumns = computed<Column[]>(() => [
  { key: 'id', label: t('admin.upstreamConfigs.columns.id'), sortable: true, class: 'w-20 whitespace-nowrap' },
  { key: 'name', label: t('admin.upstreamConfigs.columns.name'), sortable: true },
  { key: 'provider', label: t('admin.upstreamConfigs.columns.provider'), sortable: true },
  { key: 'urls', label: t('admin.upstreamConfigs.columns.address') },
  { key: 'balance', label: t('admin.upstreamConfigs.columns.balance'), sortable: true },
  { key: 'upstream_concurrency', label: t('admin.upstreamConfigs.columns.upstreamConcurrency'), sortable: true },
  { key: 'rates', label: t('admin.upstreamConfigs.columns.rates') },
  { key: 'scheduling', label: t('admin.upstreamConfigs.columns.scheduling'), sortable: true },
  { key: 'auth_mode', label: t('admin.upstreamConfigs.columns.authMode'), sortable: true },
  { key: 'credentials', label: t('admin.upstreamConfigs.columns.credentials') },
  { key: 'last_success_at', label: t('admin.upstreamConfigs.columns.lastSync'), sortable: true },
  { key: 'actions', label: t('admin.upstreamConfigs.columns.actions'), class: 'min-w-[300px]' }
])

const keyPlatformColumns = computed<Column[]>(() => [
  { key: 'key', label: t('admin.upstreamConfigs.keyPlatforms.columns.key') },
  { key: 'group', label: t('admin.upstreamConfigs.keyPlatforms.columns.group') },
  { key: 'detected_platform', label: t('admin.upstreamConfigs.keyPlatforms.columns.detected') },
  { key: 'platform', label: t('admin.upstreamConfigs.keyPlatforms.columns.current') },
  { key: 'source', label: t('admin.upstreamConfigs.keyPlatforms.columns.source') },
  { key: 'bound_account_count', label: t('admin.upstreamConfigs.keyPlatforms.columns.bindings') },
  { key: 'status', label: t('admin.upstreamConfigs.keyPlatforms.columns.status') },
  { key: 'base_url', label: t('admin.upstreamConfigs.keyPlatforms.columns.baseUrl') }
])

const imagePricingColumns = computed<Column[]>(() => [
  { key: 'key', label: t('admin.upstreamConfigs.keyManagement.columns.key') },
  { key: 'group', label: t('admin.upstreamConfigs.keyManagement.columns.group') },
  { key: 'final_cost', label: t('admin.upstreamConfigs.keyManagement.columns.finalCost') },
  { key: 'pricing_status', label: t('admin.upstreamConfigs.keyManagement.columns.status') }
])

const imagePriceTiers = [
  { key: 'final_cost_1k' as const, label: '1K' },
  { key: 'final_cost_2k' as const, label: '2K' },
  { key: 'final_cost_4k' as const, label: '4K' },
  { key: 'final_cost_8k' as const, label: '8K' }
]

const imagePricingFilterOptions = computed<SelectOption[]>(() => [
  { value: 'supported', label: t('admin.upstreamConfigs.keyManagement.filters.supported') },
  { value: 'all', label: t('admin.upstreamConfigs.keyManagement.filters.all') },
  { value: 'issues', label: t('admin.upstreamConfigs.keyManagement.filters.issues') }
])

const imagePricingKeyCount = computed(() =>
  keyPlatformKeys.value.filter((key) => key.image_pricing?.supported).length
)

const pendingCredentialCount = computed(() =>
  keyPlatformKeys.value.filter((key) => key.credential_status === 'missing' || key.credential_status === 'rotation_required').length
)

const keyCredentialErrorLabels: Record<string, string> = {
  INVALID_UPSTREAM_KEY_CREDENTIAL: 'invalid',
  UPSTREAM_KEY_CREDENTIAL_REJECTED: 'rejected',
  UPSTREAM_KEY_CREDENTIAL_RATE_UNAVAILABLE: 'rateUnavailable',
  UPSTREAM_KEY_CREDENTIAL_NOT_OBSERVED: 'notObserved',
  UPSTREAM_KEY_CREDENTIAL_INVALID: 'invalid',
  UPSTREAM_KEY_CREDENTIAL_VERIFY_FAILED: 'verificationFailed'
}

const filteredImagePricingKeys = computed(() => {
  const query = keyManagementSearch.value.toLocaleLowerCase()
  return keyPlatformKeys.value.filter((key) => {
    const pricing = key.image_pricing
    if (imagePricingFilter.value === 'supported' && !pricing?.supported) return false
    if (imagePricingFilter.value === 'issues') {
      const hasIssue = !pricing || pricing.stale || pricing.status === 'partial' || pricing.status === 'unavailable'
      if (!hasIssue) return false
    }
    if (!query) return true
    return [key.name, key.upstream_group_name, key.key_status?.suffix, key.upstream_group_id?.toString()]
      .some((value) => value?.toLocaleLowerCase().includes(query))
  })
})

const keyPlatformOptions = computed<SelectOption[]>(() =>
  (['openai', 'anthropic', 'gemini', 'antigravity', 'grok', 'kimi', 'zhipu', 'deepseek'] as UpstreamKeyPlatform[]).map((platform) => ({
    value: platform,
    label: keyPlatformLabel(platform)
  }))
)

const keyPlatformSaving = computed(() => updatingKeyPlatformIds.value.size > 0)

const toggleableColumns = computed(() =>
  allColumns.value.filter((column) => !ALWAYS_VISIBLE_COLUMNS.has(column.key))
)
const hiddenColumns = reactive<Set<string>>(new Set())
const showColumnDropdown = ref(false)
const columnDropdownRef = ref<HTMLElement | null>(null)

const getValidHiddenColumnKeys = () =>
  new Set(toggleableColumns.value.map((column) => column.key))

const orderedHiddenColumnKeys = () => {
  const validKeys = getValidHiddenColumnKeys()
  return allColumns.value
    .map((column) => column.key)
    .filter((key) => validKeys.has(key) && hiddenColumns.has(key))
}

const saveColumnsToStorage = () => {
  try {
    localStorage.setItem(HIDDEN_COLUMNS_KEY, JSON.stringify(orderedHiddenColumnKeys()))
    localStorage.setItem(HIDDEN_COLUMNS_VERSION_KEY, HIDDEN_COLUMNS_CURRENT_VERSION)
  } catch (error) {
    console.error('Failed to save upstream config column settings:', error)
  }
}

const saveSortToStorage = () => {
  if (typeof window === 'undefined') return
  try {
    localStorage.setItem(SORT_STORAGE_KEY, JSON.stringify({
      key: sortColumn.value,
      order: sortOrder.value
    }))
  } catch (error) {
    console.error('Failed to save upstream config sort settings:', error)
  }
}

const resetSortToDefault = (reload: boolean) => {
  sortColumn.value = DEFAULT_SORT_COLUMN
  sortOrder.value = DEFAULT_SORT_ORDER
  saveSortToStorage()
  if (reload) reloadFromFirstPage()
}

const ensureVisibleSortColumn = (reload: boolean) => {
  if (!hiddenColumns.has(sortColumn.value)) return
  resetSortToDefault(reload)
}

const loadSavedColumns = () => {
  hiddenColumns.clear()
  const validKeys = getValidHiddenColumnKeys()
  let shouldUseDefaults = false

  try {
    const saved = localStorage.getItem(HIDDEN_COLUMNS_KEY)
    const savedVersion = localStorage.getItem(HIDDEN_COLUMNS_VERSION_KEY)

    if (!saved) {
      shouldUseDefaults = true
    } else {
      const parsed: unknown = JSON.parse(saved)
      if (!Array.isArray(parsed)) {
        shouldUseDefaults = true
      } else {
        parsed
          .filter((key): key is string => typeof key === 'string' && validKeys.has(key))
          .forEach((key) => hiddenColumns.add(key))

        if (savedVersion !== HIDDEN_COLUMNS_CURRENT_VERSION) {
          DEFAULT_HIDDEN_COLUMNS.forEach((key) => {
            if (validKeys.has(key)) hiddenColumns.add(key)
          })
        }
      }
    }
  } catch (error) {
    console.error('Failed to load upstream config column settings:', error)
    shouldUseDefaults = true
  }

  if (shouldUseDefaults) {
    hiddenColumns.clear()
    DEFAULT_HIDDEN_COLUMNS.forEach((key) => {
      if (validKeys.has(key)) hiddenColumns.add(key)
    })
  }

  saveColumnsToStorage()
}

const isColumnVisible = (key: string) => !hiddenColumns.has(key)

const toggleColumn = (key: string) => {
  if (!getValidHiddenColumnKeys().has(key)) return

  if (hiddenColumns.has(key)) {
    hiddenColumns.delete(key)
  } else {
    hiddenColumns.add(key)
  }
  saveColumnsToStorage()
  ensureVisibleSortColumn(true)
}

const columns = computed<Column[]>(() =>
  allColumns.value.filter(
    (column) => ALWAYS_VISIBLE_COLUMNS.has(column.key) || !hiddenColumns.has(column.key)
  )
)

if (typeof window !== 'undefined') {
  loadSavedColumns()
  ensureVisibleSortColumn(false)
}

const upstreamProviders: UpstreamProvider[] = ['sub2api', 'kedaya', 'newapi', 'other']
const providerOptions = computed<SelectOption[]>(() => upstreamProviders.map((value) => ({ value, label: providerLabel(value) })))
const providerFilterOptions = computed<SelectOption[]>(() => [
  { value: '', label: t('admin.upstreamConfigs.filters.allProviders') },
  ...providerOptions.value
])
const canConvertToKedaya = computed(() => editing.value?.provider === 'sub2api'
  && editing.value.site_url.trim().replace(/\/+$/, '') === KEDAYA_SITE_URL)
const providerEditOptions = computed(() => providerOptions.value.filter(({ value }) =>
  !editing.value || value === editing.value.provider ||
  (editing.value.provider !== 'kedaya' && (value !== 'kedaya' || canConvertToKedaya.value))
))
const kedayaLoginStatus = computed(() =>
  editing.value?.provider === 'kedaya' || canConvertToKedaya.value ? editing.value?.credentials_status || {} : {}
)
const kedayaHasSavedJWT = computed(() => Boolean(kedayaLoginStatus.value.has_access_token || kedayaLoginStatus.value.has_refresh_token))

const authModeOptions = computed<SelectOption[]>(() => {
  return form.provider === 'newapi' ? [
      { value: 'user_login', label: t('admin.upstreamConfigs.authModes.userLogin') },
      { value: 'cookie', label: t('admin.upstreamConfigs.authModes.cookie') },
      { value: 'access_token', label: t('admin.upstreamConfigs.authModes.accessToken') }
    ]
  : [
      { value: 'user_login', label: t('admin.upstreamConfigs.authModes.userLogin') },
      { value: 'manual_jwt', label: t('admin.upstreamConfigs.authModes.manualJwt') }
    ]
})

watch(() => form.provider, (value) => {
  if (value === 'newapi' && !['user_login', 'cookie', 'access_token'].includes(form.auth_mode)) {
    form.auth_mode = 'user_login'
  } else if (value === 'sub2api' && !['user_login', 'manual_jwt'].includes(form.auth_mode)) {
    form.auth_mode = 'user_login'
  }
})

function changeProvider(value: string | number | boolean | null) {
  if (value === form.provider || !providerEditOptions.value.some((option) => option.value === value)) return
  form.provider = value as UpstreamProvider
  form.kedaya_password = ''
  if (value === 'kedaya') {
    form.auth_mode = editing.value?.auth_mode === 'user_login' ? 'user_login' : 'manual_jwt'
  }
}

const operationConfigOptions = computed<SelectOption[]>(() =>
  operationConfigs.value.map((item) => ({ value: item.id, label: item.name }))
)

const rateKeyOptions = computed<SelectOption[]>(() =>
  rateTrendKeys.value.map((key) => ({
    value: key.key_id,
    label: `${key.status === 'deleted' || key.deleted_at ? `${t('admin.upstreamConfigs.rateTrend.deletedKey')} ` : ''}${key.name || t('admin.upstreamConfigs.rateTrend.unnamedKey')} · #${key.key_id}${key.remote_key_id ? ` / remote #${key.remote_key_id}` : ''} · ${formatRateValue(key.current_rate)}`
  }))
)

const parsedTokenResult = computed(() => parseUpstreamTokenPaste(tokenPaste.value))

const accessTokenCandidates = computed(() => [
  ...parsedTokenResult.value.accessCandidates,
  ...parsedTokenResult.value.unknownCandidates
])

const hasParsedTokenCandidates = computed(() =>
  accessTokenCandidates.value.length > 0 || parsedTokenResult.value.refreshCandidates.length > 0
)

const selectedAccessTokenMeta = computed(() =>
  accessTokenCandidates.value.find((candidate) => candidate.id === selectedAccessTokenId.value) || null
)

const canApplyTokenCandidates = computed(() =>
  Boolean(selectedAccessTokenId.value || selectedRefreshTokenId.value)
)

onMounted(() => {
  loadConfigs()
  loadProxies()
  loadCostGroups()
  loadSettings(true)
  document.addEventListener('click', handleClickOutside)
})

async function loadCostGroups() {
  try {
    costGroups.value = await adminAPI.groups.getAllIncludingInactive()
  } catch {
    costGroups.value = []
  }
}

function groupTypeLabel(isExclusive: unknown) {
  return isExclusive
    ? t('admin.upstreamConfigs.settings.exclusive')
    : t('admin.upstreamConfigs.settings.public')
}

onUnmounted(() => {
  if (searchTimeout) clearTimeout(searchTimeout)
  document.removeEventListener('click', handleClickOutside)
  keyCredentialStepUp.onCancel()
  keyCredentialAbort.abort()
})

function handleClickOutside(event: MouseEvent) {
  const target = event.target as Node
  if (columnDropdownRef.value && !columnDropdownRef.value.contains(target)) {
    showColumnDropdown.value = false
  }
}

async function loadConfigs() {
  const generation = ++configsRequestGeneration
  loading.value = true
  try {
    const queryID = typeof route.query.upstream_config_id === 'string' && /^\d+$/.test(route.query.upstream_config_id)
      ? Number(route.query.upstream_config_id)
      : undefined
    if (queryID) {
      const config = await upstreamAPI.getById(queryID)
      if (generation !== configsRequestGeneration) return
      configs.value = [config]
      pagination.total = 1
      return
    }
    const res = await upstreamAPI.list(pagination.page, pagination.page_size, {
      provider: provider.value,
      search: search.value.trim(),
      sort_by: SORTABLE_COLUMN_TO_API[sortColumn.value],
      sort_order: sortOrder.value
    })
    if (generation !== configsRequestGeneration) return
    configs.value = res.items || []
    pagination.total = res.total || 0
    pagination.page = res.page || pagination.page
    pagination.page_size = res.page_size || pagination.page_size
  } catch (error: any) {
    if (generation === configsRequestGeneration) {
      appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.loadFailed')))
    }
  } finally {
    if (generation === configsRequestGeneration) loading.value = false
  }
}

async function handleSchedulingChange(item: UpstreamConfig, enabled: boolean) {
  if (schedulingUpdatingIds.has(item.id) || item.scheduling_enabled === enabled) return

  schedulingUpdatingIds.add(item.id)
  const previous = item.scheduling_enabled !== false
  item.scheduling_enabled = enabled
  try {
    const updated = await upstreamAPI.updateScheduling(item.id, enabled)
    item.scheduling_enabled = updated.scheduling_enabled
    appStore.showSuccess(t(enabled
      ? 'admin.upstreamConfigs.messages.schedulingEnabled'
      : 'admin.upstreamConfigs.messages.schedulingDisabled'))
  } catch (error: any) {
    item.scheduling_enabled = previous
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.schedulingUpdateFailed')))
  } finally {
    schedulingUpdatingIds.delete(item.id)
  }
}

async function loadProxies() {
  loadingProxies.value = true
  try {
    proxies.value = filterRealProxies(await adminAPI.proxies.getAllWithCount())
  } catch (error: any) {
    proxies.value = []
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.loadProxiesFailed')))
  } finally {
    loadingProxies.value = false
  }
}

function debouncedReload() {
  if (searchTimeout) clearTimeout(searchTimeout)
  searchTimeout = setTimeout(() => reloadFromFirstPage(), 300)
}

function reloadFromFirstPage() {
  pagination.page = 1
  loadConfigs()
}

function handleSort(key: string, order: UpstreamConfigSortOrder) {
  if (!SORTABLE_COLUMN_KEYS.has(key as UpstreamConfigSortColumn)) {
    resetSortToDefault(true)
    return
  }
  const normalizedKey = normalizeSortColumn(key)
  const normalizedOrder = normalizeSortOrder(order)
  sortColumn.value = normalizedKey
  sortOrder.value = normalizedOrder
  saveSortToStorage()
  reloadFromFirstPage()
}

function handlePageChange(page: number) {
  pagination.page = page
  loadConfigs()
}

function handlePageSizeChange(pageSize: number) {
  pagination.page_size = pageSize
  pagination.page = 1
  loadConfigs()
}

function resetForm() {
  Object.assign(form, {
    name: '',
    provider: 'sub2api',
    site_url: '',
    api_url: '',
    auth_mode: 'user_login',
    proxy_id: null,
    email: '',
    username: '',
    password: '',
    kedaya_password: '',
    cookie: '',
    newapi_access_token: '',
    newapi_user_id: '',
    access_token: '',
    refresh_token: '',
    recharge_rate: 1,
    balance_to_cny_rate: null as number | null,
    concurrency_mode: 'auto' as 'auto' | 'override',
    scheduler_concurrency_override: 100 as number | null
  })
}

function openCreate() {
  editing.value = null
  adaptiveConcurrency.value = readAdaptiveConcurrency()
  resetForm()
  dialogOpen.value = true
}

function openEdit(item: UpstreamConfig) {
  editing.value = item
  adaptiveConcurrency.value = readAdaptiveConcurrency(item.extra)
  Object.assign(form, {
    name: item.name,
    provider: item.provider,
    site_url: item.site_url,
    api_url: item.api_url ?? '',
    auth_mode: item.auth_mode,
    proxy_id: item.proxy_id ?? null,
    email: '',
    username: '',
    password: '',
    kedaya_password: '',
    cookie: '',
    newapi_access_token: '',
    newapi_user_id: '',
    access_token: '',
    refresh_token: '',
    recharge_rate: item.recharge_rate || 1,
    balance_to_cny_rate: item.balance_to_cny_rate ?? null,
    concurrency_mode: item.scheduler_concurrency?.override != null ? 'override' : 'auto',
    scheduler_concurrency_override: item.scheduler_concurrency?.override ?? item.scheduler_concurrency?.limit ?? 100
  })
  dialogOpen.value = true
}

function handleDialogClose() {
  if (saving.value) return
  form.kedaya_password = ''
  dialogOpen.value = false
}

function openTokenAssistant() {
  tokenAssistantOpen.value = true
  tokenPaste.value = ''
  selectedAccessTokenId.value = ''
  selectedRefreshTokenId.value = ''
}

function closeTokenAssistant() {
  tokenAssistantOpen.value = false
  tokenPaste.value = ''
  selectedAccessTokenId.value = ''
  selectedRefreshTokenId.value = ''
}

function openUpstreamLogin() {
  const url = buildUpstreamLoginURL()
  if (!url) {
    appStore.showError(t('admin.upstreamConfigs.tokenAssistant.invalidBaseUrl'))
    return
  }
  window.open(url, '_blank', 'noopener,noreferrer')
}

function buildUpstreamLoginURL(): string | null {
  try {
    const url = new URL(form.provider === 'kedaya' ? KEDAYA_SITE_URL : form.site_url.trim())
    if (!['http:', 'https:'].includes(url.protocol)) return null
    url.pathname = '/login'
    url.search = ''
    url.hash = ''
    return url.toString()
  } catch {
    return null
  }
}

function openUpstreamDashboard(item: UpstreamConfig) {
  const url = buildUpstreamDashboardURL(item)
  if (!url) {
    appStore.showError(t('admin.upstreamConfigs.messages.invalidDashboardUrl'))
    return
  }
  window.open(url, '_blank', 'noopener,noreferrer')
}

function canOpenUpstreamDashboard(item: UpstreamConfig): boolean {
  return item.provider !== 'other' && Boolean(buildUpstreamDashboardURL(item))
}

function buildUpstreamDashboardURL(item: UpstreamConfig): string | null {
  try {
    const url = new URL((item.site_url || '').trim())
    if (!['http:', 'https:'].includes(url.protocol)) return null
    url.pathname = '/dashboard'
    url.hash = ''
    url.search = ''
    return url.toString()
  } catch {
    return null
  }
}

function syncTokenSelections() {
  selectedAccessTokenId.value = syncCandidateSelection(
    selectedAccessTokenId.value,
    accessTokenCandidates.value
  )
  selectedRefreshTokenId.value = syncCandidateSelection(
    selectedRefreshTokenId.value,
    parsedTokenResult.value.refreshCandidates
  )
}

function syncCandidateSelection(current: string, candidates: ParsedTokenCandidate[]): string {
  if (current && candidates.some((candidate) => candidate.id === current)) return current
  return candidates.length === 1 ? candidates[0].id : ''
}

function applyTokenCandidates() {
  const access = accessTokenCandidates.value.find((candidate) => candidate.id === selectedAccessTokenId.value)
  const refresh = parsedTokenResult.value.refreshCandidates.find((candidate) => candidate.id === selectedRefreshTokenId.value)
  if (!access && !refresh) {
    appStore.showError(t('admin.upstreamConfigs.tokenAssistant.noSelection'))
    return
  }
  if (access) form.access_token = access.value
  if (refresh) form.refresh_token = refresh.value
  appStore.showSuccess(t('admin.upstreamConfigs.tokenAssistant.applied'))
  closeTokenAssistant()
}

async function saveConfig() {
  if (saving.value) return
  const validationError = validateFormBeforeSave()
  if (validationError) {
    appStore.showError(validationError)
    return
  }
  saving.value = true
  try {
    const credentials: Record<string, string> = {}
    if (isSub2APIProvider(form.provider) && form.auth_mode === 'user_login') {
      if (form.email) credentials.sub2api_login_email = form.email
      if (form.provider === 'sub2api' && form.password) credentials.sub2api_login_password = form.password
    }
    if (isSub2APIProvider(form.provider) && form.auth_mode === 'manual_jwt') {
      if (form.access_token) credentials.sub2api_access_token = form.access_token
      if (form.refresh_token) credentials.sub2api_refresh_token = form.refresh_token
    }
    if (form.provider === 'newapi' && form.auth_mode === 'user_login') {
      if (form.username) credentials.newapi_login_username = form.username
      if (form.password) credentials.newapi_login_password = form.password
    }
    if (form.provider === 'newapi' && form.auth_mode === 'cookie') {
      if (form.cookie) credentials.newapi_cookie = form.cookie
      if (form.newapi_user_id) credentials.newapi_user_id = form.newapi_user_id
    }
    if (form.provider === 'newapi' && form.auth_mode === 'access_token') {
      if (form.newapi_access_token) credentials.newapi_access_token = form.newapi_access_token
      if (form.newapi_user_id) credentials.newapi_user_id = form.newapi_user_id
    }

    const change = draftSharedLimit.value > 0
      ? adaptiveConcurrencyChange(editing.value?.extra, adaptiveConcurrency.value)
      : undefined
    const payload = {
      ...(change ? { extra: { adaptive_concurrency: change } } : {}),
      name: form.name,
      provider: form.provider,
      site_url: form.provider === 'kedaya' ? KEDAYA_SITE_URL : form.site_url,
      api_url: form.api_url.trim() || null,
      clear_api_url: Boolean(editing.value && !form.api_url.trim()),
      auth_mode: form.provider === 'other' ? 'user_login' : form.auth_mode,
      proxy_id: form.proxy_id,
      clear_proxy: Boolean(editing.value && form.proxy_id === null),
      recharge_rate: form.recharge_rate,
      balance_to_cny_rate: finitePositiveNumber(form.balance_to_cny_rate),
      clear_balance_to_cny_rate: Boolean(editing.value && form.balance_to_cny_rate === null),
      scheduler_concurrency_override: form.concurrency_mode === 'override'
        ? form.scheduler_concurrency_override
        : undefined,
      clear_scheduler_concurrency_override: form.concurrency_mode === 'auto',
      credentials,
      ...(form.provider === 'kedaya' && form.kedaya_password ? { kedaya_password: form.kedaya_password } : {})
    }

    let savedConfig
    if (editing.value) {
      savedConfig = await upstreamAPI.update(editing.value.id, payload)
    } else {
      savedConfig = await upstreamAPI.create(payload)
    }
    operationConfigsLoaded.value = false
    form.kedaya_password = ''
    dialogOpen.value = false
    if (savedConfig && (isSub2APIProvider(savedConfig.provider) || savedConfig.provider === 'newapi')) {
      await syncAfterSave(savedConfig.id)
    } else {
      appStore.showSuccess(editing.value
        ? t('admin.upstreamConfigs.messages.updated')
        : t('admin.upstreamConfigs.messages.created'))
    }
    await loadConfigs()
  } catch (error: any) {
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.saveFailed')))
  } finally {
    saving.value = false
  }
}

function validateFormBeforeSave(): string {
  if (!Number.isFinite(form.recharge_rate) || form.recharge_rate <= 0 || form.recharge_rate > 100) {
    return t('admin.upstreamConfigs.messages.rechargeRateInvalid')
  }
  if (form.balance_to_cny_rate !== null && finitePositiveNumber(form.balance_to_cny_rate) === null) {
    return t('admin.upstreamConfigs.messages.balanceToCnyRateInvalid')
  }
  if (
    form.concurrency_mode === 'override' &&
    (!Number.isInteger(form.scheduler_concurrency_override) ||
      (form.scheduler_concurrency_override ?? 0) < 1 ||
      (form.scheduler_concurrency_override ?? 0) > 1_000_000)
  ) {
    return t('admin.upstreamConfigs.messages.schedulerConcurrencyInvalid')
  }
  if (draftSharedLimit.value > 0 && adaptiveConcurrency.value.enabled &&
      !validAdaptiveStart(adaptiveConcurrency.value.start, draftSharedLimit.value)) {
    return t('admin.upstreamManagement.adaptive.invalidStart', { limit: draftSharedLimit.value })
  }
  const status = editing.value?.credentials_status || {}
  if (form.provider === 'kedaya') {
    if (!form.kedaya_password && !kedayaLoginStatus.value.has_kedaya_password) return t('admin.upstreamConfigs.messages.kedayaPasswordRequired')
    if (form.auth_mode === 'user_login' && !form.email && !kedayaLoginStatus.value.has_login_email) return t('admin.upstreamConfigs.messages.kedayaEmailRequired')
    if (form.auth_mode === 'manual_jwt' && !form.access_token && !form.refresh_token && !kedayaHasSavedJWT.value) return t('admin.upstreamConfigs.messages.kedayaTokenRequired')
    return ''
  }
  if (form.provider !== 'newapi') return ''
  if (form.auth_mode === 'cookie') {
    if (!form.newapi_user_id && !status.has_newapi_user_id) return t('admin.upstreamConfigs.messages.newapiUserIdRequired')
    if (!form.cookie && !status.has_newapi_cookie) return t('admin.upstreamConfigs.messages.newapiCookieRequired')
    return ''
  }
  if (form.auth_mode === 'access_token') {
    if (!form.newapi_access_token && !status.has_newapi_access_token) return t('admin.upstreamConfigs.messages.newapiAccessTokenRequired')
    const enteredToken = form.newapi_access_token.replace(/^Bearer\s+/i, '')
    if (enteredToken && !enteredToken.startsWith('nap_') && !form.newapi_user_id && !status.has_newapi_user_id) {
      return t('admin.upstreamConfigs.messages.newapiUserIdRequired')
    }
    return ''
  }
  if (!form.username && !status.has_newapi_login_username) return t('admin.upstreamConfigs.messages.newapiUsernameRequired')
  if (!form.password && !status.has_newapi_login_password) return t('admin.upstreamConfigs.messages.newapiPasswordRequired')
  return ''
}

async function syncAfterSave(id: number) {
  try {
    const res = await upstreamAPI.syncKeys(id)
    const keys = res.key_count ?? res.keys?.length ?? 0
    const accounts = res.updated_account_count ?? 0
    if (res.result?.status === 'partial') {
      appStore.showError([
        t('admin.upstreamConfigs.messages.savedAndSyncedPartial', { keys, accounts }),
        syncCredentialSummary(res.result)
      ].filter(Boolean).join(' · '))
    } else {
      appStore.showSuccess(t('admin.upstreamConfigs.messages.savedAndSynced', { keys, accounts }))
    }
  } catch (error: any) {
    appStore.showError(t('admin.upstreamConfigs.messages.savedButSyncFailed', {
      error: apiErrorMessage(error, t('admin.upstreamConfigs.messages.syncFailed'))
    }))
  }
}

async function handleTest(item: UpstreamConfig) {
  busyAction.value = { id: item.id, action: 'test' }
  try {
    await upstreamAPI.test(item.id)
    appStore.showSuccess(t('admin.upstreamConfigs.messages.testSuccess'))
    await loadConfigs()
  } catch (error: any) {
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.testFailed')))
  } finally {
    busyAction.value = null
  }
}

async function handleSync(item: UpstreamConfig) {
  busyAction.value = { id: item.id, action: 'sync' }
  try {
    const res = await upstreamAPI.syncKeys(item.id)
    const count = res.keys?.length || 0
    if (res.result?.status === 'partial') {
      appStore.showError([
        t('admin.upstreamConfigs.messages.syncPartial', { count }),
        syncCredentialSummary(res.result)
      ].filter(Boolean).join(' · '))
    } else {
      appStore.showSuccess(t('admin.upstreamConfigs.messages.syncSuccess', { count }))
    }
    await loadConfigs()
  } catch (error: any) {
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.syncFailed')))
  } finally {
    busyAction.value = null
  }
}

function syncCredentialSummary(result: Pick<UpstreamSyncResult, 'credential_missing_count' | 'credential_rotated_count' | 'billing_auth_failed_count'>): string {
  const items = [
    { count: result.credential_missing_count, label: 'credentialMissing' },
    { count: result.credential_rotated_count, label: 'credentialRotated' },
    { count: result.billing_auth_failed_count, label: 'billingAuthFailures' }
  ]
  return items
    .filter(({ count }) => count)
    .map(({ count, label }) => t(`admin.upstreamConfigs.operations.${label}`, { count }))
    .join(' · ')
}

async function handleSyncAll() {
  syncingAll.value = true
  try {
    const res = await upstreamAPI.syncAllKeys()
    const results = res.results || []
    const normalizedStatuses = results.map((item) => item.status || (item.success ? 'succeeded' : 'failed'))
    const success = normalizedStatuses.filter((status) => status === 'succeeded').length
    const partial = normalizedStatuses.filter((status) => status === 'partial').length
    const failed = normalizedStatuses.filter((status) => status !== 'succeeded' && status !== 'partial').length
    const keys = results.reduce((sum, item) => sum + (item.key_count || 0), 0)
    if (failed > 0 || partial > 0) {
      appStore.showError(t('admin.upstreamConfigs.messages.syncAllPartial', { success, partial, failed, keys }))
    } else {
      appStore.showSuccess(t('admin.upstreamConfigs.messages.syncAllSuccess', { success, keys }))
    }
    const runId = res.run_id || results.find((item) => item.run_id)?.run_id
    if (runId) {
      await openSyncRunFromBatch(runId, results)
    }
    await loadConfigs()
  } catch (error: any) {
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.syncAllFailed')))
  } finally {
    syncingAll.value = false
  }
}

const operationsDrawerTitle = computed(() => {
  if (operationsDrawerMode.value === 'syncRuns') return t('admin.upstreamConfigs.operations.syncRunsTitle')
  if (operationsDrawerMode.value === 'events') return t('admin.upstreamConfigs.operations.eventsTitle')
  if (operationsDrawerMode.value === 'trend') return t('admin.upstreamConfigs.operations.trendTitle')
  if (operationsDrawerMode.value === 'rateTrend') return t('admin.upstreamConfigs.operations.rateTrendTitle')
  if (operationsDrawerMode.value === 'settings') return t('admin.upstreamConfigs.operations.settingsTitle')
  return ''
})

const operationsDrawerSubtitle = computed(() => {
  if (operationsDrawerMode.value === 'syncRuns' && selectedSyncRun.value) {
    return t('admin.upstreamConfigs.operations.runSubtitle', { id: selectedSyncRun.value.id })
  }
  if (operationsDrawerMode.value !== 'events' && operationsDrawerMode.value !== 'trend' && operationsDrawerMode.value !== 'rateTrend') return ''
  const config = operationConfigs.value.find((item) => item.id === selectedOperationsConfigId.value)
  return config?.name || ''
})

const operationsDialogWidth = computed<'normal' | 'wide' | 'extra-wide'>(() => {
  if (operationsDrawerMode.value === 'events') return 'wide'
  if (operationsDrawerMode.value === 'settings') return 'normal'
  return 'extra-wide'
})

const trendTotals = computed(() => {
  const points = usageTrend.value?.points || []
  return points.reduce((total, point) => ({
    upstreamCost: total.upstreamCost + point.upstream_cost,
    billedCost: total.billedCost + point.billed_cost,
    grossProfit: total.grossProfit + point.gross_profit
  }), { upstreamCost: 0, billedCost: 0, grossProfit: 0 })
})

const trendRequests = computed(() =>
  (usageTrend.value?.points || []).reduce((sum, point) => sum + point.requests, 0).toLocaleString()
)

const trendCosts = computed<UpstreamCostTotals | null>(() => {
  const points = usageTrend.value?.points ?? []
  const first = points.find(point => point.costs)?.costs
  if (!first) return null
  const totals: UpstreamCostTotals = {
    reports_enabled: first.reports_enabled,
    coverage_started_at: first.coverage_started_at,
    business_revenue: 0,
    business_cost: 0,
    business_retry_cost: 0,
    operational_cost: 0,
    total_cost: 0,
    operational_attempts: 0,
    quota_only_count: 0,
    unattributed_count: 0,
    profit_after_operations: 0
  }
  for (const { costs } of points) {
    if (!costs) continue
    totals.business_revenue += costs.business_revenue
    totals.business_cost += costs.business_cost
    totals.business_retry_cost += costs.business_retry_cost
    totals.operational_cost += costs.operational_cost
    totals.total_cost += costs.total_cost
    totals.operational_attempts += costs.operational_attempts
    totals.quota_only_count += costs.quota_only_count
    totals.unattributed_count += costs.unattributed_count
  }
  totals.profit_after_operations = totals.business_revenue - totals.total_cost
  return totals
})

function ensureSelectedOperationsConfig() {
  if (!operationConfigs.value.some((item) => item.id === selectedOperationsConfigId.value)) {
    selectedOperationsConfigId.value = operationConfigs.value[0]?.id || null
  }
}

async function ensureOperationConfigs() {
  if (operationConfigsLoaded.value) return
  const byId = new Map<number, UpstreamConfig>()
  const pageSize = 200
  let page = 1
  let total = Number.POSITIVE_INFINITY
  while (byId.size < total) {
    const response = await upstreamAPI.list(page, pageSize, {})
    for (const item of response.items || []) byId.set(item.id, item)
    total = response.total || byId.size
    if (!(response.items || []).length || page * pageSize >= total) break
    page += 1
  }
  operationConfigs.value = [...byId.values()]
  operationConfigsLoaded.value = true
  ensureSelectedOperationsConfig()
}

function closeOperationsDrawer() {
  if (operationsDrawerMode.value === 'settings' && settingsSaving.value) return
  for (const mode of Object.keys(operationGeneration) as OperationsDrawerMode[]) {
    operationGeneration[mode] += 1
    operationLoading[mode] = false
  }
  operationsDrawerMode.value = null
  selectedSyncRun.value = null
}

function openActionMenu(config: UpstreamConfig, event: MouseEvent) {
  actionMenu.show = true
  actionMenu.anchorEl = event.currentTarget as HTMLElement
  actionMenu.config = config
}

function closeActionMenu() {
  actionMenu.show = false
  actionMenu.anchorEl = null
  actionMenu.config = null
}

async function openKeyPlatforms(item: UpstreamConfig) {
  keyPlatformsConfig.value = item
  keyManagementTab.value = supportsImagePricingProvider(item.provider) ? 'imagePricing' : 'platforms'
  keyManagementSearch.value = ''
  imagePricingFilter.value = 'supported'
  keyPlatformsDialogOpen.value = true
  await loadKeyPlatforms()
  if (keyPlatformsConfig.value?.id === item.id && pendingCredentialCount.value) {
    keyManagementTab.value = 'platforms'
  }
}

async function loadKeyPlatforms() {
  const config = keyPlatformsConfig.value
  if (!config) return

  const generation = ++keyPlatformsRequestGeneration
  keyPlatformsLoading.value = true
  try {
    const keys = await upstreamAPI.listKeys(config.id)
    if (generation !== keyPlatformsRequestGeneration || !keyPlatformsDialogOpen.value) return
    keyPlatformKeys.value = keys || []
    resetKeyPlatformSelections(keyPlatformKeys.value)
  } catch (error: any) {
    if (generation !== keyPlatformsRequestGeneration || !keyPlatformsDialogOpen.value) return
    keyPlatformKeys.value = []
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.keyPlatforms.loadFailed')))
  } finally {
    if (generation === keyPlatformsRequestGeneration) keyPlatformsLoading.value = false
  }
}

function closeKeyPlatformsDialog() {
  if (keyPlatformSaving.value || keyBaseUrlSaving.value || keyCredentialSaving.value) return
  closeKeyCredentialDialog()
  closeKeyBaseURLDialog()
  pendingKeyBaseUrlClear.value = null
  keyPlatformsRequestGeneration += 1
  keyPlatformsLoading.value = false
  keyPlatformsDialogOpen.value = false
  keyPlatformsConfig.value = null
  keyPlatformKeys.value = []
  keyManagementSearch.value = ''
  imagePricingFilter.value = 'supported'
  pendingKeyPlatformConflict.value = null
  resetKeyPlatformSelections([])
}

function keyManagementRowKey(key: UpstreamKey): string | number {
  return key.id > 0 ? key.id : 'remote-' + key.remote_key_id
}

function openKeyCredentialDialog(key: UpstreamKey) {
  if (keyCredentialSaving.value || !isSub2APIProvider(keyPlatformsConfig.value?.provider) || !key.remote_key_id) return
  keyCredentialValue.value = ''
  keyCredentialDialogKey.value = key
}

function closeKeyCredentialDialog() {
  if (keyCredentialSaving.value) return
  keyCredentialDialogKey.value = null
  keyCredentialValue.value = ''
}

async function saveKeyCredential() {
  const config = keyPlatformsConfig.value
  const remoteKeyId = keyCredentialDialogKey.value?.remote_key_id
  let credential = keyCredentialValue.value.trim()
  if (!config || !remoteKeyId || !credential || keyCredentialSaving.value) return

  keyCredentialValue.value = ''
  keyCredentialSaving.value = true
  try {
    const updated = await keyCredentialStepUp.run(() =>
      upstreamAPI.bindKeyCredential(config.id, remoteKeyId, credential, keyCredentialAbort.signal)
    )
    if (keyCredentialAbort.signal.aborted) return
    keyCredentialDialogKey.value = null
    const index = keyPlatformKeys.value.findIndex((key) => key.remote_key_id === remoteKeyId)
    if (index >= 0) keyPlatformKeys.value.splice(index, 1, updated)
    keyPlatformSelections[updated.id] = normalizeKeyPlatform(updated.platform)
    appStore.showSuccess(t('admin.upstreamConfigs.keyManagement.credentials.saved'))
  } catch (error: unknown) {
    if (isStepUpCancelled(error) || keyCredentialAbort.signal.aborted) return
    if (isStepUpBlocked(error)) {
      appStore.showError(t(stepUpBlockReason(error) === 'STEP_UP_ADMIN_API_KEY_FORBIDDEN'
        ? 'stepUp.adminApiKeyForbidden'
        : 'stepUp.notEnabled'))
      return
    }
    const code = extractApiErrorCode(error)
    const label = (code && keyCredentialErrorLabels[code]) || 'failed'
    appStore.showError(t(`admin.upstreamConfigs.keyManagement.credentials.${label}`))
  } finally {
    credential = ''
    keyCredentialSaving.value = false
  }
}

function editKeyBaseURL(key: UpstreamKey) {
  if (!keyPlatformsConfig.value) return
  keyBaseUrlEditingKey.value = key
  keyBaseUrlValue.value = key.base_url || ''
  keyBaseUrlDialogOpen.value = true
}

function closeKeyBaseURLDialog(force = false) {
  if (keyBaseUrlSaving.value && !force) return
  keyBaseUrlDialogOpen.value = false
  keyBaseUrlEditingKey.value = null
  keyBaseUrlValue.value = ''
}

async function saveKeyBaseURL() {
  const config = keyPlatformsConfig.value
  const key = keyBaseUrlEditingKey.value
  const baseURL = keyBaseUrlValue.value.trim()
  if (!config || !key || !baseURL || keyBaseUrlSaving.value) return

  keyBaseUrlSaving.value = true
  try {
    const updated = await upstreamAPI.updateKeyBaseURL(config.id, key.id, {
      base_url: baseURL,
      expected_updated_at: key.updated_at
    })
    Object.assign(key, updated)
    closeKeyBaseURLDialog(true)
    appStore.showSuccess(t('admin.upstreamConfigs.keyPlatforms.updated'))
  } catch (error: any) {
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.keyPlatforms.updateFailed')))
    await loadKeyPlatforms()
  } finally {
    keyBaseUrlSaving.value = false
  }
}

function clearKeyBaseURL(key: UpstreamKey) {
  if (!keyPlatformsConfig.value) return
  pendingKeyBaseUrlClear.value = key
}

function cancelClearKeyBaseURL() {
  pendingKeyBaseUrlClear.value = null
}

async function confirmClearKeyBaseURL() {
  const config = keyPlatformsConfig.value
  const key = pendingKeyBaseUrlClear.value
  pendingKeyBaseUrlClear.value = null
  if (!config || !key || keyBaseUrlSaving.value) return

  keyBaseUrlSaving.value = true
  try {
    const updated = await upstreamAPI.updateKeyBaseURL(config.id, key.id, {
      clear_base_url: true,
      expected_updated_at: key.updated_at
    })
    Object.assign(key, updated)
    appStore.showSuccess(t('admin.upstreamConfigs.keyPlatforms.updated'))
  } catch (error: any) {
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.keyPlatforms.updateFailed')))
    await loadKeyPlatforms()
  } finally {
    keyBaseUrlSaving.value = false
  }
}

function keyManagementTabClass(tab: KeyManagementTab): string {
  const base = 'inline-flex min-h-8 items-center gap-1.5 rounded px-3 py-1.5 text-sm font-medium transition-colors'
  return keyManagementTab.value === tab
    ? `${base} bg-white text-primary-700 shadow-sm dark:bg-dark-700 dark:text-primary-300`
    : `${base} text-gray-500 hover:text-gray-900 dark:text-dark-300 dark:hover:text-gray-100`
}

function formatImageCost(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return t('admin.upstreamConfigs.keyManagement.imagePricing.upstreamDefault')
  }
  return `$${value.toFixed(4)}`
}

function imagePricingStatusLabel(pricing?: UpstreamKeyImagePricing): string {
  if (!pricing) return t('admin.upstreamConfigs.keyManagement.status.unavailable')
  if (pricing.stale) return t('admin.upstreamConfigs.keyManagement.status.stale')
  return t(`admin.upstreamConfigs.keyManagement.status.${pricing.status}`)
}

function imagePricingStatusClass(pricing?: UpstreamKeyImagePricing): string {
  const base = 'inline-flex rounded px-2 py-1 text-xs font-medium'
  if (pricing?.stale || pricing?.status === 'partial') {
    return `${base} bg-amber-50 text-amber-700 dark:bg-amber-900/20 dark:text-amber-300`
  }
  if (pricing?.status === 'available') {
    return `${base} bg-emerald-50 text-emerald-700 dark:bg-emerald-900/20 dark:text-emerald-300`
  }
  if (pricing?.status === 'disabled') {
    return `${base} bg-gray-100 text-gray-600 dark:bg-dark-700 dark:text-dark-300`
  }
  return `${base} bg-red-50 text-red-700 dark:bg-red-900/20 dark:text-red-300`
}

function resetKeyPlatformSelections(keys: UpstreamKey[]) {
  for (const key of Object.keys(keyPlatformSelections)) delete keyPlatformSelections[Number(key)]
  for (const key of keys) keyPlatformSelections[key.id] = normalizeKeyPlatform(key.platform)
}

function normalizeKeyPlatform(value: unknown): UpstreamKeyPlatform | null {
  const normalized = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return ['openai', 'anthropic', 'gemini', 'antigravity', 'grok', 'kimi', 'zhipu', 'deepseek'].includes(normalized)
    ? normalized as UpstreamKeyPlatform
    : null
}

const platformEvidenceReasonKeys = new Set([
  'group_explicit_platform',
  'pricing_unique_evidence',
  'pricing_multiple_platforms',
  'group_exists_without_pricing_binding',
  'pricing_records_without_platform_evidence',
  'pricing_group_name_ambiguous',
  'pricing_unavailable',
  'pricing_response_invalid',
  'owner_unrecognized',
  'model_unrecognized',
  'group_not_in_user_groups',
  'group_platform_unrecognized'
])

const platformEvidenceMatchModeKeys = new Set(['exact', 'normalized', 'normalized_name'])

function keyPlatformEvidence(key: UpstreamKey): UpstreamPlatformEvidence | null {
  const extra = key.extra
  if (!extra || typeof extra !== 'object') return null
  for (const field of ['newapi_platform_evidence', 'upstream_platform_evidence'] as const) {
    const evidence = extra[field]
    if (evidence && typeof evidence === 'object' && !Array.isArray(evidence)) {
      return evidence
    }
  }
  return null
}

function evidenceString(key: UpstreamKey, field: keyof UpstreamPlatformEvidence): string {
  const value = keyPlatformEvidence(key)?.[field]
  return typeof value === 'string' ? value.trim() : ''
}

function keyPlatformEvidenceReason(key: UpstreamKey): string {
  return evidenceString(key, 'reason')
}

function keyPlatformEvidenceGroup(key: UpstreamKey): string {
  return evidenceString(key, 'group_raw_name')
}

function keyPlatformEvidenceReasonLabel(key: UpstreamKey): string {
  const reason = keyPlatformEvidenceReason(key)
  return platformEvidenceReasonKeys.has(reason)
    ? t(`admin.upstreamConfigs.keyPlatforms.diagnostics.reasons.${reason}`)
    : reason || t('admin.upstreamConfigs.keyPlatforms.diagnostics.unknownReason')
}

function keyPlatformEvidenceMatchMode(key: UpstreamKey): string {
  return evidenceString(key, 'group_match_mode')
}

function keyPlatformEvidenceMatchModeLabel(key: UpstreamKey): string {
  const mode = keyPlatformEvidenceMatchMode(key)
  return platformEvidenceMatchModeKeys.has(mode)
    ? t(`admin.upstreamConfigs.keyPlatforms.diagnostics.matchModes.${mode}`)
    : mode || t('admin.upstreamConfigs.keyPlatforms.diagnostics.unknownMatchMode')
}

function keyPlatformEvidencePricingCount(key: UpstreamKey): number | null {
  const evidence = keyPlatformEvidence(key)
  if (!evidence) return null
  const value = evidence.matched_pricing_records ??
    evidence.pricing_match_count ??
    evidence.matched_pricing_count ??
    evidence.pricing_records
  const count = typeof value === 'number' ? value : Number(value)
  return Number.isFinite(count) && count >= 0 ? Math.trunc(count) : null
}

function keyPlatformEvidenceModels(key: UpstreamKey): string[] {
  const value: unknown = keyPlatformEvidence(key)?.matched_models
  const values = Array.isArray(value)
    ? value
    : typeof value === 'string'
      ? value.split(',')
      : []
  return values
    .filter((model: unknown): model is string => typeof model === 'string')
    .map((model) => model.trim())
    .filter(Boolean)
    .slice(0, 5)
}

function keyPlatformEvidenceHasDiagnostics(key: UpstreamKey): boolean {
  return Boolean(
    keyPlatformEvidenceReason(key) ||
    keyPlatformEvidenceMatchMode(key) ||
    keyPlatformEvidencePricingCount(key) !== null ||
    keyPlatformEvidenceModels(key).length
  )
}

function keyPlatformEvidenceDiagnosticTitle(key: UpstreamKey): string {
  const lines: string[] = []
  const group = keyPlatformEvidenceGroup(key)
  const reason = keyPlatformEvidenceReason(key)
  const matchMode = keyPlatformEvidenceMatchMode(key)
  const pricingCount = keyPlatformEvidencePricingCount(key)
  const models = keyPlatformEvidenceModels(key)
  if (group) lines.push(`${t('admin.upstreamConfigs.keyPlatforms.diagnostics.group')}: ${group}`)
  if (reason) lines.push(`${t('admin.upstreamConfigs.keyPlatforms.diagnostics.reason')}: ${keyPlatformEvidenceReasonLabel(key)}`)
  if (matchMode) lines.push(`${t('admin.upstreamConfigs.keyPlatforms.diagnostics.matchMode')}: ${keyPlatformEvidenceMatchModeLabel(key)}`)
  if (pricingCount !== null) lines.push(`${t('admin.upstreamConfigs.keyPlatforms.diagnostics.pricingMatches')}: ${pricingCount}`)
  if (models.length) lines.push(`${t('admin.upstreamConfigs.keyPlatforms.diagnostics.models')}: ${models.join(', ')}`)
  return lines.join('\n')
}

function unsupportedDetectedPlatform(key: UpstreamKey): string | null {
  const direct = typeof key.detected_platform === 'string' ? key.detected_platform.trim() : ''
  if (direct && !normalizeKeyPlatform(direct)) return direct
  const evidence = keyPlatformEvidence(key)
  if (evidence?.detected_platform && !normalizeKeyPlatform(evidence.detected_platform)) {
    return evidence.detected_platform.trim() || null
  }
  if (String(evidence?.status || '').toLowerCase() === 'unique' && Array.isArray(evidence?.candidates)) {
    const candidate = evidence.candidates.find((value) => value.trim())?.trim() || ''
    if (candidate && !normalizeKeyPlatform(candidate)) return candidate
  }
  return null
}

function keyPlatformSelection(key: UpstreamKey): UpstreamKeyPlatform | null {
  return keyPlatformSelections[key.id] ?? normalizeKeyPlatform(key.platform)
}

function keyPlatformLabel(value: unknown): string {
  const platform = normalizeKeyPlatform(value)
  return platform
    ? t(`admin.upstreamConfigs.keyPlatforms.platforms.${platform}`)
    : t('admin.upstreamConfigs.keyPlatforms.unassignedPlatform')
}

function keyPlatformSourceLabel(source: unknown): string {
  const normalized = typeof source === 'string' ? source.trim().toLowerCase() : ''
  const knownSources = new Set(['manual', 'auto', 'legacy', 'unassigned'])
  return knownSources.has(normalized)
    ? t(`admin.upstreamConfigs.keyPlatforms.sources.${normalized}`)
    : t('admin.upstreamConfigs.keyPlatforms.sources.unknown')
}

function normalizedBoundAccountCount(value: unknown): number {
  const count = typeof value === 'number' ? value : Number(value)
  return Number.isFinite(count) && count > 0 ? Math.trunc(count) : 0
}

function keyPlatformStatus(key: UpstreamKey): 'legacy' | 'detected' | 'unresolved' | 'ambiguous' | 'conflict' | 'unassigned' | 'unknown' {
  const status = String(key.platform_detection_status || '').trim().toLowerCase()
  if (status === 'legacy' || status === 'detected' || status === 'unresolved' || status === 'ambiguous' || status === 'conflict') {
    return status
  }
  if (!normalizeKeyPlatform(key.platform)) return 'unassigned'
  return 'unknown'
}

function keyPlatformStatusLabel(key: UpstreamKey): string {
  return t(`admin.upstreamConfigs.keyPlatforms.status.${keyPlatformStatus(key)}`)
}

function keyPlatformStatusClass(key: UpstreamKey): string {
  const base = 'inline-flex rounded-full px-2.5 py-1 text-xs font-medium'
  const status = keyPlatformStatus(key)
  if (status === 'conflict') return `${base} bg-red-50 text-red-700 dark:bg-red-900/20 dark:text-red-300`
  if (status === 'ambiguous' || status === 'unresolved' || status === 'unassigned') {
    return `${base} bg-amber-50 text-amber-700 dark:bg-amber-900/20 dark:text-amber-300`
  }
  if (status === 'detected') return `${base} bg-emerald-50 text-emerald-700 dark:bg-emerald-900/20 dark:text-emerald-300`
  return `${base} bg-gray-100 text-gray-600 dark:bg-dark-700 dark:text-dark-300`
}

function isKeyPlatformUpdating(keyId: number): boolean {
  return updatingKeyPlatformIds.value.has(keyId)
}

function setKeyPlatformUpdating(keyId: number, updating: boolean) {
  const next = new Set(updatingKeyPlatformIds.value)
  if (updating) next.add(keyId)
  else next.delete(keyId)
  updatingKeyPlatformIds.value = next
}

async function handleKeyPlatformChange(key: UpstreamKey, value: string | number | boolean | null) {
  const platform = normalizeKeyPlatform(value)
  if (!platform || isKeyPlatformUpdating(key.id)) {
    keyPlatformSelections[key.id] = normalizeKeyPlatform(key.platform)
    return
  }
  if (platform === normalizeKeyPlatform(key.platform)) return
  keyPlatformSelections[key.id] = platform
  await saveKeyPlatform(key, platform, false)
}

async function saveKeyPlatform(key: UpstreamKey, platform: UpstreamKeyPlatform, disableBoundAccounts: boolean) {
  const config = keyPlatformsConfig.value
  if (!config) return
  setKeyPlatformUpdating(key.id, true)
  try {
    const updated = await upstreamAPI.updateKeyPlatform(config.id, key.id, {
      platform,
      expected_updated_at: key.updated_at,
      ...(disableBoundAccounts ? { disable_bound_accounts: true } : {})
    })
    const next = { ...key, ...(updated || {}), platform }
    const index = keyPlatformKeys.value.findIndex((item) => item.id === key.id)
    if (index >= 0) keyPlatformKeys.value.splice(index, 1, next)
    keyPlatformSelections[key.id] = normalizeKeyPlatform(next.platform)
    appStore.showSuccess(t('admin.upstreamConfigs.keyPlatforms.updated'))
  } catch (error: any) {
    const errorCode = extractApiErrorCode(error)
    const errorStatus = error?.status ?? error?.response?.status
    if (!disableBoundAccounts && errorStatus === 409 && errorCode === 'UPSTREAM_KEY_PLATFORM_BOUND_ACCOUNT_CONFLICT') {
      pendingKeyPlatformConflict.value = {
        key,
        platform,
        boundAccountCount: conflictBoundAccountCount(error, key)
      }
      return
    }
    keyPlatformSelections[key.id] = normalizeKeyPlatform(key.platform)
    if (errorStatus === 409 && errorCode === 'UPSTREAM_KEY_PLATFORM_STALE') {
      appStore.showError(t('admin.upstreamConfigs.keyPlatforms.stale'))
      await loadKeyPlatforms()
      return
    }
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.keyPlatforms.updateFailed')))
  } finally {
    setKeyPlatformUpdating(key.id, false)
  }
}

function conflictBoundAccountCount(error: any, key: UpstreamKey): number {
  const metadata = extractApiErrorMetadata(error)
  const data = error?.response?.data
  return normalizedBoundAccountCount(
    metadata?.bound_account_count ??
    data?.metadata?.bound_account_count ??
    data?.details?.bound_account_count ??
    data?.bound_account_count ??
    key.bound_account_count
  )
}

async function confirmKeyPlatformConflict() {
  const pending = pendingKeyPlatformConflict.value
  if (!pending) return
  pendingKeyPlatformConflict.value = null
  await saveKeyPlatform(pending.key, pending.platform, true)
}

function cancelKeyPlatformConflict() {
  const pending = pendingKeyPlatformConflict.value
  if (pending) keyPlatformSelections[pending.key.id] = normalizeKeyPlatform(pending.key.platform)
  pendingKeyPlatformConflict.value = null
}

function requestToken(mode: OperationsDrawerMode) {
  const generation = ++operationGeneration[mode]
  operationLoading[mode] = true
  return generation
}

function requestIsCurrent(mode: OperationsDrawerMode, generation: number) {
  return operationsDrawerMode.value === mode && operationGeneration[mode] === generation
}

function clearOperationContent(mode: 'events' | 'trend' | 'rateTrend') {
  if (mode === 'events') {
    events.value = []
    eventsTotal.value = 0
    incidents.value = []
    balanceHistory.value = []
    balanceHistoryTotal.value = 0
    return
  }
  if (mode === 'trend') {
    usageTrend.value = null
    return
  }
  rateTrendKeys.value = []
  selectedRateKeyId.value = null
  keyRateTrend.value = null
}

function handleOperationsConfigChange(mode: 'events' | 'trend' | 'rateTrend') {
  operationGeneration[mode] += 1
  clearOperationContent(mode)
  if (mode === 'events') loadEventsAndIncidents()
  else if (mode === 'trend') loadTrend()
  else loadRateTrendKeys()
}

async function openSyncRuns() {
  operationsDrawerMode.value = 'syncRuns'
  selectedSyncRun.value = null
  await loadSyncRuns()
}

async function loadSyncRuns() {
  const generation = requestToken('syncRuns')
  try {
    const response = await upstreamAPI.listSyncRuns(50, 0)
    if (!requestIsCurrent('syncRuns', generation)) return
    syncRuns.value = response.items
    syncRunsTotal.value = response.total
  } catch (error: any) {
    if (requestIsCurrent('syncRuns', generation)) {
      appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.loadSyncRunsFailed')))
    }
  } finally {
    if (requestIsCurrent('syncRuns', generation)) operationLoading.syncRuns = false
  }
}

async function loadMoreSyncRuns() {
  const generation = operationGeneration.syncRuns
  const offset = syncRuns.value.length
  operationLoading.syncRuns = true
  try {
    const response = await upstreamAPI.listSyncRuns(50, offset)
    if (!requestIsCurrent('syncRuns', generation) || syncRuns.value.length !== offset) return
    syncRuns.value.push(...response.items)
    syncRunsTotal.value = response.total
  } finally {
    if (requestIsCurrent('syncRuns', generation)) operationLoading.syncRuns = false
  }
}

async function openSyncRunById(runId: number, silent = false) {
  const generation = requestToken('syncRuns')
  try {
    const run = await upstreamAPI.getSyncRun(runId)
    if (requestIsCurrent('syncRuns', generation)) selectedSyncRun.value = run
  } catch (error: any) {
    if (requestIsCurrent('syncRuns', generation) && !silent) {
      appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.loadSyncRunFailed')))
    }
  } finally {
    if (requestIsCurrent('syncRuns', generation)) operationLoading.syncRuns = false
  }
}

async function openSyncRunFromBatch(runId: number, results: UpstreamSyncResult[]) {
  operationsDrawerMode.value = 'syncRuns'
  const generation = requestToken('syncRuns')
  try {
    const run = await upstreamAPI.getSyncRun(runId)
    if (requestIsCurrent('syncRuns', generation)) selectedSyncRun.value = run
  } catch {
    if (requestIsCurrent('syncRuns', generation)) selectedSyncRun.value = syncRunFromBatch(runId, results)
  } finally {
    if (requestIsCurrent('syncRuns', generation)) operationLoading.syncRuns = false
  }
}

function syncRunFromBatch(runId: number, results: UpstreamSyncResult[]): UpstreamSyncRun {
  const normalizedStatuses = results.map((item) => item.status || (item.success ? 'succeeded' : 'failed'))
  const success = normalizedStatuses.filter((status) => status === 'succeeded').length
  const partial = normalizedStatuses.filter((status) => status === 'partial').length
  const failed = results.length - success - partial
  return {
    id: runId,
    trigger: 'manual_batch',
    status: failed || partial ? 'partial' : 'succeeded',
    total_configs: results.length,
    success_configs: success,
    partial_configs: partial,
    failed_configs: failed,
    started_at: new Date().toISOString(),
    finished_at: new Date().toISOString(),
    results: results.map((item, index) => ({
      id: index + 1,
      run_id: runId,
      config_id: item.config_id,
      config_name: item.name,
      provider: item.provider || '',
      status: item.status || (item.success ? 'succeeded' : 'failed'),
      stage: item.stage,
      error_code: item.error_code,
      safe_message: item.error,
      retryable: !!item.retryable,
      remote_key_count: item.key_count,
      persisted_key_count: item.key_count,
      fallback_key_count: item.fallback_key_count || 0,
      unresolved_key_count: item.unresolved_key_count || 0,
      credential_missing_count: item.credential_missing_count,
      credential_rotated_count: item.credential_rotated_count,
      billing_auth_failed_count: item.billing_auth_failed_count,
      model_sync_failed: item.model_sync_failed,
      updated_account_count: item.updated_account_count,
      warnings: item.warnings,
      duration_ms: item.duration_ms || 0,
      started_at: new Date().toISOString(),
      finished_at: new Date().toISOString()
    }))
  }
}

async function openEvents() {
  const generation = ++operationGeneration.events
  operationsDrawerMode.value = 'events'
  clearOperationContent('events')
  await ensureOperationConfigs()
  if (!requestIsCurrent('events', generation)) return
  ensureSelectedOperationsConfig()
  await loadEventsAndIncidents()
}

async function loadEventsAndIncidents() {
  if (!selectedOperationsConfigId.value) return
  const configId = Number(selectedOperationsConfigId.value)
  const generation = requestToken('events')
  try {
    const [eventResponse, incidentResponse, balanceResponse] = await Promise.all([
      upstreamAPI.listEvents(configId, 50, 0),
      upstreamAPI.listIncidents(configId, 'open', 50, 0),
      upstreamAPI.listBalanceHistory(configId, 50, 0)
    ])
    if (!requestIsCurrent('events', generation) || Number(selectedOperationsConfigId.value) !== configId) return
    events.value = eventResponse.items
    eventsTotal.value = eventResponse.total
    incidents.value = incidentResponse.items
    balanceHistory.value = balanceResponse.items
    balanceHistoryTotal.value = balanceResponse.total
  } catch (error: any) {
    if (requestIsCurrent('events', generation)) {
      appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.loadEventsFailed')))
    }
  } finally {
    if (requestIsCurrent('events', generation)) operationLoading.events = false
  }
}

async function loadMoreEvents() {
  if (!selectedOperationsConfigId.value) return
  const configId = Number(selectedOperationsConfigId.value)
  const generation = operationGeneration.events
  const offset = events.value.length
  operationLoading.events = true
  try {
    const response = await upstreamAPI.listEvents(configId, 50, offset)
    if (!requestIsCurrent('events', generation) || Number(selectedOperationsConfigId.value) !== configId || events.value.length !== offset) return
    events.value.push(...response.items)
    eventsTotal.value = response.total
  } finally {
    if (requestIsCurrent('events', generation)) operationLoading.events = false
  }
}

async function loadMoreBalanceHistory() {
  if (!selectedOperationsConfigId.value) return
  const configId = Number(selectedOperationsConfigId.value)
  const generation = operationGeneration.events
  const offset = balanceHistory.value.length
  operationLoading.events = true
  try {
    const response = await upstreamAPI.listBalanceHistory(configId, 50, offset)
    if (!requestIsCurrent('events', generation) || Number(selectedOperationsConfigId.value) !== configId || balanceHistory.value.length !== offset) return
    balanceHistory.value.push(...response.items)
    balanceHistoryTotal.value = response.total
  } finally {
    if (requestIsCurrent('events', generation)) operationLoading.events = false
  }
}

async function openTrend(config?: UpstreamConfig) {
  const generation = ++operationGeneration.trend
  operationsDrawerMode.value = 'trend'
  clearOperationContent('trend')
  if (config) {
    if (!operationConfigs.value.some((item) => item.id === config.id)) {
      operationConfigs.value = [config, ...operationConfigs.value]
    }
    selectedOperationsConfigId.value = config.id
    await Promise.all([loadTrend(), ensureOperationConfigs()])
    return
  }
  await ensureOperationConfigs()
  if (!requestIsCurrent('trend', generation)) return
  ensureSelectedOperationsConfig()
  await loadTrend()
}

function setTrendRange(range: UpstreamTrendRange) {
  if (trendRange.value === range) return
  trendRange.value = range
  loadTrend()
}

async function loadTrend() {
  if (!selectedOperationsConfigId.value) return
  const configId = Number(selectedOperationsConfigId.value)
  const range = trendRange.value
  const generation = requestToken('trend')
  try {
    const selectedGroups = settingsLoaded.value && settingsHasCostGroupSelection.value ? settingsForm.cost_included_group_ids : undefined
    const response = selectedGroups === undefined
      ? await upstreamAPI.getUsageTrend(configId, range)
      : await upstreamAPI.getUsageTrend(configId, range, selectedGroups)
    if (requestIsCurrent('trend', generation) && Number(selectedOperationsConfigId.value) === configId && trendRange.value === range) usageTrend.value = response
  } catch (error: any) {
    if (requestIsCurrent('trend', generation)) {
      usageTrend.value = null
      appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.loadTrendFailed')))
    }
  } finally {
    if (requestIsCurrent('trend', generation)) operationLoading.trend = false
  }
}

async function openRateTrend(config?: UpstreamConfig) {
  const generation = ++operationGeneration.rateTrend
  operationsDrawerMode.value = 'rateTrend'
  clearOperationContent('rateTrend')
  if (config) {
    if (!operationConfigs.value.some((item) => item.id === config.id)) {
      operationConfigs.value = [config, ...operationConfigs.value]
    }
    selectedOperationsConfigId.value = config.id
    await Promise.all([loadRateTrendKeys(), ensureOperationConfigs()])
    return
  }
  await ensureOperationConfigs()
  if (!requestIsCurrent('rateTrend', generation)) return
  ensureSelectedOperationsConfig()
  await loadRateTrendKeys()
}

async function loadRateTrendKeys() {
  if (!selectedOperationsConfigId.value) return
  const configId = Number(selectedOperationsConfigId.value)
  const generation = requestToken('rateTrend')
  try {
    const keys = await upstreamAPI.listKeyRateTrendKeys(configId)
    if (!requestIsCurrent('rateTrend', generation) || Number(selectedOperationsConfigId.value) !== configId) return
    rateTrendKeys.value = keys
    if (!keys.some((key) => key.key_id === selectedRateKeyId.value)) {
      selectedRateKeyId.value = keys[0]?.key_id || null
    }
    if (selectedRateKeyId.value) await loadKeyRateTrend(generation)
  } catch (error: any) {
    if (requestIsCurrent('rateTrend', generation)) {
      rateTrendKeys.value = []
      selectedRateKeyId.value = null
      keyRateTrend.value = null
      appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.loadRateTrendFailed')))
    }
  } finally {
    if (requestIsCurrent('rateTrend', generation)) operationLoading.rateTrend = false
  }
}

async function loadKeyRateTrend(existingGeneration?: number) {
  if (!selectedOperationsConfigId.value || !selectedRateKeyId.value) {
    keyRateTrend.value = null
    return
  }
  const configId = Number(selectedOperationsConfigId.value)
  const keyId = Number(selectedRateKeyId.value)
  const range = rateTrendRange.value
  const generation = existingGeneration ?? requestToken('rateTrend')
  try {
    const response = await upstreamAPI.getKeyRateTrend(configId, keyId, range)
    if (requestIsCurrent('rateTrend', generation) && Number(selectedOperationsConfigId.value) === configId && Number(selectedRateKeyId.value) === keyId && rateTrendRange.value === range) {
      keyRateTrend.value = response
    }
  } catch (error: any) {
    if (requestIsCurrent('rateTrend', generation)) {
      keyRateTrend.value = null
      appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.loadRateTrendFailed')))
    }
  } finally {
    if (requestIsCurrent('rateTrend', generation)) operationLoading.rateTrend = false
  }
}

function setRateTrendRange(range: UpstreamTrendRange) {
  if (rateTrendRange.value === range) return
  rateTrendRange.value = range
  loadKeyRateTrend()
}

async function openSettings() {
  operationsDrawerMode.value = 'settings'
  settingsLoaded.value = false
  await loadSettings(false)
}

async function loadSettings(silent: boolean) {
  const generation = ++operationGeneration.settings
  if (!silent) operationLoading.settings = true
  try {
    const response = await upstreamAPI.getSettings()
    if (operationGeneration.settings !== generation) return
    if (!silent && operationsDrawerMode.value !== 'settings') return
    upstreamSettings.value = response
    settingsForm.balance_low_threshold_cny = response.balance_low_threshold_cny
    settingsForm.sub2api_not_in_cn_confirmed = response.sub2api_not_in_cn_confirmed
    settingsForm.cost_included_group_ids = [...(response.cost_included_group_ids || [])]
    settingsHasCostGroupSelection.value = Array.isArray(response.cost_included_group_ids)
    settingsLoaded.value = true
  } catch (error: any) {
    if (operationGeneration.settings === generation) settingsLoaded.value = false
    if (!silent && requestIsCurrent('settings', generation)) appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.loadSettingsFailed')))
  } finally {
    if (!silent && requestIsCurrent('settings', generation)) operationLoading.settings = false
  }
}

async function saveUpstreamSettings() {
  if (!settingsLoaded.value) return
  if (!Number.isFinite(settingsForm.balance_low_threshold_cny) || settingsForm.balance_low_threshold_cny < 0) return
  const generation = operationGeneration.settings
  settingsSaving.value = true
  try {
    const response = await upstreamAPI.updateSettings({
      balance_low_threshold_cny: settingsForm.balance_low_threshold_cny,
      sub2api_not_in_cn_confirmed: settingsForm.sub2api_not_in_cn_confirmed,
      cost_included_group_ids: [...(settingsForm.cost_included_group_ids || [])].sort((a, b) => a - b)
    })
    if (!requestIsCurrent('settings', generation)) return
    upstreamSettings.value = response
    settingsForm.balance_low_threshold_cny = response.balance_low_threshold_cny
    settingsForm.sub2api_not_in_cn_confirmed = response.sub2api_not_in_cn_confirmed
    settingsForm.cost_included_group_ids = [...(response.cost_included_group_ids || [])]
    settingsHasCostGroupSelection.value = true
    appStore.showSuccess(t('admin.upstreamConfigs.messages.settingsSaved'))
  } catch (error: any) {
    if (requestIsCurrent('settings', generation)) {
      appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.saveSettingsFailed')))
    }
  } finally {
    settingsSaving.value = false
  }
}

function askDelete(item: UpstreamConfig) {
  deletingConfig.value = item
  deleteDialogOpen.value = true
}

function cancelDelete() {
  deleteDialogOpen.value = false
  deletingConfig.value = null
}

async function confirmDelete() {
  if (!deletingConfig.value) return
  const item = deletingConfig.value
  const boundAccountCount = boundAccountCountForConfig(item)
  deleteDialogOpen.value = false
  try {
    if (boundAccountCount > 0) {
      await upstreamAPI.remove(item.id, { delete_sync_managed_accounts: true })
    } else {
      await upstreamAPI.remove(item.id)
    }
    operationConfigsLoaded.value = false
    appStore.showSuccess(t('admin.upstreamConfigs.messages.deleted'))
    if (configs.value.length <= 1 && pagination.page > 1) {
      pagination.page -= 1
    }
    await loadConfigs()
  } catch (error: any) {
    appStore.showError(apiErrorMessage(error, t('admin.upstreamConfigs.messages.deleteFailed')))
    operationConfigsLoaded.value = false
    await loadConfigs()
  } finally {
    deletingConfig.value = null
  }
}

function boundAccountCountForConfig(item: UpstreamConfig): number {
  return (item.keys || []).reduce((total, key) => total + normalizedBoundAccountCount(key.bound_account_count), 0)
}

function isActionBusy(id: number, action: RowAction) {
  return busyAction.value?.id === id && busyAction.value.action === action
}

function providerLabel(value: UpstreamProvider | string): string {
  switch (value) {
    case 'sub2api':
      return t('admin.upstreamConfigs.providers.sub2api')
    case 'kedaya':
      return t('admin.upstreamConfigs.providers.kedaya')
    case 'newapi':
      return t('admin.upstreamConfigs.providers.newapi')
    default:
      return t('admin.upstreamConfigs.providers.other')
  }
}

function authModeLabel(value: UpstreamAuthMode | string): string {
  if (value === 'manual_jwt') return t('admin.upstreamConfigs.authModes.manualJwtShort')
  if (value === 'cookie') return t('admin.upstreamConfigs.authModes.cookieShort')
  if (value === 'access_token') return t('admin.upstreamConfigs.authModes.accessTokenShort')
  return t('admin.upstreamConfigs.authModes.userLoginShort')
}

function providerBadgeClass(value: UpstreamProvider | string): string {
  switch (value) {
    case 'sub2api':
    case 'kedaya':
      return 'bg-emerald-50 text-emerald-700 ring-1 ring-emerald-200 dark:bg-emerald-900/20 dark:text-emerald-300 dark:ring-emerald-800'
    case 'newapi':
      return 'bg-blue-50 text-blue-700 ring-1 ring-blue-200 dark:bg-blue-900/20 dark:text-blue-300 dark:ring-blue-800'
    default:
      return 'bg-gray-100 text-gray-700 ring-1 ring-gray-200 dark:bg-dark-700 dark:text-dark-200 dark:ring-dark-600'
  }
}

function credentialLines(item: UpstreamConfig) {
  const status = item.credentials_status || {}
  if (item.provider === 'newapi') {
    if (item.auth_mode === 'cookie') {
      return [
        { label: t('admin.upstreamConfigs.credentialStatus.userId', { status: credentialStatusLabel(!!status.has_newapi_user_id) }), ok: !!status.has_newapi_user_id },
        { label: t('admin.upstreamConfigs.credentialStatus.cookie', { status: credentialStatusLabel(!!status.has_newapi_cookie) }), ok: !!status.has_newapi_cookie }
      ]
    }
    if (item.auth_mode === 'access_token') {
      return [
        { label: t('admin.upstreamConfigs.credentialStatus.newapiAccessToken', { status: credentialStatusLabel(!!status.has_newapi_access_token) }), ok: !!status.has_newapi_access_token }
      ]
    }
    return [
      { label: t('admin.upstreamConfigs.credentialStatus.username', { status: credentialStatusLabel(!!status.has_newapi_login_username) }), ok: !!status.has_newapi_login_username },
      { label: t('admin.upstreamConfigs.credentialStatus.password', { status: credentialStatusLabel(!!status.has_newapi_login_password) }), ok: !!status.has_newapi_login_password }
    ]
  }
  if (item.auth_mode === 'manual_jwt') {
    return [
      { label: t('admin.upstreamConfigs.credentialStatus.accessToken', { status: credentialStatusLabel(!!status.has_access_token) }), ok: !!status.has_access_token },
      { label: t('admin.upstreamConfigs.credentialStatus.refreshToken', { status: credentialStatusLabel(!!status.has_refresh_token) }), ok: !!status.has_refresh_token },
      ...(item.provider === 'kedaya' ? [passwordCredentialLine(!!status.has_kedaya_password)] : [])
    ]
  }
  return [
    { label: t('admin.upstreamConfigs.credentialStatus.email', { status: credentialStatusLabel(!!status.has_login_email) }), ok: !!status.has_login_email },
    passwordCredentialLine(item.provider === 'kedaya' ? !!status.has_kedaya_password : !!status.has_login_password)
  ]
}

function passwordCredentialLine(ok: boolean) {
  return { label: t('admin.upstreamConfigs.credentialStatus.password', { status: credentialStatusLabel(ok) }), ok }
}

function isSub2APIProvider(value: string | null | undefined): boolean {
  return value === 'sub2api' || value === 'kedaya'
}

function supportsImagePricingProvider(value: UpstreamProvider | string | null | undefined): boolean {
  return isSub2APIProvider(value)
}

function credentialStatusLabel(ok: boolean) {
  return ok ? t('admin.upstreamConfigs.credentialStatus.configured') : t('admin.upstreamConfigs.credentialStatus.missing')
}

function upstreamBalanceCNY(item: UpstreamConfig): number | null {
  if (isSub2APIProvider(item.provider)) {
    return finiteNumberFromExtra(item.extra?.balance_cny)
      ?? finiteNumberFromExtra(item.extra?.sub2api_balance)
  }
  const amount = newAPIAmount(item, 'balance')
  const rate = explicitCNYRate(item)
  if (amount !== null && rate !== null) return amount * rate
  return finiteNumberFromExtra(item.extra?.balance_cny)
}

function upstreamTotalAmountCNY(item: UpstreamConfig): number | null {
  if (isSub2APIProvider(item.provider)) {
    return finiteNumberFromExtra(item.extra?.total_recharged_cny)
      ?? finiteNumberFromExtra(item.extra?.sub2api_total_recharged)
  }
  const amount = newAPIAmount(item, 'total')
  const rate = explicitCNYRate(item)
  if (amount !== null && rate !== null) return amount * rate
  return finiteNumberFromExtra(item.extra?.total_recharged_cny)
}

function upstreamBalanceError(item: UpstreamConfig): string {
  if (usesProviderSnapshot(item)) {
    const value = item.extra?.upstream_provider_snapshot_last_error
    return typeof value === 'string' ? value.trim() : ''
  }
  const value = item.extra?.sub2api_balance_last_error
  return typeof value === 'string' ? value.trim() : ''
}

function upstreamBalanceSyncedAt(item: UpstreamConfig): string {
  if (usesProviderSnapshot(item)) {
    const value = upstreamProviderSnapshot(item)?.synced_at
    return typeof value === 'string' ? value : ''
  }
  const value = item.extra?.sub2api_balance_synced_at
  return typeof value === 'string' ? value : ''
}

function upstreamBalanceEmail(item: UpstreamConfig): string {
  if (usesProviderSnapshot(item)) {
    const value = upstreamProviderSnapshot(item)?.email
    return typeof value === 'string' ? value.trim() : ''
  }
  const value = item.extra?.sub2api_user_email
  return typeof value === 'string' ? value.trim() : ''
}

function usesProviderSnapshot(item: UpstreamConfig): boolean {
  return item.provider === 'newapi'
}

function upstreamProviderSnapshot(item: UpstreamConfig): Record<string, unknown> | null {
  const value = item.extra?.upstream_provider_snapshot
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null
}

type UpstreamConcurrencyState = 'limited' | 'providerDefined' | 'unlimited' | 'stale' | 'unsupported' | 'initialFailure'

interface UpstreamConcurrencyDisplay {
  state: UpstreamConcurrencyState
  value: string | null
}

function upstreamConcurrencySnapshot(item: UpstreamConfig): Record<string, unknown> | null {
  const value = item.extra?.upstream_concurrency_snapshot
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null
}

function upstreamConcurrencyInteger(value: unknown, preserveString = false): string | null {
  if (typeof value === 'string' && /^\d+$/.test(value)) {
    if (preserveString) return value
    const normalized = value.replace(/^0+(?=\d)/, '')
    return normalized.replace(/\B(?=(\d{3})+(?!\d))/g, ',')
  }
  if (typeof value === 'number' && Number.isSafeInteger(value) && value >= 0) {
    return value.toLocaleString()
  }
  return null
}

function upstreamConcurrencyDisplay(item: UpstreamConfig): UpstreamConcurrencyDisplay {
  const snapshot = upstreamConcurrencySnapshot(item)
  if (!snapshot) return { state: 'unsupported', value: null }

  const status = typeof snapshot.status === 'string' ? snapshot.status.trim().toLowerCase() : ''
  const semantics = typeof snapshot.semantics === 'string' ? snapshot.semantics.trim().toLowerCase() : ''
  if (status === 'stale') {
    const staleValue = semantics === 'provider_defined'
      ? upstreamConcurrencyInteger(snapshot.raw_value)
      : semantics === 'limited'
        ? upstreamConcurrencyInteger(snapshot.limit)
        : semantics === 'unlimited'
          ? t('admin.upstreamConfigs.concurrency.unlimited')
          : null
    return { state: staleValue === null ? 'initialFailure' : 'stale', value: staleValue }
  }
  if (status === 'unsupported') return { state: 'unsupported', value: null }
  if (status !== 'current') return { state: 'unsupported', value: null }
  if (semantics === 'unlimited') return { state: 'unlimited', value: null }
  if (semantics === 'limited') {
    const value = upstreamConcurrencyInteger(snapshot.limit)
    return value === null
      ? { state: 'unsupported', value: null }
      : { state: 'limited', value }
  }
  if (semantics === 'provider_defined') {
    const value = upstreamConcurrencyInteger(snapshot.raw_value)
    return value === null
      ? { state: 'unsupported', value: null }
      : { state: 'providerDefined', value }
  }
  return { state: 'unsupported', value: null }
}

function upstreamConcurrencyLabel(item: UpstreamConfig): string {
  return schedulerConcurrencyEffectiveLabel(item)
}

function validSchedulerConcurrencyDisplayValue(display: UpstreamConcurrencyDisplay): boolean {
  if (display.value === null) return false
  const value = Number(display.value.replace(/,/g, ''))
  return Number.isInteger(value) && value >= 1 && value <= 1_000_000
}

function upstreamConcurrencyTextClass(item: UpstreamConfig): string {
  if (item.scheduler_concurrency?.uses_default) return 'text-amber-600 dark:text-amber-400'
  const state = upstreamConcurrencyDisplay(item).state
  if (state === 'stale' || state === 'initialFailure') return 'text-amber-600 dark:text-amber-400'
  if (state === 'unsupported') return 'text-gray-400 dark:text-dark-500'
  return 'text-gray-900 dark:text-gray-100'
}

function upstreamConcurrencyTitle(item: UpstreamConfig): string {
  const snapshot = upstreamConcurrencySnapshot(item)
  const status = typeof snapshot?.status === 'string' ? snapshot.status.trim().toLowerCase() : ''
  const semantics = typeof snapshot?.semantics === 'string' ? snapshot.semantics.trim().toLowerCase() : ''

  const parts: string[] = [
    t('admin.upstreamConfigs.concurrency.headerTitle'),
    t('admin.upstreamConfigs.concurrency.sourceTooltip', {
      source: schedulerConcurrencySourceLabel(item),
      limit: schedulerConcurrencyEffectiveLabel(item)
    })
  ]
  if (semantics === 'provider_defined') {
    parts.push(t('admin.upstreamConfigs.concurrency.providerReportedHint'))
  }
  if (status !== 'stale') return parts.join('\n')

  const observedAt = typeof snapshot?.observed_at === 'string' ? snapshot.observed_at.trim() : ''
  const lastCheckedAt = typeof snapshot?.last_checked_at === 'string' ? snapshot.last_checked_at.trim() : ''
  if (observedAt) {
    parts.push(t('admin.upstreamConfigs.concurrency.lastObservedAt', { time: formatTime(observedAt) }))
  }
  if (lastCheckedAt) {
    parts.push(t('admin.upstreamConfigs.concurrency.lastCheckedAt', { time: formatTime(lastCheckedAt) }))
  }
  return parts.join('\n')
}

function schedulerConcurrencyEffectiveLabel(item: UpstreamConfig | null): string {
  if (!item?.scheduler_concurrency) {
    if (item) {
      const display = upstreamConcurrencyDisplay(item)
      if (display.state === 'unlimited') return t('admin.upstreamConfigs.concurrency.unlimited')
      if ((display.state === 'limited' || display.state === 'providerDefined') && validSchedulerConcurrencyDisplayValue(display)) {
        return t('admin.upstreamConfigs.concurrency.limited', { count: display.value })
      }
    }
    return t('admin.upstreamConfigs.concurrency.defaultValue', { count: 100 })
  }
  if (item.scheduler_concurrency.unlimited) return t('admin.upstreamConfigs.concurrency.unlimited')
  return t('admin.upstreamConfigs.concurrency.limited', { count: item.scheduler_concurrency.limit })
}

function schedulerConcurrencySourceLabel(item: UpstreamConfig | null): string {
  let source = item?.scheduler_concurrency?.source
  if (!source && item) {
    const display = upstreamConcurrencyDisplay(item)
    source = display.state === 'unlimited'
      ? 'unlimited'
      : (display.state === 'limited' || display.state === 'providerDefined') && validSchedulerConcurrencyDisplayValue(display)
        ? 'provider'
        : 'default'
  }
  source ||= 'default'
  return t(`admin.upstreamConfigs.concurrency.sources.${source}`)
}

const adaptiveConcurrency = ref(readAdaptiveConcurrency())
// When an override is cleared, preview the provider snapshot instead of reusing the saved override.
const autoConcurrencyConfig = computed(() => {
  const item = editing.value
  return item?.scheduler_concurrency?.source === 'override' ? { ...item, scheduler_concurrency: undefined } : item
})
const draftSharedLimit = computed(() => {
  const item = autoConcurrencyConfig.value
  const display = item && upstreamConcurrencyDisplay(item)
  const providerLimit = display && (display.state === 'limited' || display.state === 'providerDefined') && validSchedulerConcurrencyDisplayValue(display)
    ? Number(display.value?.replace(/,/g, '')) : 0
  if (form.concurrency_mode === 'override') {
    const override = form.scheduler_concurrency_override ?? 0
    return providerLimit ? Math.min(override, providerLimit) : override
  }
  if (item?.scheduler_concurrency) return item.scheduler_concurrency.unlimited ? 0 : item.scheduler_concurrency.limit
  return display?.state === 'unlimited' ? 0 : providerLimit || 100
})

function schedulerConcurrencyDraftSourceLabel(): string {
  return form.concurrency_mode === 'override'
    ? t('admin.upstreamConfigs.concurrency.sources.override')
    : schedulerConcurrencySourceLabel(autoConcurrencyConfig.value)
}

function schedulerConcurrencyDraftEffectiveLabel(): string {
  if (form.concurrency_mode === 'override') {
    const value = form.scheduler_concurrency_override
    return Number.isInteger(value) && (value ?? 0) > 0
      ? t('admin.upstreamConfigs.concurrency.limited', { count: value })
      : '—'
  }
  return schedulerConcurrencyEffectiveLabel(autoConcurrencyConfig.value)
}

function finiteNumberFromExtra(value: unknown): number | null {
  const parsed = typeof value === 'number' ? value : typeof value === 'string' && value.trim() !== '' ? Number(value) : NaN
  return Number.isFinite(parsed) ? parsed : null
}

function finitePositiveNumber(value: unknown): number | null {
  const parsed = finiteNumberFromExtra(value)
  return parsed !== null && parsed > 0 ? parsed : null
}

function finiteNonNegativeNumber(value: unknown): number | null {
  const parsed = finiteNumberFromExtra(value)
  return parsed !== null && parsed >= 0 ? parsed : null
}

function formatBalanceAmount(value: number | null): string {
  if (value === null) return '-'
  return value.toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 4
  })
}

function convertNewAPIQuotaRaw(item: UpstreamConfig, raw: number | null): number | null {
  if (raw === null) return null
  const snapshot = upstreamProviderSnapshot(item)
  const quotaPerUnit = finiteNumberFromExtra(snapshot?.quota_per_unit) ?? 500000
  if (quotaPerUnit <= 0) return raw
  const displayType = typeof snapshot?.quota_display_type === 'string'
    ? snapshot.quota_display_type.toUpperCase()
    : 'USD'
  if (displayType === 'TOKENS') return null
  if (displayType === 'CNY') return raw / quotaPerUnit
  if (displayType === 'CUSTOM') {
    const rate = finiteNumberFromExtra(snapshot?.custom_currency_exchange_rate) ?? 1
    return raw / quotaPerUnit * rate
  }
  if (displayType === 'USD') return raw / quotaPerUnit
  return null
}

function newAPIAmount(item: UpstreamConfig, kind: 'balance' | 'total'): number | null {
  const snapshot = upstreamProviderSnapshot(item)
  if (!snapshot) return null
  const useBaseAmount = finitePositiveNumber(item.balance_to_cny_rate) !== null
  if (kind === 'balance') {
    if (useBaseAmount) {
      return finiteNumberFromExtra(snapshot.base_balance_amount)
        ?? convertNewAPIQuotaRawBase(item, finiteNumberFromExtra(snapshot.remain_quota_raw) ?? finiteNumberFromExtra(snapshot.quota_raw))
    }
    return finiteNumberFromExtra(snapshot.balance_amount)
      ?? convertNewAPIQuotaRaw(item, finiteNumberFromExtra(snapshot.remain_quota) ?? finiteNumberFromExtra(snapshot.quota))
  }
  if (useBaseAmount) {
    return finiteNumberFromExtra(snapshot.base_total_amount)
      ?? convertNewAPIQuotaRawBase(item, finiteNumberFromExtra(snapshot.total_quota_raw) ?? finiteNumberFromExtra(snapshot.total_quota))
  }
  const totalAmount = finiteNumberFromExtra(snapshot.total_amount)
  if (totalAmount !== null) return totalAmount
  const balanceAmount = finiteNumberFromExtra(snapshot.balance_amount)
  const usedAmount = finiteNumberFromExtra(snapshot.used_amount)
  if (balanceAmount !== null && usedAmount !== null) return balanceAmount + usedAmount
  return convertNewAPIQuotaRaw(
    item,
    finiteNumberFromExtra(snapshot.total_quota) ?? finiteNumberFromExtra(snapshot.total_quota_raw)
  )
}

function convertNewAPIQuotaRawBase(item: UpstreamConfig, raw: number | null): number | null {
  if (raw === null) return null
  const quotaPerUnit = finiteNumberFromExtra(upstreamProviderSnapshot(item)?.quota_per_unit) ?? 500000
  return quotaPerUnit > 0 ? raw / quotaPerUnit : null
}

function explicitCNYRate(item: UpstreamConfig): number | null {
  const override = finitePositiveNumber(item.balance_to_cny_rate)
  if (override !== null) return override
  const snapshot = upstreamProviderSnapshot(item)
  const currency = typeof snapshot?.currency === 'string'
    ? snapshot.currency.trim().toUpperCase()
    : typeof snapshot?.quota_display_type === 'string'
      ? snapshot.quota_display_type.trim().toUpperCase()
      : ''
  if (currency === 'CNY') return 1
  if (currency === 'USD') {
    const providerRate = finitePositiveNumber(snapshot?.usd_exchange_rate)
    if (providerRate !== null) return providerRate
  }
  const rateSource = typeof item.extra?.currency_rate_source === 'string'
    ? item.extra.currency_rate_source.trim()
    : ''
  return rateSource !== 'admin_override'
    ? finitePositiveNumber(item.extra?.currency_to_cny_rate)
    : null
}

function formatAccountingUSD(value: number | null): string {
  if (value === null) return '-'
  return `$${formatBalanceAmount(value)}`
}

function formatUpstreamBalance(item: UpstreamConfig): string {
  return formatAccountingUSD(upstreamBalanceCNY(item))
}

function isLowBalance(item: UpstreamConfig): boolean {
  if (typeof item.balance_low === 'boolean') return item.balance_low
  const balance = upstreamBalanceCNY(item)
  const threshold = upstreamSettings.value.balance_low_threshold_cny
  return balance !== null && Number.isFinite(balance) && threshold > 0 && balance < threshold
}

function isBalanceUnavailable(item: UpstreamConfig): boolean {
  if (typeof item.balance_available === 'boolean') return item.balance_available === false
  return upstreamBalanceCNY(item) === null && Boolean(upstreamBalanceError(item))
}

function rateMultiplierRange(item: UpstreamConfig): RateRange {
  const values = (item.keys || [])
    .map((key) => finiteNonNegativeNumber(key.rate_multiplier))
    .filter((value): value is number => value !== null)
  if (!values.length) return null
  return { min: Math.min(...values), max: Math.max(...values) }
}

function imagePricingSummary(item: UpstreamConfig): { supported: number; total: number } {
  const keys = item.keys || []
  return {
    supported: keys.filter((key) => key.image_pricing?.supported).length,
    total: keys.length
  }
}

function rateRangeLabel(range: RateRange): string {
  if (!range) return '-'
  const min = formatRate(range.min)
  const max = formatRate(range.max)
  return min === max ? min : `${min} - ${max}`
}

function formatRate(value: number): string {
  return value.toLocaleString(undefined, { minimumFractionDigits: 0, maximumFractionDigits: 4 })
}

function formatRateValue(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '-' : formatRate(value)
}

function formatRateWithUnit(value: number | null | undefined): string {
  const formatted = formatRateValue(value)
  return formatted === '-' ? formatted : `${formatted}x`
}

function balanceTitle(item: UpstreamConfig): string {
  const parts: string[] = []
  const email = upstreamBalanceEmail(item)
  const syncedAt = upstreamBalanceSyncedAt(item)
  const error = upstreamBalanceError(item)
  if (email) parts.push(t('admin.upstreamConfigs.balance.email', { email }))
  if (syncedAt) parts.push(t('admin.upstreamConfigs.balance.syncedAt', { time: formatTime(syncedAt) }))
  if (error) parts.push(t('admin.upstreamConfigs.balance.error', { error }))
  return parts.join('\n')
}

function statusLabel(status: string): string {
  const key = ['succeeded', 'partial', 'failed', 'open', 'resolved'].includes(status) ? status : 'unknown'
  return t(`admin.upstreamConfigs.operations.status.${key}`)
}

function statusBadgeClass(status: string): string {
  const base = 'inline-flex rounded-full px-2 py-1 text-xs font-medium'
  if (status === 'succeeded' || status === 'resolved') return `${base} bg-emerald-50 text-emerald-700 dark:bg-emerald-900/20 dark:text-emerald-300`
  if (status === 'partial') return `${base} bg-amber-50 text-amber-700 dark:bg-amber-900/20 dark:text-amber-300`
  if (status === 'failed' || status === 'open') return `${base} bg-red-50 text-red-700 dark:bg-red-900/20 dark:text-red-300`
  return `${base} bg-gray-100 text-gray-700 dark:bg-dark-700 dark:text-dark-200`
}

function severityBadgeClass(severity: string): string {
  return statusBadgeClass(severity === 'error' || severity === 'critical' ? 'failed' : severity === 'warning' ? 'partial' : '')
}

const knownUpstreamEventTypes = new Set([
  'key_confidence_distribution_changed',
  'key_actual_rate_changed',
  'key_rate_changed',
  'key_effective_rate_changed',
  'key_platform_changed',
  'key_platform_conflict',
  'key_missing_detected',
  'key_marked_stale',
  'key_restored',
  'key_deleted',
  'group_added',
  'group_rate_changed',
  'group_removed',
  'sync_failed',
  'sync_recovered',
  'recharge_rate_changed',
  'balance_recalculated',
  'currency_conversion_changed'
])

const knownUpstreamSeverities = new Set(['info', 'warning', 'error', 'critical'])

function upstreamEventTypeLabel(type: string): string {
  const key = knownUpstreamEventTypes.has(type) ? type : 'unknown'
  return t(`admin.upstreamConfigs.operations.eventTypes.${key}`)
}

function upstreamIncidentTypeLabel(type: string): string {
  const key = type === 'balance_low' ? type : 'unknown'
  return t(`admin.upstreamConfigs.operations.incidentTypes.${key}`)
}

function upstreamSeverityLabel(severity: string): string {
  const key = knownUpstreamSeverities.has(severity) ? severity : 'unknown'
  return t(`admin.upstreamConfigs.operations.severity.${key}`)
}

function upstreamEventDescription(event: UpstreamEvent): string {
  const payload = event.payload || {}
  switch (event.type) {
    case 'key_actual_rate_changed':
      return t('admin.upstreamConfigs.operations.eventDescriptions.actualRateChanged', {
        old: formatRateWithUnit(payloadNumber(payload, 'old_rate', 'old_effective_rate')),
        current: formatRateWithUnit(payloadNumber(payload, 'new_rate', 'new_effective_rate'))
      })
    case 'key_rate_changed':
      return t('admin.upstreamConfigs.operations.eventDescriptions.rawRateChanged', {
        old: formatRateWithUnit(payloadNumber(payload, 'old_rate', 'old_raw_rate')),
        current: formatRateWithUnit(payloadNumber(payload, 'new_rate', 'new_raw_rate'))
      })
    case 'key_effective_rate_changed':
      return t('admin.upstreamConfigs.operations.eventDescriptions.effectiveRateChanged', {
        old: formatRateWithUnit(payloadNumber(payload, 'old_rate', 'old_effective_rate', 'old_raw_rate')),
        current: formatRateWithUnit(payloadNumber(payload, 'new_rate', 'new_effective_rate', 'new_raw_rate'))
      })
    case 'key_platform_changed':
      return t('admin.upstreamConfigs.operations.eventDescriptions.platformChanged', {
        old: payloadPlatform(payload.old_platform),
        current: payloadPlatform(payload.new_platform)
      })
    case 'key_platform_conflict':
      return t('admin.upstreamConfigs.operations.eventDescriptions.platformConflict', {
        count: payloadNumber(payload, 'account_count') ?? 0
      })
    case 'key_missing_detected':
      return t('admin.upstreamConfigs.operations.eventDescriptions.keyMissing', {
        count: payloadNumber(payload, 'missing_count') ?? 1
      })
    case 'key_marked_stale':
      return t('admin.upstreamConfigs.operations.eventDescriptions.keyStale', {
        count: payloadNumber(payload, 'account_count') ?? 0
      })
    case 'key_restored':
      return t('admin.upstreamConfigs.operations.eventDescriptions.keyRestored')
    case 'key_deleted':
      return t('admin.upstreamConfigs.operations.eventDescriptions.keyDeleted')
    case 'group_added':
      return t('admin.upstreamConfigs.operations.eventDescriptions.groupAdded', {
        group: payloadText(payload.group)
      })
    case 'group_rate_changed':
      return t('admin.upstreamConfigs.operations.eventDescriptions.groupRateChanged', {
        group: payloadText(payload.group),
        old: formatRateWithUnit(payloadNumber(payload, 'old_value')),
        current: formatRateWithUnit(payloadNumber(payload, 'new_value'))
      })
    case 'group_removed':
      return t('admin.upstreamConfigs.operations.eventDescriptions.groupRemoved', {
        group: payloadText(payload.group)
      })
    case 'sync_failed':
      return t('admin.upstreamConfigs.operations.eventDescriptions.syncFailed')
    case 'sync_recovered':
      return t('admin.upstreamConfigs.operations.eventDescriptions.syncRecovered')
    case 'recharge_rate_changed':
      return t('admin.upstreamConfigs.operations.eventDescriptions.rechargeRateChanged', {
        old: formatRateWithUnit(payloadNumber(payload, 'old_rate')),
        current: formatRateWithUnit(payloadNumber(payload, 'new_rate'))
      })
    case 'balance_recalculated':
      return t('admin.upstreamConfigs.operations.eventDescriptions.balanceRecalculated')
    case 'currency_conversion_changed':
      return t('admin.upstreamConfigs.operations.eventDescriptions.currencyConversionChanged')
    default:
      return t('admin.upstreamConfigs.operations.eventDescriptions.unknown')
  }
}

function payloadNumber(payload: Record<string, unknown>, ...keys: string[]): number | null {
  for (const key of keys) {
    const value = payload[key]
    const parsed = typeof value === 'number'
      ? value
      : typeof value === 'string' && value.trim() !== ''
        ? Number(value)
        : Number.NaN
    if (Number.isFinite(parsed)) return parsed
  }
  return null
}

function payloadText(value: unknown): string {
  return typeof value === 'string' && value.trim()
    ? value.trim()
    : t('admin.upstreamConfigs.operations.unknownValue')
}

function payloadPlatform(value: unknown): string {
  const platform = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return ['openai', 'anthropic', 'gemini', 'grok'].includes(platform)
    ? keyPlatformLabel(platform)
    : t('admin.upstreamConfigs.operations.unknownValue')
}

function syncTriggerLabel(trigger: string): string {
  const key = ['manual_single', 'manual_batch', 'scheduled'].includes(trigger) ? trigger : 'unknown'
  return t(`admin.upstreamConfigs.operations.trigger.${key}`)
}

function syncRunDuration(run: UpstreamSyncRun): string {
  if (!run.finished_at) return '-'
  const duration = new Date(run.finished_at).getTime() - new Date(run.started_at).getTime()
  if (!Number.isFinite(duration) || duration < 0) return '-'
  return duration < 1000 ? `${duration}ms` : `${(duration / 1000).toFixed(1)}s`
}

function formatIncidentMetric(incident: UpstreamIncident): string {
  if (incident.metric_value === null || incident.metric_value === undefined) return formatTime(incident.last_observed_at)
  if (incident.threshold_value === null || incident.threshold_value === undefined) return String(incident.metric_value)
  return t('admin.upstreamConfigs.operations.incidentMetric', {
    value: incident.metric_value,
    threshold: incident.threshold_value
  })
}

function tokenCandidateLabel(candidate: ParsedTokenCandidate): string {
  return t('admin.upstreamConfigs.tokenAssistant.candidateLabel', {
    source: tokenSourceLabel(candidate),
    suffix: tokenSuffix(candidate.value)
  })
}

function tokenSourceLabel(candidate: ParsedTokenCandidate): string {
  if (candidate.source === 'bearer') return t('admin.upstreamConfigs.tokenAssistant.sources.bearer')
  if (candidate.source === 'jwt') return t('admin.upstreamConfigs.tokenAssistant.sources.jwt')
  if (candidate.source === 'raw_refresh') return t('admin.upstreamConfigs.tokenAssistant.sources.rawRefresh')
  return candidate.label
}

function tokenSuffix(value: string): string {
  return `****${value.slice(-8)}`
}

function tokenExpiryDescription(candidate: ParsedTokenCandidate): string {
  if (!candidate.expiresAt) return t('admin.upstreamConfigs.tokenAssistant.jwtUnverifiedNoExp')
  const time = new Date(candidate.expiresAt).toLocaleString()
  return candidate.expired
    ? t('admin.upstreamConfigs.tokenAssistant.jwtExpired', { time })
    : t('admin.upstreamConfigs.tokenAssistant.jwtExpiresAt', { time })
}

function formatTime(value?: string | null): string {
  if (!value) return '-'
  return new Date(value).toLocaleString()
}

function apiErrorMessage(error: any, fallback: string): string {
  return error?.response?.data?.detail || error?.response?.data?.message || error?.message || fallback
}
</script>

<style scoped>
.table-action-button {
  @apply inline-flex h-12 w-12 flex-col items-center justify-center gap-1 rounded-lg text-[11px] leading-none text-gray-500 transition-colors;
  @apply hover:bg-gray-100 disabled:cursor-not-allowed disabled:opacity-50;
  @apply dark:text-dark-300 dark:hover:bg-dark-700;
}

.drawer-state {
  @apply flex min-h-40 items-center justify-center text-sm text-gray-500 dark:text-dark-400;
}

.operation-row {
  @apply rounded-lg border border-gray-200 bg-white p-4 dark:border-dark-700 dark:bg-dark-800;
}

.metric-block {
  @apply rounded-lg border border-gray-200 bg-gray-50 p-3 dark:border-dark-700 dark:bg-dark-800;
}

.metric-block span {
  @apply block text-xs text-gray-500 dark:text-dark-400;
}

.metric-block strong {
  @apply mt-1 block text-sm font-semibold tabular-nums text-gray-900 dark:text-gray-100;
}

.section-title {
  @apply text-sm font-semibold text-gray-900 dark:text-gray-100;
}
</style>
