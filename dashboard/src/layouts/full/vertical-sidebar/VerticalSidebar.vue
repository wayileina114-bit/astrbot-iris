<script setup>
import { ref, shallowRef, computed, watch, nextTick, onMounted, onBeforeUnmount } from 'vue';
import { useRoute } from 'vue-router';
import { useCustomizerStore } from '../../../stores/customizer';
import { useMobileDrawerStore } from '@/stores/mobileDrawer';
import { useI18n } from '@/i18n/composables';
import sidebarItems, {
  CHAT_GROUP_KEY,
  STUDY_GROUP_KEY,
  SETTINGS_GROUP_KEY,
  EXTENSION_GROUP_KEY,
} from './sidebarItem';
import NavItem from './NavItem.vue';
import { usePluginSidebarItems } from '@/composables/usePluginSidebarItems';
import { useDisplay } from 'vuetify';
import { ChevronDown, Ellipsis, PanelLeft, Puzzle, Settings } from '@lucide/vue';
import ChatUILogo from '@/components/chat/ChatUILogo.vue';
import { useCommonStore } from '@/stores/common';

const { t, locale } = useI18n();
const route = useRoute();

const DOMAIN_FALLBACK_EN = {
  [CHAT_GROUP_KEY]: 'Chat',
  [STUDY_GROUP_KEY]: 'Study',
  [SETTINGS_GROUP_KEY]: 'Settings',
  [EXTENSION_GROUP_KEY]: 'Extensions & Data',
};

function sectionHeaderLabel(header) {
  if (!header?.header) return '';
  if (header.isRawHeader) return header.header;
  const translated = t(header.header);
  if (translated && !translated.startsWith('[MISSING:') && translated !== header.header) {
    return translated;
  }
  if (header.headerFallback) {
    if (String(locale.value || '').startsWith('zh')) {
      return header.headerFallback;
    }
    return DOMAIN_FALLBACK_EN[header.header] || header.headerFallback;
  }
  return header.header;
}

const customizer = useCustomizerStore();
const mobileDrawer = useMobileDrawerStore();
const commonStore = useCommonStore();
const { pluginItems, pluginGroups } = usePluginSidebarItems();

function isStudyPluginItem(item) {
  const id = item?.pluginInfo?.id || (typeof item?.value === 'string' ? item.value.replace(/^plugin:/, '') : '');
  return id === 'astrbot_plugin_cat_companion';
}

function buildSidebarMenu() {
  // Place companion study plugin pages inside "书房" (Study) and all other plugin
  // pages inside "扩展与数据" (Extensions & Data) to keep the 4-group IA cohesive.
  const pluginEntries = groupByPlugin.value
    ? pluginGroups.value
    : (pluginItems.value?.children ?? []);
  const studyPlugins = pluginEntries.filter(isStudyPluginItem);
  const otherPlugins = pluginEntries.filter((item) => !isStudyPluginItem(item));

  const settingsIdx = sidebarItems.findIndex((item) => item.header === SETTINGS_GROUP_KEY);
  const result = settingsIdx >= 0 && studyPlugins.length
    ? [
        ...sidebarItems.slice(0, settingsIdx),
        ...studyPlugins,
        ...sidebarItems.slice(settingsIdx),
      ]
    : [...sidebarItems, ...studyPlugins];

  return otherPlugins.length ? [...result, ...otherPlugins] : result;
}

function safeReadLocalStorage(key, fallback = null) {
  try {
    return typeof localStorage !== 'undefined' ? localStorage.getItem(key) : fallback;
  } catch {
    return fallback;
  }
}

function safeWriteLocalStorage(key, value) {
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(key, value);
    }
  } catch {
    // Ignore storage restrictions.
  }
}

function safeReadLocalJsonArray(key) {
  try {
    const parsed = JSON.parse(safeReadLocalStorage(key, '[]') || '[]');
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

// Group plugin views by plugin under the extensions group; off by default.
const groupByPlugin = ref(safeReadLocalStorage('sidebar_group_by_plugin') === '1');
watch(groupByPlugin, (val) => {
  safeWriteLocalStorage('sidebar_group_by_plugin', val ? '1' : '0');
  sidebarMenu.value = buildSidebarMenu();
  openedItems.value = sanitizeOpenedItems(openedItems.value, sidebarMenu.value);
});

function toggleGroupByPlugin() {
  groupByPlugin.value = !groupByPlugin.value;
}

function collectGroupValues(items, values = new Set()) {
  items.forEach((item) => {
    if (item?.children && item.title) {
      values.add(item.value || item.title);
      collectGroupValues(item.children, values);
    }
  });
  return values;
}

function sanitizeOpenedItems(items, menuItems) {
  if (!Array.isArray(items)) {
    return [];
  }

  const groupValues = collectGroupValues(menuItems);
  return items.filter((item) => typeof item === 'string' && groupValues.has(item));
}

function getInitialOpenedItems(menuItems) {
  try {
    const stored = JSON.parse(localStorage.getItem('sidebar_openedItems') || '[]');
    return sanitizeOpenedItems(stored, menuItems);
  } catch {
    return [];
  }
}

const sidebarMenu = shallowRef(buildSidebarMenu());

// Collapsed group headers, persisted across sessions.
const collapsedGroups = ref(safeReadLocalJsonArray('sidebar_collapsed_groups'));
watch(collapsedGroups, (val) => {
  safeWriteLocalStorage('sidebar_collapsed_groups', JSON.stringify(val));
}, { deep: true });

function toggleGroup(header) {
  const idx = collapsedGroups.value.indexOf(header);
  if (idx >= 0) {
    collapsedGroups.value.splice(idx, 1);
  } else {
    collapsedGroups.value.push(header);
  }
}

// Pinned items (by `to`), lifted to the top of the sidebar; persisted locally.
const pinnedItems = ref(safeReadLocalJsonArray('sidebar_pinned_items'));
watch(pinnedItems, (val) => {
  safeWriteLocalStorage('sidebar_pinned_items', JSON.stringify(val));
}, { deep: true });

function togglePin(item) {
  const idx = pinnedItems.value.indexOf(item.to);
  if (idx >= 0) {
    pinnedItems.value.splice(idx, 1);
  } else {
    pinnedItems.value.push(item.to);
  }
}

// `to` values of items under the extensions group header (incl. plugin pages).
const extensionTos = computed(() => {
  const tos = new Set();
  let inExtension = false;
  for (const item of sidebarMenu.value) {
    if (item.header) {
      inExtension = item.header === EXTENSION_GROUP_KEY;
    } else if (inExtension && item.to) {
      tos.add(item.to);
    } else if (inExtension && item.children) {
      for (const child of item.children) {
        if (child.to) tos.add(child.to);
      }
    }
  }
  return tos;
});

// 侧边栏分组展开状态持久化
const openedItems = ref(getInitialOpenedItems(sidebarMenu.value));
watch(openedItems, (val) => {
  safeWriteLocalStorage('sidebar_openedItems', JSON.stringify(sanitizeOpenedItems(val, sidebarMenu.value)));
}, { deep: true });

// 当插件项变化时（如插件启用/停用），刷新菜单
watch(pluginItems, () => {
  sidebarMenu.value = buildSidebarMenu();
  openedItems.value = sanitizeOpenedItems(openedItems.value, sidebarMenu.value);
});

const { smAndDown: isMobile } = useDisplay();

const isRailSidebar = computed(
  () => !isMobile.value && customizer.mini_sidebar,
);

// Items visible in the sidebar: pinned extension items are lifted to the top
// of the extensions group; entries under a collapsed header are hidden
// (rail mode always shows everything).
const sections = computed(() => {
  const pinnedSet = new Set(pinnedItems.value);
  const extTos = extensionTos.value;
  const isOpen = (header) => isRailSidebar.value || !collapsedGroups.value.includes(header);
  const pinned = [];
  const result = [];

  for (const item of sidebarMenu.value) {
    if (item.header) {

      result.push(item);
      continue;
    }
    if (item.children) {
      // Plugin group in group-by-plugin mode: lift pinned views out of it.
      const keptChildren = item.children.filter((child) => {
        if (pinnedSet.has(child.to) && extTos.has(child.to)) {
          pinned.push(child);
          return false;
        }
        return true;
      });
      if (keptChildren.length) {
        result.push({ ...item, children: keptChildren });
      }
      continue;
    }
    if (pinnedSet.has(item.to) && extTos.has(item.to)) {
      pinned.push(item);
      continue;
    }
    result.push(item);
  }
  if (pinned.length) {
    const idx = result.findIndex((i) => i.header === EXTENSION_GROUP_KEY);
    if (idx >= 0) {
      result.splice(idx + 1, 0, ...pinned);
    } else {
      result.push(...pinned);
    }
  }
  const groups = [];
  for (const item of result) {
    if (item.header || !groups.length) {
      groups.push({ header: item.header ? item : null, closed: Boolean(item.header && !isOpen(item.header)), items: [] });
    }
    if (!item.header) groups[groups.length - 1].items.push(item);
  }
  return groups;
});
const botVersion = computed(() => commonStore.astrbotVersion ? `v${commonStore.astrbotVersion}` : '');

// Collapsed 56px rail structure: 3 + 4 core Lucide icons, More (...) popover
// for secondary routes, and dedicated lower Plugin Dock above Settings.
const RAIL_PRIMARY_GROUP_1 = ['/chat', '/persona', '/knowledge-base'];
const RAIL_PRIMARY_GROUP_2 = ['/extension', '/providers', '/config', '/data'];
const RAIL_MORE_ORDER = ['/welcome', '/platforms', '/session-management', '/cron', '/subagent'];

const sidebarItemsByRoute = new Map(
  sidebarItems.filter((item) => item.to).map((item) => [item.to, item]),
);
const railGroup1Items = RAIL_PRIMARY_GROUP_1
  .map((to) => sidebarItemsByRoute.get(to))
  .filter(Boolean);
const railGroup2Items = RAIL_PRIMARY_GROUP_2
  .map((to) => sidebarItemsByRoute.get(to))
  .filter(Boolean);
const railPrimarySet = new Set([...RAIL_PRIMARY_GROUP_1, ...RAIL_PRIMARY_GROUP_2]);
const railMoreItems = [
  ...RAIL_MORE_ORDER.map((to) => sidebarItemsByRoute.get(to)).filter(Boolean),
  ...sidebarItems.filter(
    (item) => item.to && !railPrimarySet.has(item.to) && !RAIL_MORE_ORDER.includes(item.to),
  ),
];

const railPluginItems = computed(() => pluginItems.value?.children ?? []);

const failedPluginLogos = ref(new Set());
function hasRailPluginLogo(item) {
  return (
    typeof item?.logo === 'string' &&
    item.logo.trim().length > 0 &&
    !failedPluginLogos.value.has(item.logo)
  );
}
function markPluginLogoFailed(logo) {
  if (!logo || failedPluginLogos.value.has(logo)) return;
  const next = new Set(failedPluginLogos.value);
  next.add(logo);
  failedPluginLogos.value = next;
}

function navItemTitle(item) {
  if (!item?.title) return '';
  return item.isRawTitle ? item.title : t(item.title);
}

function isRouteActive(to, pluginInfo = null) {
  if (typeof to === 'string' && to) {
    if (to.includes('#')) {
      const [path, hash] = to.split('#');
      if (route.path === path && route.hash === `#${hash}`) return true;
    } else {
      const targetPath = to.replace(/\/$/, '') || '/';
      if (targetPath === '/welcome' && route.path === '/') {
        return true;
      }
      if (
        targetPath === '/'
          ? route.path === '/'
          : route.path === targetPath || route.path.startsWith(`${targetPath}/`)
      ) {
        return true;
      }
    }
  }
  if (pluginInfo?.id) {
    const paramPlugin = Array.isArray(route.params?.pluginName)
      ? route.params.pluginName[0]
      : route.params?.pluginName;
    if (typeof paramPlugin === 'string' && paramPlugin === pluginInfo.id) {
      return true;
    }
    const encodedId = encodeURIComponent(pluginInfo.id);
    if (
      route.path.startsWith(`/plugin-view/${encodedId}/`) ||
      route.path.startsWith(`/plugin-page/${encodedId}/`)
    ) {
      return true;
    }
  }
  return false;
}

const isMoreRouteActive = computed(() =>
  railMoreItems.some((item) => isRouteActive(item.to)),
);
const isSettingsActive = computed(() => isRouteActive('/settings'));

// Click-triggered "More" popover with keyboard navigation & focus restoration
const moreMenuOpen = ref(false);
const moreSlotRef = ref(null);
const moreMenuRef = ref(null);
let moreFocusRaf = 0;
let pendingRestoreMoreFocus = false;
let pendingFocusLastMoreItem = false;

function focusMoreTrigger() {
  const btn = moreSlotRef.value?.querySelector('.rail-more-btn');
  btn?.focus({ preventScroll: true });
}

function focusMoreMenuItem(preferLast = false) {
  if (!moreMenuOpen.value) return;
  const menuEl = moreMenuRef.value;
  if (!menuEl) return;
  const items = Array.from(menuEl.querySelectorAll('[role="menuitem"]'));
  if (!items.length) return;
  if (preferLast) {
    items[items.length - 1]?.focus({ preventScroll: true });
    return;
  }
  const active = items.find((el) => el.getAttribute('aria-current') === 'page');
  (active || items[0])?.focus({ preventScroll: true });
}

function onGlobalMoreEscape(event) {
  if (event.key === 'Escape' && moreMenuOpen.value) {
    event.preventDefault();
    event.stopPropagation();
    closeMoreMenu(true);
  }
}

function closeMoreMenu(restoreFocus = false) {
  if (moreFocusRaf) {
    cancelAnimationFrame(moreFocusRaf);
    moreFocusRaf = 0;
  }
  pendingRestoreMoreFocus = restoreFocus;
  moreMenuOpen.value = false;
  if (restoreFocus) {
    nextTick(() => {
      focusMoreTrigger();
      requestAnimationFrame(() => {
        if (!moreMenuOpen.value) {
          focusMoreTrigger();
        }
      });
    });
  }
}

function onMoreMenuAfterLeave() {
  if (pendingRestoreMoreFocus) {
    pendingRestoreMoreFocus = false;
    focusMoreTrigger();
  }
}

watch([isRailSidebar, () => route.fullPath], () => {
  moreMenuOpen.value = false;
});

watch(moreMenuOpen, (open) => {
  if (moreFocusRaf) {
    cancelAnimationFrame(moreFocusRaf);
    moreFocusRaf = 0;
  }
  if (open) {
    window.addEventListener('keydown', onGlobalMoreEscape, true);
    nextTick(() => {
      const focusLast = pendingFocusLastMoreItem;
      pendingFocusLastMoreItem = false;
      focusMoreMenuItem(focusLast);
      moreFocusRaf = requestAnimationFrame(() => {
        moreFocusRaf = requestAnimationFrame(() => {
          moreFocusRaf = 0;
          focusMoreMenuItem(focusLast);
        });
      });
    });
  } else {
    pendingFocusLastMoreItem = false;
    window.removeEventListener('keydown', onGlobalMoreEscape, true);
  }
});

function onMoreTriggerKeydown(event) {
  if (event.key === 'ArrowDown' || event.key === 'ArrowRight') {
    event.preventDefault();
    pendingFocusLastMoreItem = false;
    if (moreMenuOpen.value && moreMenuRef.value) {
      focusMoreMenuItem(false);
    } else {
      moreMenuOpen.value = true;
    }
  } else if (event.key === 'ArrowUp') {
    event.preventDefault();
    if (moreMenuOpen.value && moreMenuRef.value) {
      focusMoreMenuItem(true);
    } else {
      pendingFocusLastMoreItem = true;
      moreMenuOpen.value = true;
    }
  } else if (event.key === 'Escape' && moreMenuOpen.value) {
    event.preventDefault();
    closeMoreMenu(true);
  }
}

function onMoreMenuKeydown(event) {
  const menuEl = moreMenuRef.value;
  if (!menuEl) return;
  if (event.key === 'Escape' || event.key === 'ArrowLeft') {
    event.preventDefault();
    event.stopPropagation();
    closeMoreMenu(true);
    return;
  }
  if (event.key === 'Tab') {
    moreMenuOpen.value = false;
    return;
  }
  const items = Array.from(menuEl.querySelectorAll('[role="menuitem"]'));
  if (!items.length) return;
  const idx = items.indexOf(document.activeElement);
  if (event.key === ' ' || event.key === 'Spacebar') {
    if (idx >= 0) {
      event.preventDefault();
      items[idx]?.click();
    }
    return;
  }
  if (event.key === 'ArrowDown') {
    event.preventDefault();
    items[(idx + 1 + items.length) % items.length]?.focus();
  } else if (event.key === 'ArrowUp') {
    event.preventDefault();
    items[(idx - 1 + items.length) % items.length]?.focus();
  } else if (event.key === 'Home') {
    event.preventDefault();
    items[0]?.focus();
  } else if (event.key === 'End') {
    event.preventDefault();
    items[items.length - 1]?.focus();
  }
}

// Independent scroll fade masks for short viewports / large plugin docks
const railUpperRef = ref(null);
const railDockRef = ref(null);
const railUpperFade = ref({ top: false, bottom: false });
const railDockFade = ref({ top: false, bottom: false });

function syncScrollFade(el, stateRef) {
  if (!stateRef || !('value' in stateRef)) return;
  if (!el) {
    if (stateRef.value.top || stateRef.value.bottom) {
      stateRef.value = { top: false, bottom: false };
    }
    return;
  }
  const top = el.scrollTop > 2;
  const bottom = el.scrollTop + el.clientHeight < el.scrollHeight - 2;
  if (stateRef.value.top !== top || stateRef.value.bottom !== bottom) {
    stateRef.value = { top, bottom };
  }
}

function onRailUpperScroll() {
  syncScrollFade(railUpperRef.value, railUpperFade);
}

function onRailDockScroll() {
  syncScrollFade(railDockRef.value, railDockFade);
}

function syncAllRailFades() {
  onRailUpperScroll();
  onRailDockScroll();
}

let railResizeObserver = null;

function observeRailScrollZones() {
  railResizeObserver?.disconnect();
  if (typeof ResizeObserver === 'undefined') return;
  railResizeObserver = new ResizeObserver(syncAllRailFades);
  if (railUpperRef.value) railResizeObserver.observe(railUpperRef.value);
  if (railDockRef.value) railResizeObserver.observe(railDockRef.value);
}

watch(
  [isRailSidebar, () => railPluginItems.value.length],
  () => {
    nextTick(() => {
      observeRailScrollZones();
      syncAllRailFades();
    });
  },
  { flush: 'post' },
);

onMounted(() => {
  window.addEventListener('resize', syncAllRailFades, { passive: true });
  nextTick(() => {
    observeRailScrollZones();
    syncAllRailFades();
  });
});

onBeforeUnmount(() => {
  if (moreFocusRaf) {
    cancelAnimationFrame(moreFocusRaf);
    moreFocusRaf = 0;
  }
  window.removeEventListener('keydown', onGlobalMoreEscape, true);
  window.removeEventListener('resize', syncAllRailFades);
  railResizeObserver?.disconnect();
  railResizeObserver = null;
});

function toggleSidebar() {
  if (isMobile.value) {
    mobileDrawer.SET(false);
    return;
  }
  customizer.SET_MINI_SIDEBAR(!customizer.mini_sidebar);
}

</script>

<template>
  <v-navigation-drawer
    :model-value="isMobile ? mobileDrawer.open : true"
    @update:model-value="isMobile && mobileDrawer.SET($event)"
    :permanent="!isMobile"
    :temporary="isMobile"
    :mobile-breakpoint="0"
    elevation="0"
    rail-width="56"
    width="245"
    location="left"
    floating
    app
    class="leftSidebar"
    :rail="isRailSidebar"
  >
    <div class="sidebar-container">
      <div class="dashboard-sidebar-brand" :class="{ collapsed: isRailSidebar }" data-tauri-drag-region>
        <div v-if="!isRailSidebar" class="dashboard-sidebar-brand-title Outfit">
          <ChatUILogo class="dashboard-sidebar-brand-logo" />
          <span class="dashboard-sidebar-brand-copy">
            <span class="dashboard-sidebar-brand-name">AstrBot</span>
          </span>
        </div>
        <v-tooltip
          v-if="isRailSidebar"
          location="right"
          :text="t('core.navigation.expandSidebar')"
          :open-delay="190"
          content-class="sidebar-rail-tooltip"
        >
          <template #activator="{ props: tooltipProps }">
            <button
              v-bind="tooltipProps"
              class="dashboard-sidebar-brand-toggle dashboard-sidebar-rail-btn"
              type="button"
              :aria-label="t('core.navigation.expandSidebar')"
              @click.stop="toggleSidebar"
            >
              <span class="dashboard-sidebar-rail-icon-stack">
                <ChatUILogo class="dashboard-sidebar-brand-logo dashboard-sidebar-brand-logo--collapsed" />
                <PanelLeft :size="20" class="dashboard-sidebar-panel-toggle-icon" />
              </span>
            </button>
          </template>
        </v-tooltip>
        <v-btn
          v-else
          class="dashboard-sidebar-brand-toggle"
          icon
          rounded="sm"
          variant="text"
          :ripple="false"
          :aria-label="t('core.navigation.collapseSidebar')"
          @click.stop="toggleSidebar"
        >
          <PanelLeft :size="20" class="dashboard-sidebar-panel-toggle-icon" />
        </v-btn>
      </div>

      <!-- Collapsed 56px Rail Mode: 3 + 4 Core Icons, More (...) Popover, Dedicated Plugin Dock -->
      <div v-if="isRailSidebar" class="sidebar-rail-body">
        <nav
          ref="railUpperRef"
          class="rail-upper-zone rail-scroll-zone hidden-scrollbar"
          :class="{ 'fade-top': railUpperFade.top, 'fade-bottom': railUpperFade.bottom }"
          aria-label="Primary navigation"
          @scroll="onRailUpperScroll"
        >
          <div class="rail-group-block">
            <div
              v-for="item in railGroup1Items"
              :key="item.to"
              class="rail-nav-slot"
              :class="{ 'is-active': isRouteActive(item.to) }"
            >
              <v-tooltip
                location="right"
                :text="navItemTitle(item)"
                :open-delay="190"
                content-class="sidebar-rail-tooltip"
              >
                <template #activator="{ props: tooltipProps }">
                  <router-link
                    v-bind="tooltipProps"
                    :to="item.to"
                    class="rail-nav-btn"
                    :class="{ 'is-active': isRouteActive(item.to) }"
                    :aria-label="navItemTitle(item)"
                    :aria-current="isRouteActive(item.to) ? 'page' : undefined"
                  >
                    <component :is="item.icon" :size="18" class="rail-lucide-icon" />
                  </router-link>
                </template>
              </v-tooltip>
            </div>
          </div>

          <div class="rail-divider" role="separator" aria-hidden="true" />

          <div class="rail-group-block">
            <div
              v-for="item in railGroup2Items"
              :key="item.to"
              class="rail-nav-slot"
              :class="{ 'is-active': isRouteActive(item.to) }"
            >
              <v-tooltip
                location="right"
                :text="navItemTitle(item)"
                :open-delay="190"
                content-class="sidebar-rail-tooltip"
              >
                <template #activator="{ props: tooltipProps }">
                  <router-link
                    v-bind="tooltipProps"
                    :to="item.to"
                    class="rail-nav-btn"
                    :class="{ 'is-active': isRouteActive(item.to) }"
                    :aria-label="navItemTitle(item)"
                    :aria-current="isRouteActive(item.to) ? 'page' : undefined"
                  >
                    <component :is="item.icon" :size="18" class="rail-lucide-icon" />
                  </router-link>
                </template>
              </v-tooltip>
            </div>

            <div ref="moreSlotRef" class="rail-nav-slot" :class="{ 'is-active': isMoreRouteActive }">
              <v-menu
                v-model="moreMenuOpen"
                location="end"
                :offset="10"
                :close-on-content-click="false"
                transition="fade-transition"
                content-class="sidebar-more-popover"
                @after-leave="onMoreMenuAfterLeave"
              >
                <template #activator="{ props: menuProps }">
                  <button
                    v-bind="menuProps"
                    type="button"
                    class="rail-nav-btn rail-more-btn"
                    :class="{ 'is-active': isMoreRouteActive, 'is-open': moreMenuOpen }"
                    :aria-label="t('core.navigation.groups.more')"
                    aria-haspopup="menu"
                    :aria-expanded="moreMenuOpen ? 'true' : 'false'"
                    @keydown="onMoreTriggerKeydown"
                  >
                    <Ellipsis :size="18" class="rail-lucide-icon" />
                    <v-tooltip
                      activator="parent"
                      location="right"
                      :text="t('core.navigation.groups.more')"
                      :open-delay="190"
                      :open-on-focus="false"
                      :disabled="moreMenuOpen"
                      content-class="sidebar-rail-tooltip"
                    />
                  </button>
                </template>

                <div
                  ref="moreMenuRef"
                  class="sidebar-more-menu"
                  role="menu"
                  :aria-label="t('core.navigation.groups.more')"
                  @keydown="onMoreMenuKeydown"
                >
                  <div class="sidebar-more-menu__header">
                    {{ t('core.navigation.groups.more') }}
                  </div>
                  <router-link
                    v-for="item in railMoreItems"
                    :key="item.to"
                    :to="item.to"
                    role="menuitem"
                    tabindex="-1"
                    class="sidebar-more-item"
                    :class="{ 'is-active': isRouteActive(item.to) }"
                    :aria-current="isRouteActive(item.to) ? 'page' : undefined"
                    @click="closeMoreMenu(false)"
                  >
                    <component :is="item.icon" :size="16" class="sidebar-more-item__icon" aria-hidden="true" />
                    <span class="sidebar-more-item__label">{{ navItemTitle(item) }}</span>
                  </router-link>
                </div>
              </v-menu>
            </div>
          </div>
        </nav>

        <div v-if="railPluginItems.length > 0" class="rail-plugin-dock-wrap">
          <div class="rail-divider" role="separator" aria-hidden="true" />
          <nav
            ref="railDockRef"
            class="rail-plugin-dock rail-scroll-zone hidden-scrollbar"
            :class="{ 'fade-top': railDockFade.top, 'fade-bottom': railDockFade.bottom }"
            :aria-label="t('core.navigation.pluginView')"
            @scroll="onRailDockScroll"
          >
            <div
              v-for="item in railPluginItems"
              :key="item.to || item.title"
              class="rail-nav-slot"
              :class="{ 'is-active': isRouteActive(item.to, item.pluginInfo) }"
            >
              <v-tooltip
                location="right"
                :text="navItemTitle(item)"
                :open-delay="190"
                content-class="sidebar-rail-tooltip"
              >
                <template #activator="{ props: tooltipProps }">
                  <router-link
                    v-bind="tooltipProps"
                    :to="item.to"
                    class="rail-nav-btn rail-plugin-btn"
                    :class="{ 'is-active': isRouteActive(item.to, item.pluginInfo) }"
                    :aria-label="navItemTitle(item)"
                    :aria-current="isRouteActive(item.to, item.pluginInfo) ? 'page' : undefined"
                  >
                    <span
                      class="rail-plugin-squircle"
                      :class="{ 'rail-plugin-squircle--fallback': !hasRailPluginLogo(item) }"
                    >
                      <img
                        v-if="hasRailPluginLogo(item)"
                        :src="item.logo"
                        :alt="navItemTitle(item)"
                        class="rail-plugin-squircle__img"
                        @error="markPluginLogoFailed(item.logo)"
                      />
                      <Puzzle v-else :size="15" class="rail-plugin-squircle__icon" />
                    </span>
                  </router-link>
                </template>
              </v-tooltip>
            </div>
          </nav>
        </div>
      </div>

      <!-- Expanded 245px Sidebar & Mobile Drawer -->
      <v-list v-else :class="['dashboard-sidebar-list', 'listitem', 'flex-grow-1']" v-model:opened="openedItems" :open-strategy="'multiple'">
        <template
          v-for="(section, i) in sections"
          :key="section.header?.header || i"
        >
          <div
            v-if="section.header"
            class="sidebar-group-header"
            :aria-expanded="section.header.collapsible ? !collapsedGroups.includes(section.header.header) : undefined"
            :class="{ 'sidebar-group-header--toggle': section.header.collapsible }"
            @click="section.header.collapsible && toggleGroup(section.header.header)"
          >
            <span>{{ sectionHeaderLabel(section.header) }}</span>
            <span class="sidebar-group-header-actions">
              <v-tooltip
                v-if="section.header.groupToggle"
                location="right"
                :text="groupByPlugin ? t('core.navigation.ungroupByPlugin') : t('core.navigation.groupByPlugin')"
                :open-delay="190"
                content-class="plugin-page-hover-card"
              >
                <template v-slot:activator="{ props: tooltipProps }">
                  <button
                    v-bind="tooltipProps"
                    type="button"
                    class="sidebar-group-header-icon"
                    :class="{ 'sidebar-group-header-icon--active': groupByPlugin }"
                    :aria-label="groupByPlugin ? t('core.navigation.ungroupByPlugin') : t('core.navigation.groupByPlugin')"
                    @click.stop="toggleGroupByPlugin"
                  >
                    <v-icon :icon="groupByPlugin ? 'mdi-view-grid' : 'mdi-view-grid-outline'" size="14" />
                  </button>
                </template>
              </v-tooltip>
              <ChevronDown
                v-if="section.header.collapsible"
                :size="14"
                class="sidebar-group-header-chevron"
                :class="{ 'is-collapsed': collapsedGroups.includes(section.header.header) }"
              />
            </span>
          </div>
          <div class="nav-fold" :class="{ closed: section.closed }" :inert="section.closed ? '' : undefined">
            <div>
          <NavItem
            v-for="item in section.items"
            :key="item.to || item.value || item.title"
            :item="item"
            class="leftPadding sidebar-item-anim"
            :rail="false"
            :pinnable="extensionTos.has(item.to) || Boolean(item.children?.some((c) => extensionTos.has(c.to)))"
            :pinned-tos="pinnedItems"
            @toggle-pin="togglePin"
          />
            </div>
          </div>
        </template>
      </v-list>

      <div class="sidebar-footer" :class="{ 'sidebar-footer--rail': isRailSidebar }">
        <template v-if="isRailSidebar">
          <div class="rail-divider rail-divider--footer" role="separator" aria-hidden="true" />
          <div class="rail-nav-slot" :class="{ 'is-active': isSettingsActive }">
            <v-tooltip
              location="right"
              :text="t('core.navigation.settings')"
              :open-delay="190"
              content-class="sidebar-rail-tooltip"
            >
              <template #activator="{ props: tooltipProps }">
                <router-link
                  v-bind="tooltipProps"
                  to="/settings"
                  class="rail-nav-btn sidebar-footer-rail-btn"
                  :class="{ 'is-active': isSettingsActive }"
                  :aria-label="t('core.navigation.settings')"
                  :aria-current="isSettingsActive ? 'page' : undefined"
                >
                  <Settings :size="18" class="rail-lucide-icon" />
                </router-link>
              </template>
            </v-tooltip>
          </div>
        </template>
        <template v-else>
          <div class="sidebar-footer-divider" role="separator" aria-hidden="true" />
          <v-btn
            class="sidebar-footer-btn"
            :class="{ 'v-btn--active': isSettingsActive }"
            variant="text"
            to="/settings"
            :aria-label="t('core.navigation.settings')"
          >
            <Settings :size="18" class="sidebar-footer-lucide-icon" />
            <span>{{ t('core.navigation.settings') }}</span>
          </v-btn>
          <div v-if="botVersion" class="sidebar-footer-version">{{ botVersion }}</div>
        </template>
      </div>
    </div>
  </v-navigation-drawer>
  
</template>

<style scoped>
/* Match the shell's dynamic viewport sizing while clearing the global pulse bar
   so the drawer's bottom (last nav entries and Settings footer) is never clipped. */
.leftSidebar {
  top: 0 !important;
  height: calc(100dvh - var(--astrbot-pulse-height, 0px)) !important;
  border-right: 0 !important;
  background: rgb(var(--v-theme-surface)) !important;
  user-select: none;
}

.leftSidebar :deep(.v-navigation-drawer__content) {
  display: flex;
  height: 100%;
  flex-direction: column;
}

.sidebar-group-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 10px 8px;
  color: rgba(var(--v-theme-on-surface), 0.45);
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.08em;
  line-height: 16px;
  text-transform: uppercase;
  user-select: none;
}

.sidebar-group-header:first-child {
  padding-top: 4px;
}

.sidebar-group-header--toggle {
  cursor: pointer;
}

.sidebar-group-header--toggle:hover {
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.sidebar-group-header-chevron {
  flex: 0 0 auto;
  transition: transform 240ms cubic-bezier(0.34, 1.38, 0.64, 1);
}

.sidebar-group-header-chevron.is-collapsed {
  transform: rotate(-90deg);
}

.sidebar-group-header-actions {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.sidebar-group-header-icon {
  display: grid;
  place-items: center;
  width: 20px;
  height: 20px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: inherit;
  cursor: pointer;
  opacity: 0;
  transition:
    opacity 160ms ease,
    color 160ms ease,
    background-color 160ms ease,
    transform 180ms cubic-bezier(0.34, 1.38, 0.64, 1);
}

.sidebar-group-header-icon:hover {
  background: rgba(var(--v-theme-on-surface), 0.08);
  transform: scale(1.08);
}

.sidebar-group-header-icon:active {
  transform: scale(0.86);
}

.sidebar-group-header:hover .sidebar-group-header-icon,
.sidebar-group-header-icon:focus-visible {
  opacity: 1;
}

.sidebar-group-header-icon--active {
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.12);
  opacity: 1;
  animation: sidebar-grid-pop 240ms cubic-bezier(0.34, 1.38, 0.64, 1);
}

@keyframes sidebar-grid-pop {
  0% { transform: scale(0.82) rotate(-12deg); }
  100% { transform: scale(1) rotate(0deg); }
}

.sidebar-item-anim {
  animation: sidebar-item-in 200ms cubic-bezier(0.16, 1, 0.3, 1) backwards;
}
@keyframes sidebar-item-in {
  from { opacity: 0; transform: translateY(-4px); }
  to { opacity: 1; transform: none; }
}

.sidebar-container {
  display: flex;
  height: 100%;
  flex-direction: column;
}

/* The header draws across the whole width, above the full-height sidebar. */
:global(.leftSidebar .sidebar-container) {
  /* Seat the brand's top edge at the content area's top edge, fully below the toolbar. */
  padding-top: calc(var(--astrbot-toolbar-height, 40px) - 10px);
  box-sizing: border-box;
}

/* Off macOS the sidebar owns the top-left corner, so the brand sits in the toolbar
   band itself instead of clearing it. */
:global(html:not([data-astrbot-desktop-platform='macos']) .leftSidebar .sidebar-container) {
  padding-top: 4px;
}

:global(html:not([data-astrbot-desktop-platform='macos']) .leftSidebar .dashboard-sidebar-brand) {
  min-height: var(--astrbot-toolbar-height, 40px);
}

/* On macOS the sidebar stays transparent; the shared tint is painted behind it. */
:global(html[data-astrbot-desktop-platform='macos'] .leftSidebar) {
  background: transparent !important;
}

/* A temporary (mobile) drawer floats above the page, so the vibrancy
   transparency would let content bleed through; keep it opaque instead. */
:global(html[data-astrbot-desktop-platform='macos'] .leftSidebar.v-navigation-drawer--temporary) {
  background: rgb(var(--v-theme-surface)) !important;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.16) !important;
  z-index: 1007 !important;
}

/* Off macOS the sidebar is opaque and owns the top-left corner: it must paint
   above the header's left zone so the brand stays visible in the toolbar band. */
:global(html:not([data-astrbot-desktop-platform='macos']) .leftSidebar) {
  z-index: 1007 !important;
}

.dashboard-sidebar-brand {
  display: flex;
  min-height: 50px;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 0 16px 2px 24px;
}

/* Force the brand onto its own compositing layer: on the macOS vibrancy window
   the inline SVG logo can fail to paint after a webview reload. */
.dashboard-sidebar-brand .dashboard-sidebar-brand-logo {
  transform: translateZ(0);
}

.dashboard-sidebar-brand.collapsed {
  width: 56px;
  justify-content: center;
  padding: 0 0 2px;
}

.dashboard-sidebar-brand-title {
  display: flex;
  min-width: 0;
  align-items: center;
  gap: 8px;
  color: rgb(var(--v-theme-on-surface));
  line-height: 1.05;
}

.dashboard-sidebar-brand-logo {
  display: block;
  width: 22px;
  height: 22px;
  flex: 0 0 22px;
}

.dashboard-sidebar-brand-copy {
  display: inline-flex;
  min-width: 0;
  align-items: baseline;
  gap: 6px;
}

.dashboard-sidebar-brand-name {
  font-size: 18px;
  font-weight: 800;
}

.dashboard-sidebar-brand-toggle {
  width: 36px;
  height: 36px;
  min-width: 36px;
  background: transparent !important;
  box-shadow: none !important;
  color: rgba(var(--v-theme-on-surface), 0.56);
}

.dashboard-sidebar-brand-toggle :deep(.v-btn__overlay) {
  opacity: 0 !important;
}

.dashboard-sidebar-brand-toggle:hover {
  background: transparent !important;
  color: rgba(var(--v-theme-on-surface), 0.9);
}

.dashboard-sidebar-rail-btn {
  display: grid;
  width: 36px;
  height: 36px;
  place-items: center;
  padding: 0;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
}

.dashboard-sidebar-rail-icon-stack {
  display: grid;
  width: 24px;
  height: 24px;
  place-items: center;
}

.dashboard-sidebar-rail-icon-stack > * {
  grid-area: 1 / 1;
}

.dashboard-sidebar-brand-logo--collapsed,
.dashboard-sidebar-panel-toggle-icon {
  transition:
    opacity 0.14s ease,
    visibility 0.14s ease;
}

.dashboard-sidebar-brand-logo--collapsed {
  width: 20px;
  height: 20px;
  opacity: 1;
  visibility: visible;
}

.dashboard-sidebar-rail-icon-stack .dashboard-sidebar-panel-toggle-icon {
  opacity: 0;
  visibility: hidden;
}

.dashboard-sidebar-brand-toggle:hover .dashboard-sidebar-brand-logo--collapsed,
.dashboard-sidebar-brand-toggle:focus-visible .dashboard-sidebar-brand-logo--collapsed {
  opacity: 0;
  visibility: hidden;
}

.dashboard-sidebar-brand-toggle:hover .dashboard-sidebar-panel-toggle-icon,
.dashboard-sidebar-brand-toggle:focus-visible .dashboard-sidebar-panel-toggle-icon {
  opacity: 1;
  visibility: visible;
}

.dashboard-sidebar-list {
  flex: 1 1 auto;
  overflow-y: auto;
  padding: 2px 16px 12px !important;
}

.leftSidebar :deep(.dashboard-nav-item) {
  position: relative;
  min-height: 36px !important;
  margin-bottom: 2px !important;
  padding-inline-start: calc(12px + var(--indent-padding, 0px) / 2) !important;
  border-radius: 9px !important;
  color: rgba(var(--v-theme-on-surface), 0.76) !important;
}

.leftSidebar :deep(.dashboard-nav-item:hover) {
  background: rgba(var(--v-theme-on-surface), 0.05) !important;
  color: rgb(var(--v-theme-on-surface)) !important;
}

.leftSidebar :deep(.dashboard-nav-item.v-list-item--active) {
  background: rgba(var(--v-theme-primary), 0.08) !important;
  color: rgb(var(--v-theme-primary)) !important;
}

/* Expandable group headers stay un-highlighted even while the group is open. */
.leftSidebar :deep(.dashboard-nav-item.v-list-group__header),
.leftSidebar :deep(.dashboard-nav-item.v-list-group__header.v-list-item--active) {
  background: transparent !important;
}

.leftSidebar :deep(.dashboard-nav-item .v-list-item__prepend) {
  min-width: 0;
  margin-inline-end: 12px;
}

.leftSidebar :deep(.dashboard-nav-item .v-list-item__spacer) {
  width: 0;
}

/* ==========================================================================
   Collapsed 56px Rail Mode Layout & Tactile Keycap Mechanics
   ========================================================================== */
.sidebar-rail-body {
  display: flex;
  flex: 1 1 auto;
  min-height: 0;
  width: 100%;
  flex-direction: column;
  padding-top: 4px;
}

.rail-scroll-zone {
  width: 100%;
  overflow-x: hidden;
  overflow-y: auto;
  scrollbar-width: none;
}

.rail-scroll-zone::-webkit-scrollbar {
  display: none;
}

.rail-scroll-zone.fade-top:not(.fade-bottom) {
  -webkit-mask-image: linear-gradient(to bottom, transparent 0, #000 14px, #000 100%);
  mask-image: linear-gradient(to bottom, transparent 0, #000 14px, #000 100%);
}

.rail-scroll-zone.fade-bottom:not(.fade-top) {
  -webkit-mask-image: linear-gradient(to bottom, #000 0, #000 calc(100% - 14px), transparent 100%);
  mask-image: linear-gradient(to bottom, #000 0, #000 calc(100% - 14px), transparent 100%);
}

.rail-scroll-zone.fade-top.fade-bottom {
  -webkit-mask-image: linear-gradient(to bottom, transparent 0, #000 14px, #000 calc(100% - 14px), transparent 100%);
  mask-image: linear-gradient(to bottom, transparent 0, #000 14px, #000 calc(100% - 14px), transparent 100%);
}

.rail-upper-zone {
  display: flex;
  flex: 0 1 auto;
  min-height: 0;
  flex-direction: column;
  align-items: center;
  padding: 2px 0;
}

.rail-group-block {
  display: flex;
  width: 100%;
  flex-direction: column;
  align-items: center;
  gap: 4px;
}

.rail-divider {
  width: 18px;
  height: 1px;
  margin: 8px auto;
  flex: 0 0 auto;
  border-radius: 999px;
  background: var(--obs-edge-strong, rgba(var(--v-theme-on-surface), 0.16));
}

.rail-divider--footer {
  margin: 6px auto 8px;
}

.rail-plugin-dock-wrap {
  display: flex;
  flex: 0 1 auto;
  min-height: 0;
  max-height: max(68px, calc(100% - 332px));
  width: 100%;
  margin-top: auto;
  flex-direction: column;
  align-items: center;
}

.rail-plugin-dock {
  display: flex;
  flex: 1 1 auto;
  min-height: 0;
  width: 100%;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  padding: 2px 0;
}

.rail-nav-slot {
  position: relative;
  display: flex;
  width: 100%;
  flex: 0 0 auto;
  justify-content: center;
  align-items: center;
}

.rail-nav-slot::before {
  content: '';
  position: absolute;
  left: 2px;
  top: 50%;
  width: 3px;
  height: 18px;
  border-radius: 999px;
  background: var(--obs-indigo, rgb(var(--v-theme-primary)));
  opacity: 0;
  transform: translateY(-50%) scaleY(0.45);
  transition: opacity 180ms ease, transform 220ms cubic-bezier(0.22, 1, 0.36, 1);
  pointer-events: none;
}

.rail-nav-slot.is-active::before {
  opacity: 1;
  transform: translateY(-50%) scaleY(1);
}

.rail-nav-btn {
  display: grid;
  width: 38px;
  height: 38px;
  flex: 0 0 auto;
  place-items: center;
  padding: 0;
  border: 1px solid transparent;
  border-radius: 10px;
  background: transparent;
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.7));
  text-decoration: none;
  cursor: pointer;
  transition:
    background-color 160ms cubic-bezier(0.22, 1, 0.36, 1),
    border-color 160ms cubic-bezier(0.22, 1, 0.36, 1),
    box-shadow 180ms cubic-bezier(0.22, 1, 0.36, 1),
    color 160ms ease,
    transform 150ms cubic-bezier(0.2, 0, 0, 1);
}

.rail-nav-btn:hover {
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.06));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
}

.rail-nav-btn:active {
  transform: scale(0.95);
}

.rail-nav-btn.is-open:not(.is-active) {
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.08));
  border-color: var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
}

.rail-nav-btn.is-active {
  background: var(--obs-keycap-bg, var(--obs-raised, rgb(var(--v-theme-surface))));
  border-color: var(--obs-keycap-border, var(--obs-edge-strong, rgba(var(--v-theme-on-surface), 0.16)));
  box-shadow: var(--obs-keycap-shadow, 0 1px 2px rgba(0, 0, 0, 0.08));
  color: var(--obs-indigo, rgb(var(--v-theme-primary)));
}

.rail-lucide-icon {
  flex: 0 0 auto;
  stroke-width: 1.9;
  transition: transform 200ms cubic-bezier(0.2, 0, 0, 1);
}

.rail-nav-btn:hover .rail-lucide-icon {
  transform: scale(1.06);
}

/* Plugin Dock normalized 26x26 squircles with subtle 1px inner border/ring */
.rail-plugin-squircle {
  position: relative;
  display: grid;
  width: 26px;
  height: 26px;
  place-items: center;
  border-radius: 8px;
  overflow: hidden;
  transition: transform 220ms cubic-bezier(0.22, 1, 0.36, 1);
}

.rail-plugin-squircle::after {
  content: '';
  position: absolute;
  inset: 0;
  border-radius: inherit;
  box-shadow: inset 0 0 0 1px var(--obs-edge-strong, rgba(128, 128, 140, 0.24));
  pointer-events: none;
}

.rail-plugin-squircle--fallback {
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.06));
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.72));
}

.rail-plugin-btn.is-active .rail-plugin-squircle--fallback {
  background: var(--obs-indigo-soft, rgba(var(--v-theme-primary), 0.12));
  color: var(--obs-indigo, rgb(var(--v-theme-primary)));
}

.rail-plugin-squircle__img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.rail-plugin-squircle__icon {
  flex: 0 0 auto;
  stroke-width: 2;
}

.rail-plugin-btn:hover .rail-plugin-squircle {
  transform: scale(1.06);
}

/* Teleported "More" popover menu */
:global(.v-overlay__content.sidebar-more-popover) {
  border-radius: 12px !important;
  overflow: hidden !important;
  box-shadow: var(--obs-float, 0 12px 32px -8px rgba(0, 0, 0, 0.22)) !important;
}

:global(.sidebar-more-menu) {
  min-width: 192px;
  padding: 6px;
  border: 1px solid var(--obs-edge-strong, rgba(128, 128, 140, 0.2));
  border-radius: 12px;
  background: var(--obs-raised, rgb(var(--v-theme-surface)));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
  display: flex;
  flex-direction: column;
  gap: 2px;
}

:global(.sidebar-more-menu__header) {
  padding: 4px 10px 6px;
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.55));
  user-select: none;
}

:global(.sidebar-more-item) {
  position: relative;
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 34px;
  padding: 6px 10px 6px 12px;
  border-radius: 8px;
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.76));
  font-size: 13px;
  font-weight: 500;
  text-decoration: none;
  outline: none;
  transition: background-color 140ms ease, color 140ms ease;
}

:global(.sidebar-more-item:hover),
:global(.sidebar-more-item:focus-visible) {
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.06));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
  outline-offset: -1px !important;
}

:global(.sidebar-more-item.is-active) {
  background: var(--obs-indigo-soft, rgba(var(--v-theme-primary), 0.12));
  color: var(--obs-indigo, rgb(var(--v-theme-primary)));
  font-weight: 600;
}

:global(.sidebar-more-item.is-active::before) {
  content: '';
  position: absolute;
  left: 3px;
  top: 50%;
  width: 3px;
  height: 16px;
  border-radius: 999px;
  background: var(--obs-indigo, rgb(var(--v-theme-primary)));
  transform: translateY(-50%);
}

:global(.sidebar-more-item__icon) {
  flex: 0 0 auto;
  stroke-width: 1.9;
}

:global(.sidebar-more-item__label) {
  line-height: 1.25;
  white-space: nowrap;
}

.sidebar-footer {
  display: flex;
  flex: 0 0 auto;
  flex-direction: column;
  align-items: stretch;
  padding: 0 16px 14px !important;
}

.sidebar-footer-divider {
  width: 100%;
  height: 1px;
  margin-bottom: 10px;
  background: var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
}

.sidebar-footer-version {
  margin-top: 4px;
  padding-inline: 12px;
  text-align: left;
  color: rgba(var(--v-theme-on-surface), 0.46);
  font-size: 11px;
  font-weight: 500;
  white-space: nowrap;
}

.sidebar-footer-btn {
  position: relative;
  width: 100% !important;
  max-width: none !important;
  min-height: 36px !important;
  justify-content: flex-start !important;
  gap: 0;
  padding-inline: 12px !important;
  border: 1px solid transparent;
  border-radius: 9px !important;
  color: rgba(var(--v-theme-on-surface), 0.76);
  font-size: 14px;
  font-weight: 500;
  letter-spacing: 0;
  margin-bottom: 0 !important;
  text-transform: none;
}

.sidebar-footer-btn:hover {
  background: rgba(var(--v-theme-on-surface), 0.08) !important;
  color: rgb(var(--v-theme-on-surface));
}

/* Match the navigation items with a primary-colored active background and label. */
.sidebar-footer-btn.v-btn--active {
  background: rgba(var(--v-theme-primary), 0.09) !important;
  color: rgb(var(--v-theme-primary)) !important;
}

/* Icon-to-label spacing matches the nav items above (12px); the v-btn grid
   gap stays 0 so the gear lines up with the nav icons. */
.sidebar-footer-btn :deep(.v-btn__content) {
  justify-content: flex-start;
  gap: 12px;
}

.sidebar-footer-lucide-icon {
  flex: 0 0 auto;
  stroke-width: 2;
}

/* Rail tooltips stay crisp plain chips */
:global(.sidebar-rail-tooltip) {
  box-shadow: none !important;
}

.leftSidebar.v-navigation-drawer--rail .sidebar-footer,
.leftSidebar.v-navigation-drawer--rail .sidebar-footer--rail {
  width: 100%;
  align-items: center;
  justify-content: center;
  gap: 0 !important;
  padding: 0 0 12px !important;
}

@media (prefers-reduced-motion: reduce) {
  .dashboard-sidebar-brand-logo--collapsed,
  .dashboard-sidebar-panel-toggle-icon,
  .sidebar-footer-btn,
  .rail-nav-btn,
  .rail-nav-slot::before,
  .rail-lucide-icon,
  .rail-plugin-squircle {
    transition: none !important;
  }
}
</style>

<style scoped>
.nav-fold {display:grid;grid-template-rows:1fr;transition:grid-template-rows var(--dur-normal) var(--spring-smooth),opacity var(--dur-fast)}
.nav-fold.closed {grid-template-rows:0fr;opacity:0;pointer-events:none}
.nav-fold > div {min-height:0;overflow:hidden}
</style>