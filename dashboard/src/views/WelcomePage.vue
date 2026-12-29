<template>
  <div class="welcome-page">
    <v-container fluid class="pa-0">
      <v-row class="px-4 py-3 pb-4">
        <v-col cols="12" class="welcome-hero">
          <div class="welcome-hero__copy">
            <div class="welcome-folio mono">{{ folioDateText }}</div>
            <h1 class="welcome-greeting mb-1">
              {{ greetingText }}
            </h1>
            <div
              class="welcome-status-ribbon"
              :class="{ 'is-pending': !onboardingResolved }"
              :aria-hidden="!onboardingResolved || undefined"
              :aria-label="tm('status.overviewLabel')"
            >
              <span
                class="welcome-status-item"
                :class="{ 'is-ok': providerStepState === 'completed' }"
              >
                <span class="welcome-status-dot" aria-hidden="true" />
                <span>{{ providerStepState === 'completed' ? tm('status.providerReady') : tm('status.providerPending') }}</span>
              </span>
              <span class="welcome-status-sep" aria-hidden="true">·</span>
              <span
                class="welcome-status-item"
                :class="{ 'is-ok': platformStepState === 'completed' }"
              >
                <span class="welcome-status-dot" aria-hidden="true" />
                <span>{{ platformStepState === 'completed' ? tm('status.platformReady') : tm('status.platformPending') }}</span>
              </span>
              <span class="welcome-status-sep" aria-hidden="true">·</span>
              <span class="welcome-status-item mono">
                <span>{{ tm('status.pluginsCount', { count: activePluginCount }) }}</span>
              </span>
            </div>
          </div>
          <div class="welcome-hero__controls">
            <button
              v-if="companionRoute"
              type="button"
              class="welcome-home-toggle"
              :class="{ 'is-active': defaultHomeIsCompanion }"
              :aria-pressed="defaultHomeIsCompanion"
              @click="toggleDefaultHome"
            >
              <span class="welcome-home-toggle__dot" aria-hidden="true" />
              <span>{{ tm('homeToggle.label') }}</span>
            </button>
          </div>
        </v-col>
      </v-row>

      <v-row class="px-4 mb-4">
        <v-col cols="12">
          <!-- Differentiated Portal Pair (Warm-Gold Observatory × Cool-Indigo Chat) -->
          <div
            class="welcome-portals"
            :class="{ 'is-single': !companionRoute }"
            :aria-label="tm('portals.ariaLabel')"
          >
            <router-link
              v-if="companionRoute"
              :to="companionRoute"
              class="welcome-portal welcome-portal--gold"
            >
              <img class="welcome-window" :src="night ? nightWindow : dawnWindow" alt="" />
              <span class="welcome-portal__head">
                <span class="welcome-portal__icon" aria-hidden="true"><Sparkles :size="18" /></span>
              </span>
              <span class="welcome-portal__body">
                <span class="welcome-portal__title">{{ tm('portals.observatory.title') }}</span>
                <span class="welcome-portal__desc">
                  {{ tm('portals.observatory.desc') }}
                </span>
              </span>
              <span class="welcome-portal__cta">
                <span>{{ tm('portals.observatory.cta') }}</span>
                <ArrowRight :size="14" />
              </span>
            </router-link>

            <section class="welcome-portal welcome-portal--indigo">
              <span class="welcome-portal__icon" aria-hidden="true"><MessageSquare :size="18" /></span>
              <span class="welcome-portal__body">
                <router-link class="welcome-portal__title" :to="recentChat ? { name: 'ChatDetail', params: { conversationId: recentChat } } : '/chat'">
                  {{ recentChat ? tm('portals.chat.continueTitle') : tm('portals.chat.startTitle') }}
                </router-link>
                <span class="welcome-portal__desc">{{ recentChat ? tm('portals.chat.continueDesc') : tm('portals.chat.startDesc') }}</span>
              </span>
              <router-link class="welcome-portal__cta new-chat" to="/chat">
                <span>{{ tm('portals.chat.newChatCta') }}</span><ArrowRight :size="14" />
              </router-link>
            </section>
          </div>

          <!-- Precision Machined Instrument Utility Rail -->
          <nav class="welcome-utility-rail" :aria-label="tm('utilities.ariaLabel')">
            <router-link to="/providers" class="welcome-util-item">
              <Box :size="15" class="welcome-util-icon" />
              <span>{{ tm('utilities.providers') }}</span>
            </router-link>
            <router-link to="/platforms" class="welcome-util-item">
              <Radio :size="15" class="welcome-util-icon" />
              <span>{{ tm('utilities.platforms') }}</span>
            </router-link>
            <router-link to="/extension" class="welcome-util-item">
              <Puzzle :size="15" class="welcome-util-icon" />
              <span>{{ tm('utilities.extensions') }}</span>
            </router-link>
            <router-link to="/config" class="welcome-util-item">
              <SlidersHorizontal :size="15" class="welcome-util-icon" />
              <span>{{ tm('utilities.config') }}</span>
            </router-link>
            <router-link to="/settings" class="welcome-util-item">
              <Settings :size="15" class="welcome-util-icon" />
              <span>{{ tm('utilities.settings') }}</span>
            </router-link>
          </nav>
        </v-col>
      </v-row>

      <v-row class="px-4">
        <v-col cols="12">
          <div v-if="!onboardingResolved" class="welcome-onboard-bar" :aria-busy="showOnboardLoading || undefined">
            <span v-if="showOnboardLoading" class="welcome-onboard-pill welcome-onboard-pill--loading">
              <span class="welcome-onboard-pill__label">{{ tm('onboard.checkingStatus') }}</span>
            </span>
          </div>

          <div v-else-if="allOnboardingDone && !onboardingExpanded" class="welcome-onboard-bar">
            <button
              type="button"
              class="welcome-onboard-pill"
              :aria-expanded="onboardingExpanded"
              @click="onboardingExpanded = true"
            >
              <Check :size="13" class="welcome-onboard-pill__check" />
              <span class="welcome-onboard-pill__label">{{ tm('onboard.readyBadge') }}</span>
              <span class="welcome-onboard-pill__count mono">{{ completedStepsCount }}/3</span>
              <span class="welcome-onboard-pill__sep" aria-hidden="true">·</span>
              <span class="welcome-onboard-pill__action">{{ tm('onboard.expandGuide') }}</span>
            </button>
          </div>

          <v-card v-else class="welcome-card pa-6" elevation="0">
            <div class="d-flex align-center justify-space-between flex-wrap ga-2 mb-4">
              <div class="text-h3 font-weight-bold">
                {{ tm('onboard.title') }}
              </div>
              <button
                v-if="allOnboardingDone"
                type="button"
                class="welcome-onboard-collapse"
                @click="onboardingExpanded = false"
              >
                {{ tm('onboard.collapseGuide') }}
              </button>
            </div>

            <div class="welcome-timeline welcome-steps">
              <div class="welcome-step">
                <div class="welcome-step-head">
                  <span class="welcome-step-dot" :class="{ 'is-done': providerStepState === 'completed' }">1</span>
                  <span class="welcome-step-line" aria-hidden="true" />
                </div>
                <div class="welcome-step-title text-h6 font-weight-bold mb-1">{{ tm('onboard.step1Title') }}</div>
                <p class="welcome-step-desc text-body-2 text-medium-emphasis mb-3">{{ tm('onboard.step1Desc') }}</p>
                <div class="welcome-step-foot d-flex align-center">
                  <v-btn color="primary" variant="flat" rounded="lg" class="px-6" @click="openProviderDialog">
                    {{ tm('onboard.configure') }}
                  </v-btn>
                  <div v-if="providerStepState === 'completed'"
                    class="text-success d-flex align-center text-body-2 font-weight-medium ml-3">
                    {{ tm('onboard.completed') }}
                  </div>
                </div>
              </div>

              <div class="welcome-step">
                <div class="welcome-step-head">
                  <span class="welcome-step-dot" :class="{ 'is-done': platformStepState === 'completed' }">2</span>
                  <span class="welcome-step-line" aria-hidden="true" />
                </div>
                <div class="welcome-step-title text-h6 font-weight-bold mb-1">{{ tm('onboard.step2Title') }}</div>
                <p class="welcome-step-desc text-body-2 text-medium-emphasis mb-3">{{ tm('onboard.step2Desc') }}</p>
                <div class="welcome-step-foot d-flex align-center">
                  <v-btn color="primary" variant="flat" rounded="lg" class="px-6" :loading="loadingPlatformDialog"
                    @click="openPlatformDialog">
                    {{ tm('onboard.configure') }}
                  </v-btn>
                  <div v-if="platformStepState === 'completed'"
                    class="text-success d-flex align-center text-body-2 font-weight-medium ml-3">
                    {{ tm('onboard.completed') }}
                  </div>
                </div>
              </div>

              <div class="welcome-step">
                <div class="welcome-step-head">
                  <span class="welcome-step-dot" :class="{ 'is-done': computerAccessStepState === 'completed' }">3</span>
                </div>
                <div class="welcome-step-title d-flex align-center mb-1">
                  <div class="text-h6 font-weight-bold">{{ tm('onboard.step3Title') }}</div>
                  <v-btn
                    icon
                    variant="text"
                    density="compact"
                    size="x-small"
                    class="welcome-help-btn ml-1"
                    @click="showComputerAccessHelpDialog = true"
                  >
                    <span class="text-caption font-weight-bold">?</span>
                  </v-btn>
                </div>
                <p class="welcome-step-desc text-body-2 text-medium-emphasis mb-3">{{ tm('onboard.step3Desc') }}</p>
                <div class="welcome-step-foot">
                  <v-select
                    v-model="computerAccessRuntime"
                    :items="computerAccessOptions"
                    item-title="title"
                    item-value="value"
                    :aria-label="tm('onboard.step3SelectLabel')"
                    :loading="savingComputerAccess"
                    :disabled="savingComputerAccess"
                    hide-details
                    density="compact"
                    variant="outlined"
                    class="computer-access-select"
                  />
                </div>
              </div>
            </div>
          </v-card>

        </v-col>
      </v-row>

      <v-row class="px-4 mt-6">
        <v-col cols="12">
          <footer class="welcome-colophon" :aria-label="tm('resources.title')">
            <span class="welcome-colophon__label mono">{{ tm('resources.title') }}</span>
            <nav class="welcome-colophon__links">
              <a
                href="https://github.com/AstrBotDevs/AstrBot/"
                target="_blank"
                rel="noopener noreferrer"
                class="welcome-colophon__link"
              >
                <span>GitHub</span>
                <ArrowUpRight :size="12" />
              </a>
              <span class="welcome-colophon__sep" aria-hidden="true">·</span>
              <a
                href="https://docs.astrbot.app"
                target="_blank"
                rel="noopener noreferrer"
                class="welcome-colophon__link"
              >
                <span>{{ tm('resources.docsTitle') }}</span>
                <ArrowUpRight :size="12" />
              </a>
              <span class="welcome-colophon__sep" aria-hidden="true">·</span>
              <a
                href="https://afdian.com/a/astrbot_team"
                target="_blank"
                rel="noopener noreferrer"
                class="welcome-colophon__link"
              >
                <span>{{ tm('resources.afdianTitle') }}</span>
                <ArrowUpRight :size="12" />
              </a>
            </nav>
          </footer>
        </v-col>
      </v-row>

      <v-row v-if="showAnnouncement" class="px-4 mb-4">
        <v-col cols="12">
          <v-card class="welcome-card pa-6" elevation="0">
            <div class="mb-4 text-h3 font-weight-bold">
              {{ tm('announcement.title') }}
            </div>
            <LazyMarkdownRender
              :content="welcomeAnnouncement"
              :is-dark="customizer.isDark"
              :typewriter="false"
              class="welcome-announcement-markdown"
            />
          </v-card>
        </v-col>
      </v-row>
    </v-container>

    <AddNewPlatform v-if="hasOpenedPlatformDialog" v-model:show="showAddPlatformDialog" :metadata="platformMetadata" :config_data="platformConfigData"
      @refresh-config="loadPlatformConfigBase" />
    <ProviderConfigDialog v-if="hasOpenedProviderDialog" v-model="showProviderDialog" />
    <v-dialog v-model="showComputerAccessHelpDialog" max-width="640">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{ tm('onboard.step3HelpTitle') }}
        </v-card-title>
        <v-card-text>
          <ol class="computer-access-help-list">
            <li>{{ tm('onboard.step3HelpItem1') }}</li>
            <li>{{ tm('onboard.step3HelpItem2') }}</li>
            <li>{{ tm('onboard.step3HelpItem3') }}</li>
          </ol>
        </v-card-text>
        <v-card-actions class="px-6 pb-4">
          <v-spacer />
          <v-btn color="primary" variant="text" @click="showComputerAccessHelpDialog = false">
            {{ tm('onboard.step3HelpClose') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, defineAsyncComponent, ref, watch, onMounted, onBeforeUnmount } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import axios from 'axios';
import {
  ArrowRight,
  ArrowUpRight,
  Box,
  Check,
  MessageSquare,
  Puzzle,
  Radio,
  Settings,
  SlidersHorizontal,
  Sparkles,
} from '@lucide/vue';
import dawnWindow from '../../../companion-ui/public/scenes/atelier-hero-dawn.webp';
import nightWindow from '../../../companion-ui/public/scenes/atelier-hero-nocturne.webp';
import { chatApi, configProfileApi, providerApi, systemConfigApi } from '@/api/v1';
import { pluginSidebarState } from '@/composables/usePluginSidebarItems';
import { useDelayedLoading } from '@/utils/livingMotion';
import { useCustomizerStore } from '@/stores/customizer';
import { useI18n, useModuleI18n } from '@/i18n/composables';
import { useToast } from '@/utils/toast';

const loadAddNewPlatform = () => import('@/components/platform/AddNewPlatform.vue');
const loadProviderConfigDialog = () => import('@/components/chat/ProviderConfigDialog.vue');
const AddNewPlatform = defineAsyncComponent(loadAddNewPlatform);
const ProviderConfigDialog = defineAsyncComponent(loadProviderConfigDialog);
const LazyMarkdownRender = defineAsyncComponent(
  () => import('@/components/shared/LazyMarkdownRender.vue'),
);

type StepState = 'pending' | 'completed' | 'skipped';
type ComputerAccessRuntime = 'local' | 'none';

const DEFAULT_HOME_KEY = 'astrbot:default_home';
const HOME_REDIRECTED_KEY = 'astrbot:home_redirected';

const route = useRoute();
const router = useRouter();
const customizer = useCustomizerStore();
const { tm } = useModuleI18n('features/welcome');
const { locale } = useI18n();
const { success: showSuccess, error: showError } = useToast();

function safeReadDefaultHome(): boolean {
  if (typeof window === 'undefined') return false;
  try {
    return localStorage.getItem(DEFAULT_HOME_KEY) === 'companion';
  } catch {
    return false;
  }
}

const defaultHomeIsCompanion = ref(safeReadDefaultHome());

const companionRoute = computed(() => {
  const plugin = pluginSidebarState.plugins.find(
    (entry) =>
      entry.name === 'astrbot_plugin_cat_companion' &&
      entry.activated &&
      Array.isArray(entry.pages) &&
      entry.pages.length > 0,
  );
  if (!plugin) return '';
  const page = plugin.pages.includes('companion') ? 'companion' : plugin.pages[0];
  return `/plugin-view/${encodeURIComponent(plugin.name)}/${encodeURIComponent(page)}`;
});

function toggleDefaultHome() {
  const next = !defaultHomeIsCompanion.value;
  defaultHomeIsCompanion.value = next;
  if (typeof window !== 'undefined') {
    try {
      localStorage.setItem(DEFAULT_HOME_KEY, next ? 'companion' : 'welcome');
    } catch {
      // Ignore storage restrictions.
    }
  }
  showSuccess(next ? tm('homeToggle.enabledToast') : tm('homeToggle.disabledToast'));
}

const activePluginCount = computed(() =>
  pluginSidebarState.plugins.filter((entry) => entry.activated).length,
);

function maybeRedirectToCompanion() {
  if (typeof window === 'undefined') return;
  if (route.path !== '/' && route.path !== '/welcome') return;
  if (!defaultHomeIsCompanion.value || !companionRoute.value) return;
  if (Object.keys(route.query || {}).length > 0) return;
  if (route.hash && route.hash.trim()) return;
  try {
    if (sessionStorage.getItem(HOME_REDIRECTED_KEY) === '1') return;
    sessionStorage.setItem(HOME_REDIRECTED_KEY, '1');
  } catch {
    return;
  }
  void router.replace(companionRoute.value);
}

watch(companionRoute, maybeRedirectToCompanion, { immediate: true });

const showAddPlatformDialog = ref(false);
const hasOpenedPlatformDialog = ref(false);
const showProviderDialog = ref(false);
const hasOpenedProviderDialog = ref(false);
const showComputerAccessHelpDialog = ref(false);
const loadingPlatformDialog = ref(false);
const loadingProviderDialog = ref(false);
let syncingProviderClose = false;

const platformMetadata = ref<Record<string, any>>({});
const platformConfigData = ref<Record<string, any>>({});
const platformCountBeforeOpen = ref(0);
const providerCountBeforeOpen = ref(0);

const platformStepState = ref<StepState>('pending');
const providerStepState = ref<StepState>('pending');
const computerAccessStepState = ref<StepState>('pending');
const computerAccessRuntime = ref<ComputerAccessRuntime>('none');
const savedComputerAccessRuntime = ref<ComputerAccessRuntime>('none');
const savingComputerAccess = ref(false);
const welcomeAnnouncementRaw = ref<unknown>(null);
const onboardingExpanded = ref(false);
const onboardingResolved = ref(false);
const showOnboardLoading = useDelayedLoading(() => !onboardingResolved.value);

const completedStepsCount = computed(() =>
  [providerStepState.value, platformStepState.value, computerAccessStepState.value].filter(
    (state) => state === 'completed',
  ).length,
);
const allOnboardingDone = computed(() => completedStepsCount.value === 3);

const recentChat = ref('');
const nowTick = ref(new Date());
const night = computed(() => nowTick.value.getHours() < 5 || nowTick.value.getHours() >= 19);
let clockTimer: ReturnType<typeof setTimeout> | undefined;
function syncFolioClock() {
  if (clockTimer) clearTimeout(clockTimer);
  nowTick.value = new Date();
  clockTimer = setTimeout(syncFolioClock, 60_000 - (Date.now() % 60_000));
}
const folioDateText = computed(() => {
  const d = nowTick.value;
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  try {
    const weekday = new Intl.DateTimeFormat(locale.value, {
      weekday: 'short',
    }).format(d);
    const datePart = new Intl.DateTimeFormat(locale.value, {
      month: 'short',
      day: 'numeric',
    }).format(d);
    return `${weekday} · ${datePart} · ${hh}:${mm}`;
  } catch {
    return `${d.getMonth() + 1}/${d.getDate()} · ${hh}:${mm}`;
  }
});

function resolveWelcomeAnnouncement(raw: unknown, currentLocale: string) {
  if (typeof raw === 'string') {
    return raw.trim();
  }

  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return '';
  }

  const localeMap = raw as Record<string, unknown>;
  const normalized = currentLocale.replace('-', '_');
  const preferredKeys =
    normalized.startsWith('zh')
      ? [normalized, 'zh_CN', 'zh-CN', 'zh', 'en_US', 'en-US', 'en']
      : [normalized, 'en_US', 'en-US', 'en', 'zh_CN', 'zh-CN', 'zh'];

  for (const key of preferredKeys) {
    const value = localeMap[key];
    if (typeof value === 'string' && value.trim().length > 0) {
      return value.trim();
    }
  }

  return '';
}

const welcomeAnnouncement = computed(() =>
  resolveWelcomeAnnouncement(welcomeAnnouncementRaw.value, locale.value)
);
const showAnnouncement = computed(() => welcomeAnnouncement.value.length > 0);

const springFestivalDates: Record<number, string> = {
  2025: '01-29',
  2026: '02-17',
  2027: '02-06',
  2028: '01-26',
  2029: '02-13',
  2030: '02-03'
}

function isSpringFestival() {
  const now = new Date();
  const year = now.getFullYear();
  const dateStr = springFestivalDates[year];

  if (!dateStr) return false;

  const [month, day] = dateStr.split('-').map(Number);
  const festivalDate = new Date(year, month - 1, day);

  const start = new Date(festivalDate);
  start.setDate(festivalDate.getDate() - 5);

  const end = new Date(festivalDate);
  end.setDate(festivalDate.getDate() + 5);

  // start of day for comparison
  const nowTime = now.setHours(0, 0, 0, 0);
  const startTime = start.setHours(0, 0, 0, 0);
  const endTime = end.setHours(0, 0, 0, 0);

  return nowTime >= startTime && nowTime <= endTime;
}

const greetingText = computed(() => {
  if (isSpringFestival()) {
    return tm('greeting.newYear');
  }
  const hour = nowTick.value.getHours();
  if (hour < 12) return tm('greeting.morning');
  if (hour < 18) return tm('greeting.afternoon');
  return tm('greeting.evening');
});

async function loadPlatformConfigBase() {
  const res = await systemConfigApi.runtime();
  const payload = (res.data.data || {}) as any;
  platformMetadata.value = payload.metadata || {};
  platformConfigData.value = payload.config || {};
}

async function fetchDefaultConfig() {
  const res = await configProfileApi.get('default');
  return (res.data?.data as any)?.config || {};
}

function getChatProvidersFromTemplatePayload(payload: any) {
  const providers = payload?.providers || [];
  const sources = payload?.provider_sources || [];
  const sourceMap = new Map();
  sources.forEach((s: any) => sourceMap.set(s.id, s.provider_type));

  return providers.filter((provider: any) => {
    if (provider.provider_type) {
      return provider.provider_type === 'chat_completion';
    }
    if (provider.provider_source_id) {
      const type = sourceMap.get(provider.provider_source_id);
      if (type === 'chat_completion') return true;
    }
    return String(provider.type || '').includes('chat_completion');
  });
}

async function fetchChatProviders() {
  const response = await providerApi.schema();
  if (response.data.status !== 'ok') {
    throw new Error(response.data.message || tm('onboard.providerLoadFailed'));
  }
  return getChatProvidersFromTemplatePayload(response.data.data);
}

function pickDefaultProviderId(providers: any[]) {
  if (!providers.length) return '';
  const enabledProvider = providers.find((provider) => provider.enable !== false);
  return (enabledProvider || providers[0]).id || '';
}

async function syncDefaultConfigProviderIfNeeded() {
  const providers = await fetchChatProviders();
  if (!providers.length) return;

  const targetProviderId = pickDefaultProviderId(providers);
  if (!targetProviderId) return;

  const configData = await fetchDefaultConfig();
  if (configData?.agent_runner?.runner_type !== 'local') {
    return;
  }
  const modelConfig = configData.agent_runner.config?.model;
  if (!modelConfig) return;

  if (modelConfig.provider_id === targetProviderId) return;

  modelConfig.provider_id = targetProviderId;

  const updateRes = await configProfileApi.update('default', configData);
  if (updateRes.data.status !== 'ok') {
    throw new Error(updateRes.data.message || tm('onboard.providerUpdateFailed'));
  }

  showSuccess(tm('onboard.providerDefaultUpdated', { id: targetProviderId }));
}

function normalizeComputerAccessRuntime(runtime: unknown): ComputerAccessRuntime {
  return runtime === 'local' || runtime === 'sandbox' ? 'local' : 'none';
}

function syncComputerAccessRuntime(configData: any) {
  const providerSettings = configData?.provider_settings || {};
  const currentRuntime = providerSettings?.computer_use_runtime;
  const normalizedRuntime = normalizeComputerAccessRuntime(currentRuntime);

  computerAccessRuntime.value = normalizedRuntime;
  savedComputerAccessRuntime.value = normalizedRuntime;
  computerAccessStepState.value =
    currentRuntime === 'local' || currentRuntime === 'none' || currentRuntime === 'sandbox'
      ? 'completed'
      : 'pending';
}

const computerAccessOptions = computed(() => [
  { title: tm('onboard.step3Allow'), value: 'local' },
  { title: tm('onboard.step3Deny'), value: 'none' }
]);

async function saveComputerAccessRuntime() {
  savingComputerAccess.value = true;
  try {
    const configData = await fetchDefaultConfig();
    if (!configData.provider_settings) {
      configData.provider_settings = {};
    }

    configData.provider_settings.computer_use_runtime = computerAccessRuntime.value;

    const updateRes = await configProfileApi.update('default', configData);
    if (updateRes.data.status !== 'ok') {
      throw new Error(updateRes.data.message || tm('onboard.computerAccessUpdateFailed'));
    }

    savedComputerAccessRuntime.value = computerAccessRuntime.value;
    computerAccessStepState.value = 'completed';
    showSuccess(
      tm(
        computerAccessRuntime.value === 'local'
          ? 'onboard.computerAccessAllowed'
          : 'onboard.computerAccessDenied'
      )
    );
  } catch (err: any) {
    showError(err?.response?.data?.message || err?.message || tm('onboard.computerAccessUpdateFailed'));
  } finally {
    savingComputerAccess.value = false;
  }
}

let announcementAbort: AbortController | null = null;

async function loadWelcomeAnnouncement() {
  announcementAbort?.abort();
  const controller = new AbortController();
  announcementAbort = controller;
  try {
    const res = await axios.get('https://cloud.astrbot.app/api/v1/announcement', {
      timeout: 3500,
      signal: controller.signal,
    });
    if (controller.signal.aborted) return;
    welcomeAnnouncementRaw.value = res?.data?.data?.notice?.welcome_page ?? null;
  } catch {
    // Offline or unreachable announcement endpoint should fail silently without console spam.
    if (!controller.signal.aborted) {
      welcomeAnnouncementRaw.value = null;
    }
  } finally {
    if (announcementAbort === controller) {
      announcementAbort = null;
    }
  }
}

onMounted(async () => {
  syncFolioClock();
  void loadWelcomeAnnouncement();
  void chatApi.listSessions({ page: 1, page_size: 1 }).then(({ data }) => {
    const id = data?.data?.sessions?.[0]?.session_id;
    if (typeof id === 'string' && id) recentChat.value = id;
  }).catch(() => { recentChat.value = ''; });

  await Promise.allSettled([
    (async () => {
      await loadPlatformConfigBase();
      if ((platformConfigData.value.platform || []).length > 0) {
        platformStepState.value = 'completed';
      }
    })().catch((e) => console.error(e)),
    (async () => {
      const providers = await fetchChatProviders();
      if (providers.length > 0) {
        providerStepState.value = 'completed';
      }
    })().catch((e) => console.error(e)),
    (async () => {
      const defaultConfig = await fetchDefaultConfig();
      syncComputerAccessRuntime(defaultConfig);
    })().catch((e) => console.error(e)),
  ]);
  onboardingResolved.value = true;
});

onBeforeUnmount(() => {
  if (clockTimer) clearTimeout(clockTimer);
  announcementAbort?.abort();
  announcementAbort = null;
});

async function openPlatformDialog() {
  if (loadingPlatformDialog.value) return;
  loadingPlatformDialog.value = true;
  try {
    await Promise.all([loadPlatformConfigBase(), loadAddNewPlatform()]);
    platformCountBeforeOpen.value = (platformConfigData.value.platform || []).length;
    hasOpenedPlatformDialog.value = true;
    showAddPlatformDialog.value = true;
  } catch (err: any) {
    showError(err?.response?.data?.message || err?.message || tm('onboard.platformLoadFailed'));
  } finally {
    loadingPlatformDialog.value = false;
  }
}

async function openProviderDialog() {
  if (loadingProviderDialog.value) return;
  loadingProviderDialog.value = true;
  try {
    const [providers] = await Promise.all([
      fetchChatProviders(),
      loadProviderConfigDialog(),
    ]);
    providerCountBeforeOpen.value = providers.length;
    hasOpenedProviderDialog.value = true;
    showProviderDialog.value = true;
  } catch (err: any) {
    showError(err?.response?.data?.message || err?.message || tm('onboard.providerLoadFailed'));
  } finally {
    loadingProviderDialog.value = false;
  }
}

watch(showAddPlatformDialog, async (visible, wasVisible) => {
  if (!wasVisible || visible) return;
  try {
    await loadPlatformConfigBase();
    const newCount = (platformConfigData.value.platform || []).length;
    if (newCount > platformCountBeforeOpen.value) {
      platformStepState.value = 'completed';
    }
  } catch (err: any) {
    showError(err?.response?.data?.message || err?.message || tm('onboard.platformLoadFailed'));
  }
});

watch(showProviderDialog, async (visible, wasVisible) => {
  if (!wasVisible || visible || syncingProviderClose) return;
  syncingProviderClose = true;
  try {
    const providers = await fetchChatProviders();
    if (providers.length > providerCountBeforeOpen.value) {
      providerStepState.value = 'completed';
      await syncDefaultConfigProviderIfNeeded();
    }
  } catch (err: any) {
    showError(err?.response?.data?.message || err?.message || tm('onboard.providerUpdateFailed'));
  } finally {
    syncingProviderClose = false;
  }
});

watch(computerAccessRuntime, async (value, oldValue) => {
  if (value === oldValue) return;
  if (value === savedComputerAccessRuntime.value) return;
  if (savingComputerAccess.value) return;

  try {
    await saveComputerAccessRuntime();
  } catch {
    computerAccessRuntime.value = savedComputerAccessRuntime.value;
  }
});
</script>

<style scoped>
.welcome-page {
  max-width: 1312px;
  margin: 0 auto;
  padding: clamp(8px, 3vh, 38px) clamp(0px, 2vw, 30px);
}

.welcome-hero {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 16px;
  animation: welcome-rise 180ms ease-out both;
}

@keyframes welcome-rise {
  from {
    opacity: 0;
    transform: translateY(10px);
  }
  to {
    opacity: 1;
    transform: none;
  }
}

.welcome-hero__copy {
  min-width: 0;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
}

.welcome-folio {
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 12px;
  letter-spacing: 0.14em;
  color: var(--obs-muted, rgba(128, 138, 160, 0.78));
  font-variant-numeric: tabular-nums;
}

.welcome-greeting {
  margin: 0;
  font-family: var(--obs-serif, Georgia, serif);
  font-size: clamp(28px, 3.2vw, 42px);
  font-weight: 500;
  line-height: 1.18;
  letter-spacing: -0.025em;
  color: var(--obs-ink, inherit);
}

.welcome-status-ribbon {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 10px;
  font-size: 12px;
  color: var(--obs-muted, rgba(128, 138, 160, 0.8));
  transition: opacity var(--dur-fast, 150ms) var(--ease-out, cubic-bezier(0.2, 0, 0, 1));
}
.welcome-status-ribbon.is-pending {
  opacity: 0;
  pointer-events: none;
}

.welcome-status-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--obs-ink-2, inherit);
}

.welcome-status-item.mono {
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
}

.welcome-status-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--obs-muted, rgba(128, 138, 160, 0.55));
}

.welcome-status-item.is-ok .welcome-status-dot {
  background: var(--obs-ok, #0F8241);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--obs-ok, #0F8241) 16%, transparent);
}

.welcome-status-sep {
  opacity: 0.4;
}

.welcome-presence-note {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--obs-gold, #9A5B14);
  font-size: 12px;
  cursor: pointer;
  transition: opacity 160ms cubic-bezier(0.2, 0, 0, 1);
}

.welcome-presence-note:hover {
  opacity: 0.82;
}

.welcome-presence-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--obs-ok, #0F8241);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--obs-ok, #0F8241) 18%, transparent);
}

.welcome-hero__controls {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.welcome-home-toggle,
.welcome-cmd-trigger {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 34px;
  padding: 0 12px;
  border-radius: 9px;
  border: 1px solid var(--obs-edge, rgba(128, 138, 160, 0.22));
  background: var(--obs-surface, rgba(128, 138, 160, 0.08));
  color: var(--obs-ink-2, inherit);
  font-size: 12.5px;
  font-weight: 560;
  cursor: pointer;
  transition: border-color 160ms cubic-bezier(0.2, 0, 0, 1), background-color 160ms cubic-bezier(0.2, 0, 0, 1), color 160ms cubic-bezier(0.2, 0, 0, 1), transform 140ms cubic-bezier(0.2, 0, 0, 1);
}

.welcome-home-toggle:active,
.welcome-cmd-trigger:active {
  transform: scale(0.96);
}

.welcome-home-toggle:hover,
.welcome-cmd-trigger:hover {
  border-color: var(--obs-edge-strong, rgba(128, 138, 160, 0.35));
  background: var(--obs-raised, rgba(128, 138, 160, 0.14));
  color: var(--obs-ink, inherit);
}

.welcome-home-toggle:focus-visible,
.welcome-cmd-trigger:focus-visible,
.welcome-portal:focus-visible,
.welcome-util-item:focus-visible,
.welcome-onboard-pill:focus-visible,
.welcome-onboard-collapse:focus-visible,
.welcome-presence-note:focus-visible,
.welcome-colophon__link:focus-visible {
  outline: 1.5px solid var(--obs-indigo, #3F4BD8);
  outline-offset: 2px;
}

.welcome-home-toggle__dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--obs-muted, rgba(128, 138, 160, 0.6));
  transition: background-color 160ms cubic-bezier(0.2, 0, 0, 1), box-shadow 160ms cubic-bezier(0.2, 0, 0, 1);
}

.welcome-home-toggle.is-active {
  border-color: color-mix(in srgb, var(--obs-gold, #9A5B14) 45%, var(--obs-edge));
  background: var(--obs-gold-soft, rgba(154, 91, 20, 0.11));
  color: var(--obs-gold, #9A5B14);
}

.welcome-home-toggle.is-active .welcome-home-toggle__dot {
  background: var(--obs-gold, #9A5B14);
  box-shadow: 0 0 0 3px var(--obs-gold-soft, rgba(154, 91, 20, 0.14));
}

.welcome-cmd-trigger kbd,
.welcome-util-item kbd {
  padding: 2px 5px;
  border-radius: 5px;
  border: 1px solid var(--obs-edge, rgba(128, 138, 160, 0.22));
  background: var(--obs-well, rgba(128, 138, 160, 0.1));
  color: var(--obs-muted, inherit);
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10px;
  line-height: 1.2;
  white-space: nowrap;
}

/* Differentiated Portal Pair: Warm-Gold Sanctuary × Cool-Indigo Conversation */
.welcome-portals {
  display: grid;
  grid-template-columns: minmax(0, 1.65fr) minmax(0, 1fr);
  gap: 14px;
  align-items: stretch;
}

.welcome-portals.is-single {
  grid-template-columns: 1fr;
}

.welcome-portal {
  position: relative;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 18px;
  min-width: 0;
  min-height: clamp(216px, 26vh, 310px);
  padding: 22px 24px;
  border-radius: 16px;
  border: 1px solid var(--obs-edge-strong, rgba(128, 138, 160, 0.28));
  background: var(--obs-surface, rgba(128, 138, 160, 0.06));
  box-shadow: var(--obs-contact, none);
  color: var(--obs-ink, inherit);
  text-decoration: none;
  overflow: hidden;
  transition:
    border-color 180ms cubic-bezier(0.2, 0, 0, 1),
    background-color 180ms cubic-bezier(0.2, 0, 0, 1),
    box-shadow 220ms cubic-bezier(0.16, 1, 0.3, 1),
    transform 180ms cubic-bezier(0.2, 0, 0, 1);
  animation: welcome-rise 180ms ease-out both;
}

.welcome-portal:nth-child(2) {
  animation-delay: 120ms;
}

.welcome-portal--gold {
  --portal-accent: var(--obs-gold);
  --portal-soft: var(--obs-gold-soft);
  isolation: isolate;
  background: var(--obs-surface);
}
.welcome-window {
  position: absolute;
  z-index: -1;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  object-position: right 40%;
  mask-image: linear-gradient(to right, transparent 0%, rgba(0,0,0,.04) 46%, black 81%);
}
.welcome-portal--gold .welcome-portal__desc { max-width: 55%; white-space: normal; }
.welcome-portal--indigo a { text-decoration: none; width: fit-content; }
.welcome-portal--indigo .welcome-portal__title::after { content: ''; position: absolute; inset: 0; }
.new-chat { position: relative; z-index: 1; }
.new-chat:hover { text-decoration: underline; }
.welcome-portal--indigo {
  --portal-accent: var(--obs-indigo, #3F4BD8);
  --portal-soft: var(--obs-indigo-soft, rgba(63, 75, 216, 0.1));
  background:
    radial-gradient(circle at 96% 8%, color-mix(in srgb, var(--obs-indigo, #3F4BD8) 10%, transparent), transparent 54%),
    var(--obs-surface, rgba(128, 138, 160, 0.06));
}

.welcome-portal:hover {
  border-color: color-mix(in srgb, var(--portal-accent) 48%, var(--obs-edge-strong));
}

.welcome-portal__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.welcome-portal__icon {
  width: 32px;
  height: 32px;
  border-radius: 9px;
  display: grid;
  place-items: center;
  color: var(--portal-accent);
  background: var(--portal-soft);
}

.welcome-portal__body {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}

.welcome-portal__title {
  font-family: var(--obs-serif, Georgia, serif);
  font-size: clamp(22px, 2.2vw, 30px);
  font-weight: 500;
  line-height: 1.18;
  letter-spacing: -0.02em;
  color: var(--obs-ink, inherit);
}

.welcome-portal__desc {
  font-size: 13px;
  line-height: 1.48;
  color: var(--obs-ink-2, inherit);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.welcome-portal__cta {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--portal-accent);
  transition: gap 180ms cubic-bezier(0.2, 0, 0, 1);
}

.welcome-portal:hover .welcome-portal__cta {
  gap: 10px;
}

/* Precision Machined Instrument Utility Rail */
.welcome-utility-rail {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 12px;
  padding: 6px;
  border-radius: 12px;
  border: 1px solid var(--obs-edge, rgba(128, 138, 160, 0.22));
  background: var(--obs-well, rgba(128, 138, 160, 0.05));
  animation: welcome-rise 180ms ease-out both;
}

.welcome-util-item {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  height: 32px;
  padding: 0 11px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--obs-ink-2, inherit);
  font-size: 12.5px;
  font-weight: 540;
  text-decoration: none;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background-color 150ms cubic-bezier(0.2, 0, 0, 1),
    color 150ms cubic-bezier(0.2, 0, 0, 1),
    transform 130ms cubic-bezier(0.2, 0, 0, 1);
}

.welcome-util-item:hover {
  background: var(--obs-hover, rgba(128, 138, 160, 0.1));
  color: var(--obs-ink, inherit);
}

.welcome-util-item:active {
  transform: scale(0.96);
}

.welcome-util-icon {
  color: var(--obs-muted, rgba(128, 138, 160, 0.8));
  flex-shrink: 0;
  transition: color 150ms cubic-bezier(0.2, 0, 0, 1);
}

.welcome-util-item:hover .welcome-util-icon {
  color: var(--obs-ink, inherit);
}

/* Auto-collapsed 3/3 onboarding pill */
.welcome-onboard-bar {
  display: flex;
  align-items: center;
}

.welcome-onboard-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  height: 32px;
  padding: 0 13px;
  border-radius: 999px;
  border: 1px solid var(--obs-edge, rgba(128, 138, 160, 0.22));
  background: var(--obs-surface, rgba(128, 138, 160, 0.05));
  color: var(--obs-ink-2, inherit);
  font-size: 12px;
  cursor: pointer;
  transition: border-color 160ms cubic-bezier(0.2, 0, 0, 1), background-color 160ms cubic-bezier(0.2, 0, 0, 1), color 160ms cubic-bezier(0.2, 0, 0, 1);
}

.welcome-onboard-pill:hover {
  border-color: var(--obs-edge-strong, rgba(128, 138, 160, 0.35));
  background: var(--obs-raised, rgba(128, 138, 160, 0.1));
  color: var(--obs-ink, inherit);
}

.welcome-onboard-pill__check {
  color: var(--obs-ok, #0F8241);
}

.welcome-onboard-pill__count {
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--obs-muted, inherit);
}

.welcome-onboard-pill__sep {
  opacity: 0.45;
}

.welcome-onboard-pill__action {
  color: var(--obs-muted, inherit);
}

.welcome-onboard-collapse {
  border: 0;
  background: transparent;
  color: var(--obs-muted, inherit);
  font-size: 12px;
  cursor: pointer;
  padding: 4px 8px;
  border-radius: 6px;
}

.welcome-onboard-collapse:hover {
  background: var(--obs-hover, rgba(128, 138, 160, 0.08));
  color: var(--obs-ink, inherit);
}

/* Hairline colophon footer */
.welcome-colophon {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 20px;
  padding-top: 14px;
  border-top: 1px solid var(--obs-edge, rgba(128, 138, 160, 0.22));
  font-size: 12px;
  color: var(--obs-muted, rgba(128, 138, 160, 0.78));
}

.welcome-colophon__label {
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10.5px;
  letter-spacing: 0.14em;
  text-transform: uppercase;
}

.welcome-colophon__links {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}

.welcome-colophon__link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--obs-ink-2, inherit);
  text-decoration: none;
  transition: color 160ms cubic-bezier(0.2, 0, 0, 1);
}

.welcome-colophon__link:hover {
  color: var(--obs-ink, inherit);
}

.welcome-colophon__sep {
  opacity: 0.4;
}

@media (max-width: 759px) {
  .welcome-portals {
    grid-template-columns: 1fr;
  }
  .welcome-portal {
    min-height: 140px;
  }
}

.welcome-card {
  border-radius: 14px;
  border: 1px solid var(--obs-edge, rgba(128, 138, 160, 0.22));
}

.welcome-announcement-markdown {
  line-height: 1.7;
}

.welcome-steps {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 24px;
  align-items: stretch;
}
.welcome-step {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.welcome-step-head {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
}
.welcome-step-dot {
  flex: 0 0 26px;
  width: 26px;
  height: 26px;
  aspect-ratio: 1;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 12px;
  font-weight: 700;
  color: #FFFFFF;
  background: rgb(var(--v-theme-primary));
}
.welcome-step-dot.is-done {
  background: rgb(var(--v-theme-success));
}
.welcome-step-line {
  flex: 1;
  height: 1px;
  background: var(--obs-edge-strong, rgba(128, 138, 160, 0.25));
}
.welcome-step-title {
  min-height: 28px;
  display: flex;
  align-items: center;
}
.welcome-help-btn {
  width: 22px;
  height: 22px;
  min-width: 22px;
}
.welcome-step-desc {
  flex: 1;
}
.welcome-step-foot {
  margin-top: auto;
  min-height: 40px;
  display: flex;
  align-items: center;
}
@media (max-width: 959px) {
  .welcome-steps {
    grid-template-columns: 1fr;
    gap: 20px;
  }
  .welcome-step-line { display: none; }
}

.computer-access-select {
  width: 100%;
  max-width: 240px;
  min-width: 0;
}

.computer-access-help-list {
  margin: 0;
  padding-left: 1.25rem;
}

@media (prefers-reduced-motion: reduce) {
  .welcome-hero,
  .welcome-portal,
  .welcome-utility-rail {
    animation: none;
  }
  .welcome-portal::after {
    display: none;
  }
}
@media (max-width: 759px) {
  .welcome-page { padding: 0; }
  .welcome-page > .v-container > .v-row { margin-inline: 0; padding-inline: 8px !important; }
  .welcome-greeting { font-size: clamp(20px, 6.3vw, 28px); text-wrap: balance; }
  .welcome-portal--gold { min-height: 198px; }
  .welcome-portal--indigo { min-height: 156px; gap: 10px; }
  .welcome-utility-rail { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .welcome-util-item { justify-content: flex-start; }
}
</style>
