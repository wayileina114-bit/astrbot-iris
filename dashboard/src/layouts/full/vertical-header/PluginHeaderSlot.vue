<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  ExternalLink,
  Info,
  Plus,
  RefreshCw,
  Search,
  Settings,
  SlidersHorizontal,
  Sparkles,
  SunMoon,
  Terminal,
} from "@lucide/vue";
import { useI18n } from "@/i18n/composables";
import { useShellBusStore } from "@/stores/shellBus";

const { t } = useI18n();

const props = withDefaults(
  defineProps<{
    mode?: "slot" | "cmd";
  }>(),
  {
    mode: "slot",
  },
);

const shellBus = useShellBusStore();

const LUCIDE_ICON_MAP = {
  refresh: RefreshCw,
  settings: Settings,
  theme: SunMoon,
  sunmoon: SunMoon,
  external: ExternalLink,
  plus: Plus,
  search: Search,
  info: Info,
  terminal: Terminal,
  sparkles: Sparkles,
  sliders: SlidersHorizontal,
} as const;

type LucideIconKey = keyof typeof LUCIDE_ICON_MAP;

const header = computed(() => shellBus.pluginHeader);
const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘K' : 'Ctrl+K';
const tabsEl = ref<HTMLElement>();
watch(() => header.value.activeTab, () => {
  tabsEl.value?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
}, { flush: 'post' });
function moveTab(e: KeyboardEvent) {
  const buttons = Array.from(tabsEl.value?.querySelectorAll('button') || []);
  const i = buttons.indexOf(e.target as HTMLButtonElement);
  if (i < 0 || !['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(e.key)) return;
  e.preventDefault();
  const next = e.key === 'Home' ? 0 : e.key === 'End' ? buttons.length - 1 :
    (buttons.length + i + (e.key === 'ArrowRight' ? 1 : -1)) % buttons.length;
  buttons[next].focus();
  buttons[next].click();
}
const hasTabs = computed(() => header.value.tabs.length > 0);
const hasActions = computed(() => header.value.actions.length > 0);
const showEmbeddedStatusDot = computed(
  () => header.value.active && shellBus.presence.active,
);
const embeddedStatusToneClass = computed(() => {
  const tone = shellBus.presence.tone;
  if (tone === "warn") return "is-warn";
  if (tone === "idle") return "is-idle";
  return "is-ok";
});
const embeddedStatusLabel = computed(
  () => shellBus.presence.text || t("core.header.pluginSlot.connected"),
);

const getLucideIcon = (icon?: string) => {
  if (!icon) return null;
  const key = icon.trim().toLowerCase() as LucideIconKey;
  return LUCIDE_ICON_MAP[key] || null;
};

const isMdiIcon = (icon?: string) =>
  typeof icon === "string" && /^mdi-[a-z0-9-]+$/i.test(icon.trim());

const runHeaderCommand = (kind: "tab" | "action", id: string) => {
  if (shellBus.commandPaletteOpen) {
    shellBus.toggleCommandPalette(false);
  }
  shellBus.dispatchHeaderCommand(kind, id);
};
</script>

<template>
  <button
    v-if="props.mode === 'cmd'"
    type="button"
    class="shell-cmd-pill"
    :title="t('core.header.pluginSlot.openCommandPalette', { shortcut })"
    :aria-label="t('core.header.pluginSlot.openCommandPalette', { shortcut })"
    @click="shellBus.toggleCommandPalette(true)"
  >
    <Search :size="13" class="shell-cmd-pill__icon" aria-hidden="true" />
    <span class="shell-cmd-pill__label">{{ t("core.header.pluginSlot.searchPlaceholder") }}</span>
    <kbd class="shell-cmd-pill__kbd">{{ shortcut }}</kbd>
  </button>

  <div
    v-else-if="header.active"
    class="plugin-header-slot"
    :aria-label="header.title || t('core.header.pluginSlot.pluginNavigation')"
  >
    <span
      v-if="showEmbeddedStatusDot"
      class="plugin-header-slot__status"
      :class="embeddedStatusToneClass"
      :title="embeddedStatusLabel"
      role="status"
      :aria-label="embeddedStatusLabel"
    />

    <span v-if="header.title && !hasTabs" class="plugin-header-slot__title">
      {{ header.title }}
    </span>

    <div
      v-if="hasTabs"
      ref="tabsEl"
      @keydown="moveTab"
      v-slide
      class="plugin-header-slot__tabs"
      role="tablist"
      :aria-label="header.title || t('core.header.pluginSlot.pluginViewSwitch')"
    >
      <button
        v-for="tab in header.tabs"
        :key="tab.id"
        type="button"
        role="tab"
        class="plugin-header-tab"
        :class="{ 'plugin-header-tab--active': tab.id === header.activeTab }"
        :aria-selected="tab.id === header.activeTab"
        :tabindex="tab.id === header.activeTab || (!header.activeTab && tab === header.tabs[0]) ? 0 : -1"
        @click="runHeaderCommand('tab', tab.id)"
      >
        <span class="plugin-header-tab__label">{{ tab.label }}</span>
        <span
          v-if="tab.badge !== undefined && tab.badge !== ''"
          class="plugin-header-tab__badge"
        >
          {{ tab.badge }}
        </span>
      </button>
    </div>

    <div v-if="hasActions" class="plugin-header-slot__actions">
      <button
        v-for="action in header.actions"
        :key="action.id"
        type="button"
        class="plugin-header-action"
        :title="action.label"
        :aria-label="action.label"
        @click="runHeaderCommand('action', action.id)"
      >
        <component
          :is="getLucideIcon(action.icon)"
          v-if="getLucideIcon(action.icon)"
          :size="14"
          aria-hidden="true"
        />
        <v-icon
          v-else-if="isMdiIcon(action.icon)"
          size="15"
          aria-hidden="true"
        >
          {{ action.icon }}
        </v-icon>
        <span v-else class="plugin-header-action__text">{{ action.label }}</span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.plugin-header-slot {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 100%;
  min-width: 0;
  max-width: 100%;
  padding-inline: 2px;
  -webkit-app-region: no-drag;
}

.plugin-header-slot__status {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  flex: 0 0 auto;
  background: var(--obs-muted, #8D94A8);
  transition: background-color 180ms ease, box-shadow 180ms ease;
}

.plugin-header-slot__status.is-ok {
  background: var(--obs-ok, #0F8241);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--obs-ok, #0F8241) 20%, transparent);
}

.plugin-header-slot__status.is-warn {
  background: var(--obs-warn, #9A5B14);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--obs-warn, #9A5B14) 22%, transparent);
}

.plugin-header-slot__status.is-idle {
  background: var(--obs-muted, #8D94A8);
  opacity: 0.72;
}

.plugin-header-slot__title {
  flex: 0 1 auto;
  max-width: 140px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.01em;
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.7));
  padding-inline-end: 6px;
  border-inline-end: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
}

.plugin-header-slot__tabs {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  height: 36px;
  min-width: 0;
  max-width: 100%;
  overflow-x: auto;
  overflow-y: hidden;
  padding: 2px;
  border-radius: 7px;
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.05));
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.08));
  scrollbar-width: none;
}

.plugin-header-slot__tabs::-webkit-scrollbar {
  display: none;
}

.plugin-header-tab {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 30px;
  padding: 0 9px;
  border: 1px solid transparent;
  border-radius: 5px;
  background: transparent;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.62));
  font-family: var(--obs-sans, inherit);
  font-size: 12px;
  font-weight: 500;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background-color 140ms var(--obs-ease, ease),
    color 140ms var(--obs-ease, ease),
    border-color 140ms var(--obs-ease, ease),
    box-shadow 140ms var(--obs-ease, ease);
}

.plugin-header-tab:hover:not(.plugin-header-tab--active) {
  color: var(--obs-ink, rgba(var(--v-theme-on-surface), 0.92));
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.06));
}

.plugin-header-tab:active {
  transform: scale(0.96);
}

.plugin-header-tab--active {
  color: var(--obs-ink, rgba(var(--v-theme-on-surface), 0.96));
  font-weight: 600;
}

.plugin-header-slot__tabs:not([data-slide="pill"]) .plugin-header-tab--active {
  background: var(--obs-raised, rgb(var(--v-theme-surface)));
  border-color: var(--obs-edge-strong, rgba(var(--v-theme-on-surface), 0.14));
  box-shadow: var(--obs-contact, 0 1px 2px rgba(0, 0, 0, 0.08));
}

.plugin-header-tab:focus-visible,
.plugin-header-action:focus-visible,
.shell-cmd-pill:focus-visible {
  outline: 2px solid var(--obs-indigo, #6366f1);
  outline-offset: 1px;
}

.plugin-header-tab__badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 15px;
  height: 15px;
  padding: 0 4px;
  border-radius: 999px;
  background: var(--obs-indigo-soft, rgba(99, 102, 241, 0.14));
  color: var(--obs-indigo, #6366f1);
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  line-height: 1;
}

.plugin-header-slot__actions {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex: 0 0 auto;
  padding-inline-start: 6px;
  border-inline-start: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
}

.plugin-header-action {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-width: 32px;
  height: 32px;
  padding: 0 6px;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.62));
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background-color 140ms var(--obs-ease, ease),
    color 140ms var(--obs-ease, ease),
    border-color 140ms var(--obs-ease, ease);
}

.plugin-header-action:hover {
  color: var(--obs-ink, rgba(var(--v-theme-on-surface), 0.94));
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.06));
  border-color: var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
}

.plugin-header-action__text {
  line-height: 1;
}

.shell-cmd-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 6px 0 8px;
  margin-inline-end: 8px;
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
  border-radius: 7px;
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.04));
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.62));
  font-family: var(--obs-sans, inherit);
  font-size: 12px;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  flex: 0 0 auto;
  -webkit-app-region: no-drag;
  transition:
    background-color 140ms var(--obs-ease, ease),
    border-color 140ms var(--obs-ease, ease),
    color 140ms var(--obs-ease, ease);
}

.shell-cmd-pill:hover {
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.08));
  border-color: var(--obs-edge-strong, rgba(var(--v-theme-on-surface), 0.18));
  color: var(--obs-ink, rgba(var(--v-theme-on-surface), 0.92));
}

.shell-cmd-pill__icon {
  flex: 0 0 auto;
  opacity: 0.78;
}

.shell-cmd-pill__label {
  padding-inline-end: 4px;
}

.shell-cmd-pill__kbd {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 17px;
  padding: 0 5px;
  border-radius: 4px;
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.12));
  background: var(--obs-surface, rgba(var(--v-theme-surface), 0.8));
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.72));
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10px;
  font-weight: 500;
  line-height: 1;
  font-variant-numeric: tabular-nums;
}

@media (max-width: 960px) {
  .plugin-header-slot__title {
    display: none;
  }
}

@media (max-width: 720px) {
  .shell-cmd-pill__label {
    display: none;
  }
  .shell-cmd-pill {
    padding: 0 6px;
    gap: 4px;
  }
}

@media (max-width: 520px) {
  .plugin-header-tab { padding-inline: 7px; }
  .shell-cmd-pill__kbd {
    display: none;
  }
}
@media (pointer: coarse) {
  .plugin-header-slot__tabs { height: 40px; }
  .plugin-header-tab, .plugin-header-action, .shell-cmd-pill { min-height: 34px; min-width: 34px; }
}
</style>
