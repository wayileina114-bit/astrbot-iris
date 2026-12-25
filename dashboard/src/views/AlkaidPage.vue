<template>
  <div class="alkaid-page">
    <header class="alkaid-header">
      <div class="alkaid-header__copy">
        <h1 class="alkaid-title">{{ tm('page.title') }}</h1>
        <p class="alkaid-subtitle">{{ tm('page.subtitle') }}</p>
      </div>

      <nav v-slide class="alkaid-tabs" role="tablist" :aria-label="tm('page.title')">
        <button
          v-for="tab in tabs"
          :key="tab.id"
          type="button"
          role="tab"
          class="alkaid-tab"
          :class="{ 'alkaid-tab--active': isActive(tab.id) }"
          :aria-selected="isActive(tab.id)"
          @click="navigateTo(tab.id)"
        >
          <component :is="tab.icon" :size="15" aria-hidden="true" />
          <span>{{ tm(tab.labelKey) }}</span>
        </button>
      </nav>
    </header>

    <div id="sub-view" class="alkaid-body">
      <router-view />
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { BookOpen, BrainCircuit, Wrench } from '@lucide/vue';
import { useModuleI18n } from '@/i18n/composables';

const { tm } = useModuleI18n('features/alkaid/index');
const route = useRoute();
const router = useRouter();

const tabs = [
  { id: 'knowledge-base', labelKey: 'page.navigation.knowledgeBase', icon: BookOpen },
  { id: 'long-term-memory', labelKey: 'page.navigation.longTermMemory', icon: BrainCircuit },
  { id: 'other', labelKey: 'page.navigation.other', icon: Wrench },
] as const;

function navigateTo(tab: string) {
  void router.push(`/alkaid/${tab}`).catch((error) => {
    console.warn('Navigation error:', error);
  });
}

function isActive(tab: string): boolean {
  return route.path.includes(`/alkaid/${tab}`);
}

onMounted(() => {
  if (route.path === '/alkaid') {
    navigateTo('knowledge-base');
  }
});
</script>

<style scoped>
.alkaid-page {
  display: flex;
  flex-direction: column;
  gap: 18px;
  height: 100%;
  width: 100%;
  max-width: 1360px;
  margin: 0 auto;
  padding: 12px 16px 20px;
}

.alkaid-header {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 14px 20px;
  padding-bottom: 14px;
  border-bottom: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
}

.alkaid-header__copy {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.alkaid-title {
  margin: 0;
  font-size: 1.55rem;
  font-weight: 720;
  letter-spacing: -0.02em;
  line-height: 1.24;
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
}

.alkaid-subtitle {
  margin: 0;
  font-size: 0.84rem;
  line-height: 1.45;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.62));
}

.alkaid-tabs {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 2px;
  padding: 3px;
  border-radius: 11px;
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.05));
}

.alkaid-tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 12px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.68));
  font-size: 0.82rem;
  font-weight: 560;
  cursor: pointer;
  white-space: nowrap;
  transition: color 150ms ease, background-color 150ms ease, transform 140ms ease;
}

.alkaid-tab:hover:not(.alkaid-tab--active) {
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.05));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
}

.alkaid-tab:active {
  transform: scale(0.96);
}

.alkaid-tab--active {
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
  font-weight: 640;
}

.alkaid-tabs:not([data-slide="pill"]) .alkaid-tab--active {
  background: var(--obs-raised, rgb(var(--v-theme-surface)));
  box-shadow: 0 0 0 1px var(--obs-edge-strong, rgba(var(--v-theme-on-surface), 0.16));
}

.alkaid-body {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
  width: 100%;
}
</style>
