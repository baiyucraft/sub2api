<template>
  <div class="mt-5 grid gap-2" :class="tertiaryLabel ? 'grid-cols-3' : 'grid-cols-2'">
    <div
      class="rounded-xl p-3 bg-gray-50/80 dark:bg-dark-900/40 border border-gray-100 dark:border-dark-700/50"
      :title="primaryTitle"
    >
      <div
        class="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wider text-gray-400"
      >
        <Icon :name="primaryIcon" size="xs" />
        <span>{{ primaryLabel }}</span>
      </div>
      <div class="mt-1.5 text-lg font-bold font-mono tabular-nums text-gray-900 dark:text-gray-100">
        {{ primaryValue }}<span v-if="primaryValue !== '-'" class="text-xs font-normal text-gray-400 ml-0.5">{{ primaryUnit }}</span>
      </div>
    </div>
    <div
      class="rounded-xl p-3 bg-gray-50/80 dark:bg-dark-900/40 border border-gray-100 dark:border-dark-700/50"
    >
      <div
        class="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wider text-gray-400"
      >
        <Icon :name="secondaryIcon" size="xs" />
        <span>{{ secondaryLabel }}</span>
      </div>
      <div class="mt-1.5 font-bold font-mono tabular-nums text-gray-900 dark:text-gray-100" :class="secondaryCompact ? 'text-xs leading-tight [overflow-wrap:anywhere]' : 'text-lg'">
        {{ secondaryValue }}<span v-if="secondaryValue !== '-'" class="text-xs font-normal text-gray-400 ml-0.5">{{ secondaryUnit }}</span>
      </div>
    </div>
    <div
      v-if="tertiaryLabel"
      class="rounded-xl p-3 bg-gray-50/80 dark:bg-dark-900/40 border border-gray-100 dark:border-dark-700/50"
    >
      <div class="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wider text-gray-400">
        <Icon :name="tertiaryIcon || 'globe'" size="xs" />
        <span>{{ tertiaryLabel }}</span>
      </div>
      <div class="mt-1.5 text-lg font-bold font-mono tabular-nums text-gray-900 dark:text-gray-100">
        {{ tertiaryValue }}<span v-if="tertiaryValue !== '-'" class="text-xs font-normal text-gray-400 ml-0.5">{{ tertiaryUnit }}</span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import Icon from '@/components/icons/Icon.vue'

defineProps<{
  primaryLabel: string
  primaryTitle?: string
  primaryValue: string
  primaryUnit: string
  primaryIcon: 'bolt' | 'globe' | 'clock' | 'link'
  secondaryLabel: string
  secondaryValue: string
  secondaryUnit: string
  secondaryIcon: 'bolt' | 'globe' | 'clock' | 'link' | 'database'
  secondaryCompact?: boolean
  tertiaryLabel?: string
  tertiaryValue?: string
  tertiaryUnit?: string
  tertiaryIcon?: 'bolt' | 'globe' | 'clock' | 'link'
}>()
</script>
