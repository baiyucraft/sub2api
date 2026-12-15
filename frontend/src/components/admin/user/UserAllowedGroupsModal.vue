<template>
  <BaseDialog :show="show" :title="t('admin.users.groupConfig')" width="wide" @close="$emit('close')">
    <div v-if="user" class="space-y-6">
      <!-- 用户信息头部 -->
      <div class="flex items-center gap-4 rounded-2xl bg-gradient-to-r from-primary-50 to-primary-100 p-5 dark:from-primary-900/30 dark:to-primary-800/20">
        <div class="flex h-14 w-14 items-center justify-center rounded-full bg-white shadow-sm dark:bg-dark-700">
          <span class="text-2xl font-semibold text-primary-600 dark:text-primary-400">{{ user.email.charAt(0).toUpperCase() }}</span>
        </div>
        <div class="flex-1">
          <p class="text-lg font-semibold text-gray-900 dark:text-white">{{ user.email }}</p>
          <p class="mt-1 text-sm text-gray-600 dark:text-gray-400">{{ t('admin.users.groupConfigHint', { email: user.email }) }}</p>
        </div>
      </div>

      <!-- 加载状态 -->
      <div v-if="loading" class="flex justify-center py-12">
        <svg class="h-10 w-10 animate-spin text-primary-500" fill="none" viewBox="0 0 24 24">
          <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
          <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
        </svg>
      </div>

      <div v-else class="space-y-6">
        <section class="rounded-xl border border-gray-200 bg-gray-50 p-4 dark:border-dark-600 dark:bg-dark-800" aria-labelledby="default-group-rate-label">
          <div class="flex flex-wrap items-start justify-between gap-4">
            <div class="min-w-0 flex-1">
              <label id="default-group-rate-label" for="default-group-rate-percent" class="text-sm font-semibold text-gray-800 dark:text-gray-200">
                {{ t('admin.users.defaultGroupRatePercent') }}
              </label>
              <p class="mt-1 text-xs leading-relaxed text-gray-500 dark:text-gray-400">{{ t('admin.users.defaultGroupRatePercentHint') }}</p>
            </div>
            <div class="relative flex-shrink-0">
              <input
                id="default-group-rate-percent"
                data-test="default-group-rate-percent"
                type="number"
                step="0.01"
                min="0"
                :value="defaultGroupRateInput"
                @input="updateDefaultGroupRatePercent(($event.target as HTMLInputElement).value)"
                :aria-invalid="defaultGroupRateInvalid"
                :disabled="!loaded || submitting"
                class="hide-spinner w-28 rounded-lg border border-gray-300 bg-white py-2 pl-3 pr-8 text-sm font-medium focus:border-primary-500 focus:outline-none focus:ring-2 focus:ring-primary-500/20 disabled:opacity-50 dark:border-dark-500 dark:bg-dark-700"
              />
              <span class="pointer-events-none absolute right-3 top-2 text-sm text-gray-400">%</span>
            </div>
          </div>
          <p v-if="defaultGroupRateInvalid" role="alert" class="mt-2 text-xs text-red-600 dark:text-red-400">{{ t('admin.users.defaultGroupRateInvalid') }}</p>
          <div class="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-gray-200 pt-3 dark:border-dark-600">
            <p data-test="group-rate-override-count" class="text-xs text-gray-500 dark:text-gray-400">
              {{ t('admin.users.groupRateOverrideCount', { count: groupRateOverrideCount }) }}
            </p>
            <button
              type="button"
              data-test="reset-group-rate-percents"
              :disabled="!loaded || submitting || groupRateOverrideCount === 0"
              @click="resetAllGroupRatePercents"
              class="btn btn-secondary px-3 py-1.5 text-xs disabled:cursor-not-allowed disabled:opacity-50"
            >{{ t('admin.users.resetGroupRatePercents') }}</button>
          </div>
          <p v-if="resetGroupRatePercents" data-test="group-rate-reset-pending" class="mt-2 text-xs text-primary-600 dark:text-primary-400">{{ t('admin.users.resetGroupRatePercentsPending') }}</p>
        </section>

        <section v-if="rateDiscount" class="rounded-xl border border-sky-200 bg-sky-50/70 p-4 dark:border-sky-800/60 dark:bg-sky-950/20" data-test="rate-discount-readonly">
          <h4 class="text-sm font-semibold text-sky-900 dark:text-sky-200">{{ t('admin.users.rateDiscount.title') }}</h4>
          <template v-if="rateDiscount.coverage_complete">
            <p class="mt-2 text-sm text-sky-800 dark:text-sky-300">{{ t('admin.users.rateDiscount.spend', { amount: rateDiscount.spend_usd?.toFixed(2) ?? '0.00' }) }}</p>
          </template>
          <p v-else class="mt-2 text-sm text-amber-700 dark:text-amber-300">{{ t('admin.users.rateDiscount.unavailable') }}</p>
          <p v-if="rateDiscount.rate_percent !== null && rateDiscount.tier_threshold_usd !== null" class="mt-1 text-sm text-sky-800 dark:text-sky-300">
            {{ t('admin.users.rateDiscount.tier', { threshold: rateDiscount.tier_threshold_usd, rate: rateDiscount.rate_percent }) }}
          </p>
          <p v-else-if="rateDiscount.coverage_complete" class="mt-1 text-sm text-sky-800 dark:text-sky-300">{{ t('admin.users.rateDiscount.noTier') }}</p>
          <p class="mt-1 text-xs text-sky-700 dark:text-sky-400">{{ t('admin.users.rateDiscount.refresh', { time: new Date(rateDiscount.next_refresh_at).toLocaleString() }) }}</p>
        </section>

        <!-- 专属分组区域 -->
        <div v-if="exclusiveGroups.length > 0">
          <div class="mb-3 flex items-center gap-2">
            <div class="h-1.5 w-1.5 rounded-full bg-purple-500"></div>
            <h4 class="text-sm font-semibold text-gray-700 dark:text-gray-300">{{ t('admin.users.exclusiveGroups') }}</h4>
            <span class="text-xs text-gray-400">({{ exclusiveGroupConfigs.filter(c => c.isSelected).length }}/{{ exclusiveGroupConfigs.length }})</span>
          </div>
          <div class="grid gap-3">
            <div
              v-for="config in exclusiveGroupConfigs"
              :key="config.groupId"
              class="group relative overflow-hidden rounded-xl border-2 p-4 transition-all duration-200"
              :class="config.isSelected
                ? 'border-primary-400 bg-primary-50/50 shadow-sm dark:border-primary-500 dark:bg-primary-900/20'
                : 'border-gray-200 bg-white hover:border-gray-300 dark:border-dark-600 dark:bg-dark-800 dark:hover:border-dark-500'"
            >
              <div class="flex items-center gap-4">
                <!-- 复选框 -->
                <div class="flex-shrink-0">
                  <label class="relative flex h-6 w-6 cursor-pointer items-center justify-center">
                    <input
                      type="checkbox"
                      :checked="config.isSelected"
                      @change="toggleExclusiveGroup(config.groupId)"
                      class="peer sr-only"
                    />
                    <div class="h-5 w-5 rounded-md border-2 border-gray-300 transition-all peer-checked:border-primary-500 peer-checked:bg-primary-500 dark:border-dark-500 peer-checked:dark:border-primary-500">
                      <svg v-if="config.isSelected" class="h-full w-full text-white" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="3">
                        <path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7" />
                      </svg>
                    </div>
                  </label>
                </div>

                <!-- 分组信息 -->
                <div class="min-w-0 flex-1">
                  <div class="flex items-center gap-2">
                    <span class="text-base font-semibold text-gray-900 dark:text-white">{{ config.groupName }}</span>
                    <span class="inline-flex items-center rounded-full bg-purple-100 px-2 py-0.5 text-xs font-medium text-purple-700 dark:bg-purple-900/40 dark:text-purple-300">
                      {{ t('admin.groups.exclusive') }}
                    </span>
                  </div>
                  <div class="mt-1.5 flex items-center gap-3 text-sm">
                    <span class="inline-flex items-center gap-1 text-gray-500 dark:text-gray-400">
                      <PlatformIcon :platform="config.platform" size="xs" />
                      <span>{{ config.platform }}</span>
                    </span>
                    <span class="text-gray-300 dark:text-dark-500">•</span>
                    <span class="text-gray-500 dark:text-gray-400">
                      {{ t('admin.users.defaultRate') }}: <span class="font-medium text-gray-700 dark:text-gray-300">{{ config.defaultRate }}x</span>
                    </span>
                  </div>
                </div>

                <!-- 专属倍率输入：实际值 + 相对普通倍率百分比 -->
                <div class="flex flex-shrink-0 items-start gap-2">
                  <label class="text-xs font-medium text-gray-600 dark:text-gray-400">
                    <span class="mb-1 block">{{ t('admin.users.actualRate') }}</span>
                  <input
                    type="number"
                    step="0.001"
                    min="0"
                    :value="getCustomRate(config) ?? ''"
                    @input="updateCustomRate(config.groupId, ($event.target as HTMLInputElement).value)"
                    :placeholder="String(config.defaultRate)"
                    :data-test="`group-effective-rate-${config.groupId}`"
                    :disabled="config.defaultRate <= 0"
                    :title="config.defaultRate > 0 ? t('admin.users.actualRateHint') : t('admin.users.actualRateUnavailable')"
                    class="hide-spinner w-24 rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm font-medium transition-colors focus:border-primary-500 focus:outline-none focus:ring-2 focus:ring-primary-500/20 disabled:cursor-not-allowed disabled:bg-gray-100 disabled:text-gray-400 dark:border-dark-500 dark:bg-dark-700 dark:focus:border-primary-500 dark:disabled:bg-dark-600"
                  />
                  <p v-if="rateDiscount" class="mt-1 text-xs text-gray-500 dark:text-gray-400" :data-test="`group-resolved-rate-${config.groupId}`">
                    {{ t('admin.users.rateDiscount.effective', { rate: getResolvedGroupRate(config).toFixed(4) }) }}
                  </p>
                  </label>
                  <label class="text-xs font-medium text-gray-600 dark:text-gray-400">
                    <span class="mb-1 block">{{ t('admin.users.relativeRatePercent') }}</span>
                    <input
                      type="number"
                      step="0.01"
                      min="0"
                      :value="config.customRatePercent ?? ''"
                      @input="updateCustomRatePercent(config.groupId, ($event.target as HTMLInputElement).value)"
                      :data-test="`group-rate-percent-${config.groupId}`"
                      :placeholder="String(effectiveDefaultGroupRatePercent)"
                      :title="t('admin.users.relativeRatePercentHint')"
                      class="hide-spinner w-24 rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm font-medium transition-colors focus:border-primary-500 focus:outline-none focus:ring-2 focus:ring-primary-500/20 dark:border-dark-500 dark:bg-dark-700"
                    />
                    <span v-if="config.customRatePercent === null" :data-test="`group-rate-inheritance-${config.groupId}`" class="mt-1 block text-xs font-normal text-gray-400">{{ t('admin.users.inheritGroupRatePercent', { percent: effectiveDefaultGroupRatePercent }) }}</span>
                  </label>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- 公开分组区域 -->
        <div v-if="publicGroups.length > 0">
          <div class="mb-3 flex flex-wrap items-center gap-2">
            <div class="h-1.5 w-1.5 rounded-full bg-green-500"></div>
            <h4 class="text-sm font-semibold text-gray-700 dark:text-gray-300">
              {{ restrictPublicGroups ? t('admin.users.publicGroupsRestricted') : t('admin.users.publicGroups') }}
            </h4>
            <span class="text-xs text-gray-400">({{ publicGroupConfigs.length }})</span>
            <label class="ml-auto flex cursor-pointer items-center gap-2 text-sm text-gray-600 dark:text-gray-400">
              <input
                type="checkbox"
                :checked="restrictPublicGroups"
                @change="toggleRestrictPublicGroups"
                class="h-4 w-4 cursor-pointer rounded border-gray-300 text-primary-600 focus:ring-primary-500 dark:border-dark-500"
              />
              {{ t('admin.users.restrictPublicGroups') }}
            </label>
          </div>
          <p class="mb-3 text-xs text-gray-500 dark:text-gray-400">{{ t('admin.users.restrictPublicGroupsHint') }}</p>
          <div class="grid gap-3">
            <div
              v-for="config in publicGroupConfigs"
              :key="config.groupId"
              class="relative overflow-hidden rounded-xl border-2 border-green-200 bg-green-50/50 p-4 dark:border-green-800/50 dark:bg-green-900/10"
            >
              <div class="flex items-center gap-4">
                <!-- 未开启限制时公开分组恒可用，此处仅作展示；开启后才是真实开关 -->
                <div class="flex-shrink-0">
                  <input
                    v-if="restrictPublicGroups"
                    type="checkbox"
                    :checked="config.isSelected"
                    @change="togglePublicGroup(config.groupId)"
                    class="h-5 w-5 cursor-pointer rounded-md border-2 border-green-400 text-green-600 focus:ring-green-500 dark:border-green-600"
                  />
                  <div
                    v-else
                    class="flex h-5 w-5 items-center justify-center rounded-md border-2 border-green-400 bg-green-500 dark:border-green-600 dark:bg-green-600"
                  >
                    <svg class="h-full w-full text-white" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="3">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7" />
                    </svg>
                  </div>
                </div>

                <!-- 分组信息 -->
                <div class="min-w-0 flex-1">
                  <div class="flex items-center gap-2">
                    <span class="text-base font-semibold text-gray-900 dark:text-white">{{ config.groupName }}</span>
                  </div>
                  <div class="mt-1.5 flex items-center gap-3 text-sm">
                    <span class="inline-flex items-center gap-1 text-gray-500 dark:text-gray-400">
                      <PlatformIcon :platform="config.platform" size="xs" />
                      <span>{{ config.platform }}</span>
                    </span>
                    <span class="text-gray-300 dark:text-dark-500">•</span>
                    <span class="text-gray-500 dark:text-gray-400">
                      {{ t('admin.users.defaultRate') }}: <span class="font-medium text-gray-700 dark:text-gray-300">{{ config.defaultRate }}x</span>
                    </span>
                  </div>
                </div>

                <!-- 专属倍率输入：实际值 + 相对普通倍率百分比 -->
                <div class="flex flex-shrink-0 items-start gap-2">
                  <label class="text-xs font-medium text-gray-600 dark:text-gray-400">
                    <span class="mb-1 block">{{ t('admin.users.actualRate') }}</span>
                  <input
                    type="number"
                    step="0.001"
                    min="0"
                    :value="getCustomRate(config) ?? ''"
                    @input="updateCustomRate(config.groupId, ($event.target as HTMLInputElement).value)"
                    :placeholder="String(config.defaultRate)"
                    :data-test="`group-effective-rate-${config.groupId}`"
                    :disabled="config.defaultRate <= 0"
                    :title="config.defaultRate > 0 ? t('admin.users.actualRateHint') : t('admin.users.actualRateUnavailable')"
                    class="hide-spinner w-24 rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm font-medium transition-colors focus:border-primary-500 focus:outline-none focus:ring-2 focus:ring-primary-500/20 disabled:cursor-not-allowed disabled:bg-gray-100 disabled:text-gray-400 dark:border-dark-500 dark:bg-dark-700 dark:focus:border-primary-500 dark:disabled:bg-dark-600"
                  />
                  <p v-if="rateDiscount" class="mt-1 text-xs text-gray-500 dark:text-gray-400" :data-test="`group-resolved-rate-${config.groupId}`">
                    {{ t('admin.users.rateDiscount.effective', { rate: getResolvedGroupRate(config).toFixed(4) }) }}
                  </p>
                  </label>
                  <label class="text-xs font-medium text-gray-600 dark:text-gray-400">
                    <span class="mb-1 block">{{ t('admin.users.relativeRatePercent') }}</span>
                    <input
                      type="number"
                      step="0.01"
                      min="0"
                      :value="config.customRatePercent ?? ''"
                      @input="updateCustomRatePercent(config.groupId, ($event.target as HTMLInputElement).value)"
                      :data-test="`group-rate-percent-${config.groupId}`"
                      :placeholder="String(effectiveDefaultGroupRatePercent)"
                      :title="t('admin.users.relativeRatePercentHint')"
                      class="hide-spinner w-24 rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm font-medium transition-colors focus:border-primary-500 focus:outline-none focus:ring-2 focus:ring-primary-500/20 dark:border-dark-500 dark:bg-dark-700"
                    />
                    <span v-if="config.customRatePercent === null" :data-test="`group-rate-inheritance-${config.groupId}`" class="mt-1 block text-xs font-normal text-gray-400">{{ t('admin.users.inheritGroupRatePercent', { percent: effectiveDefaultGroupRatePercent }) }}</span>
                  </label>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- 无分组提示 -->
        <div v-if="groups.length === 0" class="flex flex-col items-center justify-center py-12 text-center">
          <div class="mb-4 flex h-16 w-16 items-center justify-center rounded-full bg-gray-100 dark:bg-dark-700">
            <svg class="h-8 w-8 text-gray-400" fill="none" viewBox="0 0 24 24" stroke="currentColor">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 11H5m14 0a2 2 0 012 2v6a2 2 0 01-2 2H5a2 2 0 01-2-2v-6a2 2 0 012-2m14 0V9a2 2 0 00-2-2M5 11V9a2 2 0 012-2m0 0V5a2 2 0 012-2h6a2 2 0 012 2v2M7 7h10" />
            </svg>
          </div>
          <p class="text-gray-500 dark:text-gray-400">{{ t('common.noGroupsAvailable') }}</p>
        </div>
      </div>
    </div>

    <template #footer>
      <div class="flex justify-end gap-3">
        <button data-test="cancel-group-config" @click="$emit('close')" class="btn btn-secondary px-5">{{ t('common.cancel') }}</button>
        <button data-test="save-group-config" @click="handleSave" :disabled="submitting || !loaded || defaultGroupRateInvalid" class="btn btn-primary px-6">
          <svg v-if="submitting" class="-ml-1 mr-2 h-4 w-4 animate-spin" fill="none" viewBox="0 0 24 24">
            <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
            <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
          </svg>
          {{ submitting ? t('common.saving') : t('common.save') }}
        </button>
      </div>
    </template>
  </BaseDialog>
</template>

<script setup lang="ts">
import { ref, watch, computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { useAppStore } from '@/stores/app'
import { adminAPI } from '@/api/admin'
import type { AdminUser, Group, GroupPlatform, UserRateDiscountSnapshot } from '@/types'
import BaseDialog from '@/components/common/BaseDialog.vue'
import PlatformIcon from '@/components/common/PlatformIcon.vue'
import { exclusiveRateToPercent, parseNonNegativeNumber, percentToExclusiveRate } from '@/utils/rateMultiplier'

interface GroupRateConfig {
  groupId: number
  groupName: string
  platform: GroupPlatform
  isExclusive: boolean
  defaultRate: number
  customRatePercent: number | null
  isSelected: boolean
}

const props = defineProps<{ show: boolean; user: AdminUser | null }>()
const emit = defineEmits(['close', 'success'])
const { t } = useI18n()
const appStore = useAppStore()

const groups = ref<Group[]>([])
const rateDiscount = ref<UserRateDiscountSnapshot | null>(null)
const groupConfigs = ref<GroupRateConfig[]>([])
const originalGroupRatePercents = ref<Record<number, number>>({}) // 记录原始专属比例，用于检测删除
const originalGroupRateOverrideIds = ref<number[]>([])
const originalAllowedGroups = ref<number[]>([])
const defaultGroupRatePercent = ref<number | null>(null)
const defaultGroupRateInput = ref('')
const originalDefaultGroupRatePercent = ref<number | null>(null)
const defaultGroupRateInvalid = ref(false)
const resetGroupRatePercents = ref(false)
const loading = ref(false)
const loaded = ref(false)
const submitting = ref(false)
const restrictPublicGroups = ref(false)

// 分离专属分组和公开分组
const exclusiveGroups = computed(() => groups.value.filter((g) => g.is_exclusive))
const publicGroups = computed(() => groups.value.filter((g) => !g.is_exclusive))

const exclusiveGroupConfigs = computed(() => groupConfigs.value.filter((c) => c.isExclusive))
const publicGroupConfigs = computed(() => groupConfigs.value.filter((c) => !c.isExclusive))
const effectiveDefaultGroupRatePercent = computed(() => defaultGroupRatePercent.value ?? 100)
const getResolvedGroupRate = (config: GroupRateConfig) => {
  const percent = config.customRatePercent
    ?? defaultGroupRatePercent.value
    ?? rateDiscount.value?.rate_percent
    ?? 100
  return config.defaultRate * percent / 100
}
const groupRateOverrideCount = computed(() => {
  const ids = new Set(resetGroupRatePercents.value ? [] : originalGroupRateOverrideIds.value)
  for (const config of groupConfigs.value) {
    if (config.customRatePercent !== null) ids.add(config.groupId)
    else if (originalGroupRatePercents.value[config.groupId] !== undefined) ids.delete(config.groupId)
  }
  return ids.size
})

watch(
  () => [props.show, props.user?.id] as const,
  ([visible, userId]) => {
    if (visible && userId) load()
  }
)

const load = async () => {
  loaded.value = false
  loading.value = true
  rateDiscount.value = null
  resetGroupRatePercents.value = false
  defaultGroupRateInvalid.value = false
  try {
    const userId = props.user?.id
    if (!userId) return
    const [res, snapshot] = await Promise.all([
      adminAPI.groups.list(1, 1000),
      adminAPI.users.getById(userId).then((user) => user.rate_discount ?? null).catch(() => null),
    ])
    if (userId !== props.user?.id) return
    rateDiscount.value = snapshot
    // 只显示标准类型且活跃的分组
    groups.value = res.items.filter((g) => g.subscription_type === 'standard' && g.status === 'active')

    // 初始化配置
    const userAllowedGroups = props.user?.allowed_groups || []
    const userGroupRatePercents = props.user?.group_rate_percents || {}
    const compatibilityGroupRates = props.user?.group_rates || {}
    originalAllowedGroups.value = [...userAllowedGroups]
    defaultGroupRatePercent.value = props.user?.default_group_rate_percent ?? null
    defaultGroupRateInput.value = defaultGroupRatePercent.value === null ? '' : String(defaultGroupRatePercent.value)
    originalDefaultGroupRatePercent.value = defaultGroupRatePercent.value
    originalGroupRateOverrideIds.value = [...new Set([
      ...Object.keys(userGroupRatePercents),
      ...Object.keys(compatibilityGroupRates),
    ].map(Number))]
    restrictPublicGroups.value = props.user?.restrict_public_groups ?? false

    // 百分比是规范状态；仅在旧响应缺少百分比时由兼容有效倍率反算。
    const normalizedPercents: Record<number, number> = {}
    for (const group of groups.value) {
      const explicitPercent = userGroupRatePercents[group.id]
      const compatibilityRate = compatibilityGroupRates[group.id]
      const percent = explicitPercent ?? exclusiveRateToPercent(compatibilityRate, group.rate_multiplier)
      if (percent !== null && percent !== undefined) normalizedPercents[group.id] = percent
    }
    originalGroupRatePercents.value = { ...normalizedPercents }

    groupConfigs.value = groups.value.map((g) => ({
      groupId: g.id,
      groupName: g.name,
      platform: g.platform,
      isExclusive: g.is_exclusive,
      defaultRate: g.rate_multiplier,
      customRatePercent: normalizedPercents[g.id] ?? null,
      // 专属分组：检查是否在 allowed_groups 中
      // 公开分组：未开启限制时恒可用；开启后同样以 allowed_groups 为准
      isSelected:
        g.is_exclusive || restrictPublicGroups.value ? userAllowedGroups.includes(g.id) : true,
    }))
    loaded.value = true
  } catch (error) {
    console.error('Failed to load groups:', error)
  } finally {
    loading.value = false
  }
}

const toggleExclusiveGroup = (groupId: number) => {
  const config = groupConfigs.value.find((c) => c.groupId === groupId)
  if (config && config.isExclusive) {
    config.isSelected = !config.isSelected
  }
}

const togglePublicGroup = (groupId: number) => {
  const config = groupConfigs.value.find((c) => c.groupId === groupId)
  if (config && !config.isExclusive) {
    config.isSelected = !config.isSelected
  }
}

// 关闭限制时把公开分组全部勾回，避免保存出一份"限制已关但只勾了两个"的误导状态。
const toggleRestrictPublicGroups = () => {
  restrictPublicGroups.value = !restrictPublicGroups.value
  if (!restrictPublicGroups.value) {
    for (const config of groupConfigs.value) {
      if (!config.isExclusive) config.isSelected = true
    }
  }
}

const updateCustomRate = (groupId: number, value: string) => {
  const config = groupConfigs.value.find((c) => c.groupId === groupId)
  if (config) {
    if (value === '' || value === null || value === undefined) {
      config.customRatePercent = null
    } else {
      const ratePercent = exclusiveRateToPercent(parseNonNegativeNumber(value), config.defaultRate)
      if (ratePercent !== null) config.customRatePercent = ratePercent
    }
  }
}

const getCustomRate = (config: GroupRateConfig) =>
  percentToExclusiveRate(config.customRatePercent ?? effectiveDefaultGroupRatePercent.value, config.defaultRate)

const updateDefaultGroupRatePercent = (value: string) => {
  defaultGroupRateInput.value = value
  defaultGroupRatePercent.value = parseNonNegativeNumber(value)
  defaultGroupRateInvalid.value = value.trim() !== '' && defaultGroupRatePercent.value === null
}

const resetAllGroupRatePercents = () => {
  if (!loaded.value || submitting.value || groupRateOverrideCount.value === 0) return
  if (!window.confirm(t('admin.users.resetGroupRatePercentsConfirm', { count: groupRateOverrideCount.value }))) return
  resetGroupRatePercents.value = true
  for (const config of groupConfigs.value) config.customRatePercent = null
}

const updateCustomRatePercent = (groupId: number, value: string) => {
  const config = groupConfigs.value.find((c) => c.groupId === groupId)
  if (!config) return
  if (value.trim() === '') {
    config.customRatePercent = null
    return
  }
  config.customRatePercent = parseNonNegativeNumber(value)
}

const handleSave = async () => {
  if (!props.user || !loaded.value || defaultGroupRateInvalid.value || submitting.value) return

  // 只有新增或改成显式 0 时确认；已有 0 配置未发生变化不应重复打扰管理员。
  const defaultChangedToZero = defaultGroupRatePercent.value === 0 && (
    originalDefaultGroupRatePercent.value !== 0 || (resetGroupRatePercents.value && originalGroupRateOverrideIds.value.length > 0)
  )
  const changedToZero = defaultChangedToZero || groupConfigs.value.some(
    (c) => c.customRatePercent === 0 && originalGroupRatePercents.value[c.groupId] !== 0,
  )
  if (changedToZero) {
    const confirmed = window.confirm(t(defaultChangedToZero ? 'admin.users.defaultGroupZeroRateConfirm' : 'admin.users.zeroRateConfirm'))
    if (!confirmed) return
  }
  submitting.value = true

  try {
    // 构建 allowed_groups：专属分组中被勾选的，以及开启限制后被勾选的公开分组。
    // 未开启限制时不写入公开分组，保持该表"额外授予"的原有语义。
    const visibleGroupIds = new Set(groupConfigs.value.map((c) => c.groupId))
    const allowedGroups = [...new Set([
      ...originalAllowedGroups.value.filter((id) => !visibleGroupIds.has(id)),
      ...groupConfigs.value
        .filter((c) => c.isSelected && (c.isExclusive || restrictPublicGroups.value))
        .map((c) => c.groupId),
    ])]

    // 构建 group_rate_percents
    // - 有新专属比例: 设置为该值
    // - 原本有专属比例但现在被清空: 设置为 null（表示删除）
    const groupRatePercents: Record<number, number | null> = {}
    for (const c of groupConfigs.value) {
      const hadOriginalRate = originalGroupRatePercents.value[c.groupId] !== undefined

      if (c.customRatePercent !== null) {
        groupRatePercents[c.groupId] = c.customRatePercent
      } else if (hadOriginalRate && !resetGroupRatePercents.value) {
        groupRatePercents[c.groupId] = null
      }
    }

    await adminAPI.users.update(props.user.id, {
      allowed_groups: allowedGroups,
      restrict_public_groups: restrictPublicGroups.value,
      group_rate_percents: Object.keys(groupRatePercents).length > 0 ? groupRatePercents : undefined,
      ...(defaultGroupRatePercent.value !== originalDefaultGroupRatePercent.value
        ? { default_group_rate_percent: defaultGroupRatePercent.value } : {}),
      ...(resetGroupRatePercents.value ? { reset_group_rate_percents: true } : {}),
    })

    appStore.showSuccess(t('admin.users.groupConfigUpdated'))
    emit('success')
    emit('close')
  } catch (error) {
    console.error('Failed to update user group config:', error)
    appStore.showError(t('admin.users.failedToUpdateAllowedGroups'))
  } finally {
    submitting.value = false
  }
}
</script>

<style scoped>
/* 隐藏数字输入框的箭头按钮 */
.hide-spinner::-webkit-outer-spin-button,
.hide-spinner::-webkit-inner-spin-button {
  -webkit-appearance: none;
  margin: 0;
}
.hide-spinner {
  -moz-appearance: textfield;
}
</style>
