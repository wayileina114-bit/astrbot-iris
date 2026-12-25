<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useDelayedLoading } from '../../../../../dashboard/src/utils/livingMotion';
import { RefreshCw, Save, Search, Sticker, X } from '@lucide/vue';
import { safeDataOrBlobImage, type PluginBridge } from '@shared/bridge';
import PanelCard from '@shared/components/PanelCard.vue';
import SquircleIcon from '@shared/components/SquircleIcon.vue';
import EmptyState from '@shared/components/EmptyState.vue';
import OdSelect from '@shared/components/OdSelect.vue';

const props = defineProps<{ bridge: PluginBridge | null; bridgeReady: boolean; refreshNonce?: number }>();
const emit = defineEmits<{ toast: [tone: 'ok' | 'warn' | 'err', text: string] }>();

const packs = ref<any[]>([]);
const packId = ref('');
const categories = ref<string[]>([]);
const category = ref('');
const q = ref('');
const items = ref<any[]>([]);
const total = ref(0);
const thumbs = ref<Record<string, string>>({});
const selected = ref<any | null>(null);
const editCaption = ref('');
const editTags = ref('');
const editVisible = ref('');
const PAGE_SIZE = 48;
const loading = ref(false);
const hasLoaded = ref(false);
const loadError = ref('');
const showProgress = useDelayedLoading(() => !hasLoaded.value && !loadError.value);
const loadingMore = ref(false);
const saving = ref(false);
let returnFocusEl: HTMLElement | null = null;
let returnScroll: { element: HTMLElement; top: number } | null = null;

let loadEpoch = 0;
let disposed = false;

async function loadPacks() {
  if (!props.bridge || !props.bridgeReady) return;
  try {
    const res = await props.bridge.apiGet<any>('page/memes/libraries');
    if (disposed) return;
    if (res?.state === 'available' && Array.isArray(res.items)) {
      packs.value = res.items;
      if (!packId.value && res.items[0]?.pack_id) {
        packId.value = res.items[0].pack_id;
        await loadEntries();
      } else if (!res.items.length) {
        hasLoaded.value = true;
      }
    } else {
      loadError.value = '暂时无法读取图包列表';
      emit('toast', 'warn', loadError.value);
    }
  } catch {
    if (disposed) return;
    loadError.value = '无法读取图包列表';
    emit('toast', 'warn', loadError.value);
  }
}

async function pumpThumbnails(targetPack: string, rows: any[], epoch: number) {
  if (!props.bridge) return;
  let index = 0;
  const worker = async () => {
    while (index < rows.length && epoch === loadEpoch) {
      const row = rows[index++];
      const key = `${targetPack}:${row.entry_id}:${row.revision}`;
      if (thumbs.value[key]) continue;
      try {
        const res = await props.bridge!.apiGet<any>('page/memes/entry-image', {
          pack_id: targetPack,
          entry_id: row.entry_id,
          revision: row.revision,
          format: 'thumbnail',
        });
        if (epoch !== loadEpoch) return;
        const safe = res?.state === 'available' ? safeDataOrBlobImage(res.image) : '';
        if (safe) {
          thumbs.value[key] = safe;
        }
      } catch {
        // skip broken thumb cleanly
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(4, rows.length) }, () => worker()));
}

function thumbOf(row: any): string {
  return thumbs.value[`${packId.value}:${row.entry_id}:${row.revision}`] || '';
}

async function loadEntries(reset = true) {
  if (disposed || !props.bridge || !packId.value) return;
  if (!reset && (loading.value || loadingMore.value || items.value.length >= total.value)) return;
  loading.value = reset;
  loadingMore.value = !reset;
  const epoch = reset ? ++loadEpoch : loadEpoch;
  const offset = reset ? 0 : items.value.length;
  try {
    const params: Record<string, any> = { pack_id: packId.value, offset, limit: PAGE_SIZE };
    if (category.value) params.category = category.value;
    if (q.value.trim()) params.q = q.value.trim();
    const res = await props.bridge.apiGet<any>('page/memes/entries', params);
    if (epoch !== loadEpoch) return;
    if (res?.state === 'available' && Array.isArray(res.items)) {
      if (reset) {
        items.value = res.items;
      } else {
        const seen = new Set(items.value.map((r) => r.entry_id));
        const extra = res.items.filter((r: any) => !seen.has(r.entry_id));
        items.value = [...items.value, ...extra];
      }
      categories.value = Array.isArray(res.categories) ? res.categories : [];
      total.value = Number(res.total ?? items.value.length);
      hasLoaded.value = true;
      loadError.value = '';
      void pumpThumbnails(packId.value, res.items, epoch);
    } else {
      loadError.value = '表情条目暂不可用';
      emit('toast', 'warn', loadError.value);
    }
  } catch {
    if (epoch !== loadEpoch) return;
    loadError.value = '无法读取表情条目';
    emit('toast', 'warn', loadError.value);
  } finally {
    if (epoch === loadEpoch) {
      loading.value = false;
      loadingMore.value = false;
    }
  }
}

function selectRow(row: any, e?: Event) {
  returnFocusEl = (e?.currentTarget as HTMLElement | null) ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null);
  const stage = returnFocusEl?.closest<HTMLElement>('.rk-stage');
  returnScroll = stage ? { element: stage, top: stage.scrollTop } : null;
  selected.value = row;
  editCaption.value = String(row.caption || '');
  editTags.value = Array.isArray(row.tags) ? row.tags.join('\n') : '';
  editVisible.value = String(row.visible_text || '');
  void pumpThumbnails(packId.value, [row], loadEpoch);
}

function closeEditor() {
  selected.value = null;
}

// Restore after the temporary grid column is gone, not while the editor is leaving.
function restoreGallery() {
  if (selected.value) return;
  const scroll = returnScroll;
  returnScroll = null;
  const target = returnFocusEl;
  returnFocusEl = null;
  if (target && target.isConnected) {
    if (scroll?.element.isConnected) {
      scroll.element.scrollTo({ top: scroll.top, behavior: 'instant' });
    }
    target.focus({ preventScroll: true });
  }
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && selected.value && !e.defaultPrevented) {
    e.preventDefault();
    e.stopPropagation();
    closeEditor();
  }
}

async function saveRow() {
  if (!props.bridge || !selected.value || saving.value) return;
  if (!editCaption.value.trim()) {
    emit('toast', 'warn', '语义描述不能为空');
    return;
  }
  const target = selected.value;
  const pack = packId.value;
  saving.value = true;
  try {
    const parsedTags = editTags.value.split('\n').map((s) => s.trim()).filter(Boolean);
    const res = await props.bridge.apiPost<any>('page/memes/entries', {
      pack_id: packId.value,
      entry_id: selected.value.entry_id,
      revision: selected.value.revision,
      operation: 'edit',
      caption: editCaption.value.trim(),
      tags: parsedTags,
      visible_text: editVisible.value,
    });
    if (res?.state === 'committed') {
      emit('toast', 'ok', '词条修订已保存');
      if (disposed || packId.value !== pack) return;
      const id = res.entry_id || target.entry_id;
      const priorIndex = items.value.findIndex(item => item.entry_id === target.entry_id);
      const priorOffset = Math.floor(Math.max(0, priorIndex) / PAGE_SIZE) * PAGE_SIZE;
      const same = () => selected.value === target && packId.value === pack;
      if (same() && res.revision) {
        const row = {
          ...target,
          entry_id: id,
          revision: res.revision,
          caption: editCaption.value.trim(),
          tags: parsedTags,
          visible_text: editVisible.value,
        };
        selected.value = row;
        items.value = items.value.map(item => item.entry_id === target.entry_id ? row : item);
        return;
      }
      if (priorOffset && same() && !res.revision && props.bridge) {
        const params = { pack_id: pack, offset: priorOffset, limit: PAGE_SIZE,
          ...(category.value ? { category: category.value } : {}),
          ...(q.value.trim() ? { q: q.value.trim() } : {}) };
        const page = await props.bridge.apiGet<any>('page/memes/entries', params).catch(() => null);
        const match = page?.items?.find((item: any) => item.entry_id === id);
        if (same() && match) {
          selected.value = match;
          items.value = items.value.map(item => item.entry_id === target.entry_id ? match : item);
          return;
        }
      }
      if (packId.value !== pack || disposed) return;
      await loadEntries(true);
      const latest = items.value.find(item => item.entry_id === id);
      if (same() && !res.revision && latest) selected.value = latest;
      else if (selected.value?.entry_id === id && latest && latest.revision !== selected.value.revision) {
        emit('toast', 'warn', '词条已有更新，请保留草稿并重新选择');
      }
    } else if (res?.state === 'stale') {
      emit('toast', 'warn', '条目已变化，请刷新后重试');
    } else {
      emit('toast', 'warn', '修订未能确认');
    }
  } catch {
    emit('toast', 'err', '保存修订失败');
  } finally {
    saving.value = false;
  }
}

watch(() => props.refreshNonce, async () => {
  if (saving.value) return;
  if (!packId.value) return loadPacks();
  const previous = selected.value;
  await loadEntries();
  if (!previous || previous !== selected.value) return;
  const latest = items.value.find(item => item.entry_id === previous.entry_id);
  if (!latest || latest.revision === previous.revision) return;
  if (editCaption.value !== (previous.caption || '') || editTags.value !== (previous.tags || []).join('\n') ||
      editVisible.value !== (previous.visible_text || '')) {
    emit('toast', 'warn', '远端词条已变化，保留未保存的编辑，请重新核对');
    return;
  }
  selected.value = latest;
  editCaption.value = latest.caption || '';
  editTags.value = (latest.tags || []).join('\n');
  editVisible.value = latest.visible_text || '';
});

onMounted(() => {
  window.addEventListener('keydown', onKeydown, true);
  void loadPacks();
});
onBeforeUnmount(() => {
  disposed = true;
  loadEpoch++;
  window.removeEventListener('keydown', onKeydown, true);
});
watch(() => props.bridgeReady, (ready) => {
  if (ready && !packs.value.length) void loadPacks();
});
</script>

<template>
  <div class="mb-layout" :class="{ 'has-editor': Boolean(selected) }">
    <PanelCard title="图库浏览" :subtitle="hasLoaded ? `${items.length} / ${total} 条表情` : (loadError ? '读取异常' : (showProgress ? '正在同步…' : ''))">
      <div v-if="showProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在加载表情图库" />
      <template #icon><SquircleIcon tone="rose" size="xs" solid><Sticker /></SquircleIcon></template>
      <template #actions>
        <OdSelect
          v-model="packId"
          class="mb-sel"
          :options="packs.map((p) => ({ label: p.name, value: p.pack_id }))"
          placeholder="选择图包"
          @change="category = ''; selected = null; items = []; thumbs = {}; categories = []; total = 0; loadEntries(true)"
        />
        <OdSelect
          v-model="category"
          class="mb-sel"
          :options="[{ label: '全部分类', value: '' }, ...categories.map((c) => ({ label: c, value: c }))]"
          placeholder="全部分类"
          @change="loadEntries(true)"
        />
        <button type="button" class="od-btn od-btn--sm od-btn--icon" @click="loadEntries(true)">
          <RefreshCw :size="13" :class="{ 'is-spinning': loading }" />
        </button>
      </template>

      <form class="mb-search" @submit.prevent="loadEntries(true)">
        <Search :size="13" />
        <input v-model="q" type="text" placeholder="按描述、文件名或标签检索…" />
        <button type="submit" class="od-btn od-btn--sm od-btn--primary">检索</button>
      </form>

      <Transition name="motion-settle">
      <div v-if="!hasLoaded && !loadError" key="loading" class="mb-grid" />
      <EmptyState v-else-if="loadError && !items.length" key="err" title="表情图库读取失败" :description="loadError">
        <template #action>
          <button type="button" class="od-btn od-btn--sm od-btn--primary" @click="loadPacks(); loadEntries(true)">重试</button>
        </template>
      </EmptyState>
      <TransitionGroup tag="div" name="mb-tile" v-else-if="items.length" key="list" class="mb-grid">
        <button
          v-for="row in items"
          :key="row.entry_id"
          type="button"
          class="mb-tile"
          :class="{ 'is-active': selected?.entry_id === row.entry_id }"
          @click="(e) => selectRow(row, e)"
        >
          <div class="mb-thumb-frame">
            <img v-if="thumbOf(row)" :src="thumbOf(row)" :alt="row.name" loading="lazy" />
            <span v-else class="mb-skeleton" />
          </div>
          <strong class="truncate">{{ row.name }}</strong>
          <span class="mb-cat mono">{{ row.category }}</span>
        </button>
      </TransitionGroup>
      <EmptyState v-else title="暂无表情条目" description="请选择已安装的图包或调整筛选条件。" />
</Transition>
      <div v-if="items.length && items.length < total" class="mb-more-wrap">
        <button type="button" class="od-btn" :disabled="loadingMore" @click="loadEntries(false)">
          {{ loadingMore ? '加载中…' : `加载更多（剩余 ${total - items.length} 条）` }}
        </button>
      </div>

    </PanelCard>

    <Transition name="motion-fade">
<div v-if="selected" class="mb-editor-backdrop" aria-hidden="true" @click="closeEditor" />
</Transition>
    <Transition name="mb-detail" @after-leave="restoreGallery">
<PanelCard v-if="selected" :title="selected.name" :subtitle="selected.category" class="mb-editor">
      <template #actions>
        <button type="button" class="od-btn od-btn--sm od-btn--ghost od-btn--icon" aria-label="关闭详情" @click="closeEditor">
          <X :size="14" />
        </button>
      </template>
      <div class="mb-form">
        <div v-if="thumbOf(selected)" class="mb-preview-box">
          <img :src="thumbOf(selected)" :alt="selected.name" />
        </div>
        <label class="mb-field">
          <span>语义描述</span>
          <textarea v-model="editCaption" class="od-textarea" rows="3" />
        </label>
        <label class="mb-field">
          <span>语义标签（每行一个）</span>
          <textarea v-model="editTags" class="od-textarea" rows="3" />
        </label>
        <label class="mb-field">
          <span>图内文字</span>
          <textarea v-model="editVisible" class="od-textarea" rows="2" />
        </label>
        <button
          type="button"
          class="od-btn od-btn--primary"
          :disabled="saving || !editCaption.trim()"
          :title="!editCaption.trim() ? '请先填写语义描述' : undefined"
          @click="saveRow"
        >
          <Save :size="13" /><span>{{ saving ? '保存中…' : '保存词条修订' }}</span>
        </button>
      </div>
    </PanelCard>
</Transition>
  </div>
</template>

<style scoped>
.mb-layout { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; align-items: start; }
.mb-layout.has-editor { grid-template-columns: minmax(0, 1fr) 292px; }
.mb-sel { width: auto; min-width: 120px; max-width: 220px; height: 30px; font-size: 12px; }
.mb-search {
  display: flex; align-items: center; gap: 7px; padding: 6px 8px 6px 11px;
  border-radius: 10px; border: 1px solid var(--border-subtle); background: var(--bg-input);
  box-shadow: var(--shadow-well);
  margin-bottom: 12px; color: var(--text-muted);
  transition: border-color 150ms ease, background-color 150ms ease, box-shadow 150ms ease;
}
.mb-search:focus-within {
  background: var(--bg-elevated);
  border-color: var(--border-focus);
  box-shadow: 0 0 0 3px var(--accent-indigo-soft);
}
.mb-search input { flex: 1; min-width: 0; border: 0; outline: 0; background: transparent; color: var(--text-primary); font-size: 12.5px; }
.mb-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(118px, 1fr)); gap: 10px; }
.mb-tile {
  display: flex; flex-direction: column; gap: 5px; padding: 7px; border-radius: 12px;
  border: 1px solid var(--border-subtle); background: var(--bg-elevated); text-align: left;
  box-shadow: var(--shadow-card);
  transition: transform 220ms var(--spring-snappy), border-color 160ms var(--ease-out), box-shadow 220ms var(--ease-out);
}
.mb-tile:hover { transform: translateY(-3px); border-color: var(--border-strong); box-shadow: var(--specular-top), 0 12px 24px -14px rgba(0, 0, 0, 0.24); }
.mb-tile:focus-visible { outline: 2px solid var(--border-focus); outline-offset: 2px; border-color: var(--border-focus); }
.mb-tile:active { transform: scale(0.96); }
.mb-thumb-frame img { transition: transform 260ms var(--spring-snappy); }
.mb-tile:hover .mb-thumb-frame img { transform: scale(1.07); }
.mb-tile.is-active { border-color: var(--accent-rose); background: var(--accent-rose-soft); }
.mb-thumb-frame {
  width: 100%; height: 92px; border-radius: 8px; overflow: hidden;
  display: flex; align-items: center; justify-content: center;
  background: var(--bg-surface); border: 1px solid var(--border-subtle); padding: 4px;
}
.mb-thumb-frame img { max-width: 100%; max-height: 100%; object-fit: contain; border-radius: 5px; }
.mb-skeleton { width: 100%; height: 100%; border-radius: 6px; background: linear-gradient(90deg, var(--bg-elevated) 25%, var(--bg-hover) 50%, var(--bg-elevated) 75%); background-size: 200% 100%; animation: mb-shimmer 1.5s linear 2; }
@keyframes mb-shimmer { from { background-position: 200% 0; } to { background-position: -200% 0; } }
.mb-tile strong { font-size: 11.5px; color: var(--text-primary); }
.mb-cat { font-size: 11px; color: var(--text-muted); }
.mb-preview-box { display: flex; justify-content: center; padding: 10px; border-radius: 10px; background: var(--bg-elevated); border: 1px solid var(--border-subtle); }
.mb-preview-box img { max-width: 100%; max-height: min(160px, 24dvh); object-fit: contain; border-radius: 8px; }
.mb-form { display: flex; flex-direction: column; gap: 9px; }
.mb-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--text-secondary); }
.mb-more-wrap { display: flex; justify-content: center; padding-top: 14px; }
.mb-editor-backdrop { display: none; }
@media (min-width: 961px) {
  .mb-editor { position: sticky; top: 0; max-height: calc(100dvh - 150px); overflow-y: auto; }
}
.is-spinning { animation: mb-spin 0.8s linear infinite; }
@keyframes mb-spin { to { transform: rotate(360deg); } }
@media (max-width: 960px) {
  .mb-layout.has-editor { grid-template-columns: 1fr; }
  .mb-editor-backdrop {
    display: block;
    position: fixed;
    inset: 0;
    z-index: 140;
    background: rgba(10, 12, 18, 0.42);
    backdrop-filter: blur(4px);
    -webkit-backdrop-filter: blur(4px);
  }
  .mb-editor {
    position: fixed;
    top: 50%;
    left: 50%;
    translate: -50% -50%;
    z-index: 150;
    width: min(400px, calc(100vw - 24px));
    max-height: calc(100dvh - 36px);
    overflow-y: auto;
    box-shadow: var(--shadow-float);
  }
}
@media (prefers-reduced-motion: reduce) {
  .mb-tile,
  .mb-thumb-frame img,
  .mb-skeleton {
    transition: none;
    animation: none;
  }
}
</style>
