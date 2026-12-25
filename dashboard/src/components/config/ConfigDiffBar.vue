<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import {
  Check,
  ChevronDown,
  ChevronUp,
  FileDiff,
  RotateCcw,
  Save,
  X,
} from "@lucide/vue";
import { useCustomizerStore } from "@/stores/customizer";

export interface ConfigDiffEntry {
  path: string;
  kind: "added" | "removed" | "changed";
  before: string;
  after: string;
  sensitive: boolean;
}

const props = withDefaults(
  defineProps<{
    diffs: ConfigDiffEntry[];
    saving?: boolean;
    saved?: boolean;
  }>(),
  {
    saving: false,
    saved: false,
  },
);

const emit = defineEmits<{
  (e: "save"): void;
  (e: "revert"): void;
}>();

const customizer = useCustomizerStore();
const expanded = ref(false);

const dirtyCount = computed(() => props.diffs.length);
const visible = computed(() => dirtyCount.value > 0);

watch(visible, (isVisible) => {
  if (!isVisible) expanded.value = false;
});

function kindLabel(kind: ConfigDiffEntry["kind"]): string {
  if (kind === "added") return "新增";
  if (kind === "removed") return "移除";
  return "修改";
}

function toggleExpanded() {
  expanded.value = !expanded.value;
}

function closePopover() {
  expanded.value = false;
}

function handleKeydown(event: KeyboardEvent) {
  if (event.key === "Escape" && expanded.value) {
    event.preventDefault();
    expanded.value = false;
  }
}

onMounted(() => {
  window.addEventListener("keydown", handleKeydown);
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", handleKeydown);
});
</script>

<template>
  <Transition name="cfg-diff-slide">
    <div
      v-if="visible"
      class="cfg-diff-anchor"
      :class="{ 'is-dark': customizer.isDark }"
      role="region"
      aria-label="未保存的配置变更"
    >
      <Transition name="cfg-popover-fade">
        <div
          v-if="expanded"
          class="cfg-diff-popover"
          role="dialog"
          aria-label="变更预览"
        >
          <header class="cfg-diff-popover__head">
            <div class="cfg-diff-popover__title">
              <FileDiff :size="13" aria-hidden="true" />
              <span>变更预览</span>
              <span class="cfg-diff-popover__count">{{ dirtyCount }}</span>
            </div>
            <button
              type="button"
              class="cfg-diff-popover__close"
              aria-label="收起变更预览"
              @click="closePopover"
            >
              <X :size="13" aria-hidden="true" />
            </button>
          </header>

          <ul class="cfg-diff-list">
            <li
              v-for="entry in diffs"
              :key="entry.path"
              class="cfg-diff-row"
            >
              <div class="cfg-diff-row__top">
                <code class="cfg-diff-row__path">{{ entry.path }}</code>
                <span
                  class="cfg-diff-row__kind"
                  :class="`is-${entry.kind}`"
                >
                  {{ kindLabel(entry.kind) }}
                </span>
                <span
                  v-if="entry.sensitive"
                  class="cfg-diff-row__mask"
                >
                  已脱敏
                </span>
              </div>
              <div class="cfg-diff-row__values">
                <span
                  v-if="entry.kind !== 'added'"
                  class="cfg-diff-val is-old"
                  :title="entry.before"
                >
                  {{ entry.before }}
                </span>
                <span
                  v-if="entry.kind === 'changed'"
                  class="cfg-diff-arrow"
                  aria-hidden="true"
                >
                  →
                </span>
                <span
                  v-if="entry.kind !== 'removed'"
                  class="cfg-diff-val is-new"
                  :title="entry.after"
                >
                  {{ entry.after }}
                </span>
              </div>
            </li>
          </ul>
        </div>
      </Transition>

      <div class="cfg-diff-bar" role="status" aria-live="polite">
        <div class="cfg-diff-bar__left">
          <span class="cfg-diff-dot" aria-hidden="true" />
          <span class="cfg-diff-summary">
            {{ dirtyCount }} 项未保存变更
          </span>
          <button
            type="button"
            class="cfg-diff-expand"
            :aria-expanded="expanded"
            @click="toggleExpanded"
          >
            <span>{{ expanded ? "收起差异" : "查看差异" }}</span>
            <ChevronDown v-if="expanded" :size="12" aria-hidden="true" />
            <ChevronUp v-else :size="12" aria-hidden="true" />
          </button>
        </div>

        <div class="cfg-diff-bar__actions">
          <button
            type="button"
            class="cfg-diff-btn is-ghost"
            :disabled="saving"
            @click="emit('revert')"
          >
            <RotateCcw :size="12" aria-hidden="true" />
            <span>撤销修改</span>
          </button>
          <button
            type="button"
            class="cfg-diff-btn is-primary"
            :disabled="saving"
            @click="emit('save')"
          >
            <Check v-if="saved" :size="12" aria-hidden="true" />
            <Save v-else :size="12" aria-hidden="true" />
            <span>{{ saving ? "保存中…" : saved ? "已保存" : "保存配置" }}</span>
          </button>
        </div>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.cfg-diff-anchor {
  --cd-bg: var(--obs-raised, #FFFFFF);
  --cd-surface: var(--obs-surface, #FAF9F7);
  --cd-well: var(--obs-well, #E5E3DE);
  --cd-edge: var(--obs-edge-strong, rgba(20, 22, 28, 0.16));
  --cd-edge-soft: var(--obs-edge, rgba(20, 22, 28, 0.095));
  --cd-ink: var(--obs-ink, #15171C);
  --cd-ink-2: var(--obs-ink-2, #4D525E);
  --cd-muted: var(--obs-muted, #555B68);
  --cd-hover: var(--obs-hover, rgba(20, 22, 28, 0.05));
  --cd-accent: var(--obs-indigo, #3F4BD8);
  --cd-accent-soft: var(--obs-indigo-soft, rgba(63, 75, 216, 0.1));
  --cd-warn: var(--obs-warn, #9A5B14);
  --cd-warn-soft: var(--obs-warn-soft, rgba(154, 91, 20, 0.12));
  --cd-ok: var(--obs-ok, #0F8241);
  --cd-err: var(--obs-err, #C03A20);
  --cd-shadow: var(--obs-float, 0 0 0 1px rgba(20, 22, 28, 0.11), 0 18px 40px -14px rgba(20, 22, 28, 0.24));

  position: fixed;
  left: 50%;
  bottom: 36px;
  z-index: 1006;
  width: min(640px, calc(100vw - 32px));
  transform: translateX(-50%);
  display: flex;
  flex-direction: column;
  gap: 8px;
  pointer-events: none;
  font-family: var(--obs-sans, system-ui, sans-serif);
}

.cfg-diff-anchor.is-dark {
  --cd-bg: var(--obs-raised, #1D2132);
  --cd-surface: var(--obs-surface, #151826);
  --cd-well: var(--obs-well, #0A0C12);
}

.cfg-diff-bar {
  pointer-events: auto;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 44px;
  padding: 6px 8px 6px 14px;
  border-radius: 12px;
  background: var(--cd-bg);
  border: 1px solid var(--cd-edge);
  box-shadow: var(--cd-shadow);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
}

.cfg-diff-bar__left {
  display: flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
}

.cfg-diff-dot {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  flex: 0 0 auto;
  background: var(--cd-warn);
  box-shadow: 0 0 0 3px var(--cd-warn-soft);
}

.cfg-diff-summary {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--cd-ink);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.cfg-diff-expand {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 24px;
  padding: 0 8px;
  border: 1px solid var(--cd-edge-soft);
  border-radius: 999px;
  background: var(--cd-surface);
  color: var(--cd-ink-2);
  font: inherit;
  font-size: 11px;
  font-weight: 550;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}

.cfg-diff-expand:hover {
  background: var(--cd-hover);
  color: var(--cd-ink);
  border-color: var(--cd-edge);
}

.cfg-diff-bar__actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 0 0 auto;
}

.cfg-diff-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 30px;
  padding: 0 11px;
  border-radius: 8px;
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 140ms ease, border-color 140ms ease, opacity 140ms ease;
}

.cfg-diff-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.cfg-diff-btn.is-ghost {
  border: 1px solid var(--cd-edge-soft);
  background: transparent;
  color: var(--cd-ink-2);
}

.cfg-diff-btn.is-ghost:hover:not(:disabled) {
  background: var(--cd-hover);
  color: var(--cd-ink);
  border-color: var(--cd-edge);
}

.cfg-diff-btn.is-primary {
  border: 1px solid color-mix(in srgb, var(--cd-accent) 40%, transparent);
  background: var(--cd-accent);
  color: #FFFFFF;
}

.cfg-diff-anchor.is-dark .cfg-diff-btn.is-primary {
  color: #0B0D14;
}

.cfg-diff-btn.is-primary:hover:not(:disabled) {
  filter: brightness(1.06);
}

/* Expandable Diff Preview Popover */
.cfg-diff-popover {
  pointer-events: auto;
  display: flex;
  flex-direction: column;
  max-height: min(320px, 42vh);
  border-radius: 12px;
  background: var(--cd-bg);
  border: 1px solid var(--cd-edge);
  box-shadow: var(--cd-shadow);
  overflow: hidden;
}

.cfg-diff-popover__head {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 9px 12px;
  background: var(--cd-surface);
  border-bottom: 1px solid var(--cd-edge-soft);
}

.cfg-diff-popover__title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--cd-ink);
}

.cfg-diff-popover__count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 17px;
  padding: 0 5px;
  border-radius: 999px;
  background: var(--cd-warn-soft);
  color: var(--cd-warn);
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
}

.cfg-diff-popover__close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--cd-muted);
  cursor: pointer;
}

.cfg-diff-popover__close:hover {
  background: var(--cd-hover);
  color: var(--cd-ink);
}

.cfg-diff-list {
  list-style: none;
  margin: 0;
  padding: 6px;
  overflow-y: auto;
  scrollbar-width: thin;
}

.cfg-diff-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 7px 9px;
  border-radius: 7px;
}

.cfg-diff-row + .cfg-diff-row {
  border-top: 1px solid var(--cd-edge-soft);
}

.cfg-diff-row__top {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.cfg-diff-row__path {
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 11px;
  font-weight: 600;
  color: var(--cd-ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.cfg-diff-row__kind {
  flex: 0 0 auto;
  padding: 1px 5px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 600;
}

.cfg-diff-row__kind.is-changed {
  background: var(--cd-warn-soft);
  color: var(--cd-warn);
}

.cfg-diff-row__kind.is-added {
  background: color-mix(in srgb, var(--cd-ok) 14%, transparent);
  color: var(--cd-ok);
}

.cfg-diff-row__kind.is-removed {
  background: color-mix(in srgb, var(--cd-err) 14%, transparent);
  color: var(--cd-err);
}

.cfg-diff-row__mask {
  flex: 0 0 auto;
  padding: 1px 5px;
  border-radius: 4px;
  font-size: 9.5px;
  color: var(--cd-muted);
  border: 1px solid var(--cd-edge-soft);
}

.cfg-diff-row__values {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 10.5px;
  line-height: 1.4;
}

.cfg-diff-val {
  max-width: 100%;
  padding: 1px 5px;
  border-radius: 4px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.cfg-diff-val.is-old {
  color: var(--cd-err);
  background: color-mix(in srgb, var(--cd-err) 9%, transparent);
  text-decoration: line-through;
}

.cfg-diff-val.is-new {
  color: var(--cd-ok);
  background: color-mix(in srgb, var(--cd-ok) 9%, transparent);
}

.cfg-diff-arrow {
  color: var(--cd-muted);
}

/* Transitions */
.cfg-diff-slide-enter-active,
.cfg-diff-slide-leave-active {
  transition: transform 200ms var(--obs-ease, cubic-bezier(0.22, 1, 0.36, 1)), opacity 170ms ease;
}

.cfg-diff-slide-enter-from,
.cfg-diff-slide-leave-to {
  transform: translate(-50%, 16px);
  opacity: 0;
}

.cfg-popover-fade-enter-active,
.cfg-popover-fade-leave-active {
  transition: transform 160ms var(--obs-ease, cubic-bezier(0.22, 1, 0.36, 1)), opacity 140ms ease;
}

.cfg-popover-fade-enter-from,
.cfg-popover-fade-leave-to {
  transform: translateY(8px);
  opacity: 0;
}

@media (max-width: 640px) {
  .cfg-diff-bar {
    flex-wrap: wrap;
    padding: 8px 10px;
  }
  .cfg-diff-bar__actions {
    width: 100%;
    justify-content: flex-end;
  }
}

@media (prefers-reduced-motion: reduce) {
  .cfg-diff-slide-enter-active,
  .cfg-diff-slide-leave-active,
  .cfg-popover-fade-enter-active,
  .cfg-popover-fade-leave-active,
  .cfg-diff-expand,
  .cfg-diff-btn {
    transition: none;
  }
}
</style>
