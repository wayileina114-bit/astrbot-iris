<script setup lang="ts">
import { diaryPlaceKey, type DiaryPlace } from './diaryPlace';
import { watchDeskRevocations } from './deskRevocations';
import { computed, defineAsyncComponent, defineComponent, h, nextTick, onBeforeUnmount, onMounted, provide, reactive, ref, watch, type AsyncComponentLoader } from 'vue';
import {
  AlertTriangle,
  BookOpen,
  LampDesk,
  Moon,
  Orbit,
  RefreshCw,
  Search,
  SlidersHorizontal,
  Sun,
  Telescope,
  X,
} from '@lucide/vue';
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
import { HASH_ALIASES, type NavTarget } from '@shared/nav';
import { clearPersistedSettingsScope } from '@shared/settingsOutcome';
import type { DeskDraft, DeskState, LifeOverview, ReadingOrigin, StatusPayload } from '@shared/types';
import CommandPalette from '@shared/components/CommandPalette.vue';
import StatusLed from '@shared/components/StatusLed.vue';

import ObservatoryStageView from './views/ObservatoryStageView.vue';

function lazyView(loader: AsyncComponentLoader, label: string) {
  return defineAsyncComponent({
    loader,
    delay: 200,
    timeout: 20_000,
    loadingComponent: defineComponent({
      name: 'AsyncViewLoading',
      setup() {
        return () =>
          h('div', {
            class: 'iris-load-bar',
            role: 'progressbar',
            'aria-busy': 'true',
            'aria-label': `正在载入${label}`,
          });
      },
    }),
    errorComponent: defineComponent({
      name: 'AsyncViewError',
      setup() {
        return () =>
          h('div', { class: 'nso-chunk-state is-error', role: 'alert' }, [
            h('div', { class: 'nso-chunk-card' }, [
              h(AlertTriangle, { size: 18, class: 'nso-chunk-icon', 'aria-hidden': 'true' }),
              h('h2', { class: 'nso-chunk-title' }, `${label}资源已更新或加载失败`),
              h(
                'p',
                { class: 'nso-chunk-desc' },
                '若刚更新过前端界面，当前窗口仍停留在旧版本缓存，刷新即可载入最新页面。',
              ),
              h('div', { class: 'nso-chunk-actions' }, [
                h(
                  'button',
                  {
                    type: 'button',
                    class: 'od-btn od-btn--primary od-btn--sm',
                    onClick: () => window.location.reload(),
                  },
                  [h(RefreshCw, { size: 13, 'aria-hidden': 'true' }), h('span', '刷新页面')],
                ),
                h(
                  'button',
                  {
                    type: 'button',
                    class: 'od-btn od-btn--sm',
                    onClick: () => go('home'),
                  },
                  '返回观星台',
                ),
              ]),
            ]),
          ]);
      },
    }),
    onError(_err, retry, fail, attempts) {
      if (attempts <= 1) {
        retry();
      } else {
        fail();
      }
    },
  });
}

const SharedDeskView = lazyView(() => import('./views/SharedDeskView.vue'), '共享书桌');
const MriView = lazyView(() => import('./views/MriView.vue'), '潜意识 MRI');
const CodexView = lazyView(() => import('./views/CodexView.vue'), '手札典籍');
const RackHubView = lazyView(() => import('./views/RackHubView.vue'), '机架中枢');

type InstrumentId = 'home' | 'desk' | 'mri' | 'codex' | 'rack';

const NAV_ITEMS: Array<{ id: InstrumentId; label: string; key: string; icon: any }> = [
  { id: 'home', label: '观星台', key: '1', icon: Telescope },
  { id: 'desk', label: '共享书桌', key: '2', icon: LampDesk },
  { id: 'mri', label: '潜意识 MRI', key: '3', icon: Orbit },
  { id: 'codex', label: '手札典籍', key: '4', icon: BookOpen },
  { id: 'rack', label: '机架中枢', key: '5', icon: SlidersHorizontal },
];

const isHostEmbedded = ref(new URLSearchParams(window.location.search).get('embed') === 'host');
const hostHeaderActive = ref(false);
const bridge = ref<PluginBridge | null>(getBridge());
const bridgeChecked = ref(Boolean(bridge.value));
const theme = ref<ThemePolarity>(detectInitialTheme());
const instrument = ref<InstrumentId>('home');
const codexTab = ref<'diaries' | 'thoughts' | 'life'>('diaries');
const rackModule = ref<string>('memory');
const rackSubtab = ref<string>();
const diaryPlace = ref<DiaryPlace>();
provide(diaryPlaceKey, diaryPlace);
const readingOrigin = ref<ReadingOrigin>();
const focusEntry = ref<Pick<ReadingOrigin, 'id' | 'lifePage'>>();
function exploreReading(origin: ReadingOrigin) {
  readingOrigin.value = origin;
  go('mri');
}
function readEntry(tab: ReadingOrigin['tab'], id: string, lifePage?: ReadingOrigin['lifePage']) {
  go('codex', tab);
  focusEntry.value = { id, lifePage };
}
function returnToReading() {
  const origin = readingOrigin.value;
  if (origin) readEntry(origin.tab, origin.id, origin.lifePage);
}
const focusMriNode = ref<string>('');
const paletteOpen = ref(false);
const bridgeReady = ref(false);
const initError = ref('');
const initErrorKind = ref<'unauthorized' | 'error'>('error');
let isDisposed = false;
const statusData = ref<StatusPayload | null>(null);
const deskPreviews = new Map<string, string>();
const deskDrafts = new Map<string, DeskDraft>();
export interface UnconfirmedDismissEntry {
  itemId: string;
  relatedIds: string[];
  initiatedAt: number;
  recheckAttempts: number;
}
const unconfirmedDismisses = reactive(new Map<string, UnconfirmedDismissEntry>());
const deskData = ref<DeskState | null>(null);
const lifeSnippet = ref<LifeOverview | null>(null);
const refreshing = ref(false);
const refreshNonce = ref(0);
const toast = ref<{ tone: 'ok' | 'warn' | 'err'; text: string } | null>(null);
let toastTimer: ReturnType<typeof setTimeout> | undefined;

const connState = computed<'live' | 'warn' | 'err' | 'idle'>(() => {
  if (initError.value) return 'err';
  if (!bridge.value) return bridgeChecked.value ? 'warn' : 'idle';
  if (!bridgeReady.value || !statusData.value) return 'idle';
  return statusData.value?.state === 'inactive' ? 'warn' : 'live';
});

function showToast(tone: 'ok' | 'warn' | 'err', text: string, ttl = 4000) {
  toast.value = { tone, text };
  if (toastTimer) clearTimeout(toastTimer);
  if (ttl > 0) toastTimer = setTimeout(() => { toast.value = null; }, ttl);
}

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

function go(target: InstrumentId, sub?: string) {
  focusEntry.value = undefined;
  if (target !== 'mri') readingOrigin.value = undefined;
  instrument.value = target;
  if (target !== 'mri') {
    focusMriNode.value = '';
  }
  if (target === 'codex' && sub && ['diaries', 'thoughts', 'life'].includes(sub)) {
    codexTab.value = sub as any;
  }
  if (target === 'rack') {
    rackSubtab.value = undefined;
    if (sub) rackModule.value = sub;
  }
  const hashMap: Record<InstrumentId, string> = {
    home: '#overview',
    desk: '#shared-desk',
    mri: '#subconscious-mri',
    codex: `#${codexTab.value}`,
    rack: `#${rackModule.value}`,
  };
  try {
    window.history.replaceState(null, '', hashMap[target]);
  } catch {
    // Ignore history API restrictions in opaque-origin sandboxed iframes
  }
}

function navigateScreen(screen: NavTarget) {
  if (screen === 'overview') return go('home');
  if (screen === 'shared-desk') return go('desk');
  if (screen === 'subconscious-mri') return go('mri');
  if (screen === 'diaries' || screen === 'thoughts' || screen === 'life') return go('codex', screen);
  return go('rack', screen);
}

const RACK_MODULE_IDS = new Set(['memory', 'meme-library', 'qzone', 'drawing', 'media', 'groups', 'routing']);
const RESERVED_IFRAME_QUERY_KEYS = new Set(['theme', 'embed', 'token', 'asset_token']);
let lastAppliedRouteQueryKey = '';
let lastAppliedRouteQuerySeq = -1;

function applyDeepLinkQuery(
  rawQuery?: Record<string, unknown> | null,
  seq?: number,
): boolean {
  if (!rawQuery || typeof rawQuery !== 'object') return false;
  const viewRaw = typeof rawQuery.view === 'string' ? rawQuery.view.trim().toLowerCase() : '';
  const nodeRaw = typeof rawQuery.node === 'string' ? rawQuery.node.trim() : '';
  const key = `${viewRaw}::${nodeRaw}`;
  const hasSeq = typeof seq === 'number' && Number.isFinite(seq);

  if (hasSeq) {
    if (seq === lastAppliedRouteQuerySeq) return false;
    const hadPriorSeq = lastAppliedRouteQuerySeq >= 0;
    lastAppliedRouteQuerySeq = seq;
    lastAppliedRouteQueryKey = key;
    if (!viewRaw && !nodeRaw) {
      if (hadPriorSeq && seq > 0) {
        go('home');
        return true;
      }
      return false;
    }
  } else {
    if (!viewRaw && !nodeRaw) {
      const hadDeepLink = Boolean(lastAppliedRouteQueryKey);
      lastAppliedRouteQueryKey = '';
      if (hadDeepLink) {
        go('home');
        return true;
      }
      return false;
    }
    if (key === lastAppliedRouteQueryKey) return false;
    lastAppliedRouteQueryKey = key;
  }

  const targetsMri =
    (!viewRaw && Boolean(nodeRaw)) ||
    viewRaw === 'mri' ||
    viewRaw === 'subconscious-mri';
  if (targetsMri && nodeRaw) {
    focusMriNode.value = nodeRaw;
  }
  if (!viewRaw && nodeRaw) {
    go('mri');
    return true;
  }
  if (viewRaw === 'home' || viewRaw === 'overview') { go('home'); return true; }
  if (viewRaw === 'desk' || viewRaw === 'shared-desk') { go('desk'); return true; }
  if (viewRaw === 'mri' || viewRaw === 'subconscious-mri') { go('mri'); return true; }
  if (viewRaw === 'codex') { go('codex'); return true; }
  if (viewRaw === 'diaries' || viewRaw === 'thoughts' || viewRaw === 'life') {
    go('codex', viewRaw);
    return true;
  }
  if (viewRaw === 'rack') { go('rack'); return true; }
  if (Object.hasOwn(HASH_ALIASES, viewRaw)) {
    const alias = HASH_ALIASES[viewRaw];
    go('rack', alias.screen);
    rackSubtab.value = alias.subtab;
    try { window.history.replaceState(null, '', '#' + viewRaw); } catch { /* sandboxed frame */ }
    return true;
  }
  if (RACK_MODULE_IDS.has(viewRaw)) {
    go('rack', viewRaw);
    return true;
  }
  return false;
}

function parseInitialRoute() {
  try {
    const params = new URLSearchParams(window.location.search);
    const view = params.get('view') || '';
    const node = params.get('node') || '';
    let hasSafeQuery = false;
    for (const key of params.keys()) {
      if (key && !RESERVED_IFRAME_QUERY_KEYS.has(key.toLowerCase())) {
        hasSafeQuery = true;
        break;
      }
    }
    const initialSeq = hasSafeQuery ? 1 : 0;
    if (applyDeepLinkQuery({ view, node }, initialSeq)) return;
  } catch {
    // ignore URL search parsing errors
  }
  parseHash();
}

function parseHash() {
  const raw = window.location.hash.replace(/^#/, '').trim();
  if (!raw || raw === 'overview') { instrument.value = 'home'; focusMriNode.value = ''; return; }
  const alias = Object.hasOwn(HASH_ALIASES, raw) ? HASH_ALIASES[raw] : undefined;
  const aliased = alias?.screen ?? raw;
  if (aliased === 'shared-desk') { instrument.value = 'desk'; focusMriNode.value = ''; return; }
  if (aliased === 'subconscious-mri') { instrument.value = 'mri'; return; }
  if (aliased === 'diaries' || aliased === 'thoughts' || aliased === 'life') {
    codexTab.value = aliased;
    instrument.value = 'codex';
    focusMriNode.value = '';
    return;
  }
  if (RACK_MODULE_IDS.has(aliased)) {
    rackModule.value = aliased;
    rackSubtab.value = alias?.subtab;
    instrument.value = 'rack';
    focusMriNode.value = '';
  }
}

// A single navigation owns its reads. Preload during the outgoing animation,
// then hand each promise to the entering view exactly once.
let generation = 0;
let writes = 0;
let pendingDeskWrites = 0;
const deskWritePending = ref(false);
let launcherHidden = false;
let sleepTimer: number | undefined;
const pageHidden = ref(document.hidden);
const sleeping = ref(document.hidden);
const scopeGeneration = ref(0);
const authGeneration = ref(0);
let revocations: ReturnType<typeof watchDeskRevocations> | undefined;
const awaitingScope = ref(false);
function startRevocations() {
  revocations?.stop();
  if (!bridge.value || !bridgeReady.value || isDisposed) return;
  revocations = watchDeskRevocations(bridge.value, () => {
    document.dispatchEvent(new CustomEvent('iris:source-revoked', {
      detail: { reason: 'desk_scope_withdrawn' },
    }));
  }, hidden => {
    if (launcherHidden === hidden) return;
    launcherHidden = hidden;
    syncVisibility();
    if (!pageHidden.value && awaitingScope.value) void revocations?.verifyWake();
  }, finishWake);
}
const invalidations = ['iris:auth-changed', 'iris:session-reset', 'iris:source-revoked'];
function clearPage() {
  generation += 1;
  readEpoch += 1;
  dialUpdating.value = false;
  dialStale.value = false;
  lastMood = -Infinity;
  deskPreviews.clear();
  diaryPlace.value = undefined;
  snapshots.clear();
  entering.clear();
  refreshing.value = false;
  statusData.value = null;
  readingOrigin.value = undefined;
  focusEntry.value = undefined;
  focusMriNode.value = '';
  deskData.value = null;
  lifeSnippet.value = null;
  toast.value = null;
  paletteOpen.value = false;
}

// Keep only the latest anonymous local measurements, never page contents.
let wakeStarted: number | undefined;
function measureStage(stage: string, started: number) {
  const name = 'companion.' + stage;
  try {
    performance.clearMeasures(name);
    performance.measure(name, { start: started, end: performance.now() });
  } catch {
    // A WebView without User Timing Level 3 must still recover normally.
  }
}

function syncVisibility() {
  pageHidden.value = document.hidden || launcherHidden;
  if (!bridgeReady.value && initErrorKind.value === 'unauthorized') return;
  if (pageHidden.value) {
    wakeStarted = undefined;
    readEpoch += 1;
    snapshots.clear();
    entering.clear();
    revocations?.cancelWake();
    awaitingScope.value = true;
    if (sleepTimer !== undefined || sleeping.value) return;
    sleepTimer = window.setTimeout(() => {
      sleepTimer = undefined;
      // Leave editors and transactions intact. Scoped desk notes live above
      // the stage and are restored only after a fresh matching desk read.
      if (isDisposed || !(document.hidden || launcherHidden) || writes ||
          instrument.value === 'rack' || document.querySelector('[data-keep-mounted]')) return;
      sleeping.value = true;
      clearPage();
      syncSpotlightListener();
      pushHeaderSlot();
      bridge.value?.updatePresence?.({ active: false, text: '', tone: 'idle',
        route: '/plugin-view/astrbot_plugin_cat_companion/companion' });
    }, 60_000);
    return;
  }
  if (awaitingScope.value) wakeStarted ??= performance.now();
  window.clearTimeout(sleepTimer);
  sleepTimer = undefined;
}

function finishWake() {
  if (isDisposed || document.hidden || launcherHidden || !bridgeReady.value) return;
  awaitingScope.value = false;
  const started = wakeStarted;
  wakeStarted = undefined;
  if (started !== undefined) measureStage('wake.verify', started);
  if (!sleeping.value) return;
  sleeping.value = false;
  syncSpotlightListener();
  void updatePage(false);
  void nextTick(updateNavIndicator);
}

function invalidateScope(event: Event) {
  clearPage();
  scopeGeneration.value += 1;
  const detail = (event as CustomEvent).detail;
  const reason = detail?.reason;
  const identifiedWithdrawal = reason === 'source_revoked' &&
    typeof detail?.itemId === 'string' && detail.itemId.length > 0;
  if (event.type === 'iris:source-revoked' && (identifiedWithdrawal ||
      ['desk_item_dismissed', 'capsule_archived', 'desk_scope_withdrawn'].includes(reason))) {
    // A parent may invalidate any reply. Only plain drafts have no lineage.
    for (const [key, draft] of deskDrafts) if (draft.reply) deskDrafts.delete(key);
    if (typeof detail?.itemId === 'string' && detail.itemId.length > 0) {
      unconfirmedDismisses.delete(detail.itemId);
    }
  } else {
    deskDrafts.clear();
    unconfirmedDismisses.clear();
    clearPersistedSettingsScope(`console:${authGeneration.value}`);
    clearPersistedSettingsScope();
    authGeneration.value += 1;
  }
  if (event.type === 'iris:session-reset' || reason === 'bridge_http_401' || reason === 'http_401') {
    revocations?.stop();
    bridgeReady.value = false;
    launcherHidden = false;
    window.clearTimeout(sleepTimer);
    sleepTimer = undefined;
    pageHidden.value = document.hidden;
    sleeping.value = false;
    awaitingScope.value = false;
    initError.value = '登录状态已失效';
    initErrorKind.value = 'unauthorized';
    bridge.value?.updatePresence?.({
      active: false,
      text: '',
      tone: 'idle',
      route: '/plugin-view/astrbot_plugin_cat_companion/companion',
    });
    return;
  }
  if (event.type === 'iris:auth-changed' && reason === 'context_identity_changed' && initError.value === '登录状态已失效') {
    bridgeReady.value = true;
    initError.value = '';
    initErrorKind.value = 'error';
    syncVisibility();
  }
  if (event.type === 'iris:auth-changed') startRevocations();
  if (bridgeReady.value) void updatePage(false);
}
let disposeContext: (() => void) | undefined;
let disposeHeaderCmd: (() => void) | undefined;
let disposeHostCaps: (() => void) | undefined;

function syncHeaderSlot(active: boolean) {
  if (active === hostHeaderActive.value) return;
  hostHeaderActive.value = active;
  if (active) pushHeaderSlot();
  else bridge.value?.setHeaderSlot?.({ active: false, tabs: [] });
}

function pushHeaderSlot() {
  if (!hostHeaderActive.value || !bridge.value?.setHeaderSlot) return;
  const unread = Number(deskData.value?.unread_inbox || 0);
  bridge.value.setHeaderSlot({
    activeTab: instrument.value,
    tabs: NAV_ITEMS.map((item) => ({
      id: item.id,
      label: item.label,
      ...(item.id === 'desk' && unread > 0 ? { badge: unread } : {}),
    })),
    actions: [
      { id: 'refresh', label: '刷新', icon: 'refresh' },
    ],
  });
}

function pushPresence() {
  if (sleeping.value || !bridge.value?.updatePresence || !bridgeReady.value) return;
  const live = deskData.value?.presence?.status === 'live';
  const moodLabel = deskData.value?.cat_posture?.label || deskData.value?.cat_posture?.mood_tag || '';
  const activity = lifeSnippet.value?.state?.current_activity || '';
  const text = live
    ? [moodLabel || '在线陪伴', activity].filter(Boolean).join(' · ')
    : (activity || (statusData.value?.state === 'inactive' ? '伴生暂停' : '安静守候'));
  const tone: 'ok' | 'warn' | 'idle' = statusData.value?.state === 'inactive'
    ? 'warn'
    : live ? 'ok' : 'idle';
  bridge.value.updatePresence({
    active: true,
    text,
    tone,
    route: '/plugin-view/astrbot_plugin_cat_companion/companion',
  });
}

function onNavigateScreenEvent(event: Event) {
  const detail = (event as CustomEvent).detail;
  const target = typeof detail === 'string' ? detail : detail?.screen;
  if (typeof target === 'string' && target.trim()) {
    navigateScreen(target.trim() as NavTarget);
  }
}
const entering = new Map<string, Promise<unknown>>();
let readEpoch = 0;
function readKey(path: string, params?: Record<string, any>) {
  return JSON.stringify([scopeGeneration.value, readEpoch, path, params ?? null]);
}

const snapshots = new Map<string, Promise<unknown>>();
const snapshotPaths = new Set(['page/desk/state', 'page/mri/snapshot', 'page/memory/diaries']);
function navigationBridge(raw: PluginBridge): PluginBridge {
  return {
    ...raw,
    apiGet<T>(path: string, params?: Record<string, any>) {
      const key = readKey(path, params);
      const first = entering.get(key);
      entering.delete(key);
      if (first) return first as Promise<T>;
      // An in-flight read belongs to this bridge, scope, and read epoch only.
      // No completed results survive, and parameterized summaries can never satisfy a full read.
      const summary = (path === 'page/desk/state' && params?.projection === 'observatory') ||
        (path === 'page/life/overview' && params?.limit === 12) ||
        (path === 'page/status' && (params?.projection === 'summary' || params?.projection === 'health'));
      if (!summary && (!snapshotPaths.has(path) || params)) return raw.apiGet<T>(path, params);
      const active = snapshots.get(key);
      if (active) return active as Promise<T>;
      const pending = raw.apiGet<T>(path, params);
      snapshots.set(key, pending);
      const release = () => { if (snapshots.get(key) === pending) snapshots.delete(key); };
      void pending.then(release, release);
      return pending;
    },
    apiPost<T>(path: string, body?: Record<string, any>) {
      readEpoch += 1;
      entering.clear();
      snapshots.clear();
      const scope = scopeGeneration.value;
      const auth = authGeneration.value;
      const start = generation;
      const isDeskRevokeWrite =
        (path === 'page/desk/item_action' && body?.action === 'dismiss') ||
        path === 'page/desk/capsule/archive';
      let releasedDeskWrite = false;
      const releaseDeskWrite = () => {
        if (!isDeskRevokeWrite || releasedDeskWrite) return;
        releasedDeskWrite = true;
        pendingDeskWrites = Math.max(0, pendingDeskWrites - 1);
        deskWritePending.value = pendingDeskWrites > 0;
      };
      if (isDeskRevokeWrite) {
        pendingDeskWrites += 1;
        deskWritePending.value = true;
      }
      const pending = raw.apiPost<T>(path, body);
      writes++;
      return pending.then(result => {
        releaseDeskWrite();
        // The originating view may already be gone. Deliver only within
        // the original session and only after a confirmed mutation.
        if (!isDisposed && scope === scopeGeneration.value) {
          const response = result as Record<string, unknown> | undefined;
          const dismissed = path === 'page/desk/item_action' && body?.action === 'dismiss' &&
            response?.ok === true && response.action === 'dismiss';
          const archived = path === 'page/desk/capsule/archive' &&
            response?.state === 'archived' && response.capsule_id === body?.capsule_id;
          if (dismissed || archived) {
            const revokedId = dismissed ? body?.id : body?.capsule_id;
            if (typeof revokedId === 'string' && revokedId) {
              unconfirmedDismisses.delete(revokedId);
            }
            document.dispatchEvent(new CustomEvent('iris:source-revoked', { detail: {
              reason: dismissed ? 'desk_item_dismissed' : 'capsule_archived',
              itemId: revokedId,
            } }));
          }
        }
        return result;
      }, err => {
        // Record unconfirmed timeout dismiss BEFORE releasing the global desk write lock
        // so remounts or follow-up GETs never flash the potentially dismissed card.
        const rawErr = err as { code?: string; isTimeout?: boolean; status?: number; message?: string; data?: { code?: string; error?: string } } | null;
        const isTimeout = Boolean(
          rawErr?.isTimeout ||
          rawErr?.code === 'timeout' ||
          rawErr?.data?.code === 'timeout' ||
          rawErr?.data?.error === 'timeout' ||
          rawErr?.status === 408 ||
          rawErr?.status === 504 ||
          /timeout|timed out|超时/i.test(String(rawErr?.message || '')),
        );
        if (
          !isDisposed &&
          auth === authGeneration.value &&
          path === 'page/desk/item_action' &&
          body?.action === 'dismiss' &&
          typeof body?.id === 'string' &&
          body.id &&
          isTimeout
        ) {
          if (!unconfirmedDismisses.has(body.id)) {
            unconfirmedDismisses.set(body.id, {
              itemId: body.id,
              relatedIds: [],
              initiatedAt: Date.now(),
              recheckAttempts: 0,
            });
          }
        }
        releaseDeskWrite();
        throw err;
      }).finally(() => {
        writes--;
        releaseDeskWrite();
        if (auth !== authGeneration.value) return;
        readEpoch += 1;
        snapshots.clear();
        entering.clear();
        if (!path.startsWith('page/desk/')) return;
        if (scope !== scopeGeneration.value) {
          // A concurrent same-session iris:source-revoked remounted the view mid-write.
          // Trigger an authoritative refresh once all desk revocation writes settle.
          if (isDeskRevokeWrite && !deskWritePending.value && (instrument.value === 'desk' || instrument.value === 'home')) {
            void updatePage(false);
          }
          return;
        }
        if (generation !== start && (instrument.value === 'desk' || instrument.value === 'home')) void updatePage(true);
      });
    },
  };
}

function preload(path: string, params?: Record<string, any>) {
  const key = readKey(path, params);
  const task = bridge.value!.apiGet(path, params);
  entering.set(key, task);
  void task.catch(() => {
    if (entering.get(key) === task) entering.delete(key);
  });
}

const dialUpdating = ref(false);
const dialStale = ref(false);
let lastMood = -Infinity;
async function syncDial() {
  if (!bridge.value || !bridgeReady.value || instrument.value !== 'home' || pageHidden.value ||
      refreshing.value || dialUpdating.value || performance.now() - lastMood < 5000) return;
  const seq = generation;
  dialUpdating.value = true;
  lastMood = performance.now();
  try {
    const data = await bridge.value.apiGet<DeskState>('page/desk/state', { projection: 'observatory', origin: 'astrolabe' });
    if (seq !== generation || instrument.value !== 'home') return;
    if (data?.ok) deskData.value = data;
    dialStale.value = !data?.ok;
  } catch {
    if (seq === generation) dialStale.value = true;
  } finally {
    if (seq === generation) dialUpdating.value = false;
  }
}

async function updatePage(manual: boolean) {
  if (sleeping.value || !bridge.value || !bridgeReady.value) return;
  const api = bridge.value;
  const seq = ++generation;
  dialUpdating.value = false;
  const home = instrument.value === 'home';
  entering.clear();
  if (manual) { snapshots.clear(); refreshNonce.value += 1; }
  if (!manual && !home) {
    if (instrument.value === 'desk') {
      if (!deskWritePending.value) preload('page/desk/state');
    } else if (instrument.value === 'mri') {
      preload('page/mri/snapshot');
    } else if (instrument.value === 'codex') {
      if (codexTab.value === 'life') {
        // Returning to a filtered page must not preload the unfiltered timeline.
        if (!focusEntry.value?.lifePage) preload('page/life/overview', { limit: 20, paged: '1' });
      } else {
        preload(codexTab.value === 'diaries' ? 'page/memory/diaries' : 'page/thoughts');
      }
    } else if (instrument.value === 'rack') {
      if (rackModule.value === 'routing') preload('page/model-routes');
      else if (rackModule.value === 'meme-library') preload('page/memes/libraries');
      else if (!rackSubtab.value) preload('page/settings', { section: rackModule.value });
    }
  }
  refreshing.value = true;
  const jobs: Promise<void>[] = [];
  let needsHealth = false;
  if (home) {
    const sent = performance.now();
    jobs.push(api.apiGet<DeskState>('page/desk/state', { projection: 'observatory', origin: 'companion_home' }).then(data => {
      if (generation !== seq) return;
      measureStage('home.request', sent);
      dialStale.value = !data?.ok;
      if (data?.ok) {
        deskData.value = data;
        lastMood = performance.now();
        void nextTick(() => {
          if (seq === generation && !isDisposed) measureStage('home.dom', sent);
        });
      }
    }).catch(() => {
      if (generation === seq) { dialStale.value = true; showToast('warn', '书桌摘要读取失败'); }
    }));
    jobs.push(api.apiGet<LifeOverview>('page/life/overview', { limit: 12 }).then(data => {
      if (generation === seq && data?.state && Array.isArray(data.entries)) lifeSnippet.value = data;
    }).catch(() => {
      if (generation === seq) showToast('warn', '生活摘要读取失败');
    }));
  }
  if (home || manual || !statusData.value) {
    jobs.push(api.apiGet<StatusPayload>('page/status', { projection: 'summary' }).then(data => {
      if (generation !== seq || !data?.state) return;
      statusData.value = data;
      initError.value = '';
      // Older hosts already returned full diagnostics in the first response.
      needsHealth = home && !data.records?.derived_index_health;
    }).catch(() => {
      if (generation === seq && statusData.value === null) initError.value = '状态读取失败';
    }));
  }
  await Promise.allSettled(jobs);
  if (generation !== seq || isDisposed) return;
  refreshing.value = false;
  if (!needsHealth) return;
  // Let Vue publish the visible results before requesting background diagnostics.
  await nextTick();
  if (generation !== seq || isDisposed || sleeping.value) return;
  void api.apiGet<StatusPayload>('page/status', { projection: 'health' }).then(report => {
    if (seq === generation && statusData.value && report?.records?.derived_index_health) {
      statusData.value = { ...statusData.value, records: { ...statusData.value.records,
        derived_index_health: report.records.derived_index_health } };
    }
  }).catch(() => {
    if (seq === generation) showToast('warn', '健康检查暂不可用');
  });
}

function refreshGlobal() {
  void updatePage(true);
}

function onHostShortcutKeydown(e: KeyboardEvent) {
  const hostShortcut = matchHostShellShortcut(e);
  if (!hostShortcut) return;
  if (hostShortcut === 'commandPalette') {
    e.preventDefault();
    if (isHostEmbedded.value && sendHostShortcut('commandPalette', bridge.value)) {
      paletteOpen.value = false;
    } else {
      paletteOpen.value = !paletteOpen.value;
    }
    return;
  }
  if (hostShortcut === 'consoleDrawer' && isHostEmbedded.value) {
    if (sendHostShortcut('consoleDrawer', bridge.value)) {
      e.preventDefault();
    }
  }
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && !paletteOpen.value && instrument.value !== 'home') {
    if (e.defaultPrevented) return;
    const target = e.target as HTMLElement | null;
    if (target && (target.matches('input, textarea, select, [contenteditable="true"]') || target.isContentEditable)) {
      return;
    }
    if (document.querySelector('[role="dialog"], [role="listbox"], .od-sel-menu')) {
      return;
    }
    go('home');
    return;
  }
  if (e.altKey && !e.ctrlKey && !e.metaKey && /^[1-5]$/.test(e.key)) {
    const pick = NAV_ITEMS[Number(e.key) - 1];
    if (pick) {
      e.preventDefault();
      go(pick.id);
    }
  }
}

const navRef = ref<HTMLElement | null>(null);
const navIndStyle = ref<Record<string, string>>({ opacity: '0' });
const navIndReady = ref(false);
let navReadyRaf1 = 0;
let navReadyRaf2 = 0;

function updateNavIndicator() {
  const nav = navRef.value;
  if (!nav) return;
  const activeEl = nav.querySelector('.nso-nav-btn.is-active') as HTMLElement | null;
  if (!activeEl) {
    navIndStyle.value = { opacity: '0' };
    return;
  }
  const nr = nav.getBoundingClientRect();
  const ar = activeEl.getBoundingClientRect();
  navIndStyle.value = {
    opacity: '1',
    width: `${ar.width}px`,
    transform: `translate3d(${ar.left - nr.left + nav.scrollLeft}px, 0, 0)`,
  };
  if (!navIndReady.value && !navReadyRaf1 && !navReadyRaf2) {
    navReadyRaf1 = requestAnimationFrame(() => {
      navReadyRaf1 = 0;
      navReadyRaf2 = requestAnimationFrame(() => {
        navReadyRaf2 = 0;
        navIndReady.value = true;
      });
    });
  }
}

watch([instrument, pageHidden], ([val, hidden]) => {
  // The aurora is a body pseudo-element outside the Vue stage.
  if (hidden) delete document.body.dataset.instrument;
  else document.body.dataset.instrument = val;
  pushHeaderSlot();
}, { immediate: true });

watch([() => deskData.value?.unread_inbox, () => deskData.value?.presence?.status,
  () => deskData.value?.cat_posture?.label, () => lifeSnippet.value?.state?.current_activity,
  () => statusData.value?.state, bridgeReady], () => {
  pushHeaderSlot();
  pushPresence();
});

watch([instrument, () => instrument.value === 'codex' ? codexTab.value :
  instrument.value === 'rack' ? rackModule.value : ''], () => {
  if (bridgeReady.value) void updatePage(false);
  void nextTick(updateNavIndicator);
});

watch(paletteOpen, (open) => {
  if (open && isHostEmbedded.value) {
    bridge.value?.notifyCommandPalette?.(true);
  }
});

let spotRaf = 0;
let lastSpotEvent: PointerEvent | null = null;
const spotReducedMq = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
  ? window.matchMedia('(prefers-reduced-motion: reduce)')
  : null;
const spotCoarseMq = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
  ? window.matchMedia('(pointer: coarse)')
  : null;
let spotListening = false;

function shouldTrackSpotlight(): boolean {
  return !sleeping.value && !spotReducedMq?.matches && !spotCoarseMq?.matches;
}

function onGlobalPointerMove(e: PointerEvent) {
  if (e.pointerType === 'touch' || !shouldTrackSpotlight()) return;
  lastSpotEvent = e;
  if (spotRaf) return;
  spotRaf = requestAnimationFrame(() => {
    spotRaf = 0;
    const ev = lastSpotEvent;
    lastSpotEvent = null;
    if (!ev) return;
    const el = (ev.target as HTMLElement | null)?.closest('.od-spot, .ps-tile, .dk-card, .mb-tile, .mri-card') as HTMLElement | null;
    if (!el) return;
    const r = el.getBoundingClientRect();
    el.style.setProperty('--mx', `${(ev.clientX - r.left).toFixed(1)}px`);
    el.style.setProperty('--my', `${(ev.clientY - r.top).toFixed(1)}px`);
  });
}

function syncSpotlightListener() {
  const enable = shouldTrackSpotlight();
  if (enable && !spotListening) {
    window.addEventListener('pointermove', onGlobalPointerMove, { passive: true });
    spotListening = true;
  } else if (!enable && spotListening) {
    window.removeEventListener('pointermove', onGlobalPointerMove);
    spotListening = false;
    if (spotRaf) {
      cancelAnimationFrame(spotRaf);
      spotRaf = 0;
    }
    lastSpotEvent = null;
  }
}

onMounted(async () => {
  parseInitialRoute();
  document.addEventListener('visibilitychange', syncVisibility);
  syncVisibility();
  window.addEventListener('hashchange', parseHash);
  window.addEventListener('keydown', onHostShortcutKeydown, true);
  window.addEventListener('keydown', onKeydown);
  window.addEventListener('resize', updateNavIndicator);
  syncSpotlightListener();
  spotReducedMq?.addEventListener?.('change', syncSpotlightListener);
  spotCoarseMq?.addEventListener?.('change', syncSpotlightListener);
  document.addEventListener('iris:navigate-screen', onNavigateScreenEvent);
  void nextTick(updateNavIndicator);

  if (!bridge.value) {
    bridge.value = await waitForBridge(3000);
    if (isDisposed) return;
    bridgeChecked.value = true;
  }
  if (!bridge.value || isDisposed) return;
  try {
    if (bridge.value.isEmbedded) {
      isHostEmbedded.value = true;
    }
    disposeHostCaps = bridge.value.onHostCapabilities?.((caps) => {
      if (isDisposed) return;
      isHostEmbedded.value = true;
      if (typeof caps.headerSlot === 'boolean') syncHeaderSlot(caps.headerSlot);
    });
    if (isHostEmbedded.value) {
      if (bridge.value.hostHeaderSlot) {
        hostHeaderActive.value = true;
      }
      disposeHeaderCmd = bridge.value.onHeaderCommand?.(({ kind, id }) => {
        if (kind === 'tab' && NAV_ITEMS.some((item) => item.id === id)) {
          go(id as InstrumentId);
        } else if (kind === 'action') {
          if (id === 'search') paletteOpen.value = true;
          else if (id === 'close-palette') paletteOpen.value = false;
          else if (id === 'refresh') refreshGlobal();
        }
      });
    }
    await bridge.value.ready();
    if (isDisposed) return;
    bridge.value = navigationBridge(bridge.value);
    for (const name of invalidations) document.addEventListener(name, invalidateScope);
    disposeContext = bridge.value.onContext?.((ctx: any) => {
      if (ctx?.isEmbedded === true) {
        isHostEmbedded.value = true;
      }
      if (typeof ctx?.isDark === 'boolean') {
        const next: ThemePolarity = ctx.isDark ? 'dark' : 'light';
        theme.value = next;
        applyTheme(next, false);
      }
      if (typeof ctx?.hostHeaderSlot === 'boolean' && isHostEmbedded.value) {
        syncHeaderSlot(ctx.hostHeaderSlot);
      }
      if (ctx?.routeQuery && typeof ctx.routeQuery === 'object') {
        applyDeepLinkQuery(
          ctx.routeQuery,
          typeof ctx.routeQuerySeq === 'number' ? ctx.routeQuerySeq : undefined,
        );
      }
    });
    if (isHostEmbedded.value && (hostHeaderActive.value || bridge.value.hostHeaderSlot)) {
      hostHeaderActive.value = true;
      pushHeaderSlot();
    }
    bridgeReady.value = true;
    startRevocations();
    await updatePage(false);
    if (isDisposed) return;
    pushPresence();
  } catch (err: any) {
    if (isDisposed) return;
    initError.value = err?.message || '初始化失败';
    initErrorKind.value = /401|unauth|登录/i.test(initError.value) ? 'unauthorized' : 'error';
    showToast('err', `初始化失败：${initError.value}`, 0);
  }
});

onBeforeUnmount(() => {
  isDisposed = true;
  document.removeEventListener('visibilitychange', syncVisibility);
  window.clearTimeout(sleepTimer);
  revocations?.stop();
  generation += 1;
  snapshots.clear();
  entering.clear();
  for (const name of invalidations) document.removeEventListener(name, invalidateScope);
  document.removeEventListener('iris:navigate-screen', onNavigateScreenEvent);
  if (typeof disposeContext === 'function') disposeContext();
  if (typeof disposeHeaderCmd === 'function') disposeHeaderCmd();
  if (typeof disposeHostCaps === 'function') disposeHostCaps();
  syncHeaderSlot(false);
  window.removeEventListener('hashchange', parseHash);
  window.removeEventListener('keydown', onHostShortcutKeydown, true);
  window.removeEventListener('keydown', onKeydown);
  window.removeEventListener('resize', updateNavIndicator);
  spotReducedMq?.removeEventListener?.('change', syncSpotlightListener);
  spotCoarseMq?.removeEventListener?.('change', syncSpotlightListener);
  if (spotListening) {
    window.removeEventListener('pointermove', onGlobalPointerMove);
    spotListening = false;
  }
  delete document.body.dataset.instrument;
  if (spotRaf) cancelAnimationFrame(spotRaf);
  if (navReadyRaf1) cancelAnimationFrame(navReadyRaf1);
  if (navReadyRaf2) cancelAnimationFrame(navReadyRaf2);
  if (toastTimer) clearTimeout(toastTimer);
});
</script>

<template>
  <div v-if="!sleeping" v-show="!awaitingScope" class="nso-root">
    <!-- Single 44px In-Flow Instrument Bar (hidden when Dashboard hosts the Bridge v2 Header Slot) -->
    <header v-if="!hostHeaderActive" class="nso-topbar">
      <button
        type="button"
        class="nso-brand"
        title="返回观星台 (Esc)"
        aria-label="返回观星台"
        @click="go('home')"
      >
        <svg viewBox="0 0 24 24" class="nso-brand-dot" aria-hidden="true">
          <circle cx="12" cy="12" r="10" :fill="theme === 'dark' ? '#0B0E17' : '#FFFFFF'" stroke="var(--accent-indigo)" stroke-width="1.6" />
          <circle cx="12" cy="12" r="3.6" fill="var(--accent-gold)" />
        </svg>
        <span class="nso-brand-text mono">窗边书房</span>
      </button>

      <nav ref="navRef" class="nso-nav" aria-label="主仪器导航">
        <span class="nso-nav-indicator" :class="{ 'is-ready': navIndReady }" :style="navIndStyle" aria-hidden="true" />
        <button
          v-for="item in NAV_ITEMS"
          :key="item.id"
          type="button"
          class="nso-nav-btn"
          :class="{ 'is-active': instrument === item.id }"
          :aria-current="instrument === item.id ? 'page' : undefined"
          :aria-label="item.label"
          :title="`${item.label} (Alt+${item.key})`"
          @click="go(item.id)"
        >
          <component :is="item.icon" :size="14" />
          <span class="nso-nav-label">{{ item.label }}</span>
        </button>
      </nav>

      <div class="nso-tools">
        <span class="nso-led" :title="connState === 'live' ? '系统在线' : '状态检查'">
          <StatusLed :state="connState" :size="6" />
        </span>
        <button type="button" class="nso-tool-btn" title="快速跳转 (Ctrl+K)" aria-label="快速跳转" @click="paletteOpen = true">
          <Search :size="14" />
        </button>
        <button
          v-if="!isHostEmbedded"
          type="button"
          class="nso-tool-btn"
          :title="theme === 'dark' ? '切换日光陶瓷' : '切换午夜仪器'"
          aria-label="切换主题"
          @click="toggleTheme"
        >
          <Sun v-if="theme === 'dark'" :size="14" />
          <Moon v-else :size="14" />
        </button>
        <button type="button" class="nso-tool-btn" :disabled="refreshing || !bridgeReady" title="刷新" aria-label="刷新" @click="refreshGlobal">
          <RefreshCw :size="14" :class="{ 'is-spinning': refreshing }" />
        </button>
      </div>
    </header>

    <!-- Full-height In-Flow Stage -->
    <main :key="scopeGeneration" class="nso-stage">
      <div v-if="!bridge && bridgeChecked" class="nso-banner">
        <AlertTriangle :size="14" />
        <span>当前未检测到 AstrBot 桥接环境（仅展示界面框架）。</span>
      </div>
      <div v-else-if="initError" class="nso-banner" role="alert" :data-error-kind="initErrorKind">
        <AlertTriangle :size="14" />
        <span>{{ initError }}</span>
      </div>

      <Transition v-if="!initError || initErrorKind !== 'unauthorized'" name="nso-view">
        <ObservatoryStageView
          v-if="instrument === 'home'"
          key="home"
          :backgrounded="pageHidden"
          :theme="theme"
          :status="statusData"
          :desk="deskData"
          :life="lifeSnippet"
          :updating="dialUpdating" :stale="dialStale" @sync="syncDial"
          @go="go"
          @read-life="readEntry('life', $event)"
        />
        <SharedDeskView
          v-else-if="instrument === 'desk'"
          key="desk"
          :drafts="deskDrafts"
          :previews="deskPreviews"
          :unconfirmed-dismisses="unconfirmedDismisses"
          :bridge="bridge"
          :bridge-ready="bridgeReady"
          :write-pending="deskWritePending"
          :theme="theme"
          :refresh-nonce="refreshNonce"
          @navigate="navigateScreen"
          @toast="showToast"
        />
      <MriView
        v-else-if="instrument === 'mri'"
        key="mri"
        :backgrounded="pageHidden"
        :bridge="bridge"
        :bridge-ready="bridgeReady"
        :theme="theme"
        :refresh-nonce="refreshNonce"
        :focus-node-id="focusMriNode"
        :origin="readingOrigin"
        @return-reading="returnToReading"
        @focus-consumed="focusMriNode = ''"
        @navigate="navigateScreen"
        @toast="showToast"
      />
      <CodexView
        v-else-if="instrument === 'codex'"
        key="codex"
        :bridge="bridge"
        :bridge-ready="bridgeReady"
        :refresh-nonce="refreshNonce"
        :initial-tab="codexTab"
        :focus-entry="focusEntry"
        @explore="exploreReading"
        :desk="deskData"
        @choose="go('codex', $event)"
        @toast="showToast"
      />
      <RackHubView
        v-else
        key="rack"
        :scope-key="`console:${authGeneration}`"
        :bridge="bridge"
        :bridge-ready="bridgeReady"
        :theme="theme"
        :refresh-nonce="refreshNonce"
        :initial-module="rackModule"
        :initial-subtab="rackSubtab"
        @choose="go('rack', $event)"
        @saved="refreshGlobal"
        @toast="showToast"
      />
      </Transition>
    </main>

    <!-- Toast -->
    <Transition name="nso-toast">
      <div
        v-if="toast"
        class="nso-toast"
        :class="`tone-${toast.tone}`"
        :role="toast.tone === 'err' ? 'alert' : 'status'"
        :aria-live="toast.tone === 'err' ? 'assertive' : 'polite'"
      >
        <span>{{ toast.text }}</span>
        <button type="button" aria-label="关闭" @click="toast = null"><X :size="13" /></button>
      </div>
    </Transition>

    <CommandPalette
      :open="paletteOpen"
      :theme="theme"
      @close="paletteOpen = false"
      @navigate="navigateScreen"
      @toggle-theme="toggleTheme"
      @refresh="refreshGlobal"
    />
  </div>
</template>

<style scoped>
.nso-root {
  position: relative;
  height: 100%;
  width: 100%;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

/* Single 44px In-Flow Top Instrument Bar */
.nso-topbar {
  height: 44px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 12px;
  background: color-mix(in srgb, var(--bg-rail) 84%, transparent);
  backdrop-filter: saturate(150%) blur(12px);
  -webkit-backdrop-filter: saturate(150%) blur(12px);
  border-bottom: 1px solid var(--border-subtle);
  box-shadow: inset 0 -1px 0 color-mix(in srgb, var(--text-primary) 3%, transparent);
  z-index: 40;
}

.nso-brand {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 3px 6px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--text-primary);
  flex-shrink: 0;
  transition: background-color 150ms var(--ease-out), transform 150ms var(--spring-snappy);
}
.nso-brand:hover { background: var(--bg-hover); }
.nso-brand:active { transform: scale(0.96); }
.nso-brand-dot {
  width: 20px;
  height: 20px;
  display: block;
  transition: transform 280ms var(--spring-snappy);
}
.nso-brand:hover .nso-brand-dot { transform: rotate(24deg) scale(1.06); }
.nso-brand-text {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--text-primary);
}

.nso-nav {
  position: relative;
  display: flex;
  align-items: center;
  gap: 3px;
  min-width: 0;
  flex: 1;
  overflow-x: auto;
  scrollbar-width: none;
}
.nso-nav::-webkit-scrollbar { display: none; }

.nso-nav-indicator {
  position: absolute;
  top: 0;
  left: 0;
  height: 30px;
  border-radius: 8px;
  border: 1px solid var(--border-strong);
  background: var(--bg-surface);
  box-shadow: var(--specular-top), 0 4px 14px -6px rgba(0, 0, 0, 0.25);
  pointer-events: none;
  z-index: 0;
}
.nso-nav-indicator.is-ready {
  transition: transform 340ms cubic-bezier(0.2, 0, 0, 1), width 320ms cubic-bezier(0.2, 0, 0, 1), opacity 180ms ease;
}
.nso-nav-indicator::after {
  content: "";
  position: absolute;
  left: 10px;
  right: 10px;
  bottom: 1px;
  height: 2px;
  border-radius: 2px;
  background: linear-gradient(90deg, var(--accent-indigo), var(--accent-cyan));
  box-shadow: 0 0 8px color-mix(in srgb, var(--accent-indigo) 60%, transparent);
}

.nso-nav-btn {
  position: relative;
  z-index: 1;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 30px;
  padding: 0 10px;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  flex-shrink: 0;
  transition: background-color 250ms cubic-bezier(.28, .52, .24, 1), color 250ms cubic-bezier(.28, .52, .24, 1), transform 150ms var(--spring-snappy);
}
.nso-nav-btn:active { transform: scale(0.95); }
.nso-nav-btn:hover:not(.is-active) {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.nso-nav-btn.is-active {
  color: var(--text-primary);
  font-weight: 600;
}

.nso-tools {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
}
.nso-led {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
}
.nso-tool-btn {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  border: 0;
  background: transparent;
  color: var(--text-secondary);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  transition: background-color 150ms var(--ease-out), color 150ms ease, transform 160ms var(--spring-snappy);
}
.nso-tool-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.nso-tool-btn:active:not(:disabled) { transform: scale(0.9); }
.nso-tool-btn:disabled { opacity: 0.45; }
.nso-brand:focus-visible,
.nso-nav-btn:focus-visible,
.nso-tool-btn:focus-visible,
.nso-toast button:focus-visible {
  outline: 2px solid var(--border-focus);
  outline-offset: 2px;
}

.nso-stage {
  position: relative;
  flex: 1;
  min-height: 0;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.nso-stage.is-scroll {
  overflow-y: auto;
  display: block;
}

.nso-stage :deep(.nso-chunk-state) {
  flex: 1;
  min-height: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 24px;
  color: var(--text-muted);
  font-size: 13px;
}

.nso-stage :deep(.nso-chunk-card) {
  width: min(400px, 100%);
  padding: 20px 22px;
  border-radius: 14px;
  border: 1px solid var(--border-strong);
  background: var(--bg-surface);
  box-shadow: var(--specular-top), var(--shadow-card);
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
}

.nso-stage :deep(.nso-chunk-icon) {
  color: var(--accent-gold);
}

.nso-stage :deep(.nso-chunk-title) {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}

.nso-stage :deep(.nso-chunk-desc) {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--text-secondary);
}

.nso-stage :deep(.nso-chunk-actions) {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}

.nso-banner {
  margin: 10px 14px 0;
  padding: 7px 12px;
  border-radius: 10px;
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  background: var(--accent-gold-soft);
  border: 1px solid color-mix(in srgb, var(--accent-gold) 35%, transparent);
  color: var(--accent-gold);
}

.nso-toast {
  position: fixed;
  bottom: 18px;
  right: 18px;
  z-index: 120;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 13px;
  border-radius: 12px;
  font-size: 12.5px;
  font-weight: 500;
  border: 1px solid var(--border-strong);
  background: color-mix(in srgb, var(--bg-surface) 88%, transparent);
  backdrop-filter: saturate(145%) blur(14px);
  -webkit-backdrop-filter: saturate(145%) blur(14px);
  box-shadow: var(--specular-top), var(--shadow-float);
}
.nso-toast.tone-ok { border-color: color-mix(in srgb, var(--status-ok) 45%, transparent); color: var(--status-ok); }
.nso-toast.tone-warn { border-color: color-mix(in srgb, var(--status-warn) 45%, transparent); color: var(--status-warn); }
.nso-toast.tone-err { border-color: color-mix(in srgb, var(--status-err) 45%, transparent); color: var(--status-err); }
.nso-toast button { border: 0; background: transparent; color: inherit; display: inline-flex; padding: 0; }

.nso-view-enter-active {
  position: relative;
  z-index: 1;
  transition: opacity 240ms cubic-bezier(0.16, 1, 0.3, 1), transform 300ms cubic-bezier(0.16, 1, 0.3, 1);
}
.nso-view-leave-active {
  display: none !important;
}
.nso-view-enter-from {
  opacity: 0;
  transform: translateY(10px) scale(0.994);
}

.nso-toast-enter-active {
  transition: opacity 220ms var(--ease-out), transform 220ms var(--ease-out);
}
.nso-toast-leave-active {
  transition: opacity 140ms var(--ease-out), transform 140ms var(--ease-out);
}
.nso-toast-enter-from {
  opacity: 0;
  transform: translateY(10px) scale(0.97);
}
.nso-toast-leave-to {
  opacity: 0;
  transform: translateY(6px) scale(0.98);
}

.is-spinning { animation: nso-spin 0.8s linear infinite; }
@keyframes nso-spin { to { transform: rotate(360deg); } }

@media (max-width: 900px) {
  .nso-brand-text { display: none; }
}
@media (max-width: 720px) {
  .nso-nav-label { display: none; }
  .nso-nav-btn { padding: 0 9px; }
  .nso-topbar { gap: 6px; padding: 0 8px; }
}

@media print {
  .nso-root {
    height: auto !important;
    min-height: 0 !important;
    overflow: visible !important;
    background: #fff !important;
  }
  .nso-topbar,
  .nso-toast,
  .nso-banner {
    display: none !important;
  }
  .nso-stage {
    height: auto !important;
    overflow: visible !important;
    padding: 0 !important;
  }
}
</style>

<style>
@media print {
  html,
  body,
  #app {
    height: auto !important;
    min-height: 0 !important;
    overflow: visible !important;
    background: #fff !important;
    color: #111 !important;
  }
}
</style>
