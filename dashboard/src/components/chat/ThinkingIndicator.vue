<template>
  <span class="thinking-indicator" role="status">
    <span class="thinking-orb" aria-hidden="true">
      <span
        v-for="cell in orbCells"
        :key="cell.id"
        class="thinking-orb__dot"
        :style="{ '--delay': `${cell.delay}ms` }"
      />
    </span>
    <span class="thinking-indicator__label">
      <slot>{{ tm(`message.loadingVariants.${loadingVariant}`) }}</slot>
    </span>
  </span>
</template>

<script setup lang="ts">
import { useModuleI18n } from "@/i18n/composables";

const { tm } = useModuleI18n("features/chat");
const loadingVariant = Math.floor(Math.random() * 10);
const orbCells = Array.from({ length: 9 }, (_, i) => {
  const r = Math.floor(i / 3);
  const c = i % 3;
  return { id: i, delay: (r + c) * 110 };
});
</script>

<style scoped>
.thinking-indicator {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  width: fit-content;
  font-size: 1rem;
  line-height: 1.7;
  color: rgba(var(--v-theme-on-surface), 0.5);
}

.thinking-orb {
  display: inline-grid;
  grid-template-columns: repeat(3, 3.5px);
  gap: 2.5px;
  flex-shrink: 0;
  color: var(--obs-indigo, currentColor);
}

.thinking-orb__dot {
  width: 3.5px;
  height: 3.5px;
  border-radius: 50%;
  background: currentColor;
  opacity: 0.25;
  animation: thinking-orb-ripple 1.5s ease-in-out var(--delay, 0ms) infinite;
}

@keyframes thinking-orb-ripple {
  0%,
  100% {
    opacity: 0.22;
    transform: scale(0.82);
  }
  42% {
    opacity: 1;
    transform: scale(1.1);
  }
}

.thinking-indicator__label {
  display: inline-block;
  color: rgba(var(--v-theme-on-surface), 0.68);
}

@media (min-width: 761px) {
  .thinking-indicator {
    font-size: 0.9375rem;
    line-height: 1.75;
  }
}

@media (prefers-reduced-motion: reduce) {
  .thinking-orb__dot {
    animation: none;
    opacity: 0.65;
    transform: none;
  }
}

@media (forced-colors: active) {
  .thinking-indicator__label {
    color: CanvasText;
  }
  .thinking-orb__dot {
    animation: none;
    background: CanvasText;
    opacity: 0.85;
  }
}
</style>
