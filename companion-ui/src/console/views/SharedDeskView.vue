<script lang="ts">
// Neutral geometry-only hint across a scopeGeneration remount during card revocation.
// Contains no card text, IDs, media, or account data, and is wiped on auth/session reset.
interface RevokeGeometryHint {
  height: number;
  count: number;
  scrollTop: number;
  listMode: boolean;
  expiresAt: number;
}
let pendingRevokeGeometry: RevokeGeometryHint | null = null;
function clearRevokeGeometry() {
  pendingRevokeGeometry = null;
}
function setRevokeGeometry(height: number, count: number, scrollTop = 0, listMode = false) {
  pendingRevokeGeometry = {
    height: Math.max(0, Math.round(height)),
    count: Math.min(8, Math.max(1, Math.round(count))),
    scrollTop: Math.max(0, Math.round(scrollTop)),
    listMode: Boolean(listMode),
    expiresAt: Date.now() + 10_000,
  };
}
function consumeRevokeGeometry(): { height: number; count: number; scrollTop: number; listMode: boolean } {
  const hint = pendingRevokeGeometry;
  pendingRevokeGeometry = null;
  if (!hint || Date.now() > hint.expiresAt) return { height: 0, count: 0, scrollTop: 0, listMode: false };
  return { height: hint.height, count: hint.count, scrollTop: hint.scrollTop, listMode: hint.listMode };
}
if (typeof document !== 'undefined') {
  document.addEventListener('iris:session-reset', clearRevokeGeometry, true);
  document.addEventListener('iris:auth-changed', clearRevokeGeometry, true);
}
</script>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch, shallowRef } from 'vue';
import { useDelayedLoading } from '../../../../dashboard/src/utils/livingMotion';
import {
  Coffee,
  PawPrint,
  Cookie,
  ExternalLink,
  Hand,
  LampDesk,
  LayoutGrid,
  List,
  Mail,
  MoonStar,
  PenLine,
  Pin,
  PinOff,
  RefreshCw,
  Reply,
  Search,
  Send,
  Sparkles,
  Trash2,
  X,
  MessageCircleHeart,
  Music,
  Feather,
  StickyNote,
  Bookmark,
  Image as ImageIcon,
} from '@lucide/vue';
import {
  formatRelativeTime,
  safeDataOrBlobImage,
  safeExternalUrl,
  type PluginBridge,
  type ThemePolarity,
} from '@shared/bridge';
import type { DeskDraft, DeskItem, DeskState, DreamCard, ScreenId } from '@shared/types';
import { CAPSULE_LABELS, MOOD_LABELS, mapLabel } from '@shared/labels';
import EmptyState from '@shared/components/EmptyState.vue';
import StatusLed from '@shared/components/StatusLed.vue';

interface UnconfirmedDismissEntry {
  itemId: string;
  relatedIds: string[];
  initiatedAt: number;
  recheckAttempts: number;
}

const props = defineProps<{
  bridge: PluginBridge | null;
  bridgeReady: boolean;
  writePending?: boolean;
  theme: ThemePolarity;
  refreshNonce: number;
  drafts: Map<string, DeskDraft>;
  previews: Map<string, string>;
  unconfirmedDismisses?: Map<string, UnconfirmedDismissEntry>;
}>();

const localUnconfirmedDismisses = reactive(new Map<string, UnconfirmedDismissEntry>());
const unconfirmedDismissMap = computed(() => props.unconfirmedDismisses ?? localUnconfirmedDismisses);
const MAX_AUTO_RECHECK_ATTEMPTS = 2;
let unconfirmedRecheckTimer: ReturnType<typeof setTimeout> | null = null;

function itemReferencesId(item: DeskItem | null | undefined, targetId: string): boolean {
  if (!item || !targetId) return false;
  if (item.reply_to === targetId || item.source_ref === targetId) return true;
  const payload = (item.payload && typeof item.payload === 'object' ? item.payload : {}) as Record<string, any>;
  if (
    payload.reply_to === targetId ||
    payload.source_ref === targetId ||
    payload.parent_id === targetId
  ) {
    return true;
  }
  const refs = [
    ...(Array.isArray(item.source_refs) ? item.source_refs : []),
    ...(Array.isArray(payload.source_refs) ? payload.source_refs : []),
  ];
  return refs.some((ref: any) => ref && (ref.source_id === targetId || ref.id === targetId));
}

function collectRelatedItemIds(targetId: string): string[] {
  const list = Array.isArray(desk.value?.items) ? desk.value!.items! : [];
  const related: string[] = [];
  for (const row of list) {
    if (row?.id && row.id !== targetId && itemReferencesId(row, targetId)) {
      related.push(row.id);
    }
  }
  return related;
}

function isUnconfirmedDismiss(item: DeskItem | null | undefined): boolean {
  if (!item?.id || unconfirmedDismissMap.value.size === 0) return false;
  if (unconfirmedDismissMap.value.has(item.id)) return true;
  for (const entry of unconfirmedDismissMap.value.values()) {
    if (entry.relatedIds.includes(item.id) || itemReferencesId(item, entry.itemId)) {
      return true;
    }
  }
  return false;
}

function recordUnconfirmedDismiss(itemId: string, relatedIds: string[]) {
  if (!itemId) return;
  const existing = unconfirmedDismissMap.value.get(itemId);
  if (existing) {
    const merged = Array.from(new Set([...existing.relatedIds, ...relatedIds]));
    existing.relatedIds = merged;
  } else {
    unconfirmedDismissMap.value.set(itemId, {
      itemId,
      relatedIds: Array.from(new Set(relatedIds)),
      initiatedAt: Date.now(),
      recheckAttempts: 0,
    });
  }
}

function clearUnconfirmedRecheckTimer() {
  if (unconfirmedRecheckTimer) {
    clearTimeout(unconfirmedRecheckTimer);
    unconfirmedRecheckTimer = null;
  }
}

function scheduleUnconfirmedRecheck() {
  clearUnconfirmedRecheckTimer();
  if (closed || unconfirmedDismissMap.value.size === 0) return;
  const needsAuto = Array.from(unconfirmedDismissMap.value.values()).some(
    (entry) => entry.recheckAttempts < MAX_AUTO_RECHECK_ATTEMPTS,
  );
  if (!needsAuto) return;
  unconfirmedRecheckTimer = setTimeout(() => {
    unconfirmedRecheckTimer = null;
    if (closed || isWriteLocked.value || unconfirmedDismissMap.value.size === 0) return;
    let bumped = false;
    for (const entry of unconfirmedDismissMap.value.values()) {
      if (entry.recheckAttempts < MAX_AUTO_RECHECK_ATTEMPTS) {
        entry.recheckAttempts += 1;
        bumped = true;
      }
    }
    if (bumped) void load();
  }, 1500);
}

function reconcileUnconfirmedDismisses(fetchedItems: DeskItem[]) {
  if (unconfirmedDismissMap.value.size === 0) {
    clearUnconfirmedRecheckTimer();
    return;
  }
  const presentIds = new Set(fetchedItems.map((row) => row.id));
  for (const [id, entry] of Array.from(unconfirmedDismissMap.value.entries())) {
    if (!presentIds.has(id)) {
      unconfirmedDismissMap.value.delete(id);
    } else {
      // Also capture any newly observed items referencing the unconfirmed dismiss ID.
      for (const row of fetchedItems) {
        if (row.id !== id && itemReferencesId(row, id) && !entry.relatedIds.includes(row.id)) {
          entry.relatedIds.push(row.id);
        }
      }
    }
  }
  if (unconfirmedDismissMap.value.size === 0) {
    clearUnconfirmedRecheckTimer();
  } else {
    scheduleUnconfirmedRecheck();
  }
}

function recheckUnconfirmedDismiss() {
  if (loading.value || isWriteLocked.value) return;
  clearUnconfirmedRecheckTimer();
  void load();
}

const emit = defineEmits<{
  navigate: [screen: ScreenId];
  toast: [tone: 'ok' | 'warn' | 'err', text: string];
}>();

const deskBg = computed(() =>
  props.theme === 'dark' ? './scenes/atelier-desk-dark.webp' : './scenes/atelier-desk-light.webp',
);

const desk = shallowRef<DeskState | null>(null);
const loading = ref(false);
const hasLoaded = ref(false);
const loadError = ref('');
const showProgress = useDelayedLoading(() => !hasLoaded.value && !loadError.value);
const sideTab = ref<'compose' | 'capsules' | 'dreams'>('compose');
const sideOpen = ref(false);
const composeInputEl = ref<HTMLTextAreaElement | null>(null);
const activeItem = ref<DeskItem | null>(null);
const lightboxUrl = ref('');
let modalRevision = 0;
let modalReturnFocusEl: HTMLElement | null = null;
const mediaUrls = ref<Record<string, string>>(Object.create(null));
const failedMedia = ref(new Set<string>());

function previewId(item: DeskItem): string {
  return JSON.stringify([desk.value?.draft_scope, item.id, item.version, mediaCacheKey(item)]);
}

function mediaFailed(item: DeskItem) {
  const key = mediaCacheKey(item);
  failedMedia.value.add(key);
  delete mediaUrls.value[key];
  props.previews.delete(previewId(item));
}
const loadingMedia = new Set<string>();

// View mode (Gallery / Compact List) + day-100 search filter
const VIEW_MODE_KEY = 'iris:desk-view-mode';
function readInitialViewMode(): 'gallery' | 'list' {
  try {
    return window.localStorage.getItem(VIEW_MODE_KEY) === 'list' ? 'list' : 'gallery';
  } catch {
    return 'gallery';
  }
}
const viewMode = ref<'gallery' | 'list'>(readInitialViewMode());
const searchQuery = ref('');
function setViewMode(mode: 'gallery' | 'list') {
  viewMode.value = mode;
  try {
    window.localStorage.setItem(VIEW_MODE_KEY, mode);
  } catch {
    // ignore storage limits in sandboxed iframes
  }
}

// Tactile ritual glow ripple
type DeskEffect = 'warm_drink' | 'pat' | 'snack' | 'posted' | 'reply' | 'seal';
const ritualGlowKind = ref<DeskEffect | ''>('');
const deliveredId = ref('');
const deliveryText: Record<string, string> = {
  unread: '已放在桌上', seen: '猫猫看过了', replied: '她给你回信了',
  offline_placeholder: '离线占位', companion_reply: '猫猫的回信',
};
function delivery(item: DeskItem) {
  return deliveryText[item.delivery_state || ''] || '';
}
const ritualGlowKey = ref(0);
const initialRevokeGeometry = consumeRevokeGeometry();
const revokingHeight = ref(initialRevokeGeometry.height);
const revokingPlaceholderCount = ref(initialRevokeGeometry.count);
const revokingListMode = ref(initialRevokeGeometry.listMode);
let savedRevokeScrollTop = initialRevokeGeometry.scrollTop;
const deskCanvasEl = ref<HTMLElement | null>(null);
const deskStageHost = ref<HTMLElement | null>(null);

function captureRevokeVeil(dropCount = 0) {
  const hostEl = deskStageHost.value;
  const canvasEl = deskCanvasEl.value;
  const measuredHeight = hostEl ? Math.round(hostEl.getBoundingClientRect().height) : 0;
  const measuredScrollTop = canvasEl ? Math.round(canvasEl.scrollTop) : 0;
  const alreadyVeiled = revokingPlaceholderCount.value > 0;
  const nextHeight = alreadyVeiled
    ? Math.max(revokingHeight.value, measuredHeight)
    : measuredHeight;
  const nextScrollTop = alreadyVeiled
    ? Math.max(savedRevokeScrollTop, measuredScrollTop)
    : measuredScrollTop;
  const nextCount = alreadyVeiled
    ? revokingPlaceholderCount.value
    : Math.min(8, Math.max(1, filteredItems.value.length - dropCount));
  const isList = alreadyVeiled ? revokingListMode.value : viewMode.value === 'list';
  setRevokeGeometry(nextHeight, nextCount, nextScrollTop, isList);
  revokingHeight.value = nextHeight;
  revokingPlaceholderCount.value = nextCount;
  revokingListMode.value = isList;
  savedRevokeScrollTop = nextScrollTop;
}

function clearRevokeVeil() {
  clearRevokeGeometry();
  revokingHeight.value = 0;
  revokingPlaceholderCount.value = 0;
  revokingListMode.value = false;
  savedRevokeScrollTop = 0;
}

function applyVeilPurge() {
  // Advance readVersion immediately so any earlier in-flight GET (success or error)
  // cannot clear the veil or write pre-revocation cards/replies/media back into view.
  readVersion++;
  loading.value = false;
  // Immediately mask and drop all potentially stale content, images, replies, and open detail.
  if (activeItem.value) closeItemModal();
  if (desk.value) desk.value = { ok: true, draft_scope: desk.value.draft_scope, items: [] };
  if (draft.value.reply) {
    draft.value = { ...draft.value, reply: undefined };
  }
  hasLoaded.value = false;
  confirmRemove.value = null;
  mediaEpoch++;
  mediaUrls.value = Object.create(null);
  props.previews.clear();
  failedMedia.value.clear();
  pending.clear();
  opened.value = null;
  capsules.value = [];
  capsuleEpoch++;
}

function restoreRevokeScrollAnchor() {
  const target = savedRevokeScrollTop;
  if (target <= 0 || !deskCanvasEl.value) return;
  const maxScroll = Math.max(0, deskCanvasEl.value.scrollHeight - deskCanvasEl.value.clientHeight);
  deskCanvasEl.value.scrollTop = Math.min(target, maxScroll);
}

function handleSourceRevokedBeforeRemount() {
  if (closed) return;
  captureRevokeVeil(0);
  applyVeilPurge();
}
let ritualGlowTimer: ReturnType<typeof setTimeout> | null = null;
function triggerRitualGlow(kind: DeskEffect) {
  if (ritualGlowTimer) clearTimeout(ritualGlowTimer);
  ritualGlowKind.value = kind;
  ritualGlowKey.value += 1;
  ritualGlowTimer = setTimeout(() => {
    ritualGlowKind.value = '';
    ritualGlowTimer = null;
    deliveredId.value = '';
  }, kind === 'warm_drink' ? 4800 : 2200);
}

// Stationery drawer helper
function openDrawer(tab: 'compose' | 'capsules' | 'dreams' = 'compose', focusCompose = false) {
  sideTab.value = tab;
  sideOpen.value = true;
  if (tab === 'capsules') void loadCapsules();
  if (focusCompose && tab === 'compose') {
    void nextTick(() => {
      composeInputEl.value?.focus({ preventScroll: true });
    });
  }
}

// Composer
const draft = ref<DeskDraft>({ text: '', link: '' });
const alternate = ref<typeof draft.value>();
const replyCard = computed(() => {
  const target = draft.value.reply;
  return target && desk.value?.items?.find(row =>
    row.id === target.id && row.version === target.version
  );
});
function setReply(reply?: DeskDraft['reply']) {
  draft.value = { ...draft.value, reply, receipt: undefined };
}
function swapDraft() {
  const scope = desk.value?.draft_scope;
  if (!scope || !alternate.value || dropping.value) return;
  const current = draft.value;
  draft.value = alternate.value;
  alternate.value = current.text || current.link || current.photo || current.reply ? current : undefined;
  if (alternate.value) props.drafts.set('previous:' + scope, alternate.value);
  else props.drafts.delete('previous:' + scope);
}
const noteText = computed({ get: () => draft.value.text, set: (text: string) => {
  draft.value = { ...draft.value, text, receipt: undefined };
} });
const noteLink = computed({ get: () => draft.value.link, set: (link: string) => {
  draft.value = { ...draft.value, link, receipt: undefined };
} });
watch(draft, value => {
  if (!closed && desk.value?.draft_scope) props.drafts.set(desk.value.draft_scope, value);
}, { flush: 'sync' });
const confirmRemove = shallowRef<DeskItem | null>(null);
let readVersion = 0;
const pendingWriteCount = ref(0);
const isWriteLocked = computed(() => pendingWriteCount.value > 0 || Boolean(props.writePending));
const dismissInFlight = ref(false);
const dismissingIds = new Set<string>();
let pendingRefreshAfterWrite = false;
let pendingCapsuleRefreshAfterWrite = false;
const dropping = ref(false);
const replying = ref(false);
const ritualBusy = ref('');

// Capsules
const capsules = ref<any[]>([]);
const capsuleTitle = ref('');
const capsuleBody = ref('');
const capsuleBusy = ref(false);
const opened = shallowRef<any>(null);
const archiveId = ref('');
const capsuleError = ref(false);
const capsulesLoaded = ref(false);
let sealRequest = '';
let capsuleEpoch = 0;

const items = computed<DeskItem[]>(() => {
  const list = Array.isArray(desk.value?.items) ? [...desk.value!.items!] : [];
  const byNewest = (a: DeskItem, b: DeskItem) => Number(b?.created_at || 0) - Number(a?.created_at || 0);
  return [
    ...list.filter((i) => i.pinned === true).sort(byNewest),
    ...list.filter((i) => i.pinned !== true).sort(byNewest),
  ];
});

const dreams = computed<DreamCard[]>(() =>
  Array.isArray(desk.value?.dream_cards) ? desk.value!.dream_cards! : [],
);

const normalizedQuery = computed(() => searchQuery.value.trim().toLowerCase());
const filteredItems = computed<DeskItem[]>(() => {
  const q = normalizedQuery.value;
  if (!q) return items.value;
  return items.value.filter((item) => {
    const meta = getCardMeta(item);
    return [meta.title, meta.body, meta.badge, meta.subtitle || '', meta.sourceLabel || '', ...meta.tags]
      .join(' ')
      .toLowerCase()
      .includes(q);
  });
});

// 台灯置顶位: explicitly pinned items take priority; otherwise feature top 1-2 newest items when browsing gallery
const explicitPinnedItems = computed<DeskItem[]>(() => filteredItems.value.filter((i) => i.pinned === true));
const spotlightItems = computed<DeskItem[]>(() => {
  if (viewMode.value !== 'gallery' || normalizedQuery.value) return [];
  if (explicitPinnedItems.value.length) return explicitPinnedItems.value.slice(0, stageLimit.value);
  const list = filteredItems.value;
  if (!list.length) return [];
  return list.slice(0, Math.min(stageLimit.value, list.length >= 4 ? 2 : 1));
});
const hasExplicitPins = computed(() => explicitPinnedItems.value.length > 0);
const spotlightIds = computed(() => new Set(spotlightItems.value.map((i) => i.id)));
const stageLimit = computed(() => {
  const limit = desk.value?.limits?.stage_limit;
  return Number.isSafeInteger(limit) && limit > 0 ? limit : 9;
});
const galleryOverflow = computed<DeskItem[]>(() =>
  viewMode.value !== 'gallery' || normalizedQuery.value
    ? []
    : filteredItems.value.slice(stageLimit.value).filter((i) => !spotlightIds.value.has(i.id)),
);
const galleryItems = computed<DeskItem[]>(() => {
  if (viewMode.value !== 'gallery' || normalizedQuery.value) return filteredItems.value;
  return filteredItems.value.slice(0, stageLimit.value).filter((i) => !spotlightIds.value.has(i.id));
});
const showWhisper = computed(
  () => hasLoaded.value && !loadError.value && !normalizedQuery.value && items.value.length > 0 && items.value.length <= 5,
);
const showSearchBar = computed(() => items.value.length >= 4 || viewMode.value === 'list' || Boolean(normalizedQuery.value));

function deterministicTilt(id: unknown): string {
  const str = String(id ?? '');
  let h = 0;
  for (let i = 0; i < str.length; i += 1) {
    h = (h * 31 + str.charCodeAt(i)) | 0;
  }
  const palette = [-1.15, 0.85, -0.7, 1.05, -0.95, 0.65];
  const deg = palette[Math.abs(h) % palette.length] ?? 0;
  return `${deg}deg`;
}

function cardMaterialClass(meta: DeskCardMeta): string {
  if (meta.kind === 'dream_card' || meta.kind === 'dream') return 'mat-postcard';
  if (meta.kind === 'link') return 'mat-bookmark';
  if (meta.kind === 'cat_reply' || meta.kind === 'reply') return 'mat-letter';
  if (meta.kind === 'photo' || meta.kind === 'artwork_card' || meta.kind === 'image') return 'mat-photo';
  if (meta.kind === 'music_card' || meta.kind === 'music') return 'mat-music';
  if (meta.kind === 'ritual_card') return 'mat-ritual';
  return 'mat-note';
}

function postcardStampCode(item: DeskItem): string {
  const ts = Number(item.created_at || item.timestamp || 0);
  if (Number.isFinite(ts) && ts > 1e8) {
    const ms = ts > 1e12 ? ts : ts * 1000;
    const d = new Date(ms);
    if (!Number.isNaN(d.getTime())) {
      const mm = String(d.getMonth() + 1).padStart(2, '0');
      const dd = String(d.getDate()).padStart(2, '0');
      return `${mm}.${dd}`;
    }
  }
  return 'REM';
}

function openReplyFor(item: DeskItem) {
  if (isUnconfirmedDismiss(item)) return;
  if (!item.id || !item.version) {
    emit('toast', 'warn', '暂时无法引用这张卡片，请刷新书桌后重试');
    return;
  }
  const experienceKey = String(item.experience_key || item.payload?.experience_key || '').trim() || undefined;
  const reply = draft.value.reply;
  if (reply?.id !== item.id || reply.version !== item.version || reply.experienceKey !== experienceKey) {
    setReply({
      id: item.id,
      version: item.version,
      ...(experienceKey ? { experienceKey } : {}),
    });
  }
  openDrawer('compose', true);
}

function replyFromModal() {
  const cur = activeItem.value;
  closeItemModal();
  if (cur) openReplyFor(cur);
}

interface DeskCardMeta {
  kind: string;
  badge: string;
  tone: 'amber' | 'pink' | 'violet' | 'cyan' | 'emerald' | 'cobalt';
  title: string;
  body: string;
  subtitle?: string;
  url?: string;
  tags: string[];
  mediaUrl?: string;
  isImage: boolean;
  sourceLabel?: string;
}

// Desk snapshots are replaced on refresh. Memoize projections only for the
// lifetime of each immutable row, including its original author and source.
const projections = new WeakMap<DeskItem, DeskCardMeta>();
function getCardMeta(item: DeskItem): DeskCardMeta {
  const cached = projections.get(item);
  if (cached) return cached;
  const card = projectCard(item);
  projections.set(item, card);
  return card;
}
function projectCard(item: DeskItem): DeskCardMeta {
  const payload = (item.payload && typeof item.payload === 'object' ? item.payload : {}) as Record<string, any>;
  const rawKind = String(item.kind || (payload.media || item.media ? 'photo' : payload.url ? 'link' : 'note')).toLowerCase();
  const isImage = rawKind === 'photo' || rawKind === 'artwork_card' || rawKind === 'image';
  const rawMedia = String(payload.media || item.media || '');

  const fallbackTitle =
    rawKind === 'artwork_card' ? '猫猫的画'
      : rawKind === 'photo' ? '桌上的照片'
        : rawKind === 'cat_reply' || rawKind === 'reply' ? '猫猫的回条'
          : rawKind === 'dream_card' || rawKind === 'dream' ? '星夜梦境'
            : rawKind === 'music_card' || rawKind === 'music' ? '分享的音乐'
              : rawKind === 'ritual_card' ? '小仪式'
                : rawKind === 'link' ? '书签纸条'
                  : '手账便签';

  const title = String(payload.title || payload.track || item.title || fallbackTitle);

  let body = '';
  let subtitle = '';
  let sourceLabel = '';
  if (rawKind === 'dream_card' || rawKind === 'dream') {
    body = String(payload.narrative || payload.text || item.narrative || item.text || '一场刚刚醒来的梦。');
  } else if (rawKind === 'music_card' || rawKind === 'music') {
    subtitle = String(payload.artist || payload.singer || payload.author || payload.uploader || '');
    body = String(payload.note || payload.text || subtitle || '');
  } else if (rawKind === 'ritual_card') {
    const reaction = payload.reaction_status === 'ready' && payload.reaction_source === 'llm'
      ? payload.reaction_text
      : payload.reaction_note;
    body = [payload.text || '', reaction || ''].filter(Boolean).join('\n\n');
  } else if (rawKind === 'cat_reply' || rawKind === 'reply') {
    const replySrc = String(item.reply_source ?? payload.reply_source ?? '').trim().toLowerCase();
    sourceLabel = replySrc === 'llm' ? '亲笔回条' : replySrc === 'offline' ? '离线占位' : '';
    const rawMood = String(payload.mood_tag || payload.emotion || payload.mood || '').trim();
    subtitle = replySrc === 'offline' ? '' : mapLabel(MOOD_LABELS, rawMood, rawMood);
    body = String(payload.text || payload.narrative || payload.note || item.text || item.body || '');
  } else {
    body = String(payload.text || payload.narrative || payload.note || item.text || item.body || item.content || '');
  }

  if (rawKind === 'link') {
    const safe = safeExternalUrl(payload.url || item.url || item.link);
    if (safe) subtitle = new URL(safe).hostname;
  }
  const tags = Array.isArray(payload.tags || payload.atmosphere_tags)
    ? (payload.tags || payload.atmosphere_tags).slice(0, 3).map(String)
    : [];

  const metaMap: Record<string, { badge: string; tone: DeskCardMeta['tone'] }> = {
    note: { badge: '便签', tone: 'amber' },
    link: { badge: '书签剪报', tone: 'cobalt' },
    cat_reply: { badge: '回信', tone: 'pink' },
    reply: { badge: '回信', tone: 'pink' },
    dream_card: { badge: '梦境明信片', tone: 'violet' },
    dream: { badge: '梦境明信片', tone: 'violet' },
    music_card: { badge: '留声卡片', tone: 'cyan' },
    music: { badge: '留声卡片', tone: 'cyan' },
    ritual_card: { badge: '桌边仪式', tone: 'amber' },
    photo: { badge: '相纸快照', tone: 'emerald' },
    artwork_card: { badge: '手绘小画', tone: 'pink' },
  };
  const info = metaMap[rawKind] || { badge: rawKind.toUpperCase().replace(/_/g, ' '), tone: 'cobalt' as const };

  return {
    kind: rawKind,
    badge: info.badge,
    tone: info.tone,
    title: body && title === body ? fallbackTitle : title,
    body,
    subtitle,
    url: safeExternalUrl(payload.url || item.url || item.link),
    tags,
    mediaUrl: rawMedia || undefined,
    isImage,
    sourceLabel,
  };
}

function mediaCacheKey(item: DeskItem): string {
  const payload = (item.payload && typeof item.payload === 'object' ? item.payload : {}) as Record<string, any>;
  return String(payload.media || item.media || item.sha256 || '');
}

const near = new Map<Element, DeskItem>();
const pending = new Map<Element, DeskItem>();
let previewObserver: IntersectionObserver | undefined;
let closed = false;
let inFlight = 0;
let mediaEpoch = 0;
function drainPreviews() {
  while (!closed && inFlight < 4 && pending.size) {
    const [el, item] = pending.entries().next().value!;
    pending.delete(el);
    if (!el.isConnected || near.get(el) !== item) continue;
    inFlight++;
    void loadMediaFor(item).finally(() => { inFlight--; drainPreviews(); });
  }
}
function releasePreview(el: Element) {
  previewObserver?.unobserve(el);
  near.delete(el);
  pending.delete(el);
}
function observePreview(el: Element, item: DeskItem) {
  releasePreview(el);
  if (isUnconfirmedDismiss(item) || !mediaCacheKey(item) || closed) return;
  near.set(el, item);
  if (typeof IntersectionObserver === 'undefined') {
    pending.set(el, item);
    queueMicrotask(drainPreviews);
    return;
  }
  previewObserver ??= new IntersectionObserver(entries => {
    for (const row of entries) {
      const card = near.get(row.target);
      if (card && row.isIntersecting) pending.set(row.target, card);
      else pending.delete(row.target);
    }
    drainPreviews();
  }, { rootMargin: '280px 0px' });
  previewObserver.observe(el);
}
const vPreview = {
  mounted(el: Element, binding: { value: DeskItem }) { observePreview(el, binding.value); },
  updated(el: Element, binding: { value: DeskItem; oldValue: DeskItem }) {
    if (binding.value !== binding.oldValue) observePreview(el, binding.value);
  },
  beforeUnmount: releasePreview,
};

async function loadMediaFor(item: DeskItem, lightbox = false) {
  if (!props.bridge || isUnconfirmedDismiss(item)) return;
  const key = mediaCacheKey(item);
  const epoch = mediaEpoch;
  const revision = modalRevision;
  const token = (lightbox ? 'modal:' + revision + ':' : '') + epoch + ':' + key;
  if (!key || closed || (!lightbox && mediaUrls.value[key]) || loadingMedia.has(token)) return;
  const cached = !lightbox && props.previews.get(previewId(item));
  if (cached) {
    mediaUrls.value[key] = cached;
    return;
  }
  const payload = (item.payload && typeof item.payload === 'object' ? item.payload : {}) as Record<string, any>;
  const rawUrl = String(payload.media || item.media || '');

  if (lightbox && !rawUrl.startsWith('/astrbot_plugin_cat_companion/page/life/artifact?')) return;
  loadingMedia.add(token);
  try {
    let apiPath = 'page/desk/media';
    let params: Record<string, any> = {};
    if (rawUrl.startsWith('/astrbot_plugin_cat_companion/page/')) {
      const parsed = new URL(rawUrl, 'http://companion.local');
      apiPath = parsed.pathname.slice('/astrbot_plugin_cat_companion/'.length);
      if (!['page/life/artifact', 'page/desk/media'].includes(apiPath)) return;
      const allowed = apiPath === 'page/life/artifact'
        ? ['entry_id', 'index', 'sha256']
        : ['sha256'];
      for (const k of allowed) {
        if (parsed.searchParams.has(k)) params[k] = parsed.searchParams.get(k);
      }
      params.format = apiPath === 'page/life/artifact' ? (lightbox ? 'lightbox' : 'thumbnail') : 'json';
    } else if (item.sha256) {
      params = { sha256: item.sha256, format: 'json' };
    } else {
      return;
    }
    const res = await props.bridge.apiGet<any>(apiPath, params);
    const data = typeof res === 'string' ? res : res?.image || res?.data_url || res?.data || '';
    const safe = safeDataOrBlobImage(data);
    if (closed || epoch !== mediaEpoch) return;
    if (lightbox) {
      if (revision === modalRevision && safe) lightboxUrl.value = safe;
      return;
    }
    if (!safe) { mediaFailed(item); return; }
    failedMedia.value.delete(key);
    mediaUrls.value[key] = safe;
    // Cache only scoped, content-addressed thumbnails in this document.
    if (desk.value?.draft_scope && safe.length <= 512 * 1024 &&
        /(?:^|[?&]sha256=)[a-f0-9]{64}(?:$|&)/i.test(key)) {
      if (props.previews.size >= 12) props.previews.delete(props.previews.keys().next().value!);
      props.previews.set(previewId(item), safe);
    }
  } catch {
    if (!lightbox && !closed && epoch === mediaEpoch) mediaFailed(item);
  } finally {
    loadingMedia.delete(token);
  }
}

function capsuleStateOf(cap: any): string {
  return String(cap?.state || cap?.status || 'sealed').trim().toLowerCase();
}

function setModalItem(item: DeskItem) {
  modalRevision++;
  lightboxUrl.value = '';
  activeItem.value = item;
  void loadMediaFor(item);
  void loadMediaFor(item, true);
}

function openItemModal(item: DeskItem, e?: Event) {
  if (isUnconfirmedDismiss(item)) return;
  const trigger = (e?.currentTarget as HTMLElement | null) ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null);
  modalReturnFocusEl = trigger;
  setModalItem(item);
  void nextTick(() => document.querySelector<HTMLButtonElement>('.dk-modal-head button')?.focus());
}

function modalImageFailed(event: Event) {
  const image = event.currentTarget as HTMLImageElement;
  const item = activeItem.value;
  if (closed || !item || image.dataset.modalRevision !== String(modalRevision)) return;
  const current = lightboxUrl.value || mediaUrls.value[mediaCacheKey(item)];
  if (image.getAttribute('src') !== current) return;
  if (lightboxUrl.value) lightboxUrl.value = '';
  else mediaFailed(item);
}

function closeItemModal() {
  modalRevision++;
  lightboxUrl.value = '';
  activeItem.value = null;
  const target = modalReturnFocusEl;
  modalReturnFocusEl = null;
  if (target && target.isConnected) {
    setTimeout(() => target.focus(), 0);
  }
}

async function load() {
  if (!props.bridge || !props.bridgeReady || closed) return;
  if (isWriteLocked.value) {
    pendingRefreshAfterWrite = true;
    return;
  }
  const version = ++readVersion;
  loading.value = true;
  loadError.value = '';
  try {
    const res = await props.bridge.apiGet<DeskState>('page/desk/state');
    if (closed || version !== readVersion || isWriteLocked.value) return;
    if (res?.ok && Array.isArray(res.items)) {
      confirmRemove.value = null;
      reconcileUnconfirmedDismisses(res.items);
      const previousScope = desk.value?.draft_scope;
      const scopeChanged = previousScope !== res.draft_scope;
      if (res.draft_scope && res.draft_scope !== previousScope) {
        const previous: DeskDraft = desk.value ? { text: '', link: '' } : draft.value;
        const restored = props.drafts.get(res.draft_scope);
        desk.value = res;
        alternate.value = props.drafts.get('previous:' + res.draft_scope);
        if (restored && (restored.text || restored.link || restored.photo || restored.reply) && (previous.text || previous.link || previous.photo || previous.reply)) {
          alternate.value = restored;
          props.drafts.set('previous:' + res.draft_scope, restored);
          draft.value = previous;
        } else draft.value = restored && (restored.text || restored.link || restored.photo || restored.reply) ? restored : previous;
        props.drafts.set(res.draft_scope, draft.value);
      }
      mediaEpoch++;
      pending.clear();
      failedMedia.value.clear();
      const confirmedItems = (res.items || []).filter((row) => !isUnconfirmedDismiss(row));
      const currentKeys = new Set(confirmedItems.map(mediaCacheKey));
      if (scopeChanged) mediaUrls.value = Object.create(null);
      for (const key of Object.keys(mediaUrls.value)) {
        if (!currentKeys.has(key)) delete mediaUrls.value[key];
      }
      if (draft.value.reply) {
        const replyId = draft.value.reply.id;
        if (
          unconfirmedDismissMap.value.has(replyId) ||
          (res.items || []).some((row) => row.id === replyId && isUnconfirmedDismiss(row))
        ) {
          draft.value = { ...draft.value, reply: undefined };
        }
      }
      desk.value = res;
      const validPreviews = new Set(confirmedItems.map(previewId));
      for (const id of props.previews.keys()) if (!validPreviews.has(id)) props.previews.delete(id);
      hasLoaded.value = true;
      loadError.value = '';
      const scrollToRestore = savedRevokeScrollTop;
      clearRevokeVeil();
      if (scrollToRestore > 0) {
        await nextTick();
        if (!closed && version === readVersion && deskCanvasEl.value) {
          const maxScroll = Math.max(0, deskCanvasEl.value.scrollHeight - deskCanvasEl.value.clientHeight);
          deskCanvasEl.value.scrollTop = Math.min(scrollToRestore, maxScroll);
        }
      }
      if (activeItem.value) {
        const prevKey = mediaCacheKey(activeItem.value);
        const updated = (res.items || []).find(row => row.id === activeItem.value?.id);
        if (!updated || isUnconfirmedDismiss(updated)) closeItemModal();
        else if (scopeChanged || mediaCacheKey(updated) !== prevKey) setModalItem(updated);
        else {
          activeItem.value = updated;
          if (!mediaUrls.value[prevKey]) void loadMediaFor(updated);
          if (!lightboxUrl.value) void loadMediaFor(updated, true);
        }
      }
    } else {
      if (revokingPlaceholderCount.value > 0) {
        desk.value = null;
        hasLoaded.value = false;
      }
      clearRevokeVeil();
      loadError.value = '书桌状态暂不可用';
      emit('toast', 'warn', loadError.value);
    }
  } catch {
    if (closed || version !== readVersion || isWriteLocked.value) return;
    if (revokingPlaceholderCount.value > 0) {
      desk.value = null;
      hasLoaded.value = false;
    }
    clearRevokeVeil();
    loadError.value = '书桌状态读取失败';
    emit('toast', 'warn', loadError.value);
  } finally {
    if (version === readVersion) loading.value = false;
  }
}

async function loadCapsules() {
  if (!props.bridge || !props.bridgeReady || closed) return;
  if (isWriteLocked.value) {
    pendingCapsuleRefreshAfterWrite = true;
    return;
  }
  const epoch = ++capsuleEpoch;
  try {
      const res = await props.bridge.apiGet<any>('page/desk/capsules');
      if (closed || epoch !== capsuleEpoch || isWriteLocked.value) return;
      if (!Array.isArray(res?.capsules)) throw new Error('Missing capsule list');
      capsules.value = res.capsules;
      capsuleError.value = false;
      capsulesLoaded.value = true;
      if (!capsules.value.some(c => c.capsule_id === opened.value?.capsule_id && c.state === 'opened')) opened.value = null;
  } catch {
    if (closed || epoch !== capsuleEpoch) return;
    capsuleError.value = true;
    capsulesLoaded.value = true;
    capsules.value = [];
    opened.value = null;
  }
}

function extractApiError(err: any): { status?: number; code?: string; retryAfterS?: number; message?: string } {
  const data = err?.data || err?.response?.data || err?.body || {};
  const status = err?.status || err?.response?.status;
  const code = typeof data?.error === 'string' ? data.error : typeof data?.reason === 'string' ? data.reason : undefined;
  const retryAfterS = Number(data?.retry_after_s);
  const message = typeof data?.message === 'string' ? data.message : typeof err?.message === 'string' ? err.message : undefined;
  return {
    status: Number.isFinite(Number(status)) ? Number(status) : undefined,
    code,
    retryAfterS: Number.isFinite(retryAfterS) && retryAfterS > 0 ? retryAfterS : undefined,
    message,
  };
}

async function sendRitual(kind: 'warm_drink' | 'snack' | 'pat', label: string) {
  if (!props.bridge || ritualBusy.value) return;
  ritualBusy.value = kind;
  try {
    const res = await props.bridge.apiPost<any>('page/desk/ritual', {
      kind,
      client_action_id: `${kind}-${Date.now()}`,
    });
    if (closed) return;
    if (!res?.ok || !res.item?.id) throw new Error('Missing ritual receipt');
    const note = typeof res?.reaction_text === 'string' && res.reaction_text.trim()
      ? res.reaction_text.trim()
      : `已把「${label}」放在书桌上`;
    triggerRitualGlow(kind);
    emit('toast', 'ok', note);
    await load();
  } catch (err: any) {
    const info = extractApiError(err);
    if (info.code === 'daily_cap') {
      emit('toast', 'warn', '今日书桌小互动已达上限啦，明天再来吧');
    } else if (info.code === 'cooldown') {
      const mins = info.retryAfterS ? Math.max(1, Math.ceil(info.retryAfterS / 60)) : null;
      emit('toast', 'warn', mins ? `互动冷却中，约 ${mins} 分钟后可再放一次` : '互动冷却中，稍后再试');
    } else {
      emit('toast', 'warn', '互动未能送达，请稍后再试');
    }
  } finally {
    ritualBusy.value = '';
  }
}

function attachPhoto(photo?: File) {
  if (dropping.value) return;
  if (photo && (!['image/png', 'image/jpeg', 'image/webp'].includes(photo.type) || !photo.size || photo.size > 2 * 1024 * 1024)) {
    emit('toast', 'warn', '请选择 2 MB 以内的 PNG、JPEG 或 WebP 照片');
    return;
  }
  draft.value = { ...draft.value, photo, receipt: undefined };
}

function takePhoto(event: DragEvent | ClipboardEvent) {
  const files = event instanceof DragEvent ? event.dataTransfer?.files : event.clipboardData?.files;
  if (!files?.length) return;
  event.preventDefault();
  if (files.length > 1) return emit('toast', 'warn', '每张便签只能附一张照片');
  attachPhoto(files[0]);
}

function pickPhoto(event: Event) {
  const input = event.target as HTMLInputElement;
  if (input.files?.length) attachPhoto(input.files[0]);
  input.value = '';
}

function readPhoto(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1]);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

async function dropNote() {
  if (!props.bridge || dropping.value) return;
  const text = noteText.value.trim();
  const url = noteLink.value.trim();
  if (!text && !url && !draft.value.photo) return;
  if (Array.from(text).length > 1000 || Array.from(url).length > 2000) {
    emit('toast', 'warn', '正文最多 1000 字，链接最多 2000 字。请精简后再投递');
    return;
  }
  if (url && (!/^https?:\/\//i.test(url) || !safeExternalUrl(url))) {
    emit('toast', 'warn', '请填写完整的 http 或 https 链接');
    return;
  }
  const submitted = draft.value;
  if (submitted.reply && !replyCard.value && !submitted.receipt) {
    emit('toast', 'warn', '原卡片已更新或不可用，请重新选择或取消引用');
    return;
  }
  submitted.receipt ??= 'note-' + Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, '0')).join('');
  dropping.value = true;
  try {
    const experienceKey = submitted.reply
      ? String(
          submitted.reply.experienceKey
            || replyCard.value?.experience_key
            || replyCard.value?.payload?.experience_key
            || '',
        ).trim() || undefined
      : undefined;
    const body = {
      client_receipt_id: submitted.receipt,
      ...(experienceKey ? { experience_key: experienceKey } : {}),
      ...(submitted.reply
        ? {
            source_refs: [{
              namespace: 'desk', source_id: submitted.reply.id,
              revision: submitted.reply.version, role: 'reference',
            }],
          }
        : {}),
      kind: submitted.photo ? 'photo' : url && !text ? 'link' : 'note',
      ...(submitted.photo ? { data_base64: await readPhoto(submitted.photo) } : {}),
      text,
      ...(url ? { url } : {}),
    };
    if (closed || draft.value !== submitted) return;
    let result = await props.bridge.apiPost<any>('page/desk/drop', body);
    if (!result?.ok || !result.item?.id) throw new Error('Missing desk receipt');
    if (result.inbox_pending && !closed) {
      // Retry only the acknowledged projection under the original identity.
      try {
        const repair = await props.bridge.apiPost<any>('page/desk/drop', {
          ...body, repair_item_id: result.item.id,
        });
        if (repair?.deduplicated && repair.item?.id === result.item.id && repair.inbox_pending === false) result = repair;
      } catch { /* Keep the original receipt and report partial delivery. */ }
    }
    if (draft.value === submitted) {
      submitted.text = '';
      submitted.link = '';
      submitted.photo = undefined;
      submitted.receipt = undefined;
      submitted.reply = undefined;
    }
    if (closed) return;
    if (result.inbox_pending) emit('toast', 'warn', '便签已放好，生活收件箱尚未同步，请勿重复投递');
    else {
      deliveredId.value = result.item.id;
      triggerRitualGlow('posted');
      if (draft.value === submitted && !submitted.text && !submitted.link && sideTab.value === 'compose') sideOpen.value = false;
      emit('toast', 'ok', '便签已放到书桌上');
    }
    await load();
  } catch (err) {
    if (closed) return;
    if (extractApiError(err).code === 'desk_full') {
      emit('toast', 'warn', '书桌已满，取消一张卡片的置顶后再试');
    } else {
      emit('toast', 'err', '投递结果未确认，保留原稿，可原样重试');
    }
  } finally {
    dropping.value = false;
  }
}

async function requestCatReply() {
  if (!props.bridge || replying.value) return;
  replying.value = true;
  try {
    const latestOwnerNote = items.value.filter(
      (it) => getCardMeta(it).kind === 'note' && (!it.sender || it.sender === 'owner'),
    ).sort((a, b) => Number(b.created_at || 0) - Number(a.created_at || 0))[0];
    const body: Record<string, any> = {
      request_id: `reply-${Date.now()}`,
    };
    if (latestOwnerNote?.id) {
      body.note_id = latestOwnerNote.id;
      if (latestOwnerNote.version) body.version = latestOwnerNote.version;
    }
    const receipt = await props.bridge.apiPost<any>('page/desk/cat-reply', body);
    if (closed) return;
    const source = receipt?.reply_source ?? receipt?.item?.reply_source ?? receipt?.item?.payload?.reply_source;
    if (receipt?.ok && receipt.item?.id && source === 'llm') {
      deliveredId.value = receipt.item.id;
      triggerRitualGlow('reply');
      emit('toast', 'ok', '猫猫已在书桌上写好回信');
    } else emit('toast', 'warn', '请在书桌查看回信状态');
    await load();
  } catch (err: any) {
    const info = extractApiError(err);
    if (info.code === 'desk_full') {
      emit('toast', 'warn', '书桌已满，取消一张卡片的置顶后再试');
    } else if (info.code === 'desk_note_stale' || info.code === 'desk_note_revoked') {
      emit('toast', 'warn', '便签已变更，正在刷新书桌后可重试');
      await load();
    } else if (info.status === 429) {
      emit('toast', 'warn', '回信太频繁啦，稍等片刻再试');
    } else if (info.status === 503 || info.status === 504 || /timeout/i.test(info.message || '')) {
      emit('toast', 'warn', '猫猫回信超时或模型暂不可用');
    } else if (info.message && info.message.length <= 42) {
      emit('toast', 'warn', `未能生成回信：${info.message}`);
    } else {
      emit('toast', 'warn', '猫猫暂时没来得及回信');
    }
  } finally {
    replying.value = false;
  }
}

function isTimeoutLikeError(err: unknown): boolean {
  const info = extractApiError(err);
  const raw = err as { code?: string; isTimeout?: boolean; status?: number; message?: string } | null;
  return Boolean(
    raw?.isTimeout ||
    raw?.code === 'timeout' ||
    info.code === 'timeout' ||
    info.status === 408 ||
    info.status === 504 ||
    /timeout|timed out|超时/i.test(info.message || raw?.message || ''),
  );
}

async function itemAction(item: DeskItem, action: 'pin' | 'unpin' | 'dismiss') {
  if (!props.bridge || closed || isUnconfirmedDismiss(item)) return;
  if (action === 'dismiss') {
    if (confirmRemove.value !== item || dismissingIds.has(item.id)) return;
  }
  confirmRemove.value = null;
  const isDismiss = action === 'dismiss';
  const relatedIds = isDismiss ? collectRelatedItemIds(item.id) : [];
  if (isDismiss) {
    dismissingIds.add(item.id);
    pendingWriteCount.value += 1;
    dismissInFlight.value = true;
    // Capture content-free geometry & scroll anchor and immediately veil all suspect content
    // before apiPost so neither local dismiss nor cross-page remount leaks stale cards/replies/media.
    captureRevokeVeil(1);
    applyVeilPurge();
  }
  let postFailed = false;
  let timedOut = false;
  try {
    if (isDismiss) {
      await nextTick();
      if (closed) return;
    }
    await props.bridge.apiPost('page/desk/item_action', { id: item.id, action });
    if (isDismiss) {
      unconfirmedDismissMap.value.delete(item.id);
    }
  } catch (err) {
    postFailed = true;
    timedOut = isTimeoutLikeError(err);
    if (isDismiss && timedOut) {
      // Record unconfirmed dismiss (and related referencing cards) BEFORE releasing the write lock!
      recordUnconfirmedDismiss(item.id, relatedIds);
    } else if (isDismiss && !timedOut) {
      // Explicit non-timeout rejection proves the dismiss was rejected.
      unconfirmedDismissMap.value.delete(item.id);
    }
  } finally {
    if (isDismiss) {
      dismissingIds.delete(item.id);
      pendingWriteCount.value = Math.max(0, pendingWriteCount.value - 1);
      dismissInFlight.value = pendingWriteCount.value > 0 && dismissingIds.size > 0;
    }
  }
  if (closed) return;
  if (postFailed) {
    if (isDismiss && timedOut) {
      emit('toast', 'warn', '结果待核对：撤回请求超时，请核对最新书桌状态');
    } else if (timedOut) {
      emit('toast', 'warn', '结果待核对：操作请求超时');
    } else {
      emit('toast', 'warn', '操作未能完成');
    }
    if (!isDismiss) {
      clearRevokeVeil();
      return;
    }
  } else if (isDismiss) {
    await nextTick();
    if (closed) return;
  }
  if (pendingWriteCount.value === 0) {
    const refreshCapsules =
      pendingCapsuleRefreshAfterWrite || (isDismiss && sideTab.value === 'capsules');
    pendingRefreshAfterWrite = false;
    pendingCapsuleRefreshAfterWrite = false;
    if (refreshCapsules) void loadCapsules();
    await load();
  }
}

async function sealCapsule() {
  if (!props.bridge || capsuleBusy.value) return;
  capsuleBusy.value = true;
  archiveId.value = '';
  sealRequest ||= 'seal-' + Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, '0')).join('');
  try {
    const res = await props.bridge.apiPost<any>('page/desk/capsule/seal', { client_request_id: sealRequest });
    if (closed) return;
    if (res?.state === 'sealed' && res.capsule_id) {
      sealRequest = '';
      triggerRitualGlow('seal');
      emit('toast', 'ok', '已封存经历胶囊');
    } else if (res?.state === 'running') {
      emit('toast', 'warn', '仍在封存，请稍后核对');
    } else {
      sealRequest = '';
      emit('toast', 'warn', res?.reason_code === 'no_eligible_facts' ? '暂无适合封存的经历' : '未生成胶囊');
    }
    await loadCapsules();
  } catch (err) {
    const code = extractApiError(err).code;
    if (code === 'request_conflict') sealRequest = '';
    emit('toast', 'warn', code === 'weekly_cap_reached' ? '本周封存次数已用完' : '封存结果未确认，请刷新核对');
  } finally {
    capsuleBusy.value = false;
  }
}

async function capsuleOp(id: string, action: 'open' | 'archive') {
  if (!props.bridge || !id || capsuleBusy.value || closed) return;
  if (action === 'archive' && archiveId.value !== id) {
    archiveId.value = id;
    return;
  }
  archiveId.value = '';
  capsuleBusy.value = true;
  opened.value = null;
  const isArchive = action === 'archive';
  if (isArchive) {
    pendingWriteCount.value += 1;
    capsuleEpoch += 1;
  }
  let postFailed = false;
  let timedOut = false;
  try {
    const res = await props.bridge.apiPost<any>(`page/desk/capsule/${action}`, { capsule_id: id });
    if (closed) return;
    if (res?.capsule_id !== id || res.state !== (action === 'open' ? 'opened' : 'archived')) throw new Error('Unconfirmed capsule action');
    if (action === 'open') opened.value = res;
    if (isArchive) {
      await nextTick();
      if (closed) return;
    }
  } catch (err) {
    postFailed = true;
    timedOut = isTimeoutLikeError(err);
  } finally {
    capsuleBusy.value = false;
    if (isArchive) {
      pendingWriteCount.value = Math.max(0, pendingWriteCount.value - 1);
    }
  }
  if (closed) return;
  if (postFailed) {
    emit('toast', 'warn', timedOut ? '结果待核对：胶囊操作超时，请核对最新状态' : '胶囊操作未确认，请刷新核对');
  }
  if (pendingWriteCount.value === 0) {
    const needDesk = pendingRefreshAfterWrite;
    pendingRefreshAfterWrite = false;
    pendingCapsuleRefreshAfterWrite = false;
    await loadCapsules();
    if (needDesk) await load();
  }
}

async function pinDream(dreamId?: string) {
  if (!props.bridge || !dreamId) return;
  try {
    await props.bridge.apiPost('page/desk/pin-dream', { dream_id: dreamId });
    emit('toast', 'ok', '梦境明信片已钉上书桌');
    await load();
  } catch {
    emit('toast', 'warn', '未能钉上梦境卡');
  }
}

function handleDeskKeydown(e: KeyboardEvent) {
  if (e.key !== 'Escape' || e.defaultPrevented) return;
  if (activeItem.value) {
    e.preventDefault();
    e.stopPropagation();
    closeItemModal();
    return;
  }
  if (confirmRemove.value) {
    e.preventDefault();
    e.stopPropagation();
    confirmRemove.value = null;
    return;
  }
  if (sideOpen.value) {
    e.preventDefault();
    e.stopPropagation();
    sideOpen.value = false;
  }
}

watch(() => props.writePending, (pendingNow, wasPending) => {
  if (wasPending && !pendingNow && pendingWriteCount.value === 0 && !closed) {
    const needDesk = pendingRefreshAfterWrite || revokingPlaceholderCount.value > 0 || !hasLoaded.value;
    const needCapsules = pendingCapsuleRefreshAfterWrite;
    pendingRefreshAfterWrite = false;
    pendingCapsuleRefreshAfterWrite = false;
    if (needCapsules) void loadCapsules();
    if (needDesk) void load();
  }
});
watch(sideTab, () => { archiveId.value = ''; opened.value = null; });
watch(() => props.refreshNonce, () => { void load(); if (sideTab.value === 'capsules') void loadCapsules(); });
watch(() => props.bridgeReady, (ready) => { if (ready) { void load(); if (sideTab.value === 'capsules') void loadCapsules(); } });

onMounted(() => {
  window.addEventListener('keydown', handleDeskKeydown, true);
  document.addEventListener('iris:source-revoked', handleSourceRevokedBeforeRemount, true);
  if (savedRevokeScrollTop > 0) {
    void nextTick(restoreRevokeScrollAnchor);
  }
  if (props.bridgeReady) {
    void load();
  }
});

onBeforeUnmount(() => {
  closed = true;
  clearUnconfirmedRecheckTimer();
  if (ritualGlowTimer) {
    clearTimeout(ritualGlowTimer);
    ritualGlowTimer = null;
  }
  previewObserver?.disconnect();
  pending.clear();
  near.clear();
  window.removeEventListener('keydown', handleDeskKeydown, true);
  document.removeEventListener('iris:source-revoked', handleSourceRevokedBeforeRemount, true);
});
</script>

<template>
  <div class="dk-shell" :class="{ 'is-drawer-open': sideOpen }"
    :data-keep-mounted="capsuleTitle || capsuleBody || (sideOpen && sideTab === 'compose') ||
      (!desk?.draft_scope && (draft.text || draft.link || draft.photo || draft.reply)) ? '' : undefined">
    <!-- Desk Surface (always 100% breathing walnut width) -->
    <div class="dk-surface">
      <img :src="deskBg" alt="" class="dk-bg" aria-hidden="true" />
      <div class="dk-scrim" aria-hidden="true" />
      <div v-if="ritualGlowKind" :key="'receipt-' + ritualGlowKey"
        class="dk-receipt" :class="'effect-' + ritualGlowKind" aria-hidden="true">
        <div v-if="ritualGlowKind === 'warm_drink'" class="dk-cup"><i /><i /><i /></div>
        <PawPrint v-else-if="ritualGlowKind === 'pat'" :size="42" />
        <Cookie v-else-if="ritualGlowKind === 'snack'" :size="42" />
        <div v-else class="dk-envelope"><i /></div>
      </div>
      <div
        v-if="ritualGlowKind"
        :key="ritualGlowKey"
        class="dk-ritual-glow"
        :class="`glow-${ritualGlowKind}`"
        aria-hidden="true"
      />

      <div class="dk-bar">
        <div class="dk-bar-left">
          <span class="dk-badge mono">
            <StatusLed :state="desk?.presence?.status === 'live' ? 'live' : 'idle'" :size="6" />
            <span>{{ loadError ? '同步失败' : hasLoaded ? `${items.length} 张` : (showProgress ? '同步中…' : '') }}</span>
          </span>
          <span v-if="hasLoaded" class="dk-badge dk-inbox">{{ typeof desk?.unread_inbox === 'number' ? desk.unread_inbox ? '等她看 · ' + desk.unread_inbox : '没有待阅便签' : '收件箱待同步' }}</span>
          <span v-if="desk?.sky_phase?.label" class="dk-badge">{{ desk.sky_phase.label }}</span>
        </div>

        <div class="dk-bar-actions">
          <button
            type="button"
            class="od-btn od-btn--sm dk-glass-btn dk-ritual-btn"
            :class="{ 'is-glowing': ritualGlowKind === 'warm_drink' }"
            :disabled="Boolean(ritualBusy) || !bridgeReady"
            @click="sendRitual('warm_drink', '热饮')"
          >
            <Coffee :size="13" /><span>热饮</span>
          </button>
          <button
            type="button"
            class="od-btn od-btn--sm dk-glass-btn dk-ritual-btn"
            :class="{ 'is-glowing': ritualGlowKind === 'pat' }"
            :disabled="Boolean(ritualBusy) || !bridgeReady"
            @click="sendRitual('pat', '摸摸头')"
          >
            <Hand :size="13" /><span>摸头</span>
          </button>
          <button
            type="button"
            class="od-btn od-btn--sm dk-glass-btn dk-ritual-btn"
            :class="{ 'is-glowing': ritualGlowKind === 'snack' }"
            :disabled="Boolean(ritualBusy) || !bridgeReady"
            @click="sendRitual('snack', '小点心')"
          >
            <Sparkles :size="13" /><span>点心</span>
          </button>
          <button type="button" class="od-btn od-btn--sm od-btn--icon dk-glass-btn" aria-label="刷新书桌" :disabled="loading || isWriteLocked" @click="load">
            <RefreshCw :size="13" :class="{ 'is-spinning': loading }" />
          </button>
          <button
            type="button"
            class="od-btn od-btn--sm dk-compose-trigger"
            :class="{ 'is-open': sideOpen }"
            :aria-expanded="sideOpen"
            aria-controls="dk-stationery-drawer"
            @click="sideOpen ? (sideOpen = false) : openDrawer('compose', true)"
          >
            <X v-if="sideOpen" :size="13" />
            <PenLine v-else :size="13" />
            <span class="dk-trigger-label">{{ sideOpen ? '收起信笺夹' : '写信 / 放便签' }}</span>
          </button>
        </div>
      </div>

      <div ref="deskCanvasEl" class="dk-canvas">
        <div v-if="showProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在加载书桌" />
        <div class="dk-stage-inner">
          <!-- Quiet Gallery / List Switcher & Day-100 Search -->
          <div v-if="hasLoaded && items.length" class="dk-subbar">
            <div class="dk-view-toggle" role="group" aria-label="书桌视图切换">
              <button
                type="button"
                :class="{ 'is-active': viewMode === 'gallery' }"
                :aria-pressed="viewMode === 'gallery'"
                @click="setViewMode('gallery')"
              >
                <LayoutGrid :size="12" /><span>画廊</span>
              </button>
              <button
                type="button"
                :class="{ 'is-active': viewMode === 'list' }"
                :aria-pressed="viewMode === 'list'"
                @click="setViewMode('list')"
              >
                <List :size="12" /><span>列表</span>
              </button>
            </div>
            <label v-if="showSearchBar" class="dk-search">
              <Search :size="12" class="dk-search-icon" />
              <input
                v-model="searchQuery"
                type="search"
                placeholder="查找便签、梦境或标签…"
                aria-label="筛选书桌卡片"
              />
              <button v-if="searchQuery" type="button" class="dk-search-clear" aria-label="清除筛选" @click="searchQuery = ''">
                <X :size="11" />
              </button>
            </label>
          </div>

          <div ref="deskStageHost" class="dk-stage-host">
          <Transition
            :name="revokingPlaceholderCount > 0 ? undefined : 'motion-settle'"
            :css="revokingPlaceholderCount === 0"
          >
            <div
              v-if="!hasLoaded && !loadError"
              key="loading"
              class="dk-gallery-wrap"
              :style="revokingHeight ? { minHeight: `${revokingHeight}px` } : undefined"
              :aria-busy="revokingPlaceholderCount > 0 ? 'true' : undefined"
            >
              <div
                v-if="revokingPlaceholderCount > 0"
                class="dk-revoke-placeholders"
                :class="{ 'is-list': revokingListMode || viewMode === 'list' }"
                aria-hidden="true"
              >
                <div v-for="n in revokingPlaceholderCount" :key="n" class="dk-revoke-skeleton" />
              </div>
            </div>
            <div v-else-if="loadError && !items.length" key="err" class="dk-empty-wrap">
              <EmptyState title="书桌状态读取失败" :description="loadError">
                <template #icon><MessageCircleHeart :size="28" /></template>
                <template #action>
                  <button type="button" class="od-btn od-btn--primary" @click="load">重试</button>
                </template>
              </EmptyState>
            </div>
            <div v-else-if="items.length && !filteredItems.length" key="no-match" class="dk-empty-wrap dk-no-match">
              <EmptyState title="没有找到匹配的卡片" description="换个关键词试试，或清空筛选回到整张书桌。">
                <template #icon><Search :size="24" /></template>
                <template #action>
                  <button type="button" class="od-btn od-btn--sm" @click="searchQuery = ''">清空筛选</button>
                </template>
              </EmptyState>
            </div>
            <!-- Compact List Mode (for effortless day-100 browsing) -->
            <TransitionGroup v-else-if="items.length && viewMode === 'list'" key="list" tag="div" name="dk-card" class="dk-list">
              <article
                v-for="item in filteredItems"
                v-preview="item"
                :key="item.id"
                :data-item-id="item.id"
                :data-unconfirmed-dismiss="isUnconfirmedDismiss(item) ? 'true' : undefined"
                class="dk-list-row"
                :class="isUnconfirmedDismiss(item) ? ['dk-card--unconfirmed'] : [
                  `tone-${getCardMeta(item).tone}`,
                  {
                    'is-pinned': item.pinned,
                    'has-thumb': Boolean(mediaCacheKey(item) && mediaUrls[mediaCacheKey(item)]),
                  },
                ]"
                @click="(e) => !isUnconfirmedDismiss(item) && openItemModal(item, e)"
              >
                <template v-if="isUnconfirmedDismiss(item)">
                  <span class="dk-list-dot" aria-hidden="true" />
                  <div class="dk-list-main">
                    <div class="dk-list-top">
                      <span class="dk-list-badge mono">撤回结果待核对</span>
                      <strong class="dk-list-title truncate">撤回结果待核对</strong>
                    </div>
                    <p class="dk-list-body truncate">撤回请求已超时，已隐藏原内容且不会自动重发</p>
                  </div>
                  <div class="dk-card-btns" @click.stop>
                    <button type="button" class="od-btn od-btn--sm" :disabled="loading || isWriteLocked" @click="recheckUnconfirmedDismiss">
                      重新核对
                    </button>
                  </div>
                </template>
                <template v-else>
                <span class="dk-list-dot" aria-hidden="true" />
                <img
                  v-if="mediaCacheKey(item) && mediaUrls[mediaCacheKey(item)]"
                  :src="mediaUrls[mediaCacheKey(item)]"
                  :alt="getCardMeta(item).title"
                  class="dk-list-thumb"
                />
                <div class="dk-list-main">
                  <div class="dk-list-top">
                    <span class="dk-list-badge mono">{{ getCardMeta(item).badge }}</span>
                    <strong class="dk-list-title truncate">{{ getCardMeta(item).title }}</strong>
                    <span v-if="getCardMeta(item).sourceLabel" class="dk-src-chip">{{ getCardMeta(item).sourceLabel }}</span>
                    <span v-if="item.pinned" class="dk-pin-label">置顶</span>
                  </div>
                  <span v-if="delivery(item)" class="dk-delivery">{{ delivery(item) }}</span>
                  <p v-if="getCardMeta(item).body" class="dk-list-body truncate">{{ getCardMeta(item).body }}</p>
                </div>
                <span class="dk-time mono dk-list-time">{{ formatRelativeTime(item.created_at || item.timestamp) }}</span>
                <div class="dk-card-btns" @click.stop>
                  <a
                    v-if="getCardMeta(item).url"
                    :href="getCardMeta(item).url"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="dk-icon-link"
                    title="打开链接"
                    aria-label="打开链接"
                  >
                    <ExternalLink :size="12" />
                  </a>
                  <button type="button" title="写回信" aria-label="写回信" @click="openReplyFor(item)">
                    <Reply :size="12" />
                  </button>
                  <button
                    type="button"
                    :title="item.pinned ? '取消置顶' : '置顶'"
                    :aria-label="item.pinned ? '取消置顶' : '置顶'"
                    @click="itemAction(item, item.pinned ? 'unpin' : 'pin')"
                  >
                    <PinOff v-if="item.pinned" :size="12" />
                    <Pin v-else :size="12" />
                  </button>
                  <button type="button" title="撤回卡片" aria-label="撤回卡片" @click="confirmRemove = item">
                    <Trash2 :size="12" />
                  </button>
                </div>
                <div v-if="confirmRemove?.id === item.id" class="dk-confirm dk-confirm--row" role="alert" @click.stop>
                  <span>撤回后引用也会失效。</span>
                  <button type="button" class="od-btn od-btn--sm" @click="confirmRemove = null">取消</button>
                  <button type="button" class="od-btn od-btn--sm od-btn--danger" @click="itemAction(item, 'dismiss')">确认撤回</button>
                </div>
                </template>
              </article>
            </TransitionGroup>

            <!-- Organic Material-Differentiated Gallery -->
            <div v-else-if="items.length" key="gallery" class="dk-gallery-wrap">
              <!-- 台灯置顶位 (Pinned Lamp Spotlight) -->
              <section v-if="spotlightItems.length" class="dk-spotlight-zone" aria-label="台灯置顶位">
                <div class="dk-zone-head">
                  <span class="dk-zone-label">
                    <LampDesk :size="13" />
                    <span>台灯置顶位</span>
                    <em class="dk-zone-hint">{{ hasExplicitPins ? '已置顶' : '此刻聚焦' }}</em>
                  </span>
                  <span class="dk-zone-rule" aria-hidden="true" />
                </div>
                <TransitionGroup
                  tag="div"
                  name="dk-card"
                  class="dk-spotlight-grid"
                  :class="{ 'is-single': spotlightItems.length === 1 }"
                >
                  <article
                    v-for="item in spotlightItems"
                    v-preview="item"
                    :key="item.id"
                    :data-item-id="item.id"
                    :data-unconfirmed-dismiss="isUnconfirmedDismiss(item) ? 'true' : undefined"
                    class="dk-card is-spotlight"
                    :class="isUnconfirmedDismiss(item) ? ['dk-card--unconfirmed'] : [
                      `tone-${getCardMeta(item).tone}`,
                      cardMaterialClass(getCardMeta(item)),
                      { 'just-delivered': item.id === deliveredId, 'is-pinned': item.pinned, 'is-dream': getCardMeta(item).kind === 'dream_card' || getCardMeta(item).kind === 'dream' },
                    ]"
                    :style="!isUnconfirmedDismiss(item) && cardMaterialClass(getCardMeta(item)) === 'mat-postcard' ? { '--card-tilt': deterministicTilt(item.id) } : undefined"
                  >
                    <template v-if="isUnconfirmedDismiss(item)">
                      <header class="dk-card-head">
                        <span class="dk-type mono"><span>撤回结果待核对</span></span>
                      </header>
                      <h3 class="dk-card-title">撤回结果待核对</h3>
                      <p class="dk-card-body">撤回请求已超时，正在等待服务端最终确认；已隐藏原内容且不会自动重发。</p>
                      <footer class="dk-card-foot">
                        <div class="dk-foot-actions">
                          <button type="button" class="od-btn od-btn--sm" :disabled="loading || isWriteLocked" @click="recheckUnconfirmedDismiss">
                            重新核对
                          </button>
                        </div>
                      </footer>
                    </template>
                    <template v-else>
                    <span
                      v-if="cardMaterialClass(getCardMeta(item)) === 'mat-postcard'"
                      class="dk-postmark mono"
                      aria-hidden="true"
                    >{{ postcardStampCode(item) }}</span>
                    <header class="dk-card-head">
                      <span class="dk-type mono">
                        <MoonStar v-if="getCardMeta(item).tone === 'violet'" :size="11" />
                        <Feather v-else-if="getCardMeta(item).tone === 'pink'" :size="11" />
                        <Music v-else-if="getCardMeta(item).tone === 'cyan'" :size="11" />
                        <Bookmark v-else-if="getCardMeta(item).tone === 'cobalt'" :size="11" />
                        <ImageIcon v-else-if="getCardMeta(item).tone === 'emerald'" :size="11" />
                        <StickyNote v-else :size="11" />
                        <span>{{ getCardMeta(item).badge }}</span>
                      </span>
                      <span v-if="getCardMeta(item).sourceLabel" class="dk-src-chip">
                        {{ getCardMeta(item).sourceLabel }}
                      </span>
                      <span class="dk-time mono">{{ formatRelativeTime(item.created_at || item.timestamp) }}</span>
                      <div class="dk-card-btns">
                        <button
                          type="button"
                          :title="item.pinned ? '取消置顶' : '置顶'"
                          @click="itemAction(item, item.pinned ? 'unpin' : 'pin')"
                        >
                          <PinOff v-if="item.pinned" :size="12" />
                          <Pin v-else :size="12" />
                        </button>
                        <button type="button" title="撤回卡片" aria-label="撤回卡片" @click="confirmRemove = item">
                          <Trash2 :size="12" />
                        </button>
                      </div>
                    </header>
                    <div v-if="confirmRemove?.id === item.id" class="dk-confirm" role="alert">
                      撤回后，引用这张卡片的内容也会失效，未被其他卡片使用的媒体可能被删除。
                      <div class="dk-form-actions">
                        <button type="button" class="od-btn od-btn--sm" @click="confirmRemove = null">取消</button>
                        <button type="button" class="od-btn od-btn--sm od-btn--danger" @click="itemAction(item, 'dismiss')">确认撤回</button>
                      </div>
                    </div>

                    <img
                      v-if="mediaCacheKey(item) && mediaUrls[mediaCacheKey(item)]"
                      :src="mediaUrls[mediaCacheKey(item)]"
                      :alt="getCardMeta(item).title"
                      class="dk-card-img"
                      @error="mediaFailed(item)"
                      @click="(e) => openItemModal(item, e)"
                    />
                    <div v-else-if="getCardMeta(item).isImage" class="dk-img-skeleton mono">{{ failedMedia.has(mediaCacheKey(item)) ? '照片暂时无法显示' : 'PHOTO' }}</div>

                    <h3 class="dk-card-title">{{ getCardMeta(item).title }}</h3>
                    <p v-if="getCardMeta(item).body" class="dk-card-body">{{ getCardMeta(item).body }}</p>

                    <div v-if="getCardMeta(item).tags.length" class="dk-tags">
                      <span v-for="tag in getCardMeta(item).tags" :key="tag" class="dk-tag">{{ tag }}</span>
                    </div>

                    <footer class="dk-card-foot">
                      <span v-if="delivery(item)" class="dk-delivery">
                        <PawPrint v-if="item.delivery_state === 'companion_reply'" :size="14" />
                        {{ delivery(item) }}
                      </span>
                      <span v-if="getCardMeta(item).subtitle" class="dk-sub">{{ getCardMeta(item).subtitle }}</span>
                      <a
                        v-if="getCardMeta(item).url"
                        :href="getCardMeta(item).url"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="dk-link"
                      >
                        <ExternalLink :size="11" /><span>链接</span>
                      </a>
                      <div class="dk-foot-actions">
                        <button type="button" class="dk-reply-chip" @click="openReplyFor(item)">
                          <Reply :size="11" /><span>回信</span>
                        </button>
                        <button type="button" class="dk-read-btn" @click="(e) => openItemModal(item, e)">全文</button>
                      </div>
                    </footer>
                    </template>
                  </article>
                </TransitionGroup>
              </section>

              <!-- Secondary Desk Scatter -->
              <section v-if="galleryItems.length" class="dk-scatter-zone" aria-label="书桌往来">
                <div v-if="spotlightItems.length" class="dk-zone-head is-quiet">
                  <span class="dk-zone-label">桌面其他纸片</span>
                  <span class="dk-zone-rule" aria-hidden="true" />
                </div>
                <TransitionGroup tag="div" name="dk-card" class="dk-grid">
                  <article
                    v-for="item in galleryItems"
                    v-preview="item"
                    :key="item.id"
                    :data-item-id="item.id"
                    :data-unconfirmed-dismiss="isUnconfirmedDismiss(item) ? 'true' : undefined"
                    class="dk-card"
                    :class="isUnconfirmedDismiss(item) ? ['dk-card--unconfirmed'] : [
                      `tone-${getCardMeta(item).tone}`,
                      cardMaterialClass(getCardMeta(item)),
                      { 'just-delivered': item.id === deliveredId, 'is-pinned': item.pinned, 'is-dream': getCardMeta(item).kind === 'dream_card' || getCardMeta(item).kind === 'dream' },
                    ]"
                    :style="!isUnconfirmedDismiss(item) && cardMaterialClass(getCardMeta(item)) === 'mat-postcard' ? { '--card-tilt': deterministicTilt(item.id) } : undefined"
                  >
                    <template v-if="isUnconfirmedDismiss(item)">
                      <header class="dk-card-head">
                        <span class="dk-type mono"><span>撤回结果待核对</span></span>
                      </header>
                      <h3 class="dk-card-title">撤回结果待核对</h3>
                      <p class="dk-card-body">撤回请求已超时，正在等待服务端最终确认；已隐藏原内容且不会自动重发。</p>
                      <footer class="dk-card-foot">
                        <div class="dk-foot-actions">
                          <button type="button" class="od-btn od-btn--sm" :disabled="loading || isWriteLocked" @click="recheckUnconfirmedDismiss">
                            重新核对
                          </button>
                        </div>
                      </footer>
                    </template>
                    <template v-else>
                    <span
                      v-if="cardMaterialClass(getCardMeta(item)) === 'mat-postcard'"
                      class="dk-postmark mono"
                      aria-hidden="true"
                    >{{ postcardStampCode(item) }}</span>
                    <header class="dk-card-head">
                      <span class="dk-type mono">
                        <MoonStar v-if="getCardMeta(item).tone === 'violet'" :size="11" />
                        <Feather v-else-if="getCardMeta(item).tone === 'pink'" :size="11" />
                        <Music v-else-if="getCardMeta(item).tone === 'cyan'" :size="11" />
                        <Bookmark v-else-if="getCardMeta(item).tone === 'cobalt'" :size="11" />
                        <ImageIcon v-else-if="getCardMeta(item).tone === 'emerald'" :size="11" />
                        <StickyNote v-else :size="11" />
                        <span>{{ getCardMeta(item).badge }}</span>
                      </span>
                      <span v-if="getCardMeta(item).sourceLabel" class="dk-src-chip">
                        {{ getCardMeta(item).sourceLabel }}
                      </span>
                      <span class="dk-time mono">{{ formatRelativeTime(item.created_at || item.timestamp) }}</span>
                      <div class="dk-card-btns">
                        <button
                          type="button"
                          :title="item.pinned ? '取消置顶' : '置顶'"
                          @click="itemAction(item, item.pinned ? 'unpin' : 'pin')"
                        >
                          <PinOff v-if="item.pinned" :size="12" />
                          <Pin v-else :size="12" />
                        </button>
                        <button type="button" title="撤回卡片" aria-label="撤回卡片" @click="confirmRemove = item">
                          <Trash2 :size="12" />
                        </button>
                      </div>
                    </header>
                    <div v-if="confirmRemove?.id === item.id" class="dk-confirm" role="alert">
                      撤回后，引用这张卡片的内容也会失效，未被其他卡片使用的媒体可能被删除。
                      <div class="dk-form-actions">
                        <button type="button" class="od-btn od-btn--sm" @click="confirmRemove = null">取消</button>
                        <button type="button" class="od-btn od-btn--sm od-btn--danger" @click="itemAction(item, 'dismiss')">确认撤回</button>
                      </div>
                    </div>

                    <img
                      v-if="mediaCacheKey(item) && mediaUrls[mediaCacheKey(item)]"
                      :src="mediaUrls[mediaCacheKey(item)]"
                      :alt="getCardMeta(item).title"
                      class="dk-card-img"
                      @error="mediaFailed(item)"
                      @click="(e) => openItemModal(item, e)"
                    />
                    <div v-else-if="getCardMeta(item).isImage" class="dk-img-skeleton mono">{{ failedMedia.has(mediaCacheKey(item)) ? '照片暂时无法显示' : 'PHOTO' }}</div>

                    <h3 class="dk-card-title">{{ getCardMeta(item).title }}</h3>
                    <p v-if="getCardMeta(item).body" class="dk-card-body">{{ getCardMeta(item).body }}</p>

                    <div v-if="getCardMeta(item).tags.length" class="dk-tags">
                      <span v-for="tag in getCardMeta(item).tags" :key="tag" class="dk-tag">{{ tag }}</span>
                    </div>

                    <footer class="dk-card-foot">
                      <span v-if="delivery(item)" class="dk-delivery">
                        <PawPrint v-if="item.delivery_state === 'companion_reply'" :size="14" />
                        {{ delivery(item) }}
                      </span>
                      <span v-if="getCardMeta(item).subtitle" class="dk-sub">{{ getCardMeta(item).subtitle }}</span>
                      <a
                        v-if="getCardMeta(item).url"
                        :href="getCardMeta(item).url"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="dk-link"
                      >
                        <ExternalLink :size="11" /><span>链接</span>
                      </a>
                      <div class="dk-foot-actions">
                        <button type="button" class="dk-reply-chip" @click="openReplyFor(item)">
                          <Reply :size="11" /><span>回信</span>
                        </button>
                        <button type="button" class="dk-read-btn" @click="(e) => openItemModal(item, e)">全文</button>
                      </div>
                    </footer>
                    </template>
                  </article>
                </TransitionGroup>
              </section>

              <details v-if="galleryOverflow.length" class="dk-overflow">
                <summary>更多卡片（{{ galleryOverflow.length }}）</summary>
                <button v-for="item in galleryOverflow" :key="item.id" type="button"
                        class="od-btn od-btn--sm" :disabled="isUnconfirmedDismiss(item)" @click="(e) => !isUnconfirmedDismiss(item) && openItemModal(item, e)">
                  {{ isUnconfirmedDismiss(item) ? '撤回结果待核对' : getCardMeta(item).title }}
                </button>
              </details>

              <!-- Poetic lower-desk breathing whisper for sparse desks -->
              <div v-if="showWhisper" class="dk-whisper">
                <p class="dk-whisper-line serif">木桌还留着大半片安静的空地，适合搁下一句没说完的话、一枚书签，或一张刚醒来的明信片。</p>
                <div class="dk-whisper-actions">
                  <button type="button" class="dk-whisper-btn" @click="openDrawer('compose', true)">
                    <PenLine :size="12" /><span>留一张便签</span>
                  </button>
                  <button type="button" class="dk-whisper-btn" @click="openDrawer('dreams')">
                    <MoonStar :size="12" /><span>翻看梦境明信片</span>
                  </button>
                </div>
              </div>
            </div>
            <div v-else key="empty" class="dk-empty-wrap">
              <EmptyState title="书桌现在很安静" description="可以留一张便签、分享链接、递杯热饮，或者请猫猫写一封手写回信。">
                <template #icon><MessageCircleHeart :size="28" /></template>
                <template #action>
                  <button type="button" class="od-btn od-btn--primary" @click="openDrawer('compose', true)">
                    写一张便签
                  </button>
                </template>
              </EmptyState>
            </div>
          </Transition>
          </div>
        </div>
      </div>
    </div>

    <!-- Dismissible backdrop for the collapsible right stationery drawer -->
    <Transition name="dk-fade">
      <div v-if="sideOpen" class="dk-side-backdrop" aria-hidden="true" @click="sideOpen = false" />
    </Transition>

    <!-- Collapsible Right Stationery Drawer (信笺夹) -->
    <Transition name="dk-slide">
      <aside v-if="sideOpen" id="dk-stationery-drawer" class="dk-side" role="dialog" aria-label="信笺夹">
        <div class="dk-side-titlebar">
          <span class="dk-side-title">
            <Feather :size="13" />
            <span>信笺夹</span>
          </span>
          <button type="button" class="od-btn od-btn--sm od-btn--ghost od-btn--icon dk-side-close" title="收起信笺夹" aria-label="收起信笺夹" @click="sideOpen = false">
            <X :size="15" />
          </button>
        </div>
        <div class="dk-side-head">
          <div v-slide class="dk-tabs" role="tablist">
            <button type="button" :class="{ 'is-active': sideTab === 'compose' }" @click="sideTab = 'compose'">
              <Send :size="12" /><span>便签</span>
            </button>
            <button type="button" :class="{ 'is-active': sideTab === 'capsules' }" @click="sideTab = 'capsules'; loadCapsules()">
              <Mail :size="12" /><span>胶囊</span>
            </button>
            <button type="button" :class="{ 'is-active': sideTab === 'dreams' }" @click="sideTab = 'dreams'">
              <MoonStar :size="12" /><span>梦境</span>
            </button>
          </div>
        </div>

      <div v-if="sideTab === 'compose'" class="dk-pane" @paste="takePhoto" @dragover.prevent @drop.prevent="takePhoto">
        <button v-if="alternate && (alternate.text || alternate.link || alternate.photo || alternate.reply)" type="button" class="od-btn od-btn--sm" :disabled="dropping" @click="swapDraft">切换到另一份草稿</button>
        <div v-if="draft.reply" class="dk-form-actions">
          <span class="truncate" role="status">
            {{ replyCard ? '回信给「' + getCardMeta(replyCard).title + '」' : '原卡片已更新或不可用' }}
          </span>
          <button type="button" class="od-btn od-btn--sm" :disabled="dropping" @click="setReply()">取消引用</button>
        </div>
        <label class="dk-field">
          <span>留给猫猫的话</span>
          <textarea ref="composeInputEl" v-model="noteText" :readonly="dropping" class="od-textarea dk-stationery-input" rows="5" placeholder="写下此刻想分享的小事…" />
        </label>
        <label class="dk-field">
          <span>附加链接（可选）</span>
          <input v-model="noteLink" :readonly="dropping" class="od-input" type="url" placeholder="https://…" />
        </label>
        <div class="dk-photo-field">
          <label class="od-btn od-btn--sm">
            {{ draft.photo ? '更换照片' : '附上照片' }}
            <input type="file" accept="image/png,image/jpeg,image/webp" :disabled="dropping" @change="pickPhoto" />
          </label>
          <span class="truncate">{{ draft.photo?.name || '也可以粘贴或拖入 · ≤ 2 MB' }}</span>
          <button v-if="draft.photo" type="button" class="od-btn od-btn--sm" aria-label="移除照片" :disabled="dropping" @click="attachPhoto()"><X :size="13" /></button>
        </div>
        <div class="dk-form-actions">
          <button type="button" class="od-btn od-btn--primary" :disabled="dropping || (!noteText.trim() && !noteLink.trim() && !draft.photo)" @click="dropNote">
            <Send :size="13" /><span>{{ dropping ? '放置中…' : '放到书桌' }}</span>
          </button>
          <button type="button" class="od-btn dk-reply-btn" :disabled="replying || !bridgeReady || loading || !hasLoaded" @click="requestCatReply">
            <MessageCircleHeart :size="13" /><span>{{ replying ? '书写中…' : '请猫猫回信' }}</span>
          </button>
        </div>
      </div>

      <div v-else-if="sideTab === 'capsules'" class="dk-pane">
        <p class="dk-muted">经历胶囊会根据近期可用的生活足迹生成回顾。拆开后可查看回顾和出处。</p>
        <button type="button" class="od-btn od-btn--primary" :disabled="capsuleBusy" @click="sealCapsule">
          <Mail :size="13" /><span>{{ capsuleBusy ? '处理中…' : '封存时间胶囊' }}</span>
        </button>
        <p v-if="capsuleError" class="dk-muted">胶囊列表未能同步，请重新读取。</p>
        <div v-else-if="capsules.length" class="dk-cap-list">
          <div v-for="cap in capsules" :key="cap.capsule_id" class="dk-cap-item"
            :class="{ 'is-sealed': capsuleStateOf(cap) === 'sealed' }">
            <div class="dk-cap-head">
              <strong>{{ cap.date_bucket || cap.local_date || '经历胶囊' }}</strong>
              <span class="od-pill">{{ mapLabel(CAPSULE_LABELS, capsuleStateOf(cap), capsuleStateOf(cap)) }}</span>
            </div>
            <div v-if="opened?.capsule_id === cap.capsule_id && opened" class="dk-field">
              <p class="dk-modal-text">{{ opened.reflection }}</p>
              <small v-for="(fact, index) in opened.provenance" :key="index">{{ fact.date_bucket }} · {{ fact.label }}</small>
            </div>
            <p v-if="archiveId === cap.capsule_id" role="alert">归档会清除回顾正文，无法恢复。</p>
            <div class="dk-cap-ops">
              <button type="button" class="od-btn od-btn--sm" :disabled="capsuleBusy" @click="capsuleOp(cap.capsule_id, 'open')">{{ capsuleStateOf(cap) === 'sealed' ? '拆开' : '重读' }}</button>
              <button type="button" class="od-btn od-btn--sm" :disabled="capsuleBusy" @click="capsuleOp(cap.capsule_id, 'archive')">{{ archiveId === cap.capsule_id ? '确认清除' : '归档' }}</button>
              <button v-if="archiveId === cap.capsule_id" type="button" class="od-btn od-btn--sm" @click="archiveId = ''">取消</button>
            </div>
          </div>
        </div>
        <p v-else-if="capsulesLoaded" class="dk-muted">暂时还没有时间胶囊。</p>
        <details class="dk-field">
          <summary>手写信草稿</summary>
          <p class="dk-muted">手写内容不参与经历封存，可转到便签核对后再投递。切页前请先转入便签。</p>
          <input v-model="capsuleTitle" class="od-input" placeholder="信封标题" />
          <textarea v-model="capsuleBody" class="od-textarea" rows="3" placeholder="正文内容" />
          <button type="button" class="od-btn" :disabled="!capsuleBody.trim()" @click="noteText = [noteText, capsuleTitle, capsuleBody].filter(Boolean).join('\n'); capsuleTitle = ''; capsuleBody = ''; sideTab = 'compose'">追加到便签草稿</button>
        </details>
      </div>

      <div v-else class="dk-pane">
        <div v-if="dreams.length" class="dk-cap-list">
          <article v-for="d in dreams" :key="d.dream_id || d.id" class="dk-cap-item">
            <div class="dk-cap-head">
              <strong class="truncate">{{ d.title || 'REM 梦境' }}</strong>
              <span class="mono dk-time">{{ d.day_key || '' }}</span>
            </div>
            <p class="dk-dream-text">{{ d.narrative || d.summary || '' }}</p>
            <button type="button" class="od-btn od-btn--sm" @click="pinDream(d.dream_id || d.id)">
              <Pin :size="12" /><span>{{ d.shown_on_desk ? '已在书桌' : '钉上书桌' }}</span>
            </button>
          </article>
        </div>
        <p v-else class="dk-muted">暂无梦境卡片，可去潜意识 MRI 造一次梦。</p>
      </div>
    </aside>
    </Transition>

    <!-- Reader Modal -->
    <Teleport to="body">
      <Transition name="dk-modal">
<div v-if="activeItem" class="dk-modal-bg" @click.self="closeItemModal">
        <div class="dk-modal" role="dialog" aria-modal="true" :aria-label="getCardMeta(activeItem).title">
          <header class="dk-modal-head">
            <span class="dk-type mono" :class="`tone-${getCardMeta(activeItem).tone}`">
              {{ getCardMeta(activeItem).badge }}
            </span>
            <strong class="truncate">{{ getCardMeta(activeItem).title }}</strong>
            <button type="button" class="od-btn od-btn--ghost od-btn--icon" aria-label="关闭" @click="closeItemModal">
              <X :size="15" />
            </button>
          </header>
          <div class="dk-modal-body">
            <img
              v-if="lightboxUrl || mediaUrls[mediaCacheKey(activeItem)]"
              :src="lightboxUrl || mediaUrls[mediaCacheKey(activeItem)]"
              :alt="getCardMeta(activeItem).title"
              class="dk-modal-img"
              :data-modal-revision="modalRevision"
              @error="modalImageFailed"
            />
            <p v-else-if="failedMedia.has(mediaCacheKey(activeItem))" role="status">照片暂时无法显示</p>
            <span v-if="delivery(activeItem)" class="dk-delivery">{{ delivery(activeItem) }}</span>
            <p class="dk-modal-text">{{ getCardMeta(activeItem).body || '（无正文）' }}</p>
            <div v-if="getCardMeta(activeItem).tags.length" class="dk-tags">
              <span v-for="tag in getCardMeta(activeItem).tags" :key="tag" class="dk-tag">{{ tag }}</span>
            </div>
            <div class="dk-modal-actions">
              <a
                v-if="getCardMeta(activeItem).url"
                :href="getCardMeta(activeItem).url"
                target="_blank"
                rel="noopener noreferrer"
                class="od-btn od-btn--sm"
              >
                <ExternalLink :size="12" /><span>打开链接</span>
              </a>
              <button
                type="button"
                class="od-btn od-btn--sm od-btn--primary"
                @click="replyFromModal"
              >
                <Reply :size="12" /><span>回信给这张卡片</span>
              </button>
            </div>
          </div>
        </div>
      </div>

</Transition></Teleport>
  </div>
</template>

<style scoped>
.dk-confirm { padding: 10px; font-size: 12.5px; line-height: 1.55; color: var(--text-primary); border-radius: 10px; background: color-mix(in srgb, var(--accent-rose) 9%, var(--bg-elevated)); border: 1px solid color-mix(in srgb, var(--accent-rose) 28%, transparent); }
.dk-confirm .dk-form-actions { margin-top: 8px; }
.dk-confirm--row {
  grid-column: 1 / -1;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}
.dk-confirm--row span { margin-right: auto; }

/* Full-width breathing walnut desk stage; right stationery drawer slides over smoothly */
.dk-shell {
  position: relative;
  flex: 1;
  min-height: 0;
  height: 100%;
  display: block;
  overflow: hidden;
}
.dk-surface {
  position: relative;
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}
.dk-bg {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  pointer-events: none;
}
.dk-scrim {
  position: absolute;
  inset: 0;
  background: var(--desk-scrim);
  pointer-events: none;
}

/* Tactile ambient glow ripple on ritual interactions */
.dk-ritual-glow {
  --ritual-color: rgba(240, 189, 110, 0.42);
  position: absolute;
  inset: 0;
  z-index: 3;
  pointer-events: none;
  box-shadow:
    inset 0 0 0 2px color-mix(in srgb, var(--ritual-color) 72%, transparent),
    inset 0 0 72px 8px color-mix(in srgb, var(--ritual-color) 55%, transparent);
  animation: dk-ritual-ripple 1.1s var(--ease-out) forwards;
}
.dk-ritual-glow.glow-warm_drink { --ritual-color: rgba(240, 182, 92, 0.50); }
.dk-ritual-glow.glow-pat { --ritual-color: rgba(244, 148, 182, 0.46); }
.dk-ritual-glow.glow-snack { --ritual-color: rgba(251, 191, 114, 0.46); }
@keyframes dk-ritual-ripple {
  0% { opacity: 0; transform: scale(0.992); }
  22% { opacity: 1; transform: scale(1); }
  100% { opacity: 0; transform: scale(1.006); }
}

.dk-bar {
  position: relative;
  z-index: 4;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 11px 16px 8px;
}
.dk-bar-left,
.dk-bar-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.dk-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 27px;
  padding: 0 10px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--bg-glass) 84%, transparent);
  backdrop-filter: saturate(140%) blur(10px);
  -webkit-backdrop-filter: saturate(140%) blur(10px);
  border: 1px solid var(--border-strong);
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
  box-shadow: var(--specular-top), 0 2px 6px -2px rgba(0, 0, 0, 0.14);
}
.dk-glass-btn {
  background: color-mix(in srgb, var(--bg-glass) 84%, transparent);
  backdrop-filter: saturate(140%) blur(10px);
  -webkit-backdrop-filter: saturate(140%) blur(10px);
  border-color: var(--border-strong);
}
.dk-ritual-btn.is-glowing {
  border-color: color-mix(in srgb, var(--accent-gold) 70%, transparent);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent-gold) 24%, transparent), 0 0 18px -2px color-mix(in srgb, var(--accent-gold) 52%, transparent);
  color: var(--accent-gold);
}
.dk-compose-trigger {
  position: relative;
  border-radius: 999px;
  padding: 0 13px;
  height: 28px;
  border-color: color-mix(in srgb, var(--accent-gold) 44%, var(--border-strong));
  background: linear-gradient(135deg, color-mix(in srgb, var(--accent-gold) 20%, var(--bg-glass)), color-mix(in srgb, var(--accent-indigo) 14%, var(--bg-glass)));
  backdrop-filter: saturate(140%) blur(10px);
  -webkit-backdrop-filter: saturate(140%) blur(10px);
  color: var(--text-primary);
  font-weight: 600;
  box-shadow: var(--specular-top), 0 4px 16px -6px color-mix(in srgb, var(--accent-gold) 42%, rgba(0, 0, 0, 0.3));
  transition: transform 180ms var(--spring-snappy), border-color 180ms var(--ease-out), box-shadow 200ms var(--ease-out), background 180ms var(--ease-out);
}
.dk-compose-trigger svg {
  color: var(--accent-gold);
}
.dk-compose-trigger:hover:not(:disabled) {
  transform: translateY(-1px);
  border-color: color-mix(in srgb, var(--accent-gold) 72%, var(--border-strong));
  box-shadow: var(--specular-top), 0 8px 22px -8px color-mix(in srgb, var(--accent-gold) 52%, rgba(0, 0, 0, 0.34));
}
.dk-compose-trigger.is-open {
  background: color-mix(in srgb, var(--bg-elevated) 92%, transparent);
  border-color: var(--border-strong);
}

/* Canvas & Quiet Subbar */
.dk-canvas {
  position: relative;
  z-index: 2;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 2px 18px 34px;
}
.dk-stage-inner {
  width: 100%;
  max-width: 1280px;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.dk-subbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.dk-view-toggle {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--bg-glass) 80%, transparent);
  border: 1px solid var(--border-subtle);
  box-shadow: var(--shadow-well);
}
.dk-view-toggle button {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 24px;
  padding: 0 10px;
  border: 0;
  border-radius: 999px;
  background: transparent;
  color: var(--text-secondary);
  font-size: 11.5px;
  font-weight: 500;
  transition: background-color 150ms var(--ease-out), color 150ms var(--ease-out), box-shadow 150ms var(--ease-out);
}
.dk-view-toggle button.is-active {
  background: var(--bg-surface);
  color: var(--text-primary);
  font-weight: 600;
  box-shadow: var(--specular-top), 0 1px 4px rgba(0, 0, 0, 0.16);
}
.dk-search {
  position: relative;
  display: inline-flex;
  align-items: center;
  width: min(260px, 100%);
  height: 30px;
  border-radius: 999px;
  padding: 0 10px 0 29px;
  background: color-mix(in srgb, var(--bg-glass) 82%, transparent);
  border: 1px solid var(--border-subtle);
  box-shadow: var(--shadow-well);
  transition: border-color 160ms var(--ease-out), background-color 160ms var(--ease-out);
}
.dk-search:focus-within {
  border-color: var(--border-focus);
  background: color-mix(in srgb, var(--bg-surface) 92%, transparent);
}
.dk-search-icon {
  position: absolute;
  left: 10px;
  color: var(--text-muted);
  pointer-events: none;
}
.dk-search input {
  width: 100%;
  min-width: 0;
  border: 0;
  outline: 0;
  background: transparent;
  font-size: 12px;
  color: var(--text-primary);
}
.dk-search input::placeholder { color: var(--text-muted); }
.dk-search-clear {
  border: 0;
  background: transparent;
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 2px;
  border-radius: 999px;
}
.dk-search-clear:hover { color: var(--text-primary); background: var(--bg-hover); }

/* Organic Gallery Zones */
.dk-gallery-wrap {
  display: flex;
  flex-direction: column;
  gap: 20px;
}
.dk-spotlight-zone {
  position: relative;
  padding: 12px 14px 16px;
  border-radius: 18px;
  border: 1px solid color-mix(in srgb, var(--accent-gold) 24%, var(--border-subtle));
  background:
    radial-gradient(620px 260px at 50% -20%, color-mix(in srgb, var(--accent-gold) 18%, transparent), transparent 68%),
    color-mix(in srgb, var(--bg-glass) 26%, transparent);
  box-shadow: inset 0 1px 0 color-mix(in srgb, var(--accent-gold) 26%, transparent);
}
.dk-zone-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
}
.dk-zone-head.is-quiet {
  margin-bottom: 10px;
  opacity: 0.85;
}
.dk-zone-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  font-weight: 650;
  letter-spacing: 0.04em;
  color: var(--accent-gold);
  white-space: nowrap;
}
.dk-zone-head.is-quiet .dk-zone-label {
  color: var(--text-secondary);
  font-weight: 560;
}
.dk-zone-hint {
  font-style: normal;
  font-size: 12px;
  font-weight: 500;
  padding: 1px 7px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--accent-gold) 16%, transparent);
  border: 1px solid color-mix(in srgb, var(--accent-gold) 30%, transparent);
  color: var(--accent-gold);
}
.dk-zone-rule {
  flex: 1;
  height: 1px;
  background: linear-gradient(90deg, color-mix(in srgb, var(--accent-gold) 28%, transparent), transparent);
}
.dk-zone-head.is-quiet .dk-zone-rule {
  background: linear-gradient(90deg, var(--border-subtle), transparent);
}

.dk-spotlight-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 330px), 1fr));
  gap: 14px;
  align-items: stretch;
}
.dk-spotlight-grid.is-single {
  grid-template-columns: minmax(0, 1fr);
}
.dk-spotlight-zone:has(.is-single) {
  max-width: 800px;
  margin-inline: auto;
  background: radial-gradient(ellipse at top, color-mix(in srgb, var(--accent-gold) 22%, transparent), transparent 72%);
}
.dk-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 262px), 1fr));
  gap: 14px;
  align-items: stretch;
}

/* Material-Differentiated Tactile Desk Objects */
.dk-card {
  --card-accent: var(--accent-gold);
  --card-tint: transparent;
  --card-tilt: 0deg;
  position: relative;
  display: flex;
  flex-direction: column;
  height: 100%;
  gap: 9px;
  padding: 14px 15px 12px;
  border-radius: 13px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  background-image: linear-gradient(165deg, var(--card-tint), transparent 58%);
  box-shadow: var(--specular-top), var(--shadow-card);
  transform-origin: 50% 42%;
  transition:
    border-color 180ms var(--ease-out),
    background-color 180ms var(--ease-out),
    transform 260ms var(--spring-snappy),
    box-shadow 240ms var(--ease-out);
}
.dk-card:hover,
.dk-card:focus-within {
  border-color: color-mix(in srgb, var(--card-accent) 42%, var(--border-strong));
  transform: rotate(0deg) translateY(-3px);
  box-shadow:
    var(--specular-top),
    0 16px 32px -16px rgba(0, 0, 0, 0.34),
    0 0 0 1px color-mix(in srgb, var(--card-accent) 16%, transparent);
  z-index: 2;
}
.dk-card.tone-violet { --card-accent: var(--accent-violet); --card-tint: color-mix(in srgb, var(--card-accent) 8%, transparent); }
.dk-card.tone-pink { --card-accent: var(--accent-pink); --card-tint: color-mix(in srgb, var(--card-accent) 7%, transparent); }
.dk-card.tone-cyan { --card-accent: var(--accent-cyan); --card-tint: color-mix(in srgb, var(--card-accent) 5%, transparent); }
.dk-card.tone-emerald { --card-accent: var(--accent-emerald); --card-tint: color-mix(in srgb, var(--card-accent) 5%, transparent); }
.dk-card.tone-cobalt { --card-accent: var(--accent-indigo); --card-tint: color-mix(in srgb, var(--card-accent) 6%, transparent); }
.dk-card.tone-amber { --card-accent: var(--accent-gold); --card-tint: color-mix(in srgb, var(--card-accent) 7%, transparent); }

/* NOTE → Warm paper note with subtle pinned tack/washi tape feel */
.dk-card.mat-note {
  border-radius: 6px 12px 12px 12px;
  border-top: 2px solid color-mix(in srgb, var(--accent-gold) 44%, var(--border-subtle));
  background: color-mix(in srgb, #f5e6c8 8%, var(--bg-surface));
}
.dk-card.mat-note::before {
  content: "";
  position: absolute;
  top: -5px;
  left: 50%;
  width: 34px;
  height: 9px;
  transform: translateX(-50%) rotate(-1.5deg);
  border-radius: 2px;
  background: color-mix(in srgb, var(--accent-gold) 36%, rgba(255, 245, 220, 0.25));
  border: 1px solid color-mix(in srgb, var(--accent-gold) 32%, transparent);
  box-shadow: 0 2px 4px rgba(0, 0, 0, 0.14);
  pointer-events: none;
}
:is([data-theme="light"]) .dk-card.mat-note {
  background: linear-gradient(172deg, #fffaf0 0%, #f8f0df 100%);
  border-color: rgba(154, 91, 20, 0.20);
  border-top-color: rgba(154, 91, 20, 0.42);
}

/* REM POSTCARD → Soft violet-starlight postcard with postmark motif + deterministic <= 1.2deg tilt on desktop */
.dk-card.mat-postcard {
  border-radius: 8px;
  background:
    radial-gradient(240px 120px at 96% 4%, color-mix(in srgb, var(--accent-violet) 16%, transparent), transparent 72%),
    color-mix(in srgb, var(--accent-violet) 9%, var(--bg-surface));
  border: 1px solid color-mix(in srgb, var(--accent-violet) 32%, var(--border-subtle));
  box-shadow:
    inset 0 0 0 3px color-mix(in srgb, var(--bg-surface) 88%, transparent),
    inset 0 0 0 4px color-mix(in srgb, var(--accent-violet) 22%, transparent),
    0 12px 28px -18px rgba(32, 16, 68, 0.56);
}
:is([data-theme="light"]) .dk-card.mat-postcard {
  background:
    radial-gradient(240px 120px at 96% 4%, rgba(109, 40, 217, 0.10), transparent 72%),
    linear-gradient(165deg, #f9f6ff 0%, #f1ecfb 100%);
  border-color: rgba(109, 40, 217, 0.24);
  box-shadow:
    inset 0 0 0 3px rgba(255, 255, 255, 0.72),
    inset 0 0 0 4px rgba(109, 40, 217, 0.16),
    0 10px 24px -16px rgba(64, 34, 128, 0.26);
}
.dk-postmark {
  position: absolute;
  top: 34px;
  right: 12px;
  width: 38px;
  height: 38px;
  border-radius: 999px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 9px;
  font-weight: 700;
  letter-spacing: 0.04em;
  color: color-mix(in srgb, var(--accent-violet) 68%, transparent);
  border: 1.5px dashed color-mix(in srgb, var(--accent-violet) 42%, transparent);
  background: color-mix(in srgb, var(--accent-violet) 6%, transparent);
  transform: rotate(12deg);
  pointer-events: none;
  opacity: 0.78;
}
.dk-card.mat-postcard .dk-card-title {
  padding-right: 44px;
}
@media (hover: hover) and (min-width: 760px) {
  .dk-card.mat-postcard {
    transform: rotate(var(--card-tilt, -0.8deg));
  }
  .dk-card.mat-postcard:hover,
  .dk-card.mat-postcard:focus-within {
    transform: rotate(0deg) translateY(-4px);
  }
}

/* LINK → Crisp cyan-indigo bookmark ribbon clipping */
.dk-card.mat-bookmark {
  border-radius: 6px 12px 12px 6px;
  padding-left: 19px;
  border-left: 4px solid color-mix(in srgb, var(--accent-indigo) 72%, var(--accent-cyan));
  background:
    linear-gradient(110deg, color-mix(in srgb, var(--accent-cyan) 7%, transparent), transparent 46%),
    color-mix(in srgb, var(--accent-indigo) 5%, var(--bg-surface));
}
.dk-card.mat-bookmark::after {
  content: "";
  position: absolute;
  top: 0;
  right: 16px;
  width: 10px;
  height: 16px;
  background: linear-gradient(180deg, var(--accent-indigo), var(--accent-cyan));
  clip-path: polygon(0 0, 100% 0, 100% 100%, 50% 72%, 0 100%);
  opacity: 0.72;
  pointer-events: none;
}
:is([data-theme="light"]) .dk-card.mat-bookmark {
  background: linear-gradient(160deg, #f4f8ff 0%, #eef3fc 100%);
  border-color: rgba(63, 75, 216, 0.20);
  border-left-color: rgba(10, 138, 163, 0.75);
}

/* REPLY → Soft rose letter stationery */
.dk-card.mat-letter {
  border-radius: 12px;
  border-top: 2px solid color-mix(in srgb, var(--accent-pink) 48%, transparent);
  background: color-mix(in srgb, var(--accent-pink) 6%, var(--bg-surface));
}
:is([data-theme="light"]) .dk-card.mat-letter {
  background: linear-gradient(168deg, #fff6fa 0%, #fbeef4 100%);
  border-color: rgba(190, 24, 93, 0.18);
  border-top-color: rgba(190, 24, 93, 0.42);
}

/* PHOTO → Clean gallery mat frame */
.dk-card.mat-photo {
  border-radius: 8px;
  padding-bottom: 13px;
}
:is([data-theme="light"]) .dk-card.mat-photo {
  background: #ffffff;
}

/* MUSIC → Cool vinyl sleeve */
.dk-card.mat-music {
  border-left: 3px solid color-mix(in srgb, var(--accent-cyan) 64%, transparent);
}

/* RITUAL → Warm honey coaster */
.dk-card.mat-ritual {
  border-radius: 15px;
  background: color-mix(in srgb, var(--accent-gold) 8%, var(--bg-surface));
}
:is([data-theme="light"]) .dk-card.mat-ritual {
  background: linear-gradient(168deg, #fff8eb 0%, #f8eedc 100%);
}

/* Spotlight warm amber lamp-glow rim */
.dk-card.is-spotlight {
  border-color: color-mix(in srgb, var(--accent-gold) 44%, var(--border-strong));
  box-shadow:
    var(--specular-top),
    0 0 0 1px color-mix(in srgb, var(--accent-gold) 26%, transparent),
    0 18px 36px -18px rgba(0, 0, 0, 0.42),
    0 0 28px -14px color-mix(in srgb, var(--accent-gold) 50%, transparent);
}
.dk-card.is-pinned {
  border-color: color-mix(in srgb, var(--accent-gold) 54%, var(--border-strong));
}

.dk-card-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.dk-type {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding-left: 7px;
  border-left: 2.5px solid var(--card-accent);
  line-height: 1.15;
  font-size: 12px;
  font-weight: 650;
  letter-spacing: 0.04em;
  color: var(--card-accent);
}
.dk-type.tone-violet { color: var(--accent-violet); }
.dk-type.tone-pink { color: var(--accent-pink); }
.dk-type.tone-cyan { color: var(--accent-cyan); }
.dk-type.tone-emerald { color: var(--accent-emerald); }
.dk-type.tone-cobalt { color: var(--accent-indigo); }
.dk-type.tone-amber { color: var(--accent-gold); }

.dk-src-chip {
  font-size: 12px;
  font-weight: 560;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--accent-pink-soft);
  color: var(--accent-pink);
}
.dk-pin-label {
  font-size: 12px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--accent-gold-soft);
  color: var(--accent-gold);
}
.dk-time {
  font-size: 12px;
  color: var(--text-muted);
}
.dk-card-btns {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 2px;
}
.dk-card-btns button,
.dk-icon-link {
  width: 24px;
  height: 24px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 7px;
  border: 0;
  background: transparent;
  color: var(--text-muted);
  text-decoration: none;
}
.dk-card-btns button:hover,
.dk-icon-link:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.dk-card-img {
  width: 100%;
  max-height: 180px;
  object-fit: cover;
  border-radius: 8px;
  cursor: pointer;
  border: 1px solid var(--border-subtle);
}
.dk-img-skeleton {
  height: 92px;
  border-radius: 8px;
  display: flex;
  align-items: center;
  justify-content: center;
  position: relative;
  overflow: hidden;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  color: var(--text-muted);
  font-size: 12px;
  letter-spacing: 0.08em;
}
.dk-img-skeleton::after {
  content: "";
  position: absolute;
  inset: 0;
  background: linear-gradient(100deg, transparent 22%, color-mix(in srgb, var(--bg-surface) 78%, transparent) 50%, transparent 78%);
  animation: dk-shimmer 1.6s ease-in-out infinite;
  pointer-events: none;
}
.dk-card-title {
  margin: 0;
  font-size: 14px;
  font-weight: 650;
  line-height: 1.35;
  color: var(--text-primary);
}
.dk-card-body {
  margin: 0;
  font-family: var(--font-serif);
  font-size: 15px;
  color: var(--text-primary);
  line-height: 1.8;
  display: -webkit-box;
  -webkit-line-clamp: 4;
  -webkit-box-orient: vertical;
  overflow: hidden;
  white-space: pre-wrap;
}
.dk-card.is-spotlight .dk-card-body {
  -webkit-line-clamp: 5;
}
.dk-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}
.dk-tag {
  font-size: 12px;
  padding: 2px 7px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--bg-elevated) 84%, transparent);
  color: var(--text-secondary);
}
.dk-card-foot {
  margin-top: auto;
  display: flex;
  align-items: center;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--border-subtle);
}
.dk-foot-actions {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.dk-sub {
  font-size: 12px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.dk-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11.5px;
  color: var(--accent-indigo);
  text-decoration: none;
}
.dk-reply-chip {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  font-size: 11.5px;
  font-weight: 500;
  padding: 3px 7px;
  border-radius: 7px;
  transition: background-color 140ms var(--ease-out), color 140ms var(--ease-out), border-color 140ms var(--ease-out);
}
.dk-reply-chip:hover {
  background: var(--accent-gold-soft);
  border-color: color-mix(in srgb, var(--accent-gold) 30%, transparent);
  color: var(--accent-gold);
}
.dk-read-btn {
  border: 0;
  background: var(--bg-elevated);
  color: var(--text-primary);
  font-size: 11.5px;
  font-weight: 500;
  padding: 3px 9px;
  border-radius: 7px;
}
.dk-read-btn:hover {
  background: var(--bg-active);
  color: var(--accent-cobalt);
}

/* Compact List Mode for Day-100 Browsing */
.dk-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.dk-list-row {
  --card-accent: var(--accent-gold);
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto auto;
  align-items: center;
  gap: 10px;
  padding: 9px 12px;
  border-radius: 11px;
  border: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--bg-surface) 92%, transparent);
  box-shadow: var(--specular-top), 0 2px 10px -6px rgba(0, 0, 0, 0.2);
  cursor: pointer;
  transition: border-color 160ms var(--ease-out), background-color 160ms var(--ease-out), transform 160ms var(--ease-out);
}
.dk-list-row.has-thumb {
  grid-template-columns: auto auto minmax(0, 1fr) auto auto;
}
.dk-list-row:hover {
  border-color: color-mix(in srgb, var(--card-accent) 44%, var(--border-strong));
  background: var(--bg-elevated);
  transform: translateX(2px);
}
.dk-list-row.tone-violet { --card-accent: var(--accent-violet); }
.dk-list-row.tone-pink { --card-accent: var(--accent-pink); }
.dk-list-row.tone-cyan { --card-accent: var(--accent-cyan); }
.dk-list-row.tone-emerald { --card-accent: var(--accent-emerald); }
.dk-list-row.tone-cobalt { --card-accent: var(--accent-indigo); }
.dk-list-row.tone-amber { --card-accent: var(--accent-gold); }
.dk-list-row.is-pinned {
  border-left: 3px solid var(--accent-gold);
}
.dk-list-dot {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  background: var(--card-accent);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--card-accent) 18%, transparent);
}
.dk-list-thumb {
  width: 34px;
  height: 34px;
  border-radius: 6px;
  object-fit: cover;
  border: 1px solid var(--border-subtle);
}
.dk-list-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.dk-list-top {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.dk-list-badge {
  font-size: 10px;
  font-weight: 650;
  color: var(--card-accent);
  white-space: nowrap;
}
.dk-list-title {
  font-size: 13px;
  font-weight: 620;
  color: var(--text-primary);
}
.dk-list-body {
  margin: 0;
  font-size: 12px;
  font-family: var(--font-serif);
  color: var(--text-secondary);
}
.dk-list-time {
  white-space: nowrap;
  justify-self: end;
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.dk-list-row .dk-card-btns {
  margin-left: 0;
  flex-shrink: 0;
}

/* Understated poetic lower-desk breathing whisper */
.dk-whisper {
  margin: 18px auto 6px;
  padding: 20px 18px 8px;
  max-width: 720px;
  text-align: center;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  border-top: 1px dashed color-mix(in srgb, var(--border-strong) 78%, transparent);
}
.dk-whisper-line {
  margin: 0;
  font-size: 13px;
  line-height: 1.75;
  text-wrap: balance;
  color: color-mix(in srgb, var(--text-secondary) 92%, transparent);
  text-shadow: 0 1px 10px color-mix(in srgb, var(--bg-canvas) 75%, transparent);
}
.dk-whisper-actions {
  display: inline-flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
}
.dk-whisper-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 12px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--border-strong) 82%, transparent);
  background: color-mix(in srgb, var(--bg-glass) 62%, transparent);
  color: var(--text-primary);
  font-size: 12px;
  transition: border-color 160ms var(--ease-out), background-color 160ms var(--ease-out), transform 160ms var(--spring-snappy);
}
.dk-whisper-btn:hover {
  border-color: color-mix(in srgb, var(--accent-gold) 48%, var(--border-strong));
  background: color-mix(in srgb, var(--bg-surface) 88%, transparent);
  transform: translateY(-1px);
}

.dk-empty-wrap {
  margin: 48px auto;
  max-width: 420px;
  border-radius: var(--radius-lg);
  border: 1px solid var(--border-strong);
  background: var(--bg-glass);
}
.dk-no-match {
  margin: 28px auto;
}

/* Collapsible Right Stationery Drawer (信笺夹) — always slides over smoothly without squeezing the desk */
.dk-side-backdrop {
  display: block;
  position: absolute;
  inset: 0;
  z-index: 18;
  background: rgba(10, 12, 18, 0.22);
  backdrop-filter: blur(2px);
  -webkit-backdrop-filter: blur(2px);
}
.dk-side {
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  width: min(352px, 92%);
  z-index: 20;
  display: flex;
  flex-direction: column;
  border-left: 1px solid var(--border-strong);
  background:
    linear-gradient(180deg, color-mix(in srgb, var(--accent-gold) 6%, transparent) 0%, transparent 120px),
    var(--bg-rail);
  box-shadow: var(--shadow-float);
  overflow-y: auto;
}
.dk-side-titlebar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 12px 4px;
}
.dk-side-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 650;
  color: var(--text-primary);
  letter-spacing: 0.03em;
}
.dk-side-title svg {
  color: var(--accent-gold);
}
.dk-side-head {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px 0;
}
.dk-side-close {
  flex-shrink: 0;
}
.dk-stationery-input {
  font-family: var(--font-serif);
  line-height: 1.72;
  background: color-mix(in srgb, var(--accent-gold) 4%, var(--bg-input));
}
@media (prefers-reduced-motion: reduce) {
  .dk-img-skeleton::after,
  .dk-ritual-glow {
    animation: none !important;
  }
  .dk-ritual-glow {
    opacity: 0.45;
  }
  .dk-card.mat-postcard {
    transform: none !important;
  }
}
@keyframes dk-shimmer {
  from { transform: translate3d(-100%,0,0); }
  to { transform: translate3d(100%,0,0); }
}
.dk-tabs {
  flex: 1;
  min-width: 0;
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 4px;
  padding: 3px;
  border-radius: 10px;
  background: var(--bg-input);
  box-shadow: var(--shadow-well);
  border: 1px solid var(--border-subtle);
}
.dk-tabs button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 28px;
  border-radius: 7px;
  border: 0;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 500;
}
.dk-tabs button.is-active {
  background: var(--bg-surface);
  color: var(--text-primary);
  font-weight: 600;
  box-shadow: var(--shadow-card);
}
.dk-pane {
  display: flex;
  flex-direction: column;
  gap: 11px;
  padding: 12px 12px 24px;
}
.dk-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 12px;
  color: var(--text-secondary);
}
.dk-form-actions {
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.dk-reply-btn {
  background: var(--bg-elevated);
  border-color: color-mix(in srgb, var(--accent-pink) 34%, var(--border-strong));
  color: var(--text-primary);
  box-shadow: var(--specular-top), 0 1px 3px rgba(0, 0, 0, 0.14);
}
.dk-reply-btn svg {
  color: var(--accent-pink);
}
.dk-reply-btn:hover:not(:disabled) {
  background: color-mix(in srgb, var(--accent-pink) 12%, var(--bg-elevated));
  border-color: color-mix(in srgb, var(--accent-pink) 58%, var(--border-strong));
  color: var(--text-primary);
}
:is([data-theme="dark"]) .dk-reply-btn {
  background: color-mix(in srgb, var(--accent-pink) 14%, var(--bg-elevated));
  border-color: color-mix(in srgb, var(--accent-pink) 46%, rgba(200, 210, 255, 0.24));
  color: #F4F6FB;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.1), 0 4px 14px -8px rgba(244, 114, 182, 0.48);
}
:is([data-theme="dark"]) .dk-reply-btn:hover:not(:disabled) {
  background: color-mix(in srgb, var(--accent-pink) 22%, var(--bg-elevated));
  border-color: color-mix(in srgb, var(--accent-pink) 68%, rgba(255, 255, 255, 0.28));
}
.dk-cap-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 4px;
}
.dk-cap-item {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
}
.dk-cap-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 12.5px;
}
.dk-cap-ops {
  display: flex;
  gap: 6px;
}
.dk-dream-text {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.dk-muted {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--text-muted);
}

.dk-modal-bg {
  position: fixed;
  inset: 0;
  z-index: 220;
  background: rgba(0, 0, 0, 0.56);
  backdrop-filter: blur(8px);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
}
.dk-modal {
  width: min(560px, 100%);
  max-height: 82vh;
  display: flex;
  flex-direction: column;
  border-radius: var(--radius-lg);
  border: 1px solid var(--border-strong);
  background: var(--bg-surface);
  box-shadow: var(--shadow-float);
  overflow: hidden;
}
.dk-modal-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 11px 14px;
  border-bottom: 1px solid var(--border-subtle);
}
.dk-modal-head strong {
  flex: 1;
  font-size: 14px;
}
.dk-overflow {
  width: 100%;
  padding: 12px;
  background: var(--bg-rail);
  color: var(--text-primary);
  border-radius: 12px;
  overflow-wrap: anywhere;
}
.dk-overflow summary { cursor: pointer; }
.dk-overflow button { margin: 4px; max-width: 100%; white-space: normal; }
.dk-modal-body {
  min-height: 0;
  overflow-wrap: anywhere;
  padding: 14px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.dk-modal-img {
  width: 100%;
  max-height: 360px;
  object-fit: contain;
  border-radius: 10px;
}
.dk-modal-text {
  margin: 0;
  font-family: var(--font-serif);
  font-size: 13.5px;
  line-height: 1.72;
  white-space: pre-wrap;
  color: var(--text-primary);
}
.dk-modal-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding-top: 10px;
  border-top: 1px solid var(--border-subtle);
}

.is-spinning { animation: dk-spin 0.8s linear infinite; }
@keyframes dk-spin { to { transform: rotate(360deg); } }

.dk-fade-enter-active,
.dk-fade-leave-active {
  transition: opacity 200ms var(--ease-out);
}
.dk-fade-enter-from,
.dk-fade-leave-to {
  opacity: 0;
}
.dk-slide-enter-active {
  transition: opacity 220ms var(--spring-smooth), transform 280ms var(--spring-smooth);
}
.dk-slide-leave-active {
  transition: opacity 150ms var(--ease-out), transform 190ms var(--ease-out);
}
.dk-slide-enter-from,
.dk-slide-leave-to {
  opacity: 0;
  transform: translateX(22px);
}

/* Responsive polish for 720x700 & narrow embedded panes */
@media (max-width: 760px) {
  .dk-bar {
    padding: 9px 12px 6px;
  }
  .dk-canvas {
    padding: 2px 12px 26px;
  }
  .dk-spotlight-zone {
    padding: 10px 10px 12px;
  }
  .dk-list-row,
  .dk-list-row.has-thumb {
    grid-template-columns: auto minmax(0, 1fr) auto;
    gap: 8px;
  }
  .dk-list-thumb,
  .dk-list-time {
    display: none;
  }
  .dk-search {
    width: 100%;
  }
}
@media (min-width: 1060px) {
  .dk-side-backdrop {
    background: rgba(10, 12, 18, 0.10);
    backdrop-filter: none;
    -webkit-backdrop-filter: none;
  }
}
.dk-card, .dk-list-copy, .dk-card-head { min-width: 0; overflow-wrap: anywhere; }
.dk-card-foot { flex-wrap: wrap; }
.dk-delivery { display: inline-flex; gap: 5px; align-items: center; font-size: 12px; color: var(--text-secondary); }
.dk-card.mat-letter {
  background: linear-gradient(165deg, color-mix(in srgb, var(--bg-elevated) 88%, #c79564), var(--bg-surface));
  border: 1px solid var(--border-strong); border-radius: 5px;
}
.dk-card.mat-letter .dk-card-title, .dk-card.mat-photo .dk-card-title {
  font-family: "STKaiti", "KaiTi", var(--font-serif); font-size: 19px; font-weight: 500;
}
.dk-card.mat-letter .dk-card-body {
  background: repeating-linear-gradient(transparent 0 26px, var(--border-subtle) 26px 27px);
}
.dk-card.mat-letter .dk-delivery { color: var(--accent-gold); }
.dk-card.mat-photo { padding: 12px 12px 19px; border-radius: 3px; }
.dk-card.mat-photo .dk-card-img { border-radius: 1px; box-shadow: inset 0 0 0 1px var(--border-strong); }
.dk-card.mat-postcard .dk-postmark { top: 44px; }
.dk-card.mat-postcard .dk-card-body { padding-right: 36px; }
.dk-card.mat-bookmark { align-self: start; height: auto; }
.dk-cap-item.is-sealed {
  background: linear-gradient(164deg, var(--accent-gold-soft) 48%, var(--border-strong) 49%, transparent 50%),var(--bg-surface);
}
.dk-cap-item.is-sealed .dk-cap-head::before, .effect-seal .dk-envelope::after {
  content: "✦"; display: grid; place-items: center; height: 24px; width: 24px; color: #ffdf9e;
  border: 3px double #c76b53; background: #902f24; box-shadow: 0 2px 4px #31150940; border-radius: 50%;
}
.dk-receipt {
  position: absolute; left: 7%; bottom: 10%; z-index: 12; color: #ffe1a8;
  filter: drop-shadow(0 8px 8px #220d0055); pointer-events: none;
  animation: desk-arrive 2.2s both;
}
.effect-warm_drink { animation-duration: 4.8s; }
.dk-shell.is-drawer-open .dk-receipt { z-index: 21; }
@media (max-width: 600px) {
  .dk-shell.is-drawer-open .dk-receipt { left: calc(50% - 26px); bottom: 19%; }
}
.dk-cup {
  width: 56px; height: 42px; border-radius: 10% 10% 40% 40%; position: relative;
  background: linear-gradient(115deg,#ebcd94,#fff6dd 27%,#b4916d);
}
.dk-cup::before { content: ""; position: absolute; top: -6px; left: 0; right: 0; height: 14px;
  background: #724127; border: 3px solid #fff4d8; border-radius: 50%; }
.dk-cup::after { content: ""; position: absolute; top: 6px; right: -17px; width: 22px; height: 23px;
  border: 5px solid #e9d2ae; border-left: 0; border-radius: 0 55% 65% 0; }
.dk-cup i { position: absolute; bottom: 100%; left: 20%; height: 28px; width: 9px; border-left: 3px solid #fff7e2; border-radius: 50%; filter: blur(2px); animation: desk-steam 1.8s infinite; }
.dk-cup i:nth-child(2) { left: 49%; animation-delay: -.7s; }
.dk-cup i:nth-child(3) { left: 72%; animation-delay: -1.3s; }
.dk-envelope { position: relative; width: 80px; height: 50px; background: #d9b98a; border-radius: 3px; }
.dk-envelope::before, .dk-envelope i { content: ""; position: absolute; inset: 0; background: #fff0ce;
  clip-path: polygon(0 0,100% 0,50% 63%); transform-origin: top; animation: desk-fold .65s both; }
.dk-envelope i { inset: 4px 8px; clip-path: none; background: #fffaf0; animation: none; }
.effect-reply .dk-envelope i { transform: translateY(-19px); }
.dk-envelope::before { z-index: 1; }
.effect-seal .dk-envelope::after { position: absolute; left: 28px; top: 16px; z-index: 2; animation: desk-stamp .35s .58s both; }
.dk-card.just-delivered { animation: desk-land .7s var(--spring-smooth); }
@keyframes desk-steam { from { opacity: 0; transform: translateY(0); } 40% { opacity: .85; } to { opacity: 0; transform: translate(5px,-22px); } }
@keyframes desk-fold { from { transform: perspective(170px) rotateX(-170deg); } to { transform: none; } }
@keyframes desk-stamp { from { opacity: 0; transform: scale(1.7); } to { opacity: 1; transform: none; } }
@keyframes desk-land { from { opacity: .3; transform: translate(20px,-26px) rotate(3deg); } to { transform: none; } }
@keyframes desk-arrive { 0% { opacity: 0; transform: translateY(-20px) rotate(-6deg); } 20%, 80% { opacity: 1; transform: none; } 100% { opacity: 0; transform: translateY(-6px); } }
@media (prefers-reduced-motion: reduce) {
  .dk-receipt, .dk-ritual-glow { display: none; }
  .dk-card.just-delivered { animation: none; }
}
@media (max-width: 600px) {
  .dk-bar-actions { gap: 5px; }
  .dk-bar-actions .od-btn { height: 34px; padding-inline: 8px; }
  .dk-ritual-btn svg { display: none; }
  .dk-list-row { padding-inline: 8px; }
}
.dk-photo-field { display: flex; align-items: center; gap: 6px; color: var(--text-secondary); font-size: 11px; }
.dk-photo-field label { position: relative; flex: none; overflow: hidden; }
.dk-photo-field label:focus-within { outline: 2px solid var(--border-focus); }
.dk-photo-field input { position: absolute; inset: 0; width: 100%; opacity: 0; cursor: pointer; }
.dk-stage-host { min-width: 0; }
.dk-revoke-placeholders {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 12px;
}
.dk-revoke-placeholders.is-list {
  grid-template-columns: 1fr;
  gap: 8px;
}
.dk-revoke-skeleton {
  height: 112px;
  border-radius: 12px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  opacity: 0.55;
}
.dk-revoke-placeholders.is-list .dk-revoke-skeleton {
  height: 54px;
  border-radius: 10px;
}
.dk-card--unconfirmed {
  border-style: dashed;
  border-color: color-mix(in srgb, var(--status-warn, #f5a524) 48%, var(--border-strong));
  opacity: 0.9;
}
</style>
