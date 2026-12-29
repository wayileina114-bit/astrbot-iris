<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { ArrowRight, ArrowUpRight, BookOpen, LampDesk } from '@lucide/vue';
import { formatClockNow, formatRelativeTime, type ThemePolarity } from '@shared/bridge';
import type { DeskState, LifeOverview, StatusPayload } from '@shared/types';
import StatusLed from '@shared/components/StatusLed.vue';
import { paintResident } from '../windowScene';
import LifeAstrolabe from './LifeAstrolabe.vue';

const empty: never[] = [];

const props = defineProps<{
  backgrounded: boolean;
  theme: ThemePolarity;
  updating: boolean;
  stale: boolean;
  status: StatusPayload | null;
  desk: DeskState | null;
  life: LifeOverview | null;
}>();

const emit = defineEmits<{
  sync: [];
  readLife: [entry: string];
  go: [instrument: 'desk' | 'mri' | 'codex' | 'rack', sub?: string];
}>();

const heroRef = ref<HTMLElement | null>(null);
const atmoCanvasRef = ref<HTMLCanvasElement | null>(null);

const now = ref(new Date());
const clockText = ref(formatClockNow().slice(0, 5));
let timer: ReturnType<typeof setTimeout> | undefined;
function syncClock() {
  clearTimeout(timer);
  if (props.backgrounded) return;
  if (now.value.getHours() !== new Date().getHours()) emit("sync");
  now.value = new Date();
  clockText.value = formatClockNow().slice(0, 5);
  timer = setTimeout(syncClock, 60_000 - Date.now() % 60_000);
}

// Deterministic seeded particles for Living Atmospheric Window (zero allocation churn per frame)
function seededRand(seed: number) {
  let s = seed >>> 0;
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0;
    return s / 4294967296;
  };
}
const rng = seededRand(20261222);
const nocturneMotes = Array.from({ length: 36 }, (_, i) => ({
  x: 0.36 + rng() * 0.62,
  y: rng() * 0.94,
  r: 0.9 + rng() * 1.9,
  vx: (rng() - 0.5) * 0.008,
  vy: -(0.006 + rng() * 0.012),
  phase: rng() * Math.PI * 2,
  speed: 0.7 + rng() * 1.4,
  gold: i % 3 === 0,
}));
const lakeRipples = Array.from({ length: 10 }, (_, i) => ({
  x: 0.54 + (i % 5) * 0.088 + rng() * 0.032,
  y: 0.59 + (i / 10) * 0.21,
  w: 0.04 + rng() * 0.048,
  phase: rng() * Math.PI * 2,
  speed: 0.55 + rng() * 0.7,
}));
const dawnMotes = Array.from({ length: 28 }, () => ({
  x: 0.42 + rng() * 0.53,
  y: rng() * 0.96,
  r: 1.0 + rng() * 2.1,
  vx: (rng() - 0.4) * 0.007,
  vy: -(0.008 + rng() * 0.014),
  phase: rng() * Math.PI * 2,
  speed: 0.6 + rng() * 1.1,
}));

const reduceMotionMq = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
  ? window.matchMedia('(prefers-reduced-motion: reduce)')
  : null;
let reducedMotion = Boolean(reduceMotionMq?.matches);
let heroInView = true;
let windowBlurred = false;
let atmoRaf: number | null = null;
let atmoStart = 0;
let atmoRo: ResizeObserver | undefined;
let atmoIo: IntersectionObserver | undefined;

// Pre-baked offscreen glow & ripple sprites to avoid per-frame gradient allocations.
function makeRadialSprite(size: number, stops: Array<[number, string]>): HTMLCanvasElement | null {
  if (typeof document === 'undefined') return null;
  const off = document.createElement('canvas');
  off.width = size;
  off.height = size;
  const octx = off.getContext('2d');
  if (!octx) return null;
  const half = size / 2;
  const g = octx.createRadialGradient(half, half, 0, half, half, half);
  for (const [offset, color] of stops) g.addColorStop(offset, color);
  octx.fillStyle = g;
  octx.fillRect(0, 0, size, size);
  return off;
}

function makeRippleSprite(): HTMLCanvasElement | null {
  if (typeof document === 'undefined') return null;
  const off = document.createElement('canvas');
  off.width = 64;
  off.height = 4;
  const octx = off.getContext('2d');
  if (!octx) return null;
  const lg = octx.createLinearGradient(0, 2, 64, 2);
  lg.addColorStop(0, 'rgba(200, 214, 255, 0)');
  lg.addColorStop(0.5, 'rgba(206, 222, 255, 1)');
  lg.addColorStop(1, 'rgba(200, 214, 255, 0)');
  octx.fillStyle = lg;
  octx.fillRect(0, 1, 64, 2);
  return off;
}

let dawnMoteSprite: HTMLCanvasElement | null = null;
let nocturneGoldSprite: HTMLCanvasElement | null = null;
let nocturneBlueSprite: HTMLCanvasElement | null = null;
let lampGlowSprite: HTMLCanvasElement | null = null;
let rippleSprite: HTMLCanvasElement | null = null;
const beamGradCache: { canvas: HTMLCanvasElement | null; w: number; h: number } = {
  canvas: null,
  w: 0,
  h: 0,
};

function ensureAtmoSprites() {
  if (!dawnMoteSprite) {
    dawnMoteSprite = makeRadialSprite(32, [
      [0, 'rgba(255, 225, 146, 1)'],
      [1, 'rgba(255, 225, 146, 0)'],
    ]);
  }
  if (!nocturneGoldSprite) {
    nocturneGoldSprite = makeRadialSprite(32, [
      [0, 'rgba(240, 189, 110, 1)'],
      [0.35, 'rgba(240, 189, 110, 0.38)'],
      [1, 'rgba(240, 189, 110, 0)'],
    ]);
  }
  if (!nocturneBlueSprite) {
    nocturneBlueSprite = makeRadialSprite(32, [
      [0, 'rgba(200, 210, 255, 1)'],
      [0.35, 'rgba(200, 210, 255, 0.38)'],
      [1, 'rgba(200, 210, 255, 0)'],
    ]);
  }
  if (!lampGlowSprite) {
    lampGlowSprite = makeRadialSprite(128, [
      [0, 'rgba(240, 189, 110, 1)'],
      [0.42, 'rgba(240, 189, 110, 0.36)'],
      [1, 'rgba(240, 189, 110, 0)'],
    ]);
  }
  if (!rippleSprite) {
    rippleSprite = makeRippleSprite();
  }
}

function ensureDawnBeamsCanvas(w: number, h: number): HTMLCanvasElement | null {
  if (typeof document === 'undefined') return null;
  const cw = Math.max(1, Math.round(w));
  const ch = Math.max(1, Math.round(h));
  if (beamGradCache.canvas && beamGradCache.w === cw && beamGradCache.h === ch) {
    return beamGradCache.canvas;
  }
  const off = beamGradCache.canvas || document.createElement('canvas');
  off.width = cw;
  off.height = ch;
  const octx = off.getContext('2d');
  if (!octx) return null;
  octx.clearRect(0, 0, cw, ch);
  const beams = [
    { x1: cw * 0.56, x2: cw * 0.72, alpha: 0.09 },
    { x1: cw * 0.74, x2: cw * 0.88, alpha: 0.075 },
    { x1: cw * 0.88, x2: cw * 0.99, alpha: 0.05 },
  ];
  for (const b of beams) {
    const grad = octx.createLinearGradient(b.x1, 0, b.x2 - cw * 0.14, ch);
    grad.addColorStop(0, `rgba(255, 224, 150, ${b.alpha.toFixed(4)})`);
    grad.addColorStop(0.55, `rgba(255, 232, 178, ${(b.alpha * 0.48).toFixed(4)})`);
    grad.addColorStop(1, 'rgba(255, 232, 178, 0)');
    octx.fillStyle = grad;
    octx.beginPath();
    octx.moveTo(b.x1, 0);
    octx.lineTo(b.x2, 0);
    octx.lineTo(b.x2 - cw * 0.18, ch);
    octx.lineTo(b.x1 - cw * 0.18, ch);
    octx.closePath();
    octx.fill();
  }
  beamGradCache.canvas = off;
  beamGradCache.w = cw;
  beamGradCache.h = ch;
  return off;
}

function drawAtmoFrame(tSec: number) {
  if (props.backgrounded) return;
  const canvas = atmoCanvasRef.value;
  if (!canvas) return;
  const w = canvas.clientWidth;
  const h = canvas.clientHeight;
  if (w <= 0 || h <= 0) return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const tw = Math.round(w * dpr);
  const th = Math.round(h * dpr);
  if (canvas.width !== tw || canvas.height !== th) {
    canvas.width = tw;
    canvas.height = th;
  }
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  ensureAtmoSprites();

  if (daylight.value) {
    // Dawn: cached diagonal Tyndall sunbeam shafts + pre-baked golden dust motes
    ctx.save();
    const beamsCanvas = ensureDawnBeamsCanvas(w, h);
    if (beamsCanvas) {
      ctx.globalAlpha = 0.85 + 0.15 * Math.sin(tSec * 0.45);
      ctx.drawImage(beamsCanvas, 0, 0, w, h);
    }
    if (dawnMoteSprite) {
      for (const m of dawnMotes) {
        const px = ((m.x + m.vx * tSec + Math.sin(tSec * 0.5 + m.phase) * 0.012) - 0.42 + 0.53) % 0.53 + 0.42;
        const py = ((m.y + m.vy * tSec) % 1 + 1) % 1;
        const alpha = (0.28 + 0.34 * Math.sin(tSec * m.speed + m.phase)) * Math.min(1, (px - 0.40) / 0.14);
        if (alpha <= 0.02) continue;
        const cx = px * w;
        const cy = py * h;
        const gr = m.r * 3.1;
        ctx.globalAlpha = Math.min(1, alpha);
        ctx.drawImage(dawnMoteSprite, cx - gr, cy - gr, gr * 2, gr * 2);
      }
    }
    ctx.restore();
  } else {
  // Nocturne: warm breathing desk-lamp glow centered on actual brass bulb (x=88%, y=66%)
  ctx.save();
  if (lampGlowSprite) {
    const lampAlpha = (0.072 + 0.03 * Math.sin(tSec * 0.65)) * 1.45;
    const lampR = Math.max(w, h) * 0.28;
    ctx.globalAlpha = Math.min(1, lampAlpha);
    ctx.drawImage(lampGlowSprite, w * 0.88 - lampR, h * 0.66 - lampR, lampR * 2, lampR * 2);
  }

  // Horizontal moonlight shimmer ripples strictly inside lake band (x: 50%..97%, y: 58%..82%)
  if (rippleSprite) {
    for (const rp of lakeRipples) {
      const wave = Math.sin(tSec * rp.speed + rp.phase);
      const alpha = 0.06 + 0.11 * (wave * 0.5 + 0.5);
      const cx = Math.min(0.92, Math.max(0.55, rp.x + wave * 0.01)) * w;
      const cy = Math.min(0.81, Math.max(0.59, rp.y)) * h;
      const hw = rp.w * w * (0.85 + 0.15 * Math.cos(tSec * 0.8 + rp.phase));
      const x1 = Math.max(w * 0.5, cx - hw);
      const x2 = Math.min(w * 0.97, cx + hw);
      if (x2 <= x1 + 2) continue;
      ctx.globalAlpha = Math.min(1, alpha);
      ctx.drawImage(rippleSprite, x1, cy - 1.25, x2 - x1, 2.5);
    }
  }

  // Drifting starlight & firefly motes
  for (const m of nocturneMotes) {
    const px = ((m.x + m.vx * tSec + Math.sin(tSec * 0.45 + m.phase) * 0.01) - 0.36 + 0.62) % 0.62 + 0.36;
    const py = ((m.y + m.vy * tSec) % 0.94 + 0.94) % 0.94;
    const twinkle = 0.24 + 0.58 * (Math.sin(tSec * m.speed + m.phase) * 0.5 + 0.5);
    const edgeFade = Math.min(1, Math.max(0, (px - 0.36) / 0.14));
    const alpha = twinkle * edgeFade;
    if (alpha <= 0.02) continue;
    const sprite = m.gold ? nocturneGoldSprite : nocturneBlueSprite;
    if (!sprite) continue;
    const cx = px * w;
    const cy = py * h;
    const gr = m.r * 3.4;
    ctx.globalAlpha = Math.min(1, alpha);
    ctx.drawImage(sprite, cx - gr, cy - gr, gr * 2, gr * 2);
  }
  ctx.restore();
  }

  if (precipitation.value) {
    const snow = precipitation.value === 'snow';
    ctx.fillStyle = daylight.value ? 'rgba(120,144,162,.34)' : 'rgba(218,231,255,.43)';
    for (let i = 0; i < 68; i++) {
      const x = .51 + .48 * ((i * .618 + Math.sin(i + tSec) * .008 + 1) % 1);
      const y = (i * .382 + tSec * (snow ? .04 : .48)) % .75;
      if (y < .08 || Math.abs(x - .81) < .018 || Math.abs(x - .64) < .02) continue;
      ctx.fillRect(x * w, y * h, snow ? 2 : 1, snow ? 2 : 7);
    }
  }
  if (resident.value) paintResident(ctx, w, daylight.value, tSec, resting.value,
    Boolean(props.desk?.unread_inbox), reading.value);
}

let lastFrame = 0;
function stopAtmo() {
  if (atmoRaf !== null) {
    cancelAnimationFrame(atmoRaf);
    atmoRaf = null;
  }
}

function tickAtmo(ts: number) {
  atmoRaf = null;
  if (props.backgrounded || !heroInView || reducedMotion || windowBlurred) return;
  if (!atmoStart) atmoStart = ts;
  if (ts - lastFrame >= 40) {
    lastFrame = ts;
    drawAtmoFrame((ts - atmoStart) / 1000);
  }
  atmoRaf = requestAnimationFrame(tickAtmo);
}

function syncAtmo() {
  stopAtmo();
  if (props.backgrounded) return;
  if (reducedMotion) {
    drawAtmoFrame(1.4);
    return;
  }
  if (heroInView && !windowBlurred) {
    atmoRaf = requestAnimationFrame(tickAtmo);
  }
}

function onWindowBlur() {
  windowBlurred = true;
  stopAtmo();
}

function onWindowFocus() {
  windowBlurred = false;
  syncAtmo();
}

function onReducedMotionChange(ev: MediaQueryListEvent) {
  reducedMotion = ev.matches;
  syncAtmo();
}

watch(() => props.backgrounded, () => {
  syncClock();
  syncAtmo();
});

onMounted(() => {
  syncClock();
  reduceMotionMq?.addEventListener?.('change', onReducedMotionChange);
  window.addEventListener('blur', onWindowBlur);
  window.addEventListener('focus', onWindowFocus);
  if (heroRef.value && typeof ResizeObserver === 'function') {
    atmoRo = new ResizeObserver(() => {
      if (!heroInView || reducedMotion || props.backgrounded || windowBlurred) return;
      drawAtmoFrame((performance.now() - (atmoStart || performance.now())) / 1000);
    });
    atmoRo.observe(atmoCanvasRef.value || heroRef.value);
  }
  if (heroRef.value && typeof IntersectionObserver === 'function') {
    atmoIo = new IntersectionObserver((entries) => {
      heroInView = entries.some((en) => en.isIntersecting);
      syncAtmo();
    }, { threshold: 0.05 });
    atmoIo.observe(atmoCanvasRef.value || heroRef.value);
  }
  syncAtmo();
});
onBeforeUnmount(() => {
  clearTimeout(timer);
  stopAtmo();
  atmoRo?.disconnect();
  atmoIo?.disconnect();
  window.removeEventListener('blur', onWindowBlur);
  window.removeEventListener('focus', onWindowFocus);
  reduceMotionMq?.removeEventListener?.('change', onReducedMotionChange);
  for (const off of [
    dawnMoteSprite,
    nocturneGoldSprite,
    nocturneBlueSprite,
    lampGlowSprite,
    rippleSprite,
    beamGradCache.canvas,
  ]) {
    if (off) {
      off.width = 0;
      off.height = 0;
    }
  }
  dawnMoteSprite = null;
  nocturneGoldSprite = null;
  nocturneBlueSprite = null;
  lampGlowSprite = null;
  rippleSprite = null;
  beamGradCache.canvas = null;
  beamGradCache.w = 0;
  beamGradCache.h = 0;
});

const isLight = computed(() => props.theme === 'light');
const freshDesk = computed(() => !props.stale && props.desk?.state_meta?.status !== 'stale');
const phase = computed(() => {
  const hour = now.value.getHours();
  const local = hour < 5 ? 'midnight' : hour < 7 ? 'dawn' : hour < 12 ? 'morning'
    : hour < 17 ? 'afternoon' : hour < 19 ? 'dusk' : 'night';
  return freshDesk.value && props.desk?.sky_phase?.phase || local;
});
const daylight = computed(() => !['midnight', 'night'].includes(phase.value));
const heroImg = computed(() => daylight.value ? './scenes/atelier-hero-dawn.webp' : './scenes/atelier-hero-nocturne.webp');
const skyNames: Record<string, string> = { midnight: '深夜', dawn: '黎明', morning: '上午', day: '白天', afternoon: '午后', dusk: '黄昏', night: '夜晚' };
const skyName = computed(() => freshDesk.value && props.desk?.sky_phase?.label || skyNames[phase.value]);
const weather = computed(() => props.stale ? '' : String(props.life?.state?.weather_snapshot?.summary || '').trim());
const precipitation = computed(() => /雪|snow/i.test(weather.value) ? 'snow' : /雨|rain|shower/i.test(weather.value) ? 'rain' : '');
const deskLive = computed(() => freshDesk.value && props.desk?.presence?.status === 'live');
const memoryCount = computed(() => props.status?.records?.entries?.memory?.available);
const postureTitle = computed(() => {
  const p = deskLive.value ? props.desk?.cat_posture : null;
  if (p && (p.label || p.mood_tag)) {
    return [p.label || p.mood_tag, p.ears ? `猫耳·${p.ears}` : '', p.tail ? `尾巴·${p.tail}` : ''].filter(Boolean).join(' · ');
  }
  if (deskLive.value && props.desk?.presence?.activity_kind) return props.desk.presence.activity_kind;
  const lastActivity = props.life?.state?.current_activity;
  return lastActivity ? '上次记录 · ' + lastActivity : '等待活动记录';
});

const voiceExpanded = ref(false);
const postureLine = computed(() => {
  const p = deskLive.value ? props.desk?.cat_posture : null;
  if (p?.line || p?.mood_line) return String(p.line || p.mood_line);
  return daylight.value ? '窗边有光，坐一会儿吧。' : '灯还亮着，刚好等你回来。';
});

const voicePreview = computed(() => {
  const chars = Array.from(postureLine.value);
  return chars.length > 42 ? chars.slice(0, 40).join('') + '…' : postureLine.value;
});
watch(postureLine, () => { voiceExpanded.value = false; });

const warmth = computed(() => !deskLive.value ? null : maybe01(props.desk?.mood?.warmth ?? props.desk?.mood?.valence));
const energy = computed(() => !deskLive.value ? null : maybe01(props.desk?.mood?.energy ?? props.desk?.mood?.arousal));
const curiosity = computed(() => !deskLive.value ? null : maybe01(props.desk?.mood?.curiosity));

function maybe01(v: unknown): number | null {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  if (!Number.isFinite(n)) return null;
  return Math.max(0, Math.min(1, n > 1 ? n / 100 : n));
}

const activity = computed(() => [props.desk?.presence?.activity_kind, props.life?.state?.current_activity, props.desk?.cat_posture?.label].join(' '));
const resting = computed(() => /sleep|rest|小憩|睡|休息|趴着|蜷/i.test(activity.value) || (energy.value ?? 1) < .29);
const reading = computed(() => /read|write|读书|阅读|写/i.test(activity.value));
const resident = computed(() => deskLive.value && !/外出|出门|散步|outdoor|walking/i.test(activity.value));
watch([daylight, precipitation, resident, resting, reading, () => props.desk?.unread_inbox], syncAtmo);

const moodTonePhrase = computed(() => {
  const w = warmth.value;
  const e = energy.value;
  const c = curiosity.value;
  if (w === null && e === null && c === null) {
    return '轻触星盘，查看生活足迹';
  }
  const parts: string[] = [];
  if (w !== null) parts.push(w >= 0.72 ? '暖意盈盈' : w >= 0.45 ? '柔和舒展' : '微凉内敛');
  if (c !== null && c >= 0.65) parts.push('兴致盎然');
  else if (e !== null) parts.push(e >= 0.7 ? '精神轻快' : e >= 0.42 ? '从容宁静' : '安静小憩');
  return parts.join(' · ') || '平静守候';
});

const latestEntry = computed(() => (props.life?.entries || [])[0] || null);
</script>

<template>
  <div class="ps-root" :class="{ 'is-light': isLight }">
    <section ref="heroRef" class="ps-poster" aria-label="窗边书房" :data-sky="phase">
      <div class="ps-hero-art" aria-hidden="true">
        <div class="ps-frame">
          <img :src="heroImg" alt="" />
          <canvas ref="atmoCanvasRef" class="ps-atmo-canvas" />
        </div>
      </div>
      <div class="ps-scrim" aria-hidden="true" />
      <div class="ps-wall">
        <div class="ps-eyebrow">
          <StatusLed :state="deskLive ? 'live' : 'idle'" :size="6" />
          <time class="mono">{{ clockText }}</time>
          <span>{{ skyName }}</span>
          <span v-if="weather" class="ps-weather">{{ weather }}</span>
        </div>
        <div class="ps-greeting">
          <h1 class="ps-voice serif" :class="{ 'is-long': postureLine.length > 30 }">{{ voiceExpanded ? postureLine : voicePreview }}</h1>
          <button v-if="voicePreview !== postureLine" type="button" class="ps-text-link" :aria-expanded="voiceExpanded" @click="voiceExpanded = !voiceExpanded">
            {{ voiceExpanded ? '收起' : '读完这句话' }}
          </button>
        </div>
        <p class="ps-posture serif">{{ postureTitle }}</p>

        <div class="ps-actions">
          <button type="button" class="ps-primary-btn" @click="emit('go', 'desk')">
            <LampDesk :size="14" />
            <span>去看看书桌</span>
            <span v-if="freshDesk && desk?.unread_inbox" class="ps-inbox">待阅 {{ desk.unread_inbox }}</span>
            <ArrowRight :size="14" />
          </button>
          <button type="button" class="ps-text-link" @click="emit('go', 'codex', 'diaries')">
            <BookOpen :size="13" />
            <span>翻开手札</span>
            <ArrowUpRight :size="12" class="ps-link-arrow" />
          </button>
        </div>

        <hr class="ps-hairline" aria-hidden="true" />

        <div class="ps-living">
          <div class="ps-mood-row">
            <LifeAstrolabe
              embedded
              :now="now"
              :clock="clockText"
              :light="isLight"
              :entries="life?.entries ?? empty"
              :warmth="warmth"
              :energy="energy"
              :curiosity="curiosity"
              :updating="updating"
              :stale="stale"
              @sync="emit('sync')"
              @life="emit('go', 'codex', 'life')"
            />
            <div class="ps-mood-copy">
              <div class="ps-kicker mono">
                <span>此刻心境</span>
                <span v-if="!deskLive" class="ps-stale-dot" title="心境数据待重新同步">{{ desk ? '上次同步' : '待同步' }}</span>
              </div>
              <strong class="ps-mood-phrase serif">{{ moodTonePhrase }}</strong>
            </div>
          </div>

          <button v-if="latestEntry" type="button" class="ps-journal" @click="emit('readLife', latestEntry.entry_id || latestEntry.id || '')">
            <div class="ps-kicker mono">
              <BookOpen :size="11" />
              <span>{{ latestEntry?.location || latestEntry?.mood ? [latestEntry?.location, latestEntry?.mood].filter(Boolean).join(' · ') : '生活片段' }}</span>
              <span v-if="latestEntry?.occurred_at" class="ps-meta-right">{{ formatRelativeTime(latestEntry.occurred_at) }}</span>
            </div>
            <blockquote class="ps-codex-quote serif">
              “{{ latestEntry?.thought || latestEntry?.summary || latestEntry?.title || latestEntry?.activity || '书页还留着暖灯的温度，随时翻开记下今天的小事。' }}”
            </blockquote>
            <span class="ps-codex-cta">
              <span>读这段足迹</span>
              <ArrowRight :size="12" />
            </span>
          </button>

        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.ps-root {
  background: var(--bg-canvas);
  flex: 1;
  min-height: 0;
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  padding: 0;
  overflow: hidden;
}

.ps-poster {
  position: relative;
  height: 100%;
  overflow: hidden;
  background: var(--bg-canvas);
}
.ps-hero-art, .ps-scrim, .ps-atmo-canvas {
  position: absolute;
  inset: 0;
  pointer-events: none;
}
.ps-hero-art {
  container-type: size;
  overflow: hidden;
  background: var(--bg-canvas);
}
.ps-frame {
  position: absolute;
  right: 0;
  top: 50%;
  transform: translateY(-50%);
  width: clamp(min(100cqw, 194cqh), 177.78cqh, 149cqw);
  aspect-ratio: 16/9;
  mask-image: linear-gradient(90deg, transparent, #000 28%);
}
.ps-frame img, .ps-atmo-canvas { width: 100%; height: 100%; display: block; }
.ps-atmo-canvas { contain: strict; }
[data-sky="morning"] .ps-frame img { filter: brightness(1.03); }
[data-sky="afternoon"] .ps-frame img { filter: sepia(.08) saturate(1.15); }
[data-sky="night"] .ps-frame img { filter: saturate(1.05); }
[data-sky="dusk"] .ps-frame img { filter: sepia(.48) saturate(1.6) brightness(.84); }
[data-sky="dawn"] .ps-frame img { filter: sepia(.16) saturate(1.2); }
[data-sky="midnight"] .ps-frame img { filter: brightness(.81) saturate(.88); }
.ps-scrim {
  background: linear-gradient(90deg, var(--bg-canvas) 0%, color-mix(in srgb, var(--bg-canvas) 97%, transparent) 31%,
    color-mix(in srgb, var(--bg-canvas) 86%, transparent) 43%, transparent 63%);
}
.ps-wall {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: clamp(13px, 2.1vh, 24px);
  width: min(49%, 660px);
  padding: 32px 3.2vw 32px clamp(32px, 5vw, 100px);
  height: 100%;
  overflow-y: auto;
  overscroll-behavior: contain;
  overflow-wrap: anywhere;
}
.ps-wall > * { flex: none; }
.ps-eyebrow {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin-top: auto;
  font-size: 13px;
  letter-spacing: .08em;
  color: var(--text-secondary);
}
.ps-weather { border-left: 1px solid var(--border-strong); padding-left: 12px; }
.ps-inbox { border-left: 1px solid currentColor; padding-left: 9px; font-size: 12px; }
.ps-voice {
  margin: 0;
  font-size: clamp(28px, 3.1vw, 42px);
  font-weight: 500;
  line-height: 1.42;
  letter-spacing: -0.024em;
  color: var(--text-primary);
  word-break: normal;
  overflow-wrap: break-word;
  text-wrap: balance;
  animation: ps-rise 320ms var(--spring-smooth) 50ms both;
}

.ps-voice.is-long { font-size: clamp(21px, 2.1vw, 30px); }
.ps-posture {
  margin: 0;
  font-size: 15px;
  line-height: 1.5;
  color: var(--text-secondary);
  animation: ps-rise 320ms var(--spring-smooth) 95ms both;
}

.ps-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 14px 16px;
  margin-top: 2px;
  animation: ps-rise 320ms var(--spring-smooth) 140ms both;
}

.ps-primary-btn {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-height: 40px;
  padding: 0 16px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--accent-gold) 42%, transparent);
  background: var(--text-primary);
  color: var(--bg-canvas);
  font-size: 14px;
  font-weight: 600;
  letter-spacing: 0.02em;
  cursor: pointer;
  transition: transform 160ms var(--ease-out), opacity 160ms ease;
}
.ps-primary-btn:hover { opacity: 0.9; transform: translateY(-1px); }
.ps-primary-btn:active { transform: scale(0.96); }

.ps-text-link {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 0;
  border: 0;
  border-bottom: 1px solid color-mix(in srgb, var(--text-primary) 22%, transparent);
  background: transparent;
  color: var(--text-secondary);
  font-size: 14px;
  font-weight: 500;
  cursor: pointer;
  transition: color 160ms var(--ease-out), border-color 160ms var(--ease-out);
}
.ps-text-link:hover {
  color: var(--text-primary);
  border-bottom-color: var(--accent-gold);
}
.ps-link-arrow {
  opacity: 0.66;
  transition: transform 180ms var(--ease-out), opacity 180ms ease;
}
.ps-text-link:hover .ps-link-arrow {
  opacity: 1;
  transform: translate(2px, -2px);
}
.ps-primary-btn:focus-visible,
.ps-text-link:focus-visible,
.ps-journal:focus-visible,
.ps-arc-inline:focus-visible {
  outline: 1.5px solid var(--accent-cyan);
  outline-offset: 2px;
}

.ps-hairline {
  width: 100%;
  height: 1px;
  margin: 4px 0 2px;
  border: 0;
  background: color-mix(in srgb, var(--text-primary) 14%, transparent);
  animation: ps-rise 280ms var(--spring-smooth) 185ms both;
}

.ps-living {
  margin-bottom: auto;
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-width: 0;
  animation: ps-rise 340ms var(--spring-smooth) 220ms both;
}

.ps-mood-row {
  display: flex;
  align-items: center;
  gap: 14px;
  min-width: 0;
}

.ps-mood-row :deep(.ps-astrolabe.is-embedded) {
  width: 76px;
  height: 76px;
}

.ps-mood-copy {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
  flex: 1;
}

.ps-kicker {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.12em;
  color: var(--accent-gold);
}
.ps-meta-right {
  margin-left: auto;
  color: var(--text-muted);
  letter-spacing: 0.04em;
  font-variant-numeric: tabular-nums;
}
.ps-stale-dot {
  margin-left: auto;
  font-size: 12px;
  font-weight: 500;
  color: var(--text-muted);
}

.ps-mood-phrase {
  font-size: 15.5px;
  font-weight: 500;
  line-height: 1.3;
  color: var(--text-primary);
}

.ps-journal {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
  min-width: 0;
}

.ps-codex-quote {
  margin: 0;
  font-size: 15px;
  line-height: 1.56;
  color: var(--text-secondary);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  transition: color 180ms var(--ease-out);
}
.ps-journal:hover .ps-codex-quote {
  color: var(--text-primary);
}

.ps-codex-cta {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  font-weight: 500;
  color: var(--accent-gold);
  transition: gap 180ms var(--ease-out);
}
.ps-journal:hover .ps-codex-cta {
  gap: 9px;
}

@keyframes ps-rise {
  from {
    opacity: 0;
    transform: translateY(10px);
  }
  to {
    opacity: 1;
    transform: none;
  }
}

@media (max-height: 690px) {
  .ps-wall { gap: 12px; padding-block: 22px; }
  .ps-voice { font-size: clamp(26px, 2.7vw, 34px); }
  .ps-mood-row :deep(.ps-astrolabe.is-embedded) { width: 62px; height: 62px; }
  .ps-living { gap: 12px; }
}
@media (max-width: 820px), (max-aspect-ratio: 11/10) {
  .ps-root { overflow-y: auto; }
  .ps-poster { flex: none; height: auto; }
  .ps-hero-art { position: relative; height: clamp(232px, 52vw, 520px); }
  .ps-frame { width: max(100cqw, 177.78cqh); mask-image: none; }
  .ps-scrim {
    height: clamp(232px, 52vw, 520px);
    background: linear-gradient(0deg, var(--bg-canvas), transparent 12%);
  }
  .ps-wall { height: auto; width: 100%; padding: 12px clamp(22px, 6vw, 56px) 32px; gap: 16px; overflow: visible; }
  .ps-actions { gap: 12px; }
}
@media (max-width: 410px) {
  .ps-primary-btn { padding: 0 10px; gap: 5px; }
  .ps-primary-btn, .ps-text-link { font-size: 13px; }
  .ps-link-arrow { display: none; }
}
@media (prefers-reduced-motion: reduce) {
  .ps-hero-art img,
  .ps-eyebrow,
  .ps-voice,
  .ps-posture,
  .ps-actions,
  .ps-hairline,
  .ps-living {
    animation: none;
  }
}
</style>
