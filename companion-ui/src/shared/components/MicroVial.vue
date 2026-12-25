<script setup lang="ts">
import { computed, getCurrentInstance } from 'vue';
import type { AccentTone } from '@shared/types';

const props = withDefaults(
  defineProps<{
    label?: string;
    ariaLabel?: string;
    value: number | null | undefined; // 0..1 or 0..100 when max=100
    max?: number;
    tone?: AccentTone;
    suffix?: string;
    compact?: boolean;
  }>(),
  { max: 1, tone: 'cobalt', suffix: '%', compact: false },
);

const labelId = `od-vial-lbl-${getCurrentInstance()?.uid ?? '0'}`;
const hasValue = computed(() => {
  if (props.value === null || props.value === undefined) return false;
  const max = Number(props.max);
  return Number.isFinite(Number(props.value)) && Number.isFinite(max) && max > 0;
});
const pct = computed(() => {
  if (!hasValue.value) return 0;
  const num = Number(props.value);
  const max = Number(props.max);
  return Math.max(0, Math.min(100, Math.round((num / max) * 100)));
});
</script>

<template>
  <div class="od-vial" :class="[`tone-${tone}`, { 'is-compact': compact, 'is-empty': !hasValue }]">
    <div v-if="label" class="od-vial-head">
      <span :id="labelId" class="od-vial-label">{{ label }}</span>
      <span class="od-vial-val mono">{{ hasValue ? `${pct}${suffix}` : '—' }}</span>
    </div>
    <div
      class="od-vial-track"
      role="progressbar"
      :aria-labelledby="label ? labelId : undefined"
      :aria-label="!label ? (ariaLabel || '进度') : undefined"
      :aria-valuenow="hasValue ? pct : undefined"
      aria-valuemin="0"
      aria-valuemax="100"
    >
      <div class="od-vial-fill" :style="{ width: `${pct}%` }" />
    </div>
    <span v-if="!label" class="od-vial-val mono">{{ hasValue ? `${pct}${suffix}` : '—' }}</span>
  </div>
</template>

<style scoped>
.od-vial {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}
.od-vial.is-compact {
  flex-direction: row;
  align-items: center;
  gap: 8px;
}
.od-vial-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 11.5px;
}
.od-vial-label {
  color: var(--text-secondary);
}
.od-vial-val {
  color: var(--text-primary);
  font-size: 11px;
  font-weight: 600;
}
.od-vial-track {
  position: relative;
  width: 100%;
  height: 7px;
  flex: 0 0 7px;
  border-radius: 999px;
  background: var(--vial-track);
  border: 1px solid var(--vial-rim);
  overflow: hidden;
  min-width: 48px;
}
.od-vial.is-compact .od-vial-track {
  flex: 1 1 auto;
  width: auto;
}
.od-vial-fill {
  overflow: hidden;
  position: relative;
  height: 100%;
  border-radius: inherit;
  transition: width 620ms var(--spring-smooth);
  background: var(--vial-color, var(--accent-cobalt));
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.42);
}
.od-vial-fill::after {
  content: "";
  position: absolute;
  inset: 0;
  background: linear-gradient(90deg, transparent 0%, rgba(255, 255, 255, 0.35) 50%, transparent 100%);
  transform: translateX(-100%);
  animation: od-vial-sheen 3.6s ease-in-out infinite;
}
@keyframes od-vial-sheen {
  0%, 40% { transform: translateX(-120%); }
  100% { transform: translateX(180%); }
}
.od-vial.is-empty .od-vial-fill {
  opacity: 0;
}
.tone-cobalt { --vial-color: linear-gradient(90deg, var(--accent-indigo), color-mix(in srgb, var(--accent-indigo) 68%, #fff)); }
.tone-cyan { --vial-color: linear-gradient(90deg, var(--accent-cyan), color-mix(in srgb, var(--accent-cyan) 68%, #fff)); }
.tone-emerald { --vial-color: linear-gradient(90deg, var(--accent-emerald), color-mix(in srgb, var(--accent-emerald) 68%, #fff)); }
.tone-amber { --vial-color: linear-gradient(90deg, var(--accent-gold), color-mix(in srgb, var(--accent-gold) 70%, #fff)); }
.tone-rose { --vial-color: linear-gradient(90deg, var(--accent-rose), color-mix(in srgb, var(--accent-rose) 68%, #fff)); }
.tone-violet { --vial-color: linear-gradient(90deg, var(--accent-violet), color-mix(in srgb, var(--accent-violet) 68%, #fff)); }
.tone-indigo { --vial-color: linear-gradient(90deg, var(--accent-indigo), color-mix(in srgb, var(--accent-indigo) 68%, #fff)); }
.tone-pink { --vial-color: linear-gradient(90deg, var(--accent-pink), color-mix(in srgb, var(--accent-pink) 68%, #fff)); }
.tone-slate { --vial-color: var(--text-muted); }
</style>
