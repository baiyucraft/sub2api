<template>
  <AppLayout>
    <TablePageLayout>
      <template #filters>
        <div class="flex flex-wrap-reverse items-start justify-between gap-3">
          <AccountTableFilters
            v-model:searchQuery="params.search"
            :filters="params"
            :groups="groups"
            :mode="props.scope === 'upstream' ? 'upstream' : 'ordinary'"
            @update:filters="(newFilters) => Object.assign(params, newFilters)"
            @change="debouncedReload"
            @update:searchQuery="debouncedReload"
          />
          <form class="flex w-full items-center gap-2 sm:w-auto" data-test="scheduler-model-query" @submit.prevent="applySchedulerModel">
            <input
              v-model="schedulerModel"
              type="search"
              class="input min-w-0 flex-1 sm:w-44"
              :aria-label="t('admin.upstreamManagement.adaptive.model')"
              :placeholder="t('admin.upstreamManagement.adaptive.model')"
              data-test="scheduler-model"
              @input="clearEmptySchedulerModel"
            />
            <button type="submit" class="btn btn-secondary whitespace-nowrap">{{ t('admin.upstreamManagement.adaptive.query') }}</button>
            <HelpTooltip :content="t('admin.upstreamManagement.adaptive.modelHint')" />
          </form>
          <AccountTableActions
            :loading="loading || manualRefreshing"
            :show-create="props.scope !== 'upstream'"
            @refresh="handleManualRefresh"
            @create="showCreate = true"
          >
            <template #afterRefresh>
              <button
                v-if="props.scope === 'upstream'"
                type="button"
                class="btn btn-secondary px-2.5"
                data-test="upstream-management-settings"
                :title="t('admin.upstreamManagement.settings.open')"
                :aria-label="t('admin.upstreamManagement.settings.open')"
                @click="showUpstreamManagementSettings = true"
              >
                <Icon name="cog" size="md" />
              </button>
              <button
                v-if="props.scope === 'upstream'"
                type="button"
                class="btn btn-secondary px-2.5"
                data-test="upstream-probe-settings"
                :title="t('admin.upstreamManagement.probeSettings.open')"
                :aria-label="t('admin.upstreamManagement.probeSettings.open')"
                @click="showUpstreamProbeSettings = true"
              >
                <Icon name="beaker" size="md" />
              </button>
              <button
                v-if="props.scope !== 'upstream'"
                type="button"
                class="btn btn-secondary px-2.5"
                data-test="openai-oauth-model-mismatch-settings"
                :title="t('admin.accounts.oauthModelMismatchRules.title')"
                :aria-label="t('admin.accounts.oauthModelMismatchRules.title')"
                @click="showOpenAIOAuthModelMismatchRules = true"
              >
                <Icon name="cog" size="md" />
              </button>
            </template>
            <template #after>
              <!-- Auto Refresh Dropdown -->
              <div class="relative" ref="autoRefreshDropdownRef">
                <button
                  @click="
                    showAutoRefreshDropdown = !showAutoRefreshDropdown;
                    showAccountToolsDropdown = false
                  "
                  class="btn btn-secondary px-2 md:px-3"
                  :title="t('admin.accounts.autoRefresh')"
                >
                  <Icon name="refresh" size="sm" :class="[autoRefreshEnabled ? 'animate-spin' : '']" />
                  <AutoRefreshCountdownLabel
                    class="hidden md:inline"
                    :enabled="autoRefreshEnabled"
                    :deadline="autoRefreshDeadline"
                  />
                </button>
                <div
                  v-if="showAutoRefreshDropdown"
                  class="absolute right-0 z-50 mt-2 w-56 origin-top-right rounded-lg border border-gray-200 bg-white shadow-lg dark:border-dark-700 dark:bg-dark-800"
                >
                  <div class="p-2">
                    <button
                      @click="setAutoRefreshEnabled(!autoRefreshEnabled)"
                      class="flex w-full items-center justify-between rounded-md px-3 py-2 text-sm text-gray-700 hover:bg-gray-100 dark:text-gray-200 dark:hover:bg-dark-700"
                    >
                      <span>{{ t('admin.accounts.enableAutoRefresh') }}</span>
                      <Icon v-if="autoRefreshEnabled" name="check" size="sm" class="text-primary-500" />
                    </button>
                    <div class="my-1 border-t border-gray-100 dark:border-dark-700"></div>
                    <button
                      v-for="sec in autoRefreshIntervals"
                      :key="sec"
                      @click="setAutoRefreshInterval(sec)"
                      class="flex w-full items-center justify-between rounded-md px-3 py-2 text-sm text-gray-700 hover:bg-gray-100 dark:text-gray-200 dark:hover:bg-dark-700"
                    >
                      <span>{{ autoRefreshIntervalLabel(sec) }}</span>
                      <Icon v-if="autoRefreshIntervalSeconds === sec" name="check" size="sm" class="text-primary-500" />
                    </button>
                  </div>
                </div>
              </div>

              <!-- More Tools Dropdown -->
              <div class="relative" ref="accountToolsDropdownRef">
                <button
                  ref="accountToolsTriggerRef"
                  @click="toggleAccountToolsDropdown"
                  class="btn btn-secondary px-2 md:px-3"
                  :title="t('admin.accounts.moreActions')"
                  :aria-expanded="showAccountToolsDropdown"
                >
                  <Icon name="more" size="sm" class="md:mr-1.5" />
                  <span class="hidden md:inline">{{ t('admin.accounts.moreActions') }}</span>
                  <Icon name="chevronDown" size="xs" class="ml-1 hidden md:inline" />
                </button>
                <Teleport to="body">
                  <div
                    v-if="showAccountToolsDropdown"
                    class="fixed z-[9999] origin-top-right overflow-hidden rounded-lg border border-gray-200 bg-white shadow-xl dark:border-dark-700 dark:bg-dark-800"
                    :style="accountToolsDropdownStyle"
                    @click.stop
                  >
                    <div class="overflow-y-auto p-2" :style="{ maxHeight: `${accountToolsDropdownPosition.maxHeight}px` }">
                      <div class="px-2 py-2">
                        <div class="text-xs font-semibold uppercase tracking-wide text-gray-400 dark:text-gray-500">
                          {{ t('admin.accounts.dataActions') }}
                        </div>
                      </div>
                      <button v-if="props.scope !== 'upstream'" class="account-tools-menu-item" @click="openSyncFromCrs">
                        <span class="account-tools-menu-icon bg-blue-50 text-blue-600 dark:bg-blue-900/30 dark:text-blue-300">
                          <Icon name="sync" size="sm" />
                        </span>
                        <span class="flex-1 text-left">{{ t('admin.accounts.syncFromCrs') }}</span>
                      </button>
                      <button v-if="props.scope !== 'upstream'" class="account-tools-menu-item" @click="openImportData">
                        <span class="account-tools-menu-icon bg-emerald-50 text-emerald-600 dark:bg-emerald-900/30 dark:text-emerald-300">
                          <Icon name="upload" size="sm" />
                        </span>
                        <span class="flex-1 text-left">{{ t('admin.accounts.dataImport') }}</span>
                      </button>
                      <button v-if="props.scope !== 'upstream'" class="account-tools-menu-item" @click="openExportDataDialogFromMenu">
                        <span class="account-tools-menu-icon bg-violet-50 text-violet-600 dark:bg-violet-900/30 dark:text-violet-300">
                          <Icon name="download" size="sm" />
                        </span>
                        <span class="flex-1 text-left">
                          {{ selIds.length ? t('admin.accounts.dataExportSelected') : t('admin.accounts.dataExport') }}
                        </span>
                        <span
                          v-if="selIds.length"
                          class="rounded-full bg-primary-100 px-2 py-0.5 text-xs font-medium text-primary-700 dark:bg-primary-900/40 dark:text-primary-300"
                        >
                          {{ t('admin.accounts.selectedCount', { count: selIds.length }) }}
                        </span>
                      </button>
                      <button v-else class="account-tools-menu-item" :disabled="exportingData" @click="handleExportUpstreamStatus">
                        <span class="account-tools-menu-icon bg-violet-50 text-violet-600 dark:bg-violet-900/30 dark:text-violet-300">
                          <Icon name="download" size="sm" />
                        </span>
                        <span class="flex-1 text-left">{{ t('admin.upstreamManagement.export.action') }}</span>
                      </button>

                      <div class="my-2 border-t border-gray-100 dark:border-dark-700"></div>
                      <div class="px-2 py-2">
                        <div class="text-xs font-semibold uppercase tracking-wide text-gray-400 dark:text-gray-500">
                          {{ t('admin.accounts.toolActions') }}
                        </div>
                      </div>
                      <button class="account-tools-menu-item" @click="openErrorPassthrough">
                        <span class="account-tools-menu-icon bg-amber-50 text-amber-600 dark:bg-amber-900/30 dark:text-amber-300">
                          <Icon name="shield" size="sm" />
                        </span>
                        <span class="flex-1 text-left">{{ t('admin.errorPassthrough.title') }}</span>
                      </button>
                      <button class="account-tools-menu-item" @click="openTLSFingerprintProfiles">
                        <span class="account-tools-menu-icon bg-slate-100 text-slate-600 dark:bg-slate-700 dark:text-slate-200">
                          <Icon name="lock" size="sm" />
                        </span>
                        <span class="flex-1 text-left">{{ t('admin.tlsFingerprintProfiles.title') }}</span>
                      </button>

                      <div class="my-2 border-t border-gray-100 dark:border-dark-700"></div>
                      <div class="px-2 py-2">
                        <div class="flex items-center justify-between gap-3">
                          <span class="text-xs font-semibold uppercase tracking-wide text-gray-400 dark:text-gray-500">
                            {{ t('admin.accounts.viewColumns') }}
                          </span>
                          <Icon name="grid" size="sm" class="text-gray-400" />
                        </div>
                      </div>
                      <div class="grid grid-cols-1 gap-1">
                        <button
                          v-for="col in toggleableColumns"
                          :key="col.key"
                          :data-test="`column-toggle-${col.key}`"
                          @click="toggleColumn(col.key)"
                          class="flex w-full items-center justify-between rounded-md px-3 py-2 text-sm text-gray-700 transition-colors hover:bg-gray-100 dark:text-gray-200 dark:hover:bg-dark-700"
                        >
                          <span class="truncate">{{ col.label }}</span>
                          <Icon v-if="isColumnVisible(col.key)" name="check" size="sm" class="text-primary-500" />
                        </button>
                      </div>
                    </div>
                  </div>
                </Teleport>
              </div>
            </template>
          </AccountTableActions>
        </div>
        <div
          v-if="hasPendingListSync"
          class="mt-2 flex items-center justify-between rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800 dark:border-amber-700/40 dark:bg-amber-900/20 dark:text-amber-200"
        >
          <span>{{ t('admin.accounts.listPendingSyncHint') }}</span>
          <button
            class="btn btn-secondary px-2 py-1 text-xs"
            @click="syncPendingListChanges"
          >
            {{ t('admin.accounts.listPendingSyncAction') }}
          </button>
        </div>
      </template>
      <template #table>
        <AccountBulkActionsBar
          :selected-ids="selIds"
          :probe-eligible-count="selectedBillingProbeAccountIDs.length"
          :total-results="pagination.total"
          :selecting-all="selectingAllResults"
          :all-results-selected="allResultsSelected"
          :show-delete="props.scope !== 'upstream'"
          :show-refresh-token="props.scope !== 'upstream'"
          :show-billing-probe="props.scope !== 'upstream'"
          @delete="handleBulkDelete"
          @reset-status="handleBulkResetStatus"
          @refresh-token="handleBulkRefreshToken"
          @probe-upstream-billing="handleBulkProbeUpstreamBilling"
          @edit-selected="openBulkEditSelected"
          @edit-filtered="openBulkEditFiltered"
          @clear="clearSelection"
          @select-page="selectPage"
          @select-all-results="handleSelectAllResults"
          @toggle-schedulable="handleBulkToggleSchedulable"
        />
        <div ref="accountTableRef" class="flex min-h-0 flex-1 flex-col overflow-hidden" :aria-busy="loading || manualRefreshing" :inert="(loading || manualRefreshing) && accounts.length > 0 ? true : undefined">
        <DataTable
          :key="`accounts-${props.scope}`"
          ref="dataTableRef"
          :columns="cols"
          :data="accounts"
          :loading="loading && accounts.length === 0"
          row-key="id"
          :server-side-sort="true"
          @sort="handleSort"
          default-sort-key="name"
          default-sort-order="asc"
          :sort-storage-key="viewPreferenceStorage.sortStorageKey"
          :estimate-row-height="156"
          :overscan="5"
          :virtualize-threshold="scope === 'upstream' ? 20 : 50"
          :mobile-content-visibility="scope === 'upstream'"
        >
          <template #header-select>
            <input
              type="checkbox"
              class="h-4 w-4 cursor-pointer rounded border-gray-300 text-primary-600 focus:ring-primary-500"
              :checked="allVisibleSelected"
              @click.stop
              @change="toggleSelectAllVisible($event)"
            />
          </template>
          <template #cell-select="{ row }">
            <input type="checkbox" :checked="isSelected(row.id)" @change="toggleSel(row.id)" class="rounded border-gray-300 text-primary-600 focus:ring-primary-500" />
          </template>
          <template #cell-id="{ value }">
            <span class="font-mono text-xs text-gray-500 dark:text-gray-400">#{{ value }}</span>
          </template>
          <template #cell-name="{ row, value }">
            <div class="flex flex-col">
              <div class="flex items-center gap-1">
                <HelpTooltip
                  v-if="accountHomepageUrl(row)"
                  :content="accountHomepageUrl(row)"
                  width-class="w-max max-w-sm break-all"
                  class="-ml-1"
                >
                  <template #trigger>
                    <a
                      :href="accountHomepageUrl(row)"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="border-b border-dotted border-gray-300 font-medium text-gray-900 dark:border-dark-600 dark:text-white"
                    >
                      {{ value }}
                    </a>
                  </template>
                </HelpTooltip>
                <span v-else class="font-medium text-gray-900 dark:text-white">{{ value }}</span>
                <button
                  v-if="canSyncAccountUpstreamGroup(row)"
                  type="button"
                  class="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-blue-600 hover:bg-blue-50 disabled:opacity-50 dark:text-blue-400 dark:hover:bg-blue-900/30"
                  :title="t('admin.accounts.upstreamBilling.saveGroup')"
                  :aria-label="t('admin.accounts.upstreamBilling.saveGroup')"
                  :disabled="syncingUpstreamGroup.has(row.id)"
                  @click.stop="syncUpstreamGroup(row)"
                >
                  <Icon name="refresh" size="xs" :class="{ 'animate-spin': syncingUpstreamGroup.has(row.id) }" />
                </button>
              </div>
              <div
                v-if="accountDisplayEmail(row) || (scope === 'upstream' && hasUpstreamImageCapability(row)) || (scope === 'upstream' && hasUpstreamVideoCapability(row)) || (scope === 'upstream' && hasUpstreamLongContext(row))"
                class="flex min-w-0 flex-wrap items-center gap-1"
              >
                <span
                  v-if="accountDisplayEmail(row)"
                  class="max-w-[200px] truncate text-xs text-gray-500 dark:text-gray-400"
                  :title="accountDisplayEmail(row) + (row.parent_chatgpt_account_id ? ' · ' + row.parent_chatgpt_account_id : '')"
                >
                  {{ accountDisplayEmail(row) }}
                </span>
                <span
                  v-if="scope === 'upstream' && hasUpstreamImageCapability(row)"
                  :class="upstreamImagePricingBadgeClass(row)"
                  :title="upstreamImagePricingTooltip(row)"
                >{{ t('admin.accounts.upstreamImagePricing.badge') }}</span>
                <span
                  v-if="scope === 'upstream' && hasUpstreamLongContext(row)"
                  class="mt-0.5 inline-flex w-fit items-center rounded px-1.5 py-0.5 text-[10px] font-medium bg-sky-100 text-sky-700 dark:bg-sky-900/40 dark:text-sky-300"
                  :title="upstreamLongContextTooltip(row)"
                >{{ t('admin.accounts.upstreamLongContext.badge') }}</span>
                <span
                  v-if="scope === 'upstream' && hasUpstreamVideoCapability(row)"
                  class="mt-0.5 inline-flex w-fit items-center rounded px-1.5 py-0.5 text-[10px] font-medium bg-violet-100 text-violet-700 dark:bg-violet-900/40 dark:text-violet-300"
                  :title="upstreamVideoPricingTooltip(row)"
                >{{ t('admin.accounts.upstreamVideoPricing.badge') }}</span>
              </div>
            </div>
          </template>
          <template #cell-notes="{ value }">
            <span v-if="value" :title="value" class="block max-w-xs truncate text-sm text-gray-600 dark:text-gray-300">{{ value }}</span>
            <span v-else class="text-sm text-gray-400 dark:text-dark-500">-</span>
          </template>
          <template #cell-platform_type="{ row }">
            <div class="flex min-w-0 flex-col gap-1">
              <div class="flex flex-wrap items-center gap-1">
                <PlatformTypeBadge :platform="row.platform" :type="row.type"
                  :auth-mode="getOpenAIAuthMode(row)"
                  :plan-type="getAccountPlanType(row)"
                  :privacy-mode="row.extra?.privacy_mode || row.parent_privacy_mode"
                  :subscription-expires-at="row.credentials?.subscription_expires_at || row.parent_subscription_expires_at" />
                <span
                  v-if="getAntigravityTierLabel(row)"
                  :class="['inline-block rounded px-1.5 py-0.5 text-[10px] font-medium', getAntigravityTierClass(row)]"
                >
                  {{ getAntigravityTierLabel(row) }}
                </span>
              </div>
              <div
                v-if="getOpenAICompactMeta(row)"
                :class="[
                  'inline-flex items-center gap-1.5 pl-0.5 text-[11px] font-medium leading-4',
                  getOpenAICompactMeta(row)?.className
                ]"
                :title="getOpenAICompactTitle(row)"
              >
                <span :class="['h-1.5 w-1.5 rounded-full', getOpenAICompactMeta(row)?.dotClass]" />
                <span>{{ getOpenAICompactMeta(row)?.label }}</span>
              </div>
            </div>
          </template>
          <template #cell-model_mapping="{ row }">
            <UpstreamModelMappingCell :account="row" />
          </template>
          <template #cell-capacity="{ row }">
            <AccountCapacityCell :account="row" />
          </template>
          <template #cell-status="{ row }">
            <div class="flex min-w-0 flex-col items-start gap-1.5">
              <AccountStatusIndicator :account="row" :hide-protection="scope === 'upstream' || !!row.upstream_key_id || !!row.upstream_protection" @show-temp-unsched="handleShowTempUnsched" />
              <UpstreamProtectionStatus v-if="scope === 'upstream' || row.upstream_key_id || row.upstream_protection" :account="row" />
              <AdaptiveSchedulingStatus v-if="row.adaptive_scheduling" :snapshot="row.adaptive_scheduling" :model="params.scheduler_model" />
            </div>
          </template>
          <template #cell-upstream_health="{ row }">
            <UpstreamHealthCell :snapshot="row.upstream_health" :platform="row.platform" :schedulable="row.schedulable" @show-history="openUpstreamKeyEvents(row)" />
          </template>
          <template #cell-schedulable="{ row }">
            <div class="flex min-w-[132px] flex-col items-start gap-1">
              <Toggle
                :model-value="row.schedulable"
                :disabled="togglingSchedulable === row.id"
                :title="row.schedulable ? t('admin.accounts.schedulableEnabled') : t('admin.accounts.schedulableDisabled')"
                :aria-label="row.schedulable ? t('admin.accounts.schedulableEnabled') : t('admin.accounts.schedulableDisabled')"
                @update:model-value="handleToggleSchedulable(row)"
              />
              <span
                v-if="row.upstream_scheduling_enabled === false"
                class="text-[11px] font-medium leading-4 text-amber-700 dark:text-amber-300"
              >
                {{ t('admin.accounts.upstreamSchedulingPaused') }}
              </span>
            </div>
          </template>
          <template #cell-today_stats="{ row }">
            <AccountTodayStatsCell
              :stats="todayStatsByAccountId[String(row.id)] ?? null"
              :loading="todayStatsLoading"
              :error="todayStatsError"
            />
          </template>
          <template #header-quality_stats="{ column }">
            <div class="flex items-center">
              <span>{{ column.label }}</span>
              <HelpTooltip :content="t('admin.accounts.quality.hint')" width-class="w-80" />
            </div>
          </template>
          <template #cell-quality_stats="{ row }">
            <AccountQualityCell
              :stats="qualityStatsByAccountId[String(row.id)] ?? null"
              :activity-state-override="getAccountQualityActivityOverride(row)"
              :muted="isAccountQualityBaselineMuted(row)"
              :loading="!qualityStatsByAccountId[String(row.id)] && qualityStatsLoading"
              :error="qualityStatsByAccountId[String(row.id)] ? null : qualityStatsError"
            />
          </template>
          <template #cell-groups="{ row }">
            <AccountGroupsCell
              :groups="accountGroupsForRow(row)"
              :max-display="4"
              :account-id="row.id"
              :preferred-group-ids="row.preferred_group_ids"
              :interactive="true"
              @toggle-preferred="handleTogglePreferred(row, $event.groupId, $event.preferred)"
            />
          </template>
          <template #header-usage="{ column }">
            <div class="flex items-center">
              <span>{{ column.label }}</span>
              <HelpTooltip :content="t('admin.accounts.usageWindowsHint')" width-class="w-72" />
            </div>
          </template>
          <template #cell-usage="{ row }">
            <AccountUsageCell
              :account="row"
              :today-stats="todayStatsByAccountId[String(row.id)] ?? null"
              :today-stats-loading="todayStatsLoading"
              :batched-usage="usageBatchByAccountId[String(row.id)] ?? null"
              :batched-usage-error="usageBatchErrorByAccountId[String(row.id)] ?? null"
              :batched-usage-loading="usageBatchLoadingByAccountId[String(row.id)] === true"
              :request-batched-usage="isDesktopViewport ? queueBatchedUsage : null"
              @account-updated="handleAccountUpdated"
              @account-error="handleAccountError"
              @usage-loaded="handleAccountUsageLoaded(row.id, $event)"
            />
          </template>
          <template #cell-proxy="{ row }">
            <div class="flex flex-col gap-1">
              <div v-if="proxyGroupForRow(row)" class="flex min-w-0 flex-col gap-0.5">
                <div class="flex min-w-0 items-center gap-1.5">
                  <Icon name="server" size="sm" class="shrink-0 text-primary-500" />
                  <span class="truncate text-sm font-medium text-gray-700 dark:text-gray-200">{{ proxyGroupForRow(row)?.name }}</span>
                </div>
                <span class="text-xs text-gray-500 dark:text-dark-400">
                  {{ t('admin.accounts.proxyGroupSummary', {
                    count: proxyGroupForRow(row)?.member_count ?? proxyGroupForRow(row)?.proxy_ids?.length ?? 0,
                    limit: proxyGroupForRow(row)?.per_ip_concurrency ?? 0
                  }) }}
                </span>
              </div>
              <div v-else-if="row.proxy" class="flex items-center gap-2">
                <span class="text-sm text-gray-700 dark:text-gray-300">{{ row.proxy.name }}</span>
                <span v-if="row.proxy.country_code" class="text-xs text-gray-500 dark:text-gray-400">
                  ({{ row.proxy.country_code }})
                </span>
              </div>
              <span v-else class="text-sm text-gray-400 dark:text-dark-500">-</span>
              <div v-if="!proxyGroupForRow(row) && row.proxy && row.proxy.expires_at" class="flex items-center gap-2 text-xs">
                <span class="text-gray-600 dark:text-gray-300">{{ formatDateTime(row.proxy.expires_at) }}</span>
                <span :class="proxyExpiryBadge(row.proxy)">{{ proxyExpiryText(row.proxy) }}</span>
              </div>
              <div v-if="row.proxy_fallback_origin_id" class="flex items-center gap-1">
                <span class="inline-flex items-center px-1.5 py-0.5 rounded text-xs font-medium bg-yellow-100 text-yellow-800 dark:bg-yellow-900 dark:text-yellow-200" :title="t('admin.accounts.fallbackActiveTip', { origin: row.proxy_fallback_origin_name })">
                  {{ t('admin.accounts.fallbackActive') }}
                </span>
                <button class="text-xs px-1.5 py-0.5 rounded border border-gray-300 dark:border-dark-600 text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-dark-700" @click="onRevertFallback(row)">{{ t('admin.accounts.revertProxy') }}</button>
              </div>
            </div>
          </template>
          <template #cell-rate_multiplier="{ row }">
            <div
              class="flex flex-col gap-0.5"
              :class="scope === 'upstream' ? 'items-center text-center' : ''"
            >
              <span
                class="inline-flex items-center gap-1 text-sm font-mono text-gray-700 dark:text-gray-300"
                :class="scope === 'upstream' ? 'justify-center' : ''"
              >
                <span>{{ formatMultiplier(row.rate_multiplier ?? 1) }}x</span>
                <span
                  v-if="row.extra?.upstream_billing_rate_sync_enabled === true"
                  class="inline-flex cursor-help text-emerald-600 dark:text-emerald-400"
                  :aria-label="t('admin.accounts.upstreamBilling.syncedRateTooltip')"
                  :title="t('admin.accounts.upstreamBilling.syncedRateTooltip')"
                  data-testid="account-rate-sync-indicator"
                ><Icon name="sync" size="xs" /></span>
              </span>
              <UpstreamImagePricingSummary
                v-if="scope === 'upstream' && hasUsableImagePricing(row)"
                :pricing="row.upstream_image_pricing"
              />
              <UpstreamVideoPricingSummary
                v-if="scope === 'upstream' && hasUsableVideoPricing(row)"
                :pricing="row.upstream_video_pricing"
              />
            </div>
          </template>
          <template #header-upstream_billing_rate="{ column }">
            <div class="flex items-center gap-1">
              <span>{{ column.label }}</span>
              <span @click.stop>
                <HelpTooltip :content="t('admin.accounts.upstreamBilling.trustWarning')" width-class="w-80" />
              </span>
            </div>
          </template>
          <template #cell-upstream_billing_rate="{ row }">
            <UpstreamBillingRateCell
              :account="row"
              :global-probe-enabled="upstreamBillingProbeGloballyEnabled"
              :now="upstreamBillingNow"
              :probing="probingUpstreamBilling.has(row.id)"
              @probe="handleProbeUpstreamBilling(row)"
            />
          </template>
          <template #cell-priority="{ row }">
            <AccountPriorityCell
              v-if="row.upstream_config_id == null || row.upstream_key_id == null"
              :account="row"
              @updated="handleAccountUpdated"
              @error="(message: string) => appStore.showError(message)"
            />
            <span v-else class="text-sm text-gray-700 dark:text-gray-300">{{ row.priority }}</span>
          </template>
          <template #header-scheduler_score="{ column }">
            <div class="flex items-center">
              <span>{{ column.label }}</span>
              <HelpTooltip :content="t('admin.accounts.schedulerScore.hint')" width-class="w-80" />
            </div>
          </template>
          <template #cell-scheduler_score="{ row }">
            <div v-if="getSchedulerScoreRows(row).length" class="flex min-w-[7rem] flex-col gap-0.5 font-mono text-[11px] leading-4">
              <div
                v-for="score in getSchedulerScoreRows(row)"
                :key="String(score.group_id)"
                class="flex items-center gap-1 whitespace-nowrap text-gray-700 dark:text-gray-300"
                :title="`${formatSchedulerScoreGroup(score)} / ${formatSchedulerScore(score.base_score)} / ${formatStickySchedulerScore(score)}`"
              >
                <span class="max-w-[4.75rem] truncate text-gray-500 dark:text-dark-400">{{ formatSchedulerScoreGroup(score) }}</span>
                <span class="text-gray-300 dark:text-gray-600">/</span>
                <span>{{ formatSchedulerScore(score.base_score) }}</span>
                <span class="text-gray-300 dark:text-gray-600">/</span>
                <span class="text-primary-700 dark:text-primary-300">{{ formatStickySchedulerScore(score) }}</span>
                <button
                  v-if="score.factors?.length || score.adaptive_scheduling"
                  type="button"
                  class="ml-0.5 inline-flex rounded p-1 text-gray-500 transition-colors hover:bg-gray-100 hover:text-primary-700 focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary-500 dark:text-dark-400 dark:hover:bg-dark-700 dark:hover:text-primary-300"
                  aria-haspopup="dialog"
                  :aria-label="t('admin.accounts.schedulerScore.showFactorsFor', { account: row.name, group: formatSchedulerScoreGroup(score) })"
                  :title="t('admin.accounts.schedulerScore.showFactors')"
                  @click.stop="selectedSchedulerScore = { accountName: row.name, score }"
                >
                  <Icon name="infoCircle" size="xs" aria-hidden="true" />
                </button>
              </div>
            </div>
            <span v-else class="text-sm text-gray-400 dark:text-dark-500">-</span>
          </template>
          <template #cell-last_used_at="{ value }">
            <span class="text-sm text-gray-500 dark:text-dark-400">{{ formatRelativeTime(value) }}</span>
          </template>
          <template #cell-created_at="{ value }">
            <span class="text-sm text-gray-500 dark:text-dark-400">{{ formatDateTime(value) }}</span>
          </template>
          <template #cell-expires_at="{ row, value }">
            <div class="flex flex-col items-start gap-1">
              <span class="text-sm text-gray-500 dark:text-dark-400">{{ formatExpiresAt(value) }}</span>
              <div v-if="isExpired(value) || (row.auto_pause_on_expired && value)" class="flex items-center gap-1">
                <span
                  v-if="isExpired(value)"
                  class="inline-flex items-center rounded-md bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-700 dark:bg-amber-900/30 dark:text-amber-300"
                >
                  {{ t('admin.accounts.expired') }}
                </span>
                <span
                  v-if="row.auto_pause_on_expired && value"
                  class="inline-flex items-center rounded-md bg-emerald-100 px-2 py-0.5 text-xs font-medium text-emerald-700 dark:bg-emerald-900/30 dark:text-emerald-300"
                >
                  {{ t('admin.accounts.autoPauseOnExpired') }}
                </span>
              </div>
            </div>
          </template>
          <template #cell-actions="{ row }">
            <div class="flex items-center gap-1">
              <button
                v-if="props.scope === 'upstream' && row.upstream_key_id && canUseAccountAction(row, 'probe_key')"
                :disabled="probingKeyIDs.has(row.upstream_key_id)"
                @click="handleProbeUpstreamKey(row)"
                class="flex flex-col items-center gap-0.5 rounded-lg p-1.5 text-amber-600 transition-colors hover:bg-amber-50 disabled:cursor-wait disabled:opacity-60 dark:text-amber-400 dark:hover:bg-amber-900/20"
                :title="t('admin.upstreamManagement.actions.probeTip')"
                data-test="upstream-probe-action"
              >
                <Icon
                  :name="probingKeyIDs.has(row.upstream_key_id) ? 'refresh' : 'play'"
                  size="sm"
                  :class="probingKeyIDs.has(row.upstream_key_id) ? 'animate-spin' : ''"
                />
                <span class="text-xs">{{ t('admin.upstreamManagement.actions.probe') }}</span>
              </button>
              <button
                v-if="props.scope === 'upstream' && row.upstream_key_id && canUseAccountAction(row, 'toggle_observation')"
                :disabled="togglingObservationKeyIDs.has(row.upstream_key_id)"
                @click="handleToggleUpstreamObservation(row)"
                class="flex flex-col items-center gap-0.5 rounded-lg p-1.5 transition-colors disabled:cursor-wait disabled:opacity-60"
                :class="row.upstream_health?.observation_enabled === true
                  ? 'text-rose-600 hover:bg-rose-50 dark:text-rose-400 dark:hover:bg-rose-900/20'
                  : 'text-sky-600 hover:bg-sky-50 dark:text-sky-400 dark:hover:bg-sky-900/20'"
                :title="row.upstream_health?.observation_enabled === true
                  ? t('admin.upstreamManagement.actions.cancelObservationTip')
                  : t('admin.upstreamManagement.actions.observationTip')"
                data-test="upstream-observation-action"
              >
                <Icon
                  :name="togglingObservationKeyIDs.has(row.upstream_key_id)
                    ? 'refresh'
                    : row.upstream_health?.observation_enabled === true ? 'eyeOff' : 'eye'"
                  size="sm"
                  :class="togglingObservationKeyIDs.has(row.upstream_key_id) ? 'animate-spin' : ''"
                />
                <span class="text-xs">
                  {{ row.upstream_health?.observation_enabled === true
                    ? t('admin.upstreamManagement.actions.cancelObservation')
                    : t('admin.upstreamManagement.actions.observation') }}
                </span>
              </button>
              <button
                v-if="props.scope === 'upstream' && row.upstream_key_id && canUseAccountAction(row, 'events')"
                @click="openUpstreamKeyEvents(row)"
                class="flex flex-col items-center gap-0.5 rounded-lg p-1.5 text-gray-500 transition-colors hover:bg-gray-100 hover:text-gray-900 dark:hover:bg-dark-700 dark:hover:text-white"
                :title="t('admin.upstreamManagement.actions.events')"
              >
                <Icon name="menu" size="sm" />
                <span class="text-xs">{{ t('admin.upstreamManagement.actions.events') }}</span>
              </button>
              <button v-if="canUseAccountAction(row, 'edit')" @click="handleEdit(row)" class="flex flex-col items-center gap-0.5 rounded-lg p-1.5 text-gray-500 transition-colors hover:bg-gray-100 hover:text-primary-600 dark:hover:bg-dark-700 dark:hover:text-primary-400">
                <svg class="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="1.5"><path stroke-linecap="round" stroke-linejoin="round" d="M16.862 4.487l1.687-1.688a1.875 1.875 0 112.652 2.652L10.582 16.07a4.5 4.5 0 01-1.897 1.13L6 18l.8-2.685a4.5 4.5 0 011.13-1.897l8.932-8.931zm0 0L19.5 7.125M18 14v4.75A2.25 2.25 0 0115.75 21H5.25A2.25 2.25 0 013 18.75V8.25A2.25 2.25 0 015.25 6H10" /></svg>
                <span class="text-xs">{{ t('common.edit') }}</span>
              </button>
              <button v-if="props.scope !== 'upstream'" @click="handleDelete(row)" class="flex flex-col items-center gap-0.5 rounded-lg p-1.5 text-gray-500 transition-colors hover:bg-red-50 hover:text-red-600 dark:hover:bg-red-900/20 dark:hover:text-red-400">
                <svg class="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="1.5"><path stroke-linecap="round" stroke-linejoin="round" d="M14.74 9l-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 01-2.244 2.077H8.084a2.25 2.25 0 01-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 00-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 013.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 00-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 00-7.5 0" /></svg>
                <span class="text-xs">{{ t('common.delete') }}</span>
              </button>
              <button @click="openMenu(row, $event)" class="flex flex-col items-center gap-0.5 rounded-lg p-1.5 text-gray-500 transition-colors hover:bg-gray-100 hover:text-gray-900 dark:hover:bg-dark-700 dark:hover:text-white">
                <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.5"><path stroke-linecap="round" stroke-linejoin="round" d="M6.75 12a.75.75 0 11-1.5 0 .75.75 0 011.5 0zM12.75 12a.75.75 0 11-1.5 0 .75.75 0 011.5 0zM18.75 12a.75.75 0 11-1.5 0 .75.75 0 011.5 0z" /></svg>
                <span class="text-xs">{{ t('common.more') }}</span>
              </button>
            </div>
          </template>
        </DataTable>
        </div>
      </template>
      <template #pagination><Pagination v-if="pagination.total > 0" :page="pagination.page" :total="pagination.total" :page-size="pagination.page_size" @update:page="handlePageChange" @update:pageSize="handlePageSizeChange" /></template>
    </TablePageLayout>
    <BaseDialog
      :show="selectedSchedulerScore !== null"
      :title="t('admin.accounts.schedulerScore.factorBreakdown')"
      width="wide"
      :close-on-click-outside="true"
      @close="selectedSchedulerScore = null"
    >
      <div v-if="selectedSchedulerScore" class="space-y-4 text-sm">
        <div>
          <p class="break-words font-medium">{{ selectedSchedulerScore.accountName }} · {{ formatSchedulerScoreGroup(selectedSchedulerScore.score) }}</p>
          <p class="mt-1 text-gray-600 dark:text-dark-300">{{ t('admin.accounts.schedulerScore.snapshotHint') }}</p>
        </div>
        <dl class="grid grid-cols-2 gap-3 rounded-lg bg-gray-50 p-3 dark:bg-dark-800 sm:grid-cols-4">
          <div>
            <dt>{{ t('admin.accounts.schedulerScore.baseShort') }}</dt>
            <dd class="font-mono">{{ formatSchedulerScore(selectedSchedulerScore.score.base_score) }}</dd>
          </div>
          <div>
            <dt>{{ t('admin.accounts.schedulerScore.stickyShort') }}</dt>
            <dd class="font-mono">{{ formatStickySchedulerScore(selectedSchedulerScore.score) }}</dd>
          </div>
          <div v-if="selectedSchedulerScore.score.candidate_pool_size != null">
            <dt>{{ t('admin.accounts.schedulerScore.candidatePoolSize') }}</dt>
            <dd class="font-mono">{{ selectedSchedulerScore.score.candidate_pool_size }}</dd>
          </div>
          <div v-if="selectedSchedulerScore.score.algorithm_version">
            <dt>{{ t('admin.accounts.schedulerScore.algorithmVersion') }}</dt>
            <dd class="break-all font-mono">{{ selectedSchedulerScore.score.algorithm_version }}</dd>
          </div>
          <div v-if="selectedSchedulerScore.score.candidate_pool_fingerprint" class="col-span-full">
            <dt>{{ t('admin.accounts.schedulerScore.candidatePoolFingerprint') }}</dt>
            <dd class="break-all font-mono text-xs">{{ selectedSchedulerScore.score.candidate_pool_fingerprint }}</dd>
          </div>
        </dl>
        <AdaptiveSchedulingStatus
          v-if="selectedSchedulerScore.score.adaptive_scheduling"
          :snapshot="selectedSchedulerScore.score.adaptive_scheduling"
          :model="params.scheduler_model"
          expanded
        />
        <ul class="divide-y divide-gray-100 dark:divide-dark-700">
          <li v-for="factor in selectedSchedulerScore.score.factors" :key="factor.name" :data-factor="factor.name" class="space-y-1.5 py-2">
            <div class="flex items-center justify-between gap-2">
              <span class="break-words font-medium">{{ formatSchedulerFactorName(factor) }}</span>
              <span class="shrink-0 text-xs" :class="factor.available && !factor.stale ? 'text-emerald-700 dark:text-emerald-400' : 'text-amber-700 dark:text-amber-400'">
                {{ formatSchedulerFactorStatus(factor) }}
              </span>
            </div>
            <dl class="grid grid-cols-2 gap-x-3 gap-y-1 text-xs text-gray-600 dark:text-dark-300 sm:grid-cols-4">
              <div>
                <dt>{{ t(factor.name === 'quota_headroom' ? 'admin.accounts.schedulerScore.weekRemaining' : 'admin.accounts.schedulerScore.raw') }}</dt>
                <dd class="font-mono">{{ formatSchedulerRaw(factor) }}</dd>
              </div>
              <div>
                <dt>{{ t('admin.accounts.schedulerScore.normalized') }}</dt>
                <dd class="font-mono">{{ formatSchedulerScore(factor.normalized) }}</dd>
              </div>
              <div>
                <dt>{{ t('admin.accounts.schedulerScore.weight') }}</dt>
                <dd class="font-mono">{{ formatSchedulerScore(factor.weight) }}</dd>
              </div>
              <div>
                <dt>{{ t('admin.accounts.schedulerScore.contribution') }}</dt>
                <dd class="font-mono font-semibold">{{ formatSchedulerContribution(factor.contribution) }}</dd>
              </div>
            </dl>
            <p v-if="factor.reason && factor.rate_source !== 'oauth_default'" class="text-xs text-gray-600 dark:text-dark-300">{{ formatSchedulerFactorReason(factor.reason) }}</p>
            <p v-if="factor.name === 'upstream_multiplier' && factor.available && factor.raw != null" class="text-xs font-medium">
              {{ formatSchedulerRate(factor) }}
            </p>
            <p v-if="factor.name === 'upstream_multiplier'" class="text-xs text-gray-600 dark:text-dark-300">{{ t(factor.preferred_exempt ? 'admin.accounts.schedulerScore.preferredExempt' : 'admin.accounts.schedulerScore.upstreamContribution') }}</p>
          </li>
        </ul>
      </div>
    </BaseDialog>
    <CreateAccountModal :show="showCreate" :proxies="proxies" :groups="groups" @close="showCreate = false" @created="handleAccountsCreated" />
    <EditAccountModal
      :show="showEdit"
      :account="edAcc"
      :proxies="proxies"
      :groups="groups"
      :mode="props.scope === 'upstream' ? 'upstream' : 'ordinary'"
      @close="showEdit = false"
      @updated="handleAccountUpdated"
      @refresh-list="handleManagedModelSyncRefresh"
    />
    <ReAuthAccountModal :show="showReAuth" :account="reAuthAcc" @close="closeReAuthModal" @reauthorized="handleAccountUpdated" />
    <AccountTestModal :show="showTest" :account="testingAcc" @close="closeTestModal" />
    <AccountStatsModal :show="showStats" :account="statsAcc" @close="closeStatsModal" />
    <ScheduledTestsPanel :show="showSchedulePanel" :account-id="scheduleAcc?.id ?? null" :model-options="scheduleModelOptions" @close="closeSchedulePanel" />
    <AccountActionMenu :show="menu.show" :account="menu.acc" :anchor-rect="menu.anchorRect" @close="closeMenu" @test="handleTest" @stats="handleViewStats" @schedule="handleSchedule" @rate-trend="handleRateTrend" @duplicate="handleDuplicateAccount" @reauth="handleReAuth" @refresh-token="handleRefresh" @recover-state="handleRecoverState" @reset-quota="handleResetQuota" @set-privacy="handleSetPrivacy" @create-spark-shadow="handleCreateSparkShadow" />
    <SyncFromCrsModal :show="showSync" @close="showSync = false" @synced="reload" />
    <ImportDataModal :show="showImportData" @close="showImportData = false" @imported="handleDataImported" />
    <BulkEditAccountModal
      :show="showBulkEdit"
      :account-ids="selIds"
      :selected-platforms="selPlatforms"
      :selected-types="selTypes"
      :target="bulkEditTarget ?? undefined"
      :proxies="filterRealProxies(proxies)"
      :groups="groups"
      :mode="props.scope === 'upstream' ? 'upstream' : 'ordinary'"
      @close="showBulkEdit = false"
      @updated="handleBulkUpdated"
    />
    <TempUnschedStatusModal :show="showTempUnsched" :account="tempUnschedAcc" @close="showTempUnsched = false" @reset="handleTempUnschedReset" />
    <ConfirmDialog :show="showDeleteDialog" :title="t('admin.accounts.deleteAccount')" :message="t('admin.accounts.deleteConfirm', { name: deletingAcc?.name })" :confirm-text="t('common.delete')" :cancel-text="t('common.cancel')" :danger="true" @confirm="confirmDelete" @cancel="showDeleteDialog = false" />
    <ConfirmDialog :show="showCreateShadowDialog" :title="t('admin.accounts.createSparkShadow')" :message="t('admin.accounts.createSparkShadowConfirm', { name: creatingShadowAcc?.name })" @confirm="confirmCreateSparkShadow" @cancel="showCreateShadowDialog = false" />
    <ConfirmDialog :show="showExportDataDialog" :title="t('admin.accounts.dataExport')" :message="t('admin.accounts.dataExportConfirmMessage')" :confirm-text="t('admin.accounts.dataExportConfirm')" :cancel-text="t('common.cancel')" @confirm="handleExportData" @cancel="showExportDataDialog = false">
      <label class="flex items-center gap-2 text-sm text-gray-700 dark:text-gray-300">
        <input type="checkbox" class="h-4 w-4 rounded border-gray-300 text-primary-600 focus:ring-primary-500" v-model="includeProxyOnExport" />
        <span>{{ t('admin.accounts.dataExportIncludeProxies') }}</span>
      </label>
    </ConfirmDialog>
    <ErrorPassthroughRulesModal :show="showErrorPassthrough" @close="showErrorPassthrough = false" />
    <TLSFingerprintProfilesModal :show="showTLSFingerprintProfiles" @close="showTLSFingerprintProfiles = false" />
    <TotpStepUpDialog :controller="accountExportStepUp" />
    <UpstreamKeyEventsDialog
      ref="upstreamKeyEventsDialogRef"
      :show="showUpstreamKeyEvents"
      :key-id="upstreamKeyEventsAccount?.upstream_key_id ?? null"
      :key-label="upstreamKeyEventsAccount?.name"
      @close="closeUpstreamKeyEvents"
    />
    <UpstreamRateTrendDialog
      :show="showUpstreamRateTrend"
      :account="upstreamRateTrendAccount"
      @close="closeUpstreamRateTrend"
    />
    <UpstreamManagementSettingsDialog
      :show="showUpstreamManagementSettings"
      @close="showUpstreamManagementSettings = false"
      @saved="handleUpstreamManagementSettingsSaved"
    />
    <UpstreamManagementSettingsDialog
      :show="showUpstreamProbeSettings"
      :probe-only="true"
      @close="showUpstreamProbeSettings = false"
    />
    <OpenAIOAuthModelMismatchRulesDialog
      :show="showOpenAIOAuthModelMismatchRules"
      @close="showOpenAIOAuthModelMismatchRules = false"
    />
  </AppLayout>
</template>

<script setup lang="ts">
import { computed, defineAsyncComponent, onMounted, onUnmounted, reactive, ref, toRaw, watch } from 'vue'
import { useDebounceFn, useIntervalFn } from '@vueuse/core'
import { useI18n } from 'vue-i18n'
import { useRoute } from 'vue-router'
import { useAppStore } from '@/stores/app'
import { useAuthStore } from '@/stores/auth'
import { adminAPI } from '@/api/admin'
import upstreamManagementAPI, { type UpstreamAccountPage } from '@/api/admin/upstreamManagement'
import { CONCRETE_PLATFORM_OPTIONS } from '@/constants/platforms'
import { useTableLoader } from '@/composables/useTableLoader'
import { setPersistedPageSize } from '@/composables/usePersistedPageSize'
import { useSwipeSelect, type SwipeSelectVirtualContext } from '@/composables/useSwipeSelect'
import { useTableSelection } from '@/composables/useTableSelection'
import { useStepUp, isStepUpBlocked, isStepUpCancelled, stepUpBlockReason } from '@/composables/useStepUp'
import TotpStepUpDialog from '@/components/auth/TotpStepUpDialog.vue'
import AppLayout from '@/components/layout/AppLayout.vue'
import TablePageLayout from '@/components/layout/TablePageLayout.vue'
import BaseDialog from '@/components/common/BaseDialog.vue'
import DataTable from '@/components/common/DataTable.vue'
import HelpTooltip from '@/components/common/HelpTooltip.vue'
import Pagination from '@/components/common/Pagination.vue'
import ConfirmDialog from '@/components/common/ConfirmDialog.vue'
import Toggle from '@/components/common/Toggle.vue'
import AccountTableActions from '@/components/admin/account/AccountTableActions.vue'
import AccountTableFilters from '@/components/admin/account/AccountTableFilters.vue'
import AccountBulkActionsBar from '@/components/admin/account/AccountBulkActionsBar.vue'
import AccountActionMenu from '@/components/admin/account/AccountActionMenu.vue'
import type { SelectOption } from '@/components/common/Select.vue'
import AccountStatusIndicator from '@/components/account/AccountStatusIndicator.vue'
import UpstreamHealthCell from '@/components/account/UpstreamHealthCell.vue'
import UpstreamProtectionStatus from '@/components/account/UpstreamProtectionStatus.vue'
import AccountUsageCell from '@/components/account/AccountUsageCell.vue'
import AccountTodayStatsCell from '@/components/account/AccountTodayStatsCell.vue'
import AccountQualityCell from '@/components/account/AccountQualityCell.vue'
import AccountGroupsCell from '@/components/account/AccountGroupsCell.vue'
import AccountCapacityCell from '@/components/account/AccountCapacityCell.vue'
import UpstreamBillingRateCell from '@/components/account/UpstreamBillingRateCell.vue'
import AdaptiveSchedulingStatus from '@/components/account/AdaptiveSchedulingStatus.vue'
import { adaptiveDeadline } from '@/utils/adaptiveScheduling'
import UpstreamImagePricingSummary from '@/components/account/UpstreamImagePricingSummary.vue'
import UpstreamVideoPricingSummary from '@/components/account/UpstreamVideoPricingSummary.vue'
import UpstreamModelMappingCell from '@/components/account/UpstreamModelMappingCell.vue'
import AutoRefreshCountdownLabel from '@/components/account/AutoRefreshCountdownLabel.vue'
import { hasUsableUpstreamVideoCapability } from '@/utils/upstreamVideoCapability'
import AccountPriorityCell from '@/components/account/AccountPriorityCell.vue'
import PlatformTypeBadge from '@/components/common/PlatformTypeBadge.vue'
import Icon from '@/components/icons/Icon.vue'
import { fetchAllAccountIds } from '@/utils/accountSelection'
import { mergeRuntimeFields } from '@/utils/accountRuntimeState'
import { buildAccountUsageRefreshKey } from '@/utils/accountUsageRefresh'
import { formatDateTime, formatRelativeTime } from '@/utils/format'
import { proxyExpiryBadgeClass, proxyExpiryLabelKey } from '@/utils/proxyExpiry'
import { filterRealProxies } from '@/utils/proxy'
import { extractApiErrorMessage, extractApiErrorMetadata, extractI18nErrorMessage } from '@/utils/apiError'
import { replaceEqualDeep } from '@/utils/replaceEqualDeep'
import { sanitizeUrl } from '@/utils/url'
import { getFloatingPanelPosition } from '@/utils/floatingPanel'
import { formatMultiplier } from '@/utils/formatters'
import { escapeCsvCell } from '@/utils/csv'
import type { Column } from '@/components/common/types'
import type { Account, AccountListItem, AccountPlatform, AccountQualityFilter, AccountQualityStats, AccountSchedulerGroupScore, AccountSchedulerScoreFactor, AccountType, AccountUsageInfo, Proxy as AccountProxy, ProxyListItem, AdminGroup, WindowStats, ClaudeModel, UpstreamBillingProbeSnapshot } from '@/types'

const CreateAccountModal = defineAsyncComponent(() => import('@/components/account/CreateAccountModal.vue'))
const EditAccountModal = defineAsyncComponent(() => import('@/components/account/EditAccountModal.vue'))
const BulkEditAccountModal = defineAsyncComponent(() => import('@/components/account/BulkEditAccountModal.vue'))
const SyncFromCrsModal = defineAsyncComponent(() => import('@/components/account/SyncFromCrsModal.vue'))
const TempUnschedStatusModal = defineAsyncComponent(() => import('@/components/account/TempUnschedStatusModal.vue'))
const ImportDataModal = defineAsyncComponent(() => import('@/components/admin/account/ImportDataModal.vue'))
const ReAuthAccountModal = defineAsyncComponent(() => import('@/components/admin/account/ReAuthAccountModal.vue'))
const AccountTestModal = defineAsyncComponent(() => import('@/components/admin/account/AccountTestModal.vue'))
const AccountStatsModal = defineAsyncComponent(() => import('@/components/admin/account/AccountStatsModal.vue'))
const ScheduledTestsPanel = defineAsyncComponent(() => import('@/components/admin/account/ScheduledTestsPanel.vue'))
const UpstreamKeyEventsDialog = defineAsyncComponent(() => import('@/components/admin/account/UpstreamKeyEventsDialog.vue'))
const UpstreamRateTrendDialog = defineAsyncComponent(() => import('@/components/admin/account/UpstreamRateTrendDialog.vue'))
const UpstreamManagementSettingsDialog = defineAsyncComponent(() => import('@/components/admin/account/UpstreamManagementSettingsDialog.vue'))
const OpenAIOAuthModelMismatchRulesDialog = defineAsyncComponent(() => import('@/components/admin/account/OpenAIOAuthModelMismatchRulesDialog.vue'))
const ErrorPassthroughRulesModal = defineAsyncComponent(() => import('@/components/admin/ErrorPassthroughRulesModal.vue'))
const TLSFingerprintProfilesModal = defineAsyncComponent(() => import('@/components/admin/TLSFingerprintProfilesModal.vue'))

const upstreamImagePricingStatus = (account: Account) => {
  const pricing = account.upstream_image_pricing
  if (!pricing) return t('admin.accounts.upstreamImagePricing.statusUnavailable')
  if (pricing.stale) return t('admin.accounts.upstreamImagePricing.statusStale')
  if (pricing.status === 'partial') return t('admin.accounts.upstreamImagePricing.statusPartial')
  if (pricing.status === 'available') return t('admin.accounts.upstreamImagePricing.statusAvailable')
  return t('admin.accounts.upstreamImagePricing.statusUnavailable')
}

const upstreamImagePricingBadgeClass = (account: Account) => [
  'mt-0.5 inline-flex w-fit items-center rounded px-1.5 py-0.5 text-[10px] font-medium',
  account.upstream_image_pricing?.stale || account.upstream_image_pricing?.status === 'partial'
    ? 'bg-amber-100 text-amber-700 dark:bg-amber-900/40 dark:text-amber-300'
    : 'bg-emerald-100 text-emerald-700 dark:bg-emerald-900/40 dark:text-emerald-300'
]

const upstreamImagePricingTooltip = (account: Account) => {
  const pricing = account.upstream_image_pricing
  if (!pricing) return ''
  const complete = [pricing.final_cost_1k, pricing.final_cost_2k, pricing.final_cost_4k]
    .filter((value) => value !== null && value !== undefined && Number.isFinite(value)).length
  return t('admin.accounts.upstreamImagePricing.badgeTitle', {
    status: upstreamImagePricingStatus(account),
    complete,
    source: pricing.pricing_source === 'builtin_default'
      ? t('admin.accounts.upstreamImagePricing.sourceBuiltinDefault')
      : pricing.pricing_source === 'mixed'
        ? t('admin.accounts.upstreamImagePricing.sourceMixed')
        : t('admin.accounts.upstreamImagePricing.sourceUpstream'),
    observedAt: pricing.observed_at
      ? formatDateTime(pricing.observed_at)
      : t('admin.accounts.upstreamImagePricing.notObserved')
  })
}

const hasUpstreamImageCapability = (account: Account) => {
  const pricing = account.upstream_image_pricing
  return Boolean(pricing?.supported && !pricing.stale && (pricing.status === 'available' || pricing.status === 'partial'))
}

const hasUsableImagePricing = (account: Account) => {
  const pricing = account.upstream_image_pricing
  return Boolean(hasUpstreamImageCapability(account) && pricing?.effective_rate_multiplier !== null && pricing?.effective_rate_multiplier !== undefined)
}

const hasUpstreamVideoCapability = (account: Account) => {
  return hasUsableUpstreamVideoCapability(account)
}

const hasUsableVideoPricing = (account: Account) => {
  return hasUsableUpstreamVideoCapability(account)
}

const hasUpstreamLongContext = (account: Account) => {
  const state = account.upstream_long_context
  return Boolean(state?.status === 'known' && state.enabled && !state.stale)
}

const upstreamVideoPricingTooltip = (account: Account) => {
  const pricing = account.upstream_video_pricing
  if (!pricing) return ''
  return t('admin.accounts.upstreamVideoPricing.badgeTitle', {
    status: pricing.stale ? t('admin.accounts.upstreamVideoPricing.statusStale') : pricing.status,
    observedAt: pricing.observed_at ? formatDateTime(pricing.observed_at) : t('admin.accounts.upstreamImagePricing.notObserved')
  })
}

const upstreamLongContextTooltip = (account: Account) => {
  const state = account.upstream_long_context
  if (!state) return ''
  return t('admin.accounts.upstreamLongContext.tooltip', {
    source: state.source,
    observedAt: state.observed_at ? formatDateTime(state.observed_at) : t('admin.accounts.upstreamImagePricing.notObserved')
  })
}

const props = withDefaults(defineProps<{
  scope?: 'all' | 'ordinary' | 'upstream'
}>(), {
  scope: 'all'
})

const { t, te } = useI18n()
const route = useRoute()
const appStore = useAppStore()
const authStore = useAuthStore()

const showUpstreamManagementSettings = ref(false)
const showUpstreamProbeSettings = ref(false)
const showOpenAIOAuthModelMismatchRules = ref(false)
const probingKeyIDs = reactive(new Set<number>())
const togglingObservationKeyIDs = reactive(new Set<number>())
const togglingPreferredAccounts = reactive(new Set<string>())
const showUpstreamKeyEvents = ref(false)
const upstreamKeyEventsAccount = ref<Account | null>(null)
const showUpstreamRateTrend = ref(false)
const upstreamRateTrendAccount = ref<Account | null>(null)

const proxies = ref<ProxyListItem[]>([])
const proxyGroupForRow = (account: AccountListItem) => {
  const binding = account.proxy_binding
  if (binding?.binding_type === 'proxy_ip_group' || account.proxy_binding_type === 'proxy_ip_group') {
    return {
      id: binding?.proxy_ip_group_id ?? account.proxy_ip_group?.id ?? 0,
      name: binding?.name ?? account.proxy_ip_group?.name ?? String(account.proxy_id ?? ''),
      member_count: binding?.member_count ?? account.proxy_ip_group?.member_count,
      proxy_ids: binding?.proxy_ids ?? account.proxy_ip_group?.proxy_ids,
      per_ip_concurrency: binding?.per_ip_concurrency ?? account.proxy_ip_group?.per_ip_concurrency ?? 0
    }
  }
  return account.proxy_binding_type === 'proxy' ? null : account.proxy_ip_group ?? null
}
const groups = ref<AdminGroup[]>([])
const groupsByID = computed(() => new Map(groups.value.map(group => [group.id, group])))
const accountGroupsForRow = (account: Pick<AccountListItem, 'group_ids'>): AdminGroup[] => {
  const groupIDs = account.group_ids ?? []
  if (groupIDs.length === 0) return []
  return groupIDs
    .map(id => groupsByID.value.get(id))
    .filter((group): group is AdminGroup => Boolean(group))
    .sort((left, right) => left.sort_order - right.sort_order || left.id - right.id)
}
const accountTableRef = ref<HTMLElement | null>(null)
const dataTableRef = ref<InstanceType<typeof DataTable> | null>(null)
type AccountBulkEditTarget =
  | {
      mode: 'selected'
      accountIds: number[]
      selectedPlatforms: AccountPlatform[]
      selectedTypes: AccountType[]
    }
  | {
      mode: 'filtered'
      filters: {
        platform?: string
        type?: string
        status?: string
        group?: string
        search?: string
        privacy_mode?: string
        sort_by?: string
        sort_order?: AccountSortOrder
      }
      previewCount: number
      selectedPlatforms: AccountPlatform[]
      selectedTypes: AccountType[]
    }
const accountSelectionMetadata = reactive(new Map<number, { platform: AccountPlatform; type: AccountType }>())
const selPlatforms = computed<AccountPlatform[]>(() => {
  const platforms = new Set<AccountPlatform>()
  selIds.value.forEach((id) => {
    const metadata = accountSelectionMetadata.get(id)
    if (metadata) platforms.add(metadata.platform)
  })
  return [...platforms]
})
const selTypes = computed<AccountType[]>(() => {
  const types = new Set<AccountType>()
  selIds.value.forEach((id) => {
    const metadata = accountSelectionMetadata.get(id)
    if (metadata) types.add(metadata.type)
  })
  return [...types]
})
const showCreate = ref(false)
const showEdit = ref(false)
const showSync = ref(false)
const showImportData = ref(false)
const showExportDataDialog = ref(false)
const includeProxyOnExport = ref(true)
const showBulkEdit = ref(false)
const bulkEditTarget = ref<AccountBulkEditTarget | null>(null)
const showTempUnsched = ref(false)
const showDeleteDialog = ref(false)
const showCreateShadowDialog = ref(false)
const showReAuth = ref(false)
const showTest = ref(false)
const showStats = ref(false)
const showErrorPassthrough = ref(false)
const showTLSFingerprintProfiles = ref(false)

// Proxy account counts change whenever accounts are created, deleted, imported
// or rebound, so reload them each time a proxy-picking dialog opens. Only a
// response newer than the last applied one is used, so a slow older response
// never overwrites fresher counts, while a failed newer request does not
// discard an older success; a failed refresh keeps the previous list.
let proxiesLoadSeq = 0
let proxiesAppliedSeq = 0
const loadProxies = async (): Promise<void> => {
  const seq = ++proxiesLoadSeq
  try {
    const list = await adminAPI.proxies.getAllWithCount()
    if (seq > proxiesAppliedSeq) {
      proxiesAppliedSeq = seq
      proxies.value = list
    }
  } catch (error: unknown) {
    console.error('Failed to load proxies:', error)
  }
}
watch([showCreate, showEdit, showBulkEdit], (open: boolean[], wasOpen: boolean[] | undefined) => {
  if (open.some((isOpen: boolean, i: number) => isOpen && !wasOpen?.[i])) void loadProxies()
})
// Batch creation can partially succeed and keep the dialog open for the
// remaining items, so refresh counts on every successful creation too.
const handleAccountsCreated = (): void => {
  void reload()
  void loadProxies()
}

const edAcc = ref<Account | null>(null)
const tempUnschedAcc = ref<Account | null>(null)
const deletingAcc = ref<Account | null>(null)
const creatingShadowAcc = ref<Account | null>(null)
const reAuthAcc = ref<Account | null>(null)
const testingAcc = ref<Account | null>(null)
const statsAcc = ref<Account | null>(null)
const showSchedulePanel = ref(false)
const scheduleAcc = ref<Account | null>(null)
const scheduleModelOptions = ref<SelectOption[]>([])
const togglingSchedulable = ref<number | null>(null)
const menu = reactive<{show:boolean, acc:Account|null, anchorRect:DOMRect|null}>({ show: false, acc: null, anchorRect: null })
const exportingData = ref(false)
const probingUpstreamBilling = reactive(new Set<number>())
const upstreamBillingEligibility = reactive(new Map<number, boolean>())
const syncingUpstreamGroup = reactive(new Set<number>())
const upstreamBillingProbeGloballyEnabled = ref<boolean | undefined>(undefined)
const upstreamBillingNow = ref(Date.now())
const upstreamBillingRateETag = ref<string | null>(null)
const upstreamBillingRateRefreshing = ref(false)
let upstreamBillingRateAbortController: AbortController | null = null
let lastUpstreamBillingSortRefreshMinute = -1
useIntervalFn(() => { upstreamBillingNow.value = Date.now() }, 60_000)

// Account tools dropdown
const showAccountToolsDropdown = ref(false)
const accountToolsDropdownRef = ref<HTMLElement | null>(null)
const accountToolsTriggerRef = ref<HTMLElement | null>(null)
const accountToolsDropdownPosition = reactive({
  top: null as number | null,
  bottom: null as number | null,
  left: 16,
  width: 320,
  maxHeight: 0
})
const accountToolsDropdownStyle = computed(() => ({
  top: accountToolsDropdownPosition.top == null ? 'auto' : `${accountToolsDropdownPosition.top}px`,
  bottom: accountToolsDropdownPosition.bottom == null ? 'auto' : `${accountToolsDropdownPosition.bottom}px`,
  left: `${accountToolsDropdownPosition.left}px`,
  width: `${accountToolsDropdownPosition.width}px`
}))
const hiddenColumns = reactive<Set<string>>(new Set())
const DEFAULT_HIDDEN_COLUMNS = ['today_stats', 'quality_stats', 'proxy', 'notes', 'scheduler_score', 'rate_multiplier']
const PREVIOUS_QUALITY_COLUMNS_VERSION = 'quality-stats-hidden-by-default-v2'

type AccountScope = 'all' | 'ordinary' | 'upstream'
type ViewPreferenceStorageConfig = {
  storageKey: string
  versionKey: string
  currentVersion: string
  sortStorageKey: string
  autoRefreshStorageKey: string
  filterStorageKey: string
}

const getViewPreferenceStorageConfig = (scope: AccountScope = props.scope): ViewPreferenceStorageConfig => {
  if (scope === 'upstream') {
    return {
      storageKey: 'upstream-account-hidden-columns',
      versionKey: 'upstream-account-hidden-columns-version',
      currentVersion: 'health-quality-today-visible-v1',
      sortStorageKey: 'upstream-account-table-sort',
      autoRefreshStorageKey: 'upstream-account-auto-refresh',
      filterStorageKey: 'upstream-account-filter-values'
    }
  }
  return {
    storageKey: 'account-hidden-columns',
    versionKey: 'account-hidden-columns-version',
    currentVersion: 'quality-stats-merged-v3',
    sortStorageKey: 'account-table-sort',
    autoRefreshStorageKey: 'account-auto-refresh',
    filterStorageKey: 'account-filter-values'
  }
}
const viewPreferenceStorage = computed(() => getViewPreferenceStorageConfig(props.scope))

// Account filter settings
type AccountFilterValues = {
  platform: string
  status: string
}
const loadInitialAccountFilterValues = (scope: AccountScope = props.scope): AccountFilterValues => {
  const fallback: AccountFilterValues = { platform: '', status: '' }
  try {
    const raw = localStorage.getItem(getViewPreferenceStorageConfig(scope).filterStorageKey)
    if (!raw) return fallback
    const parsed: unknown = JSON.parse(raw)
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) return fallback
    const values = parsed as Record<string, unknown>
    return {
      platform: typeof values.platform === 'string' && CONCRETE_PLATFORM_OPTIONS.some(option => option.value === values.platform)
        ? values.platform : '',
      status: typeof values.status === 'string' && ['active', 'inactive', 'error', 'rate_limited', 'temp_unschedulable', 'unschedulable'].includes(values.status)
        ? values.status : ''
    }
  } catch {
    return fallback
  }
}

// Sorting settings
type AccountSortOrder = 'asc' | 'desc'
type AccountSortState = {
  sort_by: string
  sort_order: AccountSortOrder
}
const ACCOUNT_SORTABLE_KEYS = new Set([
  'id',
  'name',
  'status',
  'schedulable',
  'priority',
  'rate_multiplier',
  'upstream_billing_rate',
  'last_used_at',
  'created_at',
  'expires_at'
])
const loadAccountSortState = (scope: AccountScope = props.scope): AccountSortState => {
  const fallback: AccountSortState = { sort_by: 'name', sort_order: 'asc' }
  try {
    const raw = localStorage.getItem(getViewPreferenceStorageConfig(scope).sortStorageKey)
    if (!raw) return fallback
    const parsed = JSON.parse(raw) as { key?: string; order?: string }
    const key = typeof parsed.key === 'string' ? parsed.key : ''
    if (!ACCOUNT_SORTABLE_KEYS.has(key)) return fallback
    return {
      sort_by: key,
      sort_order: parsed.order === 'desc' ? 'desc' : 'asc'
    }
  } catch {
    return fallback
  }
}
const sortState = reactive<AccountSortState>(loadAccountSortState())
const saveAccountSortState = (scope: AccountScope = props.scope) => {
  try {
    localStorage.setItem(
      getViewPreferenceStorageConfig(scope).sortStorageKey,
      JSON.stringify({ key: sortState.sort_by, order: sortState.sort_order })
    )
  } catch (error) {
    console.error('Failed to save account sort settings:', error)
  }
}

// Auto refresh settings
const showAutoRefreshDropdown = ref(false)
const autoRefreshDropdownRef = ref<HTMLElement | null>(null)
const autoRefreshIntervals = [5, 10, 15, 30] as const
const autoRefreshEnabled = ref(false)
const autoRefreshIntervalSeconds = ref<(typeof autoRefreshIntervals)[number]>(30)
const autoRefreshDeadline = ref(0)
const autoRefreshETag = ref<string | null>(null)
const autoRefreshFetching = ref(false)
let autoRefreshRequestGeneration = 0
let lastSuccessfulAccountEvaluationGeneration = -1
let accountListDisposed = false
const loadedAccountListContext = ref('')
const manualRefreshing = ref(false)
let manualRefreshPromise: Promise<void> | null = null
let accountRefreshFlight: { context: string; controller: AbortController; promise: Promise<boolean> } | null = null
const AUTO_REFRESH_SILENT_WINDOW_MS = 15000
let autoRefreshSilentUntil = 0
const hasPendingListSync = ref(false)
const todayStatsByAccountId = ref<Record<string, WindowStats>>({})
const todayStatsLoading = ref(false)
const todayStatsError = ref<string | null>(null)
const todayStatsReqSeq = ref(0)
const todayStatsSnapshotKey = ref('')
const todayStatsLastRefreshedAt = ref(0)
const qualityStatsByAccountId = ref<Record<string, AccountQualityStats>>({})
const qualityStatsLoading = ref(false)
const qualityStatsError = ref<string | null>(null)
const qualityStatsReqSeq = ref(0)
const qualityStatsSnapshotKey = ref('')
const qualityStatsETag = ref<string | null>(null)
const qualityStatsLastRefreshedAt = ref(0)
const qualityStatsLastAttemptAt = ref(0)
let inlineQualityContext = ''
let inlineQualityKeys = new Map<string, number | null | undefined>()
const qualityEvaluationNow = ref(Date.now())
let qualityBoundaryTimer: ReturnType<typeof setTimeout> | null = null
let qualityClockOffsetMs = 0
const upstreamKeyEventsDialogRef = ref<{ refresh: () => Promise<void> } | null>(null)
let qualityStatsAbortController: AbortController | null = null
let qualityFlight: { key: string; forced: boolean; sequence: number; promise: Promise<void> } | null = null
let qualityForcedFollowup: { key: string; promise: Promise<void> } | null = null
const pendingTodayStatsRefresh = ref(false)
const TODAY_STATS_REFRESH_INTERVAL_MS = 30_000
const QUALITY_STATS_REFRESH_INTERVAL_MS = 60_000

const hasFutureAccountTimestamp = (value: string | null | undefined): boolean => {
  if (!value) return false
  const timestamp = new Date(value).getTime()
  return Number.isFinite(timestamp) && timestamp > qualityEvaluationNow.value
}

const getAccountQualityActivityOverride = (account: Account): 'paused' | 'unassigned' | null => {
  if (
    account.status !== 'active'
    || !account.schedulable
    || account.upstream_scheduling_enabled === false
    || hasFutureAccountTimestamp(account.temp_unschedulable_until)
    || hasFutureAccountTimestamp(account.rate_limit_reset_at)
    || hasFutureAccountTimestamp(account.overload_until)
  ) {
    return 'paused'
  }
  const groupCount = account.group_ids?.length ?? account.groups?.length ?? 0
  return groupCount === 0 ? 'unassigned' : null
}

const scheduleQualityBoundary = () => {
  if (qualityBoundaryTimer) clearTimeout(qualityBoundaryTimer)
  qualityBoundaryTimer = null
  const now = Date.now() + qualityClockOffsetMs
  if (!document.hidden) qualityEvaluationNow.value = now
  const next = accounts.value.flatMap(account => [account.temp_unschedulable_until, account.rate_limit_reset_at, account.overload_until])
    .map(value => value ? Date.parse(value) : NaN)
    .filter(value => Number.isFinite(value) && value > now)
    .reduce((earliest, value) => Math.min(earliest, value), Infinity)
  if (Number.isFinite(next)) qualityBoundaryTimer = setTimeout(scheduleQualityBoundary, Math.min(2_147_483_647, Math.max(1, next - now)))
}

const updateQualityEvaluationTime = (evaluatedAt?: string, evaluationRequestedAt?: number) => {
  const parsed = evaluatedAt ? Date.parse(evaluatedAt) : NaN
  // The server evaluates at request start. Response latency must advance the
  // estimated server clock rather than postpone status expiration.
  qualityClockOffsetMs = Number.isFinite(parsed) && typeof evaluationRequestedAt === 'number' && Number.isFinite(evaluationRequestedAt)
    ? parsed - evaluationRequestedAt
    : 0
  scheduleQualityBoundary()
}

const isAccountQualityBaselineMuted = (account: Account): boolean => {
  if (getAccountQualityActivityOverride(account)) return true
  return (qualityStatsByAccountId.value[String(account.id)]?.activity.successful_request_count ?? 0) === 0
}

const desktopViewportQuery = '(min-width: 768px)'
const isDesktopViewport = ref(
  typeof window === 'undefined' ? true : window.matchMedia(desktopViewportQuery).matches
)
let desktopViewportMediaQuery: MediaQueryList | null = null
let desktopViewportListener: ((event: MediaQueryListEvent) => void) | null = null

const usageBatchByAccountId = ref<Record<string, AccountUsageInfo | null>>({})
const usageBatchErrorByAccountId = ref<Record<string, string | null>>({})
const usageBatchLoadingByAccountId = ref<Record<string, boolean>>({})
const usageBatchRequestTokenByAccountId = ref<Record<string, number>>({})
const usageBatchCache = new Map<number, { data: AccountUsageInfo; ts: number; refreshKey: string }>()
const USAGE_BATCH_CACHE_TTL = 5 * 60 * 1000
const pendingUsageBatchIds = new Set<number>()
const pendingForcedUsageBatchIds = new Set<number>()
let usageBatchFlushTimer: ReturnType<typeof setTimeout> | null = null
let usageBatchRequestToken = 0
let usageBatchGeneration = 0
const inFlightUsageBatch = new Map<number, { token: number; force: boolean }>()
const forcedUsageBatchFollowups = new Set<number>()

const buildDefaultTodayStats = (): WindowStats => ({
  requests: 0,
  tokens: 0,
  cost: 0,
  standard_cost: 0,
  user_cost: 0
})

const accountSupportsBatchUsage = (account: Account) => {
  if (account.platform === 'anthropic') {
    return account.type === 'oauth' || account.type === 'setup-token'
  }
  if (account.platform === 'gemini') return true
  if (account.platform === 'antigravity') return account.type === 'oauth'
  if (account.platform === 'openai') return account.type === 'oauth'
  if (account.platform === 'grok') return account.type === 'oauth'
  return false
}

const setUsageBatchState = (accountID: number, usage: AccountUsageInfo | null, error: string | null) => {
  const key = String(accountID)
  usageBatchByAccountId.value = {
    ...usageBatchByAccountId.value,
    [key]: usage
  }
  usageBatchErrorByAccountId.value = {
    ...usageBatchErrorByAccountId.value,
    [key]: error
  }
}

const handleAccountUsageLoaded = (accountID: number, usage: AccountUsageInfo) => {
  if (usageBatchByAccountId.value[String(accountID)] === usage) return
  setUsageBatchState(accountID, usage, null)
}

const flushUsageBatchGroup = async (
  accountIDs: number[],
  force: boolean,
  refreshKeys: Map<number, string>
) => {
  const generation = usageBatchGeneration

  if (accountIDs.length === 0) return

  const requestTokensByAccount = accountIDs.reduce<Record<string, number>>((acc, accountID) => {
    acc[String(accountID)] = usageBatchRequestTokenByAccountId.value[String(accountID)] ?? 0
    return acc
  }, {})
  for (const accountID of accountIDs) {
    inFlightUsageBatch.set(accountID, { token: requestTokensByAccount[String(accountID)], force })
  }

  try {
    const result = await adminAPI.accounts.getBatchUsage(accountIDs, force)
    if (generation !== usageBatchGeneration) return

    const usageMap = result.usage ?? {}
    const errorMap = result.errors ?? {}
    const now = Date.now()
    const nextUsage = { ...usageBatchByAccountId.value }
    const nextErrors = { ...usageBatchErrorByAccountId.value }
    const nextLoading = { ...usageBatchLoadingByAccountId.value }

    for (const accountID of accountIDs) {
      const key = String(accountID)
      if ((usageBatchRequestTokenByAccountId.value[key] ?? 0) !== requestTokensByAccount[key]) {
        continue
      }
      const usage = usageMap[key] ?? null
      nextUsage[key] = usage
      nextErrors[key] = errorMap[key] ?? null
      nextLoading[key] = false
      if (usage) {
        usageBatchCache.set(accountID, { data: usage, ts: now, refreshKey: refreshKeys.get(accountID) ?? '' })
      } else {
        usageBatchCache.delete(accountID)
      }
    }

    usageBatchByAccountId.value = nextUsage
    usageBatchErrorByAccountId.value = nextErrors
    usageBatchLoadingByAccountId.value = nextLoading
  } catch (error) {
    if (generation !== usageBatchGeneration) return
    const nextErrors = { ...usageBatchErrorByAccountId.value }
    const nextLoading = { ...usageBatchLoadingByAccountId.value }
    for (const accountID of accountIDs) {
      const key = String(accountID)
      if ((usageBatchRequestTokenByAccountId.value[key] ?? 0) !== requestTokensByAccount[key]) {
        continue
      }
      nextErrors[key] = 'Failed'
      nextLoading[key] = false
    }
    usageBatchErrorByAccountId.value = nextErrors
    usageBatchLoadingByAccountId.value = nextLoading
    console.error('Failed to load account usage batch:', error)
  } finally {
    if (generation === usageBatchGeneration) {
      const followupIDs = new Set<number>()
      for (const accountID of accountIDs) {
        if (inFlightUsageBatch.get(accountID)?.token !== requestTokensByAccount[String(accountID)]) continue
        inFlightUsageBatch.delete(accountID)
        if (forcedUsageBatchFollowups.delete(accountID)) followupIDs.add(accountID)
      }
      // Finish the current upstream fetch before issuing the one required forced refresh.
      // Multiple clicks share this followup; they never cancel and restart upstream usage.
      if (followupIDs.size) queueUsageBatchAccounts(accounts.value.filter(account => followupIDs.has(account.id)), { force: true })
    }
  }
}

const flushQueuedUsageBatch = async () => {
  usageBatchFlushTimer = null
  const normalIDs = Array.from(pendingUsageBatchIds)
  const forcedIDs = Array.from(pendingForcedUsageBatchIds)
  const refreshKeys = new Map(accounts.value.map(account => [account.id, buildAccountUsageRefreshKey(account)]))
  pendingUsageBatchIds.clear()
  pendingForcedUsageBatchIds.clear()
  await Promise.all([
    flushUsageBatchGroup(normalIDs, false, refreshKeys),
    flushUsageBatchGroup(forcedIDs, true, refreshKeys)
  ])
}

const queueUsageBatchAccounts = (candidateAccounts: Account[], options?: { force?: boolean }) => {
  if (!isDesktopViewport.value) return
  if (hiddenColumns.has('usage')) return

  const force = options?.force === true
  const nextUsage = { ...usageBatchByAccountId.value }
  const nextErrors = { ...usageBatchErrorByAccountId.value }
  const nextLoading = { ...usageBatchLoadingByAccountId.value }
  const nextTokens = { ...usageBatchRequestTokenByAccountId.value }
  const now = Date.now()
  let changed = false
  let queued = false

  for (const account of candidateAccounts) {
    if (!accountSupportsBatchUsage(account)) continue
    const accountID = account.id
    const key = String(accountID)

    if (force) {
      if (pendingForcedUsageBatchIds.has(accountID)) continue
      if (pendingUsageBatchIds.delete(accountID)) {
        pendingForcedUsageBatchIds.add(accountID)
        continue
      }
      const inFlight = inFlightUsageBatch.get(accountID)
      if (inFlight) {
        if (!inFlight.force) forcedUsageBatchFollowups.add(accountID)
        continue
      }
      usageBatchCache.delete(accountID)
    } else {
      if (pendingForcedUsageBatchIds.has(accountID) || pendingUsageBatchIds.has(accountID)) continue
      const inFlight = inFlightUsageBatch.get(accountID)
      if (inFlight) {
        // Page changes prune visible state but must not restart upstream usage.
        // Restore ownership so its response can populate a row that becomes visible again.
        nextLoading[key] = true
        nextTokens[key] = inFlight.token
        changed = true
        continue
      }
      const cached = usageBatchCache.get(accountID)
      if (
        cached &&
        cached.refreshKey === buildAccountUsageRefreshKey(account) &&
        now - cached.ts < USAGE_BATCH_CACHE_TTL
      ) {
        nextUsage[key] = cached.data
        nextErrors[key] = null
        nextLoading[key] = false
        changed = true
        continue
      }
      if (nextLoading[key] === true) continue
    }

    nextErrors[key] = null
    nextLoading[key] = true
    nextTokens[key] = ++usageBatchRequestToken
    const batch = force ? pendingForcedUsageBatchIds : pendingUsageBatchIds
    batch.add(accountID)
    changed = true
    queued = true
  }

  if (changed) {
    usageBatchByAccountId.value = nextUsage
    usageBatchErrorByAccountId.value = nextErrors
    usageBatchLoadingByAccountId.value = nextLoading
    usageBatchRequestTokenByAccountId.value = nextTokens
  }

  if (!queued) return

  if (usageBatchFlushTimer !== null) return
  usageBatchFlushTimer = setTimeout(() => {
    void flushQueuedUsageBatch()
  }, 0)
}

const queueVisibleBatchedUsage = (options?: { force?: boolean }) => {
  queueUsageBatchAccounts(accounts.value, options)
}

const queueBatchedUsage = (account: Account, options?: { force?: boolean }) => {
  // Initial row mounts arrive one-by-one. The first request collects every visible
  // eligible account so loading/error/token state and the HTTP call are committed once.
  // Once a row has a snapshot, use the refresh key from the cell that
  // requested the update. The list may still hold the previous snapshot.
  if (options?.force === true || usageBatchCache.has(account.id)) {
    queueUsageBatchAccounts([account], options)
    return
  }
  queueVisibleBatchedUsage()
}

const refreshTodayStatsBatch = async (options?: { force?: boolean }) => {
  // Why this checks both columns:
  // - today_stats column shows dedicated today's metrics.
  // - usage column also embeds today's stats for Key/Bedrock rows.
  // So we only skip fetching when BOTH columns are hidden.
  if (hiddenColumns.has('today_stats') && hiddenColumns.has('usage')) {
    todayStatsLoading.value = false
    todayStatsError.value = null
    return
  }

  const accountIDs = [...new Set(accounts.value.map(account => account.id))].sort((a, b) => a - b)
  const snapshotKey = accountIDs.join(',')
  if (accountIDs.length === 0) {
    todayStatsReqSeq.value += 1
    todayStatsSnapshotKey.value = ''
    todayStatsLastRefreshedAt.value = 0
    todayStatsByAccountId.value = {}
    todayStatsError.value = null
    todayStatsLoading.value = false
    return
  }

  const sameSnapshot = todayStatsSnapshotKey.value === snapshotKey
  if (
    options?.force !== true
    && sameSnapshot
    && Date.now() - todayStatsLastRefreshedAt.value < TODAY_STATS_REFRESH_INTERVAL_MS
  ) {
    return
  }
  if (!sameSnapshot) {
    todayStatsSnapshotKey.value = snapshotKey
    todayStatsByAccountId.value = {}
  }

  const reqSeq = ++todayStatsReqSeq.value
  todayStatsLoading.value = true
  todayStatsError.value = null
  todayStatsLastRefreshedAt.value = Date.now()

  try {
    const result = await adminAPI.accounts.getBatchTodayStats(accountIDs)
    if (reqSeq !== todayStatsReqSeq.value) return
    const serverStats = result.stats ?? {}
    const nextStats: Record<string, WindowStats> = {}
    for (const accountID of accountIDs) {
      const key = String(accountID)
      nextStats[key] = serverStats[key] ?? buildDefaultTodayStats()
    }
    todayStatsByAccountId.value = nextStats
  } catch (error) {
    if (reqSeq !== todayStatsReqSeq.value) return
    todayStatsError.value = 'Failed'
    console.error('Failed to load account today stats:', error)
  } finally {
    if (reqSeq === todayStatsReqSeq.value) {
      todayStatsLoading.value = false
    }
  }
}

const cancelAccountQualityRequest = () => {
  if (qualityStatsAbortController) {
    qualityStatsAbortController.abort()
    qualityStatsLastRefreshedAt.value = 0
    // An aborted attempt must not throttle the next page's first evaluation.
    qualityStatsLastAttemptAt.value = 0
  }
  qualityStatsAbortController = null
  qualityFlight = null
  qualityForcedFollowup = null
  qualityStatsReqSeq.value += 1
  qualityStatsLoading.value = false
}

const refreshAccountQualityBatch = async (options?: { force?: boolean }): Promise<void> => {
  // The upstream list evaluates and includes quality in the same request/snapshot.
  if (props.scope === 'upstream') return
  const key = `${accountListContextKey.value}:${accounts.value.map(account => account.id).sort((a, b) => a - b).join(',')}`
  if (qualityFlight?.key === key) {
    const flight = qualityFlight
    if (!options?.force || flight.forced) return flight.promise
    if (qualityForcedFollowup?.key === key) return qualityForcedFollowup.promise
    const promise = flight.promise.then(async () => {
      if (accountListDisposed || qualityStatsReqSeq.value !== flight.sequence || props.scope === 'upstream') return
      return refreshAccountQualityBatch({ force: true })
    }).finally(() => {
      if (qualityForcedFollowup?.promise === promise) qualityForcedFollowup = null
    })
    qualityForcedFollowup = { key, promise }
    return promise
  }
  const promise = fetchAccountQualityBatch(options).finally(() => {
    if (qualityFlight?.promise === promise) qualityFlight = null
  })
  qualityFlight = { key, forced: options?.force === true, sequence: qualityStatsReqSeq.value, promise }
  return promise
}

const fetchAccountQualityBatch = async (options?: { force?: boolean }) => {
  if (hiddenColumns.has('quality_stats')) {
    cancelAccountQualityRequest()
    qualityStatsError.value = null
    return
  }

  const accountIDs = [...new Set(accounts.value.map(account => account.id))].sort((a, b) => a - b)
  const snapshotKey = accountIDs.join(',')
  if (!snapshotKey) {
    cancelAccountQualityRequest()
    qualityStatsSnapshotKey.value = ''
    qualityStatsETag.value = null
    qualityStatsLastRefreshedAt.value = 0
    qualityStatsLastAttemptAt.value = 0
    qualityStatsByAccountId.value = {}
    qualityStatsError.value = null
    return
  }

  const sameSnapshot = qualityStatsSnapshotKey.value === snapshotKey
  if (
    options?.force !== true
    && sameSnapshot
    && (Date.now() - qualityStatsLastRefreshedAt.value < QUALITY_STATS_REFRESH_INTERVAL_MS
      || Date.now() - qualityStatsLastAttemptAt.value < 5000)
  ) {
    return
  }

  qualityStatsAbortController?.abort()
  const controller = new AbortController()
  qualityStatsAbortController = controller
  const reqSeq = ++qualityStatsReqSeq.value
  if (!sameSnapshot) {
    qualityStatsSnapshotKey.value = snapshotKey
    qualityStatsETag.value = null
    qualityStatsByAccountId.value = {}
  }
  qualityStatsLoading.value = true
  qualityStatsError.value = null
  qualityStatsLastAttemptAt.value = Date.now()

  try {
    const result = await adminAPI.accounts.getBatchQualityStats(accountIDs, {
      signal: controller.signal,
      etag: sameSnapshot ? qualityStatsETag.value : null
    })
    if (controller.signal.aborted || reqSeq !== qualityStatsReqSeq.value) return
    if (result.etag) qualityStatsETag.value = result.etag
    if (!result.notModified) qualityStatsByAccountId.value = replaceEqualDeep(qualityStatsByAccountId.value, result.data?.stats ?? {})
    qualityStatsLastRefreshedAt.value = Date.now()
  } catch (error: any) {
    if (controller.signal.aborted || reqSeq !== qualityStatsReqSeq.value || error?.code === 'ERR_CANCELED') return
    qualityStatsError.value = t('admin.accounts.quality.loadFailed')
    console.error('Failed to load account quality stats:', error)
  } finally {
    if (reqSeq === qualityStatsReqSeq.value) {
      qualityStatsLoading.value = false
      if (qualityStatsAbortController === controller) qualityStatsAbortController = null
    }
  }
}

const autoRefreshIntervalLabel = (sec: number) => {
  if (sec === 5) return t('admin.accounts.refreshInterval5s')
  if (sec === 10) return t('admin.accounts.refreshInterval10s')
  if (sec === 15) return t('admin.accounts.refreshInterval15s')
  if (sec === 30) return t('admin.accounts.refreshInterval30s')
  return `${sec}s`
}

const selectedSchedulerScore = ref<{ accountName: string; score: AccountSchedulerGroupScore } | null>(null)

const formatSchedulerScore = (value: number | null | undefined): string => {
  if (value == null || !Number.isFinite(value)) return '—'
  return value.toFixed(6).replace(/\.?0+$/, '')
}

const formatSchedulerContribution = (value: number | null | undefined): string => {
  const formatted = formatSchedulerScore(value)
  return value != null && value > 0 && formatted !== '0' && formatted !== '—' ? `+${formatted}` : formatted
}

const formatStickySchedulerScore = (score: AccountSchedulerGroupScore): string => {
  if (!score) return '-'
  if (score.sticky_score_infinity) return '+∞'
  return formatSchedulerScore(score.sticky_score)
}

const getSchedulerScoreRows = (account: Account): AccountSchedulerGroupScore[] => {
  const groupRows = Array.isArray(account.scheduler_scores)
    ? account.scheduler_scores.filter(score => score.group_id != null)
    : []
  if (groupRows.length) return groupRows
  // 未分组账号没有分组维度分数，回退展示后端返回的基础分
  if (account.scheduler_score) {
    return [{ group_id: null, ...account.scheduler_score }]
  }
  return []
}

const formatSchedulerScoreGroup = (score: AccountSchedulerGroupScore): string => {
  if ('group_name' in score && score.group_name) return score.group_name
  if ('group_id' in score && score.group_id != null) return `#${score.group_id}`
  return t('admin.accounts.schedulerScore.ungrouped')
}

const formatSchedulerFactorName = (factor: AccountSchedulerScoreFactor): string => {
  const key = `admin.accounts.schedulerScore.factors.${factor.name}`
  return te(key) ? t(key) : factor.name
}

const formatSchedulerRaw = (factor: AccountSchedulerScoreFactor): string => {
  if (!factor.available || factor.raw == null) return '—'
  return factor.name === 'quota_headroom' ? formatSchedulerScore(factor.raw * 100) + '%' : formatSchedulerScore(factor.raw)
}

const formatSchedulerRate = (factor: AccountSchedulerScoreFactor): string => {
  const rate = formatMultiplier(factor.raw ?? 0)
  const key = 'admin.accounts.schedulerScore.rateSources.' + factor.rate_source
  if (factor.rate_source && te(key)) return t(key, { rate })
  return t(factor.reason === 'billing_rate_fallback' ? 'admin.upstreamManagement.adaptive.defaultRate' : 'admin.upstreamManagement.adaptive.actualRate', { rate })
}

const formatSchedulerFactorStatus = (factor: AccountSchedulerScoreFactor): string => {
  if (factor.stale) return t('admin.accounts.schedulerScore.statusStale')
  if (!factor.available) return t('admin.accounts.schedulerScore.statusUnavailable')
  return t('admin.accounts.schedulerScore.statusAvailable')
}

const formatSchedulerFactorReason = (reason: string): string => {
  const key = `admin.accounts.schedulerScore.reasons.${reason}`
  return te(key) ? t(key) : t('admin.accounts.schedulerScore.reasons.unknown')
}

const loadSavedColumns = (scope: AccountScope = props.scope) => {
  const { storageKey, versionKey, currentVersion } = getViewPreferenceStorageConfig(scope)
  const isUpstream = scope === 'upstream'
  hiddenColumns.clear()
  try {
    const saved = localStorage.getItem(storageKey)
    if (saved) {
      const parsed = JSON.parse(saved) as string[]
      parsed.forEach(key => {
        hiddenColumns.add(key)
      })
      // Preserve explicit scheduler-score choices after its earlier migration; only legacy layouts need that default.
      const storedVersion = localStorage.getItem(versionKey)
      if (isUpstream && storedVersion !== currentVersion) {
        hiddenColumns.delete('upstream_health')
        hiddenColumns.delete('quality_stats')
        hiddenColumns.delete('today_stats')
        localStorage.setItem(storageKey, JSON.stringify([...hiddenColumns]))
        localStorage.setItem(versionKey, currentVersion)
      } else if (!isUpstream && storedVersion !== currentVersion) {
        if (storedVersion !== PREVIOUS_QUALITY_COLUMNS_VERSION) {
          if (storedVersion !== 'scheduler-score-hidden-by-default') {
            hiddenColumns.add('scheduler_score')
          }
          hiddenColumns.add('quality_stats_1h')
          hiddenColumns.add('quality_stats')
        }
        const hadVisibleQualityColumn =
          !hiddenColumns.has('quality_stats_1h') || !hiddenColumns.has('quality_stats')
        hiddenColumns.delete('quality_stats_1h')
        if (hadVisibleQualityColumn) hiddenColumns.delete('quality_stats')
        else hiddenColumns.add('quality_stats')
        localStorage.setItem(storageKey, JSON.stringify([...hiddenColumns]))
        localStorage.setItem(versionKey, currentVersion)
      } else if (!isUpstream && hiddenColumns.delete('quality_stats_1h')) {
        localStorage.setItem(storageKey, JSON.stringify([...hiddenColumns]))
      }
    } else {
      DEFAULT_HIDDEN_COLUMNS.forEach(key => {
        if (isUpstream && (
          key === 'today_stats'
          || key === 'quality_stats'
          || key === 'priority'
          || key === 'rate_multiplier'
        )) return
        hiddenColumns.add(key)
      })
      localStorage.setItem(storageKey, JSON.stringify([...hiddenColumns]))
      localStorage.setItem(versionKey, currentVersion)
    }
  } catch (e) {
    console.error('Failed to load saved columns:', e)
    DEFAULT_HIDDEN_COLUMNS.forEach(key => {
      if (isUpstream && (
        key === 'today_stats'
        || key === 'quality_stats'
        || key === 'priority'
        || key === 'rate_multiplier'
      )) return
      hiddenColumns.add(key)
    })
  }
}

const saveColumnsToStorage = (scope: AccountScope = props.scope) => {
  const { storageKey, versionKey, currentVersion } = getViewPreferenceStorageConfig(scope)
  try {
    localStorage.setItem(storageKey, JSON.stringify([...hiddenColumns]))
    localStorage.setItem(versionKey, currentVersion)
  } catch (e) {
    console.error('Failed to save columns:', e)
  }
}

const loadSavedAutoRefresh = (scope: AccountScope = props.scope) => {
  autoRefreshEnabled.value = false
  autoRefreshIntervalSeconds.value = 30
  autoRefreshDeadline.value = 0
  try {
    const saved = localStorage.getItem(getViewPreferenceStorageConfig(scope).autoRefreshStorageKey)
    if (!saved) return
    const parsed = JSON.parse(saved) as { enabled?: boolean; interval_seconds?: number }
    autoRefreshEnabled.value = parsed.enabled === true
    const interval = Number(parsed.interval_seconds)
    if (autoRefreshIntervals.includes(interval as any)) {
      autoRefreshIntervalSeconds.value = interval as any
    }
  } catch (e) {
    console.error('Failed to load saved auto refresh settings:', e)
  }
}

const saveAutoRefreshToStorage = (scope: AccountScope = props.scope) => {
  try {
    localStorage.setItem(
      getViewPreferenceStorageConfig(scope).autoRefreshStorageKey,
      JSON.stringify({
        enabled: autoRefreshEnabled.value,
        interval_seconds: autoRefreshIntervalSeconds.value
      })
    )
  } catch (e) {
    console.error('Failed to save auto refresh settings:', e)
  }
}

if (typeof window !== 'undefined') {
  loadSavedColumns()
  loadSavedAutoRefresh()
}

const setAutoRefreshEnabled = (enabled: boolean) => {
  autoRefreshEnabled.value = enabled
  saveAutoRefreshToStorage()
  if (enabled) {
    autoRefreshDeadline.value = Date.now() + autoRefreshIntervalSeconds.value * 1000
    resumeAutoRefresh()
  } else {
    pauseAutoRefresh()
    autoRefreshDeadline.value = 0
  }
}

const setAutoRefreshInterval = (seconds: (typeof autoRefreshIntervals)[number]) => {
  autoRefreshIntervalSeconds.value = seconds
  saveAutoRefreshToStorage()
  if (autoRefreshEnabled.value) {
    autoRefreshDeadline.value = Date.now() + seconds * 1000
  }
}

const toggleColumn = (key: string) => {
  const wasHidden = hiddenColumns.has(key)
  if (hiddenColumns.has(key)) {
    hiddenColumns.delete(key)
  } else {
    hiddenColumns.add(key)
  }
  saveColumnsToStorage()
  if ((key === 'today_stats' || key === 'usage') && wasHidden) {
    refreshTodayStatsBatch({ force: true }).catch((error) => {
      console.error('Failed to load account today stats after showing column:', error)
    })
  }
  if (key === 'quality_stats') {
    if (props.scope === 'upstream') {
      syncAccountListDerivedParams()
      invalidateAccountRefresh()
      void handleManualRefresh()
      return
    }
    if (wasHidden) {
      refreshAccountQualityBatch({ force: true }).catch((error) => {
        console.error('Failed to load account quality stats after showing column:', error)
      })
    } else {
      cancelAccountQualityRequest()
      qualityStatsError.value = null
    }
  }
  if (key === 'scheduler_score') {
    // The server only returns scheduler scores when this column is visible, so reload the current page immediately.
    syncAccountListDerivedParams()
    load().catch((error) => {
      console.error('Failed to reload accounts after toggling scheduler score column:', error)
    })
  }
}

const isColumnVisible = (key: string) => !hiddenColumns.has(key)

const applyInlineQuality = (page: UpstreamAccountPage, context: string) => {
  if (inlineQualityContext !== context) {
    inlineQualityContext = context
    qualityStatsByAccountId.value = {}
    qualityStatsLastRefreshedAt.value = 0
    inlineQualityKeys.clear()
  }
  qualityStatsLoading.value = false
  if (hiddenColumns.has('quality_stats')) {
    qualityStatsError.value = null
    return
  }
  qualityStatsLastAttemptAt.value = Date.now()
  if (page.quality_stats_status === 'ok' && page.quality_stats) {
    qualityStatsByAccountId.value = replaceEqualDeep(qualityStatsByAccountId.value, page.quality_stats)
    inlineQualityKeys = new Map(page.items.map(account => [String(account.id), account.upstream_key_id]))
    qualityStatsLastRefreshedAt.value = Date.now()
    qualityStatsError.value = null
  } else {
    const currentKeys = new Map(page.items.map(account => [String(account.id), account.upstream_key_id]))
    const retained = Object.fromEntries(Object.entries(qualityStatsByAccountId.value).filter(([id]) =>
      currentKeys.has(id) && inlineQualityKeys.has(id) && currentKeys.get(id) === inlineQualityKeys.get(id)
    ))
    qualityStatsByAccountId.value = replaceEqualDeep(qualityStatsByAccountId.value, retained)
    // Keep only this query's successful data; never borrow from a previous page/filter.
    qualityStatsError.value = t('admin.accounts.quality.loadFailed')
  }
}
const shouldIncludeSchedulerScore = () => isColumnVisible('scheduler_score')
const syncAccountListDerivedParams = () => {
  // Keep every load path, including auto-refresh and sorting, aligned with the current column visibility.
  const requestParams = params as any
  requestParams.include_scheduler_score = shouldIncludeSchedulerScore() ? '1' : '0'
  if (props.scope === 'upstream') requestParams.include_quality = isColumnVisible('quality_stats') ? '1' : '0'
  else delete requestParams.include_quality
}

const upstreamVisibleFilters = (filters: Record<string, unknown>) => {
  const visibleFilters = { ...filters }
  delete visibleFilters.type
  delete visibleFilters.privacy_mode
  delete visibleFilters.upstream_key_id
  return visibleFilters
}

const buildAccountListContext = (page: number, pageSize: number, filters: Record<string, unknown>) => {
  const effectiveFilters = props.scope === 'upstream' ? upstreamVisibleFilters(filters) : filters
  return JSON.stringify([props.scope, page, pageSize, Object.entries(effectiveFilters).sort(([left], [right]) => left.localeCompare(right))])
}

const invalidateAccountRefresh = () => {
  autoRefreshRequestGeneration += 1
  accountRefreshFlight?.controller.abort()
  accountRefreshFlight = null
  autoRefreshFetching.value = false
  autoRefreshETag.value = null
}

const reportAccountListError = (error: any, context: string, generation: number) => {
  if (accountListDisposed || generation !== autoRefreshRequestGeneration || context !== accountListContextKey.value) return
  if (error?.name === 'AbortError' || error?.name === 'CanceledError' || error?.code === 'ERR_CANCELED') return
  appStore.showError(t('admin.accounts.failedToLoad'))
}

const fetchAccounts = (page: number, pageSize: number, filters: Record<string, unknown>, options?: { signal?: AbortSignal }) => {
  if (props.scope === 'upstream') {
    const request = { page, page_size: pageSize, ...upstreamVisibleFilters(filters) }
    return options ? upstreamManagementAPI.listAccounts(request, options) : upstreamManagementAPI.listAccounts(request)
  }
  return options ? adminAPI.accounts.list(page, pageSize, filters as any, options) : adminAPI.accounts.list(page, pageSize, filters as any)
}

// Export/selection queries also use fetchAccounts; only table-owned requests advance
// the table generation or invalidate a background refresh.
const fetchAccountTablePage = async (page: number, pageSize: number, filters: Record<string, unknown>, options?: { signal?: AbortSignal }) => {
  invalidateAccountRefresh()
  const generation = autoRefreshRequestGeneration
  const snapshotFilters = { ...filters }
  const context = buildAccountListContext(page, pageSize, snapshotFilters)
  const result = await fetchAccounts(page, pageSize, snapshotFilters, options)
  if (accountListDisposed || options?.signal?.aborted || generation !== autoRefreshRequestGeneration || context !== accountListContextKey.value) {
    throw new DOMException('Obsolete account list request', 'AbortError')
  }
  loadedAccountListContext.value = context
  lastSuccessfulAccountEvaluationGeneration = generation
  updateQualityEvaluationTime((result as UpstreamAccountPage).evaluatedAt, (result as UpstreamAccountPage).evaluationRequestedAt)
  if (props.scope === 'upstream') applyInlineQuality(result as UpstreamAccountPage, context)
  return result
}

const routeSchedulerModel = computed(() => {
  const model = route?.query?.scheduler_model
  return typeof model === 'string' ? model.trim() : ''
})
const schedulerModel = ref(routeSchedulerModel.value)

const {
  items: accounts,
  loading,
  params,
  pagination,
  load: baseLoad,
  reload: baseReload
} = useTableLoader<AccountListItem, any>({
  fetchFn: fetchAccountTablePage,
  initialParams: {
    ...loadInitialAccountFilterValues(),
    group: '',
    search: '',
    preferred: '',
    quality_filter: '' as AccountQualityFilter | '',
    lite: '1',
    ...(schedulerModel.value ? { scheduler_model: schedulerModel.value } : {}),
    include_scheduler_score: shouldIncludeSchedulerScore() ? '1' : '0',
    sort_by: sortState.sort_by,
    sort_order: sortState.sort_order,
    ...(props.scope === 'upstream' && typeof route.query.upstream_config_id === 'string' && /^\d+$/.test(route.query.upstream_config_id)
      ? { upstream_config_id: Number(route.query.upstream_config_id) }
      : {}),
    ...(props.scope !== 'upstream' ? { type: '', privacy_mode: '' } : {}),
    ...(props.scope !== 'all' ? { scope: props.scope } : {})
  }
})

const accountListContextKey = computed(() => buildAccountListContext(pagination.page, pagination.page_size, params))
watch(accountListContextKey, (context) => {
  invalidateAccountRefresh()
  if (props.scope === 'upstream' && loadedAccountListContext.value !== context) {
    // Rows and counts belong to the successful query. A new page/filter must
    // never expose that query's rows to rendering, selection or export on failure.
    accounts.value = []
    pagination.total = 0
    pagination.pages = 0
  }
}, { flush: 'sync' })

const {
  selectedSet,
  selectedIds: selIds,
  allVisibleSelected,
  isSelected,
  setSelectedIds,
  select,
  deselect,
  toggle: toggleSel,
  clear: clearSelectedIds,
  removeMany: removeSelectedAccounts,
  toggleVisible,
  selectVisible: selectCurrentPage,
  batchUpdate
} = useTableSelection<AccountListItem>({
  rows: accounts,
  getId: (account) => account.id
})

const isAccountBillingProbeEligible = (account: Account) =>
  account.type === 'apikey' &&
  account.upstream_config_id == null &&
  account.upstream_key_id == null

const canSyncAccountUpstreamGroup = (account: AccountListItem) =>
  isAccountBillingProbeEligible(account) ||
  (account.platform === 'antigravity' && account.type === 'upstream' &&
    account.upstream_config_id == null && account.upstream_key_id == null)

watch(accounts, (rows) => {
  scheduleQualityBoundary()
  rows.forEach((account) => {
    upstreamBillingEligibility.set(account.id, isAccountBillingProbeEligible(account))
    adaptiveDeadline(account.adaptive_scheduling)
    adaptiveDeadline(account.scheduler_score?.adaptive_scheduling)
    account.scheduler_scores?.forEach(score => adaptiveDeadline(score.adaptive_scheduling))
    accountSelectionMetadata.set(account.id, { platform: account.platform, type: account.type })
  })
}, { immediate: true })

const selectedBillingProbeAccountIDs = computed(() =>
  selIds.value.filter((id) => upstreamBillingEligibility.get(id) === true)
)
const selectingAllResults = ref(false)
const selectedAllResultIDs = ref<Set<number> | null>(null)
const selectionRequestVersion = ref(0)
const allResultsSelected = computed(() => {
  const snapshot = selectedAllResultIDs.value
  if (!snapshot || snapshot.size === 0 || snapshot.size !== selectedSet.value.size) return false
  return Array.from(snapshot).every(id => selectedSet.value.has(id))
})

const clearSelection = () => {
  selectionRequestVersion.value++
  selectingAllResults.value = false
  selectedAllResultIDs.value = null
  clearSelectedIds()
}

watch(() => props.scope, (scope, previousScope) => {
  if (scope === previousScope) return
  usageBatchGeneration += 1
  if (usageBatchFlushTimer !== null) {
    clearTimeout(usageBatchFlushTimer)
    usageBatchFlushTimer = null
  }
  pendingUsageBatchIds.clear()
  pendingForcedUsageBatchIds.clear()
  inFlightUsageBatch.clear()
  forcedUsageBatchFollowups.clear()
  usageBatchByAccountId.value = {}
  usageBatchErrorByAccountId.value = {}
  usageBatchLoadingByAccountId.value = {}
  usageBatchRequestTokenByAccountId.value = {}
  loadSavedColumns(scope)
  Object.assign(params, loadInitialAccountFilterValues(scope))
  const nextSort = loadAccountSortState(scope)
  sortState.sort_by = nextSort.sort_by
  sortState.sort_order = nextSort.sort_order
  loadSavedAutoRefresh(scope)
  if (autoRefreshEnabled.value) {
    autoRefreshDeadline.value = Date.now() + autoRefreshIntervalSeconds.value * 1000
    resumeAutoRefresh()
  } else {
    pauseAutoRefresh()
  }
  clearSelection()
  showAccountToolsDropdown.value = false
  showAutoRefreshDropdown.value = false
  qualityStatsByAccountId.value = {}
  qualityStatsSnapshotKey.value = ''
  qualityStatsETag.value = null
  qualityStatsLastRefreshedAt.value = 0
  todayStatsByAccountId.value = {}
  todayStatsSnapshotKey.value = ''
  todayStatsLastRefreshedAt.value = 0
  autoRefreshETag.value = null
  invalidateAccountRefresh()
  accounts.value = []
  pagination.total = 0
  pagination.pages = 0
  params.scope = scope === 'all' ? undefined : scope
  params.sort_by = nextSort.sort_by
  params.sort_order = nextSort.sort_order
  syncAccountListDerivedParams()
  load().catch((error) => console.error('Failed to reload accounts after scope change:', error))
})

const selectPage = () => {
  selectCurrentPage()
}

const swipeVirtualContext: SwipeSelectVirtualContext = {
  getVirtualizer: () => dataTableRef.value?.virtualizer ?? null,
  getSortedData: () => dataTableRef.value?.sortedData ?? accounts.value,
  getRowId: (row: any) => row.id,
}

useSwipeSelect(accountTableRef, {
  isSelected,
  select,
  deselect,
  batchUpdate
}, swipeVirtualContext)

const resetAutoRefreshCache = () => {
  autoRefreshETag.value = null
  upstreamBillingRateETag.value = null
}

type AccountLoadOptions = {
  refreshTodayStats?: boolean
  forceUsage?: boolean
}

function markUpstreamBillingSortRefresh() {
  if (sortState.sort_by === 'upstream_billing_rate') {
    lastUpstreamBillingSortRefreshMinute = Math.floor(Date.now() / 60_000)
  }
}

const isAccountQualityFilter = (value: unknown): value is AccountQualityFilter =>
  value === '1h-A' || value === '1h-B' || value === '24h-A' || value === '24h-B'

const load = async (options: AccountLoadOptions = {}) => {
  cancelAccountQualityRequest()
  const requestParams = params as any
  syncAccountListDerivedParams()
  hasPendingListSync.value = false
  resetAutoRefreshCache()
  pendingTodayStatsRefresh.value = false
  requestParams.lite = '1'
  const task = baseLoad()
  const generation = autoRefreshRequestGeneration
  await task
  if (accountListDisposed || generation !== autoRefreshRequestGeneration) return
  if (options.forceUsage) queueVisibleBatchedUsage({ force: true })
  const refreshTasks = [refreshAccountQualityBatch({ force: true })]
  if (options.refreshTodayStats !== false) {
    refreshTasks.push(refreshTodayStatsBatch({ force: true }))
  }
  await Promise.all(refreshTasks)
}

const observeAccountListLoad = (task: Promise<void>) => {
  const context = accountListContextKey.value
  const generation = autoRefreshRequestGeneration
  return task.catch(error => reportAccountListError(error, context, generation))
}

const requestAccountListLoad = (options: AccountLoadOptions = {}) => observeAccountListLoad(load(options))

function applySchedulerModel() {
  const model = schedulerModel.value.trim()
  if (model === (params.scheduler_model ?? '')) return
  if (model) params.scheduler_model = model
  else delete params.scheduler_model
  // Never label a previous model's health with a newly submitted model if loading fails.
  selectedSchedulerScore.value = null
  accounts.value = []
  void requestAccountListLoad()
}

function clearEmptySchedulerModel(event: Event) {
  if (!(event.target as HTMLInputElement).value.trim() && params.scheduler_model) {
    schedulerModel.value = ''
    applySchedulerModel()
  }
}

watch(routeSchedulerModel, model => {
  schedulerModel.value = model
  applySchedulerModel()
})

const reload = () => observeAccountListLoad((async () => {
  cancelAccountQualityRequest()
  markUpstreamBillingSortRefresh()
  syncAccountListDerivedParams()
  hasPendingListSync.value = false
  resetAutoRefreshCache()
  pendingTodayStatsRefresh.value = false
  const task = baseReload()
  const generation = autoRefreshRequestGeneration
  await task
  if (accountListDisposed || generation !== autoRefreshRequestGeneration) return
  await Promise.all([
    refreshTodayStatsBatch({ force: true }),
    refreshAccountQualityBatch({ force: true })
  ])
})())

const buildUpstreamBillingRateFilters = () => {
  const rawParams = toRaw(params) as Record<string, unknown>
  return {
    platform: typeof rawParams.platform === 'string' ? rawParams.platform : '',
    type: typeof rawParams.type === 'string' ? rawParams.type : '',
    status: typeof rawParams.status === 'string' ? rawParams.status : '',
    group: typeof rawParams.group === 'string' ? rawParams.group : '',
    preferred: typeof rawParams.preferred === 'string' ? rawParams.preferred : '',
    quality_filter: isAccountQualityFilter(rawParams.quality_filter) ? rawParams.quality_filter : undefined,
    search: typeof rawParams.search === 'string' ? rawParams.search : '',
    privacy_mode: typeof rawParams.privacy_mode === 'string' ? rawParams.privacy_mode : '',
    sort_by: sortState.sort_by,
    sort_order: sortState.sort_order
  }
}

const sameAccountIDOrder = (left: number[], right: number[]) =>
  left.length === right.length && left.every((id, index) => id === right[index])

const upstreamBillingRateContextKey = () => JSON.stringify({
  page: pagination.page,
  pageSize: pagination.page_size,
  filters: buildUpstreamBillingRateFilters()
})

const applyUpstreamBillingRateSnapshots = async (
  result: NonNullable<Awaited<ReturnType<typeof adminAPI.accounts.getUpstreamBillingRatesWithEtag>>['data']>
) => {
  const nextIDs = result.items.map(item => item.account_id)
  const currentIDs = accounts.value.map(account => account.id)

  // The compact response cannot fill a row that crossed a page boundary.
  // Only that case needs the expensive, full account-list request.
  if (result.total !== pagination.total || !sameAccountIDOrder(nextIDs, currentIDs)) {
    try {
      await load({ refreshTodayStats: false })
    } catch (error) {
      console.error('Failed to reconcile upstream billing sort:', error)
    }
    return
  }

  const itemsByID = new Map(result.items.map(item => [item.account_id, item]))
  let changed = false
  const nextAccounts = accounts.value.map(account => {
    const item = itemsByID.get(account.id)
    if (!item) return account
    const nextSnapshot = item.snapshot ?? null
    const previousSnapshot = account.extra?.upstream_billing_probe ?? null
    if (JSON.stringify(previousSnapshot) === JSON.stringify(nextSnapshot)) return account

    const nextExtra = { ...(account.extra ?? {}) }
    if (nextSnapshot) nextExtra.upstream_billing_probe = nextSnapshot
    else delete nextExtra.upstream_billing_probe
    const nextAccount = {
      ...account,
      ...(typeof nextSnapshot?.synced_rate_multiplier === 'number'
        ? { rate_multiplier: nextSnapshot.synced_rate_multiplier }
        : {}),
      extra: nextExtra
    }
    syncAccountRefs(nextAccount)
    changed = true
    return nextAccount
  })

  if (changed) {
    accounts.value = nextAccounts
    upstreamBillingNow.value = Date.now()
  }
}

const refreshUpstreamBillingRates = async (force = false) => {
  if (upstreamBillingRateRefreshing.value || loading.value || accounts.value.length === 0) return
  if (!force && (
    probingUpstreamBilling.size > 0 ||
    isAnyModalOpen.value ||
    menu.show ||
    showAccountToolsDropdown.value ||
    showAutoRefreshDropdown.value ||
    (typeof document !== 'undefined' && document.hidden)
  )) return

  const controller = new AbortController()
  upstreamBillingRateAbortController = controller
  upstreamBillingRateRefreshing.value = true
  try {
    syncAccountListDerivedParams()
    const requestContextKey = upstreamBillingRateContextKey()
    const result = await adminAPI.accounts.getUpstreamBillingRatesWithEtag(
      pagination.page,
      pagination.page_size,
      buildUpstreamBillingRateFilters(),
      { etag: force ? null : upstreamBillingRateETag.value, signal: controller.signal }
    )
    if (loading.value || requestContextKey !== upstreamBillingRateContextKey()) return
    if (result.etag) upstreamBillingRateETag.value = result.etag
    if (!result.notModified && result.data) await applyUpstreamBillingRateSnapshots(result.data)
  } catch (error) {
    const refreshError = error as { name?: string; code?: string }
    if (refreshError.name !== 'AbortError' && refreshError.name !== 'CanceledError' && refreshError.code !== 'ERR_CANCELED') {
      console.error('Failed to refresh upstream billing rates:', error)
    }
  } finally {
    if (upstreamBillingRateAbortController === controller) upstreamBillingRateAbortController = null
    upstreamBillingRateRefreshing.value = false
  }
}

const refreshUpstreamBillingSortedList = async (force = false) => {
  if (sortState.sort_by !== 'upstream_billing_rate') return
  const minute = Math.floor(upstreamBillingNow.value / 60_000)
  if (!force && lastUpstreamBillingSortRefreshMinute === minute) return
  lastUpstreamBillingSortRefreshMinute = minute
  await refreshUpstreamBillingRates(force)
}

useIntervalFn(() => { void refreshUpstreamBillingRates() }, 5 * 60_000, { immediate: false })

const saveAccountFilterValues = () => {
  try {
    localStorage.setItem(viewPreferenceStorage.value.filterStorageKey, JSON.stringify({
      platform: params.platform,
      status: params.status
    }))
  } catch {
    // Filtering must remain available when browser storage is unavailable.
  }
}

const debouncedAccountReload = useDebounceFn(reload, 300)
const debouncedReload = () => {
  cancelAccountQualityRequest()
  saveAccountFilterValues()
  clearSelection()
  syncAccountListDerivedParams()
  hasPendingListSync.value = false
  resetAutoRefreshCache()
  pendingTodayStatsRefresh.value = true
  void debouncedAccountReload()
}

const handlePageChange = (page: number) => {
  cancelAccountQualityRequest()
  syncAccountListDerivedParams()
  hasPendingListSync.value = false
  resetAutoRefreshCache()
  pendingTodayStatsRefresh.value = true
  pagination.page = Math.max(1, Math.min(page, pagination.pages || 1))
  void requestAccountListLoad()
}

const handlePageSizeChange = (size: number) => {
  cancelAccountQualityRequest()
  clearSelection()
  syncAccountListDerivedParams()
  hasPendingListSync.value = false
  resetAutoRefreshCache()
  pendingTodayStatsRefresh.value = true
  pagination.page_size = size
  pagination.page = 1
  setPersistedPageSize(size)
  void requestAccountListLoad()
}

const handleSort = (key: string, order: AccountSortOrder) => {
  cancelAccountQualityRequest()
  clearSelection()
  sortState.sort_by = key
  sortState.sort_order = order
  saveAccountSortState()
  const requestParams = params as any
  requestParams.sort_by = key
  requestParams.sort_order = order
  syncAccountListDerivedParams()
  pagination.page = 1
  hasPendingListSync.value = false
  resetAutoRefreshCache()
  pendingTodayStatsRefresh.value = true
  void requestAccountListLoad()
}

watch(loading, (isLoading, wasLoading) => {
  if (wasLoading && !isLoading) {
    upstreamBillingNow.value = Date.now()
  }
  if (wasLoading && !isLoading && pendingTodayStatsRefresh.value) {
    pendingTodayStatsRefresh.value = false
    refreshTodayStatsBatch().catch((error) => {
      console.error('Failed to refresh account today stats after table load:', error)
    })
    refreshAccountQualityBatch().catch((error) => {
      console.error('Failed to refresh account quality stats after table load:', error)
    })
  }
})

watch(accounts, (rows) => {
  const visibleIDs = new Set(rows.map((row) => String(row.id)))
  usageBatchByAccountId.value = Object.fromEntries(
    Object.entries(usageBatchByAccountId.value).filter(([key]) => visibleIDs.has(key))
  )
  usageBatchErrorByAccountId.value = Object.fromEntries(
    Object.entries(usageBatchErrorByAccountId.value).filter(([key]) => visibleIDs.has(key))
  )
  usageBatchLoadingByAccountId.value = Object.fromEntries(
    Object.entries(usageBatchLoadingByAccountId.value).filter(([key]) => visibleIDs.has(key))
  )
  usageBatchRequestTokenByAccountId.value = Object.fromEntries(
    Object.entries(usageBatchRequestTokenByAccountId.value).filter(([key]) => visibleIDs.has(key))
  )
})

const isAnyModalOpen = computed(() => {
  return (
    showCreate.value ||
    showEdit.value ||
    showSync.value ||
    showImportData.value ||
    showExportDataDialog.value ||
    showBulkEdit.value ||
    showTempUnsched.value ||
    showDeleteDialog.value ||
    showReAuth.value ||
    showTest.value ||
    showStats.value ||
    showUpstreamKeyEvents.value ||
    showSchedulePanel.value ||
    showErrorPassthrough.value ||
    showTLSFingerprintProfiles.value ||
    selectedSchedulerScore.value !== null
  )
})

const enterAutoRefreshSilentWindow = () => {
  autoRefreshSilentUntil = Date.now() + AUTO_REFRESH_SILENT_WINDOW_MS
  autoRefreshDeadline.value = autoRefreshSilentUntil
}

const inAutoRefreshSilentWindow = () => {
  return Date.now() < autoRefreshSilentUntil
}

const syncAccountRefs = (nextAccount: Account) => {
  // List refreshes must not replace detail snapshots or reset unsaved editor state.
  // Detail mutations update the editor through its own response or an explicit refetch.
  if (tempUnschedAcc.value?.id === nextAccount.id) tempUnschedAcc.value = nextAccount
  if (deletingAcc.value?.id === nextAccount.id) deletingAcc.value = nextAccount
  if (menu.acc?.id === nextAccount.id) menu.acc = nextAccount
}

const mergeAccountsIncrementally = (nextRows: Account[]) => {
  const currentRows = accounts.value
  const currentByID = new Map(currentRows.map(row => [row.id, row]))
  let changed = nextRows.length !== currentRows.length
  const mergedRows = nextRows.map((nextRow) => {
    const currentRow = currentByID.get(nextRow.id)
    if (!currentRow) {
      changed = true
      return nextRow
    }
    const sharedRow = replaceEqualDeep(currentRow, nextRow)
    if (toRaw(sharedRow) !== toRaw(currentRow)) {
      changed = true
      syncAccountRefs(sharedRow)
      return sharedRow
    }
    return currentRow
  })
  if (!changed) {
    for (let i = 0; i < mergedRows.length; i += 1) {
      if (mergedRows[i].id !== currentRows[i]?.id) {
        changed = true
        break
      }
    }
  }
  if (changed) {
    accounts.value = mergedRows
  }
}

const refreshAccountsIncrementally = async (options: { force?: boolean } = {}) => {
  syncAccountListDerivedParams()
  const context = accountListContextKey.value
  if (loading.value || accountListDisposed) return
  if (loadedAccountListContext.value !== context) {
    // Initial/page/filter failures have no successful snapshot to refresh with
    // ETag. Retry the current page on the selected cycle, without resetting it.
    try {
      await load({ forceUsage: options.force })
    } catch {
      if (options.force && !accountListDisposed && context === accountListContextKey.value) {
        appStore.showError(t('admin.accounts.failedToLoad'))
      }
    }
    return
  }
  if (!accountRefreshFlight || accountRefreshFlight.context !== context) {
    const generation = ++autoRefreshRequestGeneration
    const controller = new AbortController()
    const refreshScope = props.scope
    const filters = { ...toRaw(params) } as Record<string, unknown>
    const page = pagination.page
    const pageSize = pagination.page_size
    autoRefreshFetching.value = true
    const promise = (async () => {
      try {
        const result = refreshScope === 'upstream'
          ? await upstreamManagementAPI.listAccountsWithEtag(
            { page, page_size: pageSize, ...upstreamVisibleFilters(filters) },
            { etag: autoRefreshETag.value, signal: controller.signal }
          )
          : await adminAPI.accounts.listWithEtag(page, pageSize, filters, { etag: autoRefreshETag.value, signal: controller.signal })
        if (accountListDisposed || controller.signal.aborted || generation !== autoRefreshRequestGeneration || context !== accountListContextKey.value) return false
        if (result.etag) autoRefreshETag.value = result.etag
        if (!result.notModified && result.data) {
          pagination.total = result.data.total || 0
          pagination.pages = result.data.pages || 0
          mergeAccountsIncrementally(result.data.items || [])
          if (refreshScope === 'upstream') applyInlineQuality(result.data as UpstreamAccountPage, context)
          hasPendingListSync.value = false
        }
        upstreamBillingNow.value = Date.now()
        lastSuccessfulAccountEvaluationGeneration = generation
        updateQualityEvaluationTime(
          'evaluatedAt' in result && typeof result.evaluatedAt === 'string' ? result.evaluatedAt : undefined,
          'evaluationRequestedAt' in result && typeof result.evaluationRequestedAt === 'number' ? result.evaluationRequestedAt : undefined
        )
        if (refreshScope === 'upstream' && !hiddenColumns.has('quality_stats') && result.notModified) {
          qualityStatsLastAttemptAt.value = Date.now()
          if (!qualityStatsError.value) qualityStatsLastRefreshedAt.value = Date.now()
        }
        return true
      } catch (error: any) {
        if (!controller.signal.aborted && generation === autoRefreshRequestGeneration && error?.code !== 'ERR_CANCELED') {
          console.error('Account refresh failed:', error)
        }
        return false
      } finally {
        if (accountRefreshFlight?.controller === controller) {
          accountRefreshFlight = null
          autoRefreshFetching.value = false
        }
      }
    })()
    accountRefreshFlight = { context, controller, promise }
  }
  const flight = accountRefreshFlight
  const refreshed = await flight.promise
  if (context !== accountListContextKey.value || accountListDisposed || flight.controller.signal.aborted) return
  if (!refreshed) {
    if (options.force) appStore.showError(t('admin.accounts.failedToLoad'))
    return
  }
  // Usage, today's totals and quality refresh independently after the list settles.
  if (options.force) queueVisibleBatchedUsage({ force: true })
  await Promise.all([refreshTodayStatsBatch({ force: options.force }), refreshAccountQualityBatch({ force: options.force })])
}

const handleManualRefresh = () => {
  if (showUpstreamKeyEvents.value) return upstreamKeyEventsDialogRef.value?.refresh()
  if (manualRefreshPromise) return manualRefreshPromise
  manualRefreshing.value = true
  const context = accountListContextKey.value
  const refreshTask = (async () => {
    // A click needs a snapshot evaluated after that click, not an older flight.
    const olderFlight = accountRefreshFlight
    if (olderFlight && props.scope === 'upstream') await olderFlight.promise
    if (accountListDisposed || context !== accountListContextKey.value) return
    if (!loading.value && loadedAccountListContext.value === context) await refreshAccountsIncrementally({ force: true })
    else await load({ forceUsage: true })
  })()
  const generation = autoRefreshRequestGeneration
  manualRefreshPromise = Promise.all([
    refreshTask,
    loadUpstreamBillingProbeGlobalState()
  ]).then(() => undefined).catch(error => {
    reportAccountListError(error, context, generation)
  }).finally(() => {
    manualRefreshing.value = false
    manualRefreshPromise = null
  })
  return manualRefreshPromise
}

const handleUpstreamManagementSettingsSaved = async () => {
  const context = accountListContextKey.value
  const savedAtGeneration = autoRefreshRequestGeneration
  // A request started before the save cannot satisfy the post-save refresh.
  // Keep ordinary refresh deduplication, then fetch a new snapshot for this save.
  while (manualRefreshPromise || accountRefreshFlight) {
    await Promise.all([manualRefreshPromise, accountRefreshFlight?.promise])
    if (accountListDisposed || context !== accountListContextKey.value) return
  }
  if (accountListDisposed || context !== accountListContextKey.value) return
  if (lastSuccessfulAccountEvaluationGeneration > savedAtGeneration) return
  invalidateAccountRefresh()
  await handleManualRefresh()
}

const loadUpstreamBillingProbeGlobalState = async () => {
  try {
    const settings = await adminAPI.accounts.getUpstreamBillingProbeSettings()
    upstreamBillingProbeGloballyEnabled.value = settings.enabled
  } catch (error) {
    console.error('Failed to load upstream billing probe settings:', error)
  }
}

const replaceUpstreamHealth = (accountID: number, health: Account['upstream_health']) => {
  const account = accounts.value.find(item => item.id === accountID)
  if (account) account.upstream_health = health
}

const formatUpstreamProbeError = (error: unknown) => {
  const message = extractI18nErrorMessage(
    error,
    t,
    'admin.upstreamManagement.actions.errors',
    t('admin.upstreamManagement.actions.probeFailed')
  )
  const metadata = extractApiErrorMetadata(error)
  if (!metadata) return message
  const reason = typeof metadata.probe_reason === 'string' ? metadata.probe_reason.trim() : ''
  if (!reason) return message
  const reasonKey = `admin.upstreamManagement.health.reasons.${reason}`
  const translatedReason = t(reasonKey)
  const detail = translatedReason === reasonKey ? t('admin.upstreamManagement.health.probeFailedReason') : translatedReason
  const model = typeof metadata.model === 'string' ? metadata.model.trim() : ''
  const httpStatus = typeof metadata.http_status === 'string' ? metadata.http_status.trim() : ''
  const suffix = [
    detail,
    model ? t('admin.upstreamManagement.actions.probeModel', { model }) : '',
    httpStatus ? t('admin.upstreamManagement.actions.probeHttpStatus', { status: httpStatus }) : ''
  ].filter(Boolean).join(t('admin.upstreamManagement.actions.probeDetailSeparator'))
  return suffix
    ? t('admin.upstreamManagement.actions.probeFailedWithDetail', { message, detail: suffix })
    : message
}

const handleProbeUpstreamKey = async (account: Account) => {
  const keyID = account.upstream_key_id
  if (!keyID) return
  probingKeyIDs.add(keyID)
  try {
    replaceUpstreamHealth(account.id, await upstreamManagementAPI.probeKey(keyID))
    appStore.showSuccess(t('admin.upstreamManagement.actions.probeRecorded'))
  } catch (error) {
    console.error('Failed to probe upstream key:', error)
    appStore.showError(formatUpstreamProbeError(error))
  }
  finally { probingKeyIDs.delete(keyID) }
}

const handleToggleUpstreamObservation = async (account: Account) => {
  const keyID = account.upstream_key_id
  if (!keyID) return
  togglingObservationKeyIDs.add(keyID)
  try {
    const enabled = account.upstream_health?.observation_enabled !== true
    replaceUpstreamHealth(account.id, await upstreamManagementAPI.setKeyObservation(keyID, enabled))
  } catch (error) {
    console.error('Failed to toggle upstream key observation:', error)
    appStore.showError(extractApiErrorMessage(error, t('admin.upstreamManagement.actions.observationFailed')))
  }
  finally { togglingObservationKeyIDs.delete(keyID) }
}

const openUpstreamKeyEvents = (account: Account) => {
  // Do not let a request started before opening replace the table behind the dialog.
  invalidateAccountRefresh()
  upstreamKeyEventsAccount.value = account
  showUpstreamKeyEvents.value = true
}

const closeUpstreamKeyEvents = () => {
  showUpstreamKeyEvents.value = false
  upstreamKeyEventsAccount.value = null
  autoRefreshDeadline.value = Date.now() + autoRefreshIntervalSeconds.value * 1000
  if (!accountListDisposed) void refreshAccountsIncrementally({ force: true })
}

const handleRateTrend = (account: Account) => {
  upstreamRateTrendAccount.value = account
  showUpstreamRateTrend.value = true
}

const closeUpstreamRateTrend = () => {
  showUpstreamRateTrend.value = false
  upstreamRateTrendAccount.value = null
}

const handleExportUpstreamStatus = async () => {
  if (exportingData.value) return
  exportingData.value = true
  closeAccountToolsDropdown()
  try {
    const filters = buildBulkEditFilterSnapshot()
    const rows: Account[] = []
    const selectedIDs = new Set(selIds.value)
    const restrictToSelection = selectedIDs.size > 0
    let page = 1
    let visited = 0
    while (true) {
      const result = await fetchAccounts(page, 100, filters)
      visited += result.items.length
      rows.push(...(restrictToSelection ? result.items.filter(item => selectedIDs.has(item.id)) : result.items))
      if (visited >= result.total || result.items.length === 0) break
      page += 1
    }
    const header = ['account_id', 'account_name', 'platform', 'upstream_config_id', 'upstream_config_name', 'upstream_key_id', 'upstream_key_name', 'upstream_key_masked', 'upstream_site_url', 'account_status', 'schedulable', 'key_health', 'health_reason', 'last_probe_at', 'last_traffic_status', 'last_evidence_at', 'ttft_degraded_models', 'last_used_at']
    const lines = rows.map((account) => [
      account.id,
      account.name,
      account.platform,
      account.upstream_config_id,
      account.upstream_config_name,
      account.upstream_key_id,
      account.upstream_key_name,
      account.upstream_key_masked,
      account.upstream_site_url,
      account.status,
      account.schedulable,
      account.upstream_health?.status,
      account.upstream_health?.reason,
      account.upstream_health?.last_probe_at,
      account.upstream_health?.last_traffic_status,
      account.upstream_health?.last_evidence_at,
      (account.ttft_guard_degradations || []).map(item => item.model).join('|'),
      account.last_used_at
    ].map(escapeCsvCell).join(','))
    const blob = new Blob([`\uFEFF${header.map(escapeCsvCell).join(',')}\n${lines.join('\n')}`], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `upstream-status-${new Date().toISOString().replace(/[:.]/g, '-')}.csv`
    anchor.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 0)
    appStore.showSuccess(t('admin.upstreamManagement.export.success'))
  } catch (error) {
    console.error('Failed to export upstream status:', error)
    appStore.showError(extractApiErrorMessage(error, t('admin.upstreamManagement.export.failed')))
  } finally {
    exportingData.value = false
  }
}

const closeAccountToolsDropdown = () => {
  showAccountToolsDropdown.value = false
}

const canUseAccountAction = (account: Account, action: string) => {
  const actions = account.available_actions
  return actions == null || actions.includes(action)
}

const updateAccountToolsDropdownPosition = () => {
  const trigger = accountToolsTriggerRef.value
  if (!trigger) return

  const position = getFloatingPanelPosition(
    trigger.getBoundingClientRect(),
    document.documentElement.clientWidth || window.innerWidth,
    window.innerHeight
  )
  Object.assign(accountToolsDropdownPosition, position)
}

const toggleAccountToolsDropdown = () => {
  const nextVisible = !showAccountToolsDropdown.value
  showAutoRefreshDropdown.value = false
  if (nextVisible) updateAccountToolsDropdownPosition()
  showAccountToolsDropdown.value = nextVisible
}

const openSyncFromCrs = () => {
  closeAccountToolsDropdown()
  showSync.value = true
}

const openImportData = () => {
  closeAccountToolsDropdown()
  showImportData.value = true
}

const openExportDataDialogFromMenu = () => {
  closeAccountToolsDropdown()
  openExportDataDialog()
}

const openErrorPassthrough = () => {
  closeAccountToolsDropdown()
  showErrorPassthrough.value = true
}

const openTLSFingerprintProfiles = () => {
  closeAccountToolsDropdown()
  showTLSFingerprintProfiles.value = true
}

const syncPendingListChanges = async () => {
  hasPendingListSync.value = false
  await requestAccountListLoad()
  queueVisibleBatchedUsage({ force: true })
}

const { pause: pauseAutoRefresh, resume: resumeAutoRefresh } = useIntervalFn(
  async () => {
    if (!autoRefreshEnabled.value) return
    if (document.hidden) return
    if (loading.value || manualRefreshing.value || autoRefreshFetching.value) return
    if (isAnyModalOpen.value) return
    if (menu.show || showAccountToolsDropdown.value || showAutoRefreshDropdown.value) return
    if (inAutoRefreshSilentWindow()) return
    if (Date.now() < autoRefreshDeadline.value) return

    autoRefreshDeadline.value = Date.now() + autoRefreshIntervalSeconds.value * 1000
    await refreshAccountsIncrementally()
  },
  1000,
  { immediate: false }
)

const GROK_QUOTA_SIGNAL_MAX_AGE_MS = 24 * 60 * 60 * 1000
const GROK_QUOTA_SIGNAL_MAX_FUTURE_SKEW_MS = 5 * 60 * 1000

function firstNonBlankString(...values: unknown[]): string | undefined {
  return values.find((value): value is string => (
    typeof value === 'string' && value.trim().length > 0
  ))
}

function normalizeGrokPlanKey(value: unknown): string {
  if (typeof value !== 'string') return ''
  return value
    .trim()
    .toLowerCase()
    .replace(/[\s_-]+/g, '')
}

function grokPersistedQuotaSnapshot(extra: Record<string, any>): Record<string, any> | undefined {
  const usage = extra.grok_usage_snapshot
  if (usage && typeof usage === 'object' && !Array.isArray(usage)) {
    return usage as Record<string, any>
  }
  const legacy = extra.grok_quota_snapshot
  if (legacy && typeof legacy === 'object' && !Array.isArray(legacy)) {
    return legacy as Record<string, any>
  }
  return undefined
}

function isGrokQuotaTimestampFresh(raw: unknown): boolean {
  const value = String(raw || '').trim()
  if (!value) return false
  const observedAt = Date.parse(value)
  if (!Number.isFinite(observedAt)) return false
  const age = Date.now() - observedAt
  return age <= GROK_QUOTA_SIGNAL_MAX_AGE_MS && age >= -GROK_QUOTA_SIGNAL_MAX_FUTURE_SKEW_MS
}

function isGrok45ResponsesQuotaModel(model: unknown): boolean {
  const value = String(model || '')
    .trim()
    .toLowerCase()
    .replace(/^(x-ai|xai)\//, '')
  return value === 'grok-4.5' || value.startsWith('grok-4.5-')
}

function grokQuotaLooksHeavy(snapshot: Record<string, any> | undefined): boolean {
  const req = Number(snapshot?.requests?.limit ?? 0)
  const tok = Number(snapshot?.tokens?.limit ?? 0)
  return req >= 8300 || tok >= 53_000_000
}

function grok45ResponsesPlanIsHeavy(snapshot: Record<string, any> | undefined): boolean {
  if (!snapshot) return false
  const hint = normalizeGrokPlanKey(snapshot.plan_from_45_responses)
  if (hint === 'supergrokheavy' && isGrokQuotaTimestampFresh(snapshot.plan_from_45_responses_at)) {
    return true
  }
  const observedAt = snapshot.last_headers_seen_at || snapshot.updated_at
  return (
    isGrok45ResponsesQuotaModel(snapshot.model) &&
    isGrokQuotaTimestampFresh(observedAt) &&
    grokQuotaLooksHeavy(snapshot)
  )
}

// JWT / unambiguous credentials outrank snapshots. SuperGrokPro is ambiguous
// (covers SuperGrok and Heavy). 8300/53M only upgrades when the window came
// from grok-4.5 Responses (or a carried 4.5 hint).
function getAccountPlanType(row: any): string | undefined {
  if (!row) return undefined
  if (row.platform === 'grok') {
    const extra = (row.extra || {}) as Record<string, any>
    const billing = extra.grok_billing_snapshot as Record<string, any> | undefined
    const usage = extra.grok_usage_snapshot as Record<string, any> | undefined
    const legacyQuota = extra.grok_quota_snapshot as Record<string, any> | undefined
    const quota = grokPersistedQuotaSnapshot(extra)
    const cred = firstNonBlankString(row.credentials?.subscription_tier)
    const credKey = normalizeGrokPlanKey(cred)
    if (credKey && credKey !== 'supergrokpro') {
      return cred
    }
    if (
      grok45ResponsesPlanIsHeavy(quota) &&
      (credKey === 'supergrokpro' ||
        normalizeGrokPlanKey(billing?.plan) === 'supergrok' ||
        normalizeGrokPlanKey(billing?.plan) === 'supergrokpro')
    ) {
      return 'SuperGrok Heavy'
    }
    if (credKey === 'supergrokpro') {
      return firstNonBlankString(billing?.plan) || 'SuperGrok'
    }
    return firstNonBlankString(
      billing?.plan,
      usage?.subscription_tier,
      legacyQuota?.subscription_tier,
      extra.subscription_tier,
      row.credentials?.plan_type,
      row.parent_plan_type
    )
  }
  return firstNonBlankString(row.credentials?.plan_type, row.parent_plan_type)
}

function getOpenAIAuthMode(row: any): string | undefined {
  if (!row || row.platform !== 'openai' || row.type !== 'oauth') return undefined
  const authMode = row.credentials?.auth_mode
  return typeof authMode === 'string' && authMode.trim() ? authMode : undefined
}

// Antigravity 订阅等级辅助函数
function getAntigravityTierFromRow(row: any): string | null {
  if (row.platform !== 'antigravity') return null
  const extra = row.extra as Record<string, unknown> | undefined
  if (!extra) return null
  const lca = extra.load_code_assist as Record<string, unknown> | undefined
  if (!lca) return null
  const paid = lca.paidTier as Record<string, unknown> | undefined
  if (paid && typeof paid.id === 'string') return paid.id
  const current = lca.currentTier as Record<string, unknown> | undefined
  if (current && typeof current.id === 'string') return current.id
  return null
}

function getAntigravityTierLabel(row: any): string | null {
  const tier = getAntigravityTierFromRow(row)
  switch (tier) {
    case 'free-tier': return t('admin.accounts.tier.free')
    case 'g1-pro-tier': return t('admin.accounts.tier.pro')
    case 'g1-ultra-tier': return t('admin.accounts.tier.ultra')
    default: return null
  }
}

// 账号显示邮箱:优先账号自身(extra/credentials),影子账号回退母账号 parent_email。
// 供名称单元格 v-if/标题/文本三处共用,避免同一回退链在模板里重复三次。
function accountDisplayEmail(row: any): string {
  return row.extra?.email_address || row.extra?.email || row.credentials?.email || row.parent_email || ''
}

function accountHomepageUrl(row: Account): string {
  if (row.upstream_config_id != null && typeof row.upstream_site_url === 'string') {
    return sanitizeUrl(row.upstream_site_url)
  }
  if (row.type !== 'apikey' || typeof row.credentials?.base_url !== 'string') return ''
  const baseUrl = sanitizeUrl(row.credentials.base_url)
  return baseUrl ? new URL(baseUrl).origin : ''
}

type OpenAICompactBadgeState = 'active' | 'blocked' | 'auto'

function getOpenAICompactState(row: any): OpenAICompactBadgeState | null {
  if (row.platform !== 'openai' || (row.type !== 'oauth' && row.type !== 'apikey')) return null
  const extra = row.extra as Record<string, unknown> | undefined
  const mode = typeof extra?.openai_compact_mode === 'string' ? extra.openai_compact_mode : 'auto'
  if (mode === 'force_on') return 'active'
  if (mode === 'force_off') return 'blocked'
  if (typeof extra?.openai_compact_supported === 'boolean') {
    return extra.openai_compact_supported ? 'active' : 'blocked'
  }
  return 'auto'
}

function getOpenAICompactMeta(row: any): { label: string; className: string; dotClass: string } | null {
  const state = getOpenAICompactState(row)
  if (!state) return null
  switch (state) {
    case 'active':
      return {
        label: t('admin.accounts.openai.compactSupported'),
        className: 'text-emerald-600 dark:text-emerald-300',
        dotClass: 'bg-emerald-500 shadow-[0_0_0_2px_rgba(16,185,129,0.14)]'
      }
    case 'blocked':
      return {
        label: t('admin.accounts.openai.compactUnsupported'),
        className: 'text-rose-600 dark:text-rose-300',
        dotClass: 'bg-rose-500 shadow-[0_0_0_2px_rgba(244,63,94,0.14)]'
      }
    case 'auto':
      return {
        label: t('admin.accounts.openai.compactAuto'),
        className: 'text-slate-500 dark:text-slate-400',
        dotClass: 'bg-slate-300 dark:bg-slate-500'
      }
  }
}

function getOpenAICompactTitle(row: any): string {
  const extra = row.extra as Record<string, unknown> | undefined
  const checkedAt = typeof extra?.openai_compact_checked_at === 'string' ? extra.openai_compact_checked_at : ''
  const label = getOpenAICompactMeta(row)?.label || ''
  if (!checkedAt) return label
  return `${label} | ${t('admin.accounts.openai.compactLastChecked')}: ${formatDateTime(new Date(checkedAt))}`
}

function getAntigravityTierClass(row: any): string {
  const tier = getAntigravityTierFromRow(row)
  switch (tier) {
    case 'free-tier': return 'bg-gray-100 text-gray-600 dark:bg-dark-700 dark:text-gray-300'
    case 'g1-pro-tier': return 'bg-blue-100 text-blue-600 dark:bg-blue-900/40 dark:text-blue-300'
    case 'g1-ultra-tier': return 'bg-purple-100 text-purple-600 dark:bg-purple-900/40 dark:text-purple-300'
    default: return ''
  }
}

// All available columns
const allColumns = computed<Column[]>(() => {
  const c: Column[] = [
    { key: 'select', label: '', sortable: false },
    { key: 'name', label: props.scope === 'upstream' ? t('admin.upstreamManagement.columns.accountKey') : t('admin.accounts.columns.name'), sortable: true },
    { key: 'id', label: t('admin.accounts.columns.id'), sortable: true },
    { key: 'platform_type', label: t('admin.accounts.columns.platformType'), sortable: false },
    ...(props.scope === 'upstream' ? [
      { key: 'model_mapping', label: t('admin.upstreamManagement.columns.modelMapping'), sortable: false }
    ] : []),
    { key: 'capacity', label: t('admin.accounts.columns.capacity'), sortable: false },
    { key: 'schedulable', label: t('admin.accounts.columns.schedulable'), sortable: true },
    { key: 'status', label: t('admin.accounts.columns.status'), sortable: true },
    ...(props.scope === 'upstream' ? [
      { key: 'upstream_health', label: t('admin.upstreamManagement.columns.health'), sortable: false }
    ] : []),
    { key: 'quality_stats', label: t('admin.accounts.columns.qualityStats'), sortable: false },
    { key: 'today_stats', label: t('admin.accounts.columns.todayStats'), sortable: false }
  ]
  if (!authStore.isSimpleMode) {
    c.push({
      key: 'groups',
      label: t('admin.accounts.columns.groups'),
      sortable: false,
      class: 'w-[208px] min-w-[208px] max-w-[208px]'
    })
  }
  c.push({ key: 'usage', label: t('admin.accounts.columns.usageWindows'), sortable: false })
  c.push(
    { key: 'proxy', label: t('admin.accounts.columns.proxy'), sortable: false },
    { key: 'priority', label: t('admin.accounts.columns.priority'), sortable: true },
    { key: 'scheduler_score', label: t('admin.accounts.columns.schedulerScore'), sortable: false },
    { key: 'rate_multiplier', label: t('admin.accounts.columns.billingRateMultiplier'), sortable: true },
    { key: 'upstream_billing_rate', label: t('admin.accounts.columns.upstreamBillingRate'), sortable: true },
    { key: 'last_used_at', label: t('admin.accounts.columns.lastUsed'), sortable: true },
    { key: 'created_at', label: t('admin.accounts.columns.createdAt'), sortable: true },
    { key: 'expires_at', label: t('admin.accounts.columns.expiresAt'), sortable: true },
    { key: 'notes', label: t('admin.accounts.columns.notes'), sortable: false },
    { key: 'actions', label: t('admin.accounts.columns.actions'), sortable: false }
  )
  return c
})

// Columns that can be toggled (exclude select, name, and actions)
const toggleableColumns = computed(() =>
  allColumns.value.filter(col => col.key !== 'select' && col.key !== 'name' && col.key !== 'actions')
)

// Filtered columns based on visibility
const cols = computed(() =>
  allColumns.value.filter(col =>
    col.key === 'select' || col.key === 'name' || col.key === 'actions' || !hiddenColumns.has(col.key)
  )
)

const accountDetailLoading = new Set<number>()
const loadAccountDetails = async (account: Pick<AccountListItem, 'id'>): Promise<Account | null> => {
  if (accountDetailLoading.has(account.id)) return null
  accountDetailLoading.add(account.id)
  try {
    return await adminAPI.accounts.getById(account.id)
  } catch (error) {
    console.error('Failed to load account details:', error)
    appStore.showError(extractApiErrorMessage(error, t('common.error')))
    return null
  } finally {
    accountDetailLoading.delete(account.id)
  }
}

const handleEdit = async (a: AccountListItem) => {
  const account = await loadAccountDetails(a)
  if (!account) return
  edAcc.value = account
  showEdit.value = true
}
const closeMenu = () => {
  menu.show = false
  menu.anchorRect = null
}
const openMenu = (a: Account, e: MouseEvent) => {
  menu.acc = a
  const target = e.currentTarget as HTMLElement
  menu.anchorRect = target.getBoundingClientRect()
  menu.show = true
}
const toggleSelectAllVisible = (event: Event) => {
  const target = event.target as HTMLInputElement
  toggleVisible(target.checked)
}
const handleBulkDelete = async () => {
  const accountIds = [...selIds.value]
  if (!confirm(t('admin.accounts.bulkActions.confirmDelete', { count: accountIds.length }))) return
  try {
    const result = await adminAPI.accounts.batchDelete(accountIds)
    if (result.failed > 0) {
      appStore.showError(t('admin.accounts.bulkActions.partialSuccess', {
        success: result.success,
        failed: result.failed
      }))
      setSelectedIds(result.failed_ids?.length ? result.failed_ids : accountIds)
    } else {
      appStore.showSuccess(t('admin.accounts.bulkActions.deleteSuccess', { count: result.success }))
      clearSelection()
    }
    await reload()
  } catch (error) {
    console.error('Failed to bulk delete accounts:', error)
    appStore.showError(String(error))
  }
}
const handleBulkResetStatus = async () => {
  if (!confirm(t('common.confirm'))) return
  try {
    const result = await adminAPI.accounts.batchClearError(selIds.value)
    if (result.failed > 0) {
      appStore.showError(t('admin.accounts.bulkActions.partialSuccess', { success: result.success, failed: result.failed }))
    } else {
      appStore.showSuccess(t('admin.accounts.bulkActions.resetStatusSuccess', { count: result.success }))
      clearSelection()
    }
    reload()
  } catch (error) {
    console.error('Failed to bulk reset status:', error)
    appStore.showError(String(error))
  }
}
const handleBulkRefreshToken = async () => {
  if (!confirm(t('common.confirm'))) return
  const accountIds = [...selIds.value]
  try {
    const result = await adminAPI.accounts.batchRefresh(accountIds)
    if (result.failed > 0) {
      appStore.showError(t('admin.accounts.bulkActions.partialSuccess', { success: result.success, failed: result.failed }))
      const failedIds = result.errors?.map(error => error.account_id) ?? []
      setSelectedIds(failedIds.length > 0 ? failedIds : accountIds)
    } else {
      appStore.showSuccess(t('admin.accounts.bulkActions.refreshTokenSuccess', { count: result.success }))
      clearSelection()
    }
    reload()
  } catch (error) {
    console.error('Failed to bulk refresh token:', error)
    appStore.showError(String(error))
  }
}
const handleBulkProbeUpstreamBilling = async () => {
	const accountIDs = [...selectedBillingProbeAccountIDs.value]
  if (accountIDs.length === 0) {
    appStore.showError(t('admin.accounts.upstreamBilling.noEligibleAccounts'))
    return
  }
  if (accountIDs.length > 20) {
    appStore.showError(t('admin.accounts.upstreamBilling.batchLimit'))
    return
  }
  accountIDs.forEach(id => probingUpstreamBilling.add(id))
  try {
    const results = await adminAPI.accounts.probeUpstreamBillingBatch(accountIDs)
    let patched = false
    results.forEach(result => {
      if (result.snapshot) {
        patchUpstreamBillingSnapshot(result.account_id, result.snapshot)
        patched = true
      }
    })
    if (patched) await refreshAccountsAfterUpstreamBillingProbe()
    const failed = results.filter(result => result.error).length
    if (failed > 0) {
      appStore.showError(t('admin.accounts.upstreamBilling.batchPartial', { success: results.length - failed, failed }))
    } else {
      appStore.showSuccess(t('admin.accounts.upstreamBilling.batchCompleted', { count: results.length }))
    }
  } catch (error) {
    console.error('Failed to probe upstream billing in batch:', error)
    appStore.showError(extractApiErrorMessage(error, t('admin.accounts.upstreamBilling.probeFailed')))
  } finally {
    accountIDs.forEach(id => probingUpstreamBilling.delete(id))
  }
}
const updateSchedulableInList = (accountIds: number[], schedulable: boolean) => {
  if (accountIds.length === 0) return
  const idSet = new Set(accountIds)
  accounts.value = accounts.value.map((account) => (idSet.has(account.id) ? { ...account, schedulable } : account))
}
const normalizeBulkSchedulableResult = (
  result: {
    success?: number
    failed?: number
    success_ids?: number[]
    failed_ids?: number[]
    results?: Array<{ account_id: number; success: boolean }>
  },
  accountIds: number[]
) => {
  const responseSuccessIds = Array.isArray(result.success_ids) ? result.success_ids : []
  const responseFailedIds = Array.isArray(result.failed_ids) ? result.failed_ids : []
  if (responseSuccessIds.length > 0 || responseFailedIds.length > 0) {
    return {
      successIds: responseSuccessIds,
      failedIds: responseFailedIds,
      successCount: typeof result.success === 'number' ? result.success : responseSuccessIds.length,
      failedCount: typeof result.failed === 'number' ? result.failed : responseFailedIds.length,
      hasIds: true,
      hasCounts: true
    }
  }

  const results = Array.isArray(result.results) ? result.results : []
  if (results.length > 0) {
    const successIds = results.filter(item => item.success).map(item => item.account_id)
    const failedIds = results.filter(item => !item.success).map(item => item.account_id)
    return {
      successIds,
      failedIds,
      successCount: typeof result.success === 'number' ? result.success : successIds.length,
      failedCount: typeof result.failed === 'number' ? result.failed : failedIds.length,
      hasIds: true,
      hasCounts: true
    }
  }

  const hasExplicitCounts = typeof result.success === 'number' || typeof result.failed === 'number'
  const successCount = typeof result.success === 'number' ? result.success : 0
  const failedCount = typeof result.failed === 'number' ? result.failed : 0
  if (hasExplicitCounts && failedCount === 0 && successCount === accountIds.length && accountIds.length > 0) {
    return {
      successIds: accountIds,
      failedIds: [],
      successCount,
      failedCount,
      hasIds: true,
      hasCounts: true
    }
  }

  return {
    successIds: [],
    failedIds: [],
    successCount,
    failedCount,
    hasIds: false,
    hasCounts: hasExplicitCounts
  }
}
const handleBulkToggleSchedulable = async (schedulable: boolean) => {
  const accountIds = [...selIds.value]
  try {
    const result = await adminAPI.accounts.bulkUpdate(accountIds, {
      schedulable,
      ...(props.scope !== 'all' ? { filters: { scope: props.scope } } : {})
    })
    const { successIds, failedIds, successCount, failedCount, hasIds, hasCounts } = normalizeBulkSchedulableResult(result, accountIds)
    if (!hasIds && !hasCounts) {
      appStore.showError(t('admin.accounts.bulkSchedulableResultUnknown'))
      setSelectedIds(accountIds)
      load().catch((error) => {
        console.error('Failed to refresh accounts:', error)
      })
      return
    }
    if (successIds.length > 0) {
      updateSchedulableInList(successIds, schedulable)
    }
    if (successCount > 0 && failedCount === 0) {
      const message = schedulable
        ? t('admin.accounts.bulkSchedulableEnabled', { count: successCount })
        : t('admin.accounts.bulkSchedulableDisabled', { count: successCount })
      appStore.showSuccess(message)
    }
    if (failedCount > 0) {
      const message = hasCounts || hasIds
        ? t('admin.accounts.bulkSchedulablePartial', { success: successCount, failed: failedCount })
        : t('admin.accounts.bulkSchedulableResultUnknown')
      appStore.showError(message)
      setSelectedIds(failedIds.length > 0 ? failedIds : accountIds)
    } else {
      if (hasIds) clearSelection()
      else setSelectedIds(accountIds)
    }
  } catch (error) {
    console.error('Failed to bulk toggle schedulable:', error)
    appStore.showError(t('common.error'))
  }
}
const buildBulkEditFilterSnapshot = () => {
  const rawParams = toRaw(params) as Record<string, unknown>
  const sortOrder: AccountSortOrder = rawParams.sort_order === 'desc' ? 'desc' : 'asc'
  return {
    platform: typeof rawParams.platform === 'string' ? rawParams.platform : '',
    type: typeof rawParams.type === 'string' ? rawParams.type : '',
    status: typeof rawParams.status === 'string' ? rawParams.status : '',
    group: typeof rawParams.group === 'string' ? rawParams.group : '',
    search: typeof rawParams.search === 'string' ? rawParams.search : '',
    preferred: typeof rawParams.preferred === 'string' ? rawParams.preferred : '',
    quality_filter: typeof rawParams.quality_filter === 'string' ? rawParams.quality_filter : '',
    privacy_mode: typeof rawParams.privacy_mode === 'string' ? rawParams.privacy_mode : '',
    upstream_config_id: typeof rawParams.upstream_config_id === 'string' ? rawParams.upstream_config_id : '',
    upstream_key_id: typeof rawParams.upstream_key_id === 'string' ? rawParams.upstream_key_id : '',
    sort_by: typeof rawParams.sort_by === 'string' ? rawParams.sort_by : '',
    sort_order: sortOrder,
    ...(props.scope !== 'all' ? { scope: props.scope } : {})
  }
}

const handleSelectAllResults = async () => {
  if (selectingAllResults.value || pagination.total === 0) return

  const requestVersion = ++selectionRequestVersion.value
  const filters = buildBulkEditFilterSnapshot()
  selectingAllResults.value = true
  try {
    const ids = await fetchAllAccountIds(
      (page, pageSize, requestFilters) => fetchAccounts(page, pageSize, requestFilters),
      filters
    )
    if (requestVersion !== selectionRequestVersion.value) return

    setSelectedIds(ids)
    selectedAllResultIDs.value = new Set(ids)
  } catch (error) {
    if (requestVersion !== selectionRequestVersion.value) return
    console.error('Failed to select all account results:', error)
    appStore.showError(t('admin.accounts.bulkActions.selectAllFailed'))
  } finally {
    if (requestVersion === selectionRequestVersion.value) {
      selectingAllResults.value = false
    }
  }
}

const collectSelectionMetadata = (rows: Account[]) => {
  const selectedPlatforms = Array.from(new Set(rows.map(account => account.platform)))
  const selectedTypes = Array.from(new Set(rows.map(account => account.type)))
  return { selectedPlatforms, selectedTypes }
}

const openBulkEditSelected = () => {
  bulkEditTarget.value = {
    mode: 'selected',
    accountIds: [...selIds.value],
    selectedPlatforms: [...selPlatforms.value],
    selectedTypes: [...selTypes.value]
  }
  showBulkEdit.value = true
}

const openBulkEditFiltered = async () => {
  const filters = buildBulkEditFilterSnapshot()
  const preview = await fetchAccounts(1, 100, filters)
  let { selectedPlatforms, selectedTypes } = collectSelectionMetadata(preview.items)
  if (preview.total > preview.items.length) {
    selectedPlatforms = filters.platform ? [filters.platform as AccountPlatform] : []
    selectedTypes = filters.type ? [filters.type as AccountType] : []
  }
  bulkEditTarget.value = {
    mode: 'filtered',
    filters,
    previewCount: preview.total,
    selectedPlatforms,
    selectedTypes
  }
  showBulkEdit.value = true
}

const handleBulkUpdated = () => {
  showBulkEdit.value = false
  bulkEditTarget.value = null
  clearSelection()
  reload()
}
const handleDataImported = () => { showImportData.value = false; reload() }
const ACCOUNT_UNGROUPED_GROUP_QUERY_VALUE = 'ungrouped'
const ACCOUNT_PRIVACY_MODE_UNSET_QUERY_VALUE = '__unset__'
const buildAccountQueryFilters = () => ({
  platform: params.platform || '',
  type: params.type || '',
  status: params.status || '',
  group: params.group || '',
  privacy_mode: params.privacy_mode || '',
  search: params.search || '',
  preferred: params.preferred || '',
  quality_filter: params.quality_filter || '',
  sort_by: sortState.sort_by,
  sort_order: sortState.sort_order
})
const accountMatchesCurrentFilters = (account: Account) => {
  const filters = buildAccountQueryFilters()
  if (filters.platform && account.platform !== filters.platform) return false
  if (filters.type && account.type !== filters.type) return false
  if (filters.status) {
    const now = Date.now()
    const rateLimitResetAt = account.rate_limit_reset_at ? new Date(account.rate_limit_reset_at).getTime() : Number.NaN
    const isRateLimited = Number.isFinite(rateLimitResetAt) && rateLimitResetAt > now
    const tempUnschedUntil = account.temp_unschedulable_until ? new Date(account.temp_unschedulable_until).getTime() : Number.NaN
    const isTempUnschedulable = Number.isFinite(tempUnschedUntil) && tempUnschedUntil > now

    if (filters.status === 'active') {
      if (account.status !== 'active' || isRateLimited || isTempUnschedulable || !account.schedulable) return false
    } else if (filters.status === 'rate_limited') {
      if (account.status !== 'active' || !isRateLimited || isTempUnschedulable) return false
    } else if (filters.status === 'temp_unschedulable') {
      if (account.status !== 'active' || !isTempUnschedulable) return false
    } else if (filters.status === 'unschedulable') {
      if (account.status !== 'active' || account.schedulable || isRateLimited || isTempUnschedulable) return false
    } else if (account.status !== filters.status) {
      return false
    }
  }
  if (filters.group) {
    const groupIds = account.group_ids ?? account.groups?.map((group) => group.id) ?? []
    if (filters.group === ACCOUNT_UNGROUPED_GROUP_QUERY_VALUE) {
      if (groupIds.length > 0) return false
    } else if (!groupIds.includes(Number(filters.group))) {
      return false
    }
  }
  const privacyMode = typeof account.extra?.privacy_mode === 'string' ? account.extra.privacy_mode : ''
  if (filters.privacy_mode) {
    if (filters.privacy_mode === ACCOUNT_PRIVACY_MODE_UNSET_QUERY_VALUE) {
      if (privacyMode.trim() !== '') return false
    } else if (privacyMode !== filters.privacy_mode) {
      return false
    }
  }
  const search = String(filters.search || '').trim().toLowerCase()
  if (search && !account.name.toLowerCase().includes(search)) return false
  if (filters.preferred === '1' && !(account.preferred_group_ids ?? []).some((groupId) => {
    if (!filters.group || filters.group === ACCOUNT_UNGROUPED_GROUP_QUERY_VALUE) return true
    return groupId === Number(filters.group)
  })) return false
  return true
}
const syncPaginationAfterLocalRemoval = () => {
  const nextTotal = Math.max(0, pagination.total - 1)
  pagination.total = nextTotal
  pagination.pages = nextTotal > 0 ? Math.ceil(nextTotal / pagination.page_size) : 0

  const maxPage = Math.max(1, pagination.pages || 1)

  if (pagination.page > maxPage) {
    pagination.page = maxPage
  }
  // 行被本地移除后不立刻全量补页，改为提示用户手动同步。
  hasPendingListSync.value = nextTotal > 0
}

const patchAccountInList = (updatedAccount: Account) => {
  const index = accounts.value.findIndex(account => account.id === updatedAccount.id)
  if (index === -1) return
  const mergedAccount = mergeRuntimeFields(accounts.value[index], updatedAccount)
  if (!accountMatchesCurrentFilters(mergedAccount)) {
    accounts.value = accounts.value.filter(account => account.id !== mergedAccount.id)
    syncPaginationAfterLocalRemoval()
    removeSelectedAccounts([mergedAccount.id])
    if (menu.acc?.id === mergedAccount.id) {
      closeMenu()
      menu.acc = null
    }
    return
  }
  const nextAccounts = [...accounts.value]
  nextAccounts[index] = mergedAccount
  accounts.value = nextAccounts
  syncAccountRefs(mergedAccount)
}
const patchUpstreamBillingSnapshot = (accountID: number, snapshot: UpstreamBillingProbeSnapshot) => {
  const account = accounts.value.find(item => item.id === accountID)
  if (!account) return
  upstreamBillingNow.value = Date.now()
  patchAccountInList({
    ...account,
    ...(typeof snapshot.synced_rate_multiplier === 'number'
      ? { rate_multiplier: snapshot.synced_rate_multiplier }
      : {}),
    extra: { ...account.extra, upstream_billing_probe: snapshot }
  })
}
const refreshAccountsAfterUpstreamBillingProbe = async () => {
  await refreshUpstreamBillingSortedList(true)
}
const handleProbeUpstreamBilling = async (account: Account) => {
  if (probingUpstreamBilling.has(account.id)) return
  probingUpstreamBilling.add(account.id)
  try {
    const result = await adminAPI.accounts.probeUpstreamBilling(account.id)
    if (result.snapshot) {
      patchUpstreamBillingSnapshot(account.id, result.snapshot)
      await refreshAccountsAfterUpstreamBillingProbe()
    }
  } catch (error) {
    console.error('Failed to probe upstream billing:', error)
    appStore.showError(extractApiErrorMessage(error, t('admin.accounts.upstreamBilling.probeFailed')))
  } finally {
    probingUpstreamBilling.delete(account.id)
  }
}
const handleAccountUpdated = (updatedAccount: Account) => {
  patchAccountInList(updatedAccount)
  enterAutoRefreshSilentWindow()
}
const handleManagedModelSyncRefresh = async () => {
  await load()
  const editingID = edAcc.value?.id
  if (editingID) {
    const detail = await loadAccountDetails({ id: editingID })
    if (detail && edAcc.value?.id === editingID) edAcc.value = detail
  }
}

const handleAccountError = ({ id, message }: { id: number; message: string }) => {
  const account = accounts.value.find(item => item.id === id)
  if (account) handleAccountUpdated({ ...account, status: 'error', schedulable: false, error_message: message })
}
const syncUpstreamGroup = async (account: AccountListItem) => {
  if (!canSyncAccountUpstreamGroup(account) || syncingUpstreamGroup.has(account.id)) return
  syncingUpstreamGroup.add(account.id)
  try {
    const fields = await adminAPI.accounts.previewUpstreamGroup({ account_id: account.id })
    if (!fields.name && !fields.notes) {
      appStore.showInfo(t('admin.accounts.upstreamBilling.groupUnavailable'))
      return
    }
    if (fields.name === account.name) delete fields.name
    if (fields.notes === account.notes) delete fields.notes
    if (fields.name || fields.notes) {
      handleAccountUpdated(await adminAPI.accounts.update(account.id, fields))
    }
    appStore.showSuccess(t('admin.accounts.upstreamBilling.groupSynced'))
  } catch (error) {
    appStore.showError(extractApiErrorMessage(error, t('admin.accounts.upstreamBilling.groupFailed')))
  } finally {
    syncingUpstreamGroup.delete(account.id)
  }
}
const formatExportTimestamp = () => {
  const now = new Date()
  const pad2 = (value: number) => String(value).padStart(2, '0')
  return `${now.getFullYear()}${pad2(now.getMonth() + 1)}${pad2(now.getDate())}${pad2(now.getHours())}${pad2(now.getMinutes())}${pad2(now.getSeconds())}`
}
const openExportDataDialog = () => {
  includeProxyOnExport.value = true
  showExportDataDialog.value = true
}
const handleExportData = async () => {
  if (exportingData.value) return
  exportingData.value = true
  try {
    const dataPayload = await accountExportStepUp.run(() => adminAPI.accounts.exportData(
      selIds.value.length > 0
        ? { ids: selIds.value, includeProxies: includeProxyOnExport.value }
        : {
            includeProxies: includeProxyOnExport.value,
            filters: buildAccountQueryFilters()
          }
    ))
    const timestamp = formatExportTimestamp()
    const filename = `sub2api-account-${timestamp}.json`
    const blob = new Blob([JSON.stringify(dataPayload, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    link.click()
    URL.revokeObjectURL(url)
    // spark 影子账号被后端排除出备份(其凭据透传母账号、调度配置不可经凭据型导入重建);
    // 跳过非零时明确提示用户,避免「下载成功但少了账号」的静默丢失。
    if (dataPayload.skipped_shadows && dataPayload.skipped_shadows > 0) {
      appStore.showWarning(t('admin.accounts.dataExportedSkippedShadows', { count: dataPayload.skipped_shadows }))
    }
    if (dataPayload.skipped_upstream_accounts && dataPayload.skipped_upstream_accounts > 0) {
      appStore.showWarning(t('admin.accounts.dataExportedSkippedUpstreamAccounts', { count: dataPayload.skipped_upstream_accounts }))
    }
    if (!dataPayload.skipped_shadows && !dataPayload.skipped_upstream_accounts) {
      appStore.showSuccess(t('admin.accounts.dataExported'))
    }
  } catch (error: any) {
    if (isStepUpCancelled(error)) {
      // 用户主动取消 step-up 验证，静默返回，不弹错误提示。
    } else if (isStepUpBlocked(error)) {
      appStore.showError(
        stepUpBlockReason(error) === 'STEP_UP_ADMIN_API_KEY_FORBIDDEN'
          ? t('stepUp.adminApiKeyForbidden')
          : t('stepUp.notEnabled')
      )
    } else {
      appStore.showError(error?.message || t('admin.accounts.dataExportFailed'))
    }
  } finally {
    exportingData.value = false
    showExportDataDialog.value = false
  }
}
const accountExportStepUp = useStepUp()
const closeTestModal = () => { showTest.value = false; testingAcc.value = null }
const closeStatsModal = () => { showStats.value = false; statsAcc.value = null }
const closeReAuthModal = () => { showReAuth.value = false; reAuthAcc.value = null }
const handleTest = async (a: AccountListItem) => {
  const account = await loadAccountDetails(a)
  if (!account) return
  testingAcc.value = account
  showTest.value = true
}
const handleViewStats = async (a: AccountListItem) => {
  const account = await loadAccountDetails(a)
  if (!account) return
  statsAcc.value = account
  showStats.value = true
}
const handleSchedule = async (a: Account) => {
  scheduleAcc.value = a
  scheduleModelOptions.value = []
  showSchedulePanel.value = true
  try {
    const models = await adminAPI.accounts.getAvailableModels(a.id)
    scheduleModelOptions.value = models.map((m: ClaudeModel) => ({ value: m.id, label: m.display_name || m.id }))
  } catch {
    scheduleModelOptions.value = []
  }
}
const closeSchedulePanel = () => { showSchedulePanel.value = false; scheduleAcc.value = null; scheduleModelOptions.value = [] }
const handleReAuth = (a: Account) => { reAuthAcc.value = a; showReAuth.value = true }
const duplicatingAccountIDs = new Set<number>()
const handleDuplicateAccount = async (a: Account) => {
  if (duplicatingAccountIDs.has(a.id)) return
  duplicatingAccountIDs.add(a.id)
  try {
    const duplicate = await adminAPI.accounts.duplicate(a.id)
    appStore.showSuccess(t('admin.accounts.duplicateSuccess', { name: duplicate.name }))
    reload()
  } catch (error: any) {
    console.error('Failed to duplicate account:', error)
    appStore.showError(error?.message || t('admin.accounts.duplicateFailed'))
  } finally {
    duplicatingAccountIDs.delete(a.id)
  }
}
const lastManualRefreshAt = new Map<number, number>()
const MANUAL_REFRESH_WARN_INTERVAL_MS = 60_000

const handleRefresh = async (a: Account) => {
  // 只提醒不阻拦：短时间内反复手动刷新可能与后台自动刷新竞争同一份轮换令牌
  const lastAt = lastManualRefreshAt.get(a.id) ?? 0
  if (Date.now() - lastAt < MANUAL_REFRESH_WARN_INTERVAL_MS) {
    appStore.showWarning(t('admin.accounts.refreshTokenFrequentWarning'))
  }
  lastManualRefreshAt.set(a.id, Date.now())
  try {
    const result = await adminAPI.accounts.refreshCredentials(a.id)
    patchAccountInList(result.account)
    enterAutoRefreshSilentWindow()
    if (result.warning) appStore.showWarning(result.message)
  } catch (error) {
    console.error('Failed to refresh credentials:', error)
  }
}
const handleRecoverState = async (a: Account) => {
  try {
    const updated = await adminAPI.accounts.recoverState(a.id)
    patchAccountInList(updated)
    enterAutoRefreshSilentWindow()
    appStore.showSuccess(t('admin.accounts.recoverStateSuccess'))
  } catch (error: any) {
    console.error('Failed to recover account state:', error)
    appStore.showError(error?.message || t('admin.accounts.recoverStateFailed'))
  }
}
const handleResetQuota = async (a: Account) => {
  try {
    const updated = await adminAPI.accounts.resetAccountQuota(a.id)
    patchAccountInList(updated)
    enterAutoRefreshSilentWindow()
    appStore.showSuccess(t('common.success'))
  } catch (error) {
    console.error('Failed to reset quota:', error)
  }
}

const privacyResultMessageKey = (account: Account): { type: 'success' | 'error'; key: string } => {
  const mode = typeof account.extra?.privacy_mode === 'string' ? account.extra.privacy_mode : ''
  if (account.platform === 'openai') {
    switch (mode) {
      case 'training_off':
        return { type: 'success', key: 'admin.accounts.privacyTrainingOff' }
      case 'training_set_cf_blocked':
        return { type: 'error', key: 'admin.accounts.privacyCfBlocked' }
      default:
        return { type: 'error', key: 'admin.accounts.privacyFailed' }
    }
  }
  if (account.platform === 'antigravity') {
    if (mode === 'privacy_set') {
      return { type: 'success', key: 'admin.accounts.privacyAntigravitySet' }
    }
    return { type: 'error', key: 'admin.accounts.privacyAntigravityFailed' }
  }
  return { type: 'error', key: 'admin.accounts.privacyFailed' }
}

const handleSetPrivacy = async (a: Account) => {
  try {
    const updated = await adminAPI.accounts.setPrivacy(a.id)
    patchAccountInList(updated)
    enterAutoRefreshSilentWindow()
    const result = privacyResultMessageKey(updated)
    if (result.type === 'success') {
      appStore.showSuccess(t(result.key))
    } else {
      appStore.showError(t(result.key))
    }
  } catch (error: any) {
    console.error('Failed to set privacy:', error)
    appStore.showError(error?.response?.data?.message || t('admin.accounts.privacyFailed'))
  }
}
const onRevertFallback = async (a: Account) => {
  try {
    await adminAPI.accounts.revertProxyFallback(a.id)
    appStore.showSuccess(t('admin.accounts.revertProxySuccess'))
    reload()
  } catch (error: any) {
    console.error('Failed to revert proxy fallback:', error)
    appStore.showError(error?.response?.data?.message || t('admin.accounts.revertProxyFailed'))
  }
}
const handleCreateSparkShadow = (a: Account) => {
  creatingShadowAcc.value = a
  showCreateShadowDialog.value = true
}
const confirmCreateSparkShadow = async () => {
  const a = creatingShadowAcc.value
  if (!a) return
  try {
    await adminAPI.accounts.createSparkShadow(a.id, { name: `${a.name} (Spark)` })
    showCreateShadowDialog.value = false
    creatingShadowAcc.value = null
    appStore.showSuccess(t('admin.accounts.createSparkShadowSuccess'))
    reload()
  } catch (error: any) {
    console.error('Failed to create spark shadow:', error)
    appStore.showError(error?.response?.data?.message || t('admin.accounts.createSparkShadowFailed'))
  }
}
const handleDelete = (a: Account) => { deletingAcc.value = a; showDeleteDialog.value = true }
const confirmDelete = async () => { if(!deletingAcc.value) return; try { await adminAPI.accounts.delete(deletingAcc.value.id); showDeleteDialog.value = false; deletingAcc.value = null; reload() } catch (error) { console.error('Failed to delete account:', error) } }
const handleToggleSchedulable = async (a: Account) => {
  const nextSchedulable = !a.schedulable
  togglingSchedulable.value = a.id
  try {
    const updated = await adminAPI.accounts.setSchedulable(a.id, nextSchedulable)
    updateSchedulableInList([a.id], updated?.schedulable ?? nextSchedulable)
    enterAutoRefreshSilentWindow()
  } catch (error) {
    console.error('Failed to toggle schedulable:', error)
    appStore.showError(t('admin.accounts.failedToToggleSchedulable'))
  } finally {
    togglingSchedulable.value = null
  }
}
const handleTogglePreferred = async (account: AccountListItem, groupID: number, preferred: boolean) => {
  const operationKey = `${account.id}:${groupID}`
  if (togglingPreferredAccounts.has(operationKey)) return

  const previousIDs = [...(account.preferred_group_ids ?? [])]
  const nextIDs = preferred
    ? [...new Set([...previousIDs, groupID])]
    : previousIDs.filter(id => id !== groupID)
  account.preferred_group_ids = nextIDs
  togglingPreferredAccounts.add(operationKey)
  try {
    if (preferred) {
      await adminAPI.groups.setAccountPreferred(groupID, account.id)
    } else {
      await adminAPI.groups.clearAccountPreferred(groupID, account.id)
    }
    enterAutoRefreshSilentWindow()
  } catch (error) {
    account.preferred_group_ids = previousIDs
    console.error('Failed to toggle preferred account:', error)
    appStore.showError(extractApiErrorMessage(error, t('admin.accounts.preferredToggleFailed')))
  } finally {
    togglingPreferredAccounts.delete(operationKey)
  }
}
const handleShowTempUnsched = (a: Account) => { tempUnschedAcc.value = a; showTempUnsched.value = true }
const handleTempUnschedReset = async (updated: Account) => {
  showTempUnsched.value = false
  tempUnschedAcc.value = null
  patchAccountInList(updated)
  enterAutoRefreshSilentWindow()
}
const formatExpiresAt = (value: number | null) => {
  if (!value) return '-'
  return formatDateTime(
    new Date(value * 1000),
    {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false
    },
    'sv-SE'
  )
}
const isExpired = (value: number | null) => {
  if (!value) return false
  return value * 1000 <= Date.now()
}
// 所绑定代理的有效期(逻辑同 /admin/proxies,见 utils/proxyExpiry)
const proxyExpiryBadge = (p: AccountProxy): string => proxyExpiryBadgeClass(p.expires_at, p.status)
const proxyExpiryText = (p: AccountProxy): string => {
  const { key, params } = proxyExpiryLabelKey(p.expires_at, p.status)
  return params ? t(key, params) : t(key)
}

// 表格滚动时关闭行操作菜单，并让顶部工具菜单继续贴紧触发按钮。
const handleScroll = (event: Event) => {
  if (event.target instanceof Element && event.target.closest('.action-menu-content')) return
  menu.show = false
  if (showAccountToolsDropdown.value) updateAccountToolsDropdownPosition()
}

const handleViewportResize = () => {
  if (showAccountToolsDropdown.value) updateAccountToolsDropdownPosition()
}

// 点击外部关闭顶部下拉菜单
const handleClickOutside = (event: MouseEvent) => {
  const target = event.target as HTMLElement
  if (accountToolsDropdownRef.value && !accountToolsDropdownRef.value.contains(target)) {
    showAccountToolsDropdown.value = false
  }
  if (autoRefreshDropdownRef.value && !autoRefreshDropdownRef.value.contains(target)) {
    showAutoRefreshDropdown.value = false
  }
}

onMounted(async () => {
  if (typeof window !== 'undefined') {
    desktopViewportMediaQuery = window.matchMedia(desktopViewportQuery)
    isDesktopViewport.value = desktopViewportMediaQuery.matches
    desktopViewportListener = (event: MediaQueryListEvent) => {
      isDesktopViewport.value = event.matches
    }
    if (typeof desktopViewportMediaQuery.addEventListener === 'function') {
      desktopViewportMediaQuery.addEventListener('change', desktopViewportListener)
    } else {
      desktopViewportMediaQuery.addListener(desktopViewportListener)
    }
  }

  syncAccountListDerivedParams()
  const initialContext = accountListContextKey.value
  const initialLoad = load()
  const initialGeneration = autoRefreshRequestGeneration
  void initialLoad.catch(error => reportAccountListError(error, initialContext, initialGeneration))
  loadUpstreamBillingProbeGlobalState()
  const [, groupsResult] = await Promise.allSettled([
    loadProxies(),
    adminAPI.groups.getAll()
  ])
  if (groupsResult.status === 'fulfilled') {
    groups.value = groupsResult.value
  } else {
    console.error('Failed to load groups:', groupsResult.reason)
  }
  window.addEventListener('scroll', handleScroll, true)
  window.addEventListener('resize', handleViewportResize)
  document.addEventListener('click', handleClickOutside)
  document.addEventListener('visibilitychange', scheduleQualityBoundary)

  if (autoRefreshEnabled.value) {
    autoRefreshDeadline.value = Date.now() + autoRefreshIntervalSeconds.value * 1000
    resumeAutoRefresh()
  } else {
    pauseAutoRefresh()
  }
})

onUnmounted(() => {
  accountListDisposed = true
  invalidateAccountRefresh()
  usageBatchGeneration += 1
  inFlightUsageBatch.clear()
  forcedUsageBatchFollowups.clear()
  cancelAccountQualityRequest()
  if (qualityBoundaryTimer) clearTimeout(qualityBoundaryTimer)
  upstreamBillingRateAbortController?.abort()
  if (usageBatchFlushTimer !== null) {
    clearTimeout(usageBatchFlushTimer)
    usageBatchFlushTimer = null
  }
  pendingUsageBatchIds.clear()
  pendingForcedUsageBatchIds.clear()
  window.removeEventListener('scroll', handleScroll, true)
  window.removeEventListener('resize', handleViewportResize)
  document.removeEventListener('click', handleClickOutside)
  document.removeEventListener('visibilitychange', scheduleQualityBoundary)
  if (desktopViewportMediaQuery && desktopViewportListener) {
    if (typeof desktopViewportMediaQuery.removeEventListener === 'function') {
      desktopViewportMediaQuery.removeEventListener('change', desktopViewportListener)
    } else {
      desktopViewportMediaQuery.removeListener(desktopViewportListener)
    }
  }
  desktopViewportListener = null
  desktopViewportMediaQuery = null
})
</script>

<style scoped>
.account-tools-menu-item {
  @apply flex w-full items-center gap-3 rounded-md px-3 py-2 text-sm text-gray-700 transition-colors hover:bg-gray-100 dark:text-gray-200 dark:hover:bg-dark-700;
}

.account-tools-menu-icon {
  @apply inline-flex h-8 w-8 flex-shrink-0 items-center justify-center rounded-md;
}
</style>
