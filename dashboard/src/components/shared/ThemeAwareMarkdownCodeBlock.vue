<template>
  <div
    class="theme-aware-code-block"
    :class="{ 'is-word-wrap': wordWrap, 'is-dark': effectiveIsDark }"
  >
    <MarkdownCodeBlockNode
      :key="themeRenderKey"
      v-bind="forwardedBindings"
      @copy="handleCopy"
    >
      <template
        v-for="(_, slotName) in $slots"
        #[slotName]="slotProps"
      >
        <slot :name="slotName" v-bind="slotProps || {}" />
      </template>
    </MarkdownCodeBlockNode>

    <div class="code-block-ux-controls">
      <span
        v-if="copied"
        class="code-block-copy-badge"
        role="status"
        aria-live="polite"
      >
        {{ tm("codeBlock.copied") }}
      </span>
      <button
        type="button"
        class="code-block-wrap-btn"
        :class="{ 'is-active': wordWrap }"
        :aria-pressed="wordWrap"
        :title="wordWrap ? tm('codeBlock.wordWrapOff') : tm('codeBlock.wordWrapOn')"
        :aria-label="wordWrap ? tm('codeBlock.wordWrapOff') : tm('codeBlock.wordWrapOn')"
        @click="toggleWordWrap"
      >
        {{ tm("codeBlock.wordWrap") }}
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, inject, onBeforeUnmount, ref, type Ref, useAttrs } from "vue";
import { MarkdownCodeBlockNode } from "markstream-vue";
import { useModuleI18n } from "@/i18n/composables";
import { copyToClipboard } from "@/utils/clipboard";
import {
  SHIKI_THEMES,
  normalizeLimitedShikiLanguage,
} from "@/utils/shikiMeta";

defineOptions({
  inheritAttrs: false,
});

type MarkdownCodeBlockEmits = {
  copy: [payload: string];
};

const props = defineProps<{
  node: Record<string, unknown>;
  isDark?: boolean;
}>();

const emit = defineEmits<MarkdownCodeBlockEmits>();
const { tm } = useModuleI18n("features/chat");

const wordWrap = ref(false);
const copied = ref(false);
let copyResetTimer: ReturnType<typeof setTimeout> | null = null;

const shouldUseClipboardFallback =
  typeof window !== "undefined" &&
  (!window.isSecureContext ||
    typeof navigator === "undefined" ||
    !navigator.clipboard?.writeText);

function toggleWordWrap() {
  wordWrap.value = !wordWrap.value;
}

function markCopied() {
  copied.value = true;
  if (copyResetTimer !== null) {
    clearTimeout(copyResetTimer);
  }
  copyResetTimer = setTimeout(() => {
    copied.value = false;
    copyResetTimer = null;
  }, 1800);
}

function handleCopy(payload: MarkdownCodeBlockEmits["copy"][0]) {
  if (typeof payload !== "string") return;

  if (shouldUseClipboardFallback) {
    void copyToClipboard(payload);
  }
  markCopied();
  emit("copy", payload);
}

onBeforeUnmount(() => {
  if (copyResetTimer !== null) {
    clearTimeout(copyResetTimer);
    copyResetTimer = null;
  }
});

const injectedIsDark = inject<Ref<boolean> | boolean>("isDark");
const effectiveIsDark = computed(
  () =>
    props.isDark ??
    (injectedIsDark instanceof Object && "value" in injectedIsDark
      ? injectedIsDark.value
      : injectedIsDark) ??
    false,
);

const resolvedLang = computed(() => {
  const rawLang =
    (typeof props.node?.language === "string" && props.node.language) ||
    (typeof props.node?.lang === "string" && props.node.lang) ||
    "";
  return normalizeLimitedShikiLanguage(rawLang);
});

const activeTheme = computed(() =>
  effectiveIsDark.value ? SHIKI_THEMES.dark : SHIKI_THEMES.light,
);

const attrs = useAttrs();
const forwardedBindings = computed(() => ({
  ...attrs,
  ...props,
  // Enforce our GitHub Shiki themes & single-language array AFTER `...attrs`
  // so markstream-vue defaults (vitesse-dark/vitesse-light or 40-lang preload)
  // can never override on-demand active-theme & per-language loading.
  darkTheme: SHIKI_THEMES.dark,
  lightTheme: SHIKI_THEMES.light,
  themes: [activeTheme.value],
  // Always pass a single-element langs array (["text"] for plain blocks) so
  // stream-markdown never falls back to its 40-language defaultLanguages list.
  langs: [resolvedLang.value && resolvedLang.value !== "text" ? resolvedLang.value : "text"],
  isDark: effectiveIsDark.value,
}));
const themeRenderKey = computed(() => (effectiveIsDark.value ? "dark" : "light"));
</script>

<style scoped>
.theme-aware-code-block {
  position: relative;
}

.code-block-ux-controls {
  display: flex;
  justify-content: flex-end;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
  padding: 0 2px;
  pointer-events: auto;
}

.code-block-wrap-btn {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid rgba(128, 128, 128, 0.28);
  background: rgba(255, 255, 255, 0.86);
  color: #374151;
  font-size: 11px;
  line-height: 1.5;
  cursor: pointer;
  opacity: 0.72;
  transition: opacity 140ms ease, background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}

.theme-aware-code-block:hover .code-block-wrap-btn,
.code-block-wrap-btn:focus-visible,
.code-block-wrap-btn.is-active {
  opacity: 1;
}

.code-block-wrap-btn.is-active {
  border-color: rgba(72, 86, 200, 0.52);
  background: rgba(72, 86, 200, 0.14);
  color: #3742a8;
  font-weight: 500;
}

.theme-aware-code-block.is-dark .code-block-wrap-btn {
  background: rgba(22, 27, 38, 0.86);
  color: #cbd5e1;
  border-color: rgba(200, 210, 255, 0.2);
}

.theme-aware-code-block.is-dark .code-block-wrap-btn.is-active {
  border-color: rgba(148, 164, 255, 0.55);
  background: rgba(148, 164, 255, 0.2);
  color: #dbe3ff;
}

.code-block-copy-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(12, 116, 58, 0.92);
  color: #ffffff;
  font-size: 11px;
  line-height: 1.5;
  font-weight: 500;
}

.theme-aware-code-block.is-dark .code-block-copy-badge {
  background: rgba(61, 214, 140, 0.92);
  color: #08090d;
}

.theme-aware-code-block.is-word-wrap :deep(pre),
.theme-aware-code-block.is-word-wrap :deep(pre code),
.theme-aware-code-block.is-word-wrap :deep(.shiki),
.theme-aware-code-block.is-word-wrap :deep(.shiki code) {
  white-space: pre-wrap !important;
  overflow-wrap: anywhere !important;
  word-break: break-word !important;
}

.theme-aware-code-block.is-word-wrap :deep(.code-block-content) {
  overflow-x: hidden;
}

@media (prefers-reduced-motion: reduce) {
  .code-block-wrap-btn {
    transition: none;
  }
}
</style>
