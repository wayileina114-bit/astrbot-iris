<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useDelayedLoading } from '../../../../dashboard/src/utils/livingMotion';
import { BookOpen, Download, Printer, RefreshCw, Search, Sparkles } from '@lucide/vue';
import type { PluginBridge } from '@shared/bridge';
import { DIARY_KIND_LABELS, mapLabel } from '@shared/labels';
import type { DiarySummary } from '@shared/types';
import PanelCard from '@shared/components/PanelCard.vue';
import SquircleIcon from '@shared/components/SquircleIcon.vue';
import EmptyState from '@shared/components/EmptyState.vue';

const props = defineProps<{
  bridge: PluginBridge | null;
  bridgeReady: boolean;
  refreshNonce: number;
}>();

const emit = defineEmits<{
  toast: [tone: 'ok' | 'warn' | 'err', text: string];
}>();

const diaries = ref<DiarySummary[]>([]);
const query = ref('');
const listError = ref(false);
const loadingList = ref(false);
const loadingDetail = ref(false);
const hasLoaded = ref(false);
const naming = ref(false);
const selected = ref<DiarySummary | null>(null);
const showListProgress = useDelayedLoading(() => (loadingList.value || (!hasLoaded.value && props.bridgeReady)) && !diaries.value.length && !listError.value);
const showReaderProgress = useDelayedLoading(() => (loadingList.value || loadingDetail.value || (!hasLoaded.value && props.bridgeReady)) && !selected.value && !listError.value);
const detailText = ref('');
const detailKind = ref('');

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase();
  if (!q) return diaries.value;
  return diaries.value.filter((d) =>
    `${d.date} ${d.title || ''} ${d.kind || ''}`.toLowerCase().includes(q),
  );
});

const wordCount = computed(() => detailText.value.replace(/\s+/g, '').length);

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
  if (!selected.value || !detailText.value) return;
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
  if (!selected.value || !detailText.value) return;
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
let disposed = false;
let queued: number | undefined;
const inflight = new Map<string, Promise<any>>();
let listVersion = 0;

function invalidateDiary(entry?: DiarySummary) {
  // A list issued before a denial must not reintroduce a withdrawn title.
  listVersion++;
  loadingList.value = false;
  inflight.clear();
  const matches = (item: DiarySummary | null) => !entry ||
    (item?.entry_id === entry.entry_id && item.revision === entry.revision);
  diaries.value = diaries.value.filter(item => !matches(item));
  if (matches(selected.value)) {
    selected.value = null;
    detailText.value = '';
    detailKind.value = '';
  }
  if (matches(pending.value)) {
    detailRequest++;
    cancelAnimationFrame(queued ?? 0);
    pending.value = null;
    loadingDetail.value = false;
  }
  if (!diaries.value.length) listError.value = true;
}

function handleDenial(error: unknown, entry?: DiarySummary) {
  const response = error as { status?: number; data?: { state?: string; revoked?: boolean } };
  if (response?.status === 401 || response?.status === 403) {
    invalidateDiary();
  } else if (response?.status === 404 || response?.status === 409 ||
             response?.data?.state === 'unavailable' || response?.data?.revoked) {
    invalidateDiary(entry);
  }
}

function requestDetail(entry: DiarySummary) {
  const key = JSON.stringify([entry.entry_id, entry.revision]);
  const running = inflight.get(key);
  if (running) return running;
  const job: Promise<any> = props.bridge!.apiGet<any>('page/memory/diaries/detail', {
    entry_id: entry.entry_id,
    expected_revision: String(entry.revision),
  }).finally(() => { if (inflight.get(key) === job) inflight.delete(key); });
  inflight.set(key, job);
  return job;
}
onBeforeUnmount(() => { disposed = true; detailRequest++; cancelAnimationFrame(queued ?? 0); inflight.clear(); });
async function openEntry(entry: DiarySummary) {
  if (!props.bridge || disposed) return;
  if (pending.value?.entry_id === entry.entry_id && pending.value.revision === entry.revision) return;
  cancelAnimationFrame(queued ?? 0);
  const request = ++detailRequest;
  pending.value = entry;
  loadingDetail.value = true;
  queued = requestAnimationFrame(() => {
    if (request === detailRequest) void showEntry(entry, request);
  });
}

async function showEntry(entry: DiarySummary, request: number) {
  try {
    const res = await requestDetail(entry);
    if (request !== detailRequest) return;
    const current = diaries.value.find(d => d.entry_id === entry.entry_id);
    if (!current || current.revision !== entry.revision) return;
    if (res?.state === 'available' && typeof res.text === 'string' &&
        (res.entry_id === undefined || res.entry_id === entry.entry_id) &&
        (res.revision === undefined || res.revision === entry.revision)) {
      selected.value = current;
      detailText.value = res.text;
      detailKind.value = res.kind || entry.kind || '';
    } else {
      invalidateDiary(entry);
      emit('toast', 'warn', '日记版本已变化，请刷新列表重试');
    }
  } catch (error) {
    if (disposed) return;
    const current = request === detailRequest;
    handleDenial(error, entry);
    if (current) emit('toast', 'warn', '暂时无法读取该篇日记');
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
  autoOpen ||= loadingList.value && !selected.value;
  loadingList.value = true;
  listError.value = false;
  try {
    const res = await props.bridge.apiGet<any>('page/memory/diaries');
    if (disposed || version !== listVersion) return;
    if (res?.state === 'available' && Array.isArray(res.diaries)) {
      inflight.clear();
      diaries.value = res.diaries;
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
          loadingDetail.value = false;
          if (next) await openEntry(next);
        }
      } else if (autoOpen && diaries.value.length) {
        await openEntry(diaries.value[0]);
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
      if (selected.value?.entry_id === target.entry_id) selected.value = updated;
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

onMounted(() => {
  if (props.bridgeReady) void loadList(true);
});
</script>

<template>
  <div class="dy-layout">
    <PanelCard title="日记目录" :subtitle="`${diaries.length} 篇`" flush class="dy-list-card">
      <template #icon><SquircleIcon tone="violet" size="xs"><BookOpen /></SquircleIcon></template>
      <template #actions>
        <button type="button" class="od-btn od-btn--sm od-btn--icon" aria-label="刷新" @click="loadList(false)">
          <RefreshCw :size="13" :class="{ 'is-spinning': loadingList }" />
        </button>
      </template>
      <div v-if="showListProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在加载日记目录" />
      <div class="dy-search-wrap">
        <Search :size="13" />
        <input v-model="query" type="text" placeholder="搜索日期或标题…" />
      </div>
      <div v-if="(loadingList || !hasLoaded) && !listError && !diaries.length" key="loading" class="dy-list" />
      <button v-else-if="listError && !diaries.length" key="err" type="button" class="od-btn" @click="loadList(true)">日记读取失败，重试</button>
      <div v-else key="list" class="dy-list">
        <button
          v-for="entry in filtered"
          :key="entry.entry_id"
          type="button"
          class="dy-item"
          :class="{ 'is-active': (pending ?? selected)?.entry_id === entry.entry_id }"
          :aria-busy="pending?.entry_id === entry.entry_id"
          :aria-current="(pending ?? selected)?.entry_id === entry.entry_id ? 'true' : undefined"
          @click="openEntry(entry)"
        >
          <span class="mono dy-item-date">{{ entry.date }}<span v-if="pending?.entry_id === entry.entry_id" class="dy-wait" role="status">翻阅中…</span></span>
          <strong class="truncate">{{ cleanTitle(entry) }}</strong>
          <span v-if="entry.kind" class="od-pill">{{ mapLabel(DIARY_KIND_LABELS, entry.kind, entry.kind) }}</span>
        </button>
        <p v-if="!filtered.length" class="dy-empty">没有找到日记</p>
      </div>
    </PanelCard>

    <PanelCard :title="selected ? cleanTitle(selected) : '日记阅读'" :subtitle="selected?.date" class="dy-reader" :aria-busy="loadingDetail">
      <template v-if="selected" #actions>
        <span class="od-pill od-pill--mono">{{ wordCount }} 字</span>
        <span class="od-pill od-pill--mono">REV {{ selected.revision }}</span>
        <button type="button" class="od-btn od-btn--sm od-btn--icon" aria-label="导出 Markdown" title="导出 Markdown" :disabled="loadingDetail || !detailText" @click="exportCurrentMarkdown">
          <Download :size="13" />
        </button>
        <button type="button" class="od-btn od-btn--sm od-btn--icon" aria-label="打印手札" title="打印手札" :disabled="loadingDetail || !detailText" @click="printCurrentDiary">
          <Printer :size="13" />
        </button>
        <button type="button" class="od-btn od-btn--sm" :disabled="naming || loadingDetail" @click="authorTitle">
          <Sparkles :size="13" />
          <span>{{ naming ? '构思中…' : '让猫猫起标题' }}</span>
        </button>
      </template>
      <div class="dy-reader-stage">
        <div v-if="showReaderProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在读取日记内容" />
        <article v-if="selected" :key="selected.entry_id" class="dy-article">
          <span v-if="detailKind" class="od-pill">{{ mapLabel(DIARY_KIND_LABELS, detailKind, detailKind) }}</span>
          <p class="dy-body">{{ detailText }}</p>
        </article>
        <div v-else-if="(loadingList || loadingDetail || !hasLoaded) && !listError" key="reader-loading" class="dy-article" />
        <EmptyState v-else key="empty" title="选择一篇日记阅读" description="左侧按日期收录了猫猫保留的所有原版日记。">
          <template #icon><BookOpen :size="28" /></template>
        </EmptyState>
      </div>
    </PanelCard>
  </div>
</template>

<style scoped>
.dy-layout {
  display: grid;
  grid-template-columns: 290px minmax(0, 1fr);
  gap: 14px;
  width: 100%;
  max-width: 1440px;
  margin: 0 auto;
  height: 100%;
  min-height: 0;
  align-items: stretch;
}
.dy-list-card,
.dy-reader {
  height: 100%;
  min-height: 0;
}
.dy-list-card :deep(.od-panel-body) {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.dy-reader :deep(.od-panel-head),
.dy-reader :deep(.od-panel-actions) {
  flex-wrap: wrap;
}
.dy-reader :deep(.od-panel-actions) {
  max-width: 100%;
}
.dy-reader :deep(.od-panel-title-wrap) {
  overflow-wrap: anywhere;
}
.dy-reader :deep(.od-panel-body) {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}
.dy-reader-stage {
  position: relative;
  min-height: 100%;
  overflow-x: clip;
}
.dy-search-wrap {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-subtle);
  color: var(--text-muted);
  transition: border-color 150ms ease, box-shadow 150ms ease;
}
.dy-search-wrap:focus-within {
  border-bottom-color: var(--border-focus);
  box-shadow: inset 0 -1px 0 var(--border-focus);
}
.dy-search-wrap input {
  flex: 1;
  min-width: 0;
  border: 0;
  outline: 0;
  background: transparent;
  color: var(--text-primary);
  font-size: 12.5px;
}
.dy-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  display: flex;
  flex-direction: column;
  padding: 6px;
  gap: 3px;
}
.dy-item {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
  padding: 9px 10px;
  border-radius: 9px;
  border: 1px solid transparent;
  background: transparent;
  text-align: left;
  transition: background-color 150ms var(--ease-out), border-color 150ms ease, box-shadow 180ms var(--ease-out), transform 140ms var(--spring-snappy);
}
.dy-item:hover { background: var(--bg-hover); }
.dy-item:active { transform: scale(0.985); }
.dy-item.is-active {
  background: var(--bg-active);
  border-color: color-mix(in srgb, var(--accent-indigo) 32%, transparent);
  box-shadow: inset 3px 0 0 var(--accent-indigo);
}
.dy-wait {
  margin-inline-start: 8px;
  color: var(--accent-indigo);
  animation: dy-wait-in 320ms var(--ease-out) 120ms backwards;
}
@keyframes dy-wait-in { from { opacity: 0; } to { opacity: 1; } }
@media (prefers-reduced-motion: reduce) { .dy-wait { animation: none; } }
.dy-item-date {
  font-size: 11px;
  color: var(--text-muted);
}
.dy-item strong {
  font-size: 13px;
  width: 100%;
  color: var(--text-primary);
}
.dy-empty {
  margin: 0;
  padding: 18px;
  text-align: center;
  font-size: 12px;
  color: var(--text-muted);
}
.dy-article {
  max-width: 64ch;
  width: 100%;
  margin: 8px auto 16px;
  display: flex;
  flex-direction: column;
  gap: 14px;
  align-items: flex-start;

}
.dy-body {
  margin: 0;
  padding-left: 0;
  border-left: 0;
  font-family: var(--font-serif);
  font-size: 15.5px;
  line-height: 1.85;
  color: var(--text-primary);
  white-space: pre-wrap;
}
.is-spinning { animation: dy-spin 0.8s linear infinite; }
@keyframes dy-spin { to { transform: rotate(360deg); } }

@media (max-width: 860px) {
  .dy-layout {
    grid-template-columns: 1fr;
    height: auto;
  }
  .dy-list-card,
  .dy-reader { height: auto; }
  .dy-reader :deep(.od-panel-body) { overflow-y: visible; }
  .dy-list { max-height: 220px; }
}

@media print {
  .dy-layout {
    display: block;
    height: auto;
    max-width: none;
  }
  .dy-list-card,
  .dy-reader :deep(.od-panel-actions),
  .iris-load-bar {
    display: none !important;
  }
  .dy-reader {
    border: 0 !important;
    box-shadow: none !important;
    background: #fff !important;
    backdrop-filter: none !important;
    -webkit-backdrop-filter: none !important;
    height: auto !important;
  }
  .dy-reader :deep(.od-panel-head) {
    background: #fff !important;
    border-bottom: 1px solid #d4d4d8 !important;
    padding: 0 0 12px !important;
    margin-bottom: 16px;
  }
  .dy-reader :deep(.od-panel-title) {
    color: #111 !important;
    font-size: 18px !important;
  }
  .dy-reader :deep(.od-panel-sub) {
    color: #52525b !important;
  }
  .dy-reader :deep(.od-panel-body) {
    overflow: visible !important;
    padding: 0 !important;
  }
  .dy-reader-stage {
    min-height: 0 !important;
    overflow: visible !important;
  }
  .dy-article {
    max-width: 100%;
    margin: 0;
  }
  .dy-article .od-pill {
    color: #3f3f46 !important;
    background: #f4f4f5 !important;
    border: 1px solid #d4d4d8 !important;
    box-shadow: none !important;
  }
  .dy-body {
    color: #111 !important;
  }
}
</style>
