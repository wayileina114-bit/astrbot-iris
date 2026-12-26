<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { ArrowRight, ArrowUpRight, BookOpen, LampDesk, MapPin, Orbit, Sparkles } from '@lucide/vue';
import { formatClockNow, formatRelativeTime, type ThemePolarity } from '@shared/bridge';
import type { DeskState, LifeOverview, StatusPayload } from '@shared/types';
import StatusLed from '@shared/components/StatusLed.vue';
import LifeAstrolabe from './LifeAstrolabe.vue';

const empty: never[] = [];

const props = defineProps<{
  theme: ThemePolarity;
  updating: boolean;
  stale: boolean;
  status: StatusPayload | null;
  desk: DeskState | null;
  life: LifeOverview | null;
}>();

const emit = defineEmits<{
  sync: [];
  go: [instrument: 'desk' | 'mri' | 'codex' | 'rack', sub?: string];
}>();

const heroRef = ref<HTMLElement | null>(null);
const atmoCanvasRef = ref<HTMLCanvasElement | null>(null);

const now = ref(new Date());
const clockText = ref(formatClockNow().slice(0, 5));
let timer: ReturnType<typeof setTimeout> | undefined;
function syncClock() {
  clearTimeout(timer);
  if (document.hidden) return;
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
let atmoRaf: number | null = null;
let atmoStart = 0;
let atmoRo: ResizeObserver | undefined;
let atmoIo: IntersectionObserver | undefined;

function drawAtmoFrame(tSec: number) {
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

  if (isLight.value) {
    // Dawn: whisper-soft diagonal Tyndall sunbeam shafts + golden dust motes
    ctx.save();
    const beams = [
      { x1: w * 0.56, x2: w * 0.72, alpha: 0.09 },
      { x1: w * 0.74, x2: w * 0.88, alpha: 0.075 },
      { x1: w * 0.88, x2: w * 0.99, alpha: 0.05 },
    ];
    for (let i = 0; i < beams.length; i++) {
      const b = beams[i];
      const breathe = 0.85 + 0.15 * Math.sin(tSec * 0.45 + i * 1.9);
      const grad = ctx.createLinearGradient(b.x1, 0, b.x2 - w * 0.14, h);
      grad.addColorStop(0, `rgba(255, 224, 150, ${(b.alpha * breathe).toFixed(4)})`);
      grad.addColorStop(0.55, `rgba(255, 232, 178, ${(b.alpha * 0.48 * breathe).toFixed(4)})`);
      grad.addColorStop(1, 'rgba(255, 232, 178, 0)');
      ctx.fillStyle = grad;
      ctx.beginPath();
      ctx.moveTo(b.x1, 0);
      ctx.lineTo(b.x2, 0);
      ctx.lineTo(b.x2 - w * 0.18, h);
      ctx.lineTo(b.x1 - w * 0.18, h);
      ctx.closePath();
      ctx.fill();
    }
    for (const m of dawnMotes) {
      const px = ((m.x + m.vx * tSec + Math.sin(tSec * 0.5 + m.phase) * 0.012) - 0.42 + 0.53) % 0.53 + 0.42;
      const py = ((m.y + m.vy * tSec) % 1 + 1) % 1;
      const alpha = (0.28 + 0.34 * Math.sin(tSec * m.speed + m.phase)) * Math.min(1, (px - 0.40) / 0.14);
      if (alpha <= 0.02) continue;
      const cx = px * w;
      const cy = py * h;
      const g = ctx.createRadialGradient(cx, cy, 0, cx, cy, m.r * 3.1);
      g.addColorStop(0, `rgba(255, 225, 146, ${alpha.toFixed(3)})`);
      g.addColorStop(1, 'rgba(255, 225, 146, 0)');
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.arc(cx, cy, m.r * 3.1, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
    return;
  }

  // Nocturne: warm breathing desk-lamp glow centered on actual brass bulb (x=88%, y=66%)
  ctx.save();
  const lampAlpha = 0.072 + 0.03 * Math.sin(tSec * 0.65);
  const lamp = ctx.createRadialGradient(w * 0.88, h * 0.66, 6, w * 0.88, h * 0.66, Math.max(w, h) * 0.28);
  lamp.addColorStop(0, `rgba(240, 189, 110, ${(lampAlpha * 1.45).toFixed(4)})`);
  lamp.addColorStop(0.42, `rgba(240, 189, 110, ${(lampAlpha * 0.52).toFixed(4)})`);
  lamp.addColorStop(1, 'rgba(240, 189, 110, 0)');
  ctx.fillStyle = lamp;
  ctx.fillRect(0, 0, w, h);

  // Horizontal moonlight shimmer ripples strictly inside lake band (x: 50%..97%, y: 58%..82%)
  ctx.lineCap = 'round';
  for (const rp of lakeRipples) {
    const wave = Math.sin(tSec * rp.speed + rp.phase);
    const alpha = 0.06 + 0.11 * (wave * 0.5 + 0.5);
    const cx = Math.min(0.92, Math.max(0.55, rp.x + wave * 0.01)) * w;
    const cy = Math.min(0.81, Math.max(0.59, rp.y)) * h;
    const hw = rp.w * w * (0.85 + 0.15 * Math.cos(tSec * 0.8 + rp.phase));
    const x1 = Math.max(w * 0.5, cx - hw);
    const x2 = Math.min(w * 0.97, cx + hw);
    if (x2 <= x1 + 2) continue;
    const lg = ctx.createLinearGradient(x1, cy, x2, cy);
    lg.addColorStop(0, 'rgba(200, 214, 255, 0)');
    lg.addColorStop(0.5, `rgba(206, 222, 255, ${alpha.toFixed(3)})`);
    lg.addColorStop(1, 'rgba(200, 214, 255, 0)');
    ctx.strokeStyle = lg;
    ctx.lineWidth = 1.25;
    ctx.beginPath();
    ctx.moveTo(x1, cy);
    ctx.lineTo(x2, cy);
    ctx.stroke();
  }

  // Drifting starlight & firefly motes
  for (const m of nocturneMotes) {
    const px = ((m.x + m.vx * tSec + Math.sin(tSec * 0.45 + m.phase) * 0.01) - 0.36 + 0.62) % 0.62 + 0.36;
    const py = ((m.y + m.vy * tSec) % 0.94 + 0.94) % 0.94;
    const twinkle = 0.24 + 0.58 * (Math.sin(tSec * m.speed + m.phase) * 0.5 + 0.5);
    const edgeFade = Math.min(1, Math.max(0, (px - 0.36) / 0.14));
    const alpha = twinkle * edgeFade;
    if (alpha <= 0.02) continue;
    const cx = px * w;
    const cy = py * h;
    const rgb = m.gold ? '240, 189, 110' : '200, 210, 255';
    const gr = m.r * 3.4;
    const g = ctx.createRadialGradient(cx, cy, 0, cx, cy, gr);
    g.addColorStop(0, `rgba(${rgb}, ${alpha.toFixed(3)})`);
    g.addColorStop(0.35, `rgba(${rgb}, ${(alpha * 0.38).toFixed(3)})`);
    g.addColorStop(1, `rgba(${rgb}, 0)`);
    ctx.fillStyle = g;
    ctx.beginPath();
    ctx.arc(cx, cy, gr, 0, Math.PI * 2);
    ctx.fill();
  }
  ctx.restore();
}

function stopAtmo() {
  if (atmoRaf !== null) {
    cancelAnimationFrame(atmoRaf);
    atmoRaf = null;
  }
}

function tickAtmo(ts: number) {
  atmoRaf = null;
  if (document.hidden || !heroInView || reducedMotion) return;
  if (!atmoStart) atmoStart = ts;
  drawAtmoFrame((ts - atmoStart) / 1000);
  atmoRaf = requestAnimationFrame(tickAtmo);
}

function syncAtmo() {
  stopAtmo();
  if (reducedMotion) {
    drawAtmoFrame(1.4);
    return;
  }
  if (!document.hidden && heroInView) {
    atmoRaf = requestAnimationFrame(tickAtmo);
  }
}

function onReducedMotionChange(ev: MediaQueryListEvent) {
  reducedMotion = ev.matches;
  syncAtmo();
}

function onVisibilityChange() {
  syncClock();
  syncAtmo();
}

onMounted(() => {
  syncClock();
  document.addEventListener('visibilitychange', onVisibilityChange);
  reduceMotionMq?.addEventListener?.('change', onReducedMotionChange);
  if (heroRef.value && typeof ResizeObserver === 'function') {
    atmoRo = new ResizeObserver(() => drawAtmoFrame((performance.now() - (atmoStart || performance.now())) / 1000));
    atmoRo.observe(heroRef.value);
  }
  if (heroRef.value && typeof IntersectionObserver === 'function') {
    atmoIo = new IntersectionObserver((entries) => {
      heroInView = entries.some((en) => en.isIntersecting);
      syncAtmo();
    }, { threshold: 0.05 });
    atmoIo.observe(heroRef.value);
  }
  syncAtmo();
});
onBeforeUnmount(() => {
  clearTimeout(timer);
  stopAtmo();
  atmoRo?.disconnect();
  atmoIo?.disconnect();
  document.removeEventListener('visibilitychange', onVisibilityChange);
  reduceMotionMq?.removeEventListener?.('change', onReducedMotionChange);
});

const isLight = computed(() => props.theme === 'light');
watch(isLight, () => drawAtmoFrame((performance.now() - (atmoStart || performance.now())) / 1000));
const heroImg = computed(() =>
  isLight.value ? './scenes/atelier-hero-dawn.webp' : './scenes/atelier-hero-nocturne.webp',
);

const deskLive = computed(() => !props.stale && props.desk?.state_meta?.status !== 'stale' &&
  props.desk?.presence?.status === 'live');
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

const postureLine = computed(() => {
  const p = deskLive.value ? props.desk?.cat_posture : null;
  if (p?.line || p?.mood_line) return String(p.line || p.mood_line);
  return '随时听见主人的声音，灯还暖暖亮着。';
});

// Keep real clock truthful; adapt sky caption only when scene polarity visually clashes (e.g. "暮光 · 靛蓝" over bright morning window).
const rawSkyLabel = computed(() => props.desk?.sky_phase?.label?.trim() || '');
const displaySkyLabel = computed(() => {
  const raw = rawSkyLabel.value;
  if (!raw) return isLight.value ? '晨光 · 澄明' : '静夜 · 守候';
  if (isLight.value && /暮|夜|靛|星|子夜|晚|暗|凌晨/.test(raw)) return '晨光 · 澄明';
  if (!isLight.value && /晨|朝|午|晴空|日光/.test(raw)) return '静夜 · 守候';
  return raw;
});
const skyTitle = computed(() =>
  rawSkyLabel.value && rawSkyLabel.value !== displaySkyLabel.value
    ? `当前画面氛围 · 实际时段：${rawSkyLabel.value}`
    : undefined,
);

const warmth = computed(() => !deskLive.value ? null : maybe01(props.desk?.mood?.warmth ?? props.desk?.mood?.valence));
const energy = computed(() => !deskLive.value ? null : maybe01(props.desk?.mood?.energy ?? props.desk?.mood?.arousal));
const curiosity = computed(() => !deskLive.value ? null : maybe01(props.desk?.mood?.curiosity));

function maybe01(v: unknown): number | null {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  if (!Number.isFinite(n)) return null;
  return Math.max(0, Math.min(1, n > 1 ? n / 100 : n));
}

function pctText(v: number | null): string {
  return v === null ? '—' : `${Math.round(v * 100)}%`;
}

const moodTonePhrase = computed(() => {
  const w = warmth.value;
  const e = energy.value;
  const c = curiosity.value;
  if (w === null && e === null && c === null) {
    return isLight.value ? '晨意安然，随时听见你的声音' : '灯火轻软，安静陪在书桌旁';
  }
  const parts: string[] = [];
  if (w !== null) parts.push(w >= 0.72 ? '暖意盈盈' : w >= 0.45 ? '柔和舒展' : '微凉内敛');
  if (c !== null && c >= 0.65) parts.push('兴致盎然');
  else if (e !== null) parts.push(e >= 0.7 ? '精神轻快' : e >= 0.42 ? '从容宁静' : '安静小憩');
  return parts.join(' · ') || '平静守候';
});

const moodPills = computed(() => [
  { key: 'warmth', label: '温暖', tone: 'gold', val: warmth.value, note: warmth.value == null ? '待同步' : warmth.value >= 0.7 ? '柔和亲近' : warmth.value >= 0.45 ? '舒缓平静' : '微凉安静' },
  { key: 'energy', label: '活力', tone: 'ok', val: energy.value, note: energy.value == null ? '待同步' : energy.value >= 0.7 ? '轻快饱满' : energy.value >= 0.42 ? '匀称平稳' : '慵懒放松' },
  { key: 'curiosity', label: '好奇', tone: 'cyan', val: curiosity.value, note: curiosity.value == null ? '待同步' : curiosity.value >= 0.68 ? '想再探探' : curiosity.value >= 0.42 ? '淡淡留意' : '收拢思绪' },
]);

const latestEntry = computed(() => (props.life?.entries || [])[0] || null);
const activeArc = computed(() => props.life?.active_obsessions?.[0] || props.desk?.obsession || props.desk?.active_obsessions?.[0] || null);
</script>

<template>
  <div class="ps-root" :class="{ 'is-light': isLight }">
    <!-- Zero-Box, Zero-Dock, Zero-Seam Continuous Living Poster -->
    <section
      ref="heroRef"
      class="ps-poster"
      aria-label="栖息主舞台"
    >
      <div class="ps-hero-art" aria-hidden="true">
        <img :src="heroImg" alt="" />
      </div>
      <div class="ps-scrim" aria-hidden="true" />
      <canvas ref="atmoCanvasRef" class="ps-atmo-canvas" aria-hidden="true" />

      <!-- ALL typography & living readouts stay strictly inside the artist's left negative-space wall -->
      <div class="ps-wall">
        <div class="ps-eyebrow mono">
          <StatusLed :state="deskLive ? 'live' : 'idle'" :size="6" />
          <span>NO. 01</span>
          <span class="ps-sep">·</span>
          <span>OBSERVATORY</span>
          <span class="ps-sep">·</span>
          <span class="ps-clock">{{ clockText }}</span>
          <span class="ps-sep">·</span>
          <span class="ps-sky" :title="skyTitle">{{ displaySkyLabel }}</span>
          <span class="ps-memory">记忆 <span>{{ memoryCount ?? '—' }}</span></span>
          <span v-if="desk?.unread_inbox" class="ps-inbox">未读 {{ desk.unread_inbox }}</span>
        </div>

        <h1 class="ps-voice serif">{{ postureLine }}</h1>
        <p class="ps-posture serif">{{ postureTitle }}</p>

        <div class="ps-actions">
          <button type="button" class="ps-primary-btn" @click="emit('go', 'desk')">
            <LampDesk :size="14" />
            <span>共享书桌</span>
          </button>
          <button type="button" class="ps-text-link" @click="emit('go', 'mri')">
            <Orbit :size="13" />
            <span>潜意识 MRI</span>
            <ArrowUpRight :size="12" class="ps-link-arrow" />
          </button>
          <button type="button" class="ps-text-link" @click="emit('go', 'codex')">
            <BookOpen :size="13" />
            <span>手札典籍</span>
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
                <Sparkles :size="11" />
                <span>此刻心境</span>
                <span v-if="!deskLive" class="ps-stale-dot" title="心境数据待重新同步">{{ desk ? '上次同步' : '待同步' }}</span>
              </div>
              <strong class="ps-mood-phrase serif">{{ moodTonePhrase }}</strong>
              <div class="ps-mood-pills" aria-label="情绪底色">
                <span
                  v-for="pill in moodPills"
                  :key="pill.key"
                  class="ps-mood-pill"
                  :class="`is-${pill.tone}`"
                  :title="`${pill.label}：${pctText(pill.val)}（${pill.note}）`"
                >
                  <i aria-hidden="true" />
                  <span>{{ pill.label }}</span>
                  <em class="ps-pill-tip mono">{{ pctText(pill.val) }}</em>
                </span>
              </div>
            </div>
          </div>

          <button type="button" class="ps-journal" @click="emit('go', 'codex', 'diaries')">
            <div class="ps-kicker mono">
              <BookOpen :size="11" />
              <span>{{ latestEntry?.location || latestEntry?.mood ? [latestEntry?.location, latestEntry?.mood].filter(Boolean).join(' · ') : '最新手札' }}</span>
              <span v-if="latestEntry?.occurred_at" class="ps-meta-right">{{ formatRelativeTime(latestEntry.occurred_at) }}</span>
            </div>
            <blockquote class="ps-codex-quote serif">
              “{{ latestEntry?.thought || latestEntry?.summary || latestEntry?.title || latestEntry?.activity || '书页还留着暖灯的温度，随时翻开记下今天的小事。' }}”
            </blockquote>
            <span class="ps-codex-cta">
              <span>翻开手札</span>
              <ArrowRight :size="12" />
            </span>
          </button>

          <button
            v-if="activeArc"
            type="button"
            class="ps-arc-inline"
            @click="emit('go', 'codex', 'life')"
          >
            <span class="ps-arc-k mono">关注</span>
            <span class="truncate">{{ activeArc.title || activeArc.topic }}</span>
            <ArrowRight :size="11" />
          </button>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.ps-root {
  flex: 1;
  min-height: 0;
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  padding: 0;
  overflow: hidden;
}

/* Continuous Full-Bleed Canvas — Zero Box, Zero Dock, Zero Vertical Seam */
.ps-poster {
  position: relative;
  flex: 1;
  min-height: 0;
  width: 100%;
  display: flex;
  align-items: center;
  overflow: hidden;
  background: var(--bg-canvas);
}

.ps-hero-art {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
  overflow: hidden;
}

@keyframes ps-ken-burns {
  from { transform: scale(1.01) translate3d(0, 0, 0); }
  to { transform: scale(1.045) translate3d(-0.8%, -0.4%, 0); }
}

.ps-hero-art img {
  animation: ps-ken-burns 26s ease-in-out infinite alternate;
  transform-origin: right center;
  width: 100%;
  height: 100%;
  object-fit: cover;
  object-position: right center;
  display: block;
}

/* Whisper-soft feathered left scrim (>=7:1 contrast, zero visible vertical seam) */
.ps-scrim {
  position: absolute;
  inset: 0;
  pointer-events: none;
  z-index: 1;
  background: linear-gradient(
    90deg,
    var(--bg-canvas) 0%,
    color-mix(in srgb, var(--bg-canvas) 82%, transparent) 38%,
    transparent 62%
  );
}

.ps-atmo-canvas {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
  contain: strict;
  z-index: 1;
}

/* Left negative-space wall — strictly <= 44% width, keeping x:48%-100% pure unobstructed art */
.ps-wall {
  position: relative;
  z-index: 2;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 16px;
  width: 100%;
  max-width: min(44%, 520px);
  padding: clamp(24px, 4.5vh, 52px) clamp(20px, 2.8vw, 36px) clamp(24px, 4.5vh, 52px) clamp(24px, 4vw, 56px);
  box-sizing: border-box;
}

.ps-eyebrow {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  letter-spacing: 0.13em;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
  animation: ps-rise 300ms var(--spring-smooth) 0ms both;
}
.ps-sep { opacity: 0.42; }
.ps-clock { color: var(--text-secondary); }
.ps-sky { color: var(--accent-gold); }
.ps-inbox {
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--accent-gold-soft);
  color: var(--accent-gold);
  letter-spacing: 0.04em;
}

.ps-voice {
  margin: 0;
  font-size: clamp(26px, 3vw, 40px);
  font-weight: 500;
  line-height: 1.24;
  letter-spacing: -0.024em;
  color: var(--text-primary);
  word-break: keep-all;
  overflow-wrap: break-word;
  text-wrap: pretty;
  animation: ps-rise 320ms var(--spring-smooth) 50ms both;
}

.ps-posture {
  margin: 0;
  font-size: 14px;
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
  height: 34px;
  padding: 0 16px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--accent-gold) 42%, transparent);
  background: var(--text-primary);
  color: var(--bg-canvas);
  font-size: 12.5px;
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
  font-size: 12px;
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
  font-size: 10.5px;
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
  font-size: 10px;
  font-weight: 500;
  color: var(--text-muted);
}

.ps-mood-phrase {
  font-size: 15.5px;
  font-weight: 500;
  line-height: 1.3;
  color: var(--text-primary);
}

.ps-mood-pills {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.ps-mood-pill {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--bg-surface) 64%, transparent);
  font-size: 11px;
  color: var(--text-secondary);
  transition: border-color 180ms var(--ease-out), background-color 180ms var(--ease-out);
}
.ps-mood-pill i {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  flex-shrink: 0;
}
.ps-mood-pill.is-gold i { background: var(--accent-gold); }
.ps-mood-pill.is-ok i { background: var(--status-ok); }
.ps-mood-pill.is-cyan i { background: var(--accent-cyan); }
.ps-pill-tip {
  max-width: 0;
  opacity: 0;
  overflow: hidden;
  font-style: normal;
  font-size: 10.5px;
  color: var(--text-primary);
  margin-left: 0;
  font-variant-numeric: tabular-nums;
  transition: max-width 200ms var(--ease-out), opacity 180ms var(--ease-out), margin-left 200ms var(--ease-out);
}
.ps-mood-pill:hover,
.ps-mood-row:hover .ps-mood-pill {
  border-color: var(--border-strong);
}
.ps-mood-pill:hover .ps-pill-tip {
  max-width: 40px;
  opacity: 1;
  margin-left: 2px;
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
  font-size: 13.5px;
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
  font-size: 11.5px;
  font-weight: 500;
  color: var(--accent-gold);
  transition: gap 180ms var(--ease-out);
}
.ps-journal:hover .ps-codex-cta {
  gap: 9px;
}

.ps-arc-inline {
  align-self: flex-start;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  padding: 3px 10px 3px 6px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--accent-gold) 28%, var(--border-subtle));
  background: color-mix(in srgb, var(--accent-gold-soft) 72%, transparent);
  color: var(--text-primary);
  font-size: 11px;
  cursor: pointer;
  transition: border-color 160ms var(--ease-out);
}
.ps-arc-inline:hover {
  border-color: var(--accent-gold);
}
.ps-arc-k {
  padding: 0 5px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--accent-gold) 20%, transparent);
  color: var(--accent-gold);
  font-size: 9.5px;
  flex-shrink: 0;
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

/* Strict vertical rhythm budget for 960x620 Launcher embed (zero scroll guaranteed) */
@media (max-height: 760px) and (min-width: 760px) {
  .ps-wall {
    gap: 10px;
    padding: 20px 28px;
  }
  .ps-eyebrow { font-size: 10.5px; letter-spacing: 0.11em; }
  .ps-voice { font-size: clamp(22px, 2.7vw, 32px); line-height: 1.2; }
  .ps-posture { font-size: 13px; }
  .ps-actions { gap: 12px; margin-top: 0; }
  .ps-primary-btn { height: 32px; padding: 0 14px; font-size: 12px; }
  .ps-hairline { margin: 2px 0; }
  .ps-living { gap: 10px; }
  .ps-mood-row { gap: 12px; }
  .ps-mood-row :deep(.ps-astrolabe.is-embedded) {
    width: 64px;
    height: 64px;
  }
  .ps-mood-phrase { font-size: 14px; }
  .ps-codex-quote { font-size: 12.5px; line-height: 1.48; -webkit-line-clamp: 2; }
  .ps-codex-cta { font-size: 11px; }
}

/* Mobile / narrow portrait: stack pure window art top, editorial + living column below */
@media (max-width: 759px) {
  .ps-root { overflow-y: auto; }
  .ps-poster {
    flex-direction: column;
    align-items: stretch;
    flex: none;
  }
  .ps-hero-art {
    position: relative;
    height: 210px;
    flex-shrink: 0;
  }
  .ps-scrim {
    bottom: auto;
    height: 210px;
    background: linear-gradient(180deg, transparent 55%, var(--bg-canvas) 100%);
  }
  .ps-atmo-canvas {
    bottom: auto;
    height: 210px;
  }
  .ps-wall {
    max-width: 100%;
    padding: 18px 20px 26px;
    gap: 12px;
  }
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
