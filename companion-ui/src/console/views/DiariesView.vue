<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useDelayedLoading } from '../../../../dashboard/src/utils/livingMotion';
import {
  BookOpen, ChevronLeft, ChevronRight, Download, Maximize2, Minimize2,
  Orbit, PawPrint, Printer, RefreshCw, Search, Sparkles, X,
} from '@lucide/vue';
import { diaryPlaceKey, type DiaryPlace } from '../diaryPlace';
import DiaryLandscape from './DiaryLandscape.vue';
import type { PluginBridge } from '@shared/bridge';
import { DIARY_KIND_LABELS, mapLabel } from '@shared/labels';
import type { DiarySummary } from '@shared/types';
import EmptyState from '@shared/components/EmptyState.vue';

const props = defineProps<{
  bridge: PluginBridge | null;
  bridgeReady: boolean;
  refreshNonce: number;
  focusEntry?: string;
}>();

const emit = defineEmits<{
  explore: [origin: import('@shared/types').ReadingOrigin];
  toast: [tone: 'ok' | 'warn' | 'err', text: string];
}>();

const place = inject(diaryPlaceKey, ref<DiaryPlace>());
const paper = ref<HTMLElement>();
const catalog = ref<HTMLElement>();
const searchInput = ref<HTMLInputElement>();
const quiet = ref(false);
const size = ref(place.value?.size ?? 0);
const fraction = ref(0);
const scrollable = ref(false);
const diaries = ref<DiarySummary[]>([]);
const query = ref('');
const listError = ref(false);
const loadingList = ref(false);
const loadingDetail = ref(false);
const hasLoaded = ref(false);
const naming = ref(false);
const selected = ref<DiarySummary | null>(null);
const showListProgress = useDelayedLoading(() => (loadingList.value || (!hasLoaded.value && props.bridgeReady)) && !diaries.value.length && !listError.value);
const showReaderProgress = useDelayedLoading(() => loadingDetail.value ||
  (!selected.value && !listError.value && (loadingList.value || (!hasLoaded.value && props.bridgeReady))));
const detailText = ref('');
const detailKind = ref('');

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase().replace(/(\d)\/(?=\d)/g, '$1-');
  if (!q) return diaries.value;
  return diaries.value.filter((d) => {
    const date = d.date?.replace(/^(\d{4})-0?(\d+)-0?(\d+)$/, '$1年$2月$3日');
    return `${d.date} ${date} ${cleanTitle(d)} ${d.kind || ''} ${kindName(d.kind)}`.toLowerCase().includes(q);
  });
});

const wordCount = computed(() => Array.from(detailText.value.replace(/\s+/g, '')).length);
const index = computed(() => filtered.value.findIndex(e => e.entry_id === selected.value?.entry_id));
const previous = computed(() => filtered.value[index.value - 1]);
const following = computed(() => filtered.value[index.value + 1]);
const groups = computed(() => {
  const months = new Map<string, DiarySummary[]>();
  for (const entry of filtered.value) {
    const key = entry.date?.match(/^\d{4}-\d{2}/)?.[0] ?? '';
    if (!months.has(key)) months.set(key, []);
    months.get(key)!.push(entry);
  }
  return Array.from(months, ([month, entries]) => ({ month, entries }));
});

function kindName(kind?: string) {
  if (!kind || kind === 'current') return '日记';
  if (kind === 'retained') return '旧藏';
  return mapLabel(DIARY_KIND_LABELS, kind, kind);
}

function dateLabel(raw: string) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(raw)) return raw;
  const d = new Date(raw + 'T12:00:00');
  return Number.isFinite(d.valueOf())
    ? d.toLocaleDateString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric', weekday: 'short' })
    : raw;
}

let keepPlaceRaf = 0;
let restoringScroll = false;
let restoreClearRaf = 0;

function keepPlace() {
  if (keepPlaceRaf) {
    cancelAnimationFrame(keepPlaceRaf);
    keepPlaceRaf = 0;
  }
  const entry = selected.value;
  const el = paper.value;
  // Print layout expands the entire article and temporarily removes its scroll range.
  // Never overwrite saved reading position when the reader is detached or collapsed.
  if (
    !entry ||
    !el ||
    disposed ||
    revalidatingTarget.value ||
    !el.isConnected ||
    el.clientHeight <= 0 ||
    window.matchMedia('print').matches
  ) {
    return;
  }
  const range = el.scrollHeight - el.clientHeight;
  scrollable.value = range > 1;
  fraction.value = range > 1 ? Math.min(1, Math.max(0, el.scrollTop / range)) : 0;
  place.value = { id: entry.entry_id, revision: entry.revision, fraction: fraction.value, size: size.value };
}

function scheduleKeepPlace() {
  if (restoringScroll) {
    restoringScroll = false;
    return;
  }
  if (keepPlaceRaf || disposed) return;
  keepPlaceRaf = requestAnimationFrame(() => {
    keepPlaceRaf = 0;
    keepPlace();
  });
}

function flushKeepPlace() {
  if (keepPlaceRaf) {
    keepPlace();
  }
}

function alignIndex() {
  const list = catalog.value;
  const active = list?.querySelector<HTMLElement>('.dy-item.is-active');
  if (!list || !active) return;
  const box = list.getBoundingClientRect();
  const row = active.getBoundingClientRect();
  const stickyHeight = active.parentElement?.querySelector('h2')?.offsetHeight ?? 0;
  const visibleTop = box.top + stickyHeight;
  if (row.top < visibleTop) list.scrollTop += row.top - visibleTop;
  else if (row.bottom > box.bottom) list.scrollTop += row.bottom - box.bottom;
}

function restorePosition(ratio: number) {
  const el = paper.value;
  if (!el || disposed) return;
  const nextTop = (el.scrollHeight - el.clientHeight) * ratio;
  if (Math.abs(el.scrollTop - nextTop) > 0.5) {
    restoringScroll = true;
    if (restoreClearRaf) cancelAnimationFrame(restoreClearRaf);
    restoreClearRaf = requestAnimationFrame(() => {
      restoreClearRaf = 0;
      restoringScroll = false;
    });
  }
  el.scrollTop = nextTop;
  keepPlace();
  alignIndex();
}

async function adjustReading(mode: 'size' | 'focus') {
  flushKeepPlace();
  const ratio = fraction.value;
  if (mode === 'size') size.value = (size.value + 1) % 3;
  else quiet.value = !quiet.value;
  await nextTick();
  restorePosition(ratio);
}

function onKey(event: KeyboardEvent) {
  if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.altKey || event.metaKey ||
      event.shiftKey || document.querySelector('[role="dialog"], [role="listbox"]')) return;
  const target = event.target as HTMLElement;
  if (target === searchInput.value) {
    if (event.key === 'Escape') {
      event.preventDefault();
      query.value = '';
    } else if (event.key === 'Enter' && filtered.value.length && !event.repeat) {
      event.preventDefault();
      openEntry(filtered.value[0]);
      paper.value?.focus({ preventScroll: true });
    }
    return;
  }
  if (target?.matches('input, textarea, select, [contenteditable]')) return;
  if (event.key === 'Escape' && quiet.value) {
    event.preventDefault();
    void adjustReading('focus');
    return;
  }
  if (!selected.value || loadingDetail.value || event.repeat ||
      (target !== document.body && !target?.closest('.dy-layout'))) return;
  const to = event.key === 'ArrowLeft' ? previous.value : event.key === 'ArrowRight' ? following.value : null;
  if (to) {
    event.preventDefault();
    openEntry(to);
  }
}

watch(query, () => {
  if (!catalog.value) return;
  catalog.value.scrollTo(0, 0);
  if (!query.value) alignIndex();
}, { flush: 'post' });

function quoteYaml(value: string): string {
  return `"${String(value ?? '')
    .replace(/\\/g, '\\\\')
    .replace(/"/g, '\\"')
    .replace(/\r\n|\r|\n|\u2028|\u2029/g, ' ')}"`;
}

function safeFileSegment(value: string): string {
  const cleaned = String(value ?? '')
    .replace(/[\\/:*?"<>|\u0000-\u001f]+/g, '-')
    .replace(/\s+/g, '_')
    .replace(/^[-._]+|[-._]+$/g, '')
    .slice(0, 48);
  return cleaned || 'diary';
}

function exportCurrentMarkdown() {
  if (!selected.value || !detailText.value || loadingDetail.value || revalidatingTarget.value) return;
  const entry = selected.value;
  const title = cleanTitle(entry);
  const kindLabel = detailKind.value || entry.kind || '';
  const content = [
    '---',
    `title: ${quoteYaml(title)}`,
    `date: ${quoteYaml(entry.date)}`,
    ...(kindLabel ? [`kind: ${quoteYaml(mapLabel(DIARY_KIND_LABELS, kindLabel, kindLabel))}`] : []),
    `revision: ${entry.revision}`,
    '---',
    '',
    `# ${title}`,
    '',
    detailText.value.trimEnd(),
    '',
  ].join('\n');
  const filename = `iris-diary-${safeFileSegment(entry.date)}-${safeFileSegment(title)}.md`;
  try {
    const blob = new Blob([content], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    link.rel = 'noopener';
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10_000);
    emit('toast', 'ok', `已导出 ${filename}`);
  } catch {
    emit('toast', 'err', '导出 Markdown 失败');
  }
}

function printCurrentDiary() {
  if (!selected.value || !detailText.value || loadingDetail.value || revalidatingTarget.value) return;
  try {
    window.print();
  } catch {
    emit('toast', 'warn', '当前环境不支持直接打印，可改用导出 MD');
  }
}

function cleanTitle(entry: DiarySummary) {
  const t = (entry.title || '').replace(/^#+\s*/, '').trim();
  return t && t !== entry.date ? t : '日常随笔';
}

let detailRequest = 0;
const pending = ref<DiarySummary | null>(null);
const revalidatingTarget = ref<DiarySummary | null>(null);
const skeletonMinHeight = ref(0);
let disposed = false;
let queued: number | undefined;
const inflight = new Map<string, Promise<any>>();
const LAYOUT_HINT_LIMIT = 24;
const LAYOUT_HINT_TTL_MS = 60_000;
// Never store private diary body text in client cache; keep only non-sensitive paper height hints
// so revalidation preserves paper geometry without exposing unverified content.
const layoutHintCache = new Map<string, { minHeight: number; recordedAt: number }>();
let authEpoch = 0;
let listVersion = 0;
let lastValidatedAt = 0;

function layoutHintKey(entry: Pick<DiarySummary, 'entry_id' | 'revision'>) {
  return JSON.stringify([authEpoch, entry.entry_id, entry.revision]);
}

function getLayoutHint(entry: DiarySummary) {
  const key = layoutHintKey(entry);
  const hit = layoutHintCache.get(key);
  if (!hit) return undefined;
  if (Date.now() - hit.recordedAt > LAYOUT_HINT_TTL_MS) {
    layoutHintCache.delete(key);
    return undefined;
  }
  layoutHintCache.delete(key);
  layoutHintCache.set(key, hit);
  return hit;
}

function setLayoutHint(entry: DiarySummary, minHeight: number) {
  const key = layoutHintKey(entry);
  if (layoutHintCache.has(key)) layoutHintCache.delete(key);
  layoutHintCache.set(key, {
    minHeight: Math.max(120, Math.round(minHeight || 0)),
    recordedAt: Date.now(),
  });
  while (layoutHintCache.size > LAYOUT_HINT_LIMIT) {
    const oldest = layoutHintCache.keys().next().value;
    if (oldest === undefined) break;
    layoutHintCache.delete(oldest);
  }
}

function clearLayoutHintCache(entry?: DiarySummary) {
  if (!entry) {
    authEpoch += 1;
    layoutHintCache.clear();
    return;
  }
  for (const key of Array.from(layoutHintCache.keys())) {
    try {
      const parsed = JSON.parse(key);
      if (Array.isArray(parsed) && parsed[1] === entry.entry_id) {
        layoutHintCache.delete(key);
      }
    } catch {
      layoutHintCache.delete(key);
    }
  }
}

function invalidateDiary(entry?: DiarySummary) {
  // A list issued before a denial must not reintroduce a withdrawn title.
  listVersion++;
  loadingList.value = false;
  inflight.clear();
  clearLayoutHintCache(entry);
  const matches = (item: DiarySummary | null) => !entry ||
    (item?.entry_id === entry.entry_id && item.revision === entry.revision);
  diaries.value = diaries.value.filter(item => !matches(item));
  if (!entry || place.value?.id === entry.entry_id) place.value = undefined;
  if (!entry) query.value = '';
  if (matches(selected.value) || matches(revalidatingTarget.value)) {
    quiet.value = false;
    selected.value = null;
    detailText.value = '';
    detailKind.value = '';
    revalidatingTarget.value = null;
    skeletonMinHeight.value = 0;
    lastValidatedAt = 0;
  }
  if (matches(pending.value)) {
    detailRequest++;
    cancelAnimationFrame(queued ?? 0);
    pending.value = null;
    loadingDetail.value = false;
  }
  if (!diaries.value.length) listError.value = true;
}

function handleScopeInvalidation(event?: Event) {
  detailRequest++;
  listVersion++;
  cancelAnimationFrame(queued ?? 0);
  inflight.clear();
  clearLayoutHintCache();
  quiet.value = false;
  selected.value = null;
  detailText.value = '';
  detailKind.value = '';
  pending.value = null;
  revalidatingTarget.value = null;
  skeletonMinHeight.value = 0;
  loadingDetail.value = false;
  lastValidatedAt = 0;
  if (event?.type === 'iris:auth-changed' || event?.type === 'iris:session-reset') {
    place.value = undefined;
    diaries.value = [];
    query.value = '';
    hasLoaded.value = false;
    loadingList.value = false;
  }
}

function handleDenial(error: unknown, entry?: DiarySummary) {
  const response = error as { status?: number; data?: { state?: string; revoked?: boolean } };
  if (response?.status === 401 || response?.status === 403) {
    invalidateDiary();
  } else if (response?.status === 404 || response?.status === 409 ||
             response?.data?.state === 'unavailable' || response?.data?.revoked) {
    invalidateDiary(entry);
  } else if (entry) {
    clearLayoutHintCache(entry);
  }
}

function requestDetail(entry: DiarySummary) {
  const key = layoutHintKey(entry);
  const running = inflight.get(key);
  if (running) return running;
  const job: Promise<any> = props.bridge!.apiGet<any>('page/memory/diaries/detail', {
    entry_id: entry.entry_id,
    expected_revision: String(entry.revision),
  }).finally(() => { if (inflight.get(key) === job) inflight.delete(key); });
  inflight.set(key, job);
  return job;
}

// Block actions on the outgoing text immediately without dimming the entire toolbar.
function readerAction(unavailable: boolean) {
  const blocked = unavailable || loadingDetail.value || Boolean(revalidatingTarget.value);
  return {
    disabled: blocked,
    class: { 'is-switching': !unavailable && (loadingDetail.value || Boolean(revalidatingTarget.value)) },
  };
}

function openEntry(entry: DiarySummary) {
  if (!props.bridge || disposed) return;
  if (pending.value?.entry_id === entry.entry_id && pending.value.revision === entry.revision) return;
  cancelAnimationFrame(queued ?? 0);
  const request = ++detailRequest;
  pending.value = entry;
  loadingDetail.value = true;
  const hint = getLayoutHint(entry);
  const isSameSelected =
    selected.value?.entry_id === entry.entry_id &&
    selected.value?.revision === entry.revision;
  const currentBodyHeight = paper.value?.querySelector<HTMLElement>('.dy-body')?.offsetHeight ?? 0;
  // Hide .dy-body behind skeleton for BOTH same-entry revalidation AND first visits (!hint)
  // so neither stale same-entry text nor previous-entry text flashes while detail is in flight.
  revalidatingTarget.value = entry;
  skeletonMinHeight.value = hint?.minHeight || (isSameSelected ? currentBodyHeight : 0) || 180;
  queued = requestAnimationFrame(() => {
    if (request === detailRequest) void showEntry(entry, request);
  });
}

// Move only the highlight and the newly committed text. Never retain a leaving article.
function animateTurn(from: DOMRect | undefined, direction: number) {
  const marker = catalog.value?.querySelector<HTMLElement>('.dy-marker');
  const easing = 'cubic-bezier(.22, .8, .22, 1)';
  if (from?.height && marker && catalog.value) {
    const to = marker.getBoundingClientRect();
    if (to.height) {
      const list = catalog.value.getBoundingClientRect();
      const travel = Math.max(list.top - from.height, Math.min(list.bottom, from.top)) - to.top;
      marker.animate([
        { transform: `translateY(${travel}px) scaleY(${from.height / to.height})` },
        { transform: 'none' },
      ], { duration: 260, easing });
    }
  }

  const layers = [
    ['.dy-article', 'translateX(' + direction * 18 + 'px)', 290],
    ['.dy-heading-text', 'translateY(4px)', 230],
    ['.dy-landscape', 'scale(.94)', 380],
  ] as const;
  for (const [selector, transform, duration] of layers) {
    const layer = paper.value?.querySelector(selector);
    if (!layer) continue;
    layer.getAnimations().forEach(animation => animation.cancel());
    layer.animate([{ transform }, { transform: 'none' }], { duration, easing });
  }
}

async function showEntry(entry: DiarySummary, request: number) {
  const epoch = authEpoch;
  try {
    // Always verify authorization and revision with the backend before rendering any body text.
    const res = await requestDetail(entry);
    if (disposed || request !== detailRequest || epoch !== authEpoch) return;
    const current = diaries.value.find(d => d.entry_id === entry.entry_id);
    if (!current || current.revision !== entry.revision) return;
    if (res?.state === 'available' && typeof res.text === 'string' &&
        (res.entry_id === undefined || res.entry_id === entry.entry_id) &&
        (res.revision === undefined || res.revision === entry.revision)) {
      const saved = place.value;
      const resume = saved?.id === current.entry_id && saved.revision === current.revision;
      const prior = selected.value;
      const turn = prior && current.entry_id !== prior.entry_id && paper.value?.animate &&
        !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      const from = turn ? catalog.value?.querySelector('.dy-marker')?.getBoundingClientRect() : undefined;
      revalidatingTarget.value = null;
      skeletonMinHeight.value = 0;
      selected.value = current;
      detailText.value = res.text;
      detailKind.value = res.kind || entry.kind || '';
      lastValidatedAt = Date.now();
      await nextTick();
      if (disposed || request !== detailRequest || epoch !== authEpoch) return;
      const bodyHeight = paper.value?.querySelector<HTMLElement>('.dy-body')?.offsetHeight ?? 0;
      setLayoutHint(current, bodyHeight);
      restorePosition(resume ? saved.fraction : 0);
      if (turn) animateTurn(from, diaries.value.indexOf(current) < diaries.value.indexOf(prior) ? -1 : 1);
    } else {
      revalidatingTarget.value = null;
      skeletonMinHeight.value = 0;
      invalidateDiary(entry);
      emit('toast', 'warn', '日记版本已变化，请刷新列表重试');
    }
  } catch (error) {
    if (disposed || epoch !== authEpoch) return;
    const isCurrent = request === detailRequest;
    handleDenial(error, entry);
    if (isCurrent) {
      revalidatingTarget.value = null;
      skeletonMinHeight.value = 0;
      quiet.value = false;
      selected.value = null;
      detailText.value = '';
      detailKind.value = '';
      emit('toast', 'warn', '暂时无法读取该篇日记');
    }
  } finally {
    if (request === detailRequest) {
      loadingDetail.value = false;
      pending.value = null;
    }
  }
}

async function loadList(autoOpen = false) {
  if (!props.bridge || !props.bridgeReady || disposed) return;
  const version = ++listVersion;
  autoOpen ||= !selected.value && (loadingList.value || !diaries.value.length);
  loadingList.value = true;
  listError.value = false;
  try {
    const res = await props.bridge.apiGet<any>('page/memory/diaries');
    if (disposed || version !== listVersion) return;
    if (res?.state === 'available' && Array.isArray(res.diaries)) {
      inflight.clear();
      const validKeys = new Set(res.diaries.map((d: DiarySummary) => layoutHintKey(d)));
      for (const key of Array.from(layoutHintCache.keys())) {
        if (!validKeys.has(key)) layoutHintCache.delete(key);
      }
      diaries.value = res.diaries;
      const last = place.value;
      if (last && !diaries.value.some(d => d.entry_id === last.id && d.revision === last.revision)) {
        place.value = undefined;
      }
      const target = pending.value ?? selected.value;
      const newest = (item: DiarySummary | null) => diaries.value.find(d => d.entry_id === item?.entry_id);
      const current = newest(selected.value);
      if (current && current.revision === selected.value?.revision) selected.value = current;
      else {
        selected.value = null;
        detailText.value = '';
        detailKind.value = '';
      }
      if (target) {
        const next = newest(target);
        if (!next || next.revision !== target.revision) {
          detailRequest++;
          pending.value = null;
          revalidatingTarget.value = null;
          skeletonMinHeight.value = 0;
          loadingDetail.value = false;
          if (next) openEntry(next);
          else if (!selected.value) quiet.value = false;
        }
      } else if (autoOpen && diaries.value.length) {
        const requested = props.focusEntry && diaries.value.find(d => d.entry_id === props.focusEntry);
        if (props.focusEntry && !requested) emit('toast', 'warn', '原手札已不在可读列表中');
        else {
          const resume = diaries.value.find(d => d.entry_id === place.value?.id);
          openEntry(requested || resume || diaries.value[0]);
        }
      }
      hasLoaded.value = true;
    } else invalidateDiary();
  } catch (error) {
    if (disposed || version !== listVersion) return;
    handleDenial(error);
    listError.value = true;
    emit('toast', 'warn', '无法读取日记列表');
  } finally {
    if (version === listVersion) loadingList.value = false;
  }
}

async function authorTitle() {
  if (!props.bridge || !selected.value || naming.value || disposed) return;
  naming.value = true;
  const target = selected.value;
  try {
    const res = await props.bridge.apiPost<any>('page/memory/diaries/title', {
      entry_id: target.entry_id,
      expected_revision: Number(target.revision),
    });
    if (disposed) return;
    if (res?.state === 'completed' && res.title) {
      if (!diaries.value.some(d => d.entry_id === target.entry_id && d.revision === target.revision)) return;
      const updated = { ...target, title: res.title, revision: res.revision };
      diaries.value = diaries.value.map((d) => (d.entry_id === target.entry_id ? updated : d));
      if (selected.value?.entry_id === target.entry_id) {
        selected.value = updated;
        await nextTick();
        keepPlace();
      }
      emit('toast', 'ok', `已起标题：《${res.title}》`);
    } else {
      if (res?.state === 'unavailable') invalidateDiary(target);
      emit('toast', 'warn', '暂时没能起出新标题');
    }
  } catch (error) {
    if (disposed) return;
    handleDenial(error, target);
    emit('toast', 'err', '生成标题失败');
  } finally {
    naming.value = false;
  }
}

watch(() => props.refreshNonce, () => { void loadList(false); });
watch(() => props.bridgeReady, (ready) => { if (ready) void loadList(true); });

let observer: ResizeObserver | undefined;
const SCOPE_EVENTS = ['iris:auth-changed', 'iris:session-reset', 'iris:source-revoked'];

function maybeRevalidateAfterResume(force = false) {
  if (disposed || document.hidden || !props.bridge || !props.bridgeReady) return;
  if (!selected.value || loadingDetail.value) return;
  if (force || (lastValidatedAt > 0 && Date.now() - lastValidatedAt > LAYOUT_HINT_TTL_MS)) {
    openEntry(selected.value);
  }
}

function onDiaryVisibilityChange() {
  if (!document.hidden) maybeRevalidateAfterResume(false);
}

function onDiaryPageShow(event: PageTransitionEvent) {
  maybeRevalidateAfterResume(Boolean(event.persisted));
}

onBeforeUnmount(() => {
  flushKeepPlace();
  disposed = true;
  detailRequest++;
  cancelAnimationFrame(queued ?? 0);
  if (keepPlaceRaf) {
    cancelAnimationFrame(keepPlaceRaf);
    keepPlaceRaf = 0;
  }
  if (restoreClearRaf) {
    cancelAnimationFrame(restoreClearRaf);
    restoreClearRaf = 0;
  }
  restoringScroll = false;
  inflight.clear();
  clearLayoutHintCache();
  window.removeEventListener('keydown', onKey, true);
  document.removeEventListener('visibilitychange', onDiaryVisibilityChange);
  window.removeEventListener('pageshow', onDiaryPageShow);
  for (const name of SCOPE_EVENTS) document.removeEventListener(name, handleScopeInvalidation);
  observer?.disconnect();
});
onMounted(() => {
  window.addEventListener('keydown', onKey, true);
  document.addEventListener('visibilitychange', onDiaryVisibilityChange);
  window.addEventListener('pageshow', onDiaryPageShow);
  for (const name of SCOPE_EVENTS) document.addEventListener(name, handleScopeInvalidation);
  if (paper.value && typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(() => {
      if (!loadingDetail.value && selected.value) restorePosition(fraction.value);
    });
    observer.observe(paper.value);
  }
  if (props.bridgeReady) void loadList(true);
});
</script>

<template>
  <div class="dy-layout" :class="{ 'is-quiet': quiet && selected }">
    <aside class="dy-list-card" aria-label="日记目录">
      <header class="dy-index-head">
        <BookOpen :size="16" /><strong>日记目录</strong>
        <span class="dy-count tabular" role="status" :title="'共 ' + diaries.length + ' 篇'">{{ filtered.length }} 篇</span>
        <button v-if="diaries.length && (query || selected?.entry_id !== diaries[0]?.entry_id)" class="dy-latest" type="button"
          @click="query = ''; openEntry(diaries[0])">最新</button>
        <button type="button" class="od-btn od-btn--icon" title="刷新目录" aria-label="刷新" :disabled="loadingList" @click="loadList(false)">
          <RefreshCw :size="14" :class="{ 'is-spinning': loadingList }" />
        </button>
      </header>
      <div v-if="showListProgress" class="iris-load-bar" role="progressbar" aria-label="正在加载日记目录" />
      <div v-if="diaries.length" class="dy-search-wrap">
        <Search :size="15" />
        <input ref="searchInput" v-model="query" type="text" aria-label="搜索日期、标题或类型" placeholder="搜索日期、标题或类型" title="按 Enter 打开第一条结果，Esc 清空搜索" />
        <button v-if="query" class="dy-clear" type="button" aria-label="清空搜索" @click="query = ''; searchInput?.focus()"><X :size="15" /></button>
      </div>
      <div v-if="listError" class="dy-empty" role="alert">
        目录未能更新
        <button class="od-btn od-btn--sm" type="button" @click="loadList(true)">重试</button>
      </div>
      <div ref="catalog" class="dy-list">
        <section v-for="group in groups" :key="group.month">
          <h2 class="dy-month">{{ group.month ? group.month.replace('-', ' 年 ') + ' 月' : '其他日期' }}</h2>
          <button v-for="entry in group.entries" :key="entry.entry_id" type="button"
            class="dy-item" :title="entry.date + '  ' + cleanTitle(entry)"
            :class="{
              'is-active': selected?.entry_id === entry.entry_id,
              'is-loading': showReaderProgress && pending?.entry_id === entry.entry_id,
            }"
            :aria-busy="pending?.entry_id === entry.entry_id"
            :aria-current="selected?.entry_id === entry.entry_id ? 'true' : undefined"
            @click="openEntry(entry)">
            <span v-if="selected?.entry_id === entry.entry_id" class="dy-marker" aria-hidden="true" />
            <time class="dy-day tabular" :datetime="entry.date" :aria-label="entry.date">{{ entry.date?.slice(8, 10) || '·' }}</time>
            <span class="dy-item-text">
              <strong>{{ cleanTitle(entry) }}</strong>
              <small v-if="entry.kind && entry.kind !== 'current'">{{ kindName(entry.kind) }}</small>
            </span>
          </button>
        </section>
        <div v-if="diaries.length && !filtered.length" class="dy-empty">
          没有匹配的日记
          <button v-if="query" type="button" class="od-btn od-btn--sm" @click="query = ''">显示全部</button>
        </div>
      </div>
    </aside>

    <section
      class="dy-reader"
      :class="{ 'dy-reader--revalidating': loadingDetail || Boolean(revalidatingTarget) }"
      aria-label="日记阅读"
      :aria-busy="loadingDetail"
    >
      <header v-if="selected" class="dy-toolbar">
        <time class="od-panel-sub" :datetime="selected.date">{{ dateLabel(selected.date) }}</time>
        <div class="od-panel-actions" role="group" aria-label="阅读工具">
          <button type="button" :title="quiet ? '显示目录 (Esc)' : '专注阅读，隐藏目录'" :aria-pressed="quiet"
            :aria-label="quiet ? '显示目录' : '专注阅读'" @click="adjustReading('focus')">
            <Minimize2 v-if="quiet" :size="16" /><Maximize2 v-else :size="16" />
          </button>
          <button type="button" class="dy-size" :title="'切换字号，当前' + ['标准', '大', '特大'][size]"
            :aria-label="'切换字号，当前' + ['标准', '大', '特大'][size]" @click="adjustReading('size')">
            <span :style="{ fontSize: (15 + size * 2) + 'px' }">Aa</span>
          </button>
          <i aria-hidden="true" />
          <button type="button" class="dy-explore" v-bind="readerAction(!detailText)" title="去星图" aria-label="去星图"
            @click="emit('explore', { tab: 'diaries', id: selected.entry_id, day: selected.date, title: selected.title || '' })">
            <Orbit :size="16" /><span>去星图</span>
          </button>
          <button type="button" aria-label="导出 Markdown" title="导出 Markdown" v-bind="readerAction(!detailText)" @click="exportCurrentMarkdown">
            <Download :size="16" />
          </button>
          <button type="button" aria-label="打印手札" title="打印手札" v-bind="readerAction(!detailText)" @click="printCurrentDiary">
            <Printer :size="16" />
          </button>
          <button type="button" class="dy-name" v-bind="readerAction(naming)" title="让猫猫起标题" aria-label="让猫猫起标题" @click="authorTitle">
            <Sparkles :size="15" /><span>{{ naming ? '构思中…' : '让猫猫起标题' }}</span>
          </button>
        </div>
      </header>
      <div v-if="showReaderProgress" class="iris-load-bar" role="progressbar" aria-label="正在读取日记内容" />
      <div ref="paper" class="dy-reader-stage" :class="{ 'is-empty': !selected }" :tabindex="selected ? 0 : -1" aria-label="日记正文" @scroll.passive="scheduleKeepPlace">
        <article v-if="selected" class="dy-article" :data-size="size">
          <header class="dy-heading">
            <div class="dy-heading-text">
              <div class="dy-folio">
                <template v-if="revalidatingTarget">
                  <span>正在核验</span>
                </template>
                <template v-else>
                  <span>{{ kindName(detailKind) }}</span>
                  <span>{{ wordCount }} 字</span>
                </template>
              </div>
              <h2 aria-live="polite">{{ cleanTitle(selected) }}</h2>
            </div>
            <DiaryLandscape v-if="!revalidatingTarget && cleanTitle(selected).length <= 18 && !quiet" />
          </header>
          <div
            v-if="revalidatingTarget"
            class="dy-revalidate-skeleton"
            role="status"
            aria-label="正在核验日记内容"
            :style="skeletonMinHeight ? { minHeight: skeletonMinHeight + 'px' } : undefined"
          >
            <span class="dy-skeleton-line" style="width: 92%" aria-hidden="true" />
            <span class="dy-skeleton-line" style="width: 84%" aria-hidden="true" />
            <span class="dy-skeleton-line" style="width: 68%" aria-hidden="true" />
          </div>
          <template v-else>
            <p class="dy-body">{{ detailText }}</p>
            <div class="dy-end" aria-hidden="true"><PawPrint :size="15" /></div>
          </template>
        </article>
        <div v-else-if="(loadingList || loadingDetail || !hasLoaded) && !listError" class="dy-empty" role="status">正在翻阅…</div>
        <EmptyState v-else :title="diaries.length ? '选择一篇日记阅读' : listError ? '暂时无法读取日记' : '还没有日记'"
          :description="diaries.length ? '从目录中打开一篇手札。' : listError ? '请刷新目录后重试。' : '有新日记时，会按日期收录在这里。'">
          <template #icon><BookOpen :size="28" /></template>
        </EmptyState>
      </div>
      <footer v-if="selected" class="dy-pager">
        <div v-if="scrollable" class="dy-track" aria-hidden="true"><i :style="{ transform: 'scaleX(' + fraction + ')' }" /></div>
        <button type="button" aria-label="上一篇" v-bind="readerAction(!previous)"
          :title="previous ? '上一篇 (←)  ' + cleanTitle(previous) : '已到第一篇'" @click="previous && openEntry(previous)">
          <ChevronLeft :size="16" /><span>上一篇</span>
          <small v-if="previous" class="truncate">{{ cleanTitle(previous) }}</small>
        </button>
        <span class="dy-position tabular" role="status">
          <template v-if="index < 0">{{ filtered.length }} 篇匹配</template>
          <template v-else><span v-if="query.trim()">结果 </span>{{ index + 1 }} / {{ filtered.length }}</template>
        </span>
        <button type="button" :aria-label="index < 0 ? '首个结果' : '下一篇'" v-bind="readerAction(!following)"
          :title="following ? (index < 0 ? '首个结果' : '下一篇') + ' (→)  ' + cleanTitle(following) : '没有下一篇'" @click="following && openEntry(following)">
          <small v-if="following" class="truncate">{{ cleanTitle(following) }}</small>
          <span>{{ index < 0 ? '首个结果' : '下一篇' }}</span><ChevronRight :size="16" />
        </button>
      </footer>
    </section>
  </div>
</template>
<style scoped>
.dy-layout {
  --paper: #171c26;
  --leaf: #131822;
  --ink: var(--text-primary);
  --subtle: var(--text-secondary);
  --rule: var(--border-subtle);
  --current: #292933;
  --thread: #dfad6e;
  --stamp: #edac83;
  display: grid;
  /* Leave room for a date and a typical Chinese title inside the Launcher frame. */
  grid-template-columns: clamp(208px, 30%, clamp(264px, 24%, 320px)) minmax(0, 1fr);
  height: 100%;
  width: 100%;
  max-width: 1440px;
  margin-inline: auto;
  background: var(--paper);
  border: 1px solid var(--border-strong);
  border-radius: 12px;
  box-shadow: var(--shadow-card);
  overflow: hidden;
}
:is([data-theme="light"]) .dy-layout {
  --paper: #fffdf7;
  --leaf: #f8f5ed;
  --ink: #292925;
  --subtle: #66665e;
  --rule: #674e3226;
  --current: #eee6d6;
  --thread: #995337;
  --stamp: #ae5038;
}
.dy-layout button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 0;
  border: 0;
  background: transparent;
  color: inherit;
  border-radius: 6px;
  padding: 0;
  transition: background-color .14s ease, color .14s ease;
}
.dy-reader button.is-switching:disabled { opacity: 1; cursor: progress; }
.dy-layout button:hover:not(:disabled):not(.is-active) { background: var(--bg-hover); color: var(--ink); }
.dy-layout button:focus-visible, .dy-reader-stage:focus-visible {
  outline: 2px solid var(--border-focus);
  outline-offset: -2px;
}
.dy-layout button svg { flex: none; }
.dy-list-card, .dy-reader {
  position: relative;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  color: var(--ink);
}
.dy-list-card {
  background: var(--leaf);
  border-right: 1px solid var(--rule);
  padding: 0 clamp(10px, 1.1vw, 18px);
}
.dy-index-head {
  flex: none;
  display: flex;
  align-items: center;
  gap: 7px;
  height: 46px;
  font-size: 14px;
  white-space: nowrap;
}
.dy-index-head > svg { color: var(--thread); }
.dy-index-head .od-btn { flex: none; width: 28px; color: var(--subtle); }
.dy-index-head .dy-latest { font-size: 12px; color: var(--thread); min-height: 28px; flex: none; }
.dy-count { color: var(--subtle); font-size: 12px; margin-right: auto; }
.dy-search-wrap {
  flex: none;
  display: flex;
  align-items: center;
  background: var(--paper);
  border: 1px solid var(--rule);
  border-radius: 7px;
  color: var(--subtle);
  gap: 7px;
  padding-inline: 10px 4px;
  margin-bottom: 4px;
  height: 35px;
}
.dy-search-wrap:focus-within { border-color: var(--border-focus); }
.dy-search-wrap input { color: var(--ink); font-size: 13px; min-width: 0; flex: 1; outline: 0; background: none; border: none; }
.dy-search-wrap input::placeholder { color: var(--subtle); }
.dy-clear { height: 26px; width: 26px; }
.dy-reader-stage, .dy-list {
  overflow-y: auto;
  overflow-x: hidden;
  overscroll-behavior: contain;
  min-height: 0;
  flex: 1;
  overflow-anchor: none;
}
.dy-list::-webkit-scrollbar, .dy-reader-stage::-webkit-scrollbar { width: 6px; }
.dy-reader-stage { scrollbar-gutter: stable; }
.dy-reader-stage.is-empty { display: grid; place-content: center; }
.dy-list { isolation: isolate; scroll-padding-top: 36px; padding: 0 4px 22px 0; margin-right: -5px; }
.dy-month {
  display: flex;
  align-items: center;
  gap: 12px;
  color: var(--subtle);
  font-size: 12px;
  font-weight: 500;
  letter-spacing: .06em;
  position: sticky;
  top: 0;
  z-index: 1;
  background: var(--leaf);
  margin: 8px 0 0;
  padding: 9px 7px 6px;
}
.dy-month::after { content: ''; height: 1px; background: var(--rule); flex: 1; }
.dy-list .dy-item {
  position: relative;
  display: flex;
  justify-content: flex-start;
  gap: 8px;
  width: 100%;
  min-height: 42px;
  padding: 8px;
  margin-block: 2px;
  text-align: left;
}
.dy-marker {
  position: absolute;
  inset: 0;
  z-index: -1;
  pointer-events: none;
  transform-origin: top;
  border-radius: inherit;
  background: var(--current);
  box-shadow: inset 3px 0 var(--thread);
}
.dy-day {
  flex: 0 0 20px;
  text-align: center;
  font-size: 15px;
  font-weight: 600;
  line-height: 21px;
  color: var(--subtle);
}
@media (prefers-reduced-motion: no-preference) {
  .dy-day { transition: color 180ms ease; }
}
.is-active .dy-day { color: var(--thread); }
.dy-item-text { display: grid; gap: 2px; min-width: 0; }
.dy-item strong {
  font-size: clamp(13.5px, 1.2vw, 14px);
  text-wrap: balance;
  font-weight: 450;
  line-height: 1.5;
  display: -webkit-box;
  overflow: hidden;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow-wrap: anywhere;
}
.dy-item.is-active strong { font-weight: 650; }
.dy-item small { font-size: 12px; color: var(--subtle); }
.dy-item.is-loading:not(.is-active) { box-shadow: inset 3px 0 var(--accent-indigo); }
.dy-empty { display: grid; justify-items: center; gap: 10px; padding: 18px; color: var(--subtle); }
.dy-empty button { padding-inline: 8px; color: var(--thread); }
.dy-reader {
  container-type: inline-size;
  background: linear-gradient(90deg, #38260d0a, transparent 18px), var(--paper);
}
.dy-toolbar, .dy-pager {
  flex: none;
  min-height: 49px;
  padding: 6px clamp(12px, 2cqw, 28px);
  color: var(--subtle);
}
.dy-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 4px 8px;
  border-bottom: 1px solid var(--rule);
}
.od-panel-sub { font-size: 13px; white-space: nowrap; }
.od-panel-actions { display: flex; gap: 4px; align-items: center; flex-wrap: wrap; }
.od-panel-actions button { height: 32px; min-width: 32px; padding: 0 7px; gap: 6px; font-size: 13px; }
.od-panel-actions i { height: 15px; width: 1px; margin: 0 5px; background: var(--rule); }
.od-panel-actions .dy-size { font-family: Georgia, serif; width: 38px; }
.od-panel-actions .dy-explore { color: var(--accent-indigo); }
.od-panel-actions .dy-name { color: var(--thread); }
.dy-article {
  width: min(100% - clamp(44px, 14cqw - 16px, 156px), 37em);
  margin-inline: auto;
  padding-block: clamp(20px, 4.5cqw, 62px) 38px;
  font-family: var(--font-serif);
  font-size: clamp(17px, 2cqw, 19px);
  overflow-wrap: anywhere;
}
.dy-article[data-size="1"] { font-size: 21px; }
.dy-article[data-size="2"] { font-size: 24px; }
.dy-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding-bottom: 20px;
  border-bottom: 1px solid var(--rule);
  margin-bottom: 24px;
}
.dy-heading-text { flex: 1 0 max-content; min-width: 0; max-width: 100%; }
.dy-heading-text:not(:only-child) { padding-inline-end: 12px; }
.dy-heading-text:only-child h2 { font-size: clamp(23px, 3.3cqw, 30px); }
.dy-heading h2 {
  font-family: var(--font-serif);
  font-size: clamp(23px, 3.6cqw, 32px);
  line-height: 1.4;
  margin: 0;
  text-wrap: balance;
  letter-spacing: .035em;
  font-weight: 600;
}
.dy-folio {
  display: flex;
  align-items: center;
  gap: 10px;
  font: 13px / 1.5 var(--font-sans);
  color: var(--subtle);
  margin-bottom: 10px;
}
.dy-day, .dy-month, .dy-count, .dy-position, .dy-folio, .dy-toolbar time {
  font-family: "Segoe UI", var(--font-sans);
  font-variant-numeric: lining-nums tabular-nums;
}
.dy-folio span:first-child { color: var(--stamp); padding-inline-start: 9px; border-left: 3px solid currentColor; }
.dy-body {
  margin: 0;
  white-space: pre-wrap;
  text-wrap: pretty;
  line-height: 1.96;
  letter-spacing: .04em;
}
.dy-revalidate-skeleton {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding-top: 8px;
}
.dy-skeleton-line {
  display: block;
  height: 14px;
  border-radius: 6px;
  background: color-mix(in srgb, var(--subtle) 18%, transparent);
}
.dy-end { display: flex; align-items: center; justify-content: center; margin-top: 32px; gap: 12px; color: var(--thread); }
.dy-end::before, .dy-end::after { content: ''; height: 1px; width: 34px; background: var(--rule); }
.dy-pager {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center;
  border-top: 1px solid var(--rule);
  position: relative;
  gap: 14px;
}
.dy-pager button { justify-self: start; padding: 0 8px; height: 34px; gap: 7px; font-size: 13px; max-width: 100%; }
.dy-pager button:last-child { justify-self: end; }
.dy-pager button span { flex: none; color: var(--ink); }
.dy-pager button small { font-size: 12px; min-width: 0; color: var(--subtle); }
.dy-position { font-size: 13px; letter-spacing: .06em; }
.dy-track { position: absolute; top: -2px; height: 2px; inset-inline: 0; }
.dy-track i { display: block; height: 100%; transform-origin: 0 50%; background: var(--thread); }
.dy-layout.is-quiet { grid-template-columns: 1fr; }
.is-quiet .dy-list-card { display: none; }
.is-quiet .dy-end { display: none; }
.is-spinning { animation: dy-spin .9s linear infinite; }
@keyframes dy-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) {
  .dy-layout button { transition: none; }
  .is-spinning { animation: none; }
}
@container (max-width: 564px) {
  .dy-name span, .dy-explore span, .dy-pager small { display: none; }
  .od-panel-actions { gap: 2px; }
  .dy-landscape { display: none; }
  .dy-heading-text:not(:only-child) { padding-inline-end: 0; }
}
@container (max-width: 460px) {
  .dy-pager button span { display: none; }
  .dy-pager button { min-width: 36px; }
  .dy-pager { gap: 4px; }
  .dy-toolbar { min-height: 44px; }
}
@media (max-width: 910px) {
  .dy-index-head > svg { display: none; }
  .dy-index-head { gap: 5px; }
}
@media (max-height: 700px) {
  .dy-toolbar, .dy-pager { min-height: 40px; padding-block: 3px; }
  .dy-article { padding-block: 22px; }
  .dy-heading { margin-bottom: 16px; padding-bottom: 14px; }
}
@media (max-width: 600px) {
  .dy-layout:not(.is-quiet) { grid-template-columns: 1fr; grid-template-rows: min(30%, 190px) minmax(0, 1fr); }
  .dy-list-card { border-bottom: 1px solid var(--rule); }
  .dy-index-head { height: 36px; }
}
@media print {
  .dy-layout, .dy-reader, .dy-reader-stage {
    display: block !important;
    height: auto !important;
    max-height: none !important;
    overflow: visible !important;
    color: #111;
    background: #fff;
    box-shadow: none;
    border: 0;
    container-type: normal;
  }
  .dy-layout .dy-toolbar { display: block; color: #333; border: 0; padding: 0; min-height: 0; }
  .dy-layout .dy-list-card, .od-panel-actions, .dy-pager, .dy-landscape, .dy-end, .iris-load-bar { display: none; }
  .dy-layout .dy-article { width: 100%; max-width: none; padding: 12px 0; font-size: 12pt; }
  .dy-heading { break-after: avoid; }
  .dy-folio, .dy-folio span:first-child { color: #333; }
  .dy-reader--revalidating .dy-body,
  .dy-reader--revalidating .dy-end,
  .dy-revalidate-skeleton {
    display: none !important;
  }
}
</style>
