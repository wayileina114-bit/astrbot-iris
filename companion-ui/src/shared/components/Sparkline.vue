<script setup lang="ts">
import { computed, ref } from 'vue';

const props = withDefaults(
  defineProps<{
    values: number[];
    stroke?: string;
    fill?: string;
    min?: number;
    max?: number;
    height?: number;
    label?: string;
    unit?: string;
    decimals?: number;
    showMeta?: boolean;
  }>(),
  {
    stroke: 'var(--accent-indigo)',
    fill: 'var(--accent-indigo-soft)',
    height: 52,
    unit: '',
    decimals: 0,
    showMeta: false,
  },
);

const gradId = `od-sg-${Math.random().toString(36).slice(2, 9)}`;
const wrapRef = ref<HTMLElement | null>(null);
const hoverIdx = ref<number | null>(null);

const W = 240;
const H = 56;
const PAD_Y = 6;
const PAD_X = 6;

const series = computed(() =>
  props.values.filter((v) => typeof v === 'number' && Number.isFinite(v)),
);

function fmt(v: number): string {
  const rounded = props.decimals > 0 ? v.toFixed(props.decimals) : String(Math.round(v));
  return `${rounded}${props.unit}`;
}

const stats = computed(() => {
  const vals = series.value;
  if (!vals.length) return null;
  const lo = Math.min(...vals);
  const hi = Math.max(...vals);
  const avg = vals.reduce((a, b) => a + b, 0) / vals.length;
  const last = vals[vals.length - 1];
  return { lo, hi, avg, last, count: vals.length };
});

const geometry = computed(() => {
  const vals = series.value;
  if (vals.length < 2) return null;
  const domLo = props.min ?? Math.min(...vals);
  const domHi = props.max ?? Math.max(...vals);
  const span = Math.max(domHi - domLo, 1e-6);
  const coords = vals.map((v, idx) => {
    const x = PAD_X + (idx / (vals.length - 1)) * (W - PAD_X * 2);
    const xPct = (x / W) * 100;
    const yRatio = (v - domLo) / span;
    const y = H - PAD_Y - yRatio * (H - PAD_Y * 2);
    const yPct = (y / H) * 100;
    return { x, y, xPct, yPct, v };
  });
  const line = `M ${coords.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' L ')}`;
  const area = `${line} L ${(W - PAD_X).toFixed(1)},${H} L ${PAD_X},${H} Z`;
  const last = coords[coords.length - 1];
  return {
    coords,
    line,
    area,
    domLo,
    domHi,
    mid: (domLo + domHi) / 2,
    last,
  };
});

const activePoint = computed(() => {
  const g = geometry.value;
  if (!g) return null;
  if (hoverIdx.value !== null && g.coords[hoverIdx.value]) {
    return { ...g.coords[hoverIdx.value], idx: hoverIdx.value, hovered: true };
  }
  return { ...g.last, idx: g.coords.length - 1, hovered: false };
});

function onMove(e: MouseEvent) {
  const g = geometry.value;
  const el = wrapRef.value;
  if (!g || !el) return;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0) return;
  const frac = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
  hoverIdx.value = Math.round(frac * (g.coords.length - 1));
}

const a11yLabel = computed(() => {
  const s = stats.value;
  const name = props.label || '趋势图';
  if (!s) return `${name}：暂无数据`;
  if (activePoint.value?.hovered) {
    return `${name}，第 ${activePoint.value.idx + 1} / ${s.count} 点，当前 ${fmt(activePoint.value.v)}`;
  }
  return `${name}，最新 ${fmt(s.last)}，最小 ${fmt(s.lo)}，最大 ${fmt(s.hi)}，平均 ${fmt(s.avg)}`;
});

function onLeave() {
  hoverIdx.value = null;
}

function onKeydown(e: KeyboardEvent) {
  const g = geometry.value;
  if (!g) return;
  const lastIdx = g.coords.length - 1;
  if (e.key === 'ArrowLeft') {
    e.preventDefault();
    hoverIdx.value = hoverIdx.value === null ? lastIdx : Math.max(0, hoverIdx.value - 1);
  } else if (e.key === 'ArrowRight') {
    e.preventDefault();
    hoverIdx.value = hoverIdx.value === null ? 0 : Math.min(lastIdx, hoverIdx.value + 1);
  } else if (e.key === 'Home') {
    e.preventDefault();
    hoverIdx.value = 0;
  } else if (e.key === 'End') {
    e.preventDefault();
    hoverIdx.value = lastIdx;
  } else if (e.key === 'Escape' && hoverIdx.value !== null) {
    e.preventDefault();
    e.stopPropagation();
    hoverIdx.value = null;
  }
}
</script>

<template>
  <div class="od-spark-wrap">
    <div v-if="showMeta && stats" class="od-spark-meta">
      <span v-if="label" class="od-spark-label">{{ label }}</span>
      <span class="od-spark-readout mono tabular">
        <template v-if="activePoint?.hovered">
          <span class="od-spark-idx">#{{ activePoint.idx + 1 }}/{{ stats.count }}</span>
          <strong :style="{ color: stroke }">{{ fmt(activePoint.v) }}</strong>
        </template>
        <template v-else>
          <strong :style="{ color: stroke }">{{ fmt(stats.last) }}</strong>
          <span class="od-spark-sub">均 {{ fmt(stats.avg) }}</span>
        </template>
      </span>
    </div>

    <div
      ref="wrapRef"
      class="od-spark-plot"
      :style="{ height: `${height}px` }"
      tabindex="0"
      role="img"
      :aria-label="a11yLabel"
      @mousemove="onMove"
      @mouseleave="onLeave"
      @blur="onLeave"
      @keydown="onKeydown"
    >
      <svg
        class="od-spark"
        :viewBox="`0 0 ${W} ${H}`"
        preserveAspectRatio="none"
        aria-hidden="true"
      >
        <defs>
          <linearGradient :id="gradId" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" :stop-color="stroke" stop-opacity="0.24" />
            <stop offset="100%" :stop-color="stroke" stop-opacity="0.02" />
          </linearGradient>
        </defs>
        <template v-if="geometry">
          <line :x1="0" :y1="PAD_Y" :x2="W" :y2="PAD_Y" class="od-spark-grid" vector-effect="non-scaling-stroke" />
          <line :x1="0" :y1="H / 2" :x2="W" :y2="H / 2" class="od-spark-grid is-mid" vector-effect="non-scaling-stroke" />
          <line :x1="0" :y1="H - PAD_Y" :x2="W" :y2="H - PAD_Y" class="od-spark-grid" vector-effect="non-scaling-stroke" />
          <path :d="geometry.area" :fill="`url(#${gradId})`" />
          <path
            :d="geometry.line"
            fill="none"
            :stroke="stroke"
            stroke-width="1.8"
            stroke-linecap="round"
            stroke-linejoin="round"
            vector-effect="non-scaling-stroke"
          />
        </template>
        <line
          v-else
          x1="0"
          :y1="H / 2"
          :x2="W"
          :y2="H / 2"
          class="od-spark-grid"
          vector-effect="non-scaling-stroke"
        />
      </svg>

      <!-- Crisp HTML crosshair & round marker (never stretched oval) -->
      <span
        v-if="activePoint?.hovered"
        class="od-spark-cross"
        :style="{ left: `${activePoint.xPct}%` }"
        aria-hidden="true"
      />
      <span
        v-if="activePoint"
        class="od-spark-dot"
        :class="{ 'is-hover': activePoint.hovered }"
        :style="{
          left: `${activePoint.xPct}%`,
          top: `${activePoint.yPct}%`,
          background: stroke,
        }"
        aria-hidden="true"
      />

      <!-- Subtle right-edge scale bounds -->
      <span v-if="geometry && showMeta" class="od-spark-bound is-hi mono tabular">{{ fmt(geometry.domHi) }}</span>
      <span v-if="geometry && showMeta" class="od-spark-bound is-lo mono tabular">{{ fmt(geometry.domLo) }}</span>
    </div>
  </div>
</template>

<style scoped>
.od-spark-wrap {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}
.od-spark-meta {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
}
.od-spark-label {
  font-size: 11.5px;
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.od-spark-readout {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  font-size: 11px;
  white-space: nowrap;
  flex-shrink: 0;
}
.od-spark-readout strong {
  font-size: 12px;
  font-weight: 650;
}
.od-spark-sub,
.od-spark-idx {
  color: var(--text-muted);
  font-size: 11px;
}
.od-spark-plot {
  position: relative;
  width: 100%;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  overflow: hidden;
  cursor: crosshair;
}
.od-spark-plot:focus-visible {
  outline: 2px solid var(--border-focus);
  outline-offset: 2px;
}
.od-spark {
  display: block;
  width: 100%;
  height: 100%;
}
.od-spark-grid {
  stroke: var(--border-subtle);
  stroke-width: 1;
  stroke-dasharray: 2 3;
}
.od-spark-grid.is-mid {
  stroke-opacity: 0.7;
}
.od-spark-cross {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 1px;
  background: var(--border-strong);
  transform: translateX(-0.5px);
  pointer-events: none;
}
.od-spark-dot {
  position: absolute;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  border: 1.5px solid var(--bg-surface);
  transform: translate(-50%, -50%);
  pointer-events: none;
  transition: transform 120ms var(--ease-out);
}
.od-spark-dot.is-hover {
  transform: translate(-50%, -50%) scale(1.28);
}
.od-spark-bound {
  position: absolute;
  left: 5px;
  font-size: 11px;
  line-height: 1;
  color: var(--text-muted);
  pointer-events: none;
  padding: 1px 4px;
  border-radius: 3px;
  background: color-mix(in srgb, var(--bg-input) 86%, transparent);
}
.od-spark-bound.is-hi { top: 3px; }
.od-spark-bound.is-lo { bottom: 3px; }
</style>
