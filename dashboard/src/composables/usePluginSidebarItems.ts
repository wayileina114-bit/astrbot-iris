import { reactive, shallowRef, onMounted, onUnmounted, watch } from "vue";
import { pluginApi } from "@/api/v1";
import { useI18n } from "@/i18n/composables";
import { resolvePluginI18n } from "@/utils/pluginI18n";
import { observeSession } from "@/utils/sessionBoundary";
import type { menu } from "@/layouts/full/vertical-sidebar/sidebarItem";

const DEFAULT_ICON = "mdi-puzzle";
const GROUP_I18N_KEY = "core.navigation.pluginView";
const GROUP_ICON = "mdi-puzzle-outline";

interface PluginEntry {
  name: string;
  display_name?: string | null;
  author?: string | null;
  version?: string;
  logo?: string | null;
  activated: boolean;
  pages: string[];
  i18n?: Record<
    string,
    {
      metadata?: { display_name?: unknown };
      views?: Record<string, { title?: unknown }>;
      pages?: Record<string, { title?: unknown }>;
    }
  > | null;
}

/** 模块级共享状态，由 useExtensionPage.getExtensions() 更新 */
export const pluginSidebarState = reactive<{
  plugins: PluginEntry[];
}>({
  plugins: [],
});

function buildPluginItems(plugins: PluginEntry[], locale: string): menu | null {
  const activeWithPages = plugins.filter(
    (p) => p.activated && Array.isArray(p.pages) && p.pages.length > 0,
  );

  if (activeWithPages.length === 0) return null;

  const children: menu[] = activeWithPages.map((p) => {
    return buildPageItem(p, p.pages[0], locale, false);
  });

  return {
    title: GROUP_I18N_KEY,
    icon: GROUP_ICON,
    children,
  };
}

function buildPageItem(
  p: PluginEntry,
  page: string,
  locale: string,
  grouped: boolean,
): menu {
  const displayName =
    [
      resolvePluginI18n(p.i18n, locale, "metadata.display_name"),
      p.display_name,
      p.name,
    ]
      .find((value) => typeof value === "string" && value.trim())
      ?.trim() || "Unknown Plugin";
  const localeData = p.i18n?.[locale];
  const localizedTitle =
    localeData && typeof localeData === "object"
      ? (localeData.views?.[page]?.title ?? localeData.pages?.[page]?.title)
      : undefined;
  return {
    title:
      typeof localizedTitle === "string" && localizedTitle.trim()
        ? localizedTitle.trim()
        : grouped
          ? page
          : displayName,
    icon: DEFAULT_ICON,
    logo: typeof p.logo === "string" && p.logo.trim() ? p.logo.trim() : null,
    to: `/plugin-view/${encodeURIComponent(p.name)}/${encodeURIComponent(page)}`,
    isRawTitle: true,
    pluginInfo: {
      id: p.name,
      displayName,
      author: p.author,
      version: p.version,
    },
  };
}

function buildPluginGroups(plugins: PluginEntry[], locale: string): menu[] {
  return plugins
    .filter((p) => p.activated && Array.isArray(p.pages) && p.pages.length > 0)
    .map((p) => {
      const displayName =
        [
          resolvePluginI18n(p.i18n, locale, "metadata.display_name"),
          p.display_name,
          p.name,
        ]
          .find((value) => typeof value === "string" && value.trim())
          ?.trim() || "Unknown Plugin";
      return {
        value: `plugin:${p.name}`,
        title: displayName,
        icon: GROUP_ICON,
        logo: typeof p.logo === "string" && p.logo.trim() ? p.logo.trim() : null,
        isRawTitle: true,
        children: p.pages.map((page) => buildPageItem(p, page, locale, true)),
      };
    });
}

let initialFetched = false;
let pluginFetchEpoch = 0;

export function resetPluginSidebarState() {
  pluginFetchEpoch += 1;
  initialFetched = false;
  pluginSidebarState.plugins = [];
}

async function initPluginState() {
  if (initialFetched) return;
  initialFetched = true;
  const epoch = pluginFetchEpoch;
  try {
    const res = await pluginApi.list();
    if (epoch !== pluginFetchEpoch) return;
    if (res.data?.status === "ok") {
      pluginSidebarState.plugins = res.data.data ?? [];
    } else {
      initialFetched = false;
    }
  } catch {
    if (epoch === pluginFetchEpoch) {
      initialFetched = false;
    }
    // 静默失败，后续 getExtensions() 会补充
  }
}

export async function refreshPluginSidebarState() {
  pluginFetchEpoch += 1;
  initialFetched = true;
  const epoch = pluginFetchEpoch;
  try {
    const res = await pluginApi.list();
    if (epoch !== pluginFetchEpoch) return;
    if (res.data?.status === "ok") {
      pluginSidebarState.plugins = res.data.data ?? [];
    } else {
      initialFetched = false;
    }
  } catch {
    if (epoch === pluginFetchEpoch) {
      initialFetched = false;
    }
  }
}

export function usePluginSidebarItems() {
  const { locale } = useI18n();
  const pluginItems = shallowRef<menu | null>(null);
  const pluginGroups = shallowRef<menu[]>([]);
  let sessionObserver: { check: () => boolean; dispose: () => void } | null =
    null;

  function refreshItems() {
    pluginItems.value = buildPluginItems(
      pluginSidebarState.plugins,
      locale.value,
    );
    pluginGroups.value = buildPluginGroups(
      pluginSidebarState.plugins,
      locale.value,
    );
  }

  onMounted(async () => {
    sessionObserver = observeSession((authenticated) => {
      resetPluginSidebarState();
      refreshItems();
      if (authenticated) {
        void initPluginState().then(() => {
          refreshItems();
        });
      }
    });
    await initPluginState();
    refreshItems();
  });

  onUnmounted(() => {
    sessionObserver?.dispose();
    sessionObserver = null;
  });

  watch(
    [() => pluginSidebarState.plugins, locale],
    () => {
      refreshItems();
    },
    { deep: true },
  );

  return { pluginItems, pluginGroups };
}
