<script lang="ts">
let fallbackRackScopeSeq = 0;
</script>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  Clapperboard,
  Cpu,
  Database,
  Palette,
  SlidersHorizontal,
  Sparkles,
  Sticker,
} from '@lucide/vue';
import type { ThemePolarity } from '@shared/bridge';
import type { PluginBridge } from '@shared/bridge';
import type { ScreenId } from '@shared/types';
import SettingsView from './SettingsView.vue';
import PatchBayView from './PatchBayView.vue';
import { clearPersistedSettingsScope } from '@shared/settingsOutcome';

const props = defineProps<{
  bridge: PluginBridge | null;
  bridgeReady: boolean;
  theme?: ThemePolarity;
  refreshNonce: number;
  initialModule?: string;
  initialSubtab?: string;
  scopeKey?: string;
}>();

const emit = defineEmits<{
  choose: [target: string];
  saved: [];
  toast: [tone: 'ok' | 'warn' | 'err', text: string];
}>();

type ModuleId = 'memory' | 'meme-library' | 'qzone' | 'drawing' | 'media' | 'groups' | 'routing';

const MODULES: Array<{ id: ModuleId; ch: string; label: string; icon: any; darkSheet?: boolean }> = [
  { id: 'memory', ch: 'CH-01', label: '记忆与维护', icon: Database },
  { id: 'meme-library', ch: 'CH-02', label: '表情图库', icon: Sticker, darkSheet: true },
  { id: 'qzone', ch: 'CH-03', label: 'QQ 空间', icon: Sparkles, darkSheet: true },
  { id: 'drawing', ch: 'CH-04', label: '绘图节点', icon: Palette },
  { id: 'media', ch: 'CH-05', label: '视频与语音', icon: Clapperboard },
  { id: 'groups', ch: 'CH-06', label: '群聊与工具', icon: SlidersHorizontal },
  { id: 'routing', ch: 'PATCH', label: '模型分工', icon: Cpu },
];

const active = ref<ModuleId>((props.initialModule as ModuleId) || 'memory');
const fallbackRackScopeKey = ref(`rack:${++fallbackRackScopeSeq}`);
const rackScopeKey = computed(() => props.scopeKey || fallbackRackScopeKey.value);
const RACK_SCOPE_EVENTS = ['iris:auth-changed', 'iris:session-reset'];
function handleRackScopeReset() {
  clearPersistedSettingsScope(rackScopeKey.value);
  fallbackRackScopeKey.value = `rack:${++fallbackRackScopeSeq}`;
}
watch(() => props.initialModule, (val) => {
  if (val && MODULES.some((m) => m.id === val)) active.value = val as ModuleId;
});
const rail = ref<HTMLElement>();
let observer: ResizeObserver | undefined;

function edges() {
  const el = rail.value;
  if (!el) return;
  el.classList.toggle('has-left', el.scrollLeft > 1);
  el.classList.toggle('has-right', el.scrollWidth - el.clientWidth - el.scrollLeft > 1);
}

function reveal(smooth = false) {
  const el = rail.value;
  const item = el?.querySelector<HTMLElement>('.rk-item.is-active');
  if (!el || !item) return;
  const behavior = smooth && !matchMedia('(prefers-reduced-motion: reduce)').matches ? 'smooth' : 'instant';
  const box = item.getBoundingClientRect();
  const view = el.getBoundingClientRect();
  if (getComputedStyle(el).flexDirection === 'row') {
    if (box.left < view.left + 18 || box.right > view.right - 18) {
      el.scrollTo({ left: el.scrollLeft + box.left - view.left + (box.width - view.width) / 2, behavior });
    }
  } else {
    const panel = el.parentElement!;
    const bounds = panel.getBoundingClientRect();
    if (box.top < bounds.top || box.bottom > bounds.bottom) {
      panel.scrollBy({ top: box.top - bounds.top + (box.height - bounds.height) / 2, behavior });
    }
  }
  edges();
}
watch(active, () => reveal(true), { flush: 'post' });
onMounted(() => {
  for (const name of RACK_SCOPE_EVENTS) {
    document.addEventListener(name, handleRackScopeReset);
  }
  observer = new ResizeObserver(() => reveal());
  observer.observe(rail.value!);
  observer.observe(rail.value!.parentElement!);
});
onBeforeUnmount(() => {
  for (const name of RACK_SCOPE_EVENTS) {
    document.removeEventListener(name, handleRackScopeReset);
  }
  observer?.disconnect();
});
</script>

<template>
  <div class="rk-shell">
    <!-- Local 184px Module Index (segmented bar on narrow screens) -->
    <aside class="rk-index" aria-label="机架模块">
      <div class="rk-index-head mono">机架中枢</div>
      <nav ref="rail" v-slide class="rk-nav" @scroll.passive="edges">
        <button
          v-for="m in MODULES"
          :key="m.id"
          type="button"
          class="rk-item"
          :class="{ 'is-active': active === m.id }"
          :aria-current="active === m.id ? 'page' : undefined"
          @click="m.id === active && reveal(true); emit('choose', m.id)"
        >
          <component :is="m.icon" :size="14" />
          <span class="rk-item-label">{{ m.label }}</span>
        </button>
      </nav>
    </aside>

    <!-- Active Field Module / Backlit Contact Sheet / Optical Patch Bay -->
    <div
      class="rk-stage"
      :class="{ 'is-contact-sheet': active === 'meme-library' || active === 'qzone' }"
    >
      <Transition name="rk-swap">
        <PatchBayView
          v-if="active === 'routing'"
          key="routing"
          :scope-key="rackScopeKey"
          :refresh-nonce="refreshNonce"
          :bridge="bridge"
          :bridge-ready="bridgeReady"
          :theme="theme"
          @saved="emit('saved')"
          @toast="(t, m) => emit('toast', t, m)"
        />
        <SettingsView
          v-else
          :key="active"
          :scope-key="rackScopeKey"
          :screen="(active as ScreenId)"
          :initial-subtab="initialSubtab"
          :bridge="bridge"
          :bridge-ready="bridgeReady"
          :refresh-nonce="refreshNonce"
          @saved="emit('saved')"
          @toast="(t, m) => emit('toast', t, m)"
        />
      </Transition>
    </div>
  </div>
</template>

<style scoped>
.rk-shell {
  display: grid;
  grid-template-columns: 158px minmax(0, 1fr);
  height: 100%;
  min-height: 0;
  overflow: hidden;
}
.rk-index {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px 10px 24px;
  border-right: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--bg-rail) 86%, transparent);
  backdrop-filter: saturate(135%) blur(10px);
  -webkit-backdrop-filter: saturate(135%) blur(10px);
  overflow-y: auto;
}
.rk-index-head {
  font-size: 11px;
  letter-spacing: 0.12em;
  color: var(--text-muted);
  padding: 0 8px 4px;
}
.rk-nav {
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.rk-item {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 7px;
  height: 38px;
  padding: 0 8px;
  border-radius: 9px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary);
  font-size: 13px;
  text-align: left;
  transition: background-color 150ms var(--ease-out), color 150ms ease, border-color 150ms ease, box-shadow 200ms var(--ease-out), transform 150ms var(--spring-snappy);
}
.rk-item:hover { background: var(--bg-hover); color: var(--text-primary); }
.rk-item:focus-visible { outline: 2px solid var(--border-focus); outline-offset: -1px; }
.rk-item:active { transform: scale(0.96); }
.rk-item.is-active {
  background: var(--bg-surface);
  border-color: var(--border-strong);
  box-shadow: inset 3px 0 0 var(--accent-indigo), var(--shadow-card);
  overflow: hidden;
  color: var(--text-primary);
  font-weight: 600;
}
.rk-item-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.rk-ch { font-size: 11px; color: var(--text-muted); letter-spacing: 0.04em; }

.rk-stage {
  min-width: 0;
  min-height: 0;
  overflow-y: auto;
  padding: 0 18px 28px;
}
.rk-stage > * {
  padding-top: 16px;
}

/* Smooth neutral matte tray for Meme Library & Qzone (zero DPI-blurry dots!) */
.rk-stage.is-contact-sheet {
  background: var(--bg-input);
}

.rk-swap-enter-active {
  transition: opacity 220ms var(--spring-smooth), transform 250ms var(--spring-smooth);
}
.rk-swap-leave-active {
  display: none !important;
}
.rk-swap-enter-from {
  opacity: 0;
  transform: translateY(8px);
}

@media (max-width: 899px) {
  .rk-shell {
    grid-template-columns: 1fr;
    grid-template-rows: auto minmax(0, 1fr);
  }
  .rk-index {
    padding: 8px 10px;
    border-right: 0;
    border-bottom: 1px solid var(--border-subtle);
  }
  .rk-index-head, .rk-ch { display: none; }
  .rk-nav {
    flex-direction: row;
    overflow-x: auto;
    scroll-snap-type: x proximity;
    scroll-padding-inline: 20px;
    gap: 4px;
    padding: 3px;
    mask-image: linear-gradient(90deg, transparent, #000 var(--fade-left, 0px),
      #000 calc(100% - var(--fade-right, 0px)), transparent);
  }
  .rk-nav.has-left { --fade-left: 16px; }
  .rk-nav.has-right { --fade-right: 16px; }
  .rk-item { grid-template-columns: auto auto; white-space: nowrap; flex-shrink: 0; scroll-snap-align: start; }
  .rk-stage { padding: 0 12px 24px; }
  .rk-stage > * { padding-top: 12px; }
}
</style>
