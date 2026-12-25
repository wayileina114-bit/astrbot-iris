<script setup lang="ts">
import { computed } from "vue";
import { RouterLink, RouterView, useRoute } from "vue-router";
import { Network, Puzzle, Wrench, Zap } from "@lucide/vue";
import { useI18n } from "@/i18n/composables";

const { t } = useI18n();
const route = useRoute();

const tabs = computed(() => [
  {
    value: "installed",
    label: t("core.navigation.extensionTabs.installed"),
    icon: Puzzle,
    routeName: "Extensions",
  },
  {
    value: "skills",
    label: t("core.navigation.extensionTabs.skills"),
    icon: Zap,
    routeName: "ExtensionSkills",
  },
  {
    value: "mcp",
    label: t("core.navigation.extensionTabs.mcp"),
    icon: Network,
    routeName: "ExtensionMcp",
  },
  {
    value: "components",
    label: t("core.navigation.extensionTabs.components"),
    icon: Wrench,
    routeName: "ExtensionComponents",
  },
]);

const activeTab = computed(() =>
  String(route.meta.extensionTab || "installed"),
);
</script>

<template>
  <div class="plugin-workspace">
    <div class="plugin-tabs-scroll">
      <nav
        v-slide
        class="plugin-tabs"
        role="tablist"
        :aria-label="t('core.navigation.extension')"
      >
        <RouterLink
          v-for="tab in tabs"
          :key="tab.value"
          v-slot="{ href, navigate }"
          custom
          :to="{ name: tab.routeName }"
        >
          <a
            :href="href"
            class="plugin-tab"
            :class="{ 'plugin-tab--active': activeTab === tab.value }"
            role="tab"
            :aria-selected="activeTab === tab.value"
            @click="navigate"
          >
            <component :is="tab.icon" :size="15" aria-hidden="true" />
            <span>{{ tab.label }}</span>
          </a>
        </RouterLink>
      </nav>
    </div>

    <RouterView v-slot="{ Component, route: childRoute }">
      <component
        :is="Component"
        :key="String(
          childRoute.meta.extensionTab ||
            childRoute.name,
        )"
      />
    </RouterView>
  </div>
</template>

<style scoped>
.plugin-workspace {
  min-width: 0;
  width: 100%;
}

.plugin-tabs-scroll {
  overflow-x: auto;
  padding: 4px 12px 10px;
  scrollbar-width: none;
}

.plugin-tabs-scroll::-webkit-scrollbar {
  display: none;
}

.plugin-tabs {
  align-items: center;
  display: inline-flex;
  gap: 2px;
  min-width: max-content;
  padding: 3px;
  border-radius: 11px;
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.05));
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
}

.plugin-tab {
  align-items: center;
  border-radius: 8px;
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.62));
  display: inline-flex;
  font-size: 0.8125rem;
  font-weight: 500;
  gap: 6px;
  height: 32px;
  padding: 0 12px;
  text-decoration: none;
  transition:
    color 160ms var(--ease-out, cubic-bezier(0.2, 0, 0, 1)),
    background-color 160ms var(--ease-out, cubic-bezier(0.2, 0, 0, 1)),
    transform 150ms var(--ease-out, cubic-bezier(0.2, 0, 0, 1));
}

.plugin-tab:hover:not(.plugin-tab--active) {
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.045));
  color: var(--obs-ink, rgba(var(--v-theme-on-surface), 0.88));
}

.plugin-tab:active {
  transform: scale(0.96);
}

.plugin-tab--active {
  color: var(--obs-ink, rgba(var(--v-theme-on-surface), 0.94));
  font-weight: 600;
}

.plugin-tabs:not([data-slide="pill"]) .plugin-tab--active {
  background: var(--obs-raised, rgb(var(--v-theme-surface)));
  box-shadow: 0 0 0 1px var(--obs-edge-strong, rgba(var(--v-theme-on-surface), 0.14));
}

@media (max-width: 600px) {
  .plugin-tabs-scroll {
    padding-inline: 4px;
  }

  .plugin-tab {
    padding-inline: 11px;
  }
}
</style>
