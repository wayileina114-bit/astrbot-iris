<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { ArrowUpRight, X } from '@lucide/vue';
import type { LifeEntry } from '@shared/types';

const props = withDefaults(defineProps<{
  now: Date;
  clock: string;
  light?: boolean;
  entries: LifeEntry[];
  warmth?: number | null;
  energy?: number | null;
  curiosity?: number | null;
  updating?: boolean;
  stale?: boolean;
  embedded?: boolean;
}>(), {
  light: false,
  warmth: null,
  energy: null,
  curiosity: null,
  updating: false,
  stale: false,
  embedded: false,
});
const emit = defineEmits<{ life: []; sync: [] }>();
function normUnit(v: number | null | undefined): number | null {
  if (v == null || !Number.isFinite(v)) return null;
  return Math.max(0, Math.min(1, v));
}
const rings = computed(() => [
  { label: '温暖', value: normUnit(props.warmth), r: 38, color: 'var(--accent-gold)' },
  { label: '活力', value: normUnit(props.energy), r: 31, color: 'var(--status-ok)' },
  { label: '好奇', value: normUnit(props.curiosity), r: 24, color: 'var(--accent-cyan)' },
].map(item => ({ ...item, pct: item.value == null ? '—' : Math.round(item.value * 100) + '%' })));

function pad(n: number) { return String(n).padStart(2, '0'); }
function stamp(d: Date | null) {
  if (!d) return '时间未记录';
  const day = (v: Date) => Date.UTC(v.getFullYear(), v.getMonth(), v.getDate());
  const diff = (day(props.now) - day(d)) / 86400000;
  const date = diff === 0 ? '今天' : diff === 1 ? '昨天' :
    (props.now.getFullYear() === d.getFullYear() ? '' : d.getFullYear() + '/') +
    pad(d.getMonth() + 1) + '/' + pad(d.getDate());
  return date + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}
function stableEntryKey(e: LifeEntry, index: number): string {
  const id = (e as { entry_id?: unknown; id?: unknown }).entry_id ?? (e as { id?: unknown }).id;
  if (id !== undefined && id !== null && String(id).trim() !== '') {
    return `id:${String(id)}`;
  }
  const ts = String(e.occurred_at ?? '').trim();
  const title = String(e.title ?? e.activity ?? '').trim();
  if (ts || title) {
    return `fallback:${ts}:${title}`;
  }
  return `fallback:idx:${index}`;
}
const entries = computed(() => props.entries.slice(0, 8).map((e, index) => {
  const raw = e.occurred_at;
  const time = typeof raw === 'number' ? new Date(raw < 1e12 ? raw * 1000 : raw)
    : typeof raw === 'string' && /[T ]\d\d:\d\d/.test(raw) ? new Date(raw) : null;
  const d = time && Number.isFinite(time.getTime()) ? time : null;
  return {
    e,
    index,
    key: stableEntryKey(e, index),
    d,
    minute: d ? d.getHours() * 60 + d.getMinutes() : -1,
    title: e.title || e.activity || '日常记录',
    text: e.thought || e.summary || '',
  };
}));
const groups = computed(() => {
  // Keep every mark at its actual local time. Group only the hit area.
  const marks = entries.value.filter(b => b.d).map(b => {
    const a = b.minute * Math.PI / 720 - Math.PI/2;
    return { b, x: 60 + Math.cos(a)*50, y: 60 + Math.sin(a)*50 };
  });
  return marks.map(({ b, x, y }) => ({
    x, y, items: marks.filter(m => Math.hypot(m.x-x,m.y-y) < 5)
      .map(m => m.b).sort((a,c) => Number(c === b) - Number(a === b)),
  }));
});
const face = ref<HTMLButtonElement>();
const sheet = ref<HTMLDialogElement>();
const closeBtn = ref<HTMLButtonElement>();
const active = ref(false);
const group = ref(-1);
const ring = ref(-1);
const selected = ref<string[]>([]);
function showAll() {
  selected.value = [];
  sheet.value?.querySelector('section')?.scrollTo(0,0);
}
const preview = computed(() => groups.value[group.value]?.items ?? []);
const visible = computed(() => selected.value.length ? entries.value.filter(b => selected.value.includes(b.key)) : entries.value);
const SYNC_COOLDOWN_MS = 15_000;
let lastSyncAt = -Infinity;
function requestFreshSync() {
  if (document.hidden) return;
  const now = performance.now();
  if (now - lastSyncAt < SYNC_COOLDOWN_MS) return;
  lastSyncAt = now;
  emit('sync');
}
function engage() {
  if (sheet.value?.open) return;
  active.value = true;
  requestFreshSync();
}
function hidePreview() {
  if (!sheet.value?.open) leave();
}
function leave() {
  active.value = false;
  ring.value = group.value = -1;
}
function point(e: MouseEvent) {
  const rect = face.value!.getBoundingClientRect();
  const x = 120*(e.clientX-rect.left)/rect.width;
  const y = 120*(e.clientY-rect.top)/rect.height;
  const r = Math.hypot(x-60,y-60);
  const deg = (Math.atan2(y-60,x-60)*180/Math.PI + 495)%360;
  let dist = 11, nearest = -1;
  groups.value.forEach((g,i) => {
    const d = Math.hypot(x-g.x,y-g.y);
    if (d < dist) { dist = d; nearest = i; }
  });
  group.value = r >= 42 ? nearest : -1;
  ring.value = group.value < 0 ? rings.value.findIndex(v => v.value != null &&
    Math.abs(r-v.r) <= 3.5 && (deg <= Math.max(4, v.value*270)+3 || deg > 357)) : -1;
}
async function open(e: MouseEvent) {
  if (e.detail) point(e);
  requestFreshSync();
  selected.value = e.detail ? preview.value.map(b => b.key) : [];
  active.value = false;
  await nextTick();
  if (sheet.value && !sheet.value.open) {
    sheet.value.showModal();
    sheet.value.querySelector('section')?.scrollTo(0,0);
    closeBtn.value?.focus({ preventScroll: true });
  }
}
function close() { sheet.value?.close(); leave(); }
watch(() => props.entries, () => {
  group.value = -1;
  if (selected.value.length) {
    const valid = new Set(entries.value.map(b => b.key));
    selected.value = selected.value.filter(k => valid.has(k));
  }
});
onBeforeUnmount(close);
const CX = 60;
const CY = 60;
const hourAngle = computed(() => {
  const h = props.now.getHours() + props.now.getMinutes() / 60;
  return ((h / 24) * 360 - 90) * (Math.PI / 180);
});
const handEnd = computed(() => ({
  x: CX + Math.cos(hourAngle.value) * 48,
  y: CY + Math.sin(hourAngle.value) * 48,
}));

const ticks = Array.from({ length: 12 }, (_, i) => {
  const a = ((i / 12) * 360 - 90) * (Math.PI / 180);
  const major = i % 3 === 0;
  return {
    i,
    major,
    x1: CX + Math.cos(a) * (major ? 46 : 49),
    y1: CY + Math.sin(a) * (major ? 46 : 49),
    x2: CX + Math.cos(a) * 53,
    y2: CY + Math.sin(a) * 53,
  };
});

function arcPath(radius: number, frac: number): string {
  const startDeg = -135;
  const sweepDeg = Math.max(4, Math.min(268, frac * 270));
  const s = (startDeg * Math.PI) / 180;
  const e = ((startDeg + sweepDeg) * Math.PI) / 180;
  const x1 = CX + Math.cos(s) * radius;
  const y1 = CY + Math.sin(s) * radius;
  const x2 = CX + Math.cos(e) * radius;
  const y2 = CY + Math.sin(e) * radius;
  const large = sweepDeg > 180 ? 1 : 0;
  return `M ${x1.toFixed(1)} ${y1.toFixed(1)} A ${radius} ${radius} 0 ${large} 1 ${x2.toFixed(1)} ${y2.toFixed(1)}`;
}

</script>
<template>
  <div class="ps-astrolabe" :class="{ 'is-embedded': embedded }">
    <button ref="face" type="button" class="star-face" aria-haspopup="dialog"
      :aria-label="'24 小时昼夜弧，' + clock + '，查看最近 ' + entries.length + ' 条生活足迹'"
      @pointerenter="engage" @pointermove="point" @pointerleave="hidePreview"
      @focus="engage" @blur="hidePreview" @keydown.esc="leave" @click="open">
      <svg viewBox="0 0 120 120" aria-hidden="true">
        <circle cx="60" cy="60" r="56" :fill="light ? 'rgba(250,249,247,0.96)' : 'rgba(13,15,22,0.92)'" :stroke="light ? 'rgba(20,22,28,0.16)' : 'rgba(200,210,255,0.18)'" stroke-width="1" />
        <circle cx="60" cy="60" r="44" fill="none" :stroke="light ? 'rgba(20,22,28,0.07)' : 'rgba(200,210,255,0.08)'" stroke-width="0.75" />
        <g class="ps-astro-dial">
          <g v-for="t in ticks" :key="t.i">
            <line
              :x1="t.x1" :y1="t.y1" :x2="t.x2" :y2="t.y2"
              :stroke="t.major ? 'var(--accent-gold)' : 'var(--text-muted)'"
              :stroke-width="t.major ? 1.6 : 0.9"
              :stroke-opacity="t.major ? 0.95 : 0.45"
            />
          </g>
        </g>

        <path v-for="(v,i) in rings" :key="v.label" :d="v.value == null ? undefined : arcPath(v.r,v.value)"
          :stroke="v.color" :stroke-width="ring === i ? 4.5 : 3" fill="none" stroke-linecap="round" />
        <line x1="60" y1="60" :x2="handEnd.x" :y2="handEnd.y" stroke="var(--accent-gold)" stroke-opacity="0.55" stroke-width="1.6" stroke-linecap="round" />
        <circle :cx="handEnd.x" :cy="handEnd.y" r="2.8" fill="var(--accent-gold)" />
        <circle cx="60" cy="60" r="2.4" fill="var(--accent-gold)" />
        <g v-for="(g,i) in groups" :key="i" :transform="'translate('+g.x+' '+g.y+')'">
          <circle v-if="group === i" r="6" fill="var(--accent-gold)" opacity=".19"/>
          <circle :r="group === i ? 2.8 : 2.1" fill="var(--accent-gold)"/>
        </g>
      </svg>
    </button>
    <Transition name="float">
      <div v-if="active" class="star-tip" role="tooltip">
        <template v-if="preview.length">
          <small>{{ stamp(preview[0].d) }} · {{ preview.length > 1 ? '附近 ' + preview.length + ' 条' : '生活足迹' }}</small>
          <strong>{{ preview[0].title }}</strong>
          <span v-if="preview[1]">{{ stamp(preview[1].d) }} · {{ preview[1].title }}</span>
          <span v-else-if="preview[0].text">{{ preview[0].text }}</span>
        </template>
        <template v-else>
          <small>{{ clock }} · {{ stale ? '更新失败，显示上次读数' : updating ? '正在更新' : '此刻心绪' }}</small>
          <div class="readings">
            <b v-for="(v,i) in rings" v-show="ring < 0 || ring === i" :key="v.label" :style="{color:v.color}">{{ v.label }} {{ v.pct }}</b>
          </div>
          <span v-if="ring < 0">点击查看最近 {{ entries.length }} 条足迹</span>
        </template>
      </div>
    </Transition>
    <dialog ref="sheet" aria-label="生命星盘详情" @close="leave" @click.self="close">
      <div class="star-body">
        <header><div><small>生命星盘 · {{ clock }}</small>
          <h2 class="serif">{{ selected.length ? '这一刻的足迹' : '最近的生活足迹' }}</h2></div>
          <button ref="closeBtn" type="button" class="od-btn" aria-label="关闭星盘" @click="close"><X :size="16"/></button>
        </header>
        <div class="readings">
          <b v-for="v in rings" :key="v.label" :style="{color:v.color}">{{ v.label }} {{ v.pct }}</b>
        </div>
        <small v-if="stale">情绪更新失败，显示上次读数</small>
        <section tabindex="0" aria-label="生活记录">
          <article v-for="b in visible" :key="b.key">
            <small>{{ stamp(b.d) }}{{ b.e.location ? ' · ' + b.e.location : '' }}</small>
            <h3>{{ b.title }}</h3>
            <p v-if="b.e.activity && b.e.activity !== b.title">{{ b.e.activity }}</p>
            <p v-if="b.text">{{ b.text }}</p>
          </article>
          <p v-if="!visible.length">暂时没有可显示的生活足迹</p>
        </section>
        <footer>
          <button v-if="selected.length" class="od-btn od-btn--sm" @click="showAll">全部足迹</button>
          <button v-if="!embedded" class="od-btn od-btn--sm" @click="close(); emit('life')">自主生活 <ArrowUpRight :size="14"/></button>
        </footer>
      </div>
    </dialog>
  </div>
</template>
<style scoped>
.ps-astrolabe {
  position: absolute;
  right: 20px;
  bottom: 18px;
  z-index: 3;
  width: 112px;
  height: 112px;
  border-radius: 50%;
  background: color-mix(in srgb, var(--bg-surface) 92%, transparent);
  border: 1px solid var(--border-strong);
  box-shadow: var(--specular-top), 0 10px 26px -12px rgba(0, 0, 0, 0.42);
  display: flex;
  align-items: center;
  justify-content: center;
  pointer-events: auto;
  transition: transform 240ms var(--spring-snappy), border-color 180ms var(--ease-out), box-shadow 240ms var(--ease-out);
}
.ps-astrolabe.is-embedded {
  position: relative;
  right: auto;
  bottom: auto;
  top: auto;
  width: 88px;
  height: 88px;
  flex-shrink: 0;
  box-shadow: var(--specular-top), 0 6px 18px -12px rgba(0, 0, 0, 0.36);
}
.ps-astrolabe.is-embedded .star-tip {
  right: auto;
  left: calc(100% + 10px);
  bottom: auto;
  top: 50%;
  translate: 0 -50%;
  z-index: 40;
  max-width: min(230px, 56vw);
}
.ps-astrolabe:hover {
  transform: scale(1.03);
  border-color: color-mix(in srgb, var(--accent-gold) 46%, var(--border-strong));
  box-shadow: var(--specular-top), 0 14px 32px -12px rgba(0, 0, 0, 0.5), 0 0 0 3px color-mix(in srgb, var(--accent-gold) 12%, transparent);
}
.ps-astrolabe svg {
  width: 100%;
  height: 100%;
  display: block;
}
.ps-astro-dial {
  transform-origin: 60px 60px;
  animation: ps-orbit 48s linear infinite;
}
@keyframes ps-orbit {
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
}

.star-face { width:100%;height:100%;border-radius:50%;padding:0;border:0;background:none;cursor:pointer;touch-action:manipulation; }
.star-face:focus-visible {outline:2px solid var(--accent-cyan);outline-offset:2px}
svg path, svg circle {transition:stroke-width 180ms var(--ease-out),r 220ms var(--ease-out)}
.star-tip,dialog {color:var(--text-primary);background:var(--bg-surface);border:1px solid var(--border-strong);box-shadow:0 12px 38px rgb(10 16 32 / 16%);font-size:13px;line-height:1.55;}
.star-tip {position:absolute;right:calc(100% + 12px);bottom:0;width:max-content;max-width:min(265px, 54vw);border-radius:15px;padding:11px 14px;pointer-events:none;text-align:left;}
.star-tip strong,.star-tip span {display:block;white-space:nowrap;text-overflow:ellipsis;overflow:hidden;}
.star-tip span,p {color:var(--text-secondary)}
small {font-size:12px;color:var(--accent-gold);font-variant-numeric:tabular-nums}
.readings,header,footer {display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
.readings {font-variant-numeric:tabular-nums;margin-top:4px}
.readings b {font-weight:600}
dialog {margin:auto;width:min(430px,92vw);padding:0;border-radius:22px;overflow:hidden;max-height:92dvh}
dialog::backdrop {background:rgb(11 15 28 / 38%);backdrop-filter:blur(5px)}
.star-body {padding:20px;max-height:90dvh;display:flex;flex-direction:column;gap:12px;box-sizing:border-box;}
.star-body .readings {justify-content:space-around;background:var(--bg-input);border-radius:12px;padding:10px 6px;}
section {overflow:auto;min-height:0;overscroll-behavior:contain;overflow-wrap:anywhere;}
article {border-top:1px solid var(--border-subtle);padding:12px 5px}
h2,h3,p {margin:0}
h2 {font-size:21px}
h3 {font-size:15px;margin:3px 0}
p {white-space:pre-wrap;line-height:1.8}
footer {justify-content:flex-end}
@media(max-width:1023px){.ps-astrolabe{width:92px;height:92px;right:16px;bottom:16px}}
@media(max-width:780px){.ps-astrolabe{bottom:auto;top:14px;right:14px}.star-tip{bottom:auto;top:0;right:calc(100% + 10px);max-width:min(240px,calc(100vw - 140px))}}
@media(max-width:480px){.ps-astrolabe{width:74px;height:74px;top:10px;right:10px}.star-body{padding:14px}.star-tip{padding:8px 10px;font-size:12px;max-width:calc(100vw - 116px)}}
@media(prefers-reduced-motion:no-preference){
.float-enter-active,.float-leave-active{transition:opacity 180ms ease, transform 260ms var(--ease-out)}
.float-enter-from,.float-leave-to{opacity:0;transform:translateX(6px)}
dialog[open]{animation:star-in 320ms var(--ease-out)}
@keyframes star-in{from{opacity:0;transform:translateY(12px) scale(.98)}}
}
@media(prefers-reduced-motion:reduce){
.ps-astro-dial{animation:none}
}
</style>