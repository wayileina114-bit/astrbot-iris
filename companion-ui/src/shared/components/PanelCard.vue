<script setup lang="ts">
defineProps<{
  title?: string;
  subtitle?: string;
  padded?: boolean;
  flush?: boolean;
}>();
</script>

<template>
  <section class="od-panel od-spot" :class="{ 'is-flush': flush }">
    <header v-if="title || $slots.header || $slots.actions" class="od-panel-head">
      <div class="od-panel-title-wrap">
        <slot name="icon" />
        <div class="od-panel-title-text">
          <h2 v-if="title" class="od-panel-title">{{ title }}</h2>
          <p v-if="subtitle" class="od-panel-sub">{{ subtitle }}</p>
        </div>
        <slot name="header" />
      </div>
      <div v-if="$slots.actions" class="od-panel-actions">
        <slot name="actions" />
      </div>
    </header>
    <div class="od-panel-body" :class="{ 'no-pad': flush }">
      <slot />
    </div>
  </section>
</template>

<style scoped>
.od-panel {
  display: flex;
  flex-direction: column;
  min-width: 0;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--bg-surface) 92%, transparent);
  backdrop-filter: saturate(145%) blur(12px);
  box-shadow: var(--shadow-card);
  overflow: visible;
  transition: border-color 180ms var(--ease-out), box-shadow 240ms var(--ease-out), background-color 180ms var(--ease-out);
}
.od-panel:hover {
  border-color: var(--border-strong);
}
.od-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 11px 15px;
  background: var(--panel-head-sheen);
  border-bottom: 1px solid var(--border-subtle);
  border-radius: calc(var(--radius-md) - 1px) calc(var(--radius-md) - 1px) 0 0;
  min-height: 44px;
}
.od-panel-title-wrap {
  display: flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
}
.od-panel-title-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.od-panel-title {
  margin: 0;
  font-size: 13px;
  font-weight: 650;
  letter-spacing: -0.015em;
  color: var(--text-primary);
  line-height: 1.28;
}
.od-panel-sub {
  margin: 1px 0 0;
  font-size: 11px;
  letter-spacing: 0.005em;
  color: var(--text-muted);
  line-height: 1.3;
}
.od-panel-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.od-panel-body {
  position: relative;
  padding: 15px;
  min-width: 0;
  border-radius: 0 0 calc(var(--radius-md) - 1px) calc(var(--radius-md) - 1px);
}
.od-panel-body:first-child {
  border-radius: calc(var(--radius-md) - 1px);
}
.od-panel-body.no-pad {
  padding: 0;
}
</style>
