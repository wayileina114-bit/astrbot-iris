<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue';
import { Check, ChevronDown } from '@lucide/vue';

export interface SelectOption {
  label: string;
  value: string;
  disabled?: boolean;
}

const props = withDefaults(
  defineProps<{
    modelValue: string;
    options: SelectOption[];
    placeholder?: string;
    disabled?: boolean;
    ariaLabel?: string;
    title?: string;
  }>(),
  {
    placeholder: '请选择',
    disabled: false,
  },
);

const emit = defineEmits<{
  'update:modelValue': [value: string];
  change: [value: string];
}>();

const triggerRef = ref<HTMLButtonElement | null>(null);
const menuRef = ref<HTMLDivElement | null>(null);
const open = ref(false);
const activeIdx = ref(-1);
const menuStyle = ref<Record<string, string>>({});

const selectedLabel = computed(() => {
  const hit = props.options.find((o) => o.value === props.modelValue);
  if (hit) return hit.label;
  return props.modelValue || props.placeholder;
});

function positionMenu() {
  const btn = triggerRef.value;
  if (!btn) return;
  const r = btn.getBoundingClientRect();
  const estH = Math.min(280, Math.max(44, props.options.length * 34 + 12));
  const spaceBelow = window.innerHeight - r.bottom - 10;
  const flipUp = spaceBelow < estH && r.top > estH + 10;
  const minW = Math.max(r.width, 148);
  const maxLeft = Math.max(8, window.innerWidth - minW - 12);
  const left = Math.min(Math.max(8, r.left), maxLeft);
  const style: Record<string, string> = {
    left: `${left}px`,
    minWidth: `${Math.min(minW, window.innerWidth - 20)}px`,
    maxWidth: `${Math.min(360, window.innerWidth - 20)}px`,
  };
  if (flipUp) {
    style.bottom = `${window.innerHeight - r.top + 6}px`;
    style.maxHeight = `${Math.max(120, Math.min(280, r.top - 16))}px`;
    style.transformOrigin = 'bottom left';
  } else {
    style.top = `${r.bottom + 6}px`;
    style.maxHeight = `${Math.max(120, Math.min(280, spaceBelow))}px`;
    style.transformOrigin = 'top left';
  }
  style['--pop-y'] = style.transformOrigin.startsWith('bottom') ? '4px' : '-4px';
  menuStyle.value = style;
}

function findEnabled(start: number, step: 1 | -1): number {
  const n = props.options.length;
  if (!n) return -1;
  for (let i = 0; i < n; i++) {
    const idx = (start + i * step + n * 2) % n;
    if (!props.options[idx]?.disabled) return idx;
  }
  return -1;
}

function scrollActiveIntoView() {
  void nextTick(() => {
    const el = menuRef.value?.querySelector(`[data-opt-idx="${activeIdx.value}"]`) as HTMLElement | null;
    el?.scrollIntoView({ block: 'nearest' });
  });
}

async function openMenu() {
  if (props.disabled) return;
  open.value = true;
  const current = props.options.findIndex((o) => o.value === props.modelValue && !o.disabled);
  activeIdx.value = current >= 0 ? current : findEnabled(0, 1);
  await nextTick();
  positionMenu();
  scrollActiveIntoView();
}

function closeMenu() {
  open.value = false;
  activeIdx.value = -1;
}

function toggleMenu() {
  if (open.value) closeMenu();
  else void openMenu();
}

function choose(opt: SelectOption) {
  if (opt.disabled) return;
  if (opt.value !== props.modelValue) {
    emit('update:modelValue', opt.value);
    emit('change', opt.value);
  }
  closeMenu();
  triggerRef.value?.focus();
}

function onKeydown(e: KeyboardEvent) {
  if (!open.value) {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      void openMenu();
    }
    return;
  }
  if (e.key === 'Escape') {
    e.preventDefault();
    e.stopPropagation();
    closeMenu();
    triggerRef.value?.focus();
  } else if (e.key === 'ArrowDown') {
    e.preventDefault();
    const next = findEnabled(activeIdx.value + 1, 1);
    if (next >= 0) { activeIdx.value = next; scrollActiveIntoView(); }
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    const prev = findEnabled(activeIdx.value - 1, -1);
    if (prev >= 0) { activeIdx.value = prev; scrollActiveIntoView(); }
  } else if (e.key === 'Home') {
    e.preventDefault();
    const first = findEnabled(0, 1);
    if (first >= 0) { activeIdx.value = first; scrollActiveIntoView(); }
  } else if (e.key === 'End') {
    e.preventDefault();
    const last = findEnabled(props.options.length - 1, -1);
    if (last >= 0) { activeIdx.value = last; scrollActiveIntoView(); }
  } else if (e.key === 'Enter' || e.key === ' ') {
    e.preventDefault();
    const opt = props.options[activeIdx.value];
    if (opt && !opt.disabled) choose(opt);
  }
}

function onDocPointerDown(e: Event) {
  if (!open.value) return;
  const target = e.target as Node;
  if (triggerRef.value?.contains(target) || menuRef.value?.contains(target)) return;
  closeMenu();
}

function onFocusOut(e: FocusEvent) {
  if (!open.value) return;
  const next = e.relatedTarget as Node | null;
  if (next && (triggerRef.value?.contains(next) || menuRef.value?.contains(next))) return;
  closeMenu();
}

function onViewportChange() {
  if (open.value) positionMenu();
}

onMounted(() => {
  document.addEventListener('pointerdown', onDocPointerDown, true);
  window.addEventListener('resize', onViewportChange);
  window.addEventListener('scroll', onViewportChange, true);
});

onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onDocPointerDown, true);
  window.removeEventListener('resize', onViewportChange);
  window.removeEventListener('scroll', onViewportChange, true);
});
</script>

<template>
  <button
    ref="triggerRef"
    type="button"
    class="od-sel-trigger"
    :class="{ 'is-open': open }"
    :disabled="disabled"
    :aria-label="ariaLabel"
    :aria-expanded="open"
    aria-haspopup="listbox"
    :title="title || selectedLabel"
    @click="toggleMenu"
    @keydown="onKeydown"
    @focusout="onFocusOut"
  >
    <span class="od-sel-text truncate">{{ selectedLabel }}</span>
    <ChevronDown :size="14" class="od-sel-chevron" />
  </button>

  <Teleport to="body">
    <Transition name="od-sel-pop">
      <div
        v-if="open"
        ref="menuRef"
        class="od-sel-menu"
        :style="menuStyle"
        role="listbox"
        tabindex="-1"
        @focusout="onFocusOut"
      >
        <button
          v-for="(opt, idx) in options"
          :key="`${idx}-${opt.value}`"
          :data-opt-idx="idx"
          type="button"
          class="od-sel-opt"
          role="option"
          :aria-selected="opt.value === modelValue"
          :class="{ 'is-selected': opt.value === modelValue, 'is-active': idx === activeIdx }"
          :disabled="opt.disabled"
          @mouseenter="!opt.disabled && (activeIdx = idx)"
          @click="choose(opt)"
        >
          <span class="od-sel-opt-label truncate">{{ opt.label }}</span>
          <Check v-if="opt.value === modelValue" :size="13" class="od-sel-check" />
        </button>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.od-sel-trigger {
  display: inline-flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-width: 0;
  height: 33px;
  padding: 0 10px 0 11px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-primary);
  font-size: 12.5px;
  font-weight: 500;
  text-align: left;
  transition: border-color 140ms var(--ease-out), background-color 140ms var(--ease-out), box-shadow 140ms var(--ease-out), transform 140ms var(--ease-out);
}
.od-sel-trigger:hover:not(:disabled) {
  border-color: var(--border-strong);
  background: var(--bg-elevated);
}
.od-sel-trigger.is-open {
  outline: 2px solid transparent;
  border-color: var(--border-focus);
  background: var(--bg-surface);
  box-shadow: 0 0 0 3px var(--accent-indigo-soft);
}
.od-sel-trigger:focus-visible {
  outline: 2px solid var(--border-focus);
  outline-offset: 2px;
  border-color: var(--border-focus);
  background: var(--bg-surface);
}
.od-sel-trigger:active:not(:disabled) {
  transform: scale(0.98);
}
.od-sel-text {
  flex: 1;
  min-width: 0;
}
.od-sel-chevron {
  flex-shrink: 0;
  color: var(--text-muted);
  transition: transform 180ms var(--ease-out), color 140ms var(--ease-out);
}
.od-sel-trigger.is-open .od-sel-chevron {
  transform: rotate(180deg);
  color: var(--accent-indigo);
}

.od-sel-menu {
  position: fixed;
  z-index: 900;
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 5px;
  overflow-y: auto;
  border-radius: 12px;
  border: 1px solid var(--border-strong);
  background: var(--bg-surface);
  box-shadow: var(--shadow-float);
  backdrop-filter: saturate(150%) blur(14px);
  -webkit-backdrop-filter: saturate(150%) blur(14px);
}
.od-sel-opt {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  min-height: 32px;
  padding: 5px 9px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12.5px;
  font-weight: 450;
  text-align: left;
  transition: background-color 110ms ease, color 110ms ease;
}
.od-sel-opt:hover:not(:disabled),
.od-sel-opt.is-active:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.od-sel-opt.is-selected {
  background: var(--accent-indigo-soft);
  color: var(--accent-indigo);
  font-weight: 600;
}
.od-sel-opt:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.od-sel-opt-label {
  min-width: 0;
  flex: 1;
}
.od-sel-check {
  flex-shrink: 0;
  color: var(--accent-indigo);
}

.od-sel-pop-enter-active {
  transition: opacity 160ms var(--ease-out), transform 180ms var(--spring-smooth);
}
.od-sel-pop-leave-active {
  transition: opacity 110ms var(--ease-out), transform 110ms var(--ease-out);
}
.od-sel-pop-enter-from {
  opacity: 0;
  transform: translateY(var(--pop-y,-4px)) scaleY(.94);
}
.od-sel-pop-leave-to {
  opacity: 0;
  transform: translateY(var(--pop-y,-4px)) scaleY(.97);
}
</style>
