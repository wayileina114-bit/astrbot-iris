<script setup lang="ts">
import { useDelayedLoading, useReceipt } from '../../../../dashboard/src/utils/livingMotion';
import { Check as ReceiptCheck } from '@lucide/vue';
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  Cpu,
  Database,
  Mic,
  Palette,
  RefreshCw,
  RotateCcw,
  Save,
  Shield,
  SlidersHorizontal,
  Sparkles,
  Users,
  Video,
  Zap,
} from '@lucide/vue';
import type { PluginBridge } from '@shared/bridge';
import {
  acknowledgePendingWrite,
  classifySettingsSaveError,
  classifySettingsSaveResponse,
  clearPendingWrite,
  clearPersistedFieldDraft,
  clearPersistedSettingsScope,
  getPersistedSectionDrafts,
  getSectionPendingWrites,
  reconcilePendingWrite,
  setPendingWrite,
  setPersistedFieldDraft,
  type SettingsSaveOutcome,
} from '@shared/settingsOutcome';
import type { AccentTone, ScreenId, SettingsField, SettingsSnapshot } from '@shared/types';
import PanelCard from '@shared/components/PanelCard.vue';
import OdSelect from '@shared/components/OdSelect.vue';
import SquircleIcon from '@shared/components/SquircleIcon.vue';
import MemoryMaintenancePanel from './panels/MemoryMaintenancePanel.vue';
import QzoneDraftsPanel from './panels/QzoneDraftsPanel.vue';
import MemeBrowsePanel from './panels/MemeBrowsePanel.vue';
import MemeJobsPanel from './panels/MemeJobsPanel.vue';

const props = defineProps<{
  screen: ScreenId;
  initialSubtab?: string;
  bridge: PluginBridge | null;
  bridgeReady: boolean;
  refreshNonce: number;
  scopeKey?: string;
}>();

const emit = defineEmits<{
  saved: [];
  toast: [tone: 'ok' | 'warn' | 'err', text: string];
}>();

const SECTION_MAP: Record<string, string> = {
  memory: 'memory',
  drawing: 'drawing',
  media: 'media',
  qzone: 'qzone',
  'meme-library': 'memes',
  groups: 'groups',
};

const SUBTABS: Record<string, Array<{ id: string; label: string }>> = {
  memory: [
    { id: 'settings', label: '记忆与自主设置' },
    { id: 'maintenance', label: '记录修订与索引' },
  ],
  qzone: [
    { id: 'settings', label: '空间配置' },
    { id: 'drafts', label: '草稿审校' },
  ],
  'meme-library': [
    { id: 'browse', label: '图库浏览' },
    { id: 'jobs', label: '语义作业' },
    { id: 'settings', label: '感知设置' },
  ],
};

interface GroupRule {
  id: string;
  title: string;
  desc: string;
  tone: AccentTone;
  icon: any;
  match: (p: string) => boolean;
}

const GROUP_RULES: Record<string, GroupRule[]> = {
  memory: [
    { id: 'core', title: '能力总开关', desc: '控制长期记忆与陪伴主链是否启用', tone: 'cobalt', icon: Shield, match: (p) => p.startsWith('capability_activation.') },
    { id: 'summary', title: '记忆整理与摘要', desc: '配置私聊、群聊与通用的记忆整理模型', tone: 'indigo', icon: Database, match: (p) => p.startsWith('memory.memory_summary.') },
    { id: 'retrieval', title: '检索与向量召回', desc: '控制向量检索开关及嵌入、重排模型', tone: 'cyan', icon: Cpu, match: (p) => p.startsWith('memory.retrieval.') },
    { id: 'proactive', title: '自主思考与猫猫日常', desc: '自主唤醒、主动搭话与自由安排的日常生活', tone: 'emerald', icon: Zap, match: (p) => p.startsWith('proactive.') },
  ],
  drawing: [
    { id: 'core', title: '总开关与提示词优化', desc: '控制绘图开关及提示词优化模型', tone: 'pink', icon: Palette, match: (p) => p.startsWith('capability_activation.') || p.startsWith('drawing.optimizer_config.') },
    { id: 'router', title: '路由节点顺序', desc: '指定普通画图与自拍使用的节点链顺序', tone: 'violet', icon: SlidersHorizontal, match: (p) => p.startsWith('drawing.router_config.') },
    { id: 'providers', title: '各节点生图模型', desc: '按节点调整默认使用的生图模型标识', tone: 'amber', icon: Cpu, match: (p) => p.startsWith('drawing.providers.') },
  ],
  media: [
    { id: 'video', title: '视频理解', desc: '视频识别开关、解析模式、模型与抽帧策略', tone: 'cyan', icon: Video, match: (p) => p === 'capability_activation.video' || p.startsWith('video.') },
    { id: 'voice', title: '语音合成', desc: '语音能力开关与猫猫语音合成模型', tone: 'violet', icon: Mic, match: (p) => p === 'capability_activation.voice' || p.startsWith('voice.') },
  ],
  qzone: [
    { id: 'publish', title: '能力与定时发布', desc: 'QQ 空间总开关与定时写说说策略', tone: 'amber', icon: Sparkles, match: (p) => p.startsWith('capability_activation.') || p.startsWith('qzone.life_publish.') },
    { id: 'llm', title: '内容与互动模型', desc: '写说说、巡检评论与回复所使用的模型', tone: 'cobalt', icon: Cpu, match: (p) => p.startsWith('qzone.llm.') },
  ],
  memes: [
    { id: 'core', title: '能力总开关', desc: '控制表情图库能力是否启用', tone: 'rose', icon: Shield, match: (p) => p.startsWith('capability_activation.') },
    { id: 'semantic', title: '语义索引与向量', desc: '配置表情识图与语义向量检索模型', tone: 'indigo', icon: Database, match: (p) => p.startsWith('expression.meme.semantic.') },
    { id: 'awareness', title: '表情感知', desc: '聊天上下文中的表情发送感知与决策模型', tone: 'pink', icon: Sparkles, match: (p) => p.startsWith('expression.meme.generation.') },
  ],
  groups: [
    { id: 'signin', title: '群打卡', desc: '每日群打卡能力、成功提示与汇总播报时间', tone: 'emerald', icon: Users, match: (p) => p === 'capability_activation.group_signin' || p.startsWith('group_signin.') },
    { id: 'tools', title: '群互动与实用工具', desc: '点赞、戳一戳、搜索、Pixiv 与链接解析开关', tone: 'cobalt', icon: SlidersHorizontal, match: (p) => p.startsWith('capability_activation.') },
  ],
};

const tabs = computed(() => SUBTABS[props.screen] || []);
const activeSubtab = ref(
  props.initialSubtab
  || (props.screen === 'meme-library' ? 'browse' : 'settings'),
);

const snapshot = ref<SettingsSnapshot | null>(null);
const draft = ref<Record<string, any>>({});
const loading = ref(false);
const readError = ref(false);
let disposed = false;
const hasLoaded = ref(false);
const showProgress = useDelayedLoading(() => (loading.value || (!hasLoaded.value && props.bridgeReady)) && !snapshot.value);
const saving = ref(false);
const saved = useReceipt();
const outcomeNotice = ref('');
const outcomeTone = ref<'warn' | 'err'>('warn');
const submitLocked = ref(false);
const canAcknowledgePending = ref(false);
const lastOutcome = ref<SettingsSaveOutcome | null>(null);
const effectiveScope = computed(() => props.scopeKey || 'default');
let hydratingDraft = false;

const section = computed(() => SECTION_MAP[props.screen] || props.screen);

function fieldId(field: SettingsField): string {
  return String(field.path || field.key || '');
}

function baselineOf(field: SettingsField) {
  if (field.type === 'bool') return Boolean(field.value);
  if (field.type === 'int' || field.type === 'float') return field.value;
  return String(field.value ?? '');
}

function isSelectLike(field: SettingsField): boolean {
  return field.type === 'select' || field.type === 'provider';
}

function fieldChoices(field: SettingsField): Array<{ value: string; label: string }> {
  const raw = Array.isArray(field.choices)
    ? field.choices
    : Array.isArray(field.options)
      ? field.options.map((opt) => (typeof opt === 'object' && opt !== null ? opt : { value: String(opt), label: String(opt) }))
      : [];
  const list = raw.map((opt) => ({ value: String(opt.value ?? ''), label: String(opt.label ?? opt.value ?? '') }));
  const current = String(field.value ?? '');
  if (!list.some((o) => o.value === current)) {
    list.push({
      value: current,
      label: current
        ? (field.type === 'provider' ? `${current}（当前不可用）` : current)
        : '未设置',
    });
  }
  return list;
}

const groupedSections = computed(() => {
  const fields = snapshot.value?.fields || [];
  const rules = GROUP_RULES[section.value] || [];
  const buckets = new Map<string, { title: string; desc: string; tone: AccentTone; icon: any; fields: SettingsField[] }>();
  for (const r of rules) {
    buckets.set(r.id, { title: r.title, desc: r.desc, tone: r.tone, icon: r.icon, fields: [] });
  }
  const fallback = { title: '其他设置', desc: '', tone: 'slate' as AccentTone, icon: SlidersHorizontal, fields: [] as SettingsField[] };
  for (const f of fields) {
    const id = fieldId(f);
    const matched = rules.find((r) => r.match(id));
    if (matched) buckets.get(matched.id)!.fields.push(f);
    else fallback.fields.push(f);
  }
  const list = [...buckets.values()].filter((g) => g.fields.length > 0);
  if (fallback.fields.length > 0) list.push(fallback);
  return list;
});

function isDirty(field: SettingsField): boolean {
  const id = fieldId(field);
  if (!id) return false;
  if (field.type === 'bool') return Boolean(draft.value[id]) !== Boolean(field.value);
  if (field.type === 'int' || field.type === 'float') return draft.value[id] !== field.value;
  return String(draft.value[id] ?? '') !== String(field.value ?? '');
}

const changedFields = computed(() =>
  (snapshot.value?.fields || []).filter((f) => isDirty(f)),
);

function syncPendingStateFromLedger() {
  const pending = getSectionPendingWrites(effectiveScope.value, section.value);
  if (!pending.length) {
    submitLocked.value = false;
    canAcknowledgePending.value = false;
    if (lastOutcome.value !== 'save_failed') {
      outcomeNotice.value = '';
      lastOutcome.value = null;
    }
    return;
  }
  const hasLocking = pending.some(
    (rec) =>
      rec.outcomeKind !== 'conflict' ||
      rec.reconcileStatus === 'field_missing' ||
      rec.reconcileStatus === 'value_diverged',
  );
  submitLocked.value = hasLocking;
  outcomeTone.value = 'warn';
  outcomeNotice.value = Array.from(new Set(pending.map((rec) => rec.notice).filter(Boolean))).join('；');
  lastOutcome.value = pending[0].outcomeKind;
  canAcknowledgePending.value = pending.every((rec) => Boolean(rec.allowAcknowledge));
}

function syncDraftFromSnapshot(
  data: SettingsSnapshot,
  restorePersisted = true,
) {
  hydratingDraft = true;
  try {
    const map: Record<string, any> = {};
    for (const f of data.fields || []) {
      const id = fieldId(f);
      if (id) map[id] = baselineOf(f);
    }
    if (restorePersisted) {
      const persisted = getPersistedSectionDrafts(effectiveScope.value, section.value);
      for (const entry of persisted) {
        if (entry.fieldId in map) {
          map[entry.fieldId] = entry.value;
          if (entry.outcome === 'save_failed' && entry.notice && !outcomeNotice.value) {
            outcomeNotice.value = entry.notice;
            outcomeTone.value = 'err';
            lastOutcome.value = 'save_failed';
          }
        }
      }
    }
    draft.value = map;
  } finally {
    hydratingDraft = false;
  }
  syncPendingStateFromLedger();
}

function persistDirtySectionDrafts(meta?: {
  outcome?: SettingsSaveOutcome;
  notice?: string;
}) {
  if (!snapshot.value) return;
  const scope = effectiveScope.value;
  const sec = section.value;
  const rev = snapshot.value.revision;
  for (const f of snapshot.value.fields || []) {
    const id = fieldId(f);
    if (!id) continue;
    if (isDirty(f)) {
      setPersistedFieldDraft(scope, sec, id, rev, draft.value[id], meta);
    } else {
      // Clearing editable draft NEVER clears any active PendingWriteRecord.
      clearPersistedFieldDraft(scope, sec, id);
    }
  }
}

const refreshed = useReceipt();
const confirmReload = ref(false);
function clearConfirmReload() {
  if (confirmReload.value) confirmReload.value = false;
}
watch(
  draft,
  () => {
    clearConfirmReload();
    if (!hydratingDraft && snapshot.value) {
      persistDirtySectionDrafts(
        lastOutcome.value === 'save_failed'
          ? { outcome: 'save_failed', notice: outcomeNotice.value || undefined }
          : undefined,
      );
    }
  },
  { deep: true },
);

async function loadSettings(manual = false, preserveEditsOnVerify = false) {
  if (!props.bridge || !props.bridgeReady || loading.value || saving.value) return;
  if (changedFields.value.length && !manual && !preserveEditsOnVerify) return;
  if (manual && !preserveEditsOnVerify && changedFields.value.length && !confirmReload.value) {
    confirmReload.value = true;
    emit('toast', 'warn', '重读会放弃当前修改，请再次点击确认');
    return;
  }
  const discardingEdits =
    manual && !preserveEditsOnVerify && Boolean(snapshot.value) && changedFields.value.length > 0;
  confirmReload.value = false;
  const before = { ...draft.value };
  loading.value = true;
  try {
    const data = await props.bridge.apiGet<SettingsSnapshot>('page/settings', { section: section.value });
    if (disposed) return;
    if (data?.state === 'available' && Array.isArray(data.fields)) {
      readError.value = false;
      snapshot.value = data;
      // Reconcile EVERY active PendingWriteRecord in this section instead of blindly unlocking!
      const fieldsById = new Map<string, SettingsField>();
      for (const f of data.fields) {
        const id = fieldId(f);
        if (id) fieldsById.set(id, f);
      }
      const activePending = getSectionPendingWrites(effectiveScope.value, section.value);
      for (const rec of activePending) {
        const found = fieldsById.get(rec.fieldPath);
        const reconciled = reconcilePendingWrite(rec, {
          fieldFound: Boolean(found),
          currentValue: found ? baselineOf(found) : undefined,
          currentRevision: data.revision,
          appliedRevision: data.applied_revision ?? null,
          reloadState: typeof data.reload_state === 'string' ? data.reload_state : undefined,
        });
        if (reconciled.status === 'verified_match' && found && !discardingEdits) {
          const curDraft = draft.value[rec.fieldPath];
          if (curDraft === undefined || String(curDraft) === String(baselineOf(found))) {
            clearPersistedFieldDraft(effectiveScope.value, section.value, rec.fieldPath);
          }
        }
      }
      if (lastOutcome.value === 'save_failed') {
        outcomeNotice.value = '';
        lastOutcome.value = null;
      }
      if (manual) refreshed.confirm();
      if (discardingEdits) {
        for (const f of data.fields) {
          const id = fieldId(f);
          if (id) clearPersistedFieldDraft(effectiveScope.value, section.value, id);
        }
        syncDraftFromSnapshot(data, false);
      } else {
        const edits = Object.entries(draft.value).filter(([key, value]) => before[key] !== value);
        syncDraftFromSnapshot(data, true);
        for (const [key, value] of edits) if (key in draft.value) draft.value[key] = value;
        persistDirtySectionDrafts();
      }
      syncPendingStateFromLedger();
    } else {
      readError.value = true;
      emit('toast', 'warn', '无法读取此分组的配置');
    }
  } catch {
    if (disposed) return;
    readError.value = true;
    emit('toast', 'warn', '读取配置失败，请确认插件接口已就绪');
  } finally {
    loading.value = false;
    hasLoaded.value = true;
  }
}

function resetDraft() {
  if (!snapshot.value) return;
  // Reset editable input ONLY — NEVER clear PendingWriteRecord, submit lock, or pending warning!
  for (const f of snapshot.value.fields || []) {
    const id = fieldId(f);
    if (id) clearPersistedFieldDraft(effectiveScope.value, section.value, id);
  }
  if (lastOutcome.value === 'save_failed') {
    outcomeNotice.value = '';
    lastOutcome.value = null;
  }
  syncDraftFromSnapshot(snapshot.value, false);
  syncPendingStateFromLedger();
}

function acknowledgeSectionPending() {
  if (!canAcknowledgePending.value || saving.value || loading.value) return;
  const activePending = getSectionPendingWrites(effectiveScope.value, section.value);
  for (const rec of activePending) {
    if (rec.allowAcknowledge) {
      acknowledgePendingWrite(effectiveScope.value, section.value, rec.fieldPath);
    }
  }
  outcomeNotice.value = '';
  lastOutcome.value = null;
  syncPendingStateFromLedger();
}

async function save() {
  if (!props.bridge || !snapshot.value || !changedFields.value.length || saving.value || loading.value || submitLocked.value) return;
  const changes: Record<string, any> = {};
  for (const f of changedFields.value) {
    const id = fieldId(f);
    if (!id) continue;
    if (f.type === 'int' || f.type === 'float') {
      const rawVal = draft.value[id];
      if (rawVal === '' || rawVal === null || rawVal === undefined || !Number.isFinite(Number(rawVal))) {
        emit('toast', 'warn', `「${f.label}」请填写有效数值`);
        return;
      }
      const num = Number(rawVal);
      if (typeof f.min === 'number' && num < f.min) {
        emit('toast', 'warn', `「${f.label}」不能小于 ${f.min}`);
        return;
      }
      if (typeof f.max === 'number' && num > f.max) {
        emit('toast', 'warn', `「${f.label}」不能大于 ${f.max}`);
        return;
      }
      changes[id] = f.type === 'int' ? Math.round(num) : num;
    } else {
      changes[id] = f.type === 'bool' ? Boolean(draft.value[id]) : draft.value[id];
    }
  }
  saved.reset();
  outcomeNotice.value = '';
  const submitted = { ...draft.value };
  const scope = effectiveScope.value;
  saving.value = true;
  try {
    const res = await props.bridge.apiPost<SettingsSnapshot>('page/settings', {
      section: section.value,
      revision: snapshot.value.revision,
      changes,
    });
    if (disposed || scope !== effectiveScope.value) return;
    const classified = classifySettingsSaveResponse(res);
    lastOutcome.value = classified.outcome;
    emit('toast', classified.toastTone, classified.toastText);

    if (classified.outcome === 'saved' || classified.outcome === 'available') {
      submitLocked.value = false;
      canAcknowledgePending.value = false;
      outcomeNotice.value = '';
      for (const key of Object.keys(changes)) {
        clearPersistedFieldDraft(scope, section.value, key);
        clearPendingWrite(scope, section.value, key);
      }
      if (Array.isArray(res?.fields)) {
        snapshot.value = res;
        const edits = Object.entries(draft.value).filter(([key, value]) => submitted[key] !== value);
        syncDraftFromSnapshot(res, false);
        for (const [key, value] of edits) if (key in draft.value) draft.value[key] = value;
        persistDirtySectionDrafts();
      } else {
        void loadSettings(false, true);
      }
      saved.confirm();
      emit('saved');
    } else if (classified.outcome === 'save_failed') {
      outcomeNotice.value = classified.notice;
      outcomeTone.value = 'err';
      submitLocked.value = false;
      canAcknowledgePending.value = false;
      persistDirtySectionDrafts({
        outcome: 'save_failed',
        notice: classified.notice,
      });
    } else {
      const outcomeKind =
        classified.outcome === 'saved_reload_failed'
          ? 'saved_reload_failed'
          : classified.outcome === 'conflict'
            ? 'conflict'
            : classified.outcome === 'timeout'
              ? 'timeout'
              : 'unknown';
      for (const [key, val] of Object.entries(changes)) {
        setPendingWrite({
          scope,
          section: section.value,
          fieldPath: key,
          baselineRevision: snapshot.value.revision,
          submittedValue: val,
          outcomeKind,
          reloadUnconfirmed: outcomeKind === 'saved_reload_failed',
          notice: classified.notice,
        });
      }
      persistDirtySectionDrafts();
      syncPendingStateFromLedger();
    }
  } catch (err) {
    if (disposed || scope !== effectiveScope.value) return;
    const classified = classifySettingsSaveError(err);
    const outcomeKind = classified.outcome === 'timeout' ? 'timeout' : 'unknown';
    for (const [key, val] of Object.entries(changes)) {
      setPendingWrite({
        scope,
        section: section.value,
        fieldPath: key,
        baselineRevision: snapshot.value?.revision,
        submittedValue: val,
        outcomeKind,
        reloadUnconfirmed: false,
        notice: classified.notice,
      });
    }
    persistDirtySectionDrafts();
    syncPendingStateFromLedger();
    emit('toast', classified.toastTone, classified.toastText);
  } finally {
    saving.value = false;
  }
}

const SCOPE_RESET_EVENTS = ['iris:auth-changed', 'iris:session-reset'];
function onScopeReset() {
  clearPersistedSettingsScope(effectiveScope.value);
  outcomeNotice.value = '';
  submitLocked.value = false;
  canAcknowledgePending.value = false;
  lastOutcome.value = null;
}

onBeforeUnmount(() => {
  disposed = true;
  for (const name of SCOPE_RESET_EVENTS) {
    document.removeEventListener(name, onScopeReset);
  }
});

watch(() => props.initialSubtab, (tab) => {
  activeSubtab.value = tabs.value.find(t => t.id === tab)?.id ?? tabs.value[0]?.id ?? 'settings';
});
watch(activeSubtab, (tab) => {
  if (tab === 'settings' && !snapshot.value && props.bridgeReady) void loadSettings();
});
watch(() => props.refreshNonce, () => {
  if (activeSubtab.value !== 'settings') return;
  if (changedFields.value.length || saving.value) {
    emit('toast', 'warn', '已保留当前修改，如需放弃请使用重读');
    return;
  }
  void loadSettings();
});
watch(() => props.bridgeReady, (ready) => {
  if (ready && activeSubtab.value === 'settings') void loadSettings();
});

onMounted(() => {
  for (const name of SCOPE_RESET_EVENTS) {
    document.addEventListener(name, onScopeReset);
  }
  if (props.bridgeReady && activeSubtab.value === 'settings') void loadSettings();
});
</script>

<template>
  <div class="st-wrap">
    <div v-if="tabs.length" v-slide class="st-tabs" role="tablist">
      <button
        v-for="tab in tabs"
        :key="tab.id"
        type="button"
        class="st-tab"
        role="tab"
        :aria-selected="activeSubtab === tab.id"
        :class="{ 'is-active': activeSubtab === tab.id }"
        @click="activeSubtab = tab.id"
      >
        {{ tab.label }}
      </button>
    </div>

    <MemoryMaintenancePanel
      v-if="screen === 'memory' && activeSubtab === 'maintenance'"
      :bridge="bridge"
      :bridge-ready="bridgeReady"
      :refresh-nonce="refreshNonce"
      @toast="(t, m) => emit('toast', t, m)"
    />
    <QzoneDraftsPanel
      v-else-if="screen === 'qzone' && activeSubtab === 'drafts'"
      :bridge="bridge"
      :bridge-ready="bridgeReady"
      :refresh-nonce="refreshNonce"
      @toast="(t, m) => emit('toast', t, m)"
    />
    <MemeBrowsePanel
      v-else-if="screen === 'meme-library' && activeSubtab === 'browse'"
      :bridge="bridge"
      :bridge-ready="bridgeReady"
      :refresh-nonce="refreshNonce"
      @toast="(t, m) => emit('toast', t, m)"
    />
    <MemeJobsPanel
      v-else-if="screen === 'meme-library' && activeSubtab === 'jobs'"
      :bridge="bridge"
      :bridge-ready="bridgeReady"
      :refresh-nonce="refreshNonce"
      @toast="(t, m) => emit('toast', t, m)"
    />

    <form v-else class="st-form" @input.capture="clearConfirmReload" @change.capture="clearConfirmReload" @submit.prevent="save">
      <div v-if="showProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在读取设置" />
      <div class="st-toolbar">
        <span class="st-status" role="status" :class="{ 'is-dirty': readError || changedFields.length > 0 }"
              :data-state="readError ? 'error' : loading || !hasLoaded ? 'loading' : 'ready'">
          <template v-if="readError">{{ snapshot ? '无法读取配置，已保留上次读取内容' : '无法读取配置，请重试' }}</template>
          <template v-else>{{ !snapshot ? (loading || !hasLoaded ? (showProgress ? '正在读取设置' : '') : '配置未同步') : changedFields.length ? `有 ${changedFields.length} 项待保存修改（保存后自动重载插件）` : '已同步当前生效配置' }}</template>
        </span>
        <div class="st-toolbar-btns">
          <button type="button" class="od-btn od-btn--sm" :disabled="loading || saving" @click="loadSettings(true)">
            <ReceiptCheck v-if="!loading && refreshed.done.value" class="motion-check motion-ok" :size="13"/><RefreshCw v-else :size="13" :class="{ 'is-spinning': loading }" /><span>{{ confirmReload ? '放弃修改并重读' : '重读' }}</span>
          </button>
          <button type="button" class="od-btn od-btn--sm" :disabled="!changedFields.length || saving || loading" @click="resetDraft">
            <RotateCcw :size="13" /><span>撤销</span>
          </button>
          <button type="submit" class="od-btn od-btn--sm od-btn--primary" :disabled="!changedFields.length || saving || loading || submitLocked">
            <ReceiptCheck v-if="!saving && saved.done.value" class="motion-check" :size="13"/><Save v-else :class="{ 'is-spinning': saving }" :size="13" /><span>{{ saving ? '保存中…' : submitLocked ? '请先刷新核对' : saved.done.value ? '已保存' : '保存并重载' }}</span>
          </button>
        </div>
      </div>

      <div v-if="outcomeNotice" class="st-outcome-notice" :class="`is-${outcomeTone}`" role="alert">
        <span>{{ outcomeNotice }}</span>
        <div class="st-toolbar-btns">
          <button type="button" class="od-btn od-btn--sm" :disabled="loading || saving" @click="loadSettings(true, true)">
            {{ lastOutcome === 'conflict' ? '重新读取最新值' : '刷新核对' }}
          </button>
          <button v-if="canAcknowledgePending" type="button" class="od-btn od-btn--sm" :disabled="loading || saving" @click="acknowledgeSectionPending">
            确认已知晓并解锁
          </button>
        </div>
      </div>

      <Transition name="motion-settle">
      <div v-if="(!hasLoaded || loading) && !snapshot" key="st-loading" />
      <div v-else key="st-groups" class="st-groups">
      <PanelCard
        v-for="group in groupedSections"
        :key="group.title"
        :title="group.title"
        :subtitle="group.desc"
        flush
      >
        <template #icon>
          <SquircleIcon :tone="group.tone" size="xs" solid>
            <component :is="group.icon" />
          </SquircleIcon>
        </template>

        <div class="st-ledger">
          <div
            v-for="field in group.fields"
            :key="fieldId(field)"
            class="st-row"
            :class="{ 'is-textarea': field.type === 'textarea', 'is-dirty': isDirty(field) }"
          >
            <component
              :is="isSelectLike(field) ? 'span' : 'label'"
              :for="isSelectLike(field) ? undefined : `st-field-${fieldId(field)}`"
              class="st-field-text"
            >
              <strong>{{ field.label }}</strong>
              <small v-if="field.hint">{{ field.hint }}</small>
            </component>

            <span class="st-control">
              <input
                v-if="field.type === 'bool'"
                :id="`st-field-${fieldId(field)}`"
                v-model="draft[fieldId(field)]"
                type="checkbox"
                class="od-switch"
              />
              <OdSelect
                v-else-if="isSelectLike(field)"
                :aria-label="field.label"
                :model-value="String(draft[fieldId(field)] ?? '')"
                :options="fieldChoices(field).map((opt) => ({ label: opt.label, value: String(opt.value) }))"
                :title="String(draft[fieldId(field)] ?? '')"
                @update:model-value="(v) => { draft[fieldId(field)] = v; clearConfirmReload(); }"
              />
              <textarea
                v-else-if="field.type === 'textarea'"
                :id="`st-field-${fieldId(field)}`"
                v-model="draft[fieldId(field)]"
                class="od-textarea"
                rows="3"
                :placeholder="field.placeholder"
              />
              <input
                v-else-if="field.type === 'int' || field.type === 'float'"
                :id="`st-field-${fieldId(field)}`"
                v-model.number="draft[fieldId(field)]"
                class="od-input mono"
                type="number"
                :min="field.min"
                :max="field.max"
                :step="field.step ?? (field.type === 'int' ? 1 : 'any')"
              />
              <input
                v-else
                :id="`st-field-${fieldId(field)}`"
                v-model="draft[fieldId(field)]"
                class="od-input"
                type="text"
                :placeholder="field.placeholder"
                :title="String(draft[fieldId(field)] ?? '')"
              />
            </span>
          </div>
        </div>
      </PanelCard>
      </div>
      </Transition>
    </form>
  </div>
</template>

<style scoped>
.st-wrap {
  max-width: 1200px;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.st-tabs {
  display: inline-flex;
  gap: 4px;
  padding: 4px;
  border-radius: 11px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  box-shadow: var(--shadow-well);
  width: fit-content;
}
.st-tab {
  height: 30px;
  padding: 0 13px;
  border-radius: 8px;
  border: 0;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12.5px;
  font-weight: 500;
  transition: background-color 160ms var(--ease-out), color 150ms ease, box-shadow 200ms var(--ease-out), transform 140ms var(--spring-snappy);
}
.st-tab:hover:not(.is-active) {
  color: var(--text-primary);
  background: var(--bg-hover);
}
.st-tab:focus-visible {
  outline: 2px solid var(--border-focus);
  outline-offset: 1px;
}
.st-tab:active { transform: scale(0.96); }
.st-tab.is-active {
  background: var(--bg-surface);
  color: var(--text-primary);
  font-weight: 600;
  box-shadow: var(--shadow-card);
}
.st-form {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.st-toolbar {
  position: sticky;
  top: 0;
  z-index: 8;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 9px 14px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-strong);
  border-color: var(--border-strong);
  background: var(--bg-surface);
  box-shadow: var(--specular-top), var(--shadow-card);
}
:global([data-theme="light"]) .st-toolbar {
  background: #FAF9F7;
  border-color: rgba(20, 22, 28, 0.22);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.96), 0 8px 20px -12px rgba(20, 22, 28, 0.24);
}
.st-status {
  font-size: 12.5px;
  color: var(--text-secondary);
}
.st-status.is-dirty {
  color: var(--accent-gold);
  font-weight: 600;
}
.st-toolbar-btns {
  display: flex;
  gap: 7px;
}
/* iOS Inset-Grouped Ledger — zero card-inside-card toggle soup */
.st-ledger {
  display: flex;
  flex-direction: column;
}
.st-row {
  display: grid;
  grid-template-columns: minmax(0, 1.2fr) minmax(200px, 320px);
  align-items: center;
  gap: 16px;
  padding: 11px 16px;
  border-bottom: 1px solid var(--border-subtle);
  transition: background-color 120ms ease;
}
.st-row:last-child {
  border-bottom: 0;
}
.st-row:hover {
  background: var(--bg-hover);
}
.st-row.is-dirty {
  background: var(--accent-gold-soft);
  box-shadow: inset 3px 0 0 var(--accent-gold);
}
.st-row.is-textarea {
  grid-template-columns: 1fr;
  align-items: stretch;
  gap: 8px;
}
.st-control {
  display: flex;
  justify-content: flex-end;
  min-width: 0;
}
.st-row.is-textarea .st-control {
  justify-content: stretch;
}
.st-field-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.st-field-text strong {
  font-size: 13px;
  font-weight: 560;
  color: var(--text-primary);
}
.st-field-text small {
  font-size: 11.5px;
  color: var(--text-muted);
  line-height: 1.42;
}
@media (max-width: 680px) {
  .st-row {
    grid-template-columns: 1fr;
    gap: 8px;
  }
  .st-control {
    justify-content: flex-start;
  }
}

/* iOS-style tactile spring switch */
.od-switch {
  appearance: none;
  width: 40px;
  height: 22px;
  flex-shrink: 0;
  border-radius: 999px;
  background: var(--vial-track);
  border: 1px solid var(--border-strong);
  box-shadow: var(--shadow-well);
  position: relative;
  cursor: pointer;
  transition: background-color 200ms var(--ease-out), border-color 180ms ease, box-shadow 200ms var(--ease-out);
}
.od-switch::after {
  content: "";
  position: absolute;
  top: 2px;
  left: 2px;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: #ffffff;
  transition: transform 240ms cubic-bezier(0.2, 0, 0, 1), width 160ms var(--ease-out);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.24), 0 0 0 0.5px rgba(0, 0, 0, 0.06);
}
.od-switch:active::after {
  width: 19px;
}
.od-switch:checked {
  background: var(--accent-indigo);
  border-color: transparent;
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--accent-indigo) 18%, transparent);
}
.od-switch:checked::after {
  transform: translateX(18px);
}
.od-switch:focus-visible {
  outline: 2px solid var(--border-focus);
  outline-offset: 2px;
}
.od-switch:checked:active::after {
  transform: translateX(15px);
}

.is-spinning { animation: st-spin 0.8s linear infinite; }
@keyframes st-spin { to { transform: rotate(360deg); } }
.st-groups {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.st-outcome-notice {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid color-mix(in srgb, var(--status-warn) 44%, var(--border-strong));
  background: color-mix(in srgb, var(--status-warn) 10%, var(--bg-surface));
  color: var(--text-primary);
  font-size: 12.5px;
  line-height: 1.45;
}
.st-outcome-notice.is-err {
  border-color: color-mix(in srgb, var(--status-err) 46%, var(--border-strong));
  background: color-mix(in srgb, var(--status-err) 11%, var(--bg-surface));
}
</style>
