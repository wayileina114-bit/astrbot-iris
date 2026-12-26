<script setup lang="ts">
import { useReceipt, useCopyFeedback, useDelayedLoading } from '../../../../dashboard/src/utils/livingMotion';
import { Check as ReceiptCheck } from '@lucide/vue';
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { ArrowUpRight, Check, Copy, Cpu, RefreshCw, Save, Search, SlidersHorizontal, X } from '@lucide/vue';
import type { PluginBridge, ThemePolarity } from '@shared/bridge';
import { formatApiState } from '@shared/labels';
import type { ModelRoutesSnapshot, SettingsSnapshot } from '@shared/types';
import StatusLed from '@shared/components/StatusLed.vue';
import OdSelect from '@shared/components/OdSelect.vue';

const props = defineProps<{
  bridge: PluginBridge | null;
  bridgeReady?: boolean;
  refreshNonce?: number;
  theme?: ThemePolarity;
}>();

const emit = defineEmits<{
  saved: [];
  toast: [tone: 'ok' | 'warn' | 'err', text: string];
}>();

interface EditableMeta {
  section: string;
  revision: string | number | undefined;
  fieldId: string;
  field: any;
}

const SETTINGS_SECTIONS = ['memory', 'memes', 'qzone', 'drawing', 'media', 'groups'] as const;

const snapshot = ref<ModelRoutesSnapshot | null>(null);
const loading = ref(false);
const hasLoaded = ref(false);
const refreshed = useReceipt();
const saving = ref(false);
const saved = useReceipt();
const activeJack = ref<string | null>(null);
const search = ref('');
const { copied, copy } = useCopyFeedback();
const errorText = ref('');
const lastReadTime = ref('');
const editableIndex = ref<Record<string, EditableMeta>>({});
const failedSections = ref<string[]>([]);
const isStale = ref(false);
const editValue = ref('');

const isLight = computed(() => props.theme === 'light');
const PALETTE = computed(() =>
  isLight.value
    ? ['#4652E0', '#0A8AA3', '#B87324', '#12A150', '#BE185D', '#6D28D9', '#D9482B']
    : ['#8B96FF', '#63E6F0', '#F0BD6E', '#3DD68C', '#F472B6', '#B392FF', '#FF7A59'],
);
const FAULT_COLOR = computed(() => (isLight.value ? '#C03A20' : '#FF7A59'));
const WARN_COLOR = computed(() => (isLight.value ? '#9A5B14' : '#F5A524'));
const pbReduceMq = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
  ? window.matchMedia('(prefers-reduced-motion: reduce)')
  : null;
const reducedMotion = ref(Boolean(pbReduceMq?.matches));
function onPbReducedMotion(ev: MediaQueryListEvent) {
  reducedMotion.value = ev.matches;
}

const LABELS: Record<string, string> = {
  active: '运行中',
  running: '运行中',
  normal: '正常',
  ok: '正常',
  healthy: '正常',
  online: '在线',
  ready: '就绪',
  available: '可用',
  enabled: '已启用',
  loaded: '已加载',
  automatic: '继承默认',
  direct: '独立覆盖',
  degraded: '降级',
  stale: '待更新',
  partial: '部分可用',
  fallback: '回退',
  rate_limited: '限流',
  warning: '告警',
  warn: '告警',
  missing: '缺失',
  unloaded: '未加载',
  disabled: '停用',
  error: '异常',
  failed: '失败',
};
function stateLabel(raw: string | null | undefined): string {
  const key = String(raw ?? '').trim();
  if (!key) return '未知';
  return LABELS[key] ?? LABELS[key.toLowerCase()] ?? key;
}
function jumpToProvider(providerId?: string) {
  const clean = providerId && providerId !== '默认' && providerId !== '继承默认' ? providerId : '';
  const query = clean ? { highlight: clean } : {};
  if (props.bridge?.navigateHost && window.parent !== window) {
    props.bridge.navigateHost('/providers', query);
    return;
  }
  emit('toast', 'warn', '请在 AstrBot 宿主「模型提供商」页面中检查配置');
}
const FAULTS = new Set(['missing', 'unloaded', 'disabled', 'error', 'failed']);
const WARNS = new Set(['degraded', 'stale', 'partial', 'fallback', 'rate_limited', 'warning', 'warn']);

const catalog = computed(() => {
  const data = snapshot.value;
  if (!data) return [];
  const rows: Array<{
    id: string;
    task: string;
    group: string;
    moduleId: string;
    owner: string;
    model: string;
    provider: string;
    state: string;
    path?: string;
    fault: boolean;
    warn: boolean;
  }> = [];
  for (const d of data.defaults || []) {
    const stateKey = String(d.state || '').trim().toLowerCase();
    rows.push({
      id: `def-${d.task}`,
      task: d.task || '默认',
      group: 'GLOBAL',
      moduleId: 'global',
      owner: '',
      model: d.model || d.fallback || '未选',
      provider: d.provider || '默认',
      state: d.state,
      fault: FAULTS.has(stateKey),
      warn: WARNS.has(stateKey),
    });
  }
  for (const [index, g] of (data.groups || []).entries()) {
    const moduleId = JSON.stringify([g.plugin, g.name, index]);
    for (const [slot, r] of (g.routes || []).entries()) {
      const stateKey = String(r.state || '').trim().toLowerCase();
      rows.push({
        id: JSON.stringify([moduleId, slot, r.path, r.task]),
        moduleId,
        owner: g.plugin,
        task: r.task || r.id || '任务',
        group: g.name,
        model: r.model || r.note || '—',
        provider: r.provider || '继承默认',
        state: r.state,
        path: r.path,
        fault: FAULTS.has(stateKey),
        warn: WARNS.has(stateKey),
      });
    }
  }
  return rows;
});
const allRoutes = computed(() => {
  const rows = catalog.value;
  const q = search.value.trim().toLowerCase();
  return q ? rows.filter((r) => `${r.task} ${r.group} ${r.model} ${r.provider}`.toLowerCase().includes(q)) : rows;
});

const providerJacks = computed(() => {
  const map = new Map<string, { id: string; color: string; count: number; fault: boolean; warn: boolean }>();
  let idx = 0;
  for (const r of allRoutes.value) {
    const key = r.provider || '默认';
    if (!map.has(key)) {
      map.set(key, { id: key, color: PALETTE.value[idx++ % PALETTE.value.length], count: 0, fault: false, warn: false });
    }
    const entry = map.get(key)!;
    entry.count += 1;
    if (r.fault) entry.fault = true;
    else if (r.warn) entry.warn = true;
  }
  return [...map.values()];
});

const page = ref(1);
const fullList = ref(false);

const providerFilter = ref<string | null>(null);
const filteredRows = computed(() => providerFilter.value
  ? allRoutes.value.filter(r => r.provider === providerFilter.value)
  : allRoutes.value);
type Port = (typeof catalog.value)[number];
type Bank = { key: string; name: string; rows: Port[] };
const banks = computed(() => {
  const map = new Map<string, Bank>();
  for (const r of filteredRows.value) {
    let bank = map.get(r.moduleId);
    if (!bank) {
      bank = { key: r.moduleId, name: r.group === 'GLOBAL' ? '全局服务' : r.group, rows: [] };
      map.set(r.moduleId, bank);
    }
    bank.rows.push(r);
  }
  return [...map.values()];
});
// Page only between components. Every socket on a component stays visible.
const spreads = computed(() => {
  const result: Bank[][] = [[]];
  let size = 0;
  for (const bank of banks.value) {
    if (size && (size + bank.rows.length > 16 || result[result.length - 1].length >= 5)) {
      result.push([]);
      size = 0;
    }
    result[result.length - 1].push(bank);
    size += bank.rows.length;
  }
  return result;
});
const pages = computed(() => spreads.value.length);
const modules = computed(() => spreads.value[page.value - 1] ?? []);
const sheet = computed(() => modules.value.flatMap(b => b.rows));
const showProgress = useDelayedLoading(() => !hasLoaded.value && !errorText.value && !sheet.value.length);
const opened = ref(new Set<string>());
const levels = ref<Record<string, number>>({});
let tween = 0;
function expandBank(key: string, open = !opened.value.has(key)) {
  if (open) opened.value.add(key);
  else opened.value.delete(key);
  cancelAnimationFrame(tween);
  const initial = levels.value;
  const keys = new Set([...Object.keys(initial), ...opened.value]);
  const start = performance.now();
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
  // Interpolate card geometry and SVG end points together, without DOM reads.
  function frame(time: number) {
    const t = reduced ? 1 : Math.min(1, Math.max(0, (time - start) / 360));
    const next: Record<string, number> = {};
    for (const id of keys) {
      const end = opened.value.has(id) ? 1 : 0;
      if (end || t < 1) next[id] = end + ((initial[id] ?? 0) - end) * (1 - t) ** 3;
    }
    levels.value = next;
    if (t < 1) tween = requestAnimationFrame(frame);
  }
  frame(start);
}
onBeforeUnmount(() => cancelAnimationFrame(tween));
// Stagger adjacent outputs only when the original order has no crossings.
// Keep existing fan-in layouts and the task/ledger order intact.
const outputSlots: readonly number[][] = [
  [], [0], [1, 0], [1, 2, 0], [2, 0, 3, 1],
  [2, 0, 4, 1, 3], [2, 0, 4, 1, 5, 3],
  [2, 0, 4, 1, 6, 3, 5], [2, 0, 4, 1, 6, 3, 7, 5],
];
const tracedJack = ref<string | null>(null);
const cableFocus = computed(() => tracedJack.value ?? activeJack.value);
watch(sheet, () => { tracedJack.value = null; });
const sheetProviders = computed(() => {
  const keys = new Set(sheet.value.map(row => row.provider));
  const outputs = providerJacks.value.filter(jack => keys.has(jack.id));
  const ids = [...keys];
  if (outputs.length !== sheet.value.length || !outputs.every((p, i) => ids[i] === p.id)) return outputs;
  return outputSlots[outputs.length]?.map(i => outputs[i]) ?? outputs;
});
const visibleLedger = computed(() => fullList.value ? filteredRows.value : sheet.value);
function turn(next: number) {
  page.value = Math.min(pages.value, Math.max(1, next));
  activeJack.value = providerFilter.value;
}
function selectProvider(id: string | null) {
  providerFilter.value = providerFilter.value === id ? null : id;
  turn(1);
}
watch(search, () => selectProvider(null));
watch(providerJacks, providers => {
  if (!providers.some(p => p.id === providerFilter.value)) providerFilter.value = null;
  page.value = Math.min(page.value, pages.value);
  if (!filteredRows.value.some(r => r.id === activeJack.value)) activeJack.value = providerFilter.value;
});
const patchCables = computed(() => {
  const visibleTasks = sheet.value;
  const provs = sheetProviders.value;
  const provIdx = new Map(provs.map((p, i) => [p.id, i]));
  const totalP = Math.max(1, provs.length);
  const rowH = 44;
  const gap = 12;
  const sizes = modules.value.map(b => {
    const closed = Math.max(66, b.rows.length * 22 + 12);
    return closed + (60 + b.rows.length * 49 - closed) * (levels.value[b.key] ?? 0);
  });
  const minHeight = sizes.reduce((sum, n) => sum + n + gap, -gap);
  const h = Math.max(minHeight, totalP * rowH - 6);
  const extra = (h - minHeight) / Math.max(1, sizes.length);
  const starts: number[] = [];
  let top = 0;
  const blocks = modules.value.map((bank, i) => {
    const slot = sizes[i] + extra;
    const progress = levels.value[bank.key] ?? 0;
    const height = sizes[i];
    const pitch = (height - 12 - 48 * progress) / bank.rows.length;
    const first = starts.length;
    for (let j = 0; j < bank.rows.length; j++) {
      starts.push(top + slot / 2 + 24 * progress + (j - (bank.rows.length - 1) / 2) * pitch);
    }
    top += slot + gap;
    return { bank, slot, height, pitch, first, progress };
  });
  const cables = visibleTasks.map((t, ti) => {
    const pi = provIdx.get(t.provider || '默认') ?? 0;
    const p = provs[pi];
    const y1 = starts[ti];
    const y2 = (pi + 0.5) * (h / totalP);
    // Give near-level cables a shallow drape, with horizontal tangents at both jacks.
    // Fade the slack out as the existing S bend becomes pronounced.
    const slack = 16 * Math.max(0, 1 - Math.abs(y2 - y1) / (rowH * 1.15));
    const mid = (y1 + y2) / 2 + slack;
    const slope = (y2 - y1) * 0.32;
    const lit = !cableFocus.value || cableFocus.value === t.moduleId || cableFocus.value === t.id || cableFocus.value === p.id;
    return {
      key: `${t.id}->${p.id}`,
      d: slack > 0
        ? `M 0 ${y1} C 42 ${y1}, 62 ${mid - slope}, 110 ${mid} S 178 ${y2}, 220 ${y2}`
        : `M 0 ${y1} C 95 ${y1}, 125 ${y2}, 220 ${y2}`,
      color: t.fault ? FAULT_COLOR.value : t.warn ? WARN_COLOR.value : p.color,
      lit,
      fault: t.fault,
      warn: t.warn,
    };
  });
  const sortedCables = [...cables].sort((a, b) => Number(a.lit) - Number(b.lit));
  return { height: h, cables, sortedCables, blocks };
});

const copyDialog = ref<HTMLDialogElement>();
const manualText = ref('');
const manualInput = ref<HTMLInputElement>();
async function copyText(val: string) {
  const policy = (document as Document & { featurePolicy?: { allowsFeature(name: string): boolean } }).featurePolicy;
  if (policy?.allowsFeature('clipboard-write') === false || !await copy(val)) {
    manualText.value = val;
    await nextTick();
    copyDialog.value?.showModal();
    manualInput.value?.select();
  }
}

const selectedRoute = computed(() =>
  activeJack.value ? allRoutes.value.find((r) => r.id === activeJack.value) || null : null,
);

const selectedEditable = computed<EditableMeta | null>(() => {
  const r = selectedRoute.value;
  if (!r || !r.path || r.owner !== '猫猫陪伴') return null;
  return editableIndex.value[r.path] || null;
});

const selectedIsSelect = computed(() => {
  const meta = selectedEditable.value;
  const ftype = String(meta?.field?.type || '').toLowerCase();
  return ftype === 'select' || ftype === 'provider';
});

const selectedOptions = computed(() => {
  const meta = selectedEditable.value;
  const raw = meta?.field?.choices ?? meta?.field?.options;
  if (Array.isArray(raw) && raw.length) {
    return raw.map((opt: any) =>
      typeof opt === 'string'
        ? { label: opt || '留空（继承默认）', value: opt }
        : { label: String(opt?.label ?? opt?.value ?? ''), value: String(opt?.value ?? '') },
    );
  }
  return [];
});

const selectedBaseline = computed(() => {
  const meta = selectedEditable.value;
  if (!meta) return '';
  const raw = meta.field?.value ?? meta.field?.current;
  return raw == null ? '' : String(raw);
});

const isEditDirty = computed(() => Boolean(selectedEditable.value) && editValue.value !== selectedBaseline.value);

watch(selectedEditable, (meta, prev) => {
  if (meta && prev && meta.fieldId === prev.fieldId && editValue.value !== String(prev.field?.value ?? prev.field?.current ?? '')) {
    return;
  }
  editValue.value = meta ? String(meta.field?.value ?? meta.field?.current ?? '') : '';
});

const participationDiag = computed(() => {
  const d = snapshot.value?.participation_diagnostic;
  if (!d || typeof d !== 'object') return null;
  if (d.status !== 'observed') {
    return { observed: false, tone: 'idle' as const, summary: '暂无最近群聊插话决策回执', detail: '' };
  }
  const decisionRaw = String(d.final_decision || d.outcome || d.decision || '').trim();
  const decisionMap: Record<string, string> = {
    reply: '插话回复',
    speak: '插话回复',
    join: '参与对话',
    listen: '安静旁听',
    skip: '保持安静',
    silent: '保持安静',
    abstain: '保持安静',
    aborted: '判定中止',
    decided: '已判定',
    local_branch: '本地直判',
    error: '判定异常',
    timeout: '判定超时',
  };
  const reasonMap: Record<string, string> = {
    decision: '决策模型',
    llm: '主模型判定',
    timeout: '超时',
    aborted: '已中止',
  };
  const decisionLabel = decisionMap[decisionRaw.toLowerCase()] || decisionRaw || '已观测';
  const err = String(d.abort_error_category || d.attempt_error_category || d.error_category || '').trim();
  const tone: 'ok' | 'warn' | 'idle' = err || d.outcome === 'aborted' ? 'warn' : decisionRaw ? 'ok' : 'idle';
  const ms = typeof d.elapsed_ms === 'number' && Number.isFinite(d.elapsed_ms) ? `${Math.round(d.elapsed_ms)}ms` : '';
  const calls = `决策 ${Number(d.decision_calls || 0)} · 回退 ${Number(d.fallback_calls || 0)}`;
  const modelText = String(d.final_model || d.model || '').trim();
  const reasonRaw = String(d.final_reason || d.reason || '').trim();
  const reasonText = reasonMap[reasonRaw.toLowerCase()] || reasonRaw.slice(0, 60);
  const parts = [
    modelText,
    ms,
    calls,
    err ? `错误:${err}` : '',
    reasonText,
  ].filter(Boolean);
  return { observed: true, tone, summary: `最近群聊判定：${decisionLabel}`, detail: parts.join(' · ') };
});

function fieldIdOf(f: any): string {
  return String(f?.path || f?.key || f?.id || '');
}

async function loadEditableIndex() {
  if (!props.bridge) return;
  const next: Record<string, EditableMeta> = {};
  const failed: string[] = [];
  const results = await Promise.allSettled(
    SETTINGS_SECTIONS.map((sec) => props.bridge!.apiGet<SettingsSnapshot>('page/settings', { section: sec })),
  );
  if (disposed) return;
  results.forEach((res, idx) => {
    const sec = SETTINGS_SECTIONS[idx];
    if (res.status !== 'fulfilled' || res.value?.state !== 'available' || !Array.isArray(res.value.fields)) {
      failed.push(sec);
      return;
    }
    for (const f of res.value.fields) {
      const id = fieldIdOf(f);
      if (id) next[id] = { section: sec, revision: res.value.revision, fieldId: id, field: f };
    }
  });
  editableIndex.value = next;
  failedSections.value = failed;
}

async function saveQuickRoute() {
  const meta = selectedEditable.value;
  if (!props.bridge || !meta || !isEditDirty.value || saving.value) return;
  const target = selectedRoute.value?.task || meta.fieldId;
  saved.reset();
  saving.value = true;
  try {
    const res = await props.bridge.apiPost<SettingsSnapshot>('page/settings', {
      section: meta.section,
      revision: meta.revision,
      changes: { [meta.fieldId]: editValue.value },
    });
    if (disposed) return;
    if (res?.state === 'saved' || res?.state === 'available') {
      emit('toast', 'ok', res.state === 'saved' ? `已更新「${target}」并重载插件` : `「${target}」配置未变化`);
      saved.confirm();
      emit('saved');
      await load();
    } else {
      emit('toast', 'warn', `保存未完成：${formatApiState(res?.state)}`);
    }
  } catch {
    emit('toast', 'err', '保存失败，请确认插件接口已就绪');
  } finally {
    saving.value = false;
  }
}

function selectRouteJack(id: string) {
  const index = spreads.value.findIndex(list => list.some(b => b.rows.some(r => r.id === id)));
  if (index >= 0) page.value = index + 1;
  activeJack.value = activeJack.value === id ? providerFilter.value : id;
}

async function revealRoute(event: MouseEvent, id: string) {
  const panel = (event.currentTarget as HTMLElement).closest('.pb-wrap');
  selectRouteJack(id);
  await nextTick();
  if (panel?.isConnected) panel.scrollIntoView({
    block: 'start',
    behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth',
  });
}

let disposed = false;
onBeforeUnmount(() => { disposed = true; });

async function load(manual = false) {
  if (disposed) return;
  if (!props.bridge || loading.value) return;
  if (manual) refreshed.reset();
  loading.value = true;
  errorText.value = '';
  try {
    const data = await props.bridge.apiGet<ModelRoutesSnapshot>('page/model-routes');
    if (disposed) return;
    if (data?.state === 'available') {
      if (manual && isEditDirty.value) {
        emit('toast', 'warn', '已保留当前编辑，保存或撤销后可刷新模型分工');
        return;
      }
      snapshot.value = data;
      lastReadTime.value = new Date().toLocaleTimeString();
      await loadEditableIndex();
      if (disposed) return;
      if (manual) refreshed.confirm();
      isStale.value = false;
    } else throw new Error('unavailable');
  } catch {
    if (disposed) return;
    errorText.value = snapshot.value ? '模型配置刷新失败，上次读取 ' + lastReadTime.value : '暂时无法读取模型分工';
    isStale.value = Boolean(snapshot.value);
  } finally {
    loading.value = false;
    hasLoaded.value = true;
  }
}

watch(() => props.refreshNonce, () => {
  if (saving.value || isEditDirty.value) emit('toast', 'warn', '已保留当前编辑，保存或撤销后可刷新模型分工');
  else void load(true);
});
onMounted(() => {
  pbReduceMq?.addEventListener?.('change', onPbReducedMotion);
  if (props.bridgeReady !== false) void load();
});

onBeforeUnmount(() => {
  pbReduceMq?.removeEventListener?.('change', onPbReducedMotion);
});

watch(
  () => props.bridgeReady,
  (ready) => {
    if (ready && !snapshot.value) void load();
  },
);
</script>

<template>
  <div class="pb-wrap">
    <dialog ref="copyDialog" class="pb-clipboard" aria-label="手动复制">
      <form method="dialog">
        <label>自动复制受限，请按 Ctrl+C 或长按复制
          <input ref="manualInput" class="od-input mono" readonly :value="manualText" @click="manualInput?.select()" />
        </label>
        <button class="od-btn od-btn--sm">关闭</button>
      </form>
    </dialog>
    <!-- Polarity-Native Optical Patch Bay (Ceramic well in Light / Midnight slate in Dark) -->
    <section class="pb-bay od-prism-top">
      <div v-if="showProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在加载模型配线" />
      <header class="pb-head">
        <div class="pb-title">
          <Cpu :size="15" />
          <strong>MODEL PATCH BAY</strong>
          <span class="mono pb-sub">{{ allRoutes.length }} JACKS · {{ providerJacks.length }} PROVIDERS</span>
        </div>
        <div class="pb-tools">
          <label class="pb-search">
            <Search :size="12" />
            <input v-model="search" type="text" placeholder="检索任务或模型…" />
          </label>
          <button type="button" class="pb-refresh" :disabled="loading" @click="load(true)">
            <ReceiptCheck v-if="!loading && refreshed.done.value" class="motion-check motion-ok" :size="13"/><RefreshCw v-else :size="13" :class="{ 'is-spinning': loading }" />
          </button>
        </div>
      </header>

      <p v-if="errorText" class="pb-err mono" :class="{ 'is-stale': isStale }">{{ errorText }}</p>

      <div v-if="participationDiag" class="pb-diag" :class="`is-${participationDiag.tone}`" role="status">
        <span class="pb-diag-dot" aria-hidden="true" />
        <strong class="pb-diag-title">{{ participationDiag.summary }}</strong>
        <span v-if="participationDiag.detail" class="pb-diag-detail mono truncate" :title="participationDiag.detail">
          {{ participationDiag.detail }}
        </span>
      </div>

      <!-- Quick Reassign Dock when a route jack is selected -->
      <Transition name="pb-bar"><div v-if="selectedRoute" class="pb-fold"><div><div class="pb-quick-bar">
        <div class="pb-quick-info">
          <SlidersHorizontal :size="13" />
          <strong>{{ selectedRoute.task }}</strong>
          <button type="button" class="mono pb-quick-path pb-copy" :title="selectedRoute.path || selectedRoute.group" @click="copyText(selectedRoute.path || selectedRoute.group)">
            <Check v-if="copied === (selectedRoute.path || selectedRoute.group)" class="motion-check motion-ok" :size="12"/><Copy v-else :size="12"/>
            <span class="truncate">{{ selectedRoute.path || selectedRoute.group }}</span>
          </button>
        </div>
        <div v-if="selectedEditable" class="pb-quick-controls">
          <OdSelect
            v-if="selectedIsSelect || selectedOptions.length > 0"
            v-model="editValue" :disabled="saving"
            class="pb-quick-sel"
            :options="[
              ...(!selectedOptions.some((o) => o.value === '') ? [{ label: '留空（继承默认）', value: '' }] : []),
              ...selectedOptions,
              ...(editValue && !selectedOptions.some((o) => o.value === editValue) ? [{ label: editValue, value: editValue }] : []),
            ]"
            :title="editValue || '继承默认'"
          />
          <input v-else v-model="editValue" :disabled="saving" class="od-input pb-quick-sel" type="text" :placeholder="selectedBaseline || '输入模型/提供商'" />
          <button type="button" class="od-btn od-btn--sm od-btn--primary" :disabled="!isEditDirty || saving" @click="saveQuickRoute">
            <ReceiptCheck v-if="!saving && saved.done.value" class="motion-check" :size="12"/><Save v-else :class="{ 'is-spinning': saving }" :size="12" /><span>{{ saving ? '保存中…' : saved.done.value ? '已保存' : '保存并重载' }}</span>
          </button>
          <button type="button" class="od-btn od-btn--sm od-btn--icon" aria-label="关闭" @click="activeJack = providerFilter">
            <X :size="13" />
          </button>
        </div>
        <div v-else class="pb-quick-readonly">
          <span>{{
            selectedRoute.group === 'GLOBAL'
              ? '由宿主「配置文件 / 模型提供商」托管'
              : loading ? '正在读取可调选项…'
              : failedSections.length
                ? '部分设置接口读取失败，请刷新重试'
                : '该项需在对应模块设置中修改'
          }}</span>
          <button
            v-if="selectedRoute.fault || selectedRoute.warn || selectedRoute.group === 'GLOBAL'"
            type="button"
            class="od-btn od-btn--sm pb-jump-btn"
            @click="jumpToProvider(selectedRoute.provider)"
          >
            <span>前往服务商配置</span>
            <ArrowUpRight :size="12" />
          </button>
          <button type="button" class="od-btn od-btn--sm od-btn--icon" aria-label="关闭" @click="activeJack = providerFilter">
            <X :size="13" />
          </button>
        </div>
      </div>

      </div></div></Transition>
      <Transition name="motion-settle">
      <div v-if="!hasLoaded && !errorText && !sheet.length" key="pb-loading" />
      <div v-else key="pb-body">
      <nav v-if="filteredRows.length" class="pb-pages" aria-label="配线分页">
        <button v-if="providerFilter" type="button" class="od-btn od-btn--sm pb-clear" @click="selectProvider(null)">
          <span class="truncate">{{ providerFilter }}</span><X :size="12" /> 清除筛选
        </button>
        <span v-else>组件配线 · {{ modules.length }} 个组件 / {{ sheet.length }} 个接口</span>
        <span class="pb-range mono" aria-live="polite">{{ page }} / {{ pages }}</span>
        <button class="od-btn od-btn--sm pb-prev" type="button" :disabled="page === 1" @click="turn(page - 1)">上一页</button>
        <button class="od-btn od-btn--sm pb-next" type="button" :disabled="page === pages" @click="turn(page + 1)">下一页</button>
      </nav>
      <p v-else-if="!loading && !errorText" class="pb-empty">没有匹配的任务</p>
      <div v-if="sheet.length" :key="page" class="pb-matrix">
        <div class="pb-banks">
          <div v-for="block in patchCables.blocks" :key="block.bank.key" class="pb-slot" :style="{height: block.slot+'px'}">
            <div class="pb-bank" :class="{ 'is-open': opened.has(block.bank.key) }"
              :style="{height: block.height+'px', '--fold': block.progress}">
              <button type="button" class="pb-open" :aria-expanded="opened.has(block.bank.key)"
                @mouseenter="tracedJack = block.bank.key" @mouseleave="tracedJack = null"
                @focus="tracedJack = block.bank.key" @blur="tracedJack = null"
                @click="expandBank(block.bank.key)">
                <span class="pb-caret" aria-hidden="true">›</span>
                <span><strong>{{ block.bank.name }}</strong><small>{{ block.bank.rows.length }} 个接口 · {{ new Set(block.bank.rows.map(r => r.provider)).size }} 个目标</small></span>
              </button>
              <div class="pb-ports">
                <button v-for="(row,j) in block.bank.rows" :key="row.id" type="button" class="pb-port"
                  :style="{height: block.pitch+'px', color: patchCables.cables[block.first+j].color}"
                  :class="{ 'is-picked': activeJack === row.id }"
                  :aria-label="row.task+' → '+row.provider" :title="[row.task, row.model, row.provider, row.path].filter(Boolean).join(' · ')"
                  @mouseenter="tracedJack = row.id" @mouseleave="tracedJack = null"
                  @focus="tracedJack = row.id" @blur="tracedJack = null"
                  @click="opened.has(block.bank.key) ? revealRoute($event, row.id) : expandBank(block.bank.key, true)">
                  <span class="pb-port-info" aria-hidden="true">
                    <strong class="truncate">{{ row.task }}</strong>
                    <small class="mono truncate">{{ stateLabel(row.state) }} · {{ row.model }} · {{ row.provider }}</small>
                  </span>
                  <i class="pb-socket" />
                </button>
              </div>
            </div>
          </div>
        </div>
        <svg
          class="pb-cables"
          :viewBox="`0 0 220 ${patchCables.height}`"
          :style="{ height: `${patchCables.height}px` }"
          preserveAspectRatio="none"
        >
          <!-- Layer 1: Chassis drop-shadow strand for real height off the panel -->
          <path
            v-for="c in patchCables.sortedCables"
            :key="`sh-${c.key}`"
            class="pb-cable-shadow"
            :d="c.d"
            fill="none"
            transform="translate(0, 2.5)"
            :stroke="isLight ? 'rgba(15, 23, 42, 0.12)' : 'rgba(0, 0, 0, 0.34)'"
            :stroke-width="cableFocus ? (c.lit ? 4.4 : 1.8) : 3.1"
            :stroke-opacity="cableFocus ? (c.lit ? 0.92 : 0.04) : 0.65"
            stroke-linecap="round"
          />
          <!-- Layer 2: Insulated braided silicone jacket -->
          <path
            v-for="c in patchCables.sortedCables"
            :key="c.key"
            class="pb-cable-jacket"
            :d="c.d"
            fill="none"
            :stroke="c.color"
            :stroke-width="cableFocus ? (c.lit ? 2.6 : 1) : 1.75"
            :stroke-opacity="cableFocus ? (c.lit ? 0.98 : 0.06) : 0.68"
            stroke-linecap="round"
          />
          <!-- Layer 3: Inner specular core highlight sheen (omitted on dimmed 0.06 wires) -->
          <path
            v-for="c in patchCables.sortedCables.filter((x) => !cableFocus || x.lit)"
            :key="`hl-${c.key}`"
            class="pb-cable-sheen"
            :d="c.d"
            fill="none"
            :stroke="isLight ? 'rgba(255, 255, 255, 0.56)' : 'rgba(255, 255, 255, 0.36)'"
            stroke-width="0.7"
            :stroke-opacity="cableFocus ? 0.72 : 0.34"
            stroke-linecap="round"
          />
          <!-- Zero-JS directional signal-flow comet beads via SVG <animateMotion> -->
          <template v-if="!reducedMotion">
            <g
              v-for="(c, idx) in patchCables.sortedCables.filter((x) => (cableFocus && x.lit) || x.fault || x.warn)"
              :key="`bead-${c.key}`"
              class="pb-signal-bead"
              :class="{ 'is-urgent': c.fault || c.warn }"
            >
              <circle r="5.5" :fill="c.color" opacity="0.32">
                <animateMotion
                  :path="c.d"
                  :dur="c.fault || c.warn ? '1.15s' : '2.1s'"
                  :begin="`${-((idx * 0.37) % 2.1)}s`"
                  repeatCount="indefinite"
                />
              </circle>
              <circle r="2.6" :fill="c.fault || c.warn ? '#FFF3E8' : '#FFFFFF'" opacity="0.96">
                <animateMotion
                  :path="c.d"
                  :dur="c.fault || c.warn ? '1.15s' : '2.1s'"
                  :begin="`${-((idx * 0.37) % 2.1)}s`"
                  repeatCount="indefinite"
                />
              </circle>
            </g>
          </template>
        </svg>

        <div class="pb-col pb-outputs" :style="{ height: patchCables.height + 'px' }">
          <button
            v-for="p in sheetProviders"
            :key="p.id"
            type="button"
            class="pb-jack is-right"
            @mouseenter="tracedJack = p.id"
            @mouseleave="tracedJack = null"
            @focus="($event.target as HTMLElement).matches(':focus-visible') && (tracedJack = p.id)"
            @blur="tracedJack = null"
            :class="{ 'is-active': activeJack === p.id, 'is-fault': p.fault, 'is-warn': !p.fault && p.warn }"
            @click="selectProvider(p.id)"
          >
            <span class="pb-socket" :style="{ borderColor: p.fault ? FAULT_COLOR : p.warn ? WARN_COLOR : p.color }" />
            <span class="pb-jack-copy">
              <strong class="mono truncate">{{ p.id }}</strong>
              <small class="mono">{{ p.count }} 个接口</small>
            </span>
          </button>
        </div>
      </div>

      <!-- Provider filters below the compact mobile banks. -->
      <div v-if="providerJacks.length" class="pb-chips">
        <button
          type="button"
          class="pb-chip mono"
          :class="{ 'is-active': !activeJack }"
          @click="selectProvider(null)"
        >全部 ({{ allRoutes.length }})</button>
        <button
          v-for="p in providerJacks"
          :key="p.id"
          type="button"
          class="pb-chip mono"
          :class="{ 'is-active': activeJack === p.id }"
          @click="selectProvider(p.id)"
        >
          <i :style="{ background: p.fault ? FAULT_COLOR : p.warn ? WARN_COLOR : p.color }" />
          <span class="truncate">{{ p.id }}</span>
          <b>{{ p.count }}</b>
        </button>
      </div>
      </div>
      </Transition>
    </section>

    <section v-if="filteredRows.length" class="pb-ledger" aria-label="模型分工列表">
      <header class="pb-ledger-head">
        <strong>路由明细</strong>
        <span class="mono">{{ visibleLedger.length }} 条</span>
        <button v-if="pages > 1" type="button" class="od-btn od-btn--sm pb-all" :aria-pressed="fullList" @click="fullList = !fullList">
          {{ fullList ? '仅看当前页' : '查看全部 ' + filteredRows.length + ' 条' }}
        </button>
      </header>
      <table class="pb-table">
        <thead>
          <tr><th>分组</th><th>任务</th><th>模型</th><th>提供商</th><th>状态</th></tr>
        </thead>
        <tbody>
          <tr v-for="r in visibleLedger" :key="r.id" class="pb-row" :class="{ 'is-selected': activeJack === r.id }" @click="revealRoute($event, r.id)">
            <td><button class="pb-task" type="button" @click.stop="expandBank(r.moduleId, true); revealRoute($event, r.id)">{{ r.group }}</button></td>
            <td><button class="pb-task" type="button" @click.stop="revealRoute($event, r.id)">{{ r.task }}</button></td>
            <td class="mono">{{ r.model }}</td>
            <td>
              <button type="button" class="pb-copy mono" @click.stop="copyText(r.provider)">
                <Check class="motion-check motion-ok" v-if="copied === r.provider" :size="11" /><Copy v-else :size="11" />
                <span class="truncate">{{ r.provider }}</span>
              </button>
            </td>
            <td>
              <div class="pb-status-cell">
                <span class="pb-status" :class="{ 'is-fault': r.fault, 'is-warn': !r.fault && r.warn }">
                  <StatusLed :state="r.fault ? 'err' : r.warn ? 'warn' : r.state === 'direct' ? 'live' : 'ok'" :size="6" />
                  {{ stateLabel(r.state) }}
                </span>
                <button
                  v-if="r.fault || r.warn"
                  type="button"
                  class="pb-jump-link"
                  :title="`前往服务商配置：${r.provider}`"
                  @click.stop="jumpToProvider(r.provider)"
                >
                  <span>配置</span>
                  <ArrowUpRight :size="11" />
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </section>
  </div>
</template>

<style scoped>
.pb-wrap { display: flex; flex-direction: column; gap: 14px; }
.pb-bay {
  position: relative;
  border-radius: 16px;
  border: 1px solid var(--border-strong);
  background: var(--bg-input);
  box-shadow: var(--specular-top), var(--shadow-card);
  color: var(--text-primary);
  padding: 14px 16px;
  overflow: hidden;
}
.pb-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; }
.pb-title { display: flex; align-items: center; gap: 8px; font-size: 12px; letter-spacing: 0.08em; color: var(--accent-cyan); }
.pb-sub { color: var(--text-muted); font-size: 11px; }
.pb-tools { display: flex; align-items: center; gap: 6px; }
.pb-search { display: inline-flex; align-items: center; gap: 5px; height: 28px; padding: 0 9px; border-radius: 8px; border: 1px solid var(--border-strong); background: var(--bg-surface); color: var(--text-muted); }
.pb-search input { width: clamp(110px, 22vw, 180px); border: 0; outline: 0; background: transparent; color: var(--text-primary); font-size: 12px; }
.pb-refresh { width: 28px; height: 28px; display: inline-flex; align-items: center; justify-content: center; border-radius: 8px; border: 1px solid var(--border-strong); background: var(--bg-surface); color: var(--text-secondary); }
.pb-err { color: var(--status-err); font-size: 12px; margin: 0 0 8px; }

.pb-quick-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  padding: 9px 12px;
  margin-bottom: 12px;
  border-radius: 10px;
  border: 1px solid color-mix(in srgb, var(--accent-indigo) 38%, transparent);
  background: var(--bg-surface);
  box-shadow: var(--shadow-card);
}
.pb-quick-info {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
  min-width: 0;
  color: var(--accent-indigo);
  font-size: 12.5px;
}
.pb-quick-info strong { color: var(--text-primary); }
.pb-quick-path { font-size: 11px; color: var(--text-muted); }
.pb-quick-controls,
.pb-quick-readonly {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.pb-quick-readonly span { font-size: 11.5px; color: var(--text-muted); }
.pb-quick-sel {
  width: auto;
  min-width: 190px;
  max-width: 300px;
  height: 30px;
  font-size: 12px;
}
.pb-edit-dot {
  color: var(--accent-indigo);
  font-weight: 600;
}
.pb-row { cursor: pointer; }
.pb-task { padding: 0; border: 0; background: transparent; font: inherit; font-weight: 700; color: inherit; cursor: pointer; text-align: left; overflow-wrap: anywhere; }
.pb-row:hover td { background: var(--bg-hover); }
.pb-row.is-selected td { background: var(--bg-active); }

.pb-matrix {
  display: grid;
  grid-template-columns: minmax(158px, .78fr) clamp(120px, 27vw, 430px) minmax(160px, 1.1fr);
  align-items: start;
  padding-block: 4px;
}
.pb-col { display: flex; flex-direction: column; gap: 6px; }
.pb-jack {
  height: 38px;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 10px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-primary);
  text-align: left;
  transition: border-color 140ms ease, background-color 140ms ease, transform 160ms var(--spring-snappy), box-shadow 180ms var(--ease-out);
}
.pb-jack:hover {
  border-color: var(--border-strong);
  transform: translateY(-1px);
  box-shadow: var(--shadow-card);
}
.pb-jack:active { transform: translateY(0) scale(0.985); }
.pb-banks { display: grid; gap: 12px; min-width: 0; }
.pb-slot { display: flex; align-items: center; min-width: 0; }
.pb-bank { width: 100%; min-width: 0; display: flex; background: var(--bg-surface); border-radius: 13px; box-shadow: inset 0 0 0 1px var(--border-subtle); }
.pb-open, .pb-port { border: 0; background: none; display: flex; align-items: center; color: inherit; }
.pb-open { flex: 1; min-width: 0; padding: 12px; text-align: left; gap: 12px; border-radius: 13px 0 0 13px; transition: background-color 180ms var(--ease-out); }
.pb-open:hover, .pb-port:hover { background-color: var(--bg-hover); }
.pb-open svg { flex-shrink: 0; color: var(--accent-indigo); }
.pb-open span { min-width: 0; }
.pb-open strong { font-size: 14px; display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.pb-open small { display: block; font-size: 11px; margin-top: 5px; color: var(--text-muted); }
.pb-ports { display: flex; flex-direction: column; justify-content: center; border-left: 1px solid var(--border-subtle); }
.pb-port { width: 34px; padding: 0; justify-content: center; position: relative; border-radius: 8px; }
.pb-port i { border-color: currentColor; transition: transform 220ms var(--spring-smooth), background-color 180ms ease; }
.pb-port:hover i, .pb-port:focus-visible i, .pb-port.is-picked i { transform: scale(1.25); background: currentColor; }
.pb-port::after { content: ""; position: absolute; right: 0; width: 12px; height: 1.5px; background: currentColor; opacity: .58; }
.pb-bank { position: relative; overflow: hidden; }
.pb-bank.is-open { box-shadow: inset 0 0 0 1px var(--accent-indigo); }
.pb-open { position: absolute; inset: 0 34px auto 0; height: calc(100% - (100% - 54px) * var(--fold)); gap: 9px; }
.pb-caret { display: inline-block; color: var(--accent-indigo); font: 24px/1 sans-serif; transform: rotate(calc(var(--fold) * 90deg)); }
.pb-ports { position: absolute; top: calc(6px + 48px * var(--fold)); right: 0; width: calc(34px + (100% - 34px) * var(--fold)); border: 0; }
.pb-port { width: 100%; justify-content: flex-end; padding-right: 12px; }
.pb-port-info { position: absolute; left: 16px; right: 32px; min-width: 0; pointer-events: none; overflow: hidden; text-align: left; opacity: clamp(0, calc(2 * var(--fold) - 1), 1); color: var(--text-primary); }
.pb-port-info strong, .pb-port-info small { display: block; font-size: 12px; }
.pb-port-info small { color: var(--text-muted); font-size: 10.5px; margin-top: 3px; }
.pb-port.is-picked { background: var(--bg-active); }
.pb-jack.is-active { border-color: var(--accent-indigo); background: var(--bg-active); }
.pb-jack.is-fault { border-color: var(--status-err); }
.pb-jack.is-warn { border-color: color-mix(in srgb, var(--status-warn) 55%, var(--border-strong)); }
.pb-jack:focus-visible,
.pb-open:focus-visible,
.pb-port:focus-visible,
.pb-chip:focus-visible,
.pb-task:focus-visible {
  outline: 2px solid var(--border-focus);
  outline-offset: -2px;
}
.pb-jack-copy { display: flex; flex-direction: column; min-width: 0; line-height: 1.25; gap: 1px; }
.pb-jack-copy strong { font-size: 11.5px; color: var(--text-primary); }
.pb-jack-copy small { font-size: 11px; color: var(--text-muted); }
.pb-socket {
  width: 10px;
  height: 10px;
  border-radius: 50%;
  flex-shrink: 0;
  border: 2px solid var(--accent-cyan);
  background: var(--bg-input);
  transition: box-shadow 180ms cubic-bezier(0.2, 0, 0, 1), transform 180ms cubic-bezier(0.2, 0, 0, 1), background-color 160ms ease;
}
.pb-jack:hover .pb-socket,
.pb-jack.is-active .pb-socket,
.pb-port:hover .pb-socket,
.pb-port.is-picked .pb-socket {
  box-shadow: 0 0 0 3px color-mix(in srgb, currentColor 22%, transparent);
}
.pb-socket.is-fault { border-color: var(--status-err); }
.pb-cables { width: 100%; display: block; pointer-events: none; }
.pb-cable-shadow,
.pb-cable-jacket,
.pb-cable-sheen,
.pb-signal-bead {
  pointer-events: none;
}
.pb-signal-bead.is-urgent {
  animation: pb-urgent-flicker 0.9s ease-in-out infinite;
}
@keyframes pb-urgent-flicker {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.55; }
}

.pb-chips {
  display: none;
  flex-wrap: wrap;
  gap: 6px;
}
.pb-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  padding: 4px 9px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-secondary);
  font-size: 11px;
}
.pb-chip i { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }
.pb-chip b { color: var(--text-muted); }
.pb-chip.is-active { border-color: var(--accent-indigo); background: var(--bg-active); color: var(--text-primary); }

.pb-ledger {
  border-radius: 14px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  box-shadow: var(--shadow-card);
  overflow: clip;
}
.pb-pages, .pb-ledger-head { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; font-size: 12px; }
.pb-pages { padding: 0 0 10px; color: var(--text-secondary); }
.pb-range { margin-left: auto; }
.pb-clear { max-width: 100%; min-width: 0; }
.pb-ledger-head { padding: 12px 14px; }
.pb-ledger-head .mono { color: var(--text-muted); }
.pb-all { margin-left: auto; }
.pb-outputs { display: grid; grid-auto-rows: 1fr; gap: 0; align-items: center; }
.pb-col, .pb-jack { min-width: 0; }
.pb-outputs .pb-jack { width: 100%; }
.pb-table td { overflow-wrap: anywhere; }
.pb-clipboard { margin: auto; width: min(420px, 92vw); padding: 20px; border: 1px solid var(--border-strong); border-radius: 16px; color: var(--text-primary); background: var(--bg-surface); }
.pb-clipboard::backdrop { background: rgb(8 14 28 / 34%); }
.pb-clipboard input { width: 100%; margin: 14px 0; user-select: text; }
.pb-table .pb-copy { max-width: 100%; }
@media (prefers-reduced-motion: no-preference) {
  .pb-matrix { animation: patch-arrive 160ms var(--ease-out); }
  .pb-cables path { transition: stroke-opacity 180ms cubic-bezier(0.2, 0, 0, 1), stroke-width 180ms cubic-bezier(0.2, 0, 0, 1); }
}
@keyframes patch-arrive { from { opacity: 0; } }
.pb-table { table-layout: fixed; width: 100%; border-collapse: separate; border-spacing: 0; font-size: 12px; }
.pb-table th, .pb-table td { text-align: left; padding: 9px 12px; border-bottom: 1px solid var(--border-subtle); white-space: normal; }
.pb-table th {
  position: sticky;
  top: 0;
  z-index: 3;
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 600;
  color: var(--text-muted);
  background: var(--bg-elevated);
  border-bottom: 1px solid var(--border-strong);
  box-shadow: 0 1px 0 var(--border-subtle);
}
.pb-table tbody tr:last-child td { border-bottom: 0; }
.pb-copy { display: inline-flex; align-items: center; gap: 4px; max-width: 240px; padding: 2px 7px; border-radius: 6px; border: 1px solid var(--border-subtle); background: var(--bg-input); color: var(--text-secondary); font-size: 11px; }
.pb-status-cell { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.pb-status { display: inline-flex; align-items: center; gap: 6px; font-size: 11.5px; color: var(--text-secondary); }
.pb-status.is-fault { color: var(--status-err); font-weight: 560; }
.pb-status.is-warn { color: var(--status-warn); font-weight: 560; }
.pb-jump-link {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 1px 6px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--accent-indigo) 32%, var(--border-subtle));
  background: color-mix(in srgb, var(--accent-indigo) 8%, transparent);
  color: var(--accent-indigo);
  font-size: 11px;
  line-height: 1.4;
  transition: background-color 140ms ease, border-color 140ms ease;
}
.pb-jump-link:hover {
  background: color-mix(in srgb, var(--accent-indigo) 16%, transparent);
  border-color: var(--accent-indigo);
}
.pb-jump-link:focus-visible { outline: 2px solid var(--border-focus); outline-offset: 1px; }
.pb-jump-btn { color: var(--accent-indigo); border-color: color-mix(in srgb, var(--accent-indigo) 34%, var(--border-subtle)); }
.pb-cable-pulse {
  stroke-width: 3;
  stroke-opacity: 0;
  stroke-dasharray: 24 240;
  pointer-events: none;
}
@media (prefers-reduced-motion: no-preference) {
  .pb-cable-pulse {
    stroke-opacity: 0.72;
    animation: pb-pulse-flow 2.8s linear infinite;
  }
}
@keyframes pb-pulse-flow {
  from { stroke-dashoffset: 264; }
  to { stroke-dashoffset: 0; }
}
.is-spinning { animation: pb-spin 0.8s linear infinite; }
@keyframes pb-spin { to { transform: rotate(360deg); } }

@media (min-width: 721px) and (max-width: 960px) {
  .pb-matrix {
    grid-template-columns: minmax(148px, 0.92fr) clamp(64px, 16vw, 180px) minmax(148px, 1fr);
  }
  .pb-open { padding: 10px 9px; gap: 7px; }
  .pb-open strong { font-size: 13px; }
  .pb-jack { padding: 4px 8px; gap: 6px; }
}

@media (max-width: 720px) {
  .pb-matrix { display: block; }
  .pb-matrix .pb-cables, .pb-matrix .pb-outputs { display: none; }
  .pb-matrix .pb-slot { height: auto !important; }
  .pb-matrix .pb-port-info small { font-size: 11px; }
  .pb-chips { display: flex; }
  .pb-table, .pb-table tbody { display: block; }
  .pb-table thead { position: absolute; clip-path: inset(100%); width: 1px; height: 1px; overflow: hidden; }
  .pb-table .pb-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; padding: 10px; border-top: 1px solid var(--border-subtle); }
  .pb-table .pb-row td { min-width: 0; border: 0; padding: 3px; grid-column: 1 / -1; }
  .pb-table .pb-row td:first-child { color: var(--text-muted); grid-column: 1; }
  .pb-table .pb-row td:last-child { grid-column: 2; grid-row: 1; }
  .pb-table .pb-row td:nth-child(3)::before { content: '模型　'; color: var(--text-muted); }
  .pb-pages { gap: 5px; }
}
</style>

<style scoped>
.pb-fold {display:grid;grid-template-rows:1fr}
.pb-fold>div {min-height:0}
.pb-bar-enter-active,.pb-bar-leave-active {overflow:hidden;transition:grid-template-rows 220ms var(--spring-smooth),opacity 150ms}
.pb-bar-enter-from,.pb-bar-leave-to {grid-template-rows:0fr;opacity:0}
.pb-diag {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 6px 12px;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  font-size: 11.5px;
  color: var(--text-secondary);
}
.pb-diag-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--text-muted);
}
.pb-diag.is-ok .pb-diag-dot { background: #3dd68c; }
.pb-diag.is-warn .pb-diag-dot { background: #f5a524; }
.pb-diag.is-warn { border-color: rgba(245, 165, 36, 0.35); }
.pb-diag-title { color: var(--text-primary); font-weight: 600; }
.pb-diag-detail { color: var(--text-muted); font-size: 10.5px; min-width: 0; flex: 1; }
</style>
