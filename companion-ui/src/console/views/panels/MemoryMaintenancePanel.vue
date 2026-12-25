<script setup lang="ts">
import { onMounted, ref, watch } from 'vue';
import { Database, RefreshCw, Search, ShieldCheck, Wrench } from '@lucide/vue';
import type { PluginBridge } from '@shared/bridge';
import { INDEX_STATE_LABELS, mapLabel } from '@shared/labels';
import PanelCard from '@shared/components/PanelCard.vue';
import SquircleIcon from '@shared/components/SquircleIcon.vue';
import OdSelect from '@shared/components/OdSelect.vue';

const props = defineProps<{ bridge: PluginBridge | null; bridgeReady: boolean; refreshNonce?: number }>();
const emit = defineEmits<{ toast: [tone: 'ok' | 'warn' | 'err', text: string] }>();

const windows = ref<Array<{ window: string; label?: string }>>([]);
const win = ref('');
const kind = ref<'memory' | 'source'>('memory');
const recordId = ref('');
const record = ref<{ window: string; kind: string; id: string; revision: any; content: string } | null>(null);
const draftContent = ref('');
const busy = ref(false);
const indexState = ref<{ tone: string; text: string } | null>(null);
const indexBusy = ref(false);
const armedRebuild = ref(false);
const armedWithdraw = ref(false);
let readEpoch = 0;
let windowEpoch = 0;
const confirmRead = ref(false);
const drafts = new Map<string, string>();
function draftKey(r: NonNullable<typeof record.value>) {
  return JSON.stringify([r.window, r.kind, r.id, r.revision]);
}
watch([win, kind, recordId], () => {
  confirmRead.value = false;
  readEpoch++;
  armedWithdraw.value = false;
  if (record.value && record.value.kind === 'memory' && draftContent.value !== record.value.content) {
    drafts.set(draftKey(record.value), draftContent.value);
  }
  record.value = null;
  draftContent.value = '';
}, { flush: 'sync' });
watch(win, () => {
  windowEpoch++;
  armedRebuild.value = false;
  indexState.value = null;
}, { flush: 'sync' });
watch(draftContent, () => { confirmRead.value = false; armedWithdraw.value = false; }, { flush: 'sync' });

async function loadWindows() {
  if (!props.bridge || !props.bridgeReady) return;
  try {
    const res = await props.bridge.apiGet<any>('page/windows');
    if (res?.state === 'available' && Array.isArray(res.items)) {
      windows.value = res.items;
      if (!win.value && res.items[0]?.window) win.value = res.items[0].window;
    }
  } catch {
    emit('toast', 'warn', '无法读取对话窗口列表');
  }
}

async function lookup() {
  if (!props.bridge || busy.value || !win.value.trim() || !recordId.value.trim()) return;
  if (record.value && draftContent.value !== record.value.content &&
      !confirmRead.value) {
    confirmRead.value = true;
    emit('toast', 'warn', '重读会放弃当前修订，请再次点击确认');
    return;
  }
  confirmRead.value = false;
  const epoch = ++readEpoch;
  const target = { window: win.value.trim(), kind: kind.value, id: recordId.value.trim() };
  record.value = null;
  draftContent.value = '';
  busy.value = true;
  armedWithdraw.value = false;
  try {
    const res = await props.bridge.apiGet<any>('page/records', target);
    if (epoch !== readEpoch) return;
    if (res?.state === 'available') {
      record.value = {
        ...target,
        revision: res.revision,
        content: res.content ?? '',
      };
      const key = draftKey(record.value);
      draftContent.value = drafts.get(key) ?? record.value.content;
      drafts.delete(key);
      emit('toast', 'ok', `已读取版本 ${res.revision}`);
    } else {
      emit('toast', 'warn', '记录不可读取或无权限');
    }
  } catch {
    if (epoch === readEpoch) emit('toast', 'warn', '读取记录失败');
  } finally {
    busy.value = false;
  }
}

async function saveRevision() {
  if (busy.value || !props.bridge || !record.value || record.value.kind !== 'memory' || !draftContent.value.trim()) return;
  const target = record.value;
  const content = draftContent.value;
  armedWithdraw.value = false;
  busy.value = true;
  try {
    const res = await props.bridge.apiPost<any>('page/records', {
      window: record.value.window,
      id: record.value.id,
      revision: record.value.revision,
      operation: 'revise',
      content,
    });
    if (res?.state === 'committed') {
      drafts.delete(draftKey(target));
      if (record.value !== target) return;
      record.value = { ...target, revision: res.revision, content };
      emit('toast', 'ok', '记忆修订已保存');
    } else {
      emit('toast', 'warn', '修订未确认，请重新读取核对');
    }
  } catch {
    emit('toast', 'err', '保存修订失败');
  } finally {
    busy.value = false;
  }
}

async function withdraw() {
  if (!props.bridge || busy.value || !record.value) return;
  const target = record.value;
  if (!armedWithdraw.value) {
    armedWithdraw.value = true;
    emit('toast', 'warn', '再次点击「确认撤回」以撤回该记录使用权');
    return;
  }
  armedWithdraw.value = false;
  busy.value = true;
  try {
    const operation = record.value.kind === 'source' ? 'revoke' : 'retract';
    const res = await props.bridge.apiPost<any>('page/records', {
      window: record.value.window,
      id: record.value.id,
      revision: record.value.revision,
      operation,
    });
    if (res?.state === 'committed') {
      drafts.delete(draftKey(target));
      if (record.value !== target) return;
      record.value = null;
      draftContent.value = '';
      emit('toast', 'ok', '已撤回该记录的使用权');
    } else {
      emit('toast', 'warn', '撤回未确认');
    }
  } catch {
    emit('toast', 'err', '撤回失败');
  } finally {
    busy.value = false;
  }
}

async function runIndex(op: 'verify' | 'rebuild') {
  if (!props.bridge || !win.value.trim() || indexBusy.value) return;
  if (op === 'rebuild' && !armedRebuild.value) {
    armedRebuild.value = true;
    emit('toast', 'warn', '再次点击「重建索引」以确认执行');
    return;
  }
  armedRebuild.value = false;
  const epoch = windowEpoch;
  indexBusy.value = true;
  indexState.value = { tone: 'idle', text: op === 'rebuild' ? '正在重建本地索引…' : '正在核验完整性…' };
  try {
    const res = await props.bridge.apiPost<any>('page/memory/index', {
      window: win.value.trim(),
      operation: op,
    });
    if (epoch !== windowEpoch) return;
    const rebuilt = res?.state === 'rebuilt';
    const report = rebuilt ? res.integrity : res;
    const ok = report?.state === 'healthy' && report.fts_ok !== false && report.sqlite_ok !== false;
    const label = mapLabel(INDEX_STATE_LABELS, report?.state, '尚未确认');
    const counts = [report?.missing_count && `缺失 ${report.missing_count}`,
      report?.corrupted_count && `损坏 ${report.corrupted_count}`,
      report?.unknown_count && `待核对 ${report.unknown_count}`].filter(Boolean).join(' · ');
    indexState.value = {
      tone: ok ? 'ok' : 'warn',
      text: [rebuilt ? '已执行重建' : '', ok ? '核验正常' : label, counts].filter(Boolean).join(' · '),
    };
  } catch {
    if (epoch === windowEpoch) indexState.value = { tone: 'err', text: '索引操作未确认' };
  } finally {
    indexBusy.value = false;
  }
}

watch(() => props.bridgeReady, (ready) => { if (ready) void loadWindows(); });
watch(() => props.refreshNonce, async () => {
  await loadWindows();
  if (record.value && draftContent.value === record.value.content) await lookup();
  else if (record.value) emit('toast', 'warn', '已更新窗口列表，保留未保存的修订');
});

onMounted(() => { if (props.bridgeReady) void loadWindows(); });
</script>

<template>
  <div class="mm-stack">
    <PanelCard title="会话窗口与本地索引" subtitle="核验或重建 SQLite / FTS5 / 向量派生索引">
      <template #icon><SquircleIcon tone="indigo" size="xs"><Database /></SquircleIcon></template>
      <template #actions>
        <button type="button" class="od-btn od-btn--sm od-btn--icon" @click="loadWindows"><RefreshCw :size="13" /></button>
      </template>
      <div class="mm-row">
        <OdSelect
          v-model="win"
          :options="[{ label: '选择或输入会话窗口…', value: '' }, ...windows.map((w) => ({ label: w.label || w.window, value: w.window }))]"
          placeholder="选择会话窗口…"
        />
        <input v-model="win" class="od-input mono" type="text" placeholder="window id" />
      </div>
      <div class="mm-actions">
        <button type="button" class="od-btn od-btn--sm" :disabled="indexBusy || !win.trim()" @click="runIndex('verify')">
          <ShieldCheck :size="13" /><span>核验完整性</span>
        </button>
        <button type="button" class="od-btn od-btn--sm" :class="{ 'od-btn--danger': armedRebuild }" :disabled="indexBusy || !win.trim()" @click="runIndex('rebuild')">
          <Wrench :size="13" /><span>{{ armedRebuild ? '再次点击确认重建' : '重建索引' }}</span>
        </button>
        <span v-if="indexState" class="od-pill" :class="`tone-${indexState.tone}`">{{ indexState.text }}</span>
      </div>
    </PanelCard>

    <PanelCard title="精确记录检视与修订" subtitle="读取并修订单条已授权记忆或撤回来源">
      <template #icon><SquircleIcon tone="cyan" size="xs"><Search /></SquircleIcon></template>
      <form class="mm-lookup" @submit.prevent="lookup">
        <OdSelect
          v-model="kind"
          :options="[
            { label: '记忆 (memory)', value: 'memory' },
            { label: '来源 (source)', value: 'source' },
          ]"
        />
        <input v-model="recordId" class="od-input mono" type="text" placeholder="输入记录 ID…" />
        <button type="submit" class="od-btn od-btn--primary" :disabled="busy || !win.trim() || !recordId.trim()">{{ confirmRead ? '放弃修订并重读' : '读取' }}</button>
      </form>

      <div v-if="record" class="mm-editor">
        <div class="mm-editor-head">
          <span class="od-pill od-pill--mono">REV {{ record.revision }}</span>
          <span class="mono mm-id">{{ record.id }}</span>
        </div>
        <textarea v-model="draftContent" class="od-textarea" rows="5" :readonly="busy || record.kind !== 'memory'" />
        <div class="mm-actions">
          <button
            v-if="record.kind === 'memory'"
            type="button"
            class="od-btn od-btn--primary od-btn--sm"
            :disabled="busy || draftContent === record.content"
            @click="saveRevision"
          >
            保存修订
          </button>
          <button
            type="button"
            class="od-btn od-btn--danger od-btn--sm"
            :disabled="busy"
            @click="withdraw"
          >
            {{ armedWithdraw ? '再次点击确认撤回' : '撤回使用权' }}
          </button>
        </div>
      </div>
    </PanelCard>
  </div>
</template>

<style scoped>
.mm-stack { display: flex; flex-direction: column; gap: 12px; }
.mm-row { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-bottom: 10px; }
.mm-lookup { display: grid; grid-template-columns: 160px minmax(0, 1fr) auto; gap: 8px; }
.mm-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.mm-editor { margin-top: 12px; display: flex; flex-direction: column; gap: 8px; }
.mm-editor-head { display: flex; align-items: center; gap: 8px; }
.mm-id { font-size: 11.5px; color: var(--text-muted); }
@media (max-width: 720px) {
  .mm-row, .mm-lookup { grid-template-columns: 1fr; }
}
</style>
