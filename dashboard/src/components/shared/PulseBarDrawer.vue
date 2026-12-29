<script setup lang="ts">
import axios from "axios";
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import {
  Activity,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  Terminal,
  X,
} from "@lucide/vue";
import ConsoleDisplayer from "@/components/shared/ConsoleDisplayer.vue";
import { getToken } from "@/api/http";
import {
  getAuthGeneration,
  isCurrentAuthGeneration,
  observeSession,
} from "@/utils/sessionBoundary";
import { useI18n, useModuleI18n } from "@/i18n/composables";
import { pluginSidebarState } from "@/composables/usePluginSidebarItems";
import { useCustomizerStore } from "@/stores/customizer";
import { useShellBusStore } from "@/stores/shellBus";

const route = useRoute();
const router = useRouter();
const customizer = useCustomizerStore();
const shellBus = useShellBusStore();
const { locale } = useI18n();
const { tm } = useModuleI18n("features/console");

const hasOpened = ref(false);
const drawerRef = ref<HTMLElement | null>(null);

watch(
  () => shellBus.consoleDrawerOpen,
  (open) => {
    if (open) hasOpened.value = true;
  },
  { immediate: true },
);

const isEditableTarget = (target: EventTarget | null): boolean => {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest("[contenteditable='true'], [contenteditable='']"));
};

const isSafeInternalPath = (value: unknown): value is string =>
  typeof value === "string" &&
  value.startsWith("/") &&
  !value.startsWith("//") &&
  !value.includes("\\");

const presenceDotClass = computed(() => {
  const tone = shellBus.presence.tone;
  if (tone === "warn") return "is-warn";
  if (tone === "idle") return "is-idle";
  return "is-ok";
});

const healthClass = computed(() => shellBus.pulse.ok === null ? 'is-idle' : shellBus.pulse.ok ? 'is-ok' : 'is-err');
const pulseStatusLabel = computed(() => {
  if (shellBus.pulse.ok === null) return tm("pulseBar.pending");
  return shellBus.pulse.ok
    ? tm("pulseBar.coreOnline")
    : tm("pulseBar.coreError");
});
let pulseTimer: number | undefined;
let probe: AbortController | undefined;
let pulseAuthenticated = Boolean(getToken());

async function measureCore() {
  if (document.hidden || isUnmounted || !pulseAuthenticated || probe) return;
  const authGen = getAuthGeneration();
  const controller = new AbortController();
  probe = controller;
  const start = performance.now();
  try {
    const { data } = await axios.get('/api/v1/stats/versions', {
      signal: controller.signal, timeout: 5000, headers: { 'Cache-Control': 'no-cache' },
    });
    if (
      controller.signal.aborted ||
      !pulseAuthenticated ||
      !isCurrentAuthGeneration(authGen)
    ) {
      return;
    }
    const version = unwrapPayload(data)?.astrbot_version;
    if (typeof version !== 'string' || !version.trim()) throw new Error('No core version');
    shellBus.updatePulse({
      ok: true,
      label: tm("pulseBar.coreOnline"),
      latencyMs: performance.now() - start,
    });
  } catch (err) {
    if (
      controller.signal.aborted ||
      !pulseAuthenticated ||
      !isCurrentAuthGeneration(authGen)
    ) {
      return;
    }
    const status = getHttpStatus(err);
    if (status === 401 || status === 403) {
      stopPulsePolling();
      return;
    }
    shellBus.updatePulse({
      ok: false,
      label: tm("pulseBar.coreError"),
      latencyMs: null,
    });
  } finally {
    if (probe === controller) probe = undefined;
  }
}

function resetPulse() {
  probe?.abort();
  probe = undefined;
  shellBus.updatePulse({ ok: null, label: tm("pulseBar.pending"), latencyMs: null });
}

function startPulsePolling() {
  if (pulseTimer !== undefined) {
    window.clearInterval(pulseTimer);
    pulseTimer = undefined;
  }
  if (!pulseAuthenticated || isUnmounted) return;
  if (!document.hidden) void measureCore();
  pulseTimer = window.setInterval(measureCore, 60000);
}

function stopPulsePolling() {
  if (pulseTimer !== undefined) {
    window.clearInterval(pulseTimer);
    pulseTimer = undefined;
  }
  resetPulse();
}

watch(locale, () => {
  shellBus.updatePulse({ label: pulseStatusLabel.value });
});

const telemetryParts = computed(() => {
  const parts: string[] = [];
  if (shellBus.pulse.latencyMs !== null && Number.isFinite(shellBus.pulse.latencyMs)) {
    parts.push(`${Math.round(shellBus.pulse.latencyMs)}ms`);
  }
  if (
    shellBus.pulse.cacheHitPct !== null &&
    Number.isFinite(shellBus.pulse.cacheHitPct)
  ) {
    parts.push(tm("pulseBar.cacheHit", { pct: Math.round(shellBus.pulse.cacheHitPct) }));
  }
  return parts;
});

const FALLBACK_PRESENCE_ROUTE =
  "/plugin-view/astrbot_plugin_cat_companion/companion";
const COMPANION_PLUGIN_ID = "astrbot_plugin_cat_companion";
const COMPANION_ROUTE_PREFIX = "/plugin-view/astrbot_plugin_cat_companion";
const PRESENCE_URL =
  "/api/v1/plugins/extensions/astrbot_plugin_cat_companion/page/presence";
const DESK_STATE_URL =
  "/api/v1/plugins/extensions/astrbot_plugin_cat_companion/page/desk/state";
const LIFE_OVERVIEW_URL =
  "/api/v1/plugins/extensions/astrbot_plugin_cat_companion/page/life/overview?limit=1";
const PRESENCE_TIMEOUT_MS = 5000;
const PRESENCE_POLL_MS = 60_000;
const PRESENCE_ORIGIN_HEADERS = { "X-Iris-Origin": "pulse_bar" };

const isCompanionActive = computed(() =>
  pluginSidebarState.plugins.some(
    (p) => p?.name === COMPANION_PLUGIN_ID && Boolean(p?.activated),
  ),
);

let presenceTimer: number | null = null;
let presenceSeq = 0;
let presenceAbortController: AbortController | null = null;
let legacyFallbackReason: string | null = null;
let isUnmounted = false;

function str(value: unknown, limit = 160): string {
  if (typeof value !== "string") return "";
  return value.trim().slice(0, limit);
}

function unwrapPayload(raw: unknown): Record<string, unknown> | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  if (obj.data && typeof obj.data === "object" && !Array.isArray(obj.data)) {
    return obj.data as Record<string, unknown>;
  }
  return obj;
}

function getHttpStatus(reason: unknown): number | null {
  const err = reason as { response?: { status?: number } } | null | undefined;
  return typeof err?.response?.status === "number" ? err.response.status : null;
}

function clearInvalidPresence(status: number | null): boolean {
  if (status === 401 || status === 403) {
    stopPresencePolling(true);
    return true;
  }
  if (status === 409) {
    // A reload or principal change invalidates this read, not future polls.
    shellBus.clearPresence();
    return true;
  }
  return false;
}

function isCanceledError(reason: unknown): boolean {
  if (axios.isCancel(reason)) return true;
  const err = reason as { name?: string; code?: string } | null | undefined;
  return (
    err?.name === "CanceledError" ||
    err?.name === "AbortError" ||
    err?.code === "ERR_CANCELED"
  );
}

function isMissingRouteEnvelope(raw: unknown): boolean {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return false;
  const obj = raw as Record<string, unknown>;
  return obj.status === "error" && obj.message === "未找到该路由";
}

function cancelPendingPresence() {
  presenceSeq += 1;
  if (presenceAbortController !== null) {
    const controller = presenceAbortController;
    presenceAbortController = null;
    controller.abort();
  }
}

function stopPresencePolling(clear = false) {
  cancelPendingPresence();
  if (presenceTimer !== null) {
    window.clearInterval(presenceTimer);
    presenceTimer = null;
  }
  if (clear) {
    shellBus.clearPresence();
  }
}

function applyPresenceSnapshot(
  desk: Record<string, unknown> | null,
  life: Record<string, unknown> | null,
) {
  const presenceObj =
    desk?.presence && typeof desk.presence === "object"
      ? (desk.presence as Record<string, unknown>)
      : null;
  const postureObj =
    desk?.cat_posture && typeof desk.cat_posture === "object"
      ? (desk.cat_posture as Record<string, unknown>)
      : null;
  const lifeStateObj =
    life?.state && typeof life.state === "object"
      ? (life.state as Record<string, unknown>)
      : null;

  const live = presenceObj?.status === "live";
  const moodLabel =
    str(postureObj?.label, 32) || str(postureObj?.mood_tag, 32);
  const activity = str(lifeStateObj?.current_activity, 64);
  const text = live
    ? [moodLabel || tm("pulseBar.companionOnline"), activity].filter(Boolean).join(" · ")
    : activity || tm("pulseBar.companionIdle");
  const tone = live ? "ok" : "idle";

  shellBus.setPresence({
    active: true,
    text,
    tone,
    route: FALLBACK_PRESENCE_ROUTE,
  });
}

async function fetchLegacyCompanionPresence(
  seq: number,
  controller: AbortController,
) {
  const reqConfig = {
    timeout: PRESENCE_TIMEOUT_MS,
    signal: controller.signal,
    headers: PRESENCE_ORIGIN_HEADERS,
  };
  const [deskRes, lifeRes] = await Promise.allSettled([
    axios.get(DESK_STATE_URL, reqConfig),
    axios.get(LIFE_OVERVIEW_URL, reqConfig),
  ]);

  if (
    isUnmounted ||
    seq !== presenceSeq ||
    controller.signal.aborted ||
    !isCompanionActive.value ||
    route.path.startsWith(COMPANION_ROUTE_PREFIX)
  ) {
    return;
  }

  const errors = [deskRes, lifeRes].flatMap((r) =>
    r.status === "rejected" ? [getHttpStatus(r.reason)] : [],
  );
  if (clearInvalidPresence(errors.find((code) => code === 401 || code === 403)
      ?? (errors.includes(409) ? 409 : null))) return;

  const desk =
    deskRes.status === "fulfilled" ? unwrapPayload(deskRes.value.data) : null;
  const life =
    lifeRes.status === "fulfilled" ? unwrapPayload(lifeRes.value.data) : null;

  if (!desk && !life) return;
  applyPresenceSnapshot(desk, life);
}

async function fetchCompanionPresence() {
  if (isUnmounted || !isCompanionActive.value) return;
  if (route.path.startsWith(COMPANION_ROUTE_PREFIX)) return;

  cancelPendingPresence();
  const seq = presenceSeq;
  const controller = new AbortController();
  presenceAbortController = controller;

  try {
    const res = await axios.get(PRESENCE_URL, {
      timeout: PRESENCE_TIMEOUT_MS,
      signal: controller.signal,
      headers: PRESENCE_ORIGIN_HEADERS,
    });

    if (
      isUnmounted ||
      seq !== presenceSeq ||
      controller.signal.aborted ||
      !isCompanionActive.value ||
      route.path.startsWith(COMPANION_ROUTE_PREFIX)
    ) {
      return;
    }

    if (isMissingRouteEnvelope(res.data)) {
      if (legacyFallbackReason !== "presence_route_not_found_envelope") {
        legacyFallbackReason = "presence_route_not_found_envelope";
        console.info(
          "[PulseBarDrawer] /page/presence missing in backend route registry; falling back to legacy dual GET",
        );
      }
      await fetchLegacyCompanionPresence(seq, controller);
      return;
    }

    const payload = unwrapPayload(res.data);
    if (
      !payload ||
      !payload.presence ||
      typeof payload.presence !== "object"
    ) {
      return;
    }
    applyPresenceSnapshot(payload, payload);
  } catch (reason) {
    if (
      isUnmounted ||
      seq !== presenceSeq ||
      controller.signal.aborted ||
      isCanceledError(reason)
    ) {
      return;
    }

    const status = getHttpStatus(reason);
    if (clearInvalidPresence(status)) return;

    if (status === 404 && axios.isAxiosError(reason) &&
        isMissingRouteEnvelope(reason.response?.data)) {
      if (legacyFallbackReason !== "presence_route_404") {
        legacyFallbackReason = "presence_route_404";
        console.info(
          "[PulseBarDrawer] /page/presence returned HTTP 404; falling back to legacy dual GET",
        );
      }
      await fetchLegacyCompanionPresence(seq, controller);
      return;
    }
  } finally {
    if (presenceAbortController === controller) {
      presenceAbortController = null;
    }
  }
}

function startPresencePolling() {
  stopPresencePolling(false);
  if (document.visibilityState === "visible") void fetchCompanionPresence();
  presenceTimer = window.setInterval(() => {
    if (document.visibilityState === "visible") {
      void fetchCompanionPresence();
    }
  }, PRESENCE_POLL_MS);
}

watch(
  isCompanionActive,
  (active, prevActive) => {
    if (active) {
      startPresencePolling();
    } else {
      legacyFallbackReason = null;
      stopPresencePolling(prevActive === true);
    }
  },
  { immediate: true },
);

watch(
  () => route.path,
  (nextPath, prevPath) => {
    const inCompanion = nextPath.startsWith(COMPANION_ROUTE_PREFIX);
    const wasInCompanion =
      typeof prevPath === "string" &&
      prevPath.startsWith(COMPANION_ROUTE_PREFIX);
    if (inCompanion) {
      cancelPendingPresence();
      return;
    }
    if (
      wasInCompanion &&
      isCompanionActive.value &&
      document.visibilityState === "visible"
    ) {
      void fetchCompanionPresence();
    }
  },
);

function handlePresenceClick() {
  const target = shellBus.presence.route;
  if (isSafeInternalPath(target)) {
    if (target === route.fullPath) return;
    const resolved = router.resolve(target);
    if (resolved.matched.length > 0) {
      if (resolved.fullPath === route.fullPath) return;
      void router.push(resolved.fullPath);
      return;
    }
  }

  const companionFallback = router.resolve(FALLBACK_PRESENCE_ROUTE);
  if (companionFallback.matched.length > 0) {
    if (companionFallback.fullPath === route.fullPath) return;
    void router.push(companionFallback.fullPath);
    return;
  }

  if (route.fullPath !== "/welcome") {
    void router.push("/welcome");
  }
}

function toggleDrawer() {
  shellBus.toggleConsoleDrawer();
}

function closeDrawer() {
  shellBus.toggleConsoleDrawer(false);
}

function navigateFromDrawer(path: string) {
  closeDrawer();
  void router.push(path);
}

function handleKeydown(event: KeyboardEvent) {
  // Ignore Backquote toggle while typing inside form fields or rich editors.
  if (
    event.ctrlKey &&
    !event.metaKey &&
    !event.altKey &&
    !event.shiftKey &&
    (event.code === "Backquote" || event.key === "`")
  ) {
    if (isEditableTarget(event.target)) return;
    event.preventDefault();
    toggleDrawer();
    return;
  }

  if (
    event.key === "Escape" &&
    shellBus.consoleDrawerOpen &&
    !shellBus.commandPaletteOpen &&
    !document.fullscreenElement
  ) {
    // Allow ConsoleDisplayer's own fullscreen mode or focused search clear to take precedence.
    if (drawerRef.value?.querySelector(".console-expanded")) return;
    event.preventDefault();
    closeDrawer();
  }
}

function onPresenceVisibilityChange() {
  if (document.hidden) resetPulse();
  else if (pulseAuthenticated) void measureCore();
  if (document.visibilityState !== "visible") {
    cancelPendingPresence();
  } else if (pulseAuthenticated && presenceTimer !== null && !presenceAbortController) {
    void fetchCompanionPresence();
  }
}

const session = observeSession((authenticated) => {
  pulseAuthenticated = Boolean(authenticated);
  legacyFallbackReason = null;
  stopPresencePolling(true);
  if (pulseAuthenticated) {
    startPulsePolling();
    if (isCompanionActive.value) startPresencePolling();
  } else {
    stopPulsePolling();
  }
});

onMounted(() => {
  pulseAuthenticated = Boolean(getToken());
  if (pulseAuthenticated) {
    startPulsePolling();
  } else {
    resetPulse();
  }
  document.addEventListener("visibilitychange", onPresenceVisibilityChange);
  window.addEventListener("keydown", handleKeydown);
});

onBeforeUnmount(() => {
  isUnmounted = true;
  stopPulsePolling();
  session.dispose();
  legacyFallbackReason = null;
  stopPresencePolling(true);
  document.removeEventListener("visibilitychange", onPresenceVisibilityChange);
  window.removeEventListener("keydown", handleKeydown);
});
</script>

<template>
  <div class="pulse-root" :class="{ 'is-dark': customizer.isDark }">
    <Transition name="pulse-drawer-slide">
      <section
        v-if="hasOpened"
        v-show="shellBus.consoleDrawerOpen"
        ref="drawerRef"
        class="pulse-drawer"
        role="region"
        :aria-label="tm('pulseBar.drawerAriaLabel')"
        :aria-hidden="!shellBus.consoleDrawerOpen"
        :inert="!shellBus.consoleDrawerOpen"
      >
        <header class="pulse-drawer__header">
          <div class="pulse-drawer__title-group">
            <Terminal :size="13" class="pulse-drawer__title-icon" aria-hidden="true" />
            <span class="pulse-drawer__title">{{ tm("pulseBar.drawerTitle") }}</span>
            <span class="pulse-drawer__subtitle">Console</span>
          </div>
          <div class="pulse-drawer__actions">
            <button
              type="button"
              class="pulse-drawer__link"
              @click="navigateFromDrawer('/console')"
            >
              <span>{{ tm("pulseBar.fullConsole") }}</span>
              <ExternalLink :size="11" aria-hidden="true" />
            </button>
            <button
              type="button"
              class="pulse-drawer__link"
              @click="navigateFromDrawer('/trace')"
            >
              <Activity :size="11" aria-hidden="true" />
              <span>{{ tm("pulseBar.traceDiagnostics") }}</span>
            </button>
            <button
              type="button"
              class="pulse-drawer__close"
              :aria-label="tm('pulseBar.closeDrawer')"
              :title="tm('pulseBar.closeDrawerTitle')"
              @click="closeDrawer"
            >
              <span class="pulse-drawer__esc">Esc</span>
              <X :size="13" aria-hidden="true" />
            </button>
          </div>
        </header>
        <div class="pulse-drawer__body">
          <ConsoleDisplayer
            :active="shellBus.consoleDrawerOpen"
            :show-level-btns="true"
            :show-search="true"
            :font-size="11.5"
          />
        </div>
      </section>
    </Transition>

    <footer
      class="pulse-bar"
      :aria-label="tm('pulseBar.barAriaLabel')"
    >
      <div class="pulse-bar__left">
        <button
          v-if="shellBus.presence.active"
          type="button"
          class="pulse-presence"
          :class="presenceDotClass"
          :title="shellBus.presence.text"
          @click="handlePresenceClick"
        >
          <span class="pulse-dot" :class="presenceDotClass" aria-hidden="true" />
          <span class="pulse-presence__text">{{ shellBus.presence.text }}</span>
        </button>
        <span v-else class="pulse-ready">
          <span class="pulse-ready__text">AstrBot</span>
        </span>
      </div>

      <div class="pulse-bar__right">
        <span
          class="pulse-health"
          role="status"
          aria-live="polite"
          aria-atomic="true"
          :class="healthClass"
          :title="pulseStatusLabel"
        >
          <span
            class="pulse-dot"
            :class="healthClass"
            aria-hidden="true"
          />
          <span class="pulse-health__label">{{ pulseStatusLabel }}</span>
        </span>

        <span
          v-for="part in telemetryParts"
          :key="part"
          class="pulse-metric"
        >
          {{ part }}
        </span>

        <span
          v-if="shellBus.pulse.warnCount > 0"
          class="pulse-warn-pill"
          :title="tm('pulseBar.warnCount', { count: shellBus.pulse.warnCount })"
        >
          ⚠ {{ shellBus.pulse.warnCount }}
        </span>

        <button
          type="button"
          class="pulse-toggle"
          :class="{ 'is-open': shellBus.consoleDrawerOpen }"
          :aria-expanded="shellBus.consoleDrawerOpen"
          :aria-label="tm('pulseBar.toggleDrawer')"
          :title="tm('pulseBar.toggleDrawerTitle')"
          @click="toggleDrawer"
        >
          <Terminal :size="11" aria-hidden="true" />
          <span>{{ tm("pulseBar.consoleButton") }}</span>
          <kbd class="pulse-kbd">Ctrl+`</kbd>
          <ChevronDown v-if="shellBus.consoleDrawerOpen" :size="11" aria-hidden="true" />
          <ChevronUp v-else :size="11" aria-hidden="true" />
        </button>
      </div>
    </footer>
  </div>
</template>

<style scoped>
.pulse-root {
  --pb-bg: #F2F0EC;
  --pb-drawer-bg: rgba(248, 246, 242, 0.96);
  --pb-header-bg: rgba(242, 240, 236, 0.92);
  --pb-border: var(--obs-edge, rgba(20, 22, 28, 0.1));
  --pb-ink: var(--obs-ink, #15171C);
  --pb-ink-2: var(--obs-ink-2, #4D525E);
  --pb-muted: var(--obs-muted, #555B68);
  --pb-hover: var(--obs-hover, rgba(20, 22, 28, 0.055));
  --pb-accent: var(--obs-indigo, #3F4BD8);
  --pb-accent-soft: var(--obs-indigo-soft, rgba(63, 75, 216, 0.1));
  --pb-ok: var(--obs-ok, #0F8241);
  --pb-warn: var(--obs-warn, #9A5B14);
  --pb-err: var(--obs-err, #C03A20);
  --pb-shadow: 0 -10px 32px -12px rgba(20, 22, 28, 0.22);
  font-family: var(--obs-mono, "Cascadia Code", "JetBrains Mono", "Fira Code", ui-monospace, Menlo, Consolas, monospace);
  font-variant-numeric: tabular-nums;
}

.pulse-root.is-dark {
  --pb-bg: #0B0D14;
  --pb-drawer-bg: rgba(13, 15, 23, 0.95);
  --pb-header-bg: rgba(11, 13, 20, 0.92);
  --pb-shadow: 0 -14px 40px -12px rgba(0, 0, 0, 0.72);
}

.pulse-bar {
  position: fixed;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 1011;
  height: var(--astrbot-pulse-height, 24px);
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  padding: 0 8px 0 10px;
  background: var(--pb-bg);
  border-top: 1px solid var(--pb-border);
  color: var(--pb-muted);
  font-size: 11px;
  line-height: 1;
  user-select: none;
}

.pulse-bar__left {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 6px;
}

.pulse-bar__center {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  white-space: nowrap;
}

.pulse-bar__right {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  min-width: 0;
  white-space: nowrap;
}

.pulse-dot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  flex: 0 0 auto;
  background: var(--pb-muted);
}

.pulse-dot.is-ok {
  background: var(--pb-ok);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--pb-ok) 18%, transparent);
}

.pulse-dot.is-warn {
  background: var(--pb-warn);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--pb-warn) 22%, transparent);
}

.pulse-dot.is-err {
  background: var(--pb-err);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--pb-err) 22%, transparent);
}

.pulse-dot.is-idle {
  background: var(--pb-muted);
  opacity: 0.7;
}

.pulse-presence {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  height: 18px;
  padding: 0 7px;
  border: 1px solid var(--pb-border);
  border-radius: 999px;
  background: var(--pb-accent-soft);
  color: var(--pb-ink);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease;
}

.pulse-presence:hover {
  border-color: var(--obs-edge-strong, rgba(139, 150, 255, 0.3));
  background: var(--pb-hover);
}

.pulse-presence.is-warn {
  background: color-mix(in srgb, var(--pb-warn) 13%, transparent);
}

.pulse-presence__text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pulse-ready {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--pb-muted);
  font-size: 12px;
  overflow: hidden;
  white-space: nowrap;
}

.pulse-ready__text {
  overflow: hidden;
  text-overflow: ellipsis;
}

.pulse-hint {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 4px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: var(--pb-muted);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: color 140ms ease, background-color 140ms ease;
}

.pulse-hint:hover {
  color: var(--pb-ink);
  background: var(--pb-hover);
}

.pulse-kbd {
  display: inline-flex;
  align-items: center;
  padding: 1px 4px;
  border: 1px solid var(--pb-border);
  border-radius: 3px;
  font: inherit;
  font-size: 9.5px;
  color: var(--pb-ink-2);
  background: color-mix(in srgb, var(--pb-ink) 4%, transparent);
}

.pulse-sep {
  opacity: 0.45;
  font-size: 10px;
}

.pulse-health {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--pb-ink-2);
  font-size: 12px;
}

.pulse-health.is-err {
  color: var(--pb-err);
}

.pulse-metric {
  color: var(--pb-muted);
  font-size: 12px;
}

.pulse-warn-pill {
  display: inline-flex;
  align-items: center;
  height: 16px;
  padding: 0 5px;
  border-radius: 999px;
  font-size: 10px;
  color: var(--pb-warn);
  background: color-mix(in srgb, var(--pb-warn) 14%, transparent);
}

.pulse-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 18px;
  padding: 0 7px;
  border: 1px solid transparent;
  border-radius: 4px;
  background: transparent;
  color: var(--pb-ink-2);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}

.pulse-toggle:hover {
  background: var(--pb-hover);
  color: var(--pb-ink);
}

.pulse-toggle.is-open {
  background: var(--pb-accent-soft);
  border-color: color-mix(in srgb, var(--pb-accent) 30%, transparent);
  color: var(--pb-accent);
}

/* Slide-up Live Console Drawer */
.pulse-drawer {
  position: fixed;
  left: 0;
  right: 0;
  bottom: var(--astrbot-pulse-height, 24px);
  z-index: 1010;
  height: clamp(240px, 38vh, 420px);
  display: flex;
  flex-direction: column;
  background: var(--pb-drawer-bg);
  backdrop-filter: blur(18px) saturate(140%);
  -webkit-backdrop-filter: blur(18px) saturate(140%);
  border-top: 1px solid var(--obs-edge-strong, var(--pb-border));
  box-shadow: var(--pb-shadow);
  overflow: hidden;
}

.pulse-drawer__header {
  flex: 0 0 34px;
  height: 34px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 0 10px 0 12px;
  background: var(--pb-header-bg);
  border-bottom: 1px solid var(--pb-border);
}

.pulse-drawer__title-group {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.pulse-drawer__title-icon {
  color: var(--pb-accent);
  flex: 0 0 auto;
}

.pulse-drawer__title {
  font-family: var(--obs-sans, system-ui, sans-serif);
  font-size: 12px;
  font-weight: 600;
  color: var(--pb-ink);
  letter-spacing: 0.01em;
}

.pulse-drawer__subtitle {
  font-size: 12px;
  color: var(--pb-muted);
  text-transform: uppercase;
  letter-spacing: 0.06em;
}

.pulse-drawer__actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.pulse-drawer__link,
.pulse-drawer__close {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 22px;
  padding: 0 7px;
  border: 1px solid transparent;
  border-radius: 5px;
  background: transparent;
  color: var(--pb-ink-2);
  font-family: var(--obs-sans, system-ui, sans-serif);
  font-size: 11px;
  cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}

.pulse-drawer__link:hover,
.pulse-drawer__close:hover {
  background: var(--pb-hover);
  color: var(--pb-ink);
  border-color: var(--pb-border);
}

.pulse-drawer__esc {
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 9.5px;
  color: var(--pb-muted);
}

.pulse-drawer__body {
  flex: 1 1 auto;
  min-height: 0;
  padding: 6px 10px 8px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.pulse-drawer__body :deep(.console-displayer-wrapper) {
  flex: 1 1 auto;
  min-height: 0;
}

.pulse-drawer__body :deep(.filter-controls) {
  margin-bottom: 6px;
  min-height: 30px;
}

.pulse-drawer__body :deep(.console-term) {
  border-radius: 8px;
  padding: 10px 12px;
  border: 1px solid rgba(200, 210, 255, 0.08);
}

/* Smooth slide-up transition (asymmetric enter/exit) */
.pulse-drawer-slide-enter-active {
  transition: transform 220ms cubic-bezier(0.2, 0, 0, 1), opacity 200ms cubic-bezier(0.2, 0, 0, 1);
}

.pulse-drawer-slide-leave-active {
  transition: transform 140ms cubic-bezier(0.2, 0, 0, 1), opacity 140ms cubic-bezier(0.2, 0, 0, 1);
}

.pulse-drawer-slide-enter-from,
.pulse-drawer-slide-leave-to {
  transform: translateY(18px);
  opacity: 0;
}

@media (max-width: 899.98px) {
  .pulse-bar {
    grid-template-columns: minmax(0, 1fr) auto;
  }
  .pulse-bar__center {
    display: none;
  }
  .pulse-kbd, .pulse-metric {
    display: none;
  }
}

@media (prefers-reduced-motion: reduce) {
  .pulse-drawer-slide-enter-active,
  .pulse-drawer-slide-leave-active,
  .pulse-presence,
  .pulse-hint,
  .pulse-toggle,
  .pulse-drawer__link,
  .pulse-drawer__close {
    transition: none;
  }
}
</style>
