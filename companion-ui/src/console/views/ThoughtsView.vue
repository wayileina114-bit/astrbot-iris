<script setup lang="ts">
import { toRaw, computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useDelayedLoading } from '../../../../dashboard/src/utils/livingMotion';
import { MessageSquareQuote, RefreshCw, Search } from '@lucide/vue';
import { formatRelativeTime, type PluginBridge } from '@shared/bridge';
import type { ThoughtEntry } from '@shared/types';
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

const thoughts = ref<ThoughtEntry[]>([]);
const keys = new WeakMap<ThoughtEntry, string>();
function entryKey(entry: ThoughtEntry) {
  return keys.get(toRaw(entry)) ?? JSON.stringify([entry.time,entry.kind,entry.mode,entry.text]);
}
const loading = ref(false);
const hasLoaded = ref(false);
const loadError = ref('');
const showProgress = useDelayedLoading(() => !hasLoaded.value && !loadError.value);
const filter = ref<'all' | 'current' | 'autonomous' | 'retained'>('all');
const query = ref('');
let pollTimer: ReturnType<typeof setInterval> | undefined;

const FILTERS = [
  { id: 'all', label: '全部', color: 'var(--text-primary)' },
  { id: 'current', label: '新独白', color: 'var(--accent-pink)' },
  { id: 'autonomous', label: '潜意识独白', color: 'var(--accent-violet)' },
  { id: 'retained', label: '互动心声', color: 'var(--status-ok)' },
] as const;

function badgeOf(entry: ThoughtEntry) {
  if (entry.kind === 'current' && entry.mode === 'autonomous') return { label: '潜意识独白', tone: 'autonomous' };
  if (entry.kind === 'current') return { label: '新独白', tone: 'current' };
  if (entry.mode === 'autonomous') return { label: '归档 · 潜意识', tone: 'autonomous' };
  return { label: '归档 · 互动心声', tone: 'retained' };
}

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase();
  return thoughts.value.filter((entry) => {
    if (q && !String(entry.text || '').toLowerCase().includes(q)) return false;
    if (filter.value === 'current') return entry.kind === 'current';
    if (filter.value === 'autonomous') return entry.mode === 'autonomous';
    if (filter.value === 'retained') return entry.mode !== 'autonomous';
    return true;
  });
});

async function load(quiet = false) {
  if (!props.bridge || !props.bridgeReady || loading.value) return;
  loading.value = true;
  if (!quiet) loadError.value = '';
  try {
    const res = await props.bridge.apiGet<any>('page/thoughts');
    if (res?.state === 'available' && Array.isArray(res.thoughts)) {
      const counts = new Map<string, number>();
      for (const entry of res.thoughts as ThoughtEntry[]) {
        const id = entryKey(entry);
        const n = counts.get(id) || 0;
        keys.set(entry, id + ':' + n);
        counts.set(id, n + 1);
      }
      thoughts.value = res.thoughts;
      hasLoaded.value = true;
      loadError.value = '';
    } else {
      loadError.value = '暂时无法读取内心独白';
      if (!quiet) emit('toast', 'warn', loadError.value);
    }
  } catch {
    loadError.value = '无法读取内心独白';
    if (!quiet) emit('toast', 'warn', loadError.value);
  } finally {
    loading.value = false;
  }
}

watch(() => props.refreshNonce, () => { void load(false); });
watch(() => props.bridgeReady, (ready) => { if (ready) void load(false); });

onMounted(() => {
  if (props.bridgeReady) void load(false);
  pollTimer = setInterval(() => {
    if (document.visibilityState === 'visible') void load(true);
  }, 20_000);
});

onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer);
});
</script>

<template>
  <div class="th-wrap">
    <PanelCard title="内心独白" :subtitle="hasLoaded ? `${filtered.length} / ${thoughts.length} 条记录` : (loadError ? '读取异常' : (showProgress ? '正在同步…' : ''))">
      <div v-if="showProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在加载内心独白" />
      <template #icon><SquircleIcon tone="pink" size="xs"><MessageSquareQuote /></SquircleIcon></template>
      <template #actions>
        <div class="th-search">
          <Search :size="12" />
          <input v-model="query" type="text" placeholder="检索关键词…" />
        </div>
        <button type="button" class="od-btn od-btn--sm od-btn--icon" aria-label="刷新" @click="load(false)">
          <RefreshCw :size="13" :class="{ 'is-spinning': loading }" />
        </button>
      </template>

      <div class="th-filters">
        <button
          v-for="f in FILTERS"
          :key="f.id"
          type="button"
          class="th-pill"
          :class="{ 'is-active': filter === f.id }"
          :style="{ '--pill-c': f.color }"
          @click="filter = f.id"
        >
          <span class="th-dot" />
          <span>{{ f.label }}</span>
        </button>
      </div>

      <Transition name="motion-settle">
      <div v-if="!hasLoaded && !loadError" key="loading" class="th-grid" />
      <EmptyState
        v-else-if="loadError && !thoughts.length"
        key="err"
        title="内心独白读取失败"
        :description="loadError"
      >
        <template #action>
          <button type="button" class="od-btn od-btn--sm od-btn--primary" @click="load(false)">重试</button>
        </template>
      </EmptyState>
      <TransitionGroup tag="div" name="thought" v-else-if="filtered.length" key="list" class="th-grid">
        <article v-for="entry in filtered" :key="entryKey(entry)" class="th-card" :class="`tone-${badgeOf(entry).tone}`">
          <header class="th-head">
            <span class="od-pill">{{ badgeOf(entry).label }}</span>
            <span class="mono th-time">{{ formatRelativeTime(entry.time) }}</span>
          </header>
          <details v-if="(entry.text || '').length > 180" class="th-long">
            <summary><span class="th-body">{{ entry.text }}</span><span class="th-toggle"><span>展开全文</span><span>收起</span></span></summary>
          </details>
          <p v-else class="th-body">{{ entry.text }}</p>
        </article>
      </TransitionGroup>
      <EmptyState v-else title="暂无匹配的内心独白" description="切换筛选条件或等待新的潜意识记录。" />
</Transition>
    </PanelCard>
  </div>
</template>

<style scoped>
.th-wrap {
  max-width: 1440px;
  margin: 0 auto;
}
.th-search {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 8px;
  border-radius: 7px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-muted);
  transition: border-color 150ms ease, box-shadow 150ms ease;
}
.th-search:focus-within {
  border-color: var(--border-focus);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--border-focus) 24%, transparent);
}
.th-search input {
  width: 120px;
  border: 0;
  outline: 0;
  background: transparent;
  color: var(--text-primary);
  font-size: 12px;
}
.th-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 12px;
}
.th-pill {
  --pill-c: var(--accent-indigo);
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 11px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  box-shadow: var(--specular-top), 0 1px 2px rgba(20, 22, 28, 0.04);
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 500;
  transition: background-color 180ms ease, border-color 180ms ease, color 180ms ease, box-shadow 200ms ease, transform 140ms ease;
}
.th-pill:hover {
  border-color: color-mix(in srgb, var(--pill-c) 42%, var(--border-strong));
  color: var(--text-primary);
}
.th-pill:active {
  transform: scale(0.96);
}
.th-pill.is-active {
  background: color-mix(in srgb, var(--pill-c) 14%, var(--bg-elevated));
  border-color: color-mix(in srgb, var(--pill-c) 52%, transparent);
  color: var(--text-primary);
  font-weight: 600;
  box-shadow: var(--specular-top), 0 3px 10px -4px color-mix(in srgb, var(--pill-c) 45%, transparent);
}
.th-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--pill-c);
  transition: transform 180ms ease, box-shadow 180ms ease;
}
.th-pill.is-active .th-dot {
  transform: scale(1.12);
  box-shadow: 0 0 7px color-mix(in srgb, var(--pill-c) 70%, transparent);
}
.th-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(290px, 100%), 1fr));
  align-items: start;
  gap: 10px;
}
.th-long[open] { display: block; }
.th-card:has(.th-long[open]) { grid-column: 1 / -1; }
.th-long summary { cursor: pointer; list-style: none; }
.th-body { display: block; overflow-wrap: anywhere; }
.th-long:not([open]) .th-body {
  display: -webkit-box;
  -webkit-line-clamp: 5;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.th-toggle { color: var(--accent-violet); font-size: 12px; }
.th-long:not([open]) .th-toggle span:last-child,
.th-long[open] .th-toggle span:first-child { display: none; }
.th-card {
  padding: 12px 13px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  border-left: 2px solid var(--accent-indigo);
}
.th-card.tone-current { border-left-color: var(--accent-pink); }
.th-card.tone-autonomous { border-left-color: var(--accent-violet); }
.th-card.tone-retained { border-left-color: var(--accent-emerald); }
.th-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 7px;
}
.th-time {
  font-size: 11px;
  color: var(--text-muted);
}
.th-body {
  margin: 0;
  font-family: var(--font-serif);
  font-size: 14px;
  line-height: 1.72;
  color: var(--text-primary);
  white-space: pre-wrap;
}
.is-spinning { animation: th-spin 0.8s linear infinite; }
@keyframes th-spin { to { transform: rotate(360deg); } }
</style>
