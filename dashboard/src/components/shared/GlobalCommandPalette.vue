<script setup lang="ts">
import {
  computed,
  getCurrentInstance,
  markRaw,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
  type Component,
} from "vue";
import { useRouter } from "vue-router";
import {
  Activity,
  BookOpen,
  Bot,
  Box,
  Clock3,
  Compass,
  CornerDownLeft,
  Cpu,
  Database,
  Heart,
  Home,
  Info,
  Layers,
  MessageSquare,
  Moon,
  PanelLeft,
  PencilRuler,
  Puzzle,
  RefreshCw,
  Search,
  Settings,
  SlidersHorizontal,
  Sparkles,
  Sun,
  Terminal,
  Waypoints,
  Workflow,
  Wrench,
} from "@lucide/vue";
import { pluginApi } from "@/api/v1";
import { pluginSidebarState } from "@/composables/usePluginSidebarItems";
import { useI18n } from "@/i18n/composables";
import { useCustomizerStore } from "@/stores/customizer";
import { useShellBusStore } from "@/stores/shellBus";
import { resolvePluginI18n } from "@/utils/pluginI18n";

interface PaletteItem {
  id: string;
  group: "plugins" | "routes" | "actions";
  groupLabel: string;
  title: string;
  subtitle: string;
  keywords: string;
  badge?: string;
  icon: Component;
  run: () => void;
}

const router = useRouter();
const customizer = useCustomizerStore();
const shellBus = useShellBusStore();
const { locale } = useI18n();

const query = ref("");
const activeIndex = ref(0);
const isKeyboardRepeating = ref(false);
const inputRef = ref<HTMLInputElement | null>(null);
const panelRef = ref<HTMLElement | null>(null);
const listRef = ref<HTMLElement | null>(null);
const listId = `global-cmd-list-${getCurrentInstance()?.uid ?? "0"}`;
let returnFocusEl: HTMLElement | null = null;
let pluginsFetched = false;

function optionId(flatIndex: number): string {
  return `${listId}-opt-${flatIndex}`;
}

function navigateTo(path: string, routeQuery?: Record<string, string>) {
  closePalette(false);
  if (path.startsWith("/") && !path.startsWith("//")) {
    const target = routeQuery ? { path, query: routeQuery } : path;
    const resolved = router.resolve(target);
    if (resolved.fullPath === router.currentRoute.value.fullPath) {
      shellBus.bumpRouteReinvoke();
      return;
    }
    void router.push(target);
  }
}

function closePalette(restoreFocus = true) {
  if (!restoreFocus) {
    returnFocusEl = null;
  }
  shellBus.toggleCommandPalette(false);
}

async function ensurePluginsLoaded() {
  if (pluginsFetched || pluginSidebarState.plugins.length > 0) return;
  pluginsFetched = true;
  try {
    const res = await pluginApi.list();
    if (res.data?.status === "ok" && Array.isArray(res.data.data)) {
      pluginSidebarState.plugins = res.data.data;
    }
  } catch {
    // Keep command palette responsive even if plugin list request fails.
  }
}

function pluginKeywords(pluginName: string, page: string, title: string): string {
  const lower = `${pluginName} ${page} ${title}`.toLowerCase();
  const extra: string[] = [pluginName, page, title];
  if (lower.includes("companion") || lower.includes("cat_companion") || lower.includes("observatory")) {
    extra.push("观星台", "伴生控制台", "伴生", "companion", "observatory");
  }
  if (lower.includes("routing") || lower.includes("route") || lower.includes("bay") || lower.includes("分工")) {
    extra.push("模型分工", "配线架", "路由", "patch", "bay", "routing", "model");
  }
  return extra.join(" ").toLowerCase();
}

const dynamicPluginItems = computed<PaletteItem[]>(() => {
  const items: PaletteItem[] = [];
  for (const plugin of pluginSidebarState.plugins) {
    if (!plugin?.activated || !Array.isArray(plugin.pages) || plugin.pages.length === 0) {
      continue;
    }
    const displayName =
      [
        resolvePluginI18n(plugin.i18n, locale.value, "metadata.display_name"),
        plugin.display_name,
        plugin.name,
      ]
        .find((v) => typeof v === "string" && v.trim())
        ?.trim() || plugin.name;

    for (const page of plugin.pages) {
      const localeData = plugin.i18n?.[locale.value];
      const localizedTitle =
        localeData && typeof localeData === "object"
          ? localeData.views?.[page]?.title ?? localeData.pages?.[page]?.title
          : undefined;
      const pageTitle =
        typeof localizedTitle === "string" && localizedTitle.trim()
          ? localizedTitle.trim()
          : plugin.pages.length > 1
            ? `${displayName} · ${page}`
            : displayName;
      const path = `/plugin-view/${encodeURIComponent(plugin.name)}/${encodeURIComponent(page)}`;
      const isCompanion =
        plugin.name.toLowerCase().includes("companion") ||
        page.toLowerCase().includes("companion") ||
        page.toLowerCase().includes("observatory");
      const isRouting =
        page.toLowerCase().includes("routing") ||
        page.toLowerCase().includes("model") ||
        pageTitle.includes("分工");

      items.push({
        id: `plugin:${plugin.name}:${page}`,
        group: "plugins",
        groupLabel: "插件视图",
        title: pageTitle,
        subtitle: displayName,
        keywords: pluginKeywords(plugin.name, page, pageTitle),
        badge: path,
        icon: markRaw(isCompanion ? Sparkles : isRouting ? Waypoints : Compass),
        run: () => navigateTo(path),
      });

      if (plugin.name === "astrbot_plugin_cat_companion" && page === "companion") {
        const subViews: Array<{
          view: string;
          title: string;
          subtitle: string;
          keywords: string;
          icon: Component;
        }> = [
          {
            view: "desk",
            title: "伴生 · 共享书桌",
            subtitle: "便签、梦境卡片与日常留痕",
            keywords: "desk shared-desk 书桌 共享书桌 便签 梦境 伴生",
            icon: markRaw(Sparkles),
          },
          {
            view: "mri",
            title: "伴生 · 潜意识 MRI",
            subtitle: "记忆星图、观测遥测与 What-if 沙盘",
            keywords: "mri subconscious 潜意识 星图 记忆 伴生",
            icon: markRaw(Compass),
          },
          {
            view: "diaries",
            title: "伴生 · 手札典籍",
            subtitle: "日记、内心独白与自主生活时间线",
            keywords: "codex diaries thoughts life 手札 日记 独白 自主生活 伴生",
            icon: markRaw(BookOpen),
          },
          {
            view: "memory",
            title: "伴生 · 机架中枢",
            subtitle: "长期记忆维护、表情图库、QQ空间与模型分工",
            keywords: "rack memory meme qzone 机架 记忆 表情 图库 空间 伴生",
            icon: markRaw(SlidersHorizontal),
          },
        ];
        for (const sub of subViews) {
          items.push({
            id: `plugin:${plugin.name}:${page}:${sub.view}`,
            group: "plugins",
            groupLabel: "插件视图",
            title: sub.title,
            subtitle: sub.subtitle,
            keywords: sub.keywords,
            badge: `?view=${sub.view}`,
            icon: sub.icon,
            run: () => navigateTo(path, { view: sub.view }),
          });
        }
      }
    }
  }
  return items;
});

const coreRouteItems = computed<PaletteItem[]>(() => [
  {
    id: "route:welcome",
    group: "routes",
    groupLabel: "页面导航",
    title: "首页总览",
    subtitle: "AstrBot 启动台与状态概览",
    keywords: "welcome home 首页 总览 启动台 观星台",
    badge: "/welcome",
    icon: markRaw(Home),
    run: () => navigateTo("/welcome"),
  },
  {
    id: "route:chat",
    group: "routes",
    groupLabel: "页面导航",
    title: "对话 WebUI",
    subtitle: "直接与 AstrBot 开展实时对话",
    keywords: "chat webui 对话 聊天 消息",
    badge: "/chat",
    icon: markRaw(MessageSquare),
    run: () => navigateTo("/chat"),
  },
  {
    id: "route:providers",
    group: "routes",
    groupLabel: "页面导航",
    title: "模型服务 Providers",
    subtitle: "管理 LLM / Embedding / Rerank 服务商",
    keywords: "providers model llm api key 模型服务 模型 提供商 配线架",
    badge: "/providers",
    icon: markRaw(Box),
    run: () => navigateTo("/providers"),
  },
  {
    id: "route:persona",
    group: "routes",
    groupLabel: "页面导航",
    title: "人格 Persona",
    subtitle: "配置角色设定、提示词与默认人格",
    keywords: "persona soul 人格 角色 设定 prompt",
    badge: "/persona",
    icon: markRaw(Heart),
    run: () => navigateTo("/persona"),
  },
  {
    id: "route:kb",
    group: "routes",
    groupLabel: "页面导航",
    title: "知识库 Knowledge Base",
    subtitle: "管理文档集合与向量检索",
    keywords: "knowledge base kb rag 知识库 文档 检索",
    badge: "/knowledge-base",
    icon: markRaw(BookOpen),
    run: () => navigateTo("/knowledge-base"),
  },
  {
    id: "route:plugins",
    group: "routes",
    groupLabel: "页面导航",
    title: "插件中心",
    subtitle: "已安装插件与市场扩展",
    keywords: "extension plugins market 插件 插件中心 扩展 市场",
    badge: "/extension/plugins",
    icon: markRaw(Puzzle),
    run: () => navigateTo("/extension/plugins"),
  },
  {
    id: "route:mcp",
    group: "routes",
    groupLabel: "页面导航",
    title: "MCP 服务",
    subtitle: "Model Context Protocol 工具服务器",
    keywords: "mcp tools server 工具 协议",
    badge: "/extension/mcp",
    icon: markRaw(Cpu),
    run: () => navigateTo("/extension/mcp"),
  },
  {
    id: "route:skills",
    group: "routes",
    groupLabel: "页面导航",
    title: "Skills 技能",
    subtitle: "管理 Agent 技能包",
    keywords: "skills 技能 agent",
    badge: "/extension/skills",
    icon: markRaw(Wrench),
    run: () => navigateTo("/extension/skills"),
  },
  {
    id: "route:config",
    group: "routes",
    groupLabel: "页面导航",
    title: "系统配置",
    subtitle: "核心参数、唤醒与行为策略",
    keywords: "config 系统配置 配置 设置 参数",
    badge: "/config",
    icon: markRaw(SlidersHorizontal),
    run: () => navigateTo("/config"),
  },
  {
    id: "route:platforms",
    group: "routes",
    groupLabel: "页面导航",
    title: "平台接入",
    subtitle: "QQ / Telegram / 飞书等消息适配器",
    keywords: "platforms adapter bot 平台接入 平台 适配器 qq telegram",
    badge: "/platforms",
    icon: markRaw(Bot),
    run: () => navigateTo("/platforms"),
  },
  {
    id: "route:sessions",
    group: "routes",
    groupLabel: "页面导航",
    title: "会话管理",
    subtitle: "查看与管理会话上下文及插件启用规则",
    keywords: "session management 会话管理 会话 群聊",
    badge: "/session-management",
    icon: markRaw(PencilRuler),
    run: () => navigateTo("/session-management"),
  },
  {
    id: "route:cron",
    group: "routes",
    groupLabel: "页面导航",
    title: "定时任务 Cron",
    subtitle: "计划任务与自动化触发器",
    keywords: "cron schedule 定时任务 计划任务",
    badge: "/cron",
    icon: markRaw(Clock3),
    run: () => navigateTo("/cron"),
  },
  {
    id: "route:subagent",
    group: "routes",
    groupLabel: "页面导航",
    title: "子智能体 SubAgent",
    subtitle: "多 Agent 编排与委派配置",
    keywords: "subagent workflow 子智能体 智能体 编排",
    badge: "/subagent",
    icon: markRaw(Workflow),
    run: () => navigateTo("/subagent"),
  },
  {
    id: "route:stats",
    group: "routes",
    groupLabel: "页面导航",
    title: "数据统计",
    subtitle: "调用趋势、Token 与活跃度统计",
    keywords: "stats data analytics 数据统计 统计 指标",
    badge: "/data/statistics",
    icon: markRaw(Database),
    run: () => navigateTo("/data/statistics"),
  },
  {
    id: "route:console",
    group: "routes",
    groupLabel: "页面导航",
    title: "实时控制台",
    subtitle: "完整日志工作台与过滤导出",
    keywords: "console logs 实时控制台 控制台 日志",
    badge: "/console",
    icon: markRaw(Terminal),
    run: () => navigateTo("/console"),
  },
  {
    id: "route:trace",
    group: "routes",
    groupLabel: "页面导航",
    title: "Trace 诊断",
    subtitle: "请求链路、Span 耗时与调试追踪",
    keywords: "trace debug span 诊断 追踪 链路",
    badge: "/trace",
    icon: markRaw(Activity),
    run: () => navigateTo("/trace"),
  },
  {
    id: "route:settings",
    group: "routes",
    groupLabel: "页面导航",
    title: "通用设置",
    subtitle: "外观、语言与账号偏好",
    keywords: "settings preferences 通用设置 设置 偏好",
    badge: "/settings",
    icon: markRaw(Settings),
    run: () => navigateTo("/settings"),
  },
  {
    id: "route:about",
    group: "routes",
    groupLabel: "页面导航",
    title: "关于 AstrBot",
    subtitle: "版本信息与项目资料",
    keywords: "about version 关于 版本",
    badge: "/about",
    icon: markRaw(Info),
    run: () => navigateTo("/about"),
  },
]);

const quickActionItems = computed<PaletteItem[]>(() => [
  {
    id: "action:theme",
    group: "actions",
    groupLabel: "快捷操作",
    title: customizer.isDark ? "切换为亮色主题" : "切换为暗色主题",
    subtitle: customizer.isDark ? "Titanium Daylight" : "Blue-Ink Obsidian",
    keywords: "theme dark light 主题 明暗 亮色 暗色 切换",
    badge: "Theme",
    icon: markRaw(customizer.isDark ? Sun : Moon),
    run: () => {
      customizer.SET_THEME_MODE(customizer.isDark ? "light" : "dark");
      closePalette();
    },
  },
  {
    id: "action:console-drawer",
    group: "actions",
    groupLabel: "快捷操作",
    title: shellBus.consoleDrawerOpen ? "关闭底部控制台抽屉" : "打开底部控制台抽屉",
    subtitle: "随时滑出实时日志，不打断当前工作区",
    keywords: "console drawer logs 控制台 抽屉 打开 关闭 日志",
    badge: "Ctrl+`",
    icon: markRaw(Terminal),
    run: () => {
      closePalette();
      shellBus.toggleConsoleDrawer();
    },
  },
  {
    id: "action:sidebar",
    group: "actions",
    groupLabel: "快捷操作",
    title: customizer.mini_sidebar ? "展开侧边导航栏" : "收起侧边导航栏",
    subtitle: "切换紧凑导轨与完整标签视图",
    keywords: "sidebar rail collapse expand 侧边栏 导轨 展开 收起",
    badge: "Layout",
    icon: markRaw(PanelLeft),
    run: () => {
      customizer.SET_MINI_SIDEBAR(!customizer.mini_sidebar);
      closePalette();
    },
  },
  {
    id: "action:reload",
    group: "actions",
    groupLabel: "快捷操作",
    title: "刷新当前视图",
    subtitle: "重新加载页面与实时状态",
    keywords: "reload refresh 刷新 重载",
    badge: "Reload",
    icon: markRaw(RefreshCw),
    run: () => {
      closePalette();
      window.location.reload();
    },
  },
]);

const allItems = computed<PaletteItem[]>(() => [
  ...dynamicPluginItems.value,
  ...coreRouteItems.value,
  ...quickActionItems.value,
]);

const filteredItems = computed<PaletteItem[]>(() => {
  const raw = query.value.trim().toLowerCase();
  if (!raw) return allItems.value;
  const tokens = raw.split(/\s+/).filter(Boolean);
  return allItems.value.filter((item) => {
    const haystack = `${item.title} ${item.subtitle} ${item.badge ?? ""} ${item.keywords}`.toLowerCase();
    return tokens.every((token) => haystack.includes(token));
  });
});

interface GroupedItems {
  group: PaletteItem["group"];
  label: string;
  entries: Array<{ item: PaletteItem; flatIndex: number }>;
}

const groupedItems = computed<GroupedItems[]>(() => {
  const groups: GroupedItems[] = [];
  const map = new Map<PaletteItem["group"], GroupedItems>();
  filteredItems.value.forEach((item, flatIndex) => {
    let bucket = map.get(item.group);
    if (!bucket) {
      bucket = { group: item.group, label: item.groupLabel, entries: [] };
      map.set(item.group, bucket);
      groups.push(bucket);
    }
    bucket.entries.push({ item, flatIndex });
  });
  return groups;
});

watch(filteredItems, (list) => {
  if (activeIndex.value >= list.length) {
    activeIndex.value = 0;
  }
});

watch(
  () => shellBus.commandPaletteOpen,
  async (open, prev) => {
    if (open) {
      returnFocusEl =
        document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null;
      query.value = "";
      activeIndex.value = 0;
      isKeyboardRepeating.value = false;
      void ensurePluginsLoaded();
      await nextTick();
      inputRef.value?.focus();
    } else if (prev && returnFocusEl) {
      const target = returnFocusEl;
      returnFocusEl = null;
      await nextTick();
      if (target.isConnected) {
        target.focus();
      }
    }
  },
);

function handleDialogKeydown(event: KeyboardEvent) {
  if (event.key !== "Tab") return;
  const focusables = panelRef.value?.querySelectorAll<HTMLElement>(
    'input:not(:disabled), button:not(:disabled):not([tabindex="-1"]), [tabindex]:not([tabindex="-1"])',
  );
  if (!focusables || focusables.length === 0) return;
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  if (focusables.length === 1) {
    event.preventDefault();
    first.focus();
    return;
  }
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
}

function scrollActiveIntoView() {
  void nextTick(() => {
    const el = listRef.value?.querySelector(`[data-palette-idx="${activeIndex.value}"]`);
    if (el instanceof HTMLElement) {
      el.scrollIntoView({ block: "nearest" });
    }
  });
}

function handleInputKeydown(event: KeyboardEvent) {
  const total = filteredItems.value.length;
  if (event.key === "ArrowDown") {
    event.preventDefault();
    isKeyboardRepeating.value = event.repeat;
    if (total === 0) return;
    activeIndex.value = (activeIndex.value + 1) % total;
    scrollActiveIntoView();
  } else if (event.key === "ArrowUp") {
    event.preventDefault();
    isKeyboardRepeating.value = event.repeat;
    if (total === 0) return;
    activeIndex.value = (activeIndex.value - 1 + total) % total;
    scrollActiveIntoView();
  } else if (event.key === "Enter") {
    event.preventDefault();
    isKeyboardRepeating.value = false;
    const target = filteredItems.value[activeIndex.value];
    if (target) target.run();
  } else if (event.key === "Escape") {
    event.preventDefault();
    isKeyboardRepeating.value = false;
    closePalette();
  }
}

function handleInputKeyup(event: KeyboardEvent) {
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    isKeyboardRepeating.value = false;
  }
}

function handleGlobalKeydown(event: KeyboardEvent) {
  if (
    (event.metaKey || event.ctrlKey) &&
    !event.altKey &&
    !event.shiftKey &&
    event.key.toLowerCase() === "k"
  ) {
    event.preventDefault();
    shellBus.toggleCommandPalette();
    return;
  }

  if (event.key === "Escape" && shellBus.commandPaletteOpen) {
    event.preventDefault();
    closePalette();
  }
}

onMounted(() => {
  window.addEventListener("keydown", handleGlobalKeydown);
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", handleGlobalKeydown);
});
</script>

<template>
  <Transition name="cmd-palette-fade">
    <div
      v-if="shellBus.commandPaletteOpen"
      class="cmd-backdrop"
      :class="{ 'is-dark': customizer.isDark }"
      role="dialog"
      aria-modal="true"
      aria-label="全局命令面板"
      @mousedown.self="closePalette()"
    >
      <div ref="panelRef" class="cmd-panel" @keydown="handleDialogKeydown">
        <div class="cmd-search-row">
          <Search :size="15" class="cmd-search-icon" aria-hidden="true" />
          <input
            ref="inputRef"
            v-model="query"
            type="text"
            role="combobox"
            aria-autocomplete="list"
            :aria-expanded="shellBus.commandPaletteOpen"
            :aria-controls="listId"
            :aria-activedescendant="
              filteredItems[activeIndex] ? optionId(activeIndex) : undefined
            "
            class="cmd-input"
            placeholder="搜索页面、插件视图或快捷操作…"
            autocomplete="off"
            spellcheck="false"
            aria-label="搜索命令或页面"
            @keydown="handleInputKeydown"
            @keyup="handleInputKeyup"
          />
          <kbd class="cmd-esc-badge">Esc</kbd>
        </div>

        <div
          :id="listId"
          ref="listRef"
          class="cmd-list"
          :class="{ 'is-keyboard-repeating': isKeyboardRepeating }"
          role="listbox"
          aria-label="匹配结果"
        >
          <div v-if="filteredItems.length === 0" class="cmd-empty">
            <Layers :size="18" class="cmd-empty-icon" aria-hidden="true" />
            <span>没有找到匹配“{{ query }}”的页面或操作</span>
          </div>

          <div
            v-for="section in groupedItems"
            :key="section.group"
            class="cmd-group"
          >
            <div class="cmd-group-label">{{ section.label }}</div>
            <button
              v-for="entry in section.entries"
              :id="optionId(entry.flatIndex)"
              :key="entry.item.id"
              type="button"
              tabindex="-1"
              role="option"
              :aria-selected="activeIndex === entry.flatIndex"
              :data-palette-idx="entry.flatIndex"
              class="cmd-item"
              :class="{ 'is-active': activeIndex === entry.flatIndex }"
              @mouseenter="isKeyboardRepeating = false; activeIndex = entry.flatIndex"
              @click="entry.item.run()"
            >
              <span class="cmd-item__icon">
                <component :is="entry.item.icon" :size="14" aria-hidden="true" />
              </span>
              <span class="cmd-item__copy">
                <span class="cmd-item__title">{{ entry.item.title }}</span>
                <span class="cmd-item__subtitle">{{ entry.item.subtitle }}</span>
              </span>
              <span v-if="entry.item.badge" class="cmd-item__badge">
                {{ entry.item.badge }}
              </span>
              <CornerDownLeft
                v-if="activeIndex === entry.flatIndex"
                :size="12"
                class="cmd-item__enter"
                aria-hidden="true"
              />
            </button>
          </div>
        </div>

        <footer class="cmd-footer">
          <span class="cmd-footer__hint"><kbd>↑↓</kbd> 选择</span>
          <span class="cmd-footer__hint"><kbd>Enter</kbd> 执行</span>
          <span class="cmd-footer__hint"><kbd>Esc</kbd> 关闭</span>
          <span class="cmd-footer__count">{{ filteredItems.length }} 项</span>
        </footer>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.cmd-backdrop {
  --cmd-bg: var(--obs-raised, #FFFFFF);
  --cmd-surface: var(--obs-surface, #FAF9F7);
  --cmd-well: var(--obs-well, #E5E3DE);
  --cmd-edge: var(--obs-edge, rgba(20, 22, 28, 0.1));
  --cmd-ink: var(--obs-ink, #15171C);
  --cmd-ink-2: var(--obs-ink-2, #4D525E);
  --cmd-muted: var(--obs-muted, #555B68);
  --cmd-accent: var(--obs-indigo, #3F4BD8);
  --cmd-accent-soft: var(--obs-indigo-soft, rgba(63, 75, 216, 0.1));
  --cmd-float: var(--obs-float, 0 0 0 1px rgba(20, 22, 28, 0.11), 0 18px 40px -14px rgba(20, 22, 28, 0.24));
  --cmd-scrim: rgba(20, 22, 28, 0.28);

  position: fixed;
  inset: 0;
  z-index: 2450;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: min(14vh, 112px) 16px 24px;
  background: var(--cmd-scrim);
  backdrop-filter: blur(6px);
  -webkit-backdrop-filter: blur(6px);
  font-family: var(--obs-sans, system-ui, sans-serif);
}

.cmd-backdrop.is-dark {
  --cmd-scrim: rgba(4, 5, 10, 0.58);
}

.cmd-panel {
  width: min(600px, 100%);
  max-height: min(72vh, 520px);
  display: flex;
  flex-direction: column;
  background: var(--cmd-bg);
  border: 1px solid var(--obs-edge-strong, var(--cmd-edge));
  border-radius: 14px;
  box-shadow: var(--cmd-float);
  overflow: hidden;
}

.cmd-search-row {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--cmd-edge);
  background: var(--cmd-surface);
}

.cmd-search-icon {
  color: var(--cmd-muted);
  flex: 0 0 auto;
}

.cmd-input {
  flex: 1 1 auto;
  min-width: 0;
  border: 0;
  outline: 0;
  background: transparent;
  color: var(--cmd-ink);
  font-family: inherit;
  font-size: 14px;
  line-height: 1.4;
}

.cmd-input::placeholder {
  color: var(--cmd-muted);
}

.cmd-esc-badge {
  flex: 0 0 auto;
  padding: 2px 6px;
  border: 1px solid var(--cmd-edge);
  border-radius: 5px;
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10px;
  color: var(--cmd-muted);
  background: var(--cmd-bg);
}

.cmd-list {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 6px;
  scrollbar-width: thin;
}

.cmd-group + .cmd-group {
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px solid var(--cmd-edge);
}

.cmd-group-label {
  padding: 4px 10px;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--cmd-muted);
}

.cmd-item {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--cmd-ink);
  text-align: left;
  cursor: pointer;
  transition: background-color 110ms ease;
}

.cmd-item.is-active {
  background: var(--cmd-accent-soft);
}

.cmd-list.is-keyboard-repeating .cmd-item {
  transition: none;
}

.cmd-item__icon {
  width: 26px;
  height: 26px;
  border-radius: 7px;
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--cmd-ink-2);
  background: color-mix(in srgb, var(--cmd-ink) 5%, transparent);
  border: 1px solid var(--cmd-edge);
}

.cmd-item.is-active .cmd-item__icon {
  color: var(--cmd-accent);
  border-color: color-mix(in srgb, var(--cmd-accent) 28%, transparent);
  background: color-mix(in srgb, var(--cmd-accent) 10%, transparent);
}

.cmd-item__copy {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.cmd-item__title {
  font-size: 13px;
  font-weight: 550;
  color: var(--cmd-ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.cmd-item__subtitle {
  font-size: 11px;
  color: var(--cmd-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.cmd-item__badge {
  flex: 0 1 auto;
  max-width: 170px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding: 2px 6px;
  border-radius: 5px;
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10px;
  color: var(--cmd-muted);
  background: color-mix(in srgb, var(--cmd-ink) 4.5%, transparent);
}

.cmd-item__enter {
  flex: 0 0 auto;
  color: var(--cmd-accent);
}

.cmd-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 36px 16px;
  font-size: 12.5px;
  color: var(--cmd-muted);
}

.cmd-empty-icon {
  opacity: 0.55;
}

.cmd-footer {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 7px 14px;
  border-top: 1px solid var(--cmd-edge);
  background: var(--cmd-surface);
  font-size: 11px;
  color: var(--cmd-muted);
  font-variant-numeric: tabular-nums;
}

.cmd-footer__hint {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.cmd-footer__hint kbd {
  padding: 1px 4px;
  border: 1px solid var(--cmd-edge);
  border-radius: 4px;
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10px;
  color: var(--cmd-ink-2);
  background: var(--cmd-bg);
}

.cmd-footer__count {
  margin-left: auto;
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10.5px;
}

.cmd-palette-fade-enter-active {
  transition: opacity 200ms cubic-bezier(0.2, 0, 0, 1);
}

.cmd-palette-fade-leave-active {
  transition: opacity 130ms cubic-bezier(0.2, 0, 0, 1);
}

.cmd-palette-fade-enter-active .cmd-panel {
  transition: transform 200ms cubic-bezier(0.2, 0, 0, 1), opacity 200ms cubic-bezier(0.2, 0, 0, 1);
}

.cmd-palette-fade-leave-active .cmd-panel {
  transition: transform 130ms cubic-bezier(0.2, 0, 0, 1), opacity 130ms cubic-bezier(0.2, 0, 0, 1);
}

.cmd-palette-fade-enter-from,
.cmd-palette-fade-leave-to {
  opacity: 0;
}

.cmd-palette-fade-enter-from .cmd-panel {
  transform: translateY(-8px) scale(0.98);
  opacity: 0;
}

.cmd-palette-fade-leave-to .cmd-panel {
  transform: translateY(-6px) scale(0.99);
  opacity: 0;
}

@media (prefers-reduced-motion: reduce) {
  .cmd-palette-fade-enter-active,
  .cmd-palette-fade-leave-active,
  .cmd-palette-fade-enter-active .cmd-panel,
  .cmd-palette-fade-leave-active .cmd-panel,
  .cmd-item {
    transition: none;
  }
}
</style>
