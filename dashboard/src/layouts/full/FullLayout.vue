<script setup lang="ts">
import { RouterView, useRoute, useRouter } from "vue-router";
import { ref, defineAsyncComponent, onMounted, onBeforeUnmount, computed, watch } from "vue";
import { useDisplay } from "vuetify";
import VerticalSidebarVue from "./vertical-sidebar/VerticalSidebar.vue";
import VerticalHeaderVue from "./vertical-header/VerticalHeader.vue";
import PulseBarDrawer from "@/components/shared/PulseBarDrawer.vue";
import GlobalCommandPalette from "@/components/shared/GlobalCommandPalette.vue";
import { useCustomizerStore } from "@/stores/customizer";
import { useAuthStore } from "@/stores/auth";
import { useRouterLoadingStore } from "@/stores/routerLoading";
import { useCommonStore } from "@/stores/common";
import { useMobileDrawerStore } from "@/stores/mobileDrawer";
import { statsApi } from "@/api/v1";
import { useI18n } from "@/i18n/composables";

const Chat = defineAsyncComponent(() => import("@/components/chat/Chat.vue"));
const ReadmeDialog = defineAsyncComponent(
  () => import("@/components/shared/ReadmeDialog.vue"),
);

const FIRST_NOTICE_SEEN_KEY = "astrbot:first_notice_seen:v1";

const customizer = useCustomizerStore();
const authStore = useAuthStore();
const commonStore = useCommonStore();
const mobileDrawer = useMobileDrawerStore();
const { t, locale } = useI18n();
const storageNoticeDismissed = ref(false);
const showStorageNotice = computed(
  () => Boolean(authStore.storageUnavailable) && !storageNoticeDismissed.value,
);
watch(
  () => authStore.storageUnavailable,
  (unavailable) => {
    if (!unavailable) {
      storageNoticeDismissed.value = false;
    }
  },
);
const route = useRoute();
const router = useRouter();
// Only warm local route modules on deliberate hover or keyboard focus.
// Do not execute guards, start data requests, or retain mounted pages.
let warmTimer: ReturnType<typeof setTimeout> | undefined;
const warmed = new WeakSet<object>();
function warmRoute(event: Event) {
  clearTimeout(warmTimer);
  if (!(event.target instanceof Element)) return;
  const link = event.target.closest<HTMLAnchorElement>('a[href]');
  if (!link || !link.closest('.leftSidebar, .data-tabs, .plugin-tabs, .provider-tabs') || link.origin !== location.origin || link.pathname !== location.pathname ||
      !link.hash.startsWith('#/') || link.hash === location.hash ||
      (navigator as any).connection?.saveData) return;
  warmTimer = setTimeout(() => {
    if (!link.isConnected || !(link.matches(':hover') || link.contains(document.activeElement))) return;
    for (const record of router.resolve(link.hash.slice(1)).matched) {
      const loader = record.components?.default;
      if (typeof loader !== 'function' || 'displayName' in loader || 'props' in loader ||
          'setup' in loader || loader.length || warmed.has(loader)) continue;
      warmed.add(loader);
      void Promise.resolve().then(() => (loader as unknown as () => Promise<unknown>)()).catch(() => warmed.delete(loader));
    }
  }, 110);
}
const routerLoadingStore = useRouterLoadingStore();
const isCurrentChatRoute = computed(
  () => route.path === "/chat" || route.path.startsWith("/chat/"),
);
const isPluginViewRoute = computed(
  () => route.path.startsWith("/plugin-view/") || route.path.startsWith("/plugin-page/"),
);
const isProviderPageRoute = computed(() => route.path === "/providers");
const isPlatformPageRoute = computed(() => route.path === "/platforms");
const isViewportLockedRoute = computed(
  () =>
    isCurrentChatRoute.value ||
    isProviderPageRoute.value ||
    isPlatformPageRoute.value ||
    route.path === "/config" ||
    route.path === "/settings",
);
const isFullScreenRoute = computed(
  () => isCurrentChatRoute.value || isPluginViewRoute.value,
);
const shouldMountChat = ref(isCurrentChatRoute.value);

const showSidebar = computed(() => true);

const { width } = useDisplay();
const autoCompact = computed(
  () => width.value < 1280 || isPluginViewRoute.value || isCurrentChatRoute.value,
);
let restoreMini: boolean | null = null;
let compactRaf = 0;
watch(
  autoCompact,
  (compact) => {
    if (compactRaf) cancelAnimationFrame(compactRaf);
    compactRaf = requestAnimationFrame(() => {
      compactRaf = 0;
      if (compact) {
        restoreMini ??= customizer.mini_sidebar;
        if (!customizer.mini_sidebar) customizer.SET_MINI_SIDEBAR(true);
      } else if (restoreMini !== null) {
        if (customizer.mini_sidebar !== restoreMini) {
          customizer.SET_MINI_SIDEBAR(restoreMini);
        }
        restoreMini = null;
      }
    });
  },
  { immediate: true },
);

let firstNoticeTimer: ReturnType<typeof setTimeout> | undefined;
let isLayoutUnmounted = false;

onBeforeUnmount(() => {
  isLayoutUnmounted = true;
  clearTimeout(warmTimer);
  clearTimeout(firstNoticeTimer);
  cancelAnimationFrame(compactRaf);
});

const showFirstNoticeDialog = ref(false);
const hasOpenedFirstNotice = ref(false);
const firstNoticeContent = ref<string | undefined>(undefined);
const firstNoticeLocale = ref("");

watch(isCurrentChatRoute, (isChatRoute) => {
  if (isChatRoute) {
    shouldMountChat.value = true;
  }
});

// Temporary mobile drawers must never survive a route transition. Chat stays
// mounted with v-show, so resetting the shared store here also covers Chat/Bot
// switches and navigation initiated from inside ChatUI.
watch(
  () => route.fullPath,
  () => mobileDrawer.SET(false),
  { immediate: true },
);

const readFirstNoticeSeen = () => {
  try {
    return localStorage.getItem(FIRST_NOTICE_SEEN_KEY) === "1";
  } catch {
    return false;
  }
};

const markFirstNoticeSeen = () => {
  try {
    localStorage.setItem(FIRST_NOTICE_SEEN_KEY, "1");
  } catch {
    // ignore storage errors in restricted contexts
  }
};

const maybeShowFirstNotice = async () => {
  if (isLayoutUnmounted || readFirstNoticeSeen()) {
    return;
  }

  const requestLocale = locale.value;
  try {
    const response = await statsApi.firstNotice(requestLocale);
    if (isLayoutUnmounted || response.data.status !== "ok") {
      return;
    }

    const content = response.data?.data?.content;
    if (typeof content === "string" && content.trim().length > 0) {
      firstNoticeContent.value = content;
      firstNoticeLocale.value = requestLocale;
      hasOpenedFirstNotice.value = true;
      showFirstNoticeDialog.value = true;
      return;
    }

    markFirstNoticeSeen();
  } catch (error) {
    console.error("Failed to load first notice:", error);
  }
};

const onFirstNoticeDialogUpdate = (visible: boolean) => {
  showFirstNoticeDialog.value = visible;
  if (!visible) {
    markFirstNoticeSeen();
  }
};

onMounted(() => {
  firstNoticeTimer = setTimeout(async () => {
    firstNoticeTimer = undefined;
    if (isLayoutUnmounted) return;
    try {
      await commonStore.fetchAstrBotVersion();
    } catch (error) {
      console.error("Failed to load version info:", error);
    }
    await maybeShowFirstNotice();
  }, 1000);
});
</script>

<template>
  <v-locale-provider>
    <v-app
      @pointerover="warmRoute"
      @focusin="warmRoute"
      :theme="useCustomizerStore().uiTheme"
      :class="[
        customizer.fontTheme,
        customizer.mini_sidebar ? 'mini-sidebar' : '',
        customizer.inputBg ? 'inputWithbg' : '',
      ]"
    >
      <v-progress-linear
        v-if="routerLoadingStore.isLoading"
        :model-value="routerLoadingStore.progress"
        color="primary"
        height="2"
        fixed
        top
        style="z-index: 9999; position: absolute; opacity: 0.3"
      />
      <VerticalSidebarVue v-if="showSidebar" />
      <VerticalHeaderVue />
      <div
        v-if="showStorageNotice"
        class="storage-unavailable-banner"
        role="status"
        aria-live="polite"
      >
        <v-icon size="16" class="storage-unavailable-banner__icon">
          mdi-information-outline
        </v-icon>
        <span class="storage-unavailable-banner__text">
          {{ t("features.auth.storageUnavailableNotice") }}
        </span>
        <v-btn
          icon="mdi-close"
          size="x-small"
          variant="text"
          density="compact"
          :aria-label="t('core.common.close')"
          @click="storageNoticeDismissed = true"
        />
      </div>
      <v-main :class="{ 'chat-main': isCurrentChatRoute }">
        <v-container
          fluid
          class="page-wrapper"
          :class="{
            'chat-mode-container': isCurrentChatRoute,
            'viewport-locked-container':
              isProviderPageRoute || isPlatformPageRoute,
            'fullscreen-container': isFullScreenRoute,
          }"
        >
          <div
            class="page-content"
            :class="{
              'page-content--locked': isViewportLockedRoute || isPluginViewRoute,
            }"
            :style="{
              padding: isFullScreenRoute ? '0' : undefined,
              position: isPluginViewRoute ? 'relative' : undefined,
            }"
          >
            <div
              v-if="shouldMountChat"
              v-show="isCurrentChatRoute"
              style="height: 100%; width: 100%; overflow: hidden"
            >
              <Chat :active="isCurrentChatRoute" />
            </div>
            <RouterView v-if="!isCurrentChatRoute" />
          </div>
        </v-container>
      </v-main>

      <ReadmeDialog
        v-if="hasOpenedFirstNotice"
        :show="showFirstNoticeDialog"
        mode="first-notice"
        :initial-content="firstNoticeContent"
        :initial-locale="firstNoticeLocale"
        @update:show="onFirstNoticeDialogUpdate"
      />
      <PulseBarDrawer />
      <GlobalCommandPalette />
    </v-app>
  </v-locale-provider>
</template>

<style scoped>
.chat-main {
  padding-top: 0 !important;
}

.storage-unavailable-banner {
  position: fixed;
  top: calc(var(--astrbot-toolbar-height, 40px) + 8px);
  left: 50%;
  transform: translateX(-50%);
  z-index: 2400;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  max-width: min(560px, calc(100vw - 24px));
  padding: 6px 10px 6px 12px;
  border-radius: 999px;
  border: 1px solid rgba(var(--v-theme-warning), 0.35);
  background: rgba(var(--v-theme-surface), 0.94);
  color: rgb(var(--v-theme-on-surface));
  font-size: 12.5px;
  line-height: 1.4;
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.14);
  backdrop-filter: blur(10px);
}

.storage-unavailable-banner__icon {
  color: rgb(var(--v-theme-warning));
  flex-shrink: 0;
}

.storage-unavailable-banner__text {
  min-width: 0;
}

/* The header takes its own row in the flow, so the content area owns the remaining
   height and scrolls on its own instead of sliding under the header. */
:global(html),
:global(body) {
  height: 100%;
  overflow: hidden;
}

/* The shell is sized with dynamic viewport units: the mobile browsers' URL/toolbar
   area is excluded, so the bottom of the shell is never painted underneath it. */
:global(.v-application),
:global(.v-application__wrap) {
  height: 100dvh;
  min-height: 0;
  overflow: hidden;
}

:global(.v-main) {
  height: calc(100dvh - var(--astrbot-toolbar-height, 40px) - var(--astrbot-pulse-height, 24px)) !important;
  padding-top: 0 !important;
  padding-bottom: 0 !important;
  overflow: hidden !important;
  /* The document no longer scrolls; the content area does. Sticky offsets that were
     written for the document layout must be measured from the content area's own top. */
  --v-layout-top: 0px !important;
}

/* Keep the card frame fixed while its content scrolls inside the rounded edges. */
:global(.page-wrapper) {
  --astrbot-content-gap: 6px;
  height: calc(100dvh - var(--astrbot-toolbar-height, 40px) - var(--astrbot-pulse-height, 24px) - var(--astrbot-content-gap)) !important;
  width: calc(100% - var(--astrbot-content-gap));
  min-height: 0;
  margin: 0;
  padding: 0 !important;
  overflow: hidden;
  border-left: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  border-right: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  border-radius: 14px;
}

/* On small screens there is no permanent sidebar to separate from, so the
   card's edge treatments would only read as stray lines. */
@media (max-width: 959.98px) {
  :global(.page-wrapper) {
    --astrbot-content-gap: 0px;
    border-left: 0;
    border-right: 0;
    border-bottom: 0;
    border-radius: 0;
  }
}

/* Off macOS the card also carries the hairline under the toolbar, so the line
   follows the rounded corner instead of cutting across the notch. */
:global(html:not([data-astrbot-desktop-platform='macos']) .page-wrapper) {
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.1);
}

.page-content {
  height: 100%;
  width: 100%;
  padding: 10px 12px;
  overflow-x: hidden;
  overflow-y: auto;
  scrollbar-width: thin;
}

.page-content::-webkit-scrollbar {
  width: 7px;
  background: transparent;
}
.page-content::-webkit-scrollbar-thumb {
  background: rgba(128, 138, 160, 0.28);
  border-radius: 999px;
}

/* Chat, workspace and plugin pages manage their own internal scrolling. */
.page-content--locked {
  overflow: hidden;
}

/* macOS desktop vibrancy: the window material shows through wherever the UI stays
   transparent. Only the content area keeps an opaque background. */
:global(html) {
  --astrbot-chrome-bg: #DCE2EC;
  --astrbot-pulse-height: 24px;
}

:global(html .v-application.v-theme--PurpleThemeDark) {
  --astrbot-chrome-bg: #0A0B0E;
}

:global(html[data-astrbot-desktop-platform='macos']) {
  /* Bias the native window material toward white in light mode, black in dark mode.
     Mostly opaque so the chrome reads as light even when the material behind is dark. */
  --astrbot-vibrancy-tint: rgba(253, 252, 252, 0.92);
}

:global(html[data-astrbot-desktop-platform='macos'] .v-application.v-theme--PurpleThemeDark) {
  --astrbot-vibrancy-tint: rgba(26, 26, 26, 0.92);
}

/* Extend the sidebar surface behind every corner and the right/bottom gaps. */
:global(html:not([data-astrbot-desktop-platform='macos']) .v-main) {
  background: rgb(var(--v-theme-surface)) !important;
}

:global(html[data-astrbot-desktop-platform='macos']),
:global(html[data-astrbot-desktop-platform='macos'] body),
:global(html[data-astrbot-desktop-platform='macos'] .v-application),
:global(html[data-astrbot-desktop-platform='macos'] .v-application__wrap) {
  background: transparent !important;
}

/* Keep the macOS tint continuous behind the sidebar and the card gaps. */
:global(html[data-astrbot-desktop-platform='macos'] .v-main) {
  background: var(--astrbot-vibrancy-tint, transparent) !important;
}

/* Vuetify paints its own surface behind every list, which would sit on top of the
   translucent sidebar, so keep the navigation lists transparent on macOS. */
:global(html[data-astrbot-desktop-platform='macos'] .leftSidebar .v-list),
:global(html[data-astrbot-desktop-platform='macos'] .chat-sidebar .v-list) {
  background: transparent !important;
}
</style>
