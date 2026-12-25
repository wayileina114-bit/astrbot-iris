<script setup lang="ts">
defineProps<{ label: string }>();
</script>

<template>
  <kbd class="od-keycap mono">{{ label }}</kbd>
</template>

<style scoped>
.od-keycap {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 19px;
  height: 19px;
  padding: 0 5px;
  border-radius: 5px;
  font-size: 11px;
  font-weight: 600;
  line-height: 1;
  color: var(--keycap-text);
  background: var(--keycap-bg);
  border: 1px solid var(--keycap-border);
  box-shadow: 0 1px 0 rgba(0, 0, 0, 0.18);
  flex-shrink: 0;
}
</style>
