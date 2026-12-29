<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref } from 'vue';
import { AlertTriangle, CheckCircle2, Moon, Sun, X, XCircle } from '@lucide/vue';
import {
  applyTheme,
  detectInitialTheme,
  getBridge,
  matchHostShellShortcut,
  sendHostShortcut,
  waitForBridge,
  type PluginBridge,
  type ThemePolarity,
} from '@shared/bridge';
import PatchBayView from '../console/views/PatchBayView.vue';
import { clearPersistedSettingsScope } from '@shared/settingsOutcome';

type ToastTone = 'ok' | 'warn' | 'err';
const toast = ref<{ tone: ToastTone; text: string } | null>(null);
let timer: ReturnType<typeof setTimeout> | undefined;
function dismissToast() {
  clearTimeout(timer);
  toast.value = null;
}
function feedback(tone: string, text: string) {
  clearTimeout(timer);
  const safeTone: ToastTone = tone === 'ok' ? 'ok' : tone === 'err' ? 'err' : 'warn';
  toast.value = { tone: safeTone, text };
  timer = setTimeout(() => { toast.value = null; }, 4200);
}
const isHostEmbedded = ref(new URLSearchParams(window.location.search).get('embed') === 'host');
const hostHeaderSlot = ref(false);
const headerPending = ref(isHostEmbedded.value);
let headerTimer: ReturnType<typeof setTimeout> | undefined;
const refreshNonce = ref(0);
const bridge = ref<PluginBridge | null>(getBridge());
const bridgeReady = ref(false);
let bridgeConnected = false;
const identityVersion = ref(0);
const scopeEvents = ['iris:auth-changed', 'iris:session-reset', 'iris:source-revoked'];
function invalidateScope(event: Event) {
  clearPersistedSettingsScope(`routing:${identityVersion.value}`);
  identityVersion.value++;
  clearTimeout(timer);
  toast.value = null;
  const reason = (event as CustomEvent).detail?.reason;
  if (reason === 'context_identity_changed' || event.type === 'iris:source-revoked') {
    if (bridgeConnected && bridge.value && !bridgeConnecting.value) {
      bridgeError.value = '';
      bridgeReady.value = true;
    }
  } else {
    bridgeReady.value = false;
    bridgeError.value = '登录状态已变化，请确认账号后重新读取模型配置。';
  }
}
const bridgeConnecting = ref(false);
const bridgeError = ref('');
const theme = ref<ThemePolarity>(detectInitialTheme());

let isDisposed = false;
let unsubContext: (() => void) | undefined;
let unsubHeaderCmd: (() => void) | undefined;
let unsubHostCaps: (() => void) | undefined;

function updateHeaderSlot(active: boolean) {
  clearTimeout(headerTimer);
  headerPending.value = false;
  if (hostHeaderSlot.value === active) return;
  hostHeaderSlot.value = active;
  if (active) pushHeaderSlot();
  else bridge.value?.setHeaderSlot?.({ active: false, tabs: [] });
}

function cleanupBridgeListeners() {
  updateHeaderSlot(false);
  unsubContext?.();
  unsubHeaderCmd?.();
  unsubHostCaps?.();
  unsubContext = undefined;
  unsubHeaderCmd = undefined;
  unsubHostCaps = undefined;
}
function pushHeaderSlot() {
  bridge.value?.setHeaderSlot?.({
    title: '模型分工配线架',
    tabs: [],
    activeTab: '',
    actions: [{ id: 'refresh', label: '刷新', icon: 'refresh' }],
  });
}

function onEmbeddedKeydown(event: KeyboardEvent) {
  if (!isHostEmbedded.value) return;
  const shortcut = matchHostShellShortcut(event);
  if (!shortcut) return;
  if (sendHostShortcut(shortcut, bridge.value)) {
    event.preventDefault();
  }
}

onBeforeUnmount(() => {
  isDisposed = true;
  clearTimeout(timer);
  window.removeEventListener('keydown', onEmbeddedKeydown, true);
  for (const name of scopeEvents) document.removeEventListener(name, invalidateScope);
  cleanupBridgeListeners();
});

function toggleTheme() {
  const next: ThemePolarity = theme.value === 'dark' ? 'light' : 'dark';
  theme.value = next;
  if (isHostEmbedded.value) {
    applyTheme(next, false);
    bridge.value?.setHostTheme?.(next);
  } else {
    applyTheme(next, true);
  }
}

async function connectBridge() {
  if (bridgeConnecting.value) return;
  bridgeConnecting.value = true;
  const initialVersion = identityVersion.value;
  bridgeError.value = '';
  bridgeReady.value = false;
  bridgeConnected = false;
  cleanupBridgeListeners();
  headerPending.value = isHostEmbedded.value;
  if (headerPending.value) {
    headerTimer = setTimeout(() => { headerPending.value = false; }, 1200);
  }
  try {
    const activeBridge = getBridge() ?? await waitForBridge(3000);
    if (isDisposed) return;
    bridge.value = activeBridge;
    if (!activeBridge) {
      bridgeError.value = '未检测到宿主桥接（AstrBotPluginView），请确认在 AstrBot 控制台中打开此页面。';
      return;
    }
    if (activeBridge.isEmbedded) {
      isHostEmbedded.value = true;
    }
    unsubHostCaps = activeBridge.onHostCapabilities?.((caps) => {
      if (isDisposed) return;
      isHostEmbedded.value = true;
      if (typeof caps.headerSlot === 'boolean') updateHeaderSlot(caps.headerSlot);
    });
    if (isHostEmbedded.value) {
      unsubHeaderCmd = activeBridge.onHeaderCommand?.((cmd) => {
        if (cmd?.kind === 'action' && cmd?.id === 'refresh') refreshNonce.value += 1;
      });
    }
    await activeBridge.ready();
    if (isDisposed || (identityVersion.value !== initialVersion && bridgeError.value)) return;
    bridgeConnected = true;
    unsubContext = activeBridge.onContext?.((ctx: any) => {
      if (ctx?.isEmbedded === true) {
        isHostEmbedded.value = true;
      }
      if (typeof ctx?.isDark === 'boolean') {
        theme.value = ctx.isDark ? 'dark' : 'light';
        applyTheme(theme.value, false);
      }
      if (typeof ctx?.hostHeaderSlot === 'boolean' && isHostEmbedded.value) {
        if (ctx.hostHeaderSlot || !headerPending.value) updateHeaderSlot(ctx.hostHeaderSlot);
      }
    });
    if (isHostEmbedded.value && activeBridge.hostHeaderSlot && !hostHeaderSlot.value) {
      updateHeaderSlot(true);
    }
    bridgeReady.value = true;
  } catch (err) {
    if (isDisposed) return;
    bridgeConnected = false;
    cleanupBridgeListeners();
    bridgeReady.value = false;
    bridgeError.value = err instanceof Error && err.message
      ? `连接宿主桥接失败：${err.message}`
      : '连接宿主桥接失败，请稍后重试。';
  } finally {
    bridgeConnecting.value = false;
  }
}

onMounted(async () => {
  window.addEventListener('keydown', onEmbeddedKeydown, true);
  for (const name of scopeEvents) document.addEventListener(name, invalidateScope);
  await connectBridge();
});
</script>

<template>
  <div class="rtp-shell">
    <header v-if="!headerPending && !hostHeaderSlot" class="rtp-bar od-prism-top">
      <div class="rtp-brand">
        <h1>模型分工</h1>
      </div>
      <button type="button" class="od-btn od-btn--sm od-btn--icon" :aria-label="theme === 'dark' ? '切换日光' : '切换午夜'" @click="toggleTheme">
        <Sun v-if="theme === 'dark'" :size="14" />
        <Moon v-else :size="14" />
      </button>
    </header>
    <main class="rtp-main">
      <div v-if="bridgeError" class="rtp-error-banner" role="alert">
        <AlertTriangle :size="16" class="rtp-error-icon" />
        <span class="rtp-error-text">{{ bridgeError }}</span>
        <button
          type="button"
          class="od-btn od-btn--sm"
          :disabled="bridgeConnecting"
          @click="connectBridge"
        >
          {{ bridgeConnecting ? '重连中…' : '重试连接' }}
        </button>
      </div>
      <PatchBayView v-if="bridgeReady" :key="identityVersion" :scope-key="`routing:${identityVersion}`" @toast="feedback" :bridge="bridge" :bridge-ready="bridgeReady" :refresh-nonce="refreshNonce" :theme="theme" />
    </main>
    <Transition name="rtp-toast">
      <div
        v-if="toast"
        class="rtp-feedback"
        :class="`is-${toast.tone}`"
        :role="toast.tone === 'err' ? 'alert' : 'status'"
        :aria-live="toast.tone === 'err' ? 'assertive' : 'polite'"
      >
        <CheckCircle2 v-if="toast.tone === 'ok'" :size="15" class="rtp-toast-icon" />
        <XCircle v-else-if="toast.tone === 'err'" :size="15" class="rtp-toast-icon" />
        <AlertTriangle v-else :size="15" class="rtp-toast-icon" />
        <span class="rtp-toast-text">{{ toast.text }}</span>
        <button type="button" class="rtp-toast-close" aria-label="关闭提示" @click="dismissToast">
          <X :size="13" />
        </button>
      </div>
    </Transition>
  </div>
</template>

<style scoped>
.rtp-feedback {
  position: fixed;
  bottom: 20px;
  left: 50%;
  translate: -50% 0;
  z-index: 600;
  max-width: min(520px, 90vw);
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 9px 10px 9px 13px;
  border-radius: 12px;
  font-size: 12.5px;
  line-height: 1.4;
  color: var(--text-primary);
  background: var(--bg-surface);
  border: 1px solid var(--border-strong);
  box-shadow: var(--specular-top), var(--shadow-float);
}
.rtp-feedback.is-ok {
  border-color: color-mix(in srgb, var(--status-ok) 44%, var(--border-strong));
  background: color-mix(in srgb, var(--status-ok) 10%, var(--bg-surface));
}
.rtp-feedback.is-ok .rtp-toast-icon { color: var(--status-ok); }
.rtp-feedback.is-warn {
  border-color: color-mix(in srgb, var(--status-warn) 44%, var(--border-strong));
  background: color-mix(in srgb, var(--status-warn) 10%, var(--bg-surface));
}
.rtp-feedback.is-warn .rtp-toast-icon { color: var(--status-warn); }
.rtp-feedback.is-err {
  border-color: color-mix(in srgb, var(--status-err) 46%, var(--border-strong));
  background: color-mix(in srgb, var(--status-err) 11%, var(--bg-surface));
}
.rtp-feedback.is-err .rtp-toast-icon { color: var(--status-err); }
.rtp-toast-icon { flex-shrink: 0; }
.rtp-toast-text { min-width: 0; }
.rtp-toast-close {
  flex-shrink: 0;
  width: 22px;
  height: 22px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--text-muted);
  transition: background-color 140ms ease, color 140ms ease;
}
.rtp-toast-close:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.rtp-toast-close:focus-visible {
  outline: 2px solid var(--border-focus);
  outline-offset: 1px;
}
.rtp-toast-enter-active {
  transition: opacity 200ms var(--ease-out), transform 240ms var(--spring-smooth);
}
.rtp-toast-leave-active {
  transition: opacity 150ms var(--ease-out), transform 170ms var(--ease-out);
}
.rtp-toast-enter-from,
.rtp-toast-leave-to {
  opacity: 0;
  transform: translateY(10px) scale(0.97);
}
.rtp-shell { display: flex; flex-direction: column; height: 100%; overflow: hidden; }
.rtp-bar {
  height: 46px; flex-shrink: 0; display: flex; align-items: center; justify-content: space-between;
  padding: 0 18px;
  background: color-mix(in srgb, var(--bg-rail) 88%, transparent);
  backdrop-filter: saturate(140%) blur(10px);
  -webkit-backdrop-filter: saturate(140%) blur(10px);
  border-bottom: 1px solid var(--border-subtle);
  box-shadow: var(--specular-top);
}
.rtp-brand { display: flex; align-items: baseline; gap: 10px; }
.rtp-eyebrow { font-size: 11px; letter-spacing: 0.12em; color: var(--accent-cyan); }
.rtp-brand h1 { margin: 0; font-size: 15px; font-weight: 650; color: var(--text-primary); }
.rtp-main { flex: 1; overflow-y: auto; padding: 0 18px 28px; max-width: 1400px; width: 100%; margin: 0 auto; }
.rtp-main > * { padding-top: 16px; }
.rtp-error-banner {
  margin-top: 16px;
  padding: 12px 14px;
  display: flex;
  align-items: center;
  gap: 10px;
  border-radius: 12px;
  border: 1px solid color-mix(in srgb, var(--status-err) 46%, var(--border-strong));
  background: color-mix(in srgb, var(--status-err) 11%, var(--bg-surface));
  color: var(--text-primary);
  font-size: 13px;
  line-height: 1.45;
}
.rtp-error-banner.rtp-error-banner { padding-top: 12px; }
.rtp-error-icon { flex-shrink: 0; color: var(--status-err); }
.rtp-error-text { flex: 1; min-width: 0; }
</style>
