<script setup lang="ts">
import axios from "axios";
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { useDelayedLoading } from "@/utils/livingMotion";
import {
  ArrowUpRight,
  Compass,
  Quote,
  RotateCw,
  Sparkles,
  X,
} from "@lucide/vue";

const COMPANION_ROUTE = "/plugin-view/astrbot_plugin_cat_companion/companion";
const DESK_STATE_URL =
  "/api/v1/plugins/extensions/astrbot_plugin_cat_companion/page/desk/state";
const MRI_SNAPSHOT_URL =
  "/api/v1/plugins/extensions/astrbot_plugin_cat_companion/page/mri/snapshot";

const props = defineProps<{
  modelValue: boolean;
}>();

const emit = defineEmits<{
  "update:modelValue": [value: boolean];
  quoteToInput: [text: string];
}>();

const router = useRouter();

interface DeskNoteItem {
  id: string;
  kindLabel: string;
  title: string;
  excerpt: string;
  quoteText: string;
}

interface MriStarItem {
  id: string;
  kindLabel: string;
  label: string;
  snippet: string;
  weight: number;
}

interface MoodChip {
  label: string;
  pct: number;
}

const loading = ref(false);
const errorHint = ref("");
const hasLoaded = ref(false);
const showProgress = useDelayedLoading(() => loading.value && !hasLoaded.value);

const postureLabel = ref("");
const postureLine = ref("");
const skyLabel = ref("");
const localTime = ref("");
const moodChips = ref<MoodChip[]>([]);
const deskNotes = ref<DeskNoteItem[]>([]);
const mriStars = ref<MriStarItem[]>([]);

const KIND_LABELS: Record<string, string> = {
  note: "便签",
  dream: "梦境",
  postcard: "明信片",
  link: "剪报",
  reply: "回条",
  photo: "拍立得",
  music: "唱片",
  ritual: "仪式",
  memory: "记忆",
  obsession: "执念",
  aesthetic: "审美",
  taste: "审美",
  mood: "心境",
  diary: "手札",
};

const SKY_LABELS: Record<string, string> = {
  dawn: "破晓",
  morning: "晨间",
  day: "白昼",
  noon: "正午",
  afternoon: "午后",
  dusk: "暮光",
  twilight: "微光",
  evening: "入夜",
  night: "夜色",
  midnight: "深夜",
};

const hasAnyData = computed(
  () =>
    Boolean(postureLabel.value || postureLine.value) ||
    moodChips.value.length > 0 ||
    deskNotes.value.length > 0 ||
    mriStars.value.length > 0,
);

function str(value: unknown, limit = 160): string {
  if (typeof value !== "string") return "";
  return value.trim().slice(0, limit);
}

function unwrapPayload(raw: unknown): Record<string, unknown> | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const obj = raw as Record<string, unknown>;
  if (obj.status === "error" || obj.ok === false) return null;
  if (obj.data && typeof obj.data === "object" && !Array.isArray(obj.data)) {
    const inner = obj.data as Record<string, unknown>;
    if (inner.status === "error" || inner.ok === false) return null;
    return inner;
  }
  return obj;
}

function kindLabelOf(rawKind: unknown): string {
  const key = str(rawKind, 32).toLowerCase();
  if (!key) return "片段";
  return KIND_LABELS[key] || (/^[a-z0-9_-]+$/i.test(key) ? "星点" : key);
}

function normalizeUnitPct(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  // desk.mood values are strictly defined in [0.0, 1.0].
  return Math.max(0, Math.min(100, Math.round(value * 100)));
}

function parseDeskState(data: Record<string, unknown>) {
  const posture =
    data.cat_posture && typeof data.cat_posture === "object"
      ? (data.cat_posture as Record<string, unknown>)
      : null;
  postureLabel.value = posture ? str(posture.label, 32) : "";
  postureLine.value = posture ? str(posture.line, 120) : "";

  const skyRaw = str(data.sky_phase, 32).toLowerCase();
  skyLabel.value = SKY_LABELS[skyRaw] || str(data.sky_phase, 24);

  const clock =
    data.clock && typeof data.clock === "object"
      ? (data.clock as Record<string, unknown>)
      : null;
  localTime.value = clock ? str(clock.local_time, 16) : "";

  const moodObj =
    data.mood && typeof data.mood === "object"
      ? (data.mood as Record<string, unknown>)
      : null;
  if (moodObj) {
    const chips: MoodChip[] = [];
    for (const [key, label] of [
      ["warmth", "温暖"],
      ["energy", "活力"],
      ["curiosity", "好奇"],
    ] as const) {
      const pct = normalizeUnitPct(moodObj[key]);
      if (pct !== null) {
        chips.push({ label, pct });
      }
    }
    moodChips.value = chips;
  } else {
    moodChips.value = [];
  }

  const notes: DeskNoteItem[] = [];
  const rawItems = Array.isArray(data.items) ? data.items : [];
  for (let i = 0; i < rawItems.length && notes.length < 4; i += 1) {
    const row = rawItems[i];
    if (!row || typeof row !== "object") continue;
    const item = row as Record<string, unknown>;
    const title = str(item.title, 48);
    const body = str(item.body ?? item.text ?? item.content ?? item.summary, 140);
    if (!title && !body) continue;
    const kLabel = kindLabelOf(item.kind ?? item.type);
    const displayTitle = title || `${kLabel}摘录`;
    const quoteSource = title && body ? `${title}：${body}` : body || title;
    notes.push({
      id: str(item.id, 64) || `desk-${i}`,
      kindLabel: kLabel,
      title: displayTitle,
      excerpt: body,
      quoteText: `「${quoteSource.slice(0, 120)}」`,
    });
  }

  if (notes.length < 3 && Array.isArray(data.dream_cards)) {
    for (let i = 0; i < data.dream_cards.length && notes.length < 4; i += 1) {
      const row = data.dream_cards[i];
      if (!row || typeof row !== "object") continue;
      const dream = row as Record<string, unknown>;
      const title = str(dream.title, 48) || "REM 梦境";
      const narrative = str(dream.narrative, 140);
      if (!narrative) continue;
      notes.push({
        id: str(dream.dream_id, 64) || `dream-${i}`,
        kindLabel: "梦境",
        title,
        excerpt: narrative,
        quoteText: `「${title}：${narrative.slice(0, 110)}」`,
      });
    }
  }

  deskNotes.value = notes;
}

function parseMriSnapshot(data: Record<string, unknown>) {
  if (!postureLabel.value && data.cat_posture && typeof data.cat_posture === "object") {
    const posture = data.cat_posture as Record<string, unknown>;
    postureLabel.value = str(posture.label, 32);
    postureLine.value = str(posture.line, 120);
  }

  const rawNodes = Array.isArray(data.nodes) ? data.nodes : [];
  const candidates: MriStarItem[] = [];
  for (let i = 0; i < rawNodes.length; i += 1) {
    const row = rawNodes[i];
    if (!row || typeof row !== "object") continue;
    const node = row as Record<string, unknown>;
    const id = str(node.id, 64);
    const label = str(node.label, 48);
    if (!id || !label || id === "memory-self" || id === "mood-now") continue;
    const snippet = str(node.snippet, 100);
    const weight =
      typeof node.weight === "number" && Number.isFinite(node.weight)
        ? node.weight
        : 0.5;
    candidates.push({
      id,
      kindLabel: kindLabelOf(node.kind ?? node.type),
      label,
      snippet,
      weight,
    });
  }

  candidates.sort((a, b) => b.weight - a.weight);
  mriStars.value = candidates.slice(0, 5);
}

let fetchSeq = 0;
let fetchAbort: AbortController | null = null;
let isUnmounted = false;

function cancelCompanionFetch() {
  fetchSeq += 1;
  if (fetchAbort) {
    const ctrl = fetchAbort;
    fetchAbort = null;
    ctrl.abort();
  }
  loading.value = false;
}

async function fetchCompanionState() {
  if (isUnmounted) return;
  cancelCompanionFetch();
  const seq = fetchSeq;
  const controller = new AbortController();
  fetchAbort = controller;
  loading.value = true;
  errorHint.value = "";
  try {
    const [deskResult, mriResult] = await Promise.allSettled([
      axios.get(DESK_STATE_URL, { timeout: 6000, signal: controller.signal }),
      axios.get(MRI_SNAPSHOT_URL, { timeout: 6000, signal: controller.signal }),
    ]);

    if (isUnmounted || seq !== fetchSeq || controller.signal.aborted) {
      return;
    }

    let okCount = 0;
    if (deskResult.status === "fulfilled") {
      const payload = unwrapPayload(deskResult.value.data);
      if (payload) {
        parseDeskState(payload);
        okCount += 1;
      }
    }
    if (mriResult.status === "fulfilled") {
      const payload = unwrapPayload(mriResult.value.data);
      if (payload) {
        parseMriSnapshot(payload);
        okCount += 1;
      }
    }

    hasLoaded.value = true;
    if (okCount === 0) {
      errorHint.value = "暂时连不上伴生空间，请确认插件已启用并完成鉴权。";
    } else if (okCount === 1) {
      errorHint.value = "部分伴生状态同步失败，当前展示可能不是最新。";
    }
  } finally {
    if (fetchAbort === controller) {
      fetchAbort = null;
    }
    if (!isUnmounted && seq === fetchSeq) {
      loading.value = false;
    }
  }
}

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      void fetchCompanionState();
    } else {
      cancelCompanionFetch();
    }
  },
  { immediate: true },
);

onBeforeUnmount(() => {
  isUnmounted = true;
  cancelCompanionFetch();
});

function close() {
  emit("update:modelValue", false);
}

function quoteNote(note: DeskNoteItem) {
  emit("quoteToInput", note.quoteText);
}

function openCompanion(query?: Record<string, string>) {
  void router.push({
    path: COMPANION_ROUTE,
    ...(query ? { query } : {}),
  });
}
</script>

<template>
  <transition name="chat-panel">
    <aside
      v-if="modelValue"
      class="companion-sync-panel chat-side-panel"
      aria-label="伴生同频"
    >
      <header class="sync-header">
        <div class="sync-title-wrap">
          <Sparkles :size="15" class="sync-title-icon" aria-hidden="true" />
          <span class="sync-title">伴生同频</span>
          <span v-if="localTime" class="sync-clock">{{ localTime }}</span>
        </div>
        <div class="sync-header-actions">
          <button
            type="button"
            class="sync-icon-btn"
            title="刷新实时状态"
            aria-label="刷新实时状态"
            :disabled="loading"
            @click="fetchCompanionState"
          >
            <RotateCw
              :size="14"
              :class="{ 'is-spinning': loading }"
              aria-hidden="true"
            />
          </button>
          <button
            type="button"
            class="sync-icon-btn"
            title="收起伴生同频"
            aria-label="收起伴生同频"
            @click="close"
          >
            <X :size="16" aria-hidden="true" />
          </button>
        </div>
      </header>

      <div class="sync-body">
        <div v-if="showProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在同步伴生状态" />
        <Transition name="motion-settle">
          <div v-if="loading && !hasLoaded" key="loading" class="sync-content-stack" />

          <div v-else-if="errorHint && !hasAnyData" key="error" class="sync-state sync-state--muted">
            <p class="sync-empty-copy">{{ errorHint }}</p>
            <button
              type="button"
              class="sync-link-btn"
              @click="openCompanion()"
            >
              前往观星台
              <ArrowUpRight :size="13" aria-hidden="true" />
            </button>
          </div>

          <div v-else key="content" class="sync-content-stack">
            <div v-if="errorHint" class="sync-state sync-state--muted" role="status">
              <p class="sync-empty-copy">{{ errorHint }}</p>
            </div>
          <section
            v-if="postureLabel || postureLine || skyLabel || moodChips.length"
            class="sync-card"
          >
            <div class="sync-card-head">
              <span class="sync-eyebrow">此刻状态</span>
              <span v-if="skyLabel" class="sync-sky-pill">{{ skyLabel }}</span>
            </div>
            <div v-if="postureLabel" class="sync-posture-label">
              {{ postureLabel }}
            </div>
            <p v-if="postureLine" class="sync-posture-line">
              {{ postureLine }}
            </p>
            <div v-if="moodChips.length" class="sync-mood-row">
              <span
                v-for="chip in moodChips"
                :key="chip.label"
                class="sync-mood-chip"
                :title="`${chip.label} ${chip.pct}%`"
              >
                {{ chip.label }}
                <strong>{{ chip.pct }}%</strong>
              </span>
            </div>
          </section>

          <section class="sync-section">
            <div class="sync-section-head">
              <span class="sync-eyebrow">书桌近况</span>
              <button
                type="button"
                class="sync-link-btn"
                @click="openCompanion({ view: 'desk' })"
              >
                翻开书桌
                <ArrowUpRight :size="12" aria-hidden="true" />
              </button>
            </div>
            <div v-if="deskNotes.length" class="sync-list">
              <article
                v-for="note in deskNotes"
                :key="note.id"
                class="sync-note-card"
              >
                <div class="sync-note-top">
                  <span class="sync-kind-tag">{{ note.kindLabel }}</span>
                  <button
                    type="button"
                    class="sync-quote-btn"
                    title="引用到输入框"
                    @click="quoteNote(note)"
                  >
                    <Quote :size="11" aria-hidden="true" />
                    引用
                  </button>
                </div>
                <div class="sync-note-title">{{ note.title }}</div>
                <p v-if="note.excerpt" class="sync-note-excerpt">
                  {{ note.excerpt }}
                </p>
              </article>
            </div>
            <div v-else class="sync-section-empty">
              桌面上暂时安静，还没有新的便签或梦境卡片。
            </div>
          </section>

          <section class="sync-section">
            <div class="sync-section-head">
              <span class="sync-eyebrow">活跃星点</span>
              <button
                type="button"
                class="sync-link-btn"
                @click="openCompanion({ view: 'mri' })"
              >
                潜意识 MRI
                <ArrowUpRight :size="12" aria-hidden="true" />
              </button>
            </div>
            <div v-if="mriStars.length" class="sync-list">
              <button
                v-for="star in mriStars"
                :key="star.id"
                type="button"
                class="sync-star-row"
                @click="openCompanion({ view: 'mri', node: star.id })"
              >
                <span class="sync-star-dot" aria-hidden="true" />
                <span class="sync-star-main">
                  <span class="sync-star-label">{{ star.label }}</span>
                  <span v-if="star.snippet" class="sync-star-snippet">
                    {{ star.snippet }}
                  </span>
                </span>
                <span class="sync-star-kind">{{ star.kindLabel }}</span>
              </button>
            </div>
            <div v-else class="sync-section-empty">
              星图快照里暂时没有可展开的活跃星点。
            </div>
          </section>
          </div>
        </Transition>
      </div>

      <footer class="sync-footer">
        <button
          type="button"
          class="sync-footer-btn"
          @click="openCompanion()"
        >
          <Compass :size="14" aria-hidden="true" />
          <span>前往观星台</span>
          <ArrowUpRight :size="13" aria-hidden="true" />
        </button>
      </footer>
    </aside>
  </transition>
</template>

<style scoped>
.companion-sync-panel {
  --chat-side-panel-width: 316px;
  width: var(--chat-side-panel-width);
  height: calc(100% - var(--chat-panel-top-offset, 0px));
  margin-top: var(--chat-panel-top-offset, 0px);
  border-left: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
  background: var(--obs-surface, rgb(var(--v-theme-surface)));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  min-height: 0;
}

.sync-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 12px 12px 10px 14px;
  border-bottom: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.08));
}

.sync-title-wrap {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.sync-title-icon {
  color: var(--obs-indigo, #8b96ff);
  flex-shrink: 0;
}

.sync-title {
  font-size: 13px;
  font-weight: 600;
  letter-spacing: 0.01em;
}

.sync-clock {
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 11px;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.54));
  font-variant-numeric: tabular-nums;
}

.sync-header-actions {
  display: inline-flex;
  align-items: center;
  gap: 2px;
}

.sync-icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.6));
  cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease;
}

.sync-icon-btn:hover:not(:disabled) {
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.07));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
}

.sync-icon-btn:disabled {
  opacity: 0.45;
  cursor: default;
}

.sync-body {
  position: relative;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.sync-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 36px 14px;
  font-size: 12.5px;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.6));
  text-align: center;
}

.sync-empty-copy {
  margin: 0;
  line-height: 1.6;
}

.sync-card {
  padding: 12px;
  border-radius: 10px;
  background: var(--obs-raised, rgba(var(--v-theme-on-surface), 0.03));
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.09));
}

.sync-card-head,
.sync-section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.sync-eyebrow {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.56));
}

.sync-sky-pill {
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 10.5px;
  background: var(--obs-indigo-soft, rgba(99, 102, 241, 0.12));
  color: var(--obs-indigo, #6366f1);
}

.sync-posture-label {
  margin-top: 6px;
  font-size: 14px;
  font-weight: 600;
}

.sync-posture-line {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.72));
}

.sync-mood-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 9px;
}

.sync-mood-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 7px;
  border-radius: 999px;
  font-size: 11px;
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.05));
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.08));
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.76));
}

.sync-mood-chip strong {
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.sync-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.sync-link-btn {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--obs-indigo, #6366f1);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
}

.sync-link-btn:hover {
  text-decoration: underline;
}

.sync-list {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.sync-note-card {
  padding: 9px 10px;
  border-radius: 9px;
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.03));
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.08));
}

.sync-note-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.sync-kind-tag {
  font-size: 10.5px;
  font-weight: 500;
  color: var(--obs-gold, #b07a2c);
}

.sync-quote-btn {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 2px 6px;
  border-radius: 5px;
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
  background: var(--obs-surface, transparent);
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.72));
  font-size: 10.5px;
  cursor: pointer;
  transition: border-color 140ms ease, color 140ms ease;
}

.sync-quote-btn:hover {
  border-color: var(--obs-indigo, #6366f1);
  color: var(--obs-indigo, #6366f1);
}

.sync-note-title {
  margin-top: 4px;
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.4;
}

.sync-note-excerpt {
  margin: 3px 0 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.62));
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.sync-star-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  width: 100%;
  padding: 8px 9px;
  border-radius: 8px;
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.08));
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.025));
  color: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color 140ms ease, background-color 140ms ease;
}

.sync-star-row:hover {
  border-color: var(--obs-edge-strong, rgba(var(--v-theme-on-surface), 0.18));
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.05));
}

.sync-star-dot {
  width: 6px;
  height: 6px;
  margin-top: 6px;
  border-radius: 999px;
  background: var(--obs-cyan, #2aa6bd);
  flex-shrink: 0;
}

.sync-star-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.sync-star-label {
  font-size: 12px;
  font-weight: 500;
  line-height: 1.35;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.sync-star-snippet {
  font-size: 11px;
  line-height: 1.4;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.58));
  display: -webkit-box;
  -webkit-line-clamp: 1;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.sync-star-kind {
  flex-shrink: 0;
  font-size: 10px;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.52));
  padding-top: 2px;
}

.sync-section-empty {
  padding: 10px 8px;
  border-radius: 8px;
  border: 1px dashed var(--obs-edge, rgba(var(--v-theme-on-surface), 0.12));
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.54));
}

.sync-footer {
  padding: 10px 12px;
  border-top: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.08));
}

.sync-footer-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  width: 100%;
  height: 32px;
  border-radius: 8px;
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.12));
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.04));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: border-color 140ms ease, background-color 140ms ease;
}

.sync-footer-btn:hover {
  border-color: var(--obs-edge-strong, rgba(var(--v-theme-on-surface), 0.2));
  background: var(--obs-hover, rgba(var(--v-theme-on-surface), 0.08));
}

.sync-icon-btn:focus-visible,
.sync-link-btn:focus-visible,
.sync-quote-btn:focus-visible,
.sync-star-row:focus-visible,
.sync-footer-btn:focus-visible {
  outline: 2px solid var(--obs-indigo, #6366f1);
  outline-offset: 2px;
}

.is-spinning {
  animation: sync-spin 700ms linear infinite;
}

.sync-content-stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

@keyframes sync-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .is-spinning {
    animation: none;
  }
}

@media (max-width: 760px) {
  .companion-sync-panel {
    position: fixed;
    inset: 0 0 var(--astrbot-pulse-height, 0px) 0;
    z-index: 1300;
    width: 100vw;
    height: calc(100dvh - var(--astrbot-pulse-height, 0px));
    margin-top: 0;
    border-left: 0;
  }
}
</style>
