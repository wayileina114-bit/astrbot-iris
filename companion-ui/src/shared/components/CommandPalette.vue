<script setup lang="ts">
import { computed, getCurrentInstance, nextTick, ref, watch } from 'vue';
import { Search, Sun, Moon, RefreshCw, CornerDownLeft } from '@lucide/vue';
import { NAV_ITEMS, type NavItem, type NavTarget } from '@shared/nav';
import Keycap from './Keycap.vue';
import SquircleIcon from './SquircleIcon.vue';

const props = defineProps<{
  open: boolean;
  theme: 'dark' | 'light';
}>();

const emit = defineEmits<{
  close: [];
  navigate: [screen: NavTarget];
  toggleTheme: [];
  refresh: [];
}>();

const query = ref('');
const activeIndex = ref(0);
const inputRef = ref<HTMLInputElement | null>(null);
const dialogRef = ref<HTMLDivElement | null>(null);
const listRef = ref<HTMLDivElement | null>(null);
const listId = `od-cp-list-${getCurrentInstance()?.uid ?? '0'}`;
let returnFocusEl: HTMLElement | null = null;

interface PaletteEntry {
  key: string;
  label: string;
  desc: string;
  tag: string;
  tone: NavItem['tone'];
  keycap?: string;
  action: () => void;
}

const entries = computed<PaletteEntry[]>(() => {
  const navEntries: PaletteEntry[] = NAV_ITEMS.map((item) => ({
    key: `nav-${item.id}`,
    label: item.label,
    desc: item.desc,
    tag: item.tag,
    tone: item.tone,
    keycap: item.keycap ? `Alt+${item.keycap}` : undefined,
    action: () => emit('navigate', item.id),
  }));
  const utilityEntries: PaletteEntry[] = [
    {
      key: 'act-theme',
      label: props.theme === 'dark' ? '切换到日光陶瓷' : '切换到午夜仪器',
      desc: '立即切换明暗主题极性',
      tag: 'THEME',
      tone: 'violet',
      action: () => emit('toggleTheme'),
    },
    {
      key: 'act-refresh',
      label: '刷新当前状态',
      desc: '重新读取服务健康度与当前视图数据',
      tag: 'SYNC',
      tone: 'emerald',
      action: () => emit('refresh'),
    },
  ];
  const all = [...navEntries, ...utilityEntries];
  const q = query.value.trim().toLowerCase();
  if (!q) return all;
  return all.filter((entry) =>
    `${entry.label} ${entry.desc} ${entry.tag}`.toLowerCase().includes(q),
  );
});

watch(
  () => props.open,
  async (val, prev) => {
    if (val) {
      returnFocusEl = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      query.value = '';
      activeIndex.value = 0;
      await nextTick();
      inputRef.value?.focus();
    } else if (prev && returnFocusEl) {
      const target = returnFocusEl;
      returnFocusEl = null;
      await nextTick();
      if (target.isConnected) target.focus();
    }
  },
);

watch(activeIndex, async (idx) => {
  if (!props.open) return;
  await nextTick();
  const el = listRef.value?.querySelector(`[data-cp-idx="${idx}"]`) as HTMLElement | null;
  el?.scrollIntoView({ block: 'nearest' });
});

watch(entries, () => {
  activeIndex.value = 0;
});

function optionId(idx: number) {
  return `${listId}-opt-${idx}`;
}

function runEntry(entry?: PaletteEntry) {
  if (!entry) return;
  entry.action();
  emit('close');
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape') {
    e.preventDefault();
    e.stopPropagation();
    emit('close');
  } else if (e.key === 'Tab') {
    const focusables = dialogRef.value?.querySelectorAll<HTMLElement>(
      'input:not(:disabled), button:not(:disabled):not([tabindex="-1"]), [tabindex]:not([tabindex="-1"])',
    );
    if (!focusables || !focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (focusables.length === 1) {
      e.preventDefault();
      first.focus();
      return;
    }
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  } else if (e.key === 'ArrowDown') {
    e.preventDefault();
    if (entries.value.length) activeIndex.value = (activeIndex.value + 1) % entries.value.length;
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    if (entries.value.length) activeIndex.value = (activeIndex.value - 1 + entries.value.length) % entries.value.length;
  } else if (e.key === 'Enter') {
    if (e.isComposing || e.keyCode === 229) return;
    e.preventDefault();
    runEntry(entries.value[activeIndex.value]);
  }
}
</script>

<template>
  <Teleport to="body">
    <Transition name="od-cp">
      <div v-if="open" class="cp-backdrop" role="presentation" @click.self="emit('close')">
        <div ref="dialogRef" class="cp-dialog" role="dialog" aria-modal="true" aria-label="快速命令与跳转" @keydown="onKeydown">
          <div class="cp-input-row">
            <Search :size="15" class="cp-search-icon" />
            <input
              ref="inputRef"
              v-model="query"
              class="cp-input"
              type="text"
              role="combobox"
              aria-label="搜索命令或页面"
              :aria-expanded="open"
              :aria-controls="listId"
              :aria-activedescendant="entries[activeIndex] ? optionId(activeIndex) : undefined"
              placeholder="跳转工作区、切换主题或刷新…"
              autocomplete="off"
            />
            <Keycap label="ESC" />
          </div>
          <div :id="listId" ref="listRef" class="cp-list" role="listbox">
            <button
              v-for="(entry, idx) in entries"
              :id="optionId(idx)"
              :key="entry.key"
              :data-cp-idx="idx"
              type="button"
              tabindex="-1"
              class="cp-item"
              :class="{ 'is-active': idx === activeIndex }"
              role="option"
              :aria-selected="idx === activeIndex"
              @mouseenter="activeIndex = idx"
              @click="runEntry(entry)"
            >
              <SquircleIcon :tone="entry.tone" size="xs">
                <Sun v-if="entry.key === 'act-theme' && theme === 'dark'" />
                <Moon v-else-if="entry.key === 'act-theme'" />
                <RefreshCw v-else-if="entry.key === 'act-refresh'" />
                <span v-else class="cp-dot-tag mono">{{ entry.tag.slice(0, 1) }}</span>
              </SquircleIcon>
              <span class="cp-item-text">
                <strong>{{ entry.label }}</strong>
                <small>{{ entry.desc }}</small>
              </span>
              <span class="cp-item-meta">
                <Keycap v-if="entry.keycap" :label="entry.keycap" />
                <span v-else class="od-pill od-pill--mono">{{ entry.tag }}</span>
                <CornerDownLeft v-if="idx === activeIndex" :size="12" class="cp-enter" />
              </span>
            </button>
            <p v-if="!entries.length" class="cp-empty">没有匹配的功能或页面</p>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.cp-backdrop {
  position: fixed;
  inset: 0;
  z-index: 200;
  background: rgba(0, 0, 0, 0.52);
  backdrop-filter: blur(8px);
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: 12vh 16px 16px;
}
.cp-dialog {
  width: min(560px, 100%);
  border-radius: var(--radius-lg);
  border: 1px solid var(--border-strong);
  background: var(--bg-surface);
  box-shadow: var(--specular-top), var(--shadow-float);
  overflow: hidden;
}
.cp-input-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--border-subtle);
}
.cp-search-icon {
  color: var(--text-muted);
  flex-shrink: 0;
}
.cp-input {
  flex: 1;
  min-width: 0;
  border: 0;
  outline: 0;
  background: transparent;
  color: var(--text-primary);
  font-size: 14px;
}
.cp-input::placeholder {
  color: var(--text-muted);
}
.cp-list {
  max-height: 360px;
  overflow-y: auto;
  padding: 6px;
}
.cp-item {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border: 0;
  border-radius: 10px;
  background: transparent;
  text-align: left;
  transition: background-color 110ms ease;
}
.cp-item.is-active {
  background: var(--bg-active);
}
.cp-item-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
  flex: 1;
}
.cp-item-text strong {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  line-height: 1.25;
}
.cp-item-text small {
  font-size: 11.5px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.cp-item-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.cp-enter {
  color: var(--accent-cobalt);
}
.cp-dot-tag {
  font-size: 11px;
  font-weight: 700;
}
.cp-empty {
  margin: 0;
  padding: 20px;
  text-align: center;
  color: var(--text-muted);
  font-size: 12.5px;
}
.od-cp-enter-active {
  transition: opacity 160ms var(--ease-out);
}
.od-cp-leave-active {
  transition: opacity 120ms var(--ease-out);
}
.od-cp-enter-active .cp-dialog {
  transition: transform 180ms var(--spring-smooth), opacity 160ms var(--ease-out);
}
.od-cp-leave-active .cp-dialog {
  transition: transform 120ms var(--ease-out), opacity 120ms var(--ease-out);
}
.od-cp-enter-from,
.od-cp-leave-to {
  opacity: 0;
}
.od-cp-enter-from .cp-dialog {
  opacity: 0;
  transform: translateY(8px) scale(0.97);
}
.od-cp-leave-to .cp-dialog {
  opacity: 0;
  transform: translateY(4px) scale(0.985);
}
</style>
