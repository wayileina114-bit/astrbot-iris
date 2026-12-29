<script setup lang="ts">
import type { AccentTone } from '@shared/types';

withDefaults(
  defineProps<{
    tone?: AccentTone;
    size?: 'xs' | 'sm' | 'md' | 'lg';
    solid?: boolean;
  }>(),
  { tone: 'cobalt', size: 'md', solid: false },
);
</script>

<template>
  <span class="od-squircle" :class="[`tone-${tone}`, `sz-${size}`, { 'is-solid': solid }]" aria-hidden="true">
    <slot />
  </span>
</template>

<style scoped>
.od-squircle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  border: 1px solid transparent;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.55), 0 1px 2px rgba(20, 22, 28, 0.08);
  transition: transform 180ms var(--spring-snappy), box-shadow 180ms var(--ease-out);
}
:global([data-theme="dark"]) .od-squircle {
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.14), 0 2px 6px rgba(0, 0, 0, 0.32);
}
.sz-xs { width: 22px; height: 22px; border-radius: 6.5px; }
.sz-sm { width: 28px; height: 28px; border-radius: 8.5px; }
.sz-md { width: 34px; height: 34px; border-radius: 10px; }
.sz-lg { width: 42px; height: 42px; border-radius: 12.5px; }

.od-squircle :deep(svg) {
  width: 56%;
  height: 56%;
  stroke-width: 2;
}

.tone-cobalt { background: linear-gradient(155deg, color-mix(in srgb, var(--accent-cobalt) 18%, transparent), color-mix(in srgb, var(--accent-cobalt) 8%, transparent)); color: var(--accent-cobalt); border-color: color-mix(in srgb, var(--accent-cobalt) 26%, transparent); }
.tone-cyan { background: linear-gradient(155deg, color-mix(in srgb, var(--accent-cyan) 18%, transparent), color-mix(in srgb, var(--accent-cyan) 8%, transparent)); color: var(--accent-cyan); border-color: color-mix(in srgb, var(--accent-cyan) 26%, transparent); }
.tone-emerald { background: linear-gradient(155deg, color-mix(in srgb, var(--accent-emerald) 18%, transparent), color-mix(in srgb, var(--accent-emerald) 8%, transparent)); color: var(--accent-emerald); border-color: color-mix(in srgb, var(--accent-emerald) 26%, transparent); }
.tone-amber { background: linear-gradient(155deg, color-mix(in srgb, var(--accent-amber) 18%, transparent), color-mix(in srgb, var(--accent-amber) 8%, transparent)); color: var(--accent-amber); border-color: color-mix(in srgb, var(--accent-amber) 26%, transparent); }
.tone-rose { background: linear-gradient(155deg, color-mix(in srgb, var(--accent-rose) 18%, transparent), color-mix(in srgb, var(--accent-rose) 8%, transparent)); color: var(--accent-rose); border-color: color-mix(in srgb, var(--accent-rose) 26%, transparent); }
.tone-violet { background: linear-gradient(155deg, color-mix(in srgb, var(--accent-violet) 18%, transparent), color-mix(in srgb, var(--accent-violet) 8%, transparent)); color: var(--accent-violet); border-color: color-mix(in srgb, var(--accent-violet) 26%, transparent); }
.tone-indigo { background: linear-gradient(155deg, color-mix(in srgb, var(--accent-indigo) 18%, transparent), color-mix(in srgb, var(--accent-indigo) 8%, transparent)); color: var(--accent-indigo); border-color: color-mix(in srgb, var(--accent-indigo) 26%, transparent); }
.tone-pink { background: linear-gradient(155deg, color-mix(in srgb, var(--accent-pink) 18%, transparent), color-mix(in srgb, var(--accent-pink) 8%, transparent)); color: var(--accent-pink); border-color: color-mix(in srgb, var(--accent-pink) 26%, transparent); }
.tone-slate { background: linear-gradient(155deg, var(--bg-elevated), var(--bg-surface)); color: var(--text-secondary); border-color: var(--border-subtle); }

.is-solid { color: #ffffff; border-color: rgba(255, 255, 255, 0.18); box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.28); }
.is-solid.tone-cobalt { background: linear-gradient(145deg, #2563eb, #1d4ed8); }
.is-solid.tone-cyan { background: linear-gradient(145deg, #0e7490, #155e75); }
.is-solid.tone-emerald { background: linear-gradient(145deg, #047857, #065f46); }
.is-solid.tone-amber { background: linear-gradient(145deg, #b45309, #92400e); }
.is-solid.tone-rose { background: linear-gradient(145deg, #be123c, #9f1239); }
.is-solid.tone-violet { background: linear-gradient(145deg, #6d28d9, #5b21b6); }
.is-solid.tone-indigo { background: linear-gradient(145deg, #4338ca, #3730a3); }
.is-solid.tone-pink { background: linear-gradient(145deg, #be185d, #9d174d); }
.is-solid.tone-slate { background: linear-gradient(145deg, #475569, #334155); }
</style>
