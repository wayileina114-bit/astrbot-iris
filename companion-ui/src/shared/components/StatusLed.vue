<script setup lang="ts">
withDefaults(
  defineProps<{
    state?: 'ok' | 'warn' | 'err' | 'idle' | 'live';
    size?: number;
    ariaLabel?: string;
  }>(),
  { state: 'idle', size: 7 },
);
</script>

<template>
  <span
    class="od-led"
    :class="`is-${state}`"
    :style="{ width: `${size}px`, height: `${size}px` }"
    :role="ariaLabel ? 'img' : undefined"
    :aria-label="ariaLabel"
    :aria-hidden="ariaLabel ? undefined : 'true'"
  />
</template>

<style scoped>
.od-led {
  position: relative;
  display: inline-block;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--status-idle);
}
.is-ok,
.is-live {
  background: var(--status-ok);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--status-ok) 18%, transparent), 0 0 7px color-mix(in srgb, var(--status-ok) 36%, transparent);
}
.is-live::after {
  content: "";
  position: absolute;
  inset: 0;
  border-radius: 50%;
  background: var(--status-ok);
  opacity: 0;
  pointer-events: none;
  animation: od-led-pulse 2.4s cubic-bezier(0.2, 0, 0, 1) infinite;
}
@keyframes od-led-pulse {
  0% { transform: scale(1); opacity: 0.48; }
  75%, 100% { transform: scale(2.25); opacity: 0; }
}
/* Color-blind redundant shapes: square warn, diamond err, hollow ring idle */
.is-warn {
  border-radius: 2px;
  background: var(--status-warn);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--status-warn) 22%, transparent);
}
.is-err {
  border-radius: 1.5px;
  transform: rotate(45deg) scale(0.86);
  background: var(--status-err);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--status-err) 22%, transparent);
}
.is-idle {
  background: transparent;
  border: 1.5px solid var(--status-idle);
}
</style>
