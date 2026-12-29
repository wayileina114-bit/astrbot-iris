<script setup lang="ts">
import { computed, onMounted } from "vue";
import { pluginApi } from "@/api/v1";
import ProviderModelMenu from "@/components/chat/ProviderModelMenu.vue";
import { pluginSidebarState } from "@/composables/usePluginSidebarItems";
import { useModuleI18n } from "@/i18n/composables";
import { useChatHeaderStore } from "@/stores/chatHeader";
import { useShellBusStore } from "@/stores/shellBus";

const { tm } = useModuleI18n("features/chat");
const chatHeader = useChatHeaderStore();
const shellBus = useShellBusStore();

let pluginCheckDone = false;

onMounted(async () => {
  if (pluginCheckDone || pluginSidebarState.plugins.length > 0) return;
  pluginCheckDone = true;
  try {
    const res = await pluginApi.list();
    if (res.data?.status === "ok" && Array.isArray(res.data?.data)) {
      pluginSidebarState.plugins = res.data.data;
    }
  } catch {
    // Silent fallback when plugin list is unavailable
  }
});

const hasCompanionPlugin = computed(
  () =>
    shellBus.presence.active ||
    pluginSidebarState.plugins.some(
      (plugin) =>
        plugin?.activated !== false &&
        typeof plugin?.name === "string" &&
        plugin.name === "astrbot_plugin_cat_companion",
    ),
);

const title = computed(() => {
  const t = chatHeader.title.trim();
  const s = chatHeader.subtitle.trim();
  if (t && s) return `${s} / ${t}`;
  return t || s;
});
</script>

<template>
  <div class="chat-toolbar-row">
    <div class="chat-toolbar-context">
      <ProviderModelMenu variant="header" />
      <span v-if="title" class="chat-toolbar-context-title">{{ title }}</span>
    </div>

    <button
      v-if="hasCompanionPlugin"
      type="button"
      class="chat-companion-toggle"
      :class="{ 'is-active': shellBus.companionDrawerOpen }"
      :aria-pressed="shellBus.companionDrawerOpen"
      :title="tm('companion.toggleTitle')"
      :aria-label="tm('companion.toggleTitle')"
      @click="shellBus.toggleCompanionDrawer()"
    >
      <span class="chat-companion-dot" aria-hidden="true" />
      <span>{{ tm("companion.label") }}</span>
    </button>
  </div>
</template>

<style scoped>
.chat-toolbar-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.chat-toolbar-context {
  display: flex;
  min-width: 0;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
}

.chat-companion-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 24px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.12));
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.04));
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.72));
  font-size: 11.5px;
  font-weight: 500;
  line-height: 1;
  white-space: nowrap;
  flex-shrink: 0;
  cursor: pointer;
  -webkit-app-region: no-drag;
  transition:
    background-color 140ms ease,
    border-color 140ms ease,
    color 140ms ease;
}

.chat-companion-toggle:hover,
.chat-companion-toggle.is-active {
  background: var(--obs-indigo-soft, rgba(99, 102, 241, 0.12));
  border-color: var(--obs-indigo, rgba(99, 102, 241, 0.45));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
}

.chat-companion-dot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: var(--obs-ok, #22c55e);
  flex-shrink: 0;
}

@media (max-width: 560px) {
  .chat-companion-toggle {
    padding: 0 7px;
    font-size: 11px;
  }
}

/* Slim the trigger down so the selector and title stack inside the 40px band. */
.chat-toolbar-context :deep(.provider-select-menu) {
  height: 20px;
  display: flex;
}

.chat-toolbar-context :deep(.provider-trigger--header) {
  height: 20px;
}

.chat-toolbar-context :deep(.provider-trigger--header .provider-trigger-title) {
  font-size: 0.8125rem;
  line-height: 20px;
}

.chat-toolbar-context :deep(.provider-trigger--header .provider-trigger-chevron) {
  font-size: 16px;
}

.chat-toolbar-context-title {
  max-width: 32vw;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.6875rem;
  font-weight: 500;
  line-height: 1.2;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
