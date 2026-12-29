<script setup lang="ts">
import { ref, watch } from 'vue';
import { Activity, BookOpen, MessageSquareQuote } from '@lucide/vue';
import type { PluginBridge } from '@shared/bridge';
import type { DeskState, ReadingOrigin } from '@shared/types';
import DiariesView from './DiariesView.vue';
import ThoughtsView from './ThoughtsView.vue';
import LifeView from './LifeView.vue';

const props = defineProps<{
  bridge: PluginBridge | null;
  bridgeReady: boolean;
  refreshNonce: number;
  focusEntry?: Pick<ReadingOrigin, 'id' | 'lifePage'>;
  initialTab?: 'diaries' | 'thoughts' | 'life';
  desk?: DeskState | null;
}>();

const emit = defineEmits<{
  explore: [origin: ReadingOrigin];
  choose: [target: string];
  toast: [tone: 'ok' | 'warn' | 'err', text: string];
}>();

const tab = ref<'diaries' | 'thoughts' | 'life'>(props.initialTab || 'diaries');
watch(() => props.initialTab, (val) => {
  if (val) tab.value = val;
});
</script>

<template>
  <div class="cdx-shell">
    <header class="cdx-bar">
      <div class="cdx-bar-inner">
        <div class="cdx-title-wrap">
          <BookOpen :size="18" aria-hidden="true" />
          <h1 class="cdx-heading serif">手札典籍</h1>
        </div>
        <div v-slide class="cdx-tabs" role="tablist" aria-label="典籍卷册">
          <button type="button" role="tab" :aria-selected="tab === 'diaries'" :class="{ 'is-active': tab === 'diaries' }" @click="emit('choose', 'diaries')">
            <BookOpen :size="13" /><span>日记</span>
          </button>
          <button type="button" role="tab" :aria-selected="tab === 'thoughts'" :class="{ 'is-active': tab === 'thoughts' }" @click="emit('choose', 'thoughts')">
            <MessageSquareQuote :size="13" /><span>独白</span>
          </button>
          <button type="button" role="tab" :aria-selected="tab === 'life'" :class="{ 'is-active': tab === 'life' }" @click="emit('choose', 'life')">
            <Activity :size="13" /><span>自主生活</span>
          </button>
        </div>
      </div>
    </header>

    <div class="cdx-body" :class="{ 'is-split': tab === 'diaries' }">
      <Transition name="cdx-swap">
        <DiariesView
          v-if="tab === 'diaries'"
          key="diaries"
          :focus-entry="focusEntry?.id"
          @explore="emit('explore', $event)"
          :bridge="bridge"
          :bridge-ready="bridgeReady"
          :refresh-nonce="refreshNonce"
          @toast="(t, m) => emit('toast', t, m)"
        />
        <ThoughtsView
          v-else-if="tab === 'thoughts'"
          key="thoughts"
          :bridge="bridge"
          :bridge-ready="bridgeReady"
          :refresh-nonce="refreshNonce"
          @toast="(t, m) => emit('toast', t, m)"
        />
        <LifeView
          v-else
          key="life"
          :initial-page="focusEntry?.lifePage"
          :focus-entry="focusEntry?.id"
          @explore="emit('explore', $event)"
          :bridge="bridge"
          :bridge-ready="bridgeReady"
          :refresh-nonce="refreshNonce"
          :desk="desk"
          @toast="(t, m) => emit('toast', t, m)"
        />
      </Transition>
    </div>
  </div>
</template>

<style scoped>
.cdx-shell {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  overflow: hidden;
}
.cdx-bar {
  padding: 10px 18px;
  border-bottom: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--bg-rail) 64%, transparent);
  flex-shrink: 0;
}
.cdx-bar-inner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  max-width: 1440px;
  width: 100%;
  margin: 0 auto;
}
.cdx-title-wrap {
  display: flex;
  align-items: baseline;
  gap: 10px;
}
.cdx-eyebrow {
  font-size: 11px;
  letter-spacing: 0.12em;
  color: var(--accent-gold);
}
.cdx-heading {
  margin: 0;
  font-size: 18px;
  font-weight: 650;
  color: var(--text-primary);
}
.cdx-tabs {
  display: inline-flex;
  gap: 4px;
  padding: 3px;
  border-radius: 10px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
  box-shadow: var(--shadow-well);
}
.cdx-tabs button {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 12px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12.5px;
  font-weight: 500;
  transition: background-color 160ms var(--ease-out), color 150ms ease, box-shadow 200ms var(--ease-out), transform 150ms var(--spring-snappy);
}
.cdx-tabs button:hover:not(.is-active) {
  color: var(--text-primary);
  background: var(--bg-hover);
}
.cdx-tabs button:focus-visible {
  outline: 2px solid var(--border-focus);
  outline-offset: 1px;
}
.cdx-tabs button:active { transform: scale(0.95); }
.cdx-swap-enter-active {
  transition: opacity 220ms var(--spring-smooth), transform 250ms var(--spring-smooth);
}
.cdx-swap-leave-active {
  display: none !important;
}
.cdx-swap-enter-from {
  opacity: 0;
  transform: translateY(8px);
}
.cdx-tabs button.is-active {
  background: var(--bg-surface);
  color: var(--text-primary);
  font-weight: 600;
  box-shadow: var(--shadow-card);
}
.cdx-tabs button.is-active::after {
  content: "";
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--accent-gold);
  box-shadow: 0 0 6px color-mix(in srgb, var(--accent-gold) 65%, transparent);
  flex-shrink: 0;
  animation: cdx-dot-in 260ms var(--spring-snappy);
}
@keyframes cdx-dot-in {
  from { transform: scale(0.2); opacity: 0; }
  to { transform: none; opacity: 1; }
}
.cdx-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 0 18px 24px;
}
.cdx-body > * {
  padding-top: 14px;
}
.cdx-body.is-split {
  overflow: hidden;
  padding: clamp(10px, 2vh, 24px) clamp(12px, 1.8vw, 36px);
}
.cdx-body.is-split > * { padding-top: 0; }
@media (max-width: 760px) {
  .cdx-body.is-split { padding: 0; }
}
@media (max-height: 700px) {
  .cdx-bar { padding-block: 5px; }
  .cdx-body.is-split { padding-block: 6px; }
}
@media (max-width: 540px) {
  .cdx-bar { padding: 10px 12px; }
  .cdx-eyebrow { display: none; }
  .cdx-body { padding: 0 12px 20px; }
  .cdx-body > * { padding-top: 12px; }
}

@media print {
  .cdx-shell {
    display: block !important;
    height: auto !important;
    overflow: visible !important;
  }
  .cdx-bar {
    display: none !important;
  }
  .cdx-body,
  .cdx-body.is-split {
    display: block !important;
    height: auto !important;
    overflow: visible !important;
    padding: 0 !important;
  }
  .cdx-body > * {
    padding-top: 0 !important;
  }
}
</style>
