<script setup lang="ts">
defineProps<{
  title: string;
  description?: string;
}>();
</script>

<template>
  <div class="od-empty">
    <div v-if="$slots.icon" class="od-empty-icon">
      <slot name="icon" />
    </div>
    <strong class="od-empty-title">{{ title }}</strong>
    <p v-if="description" class="od-empty-desc">{{ description }}</p>
    <div v-if="$slots.action" class="od-empty-action">
      <slot name="action" />
    </div>
  </div>
</template>

<style scoped>
.od-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  padding: 28px 18px;
  gap: 7px;
  color: var(--text-muted);
}
.od-empty-icon {
  margin-bottom: 4px;
  opacity: 0.7;
}
.od-empty-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}
.od-empty-desc {
  margin: 0;
  max-width: 340px;
  font-size: 12px;
  line-height: 1.5;
}
.od-empty-action {
  margin-top: 8px;
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  justify-content: center;
}
</style>
