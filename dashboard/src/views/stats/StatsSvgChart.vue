<template>
  <div
    ref="hostRef"
    class="stats-svg-chart"
    :class="{ 'is-dark': isDark }"
    :style="{ minHeight: `${height}px` }"
  >
    <div v-if="showLegend && legendItems.length" class="stats-svg-legend" role="list">
      <span
        v-for="item in legendItems"
        :key="item.id"
        role="listitem"
        class="stats-svg-legend-entry"
      >
        <button
          type="button"
          class="stats-svg-legend-item"
          :class="{ 'is-muted': hiddenSeries.has(item.id) }"
          :aria-pressed="!hiddenSeries.has(item.id)"
          @click="toggleSeries(item.id)"
        >
          <span class="stats-svg-legend-dot" :style="{ backgroundColor: item.color }" />
          <span class="stats-svg-legend-label">{{ item.name }}</span>
        </button>
      </span>
    </div>

    <div
      class="stats-svg-stage"
      :style="{ height: `${plotHeight}px` }"
      :tabindex="hasPoints ? 0 : undefined"
      :role="hasPoints ? 'group' : undefined"
      :aria-label="hasPoints ? resolvedAriaLabel : undefined"
      @pointermove="handlePointerMove"
      @pointerdown="handlePointerDown"
      @pointerleave="handlePointerLeave"
      @keydown="handleStageKeydown"
      @blur="handleStageBlur"
    >
      <svg
        v-if="hasPoints"
        class="stats-svg-canvas"
        :viewBox="`0 0 ${svgWidth} ${plotHeight}`"
        :width="svgWidth"
        :height="plotHeight"
        role="img"
        :aria-label="resolvedAriaLabel"
      >
        <defs v-if="type === 'area'">
          <linearGradient :id="gradientId" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" :stop-color="areaColor" :stop-opacity="isDark ? 0.28 : 0.2" />
            <stop offset="100%" :stop-color="areaColor" stop-opacity="0.01" />
          </linearGradient>
        </defs>

        <!-- Horizontal grid lines + Y-axis labels -->
        <g class="stats-svg-grid">
          <g v-for="tick in yTicks" :key="`y-${tick.value}`">
            <line
              :x1="padding.left"
              :x2="svgWidth - padding.right"
              :y1="tick.y"
              :y2="tick.y"
              :stroke="gridColor"
              stroke-width="1"
            />
            <text
              :x="padding.left - 8"
              :y="tick.y + 4"
              text-anchor="end"
              :fill="resolvedAxisTextColor"
              class="stats-svg-axis-label"
            >
              {{ tick.label }}
            </text>
          </g>
        </g>

        <!-- X-axis baseline & labels -->
        <g class="stats-svg-xaxis">
          <line
            :x1="padding.left"
            :x2="svgWidth - padding.right"
            :y1="baselineY"
            :y2="baselineY"
            :stroke="gridColor"
            stroke-width="1"
          />
          <text
            v-for="tick in xTicks"
            :key="`x-${tick.index}`"
            :x="tick.x"
            :y="baselineY + 18"
            :text-anchor="tick.anchor"
            :fill="resolvedAxisTextColor"
            class="stats-svg-axis-label"
          >
            {{ tick.label }}
          </text>
        </g>

        <!-- Area chart geometry -->
        <g v-if="type === 'area' && areaGeometry">
          <path :d="areaGeometry.fillPath" :fill="`url(#${gradientId})`" />
          <path
            :d="areaGeometry.linePath"
            fill="none"
            :stroke="areaColor"
            stroke-width="2.25"
            stroke-linecap="round"
            stroke-linejoin="round"
          />
          <circle
            v-if="areaPoints.length === 1"
            :cx="areaPoints[0].x"
            :cy="areaPoints[0].y"
            r="3.5"
            :fill="areaColor"
            :stroke="isDark ? '#141720' : '#ffffff'"
            stroke-width="1.5"
          />
          <g v-if="hoveredAreaPoint">
            <line
              :x1="hoveredAreaPoint.x"
              :x2="hoveredAreaPoint.x"
              :y1="padding.top"
              :y2="baselineY"
              :stroke="crosshairColor"
              stroke-width="1"
              stroke-dasharray="3 3"
            />
            <circle
              :cx="hoveredAreaPoint.x"
              :cy="hoveredAreaPoint.y"
              r="5.5"
              :fill="areaColor"
              fill-opacity="0.2"
            />
            <circle
              :cx="hoveredAreaPoint.x"
              :cy="hoveredAreaPoint.y"
              r="3.2"
              :fill="areaColor"
              :stroke="isDark ? '#141720' : '#ffffff'"
              stroke-width="1.5"
            />
          </g>
        </g>

        <!-- Stacked bar chart geometry -->
        <g v-else-if="type === 'stacked-bar'">
          <rect
            v-if="hoveredBarColumn"
            :x="hoveredBarColumn.bandX"
            :y="padding.top"
            :width="hoveredBarColumn.bandWidth"
            :height="innerHeight"
            :fill="isDark ? 'rgba(255,255,255,0.04)' : 'rgba(20,22,28,0.035)'"
            rx="4"
          />
          <g v-for="col in barColumns" :key="`col-${col.index}`">
            <rect
              v-for="seg in col.segments"
              :key="seg.key"
              :x="col.barX"
              :y="seg.y"
              :width="col.barWidth"
              :height="seg.height"
              :rx="seg.isTop ? Math.min(3.5, col.barWidth / 2, seg.height / 2) : 0"
              :fill="seg.color"
              :opacity="hoverIndex === null || hoverIndex === col.index ? 0.94 : 0.65"
            />
          </g>
        </g>
      </svg>

      <div v-else class="stats-svg-empty">
        {{ emptyText }}
      </div>

      <!-- Interactive floating tooltip (no aria-live to prevent hover spam) -->
      <div
        v-if="tooltipData"
        class="stats-svg-tooltip"
        :style="tooltipStyle"
        aria-hidden="true"
      >
        <div class="stats-svg-tooltip-title">{{ tooltipData.title }}</div>
        <div
          v-for="row in tooltipData.rows"
          :key="row.key"
          class="stats-svg-tooltip-row"
        >
          <span class="stats-svg-tooltip-name">
            <i class="stats-svg-tooltip-dot" :style="{ backgroundColor: row.color }" />
            <span>{{ row.label }}</span>
          </span>
          <strong>{{ row.value }}</strong>
        </div>
      </div>

      <!-- Keyboard / touch accessible point announcement only -->
      <div class="sr-only" aria-live="polite" aria-atomic="true">
        {{ accessibleReadout }}
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import { useModuleI18n } from "@/i18n/composables";

export interface SvgChartSeriesItem {
  id?: string;
  name: string;
  data: Array<[number, number]>;
}

const { tm } = useModuleI18n("features/stats");

const props = withDefaults(
  defineProps<{
    type: "area" | "stacked-bar";
    series: SvgChartSeriesItem[];
    colors: string[];
    height?: number;
    isDark?: boolean;
    showLegend?: boolean;
    gridColor?: string;
    axisTextColor?: string;
    formatY?: (value: number) => string;
    formatValue?: (value: number) => string;
    ariaLabel?: string;
    emptyText?: string;
  }>(),
  {
    height: 320,
    isDark: false,
    showLegend: false,
    gridColor: "rgba(128, 128, 128, 0.2)",
    axisTextColor: "",
    ariaLabel: "",
    emptyText: "—",
  },
);

const resolvedAriaLabel = computed(
  () => props.ariaLabel || tm("chart.defaultAriaLabel"),
);

const hostRef = ref<HTMLElement | null>(null);
const containerWidth = ref(640);
const hoverIndex = ref<number | null>(null);
const interactionSource = ref<"pointer" | "keyboard" | "touch" | null>(null);
const hiddenSeries = reactive(new Set<string>());
const gradientId = `stats-area-grad-${Math.random().toString(36).slice(2, 9)}`;

const resolvedAxisTextColor = computed(
  () => props.axisTextColor || (props.isDark ? "#B2BCD0" : "#4B5563"),
);

const normalizedSeries = computed(() => {
  const seen = new Map<string, number>();
  return props.series.map((item, idx) => {
    const rawId = item.id ? String(item.id) : `series:${item.name}`;
    const count = seen.get(rawId) || 0;
    seen.set(rawId, count + 1);
    const id = count === 0 ? rawId : `${rawId}#${count}`;
    return {
      id,
      name: item.name,
      color: props.colors[idx % props.colors.length] || "#5865F2",
      data: Array.isArray(item.data) ? item.data : [],
    };
  });
});

let ro: ResizeObserver | null = null;

onMounted(() => {
  const el = hostRef.value;
  if (!el) return;
  const update = () => {
    const w = Math.floor(el.clientWidth);
    if (w > 120) containerWidth.value = w;
  };
  update();
  if (typeof ResizeObserver !== "undefined") {
    ro = new ResizeObserver(update);
    ro.observe(el);
  }
});

onBeforeUnmount(() => {
  ro?.disconnect();
  ro = null;
});

watch(
  normalizedSeries,
  (nextSeries) => {
    const validIds = new Set(nextSeries.map((item) => item.id));
    for (const id of Array.from(hiddenSeries)) {
      if (!validIds.has(id)) {
        hiddenSeries.delete(id);
      }
    }
    if (nextSeries.length > 0 && hiddenSeries.size >= nextSeries.length) {
      hiddenSeries.clear();
    }
    if (
      hoverIndex.value !== null &&
      hoverIndex.value >= timestamps.value.length
    ) {
      hoverIndex.value = null;
      interactionSource.value = null;
    }
  },
);

function toggleSeries(seriesId: string) {
  if (hiddenSeries.has(seriesId)) {
    hiddenSeries.delete(seriesId);
  } else if (hiddenSeries.size + 1 < normalizedSeries.value.length) {
    hiddenSeries.add(seriesId);
  }
}

const legendItems = computed(() =>
  normalizedSeries.value.map((item) => ({
    id: item.id,
    name: item.name,
    color: item.color,
  })),
);

const activeSeries = computed(() =>
  normalizedSeries.value.filter((item) => !hiddenSeries.has(item.id)),
);

const plotHeight = computed(() =>
  Math.max(180, props.height - (props.showLegend && legendItems.value.length ? 36 : 0)),
);

const svgWidth = computed(() => Math.max(260, containerWidth.value));

const padding = { top: 14, right: 16, bottom: 28, left: 50 };
const innerWidth = computed(() => Math.max(40, svgWidth.value - padding.left - padding.right));
const innerHeight = computed(() => Math.max(40, plotHeight.value - padding.top - padding.bottom));
const baselineY = computed(() => padding.top + innerHeight.value);

const areaColor = computed(() => props.colors[0] || "#5865F2");
const crosshairColor = computed(() =>
  props.isDark ? "rgba(255, 255, 255, 0.28)" : "rgba(20, 22, 28, 0.24)",
);

// Unified sorted timestamp buckets across active series.
const timestamps = computed<number[]>(() => {
  if (props.type === "area") {
    const first = activeSeries.value[0]?.data || [];
    return first.map((pt) => Number(pt[0]) || 0);
  }
  const set = new Set<number>();
  for (const s of activeSeries.value) {
    for (const pt of s.data) {
      set.add(Number(pt[0]) || 0);
    }
  }
  return Array.from(set).sort((a, b) => a - b);
});

const hasPoints = computed(() => timestamps.value.length > 0);

const maxYValue = computed(() => {
  let maxVal = 0;
  if (props.type === "area") {
    const pts = activeSeries.value[0]?.data || [];
    for (const [, v] of pts) {
      if (Number.isFinite(v) && v > maxVal) maxVal = v;
    }
  } else {
    const totals = new Map<number, number>();
    for (const s of activeSeries.value) {
      for (const [ts, v] of s.data) {
        if (!Number.isFinite(v) || v <= 0) continue;
        totals.set(ts, (totals.get(ts) || 0) + v);
      }
    }
    for (const total of totals.values()) {
      if (total > maxVal) maxVal = total;
    }
  }
  if (maxVal <= 0) return 4;
  // Round up to a crisp nice ceiling (1 / 2 / 2.5 / 5 * 10^k)
  const rawStep = maxVal / 4;
  const pow = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const norm = rawStep / pow;
  const niceFactor = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10;
  return niceFactor * pow * 4;
});

function formatAxisY(v: number): string {
  if (props.formatY) return props.formatY(v);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`;
  return String(Math.round(v));
}

function formatTooltipVal(v: number): string {
  if (props.formatValue) return props.formatValue(v);
  return formatAxisY(v);
}

function formatTimestamp(ts: number, full = false): string {
  if (!Number.isFinite(ts) || ts <= 0) return "";
  const ms = ts > 1e11 ? ts : ts * 1000;
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return "";
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const min = String(d.getMinutes()).padStart(2, "0");
  if (full) return `${mm}/${dd} ${hh}:${min}`;
  const span =
    timestamps.value.length > 1
      ? Math.abs(
          (timestamps.value[timestamps.value.length - 1] > 1e11
            ? timestamps.value[timestamps.value.length - 1]
            : timestamps.value[timestamps.value.length - 1] * 1000) -
            (timestamps.value[0] > 1e11
              ? timestamps.value[0]
              : timestamps.value[0] * 1000),
        )
      : 0;
  return span > 36 * 3600 * 1000 ? `${mm}/${dd}` : `${hh}:${min}`;
}

const yTicks = computed(() => {
  const steps = 4;
  const maxVal = maxYValue.value;
  return Array.from({ length: steps + 1 }, (_, i) => {
    const ratio = i / steps;
    const value = maxVal * (1 - ratio);
    const y = padding.top + innerHeight.value * ratio;
    return { value, y, label: formatAxisY(value) };
  });
});

function xForIndex(index: number, count: number): number {
  if (props.type === "stacked-bar") {
    const slot = innerWidth.value / Math.max(1, count);
    return padding.left + slot * (index + 0.5);
  }
  if (count <= 1) return padding.left + innerWidth.value / 2;
  return padding.left + (innerWidth.value * index) / (count - 1);
}

const xTicks = computed(() => {
  const tsList = timestamps.value;
  const count = tsList.length;
  if (!count) return [];
  const maxLabels = Math.max(2, Math.min(7, Math.floor(innerWidth.value / 82)));
  const indices: number[] = [];
  if (count <= maxLabels) {
    for (let i = 0; i < count; i += 1) indices.push(i);
  } else {
    for (let i = 0; i < maxLabels; i += 1) {
      indices.push(Math.round((i * (count - 1)) / (maxLabels - 1)));
    }
  }
  return indices.map((idx, pos) => ({
    index: idx,
    x: xForIndex(idx, count),
    label: formatTimestamp(tsList[idx], false),
    anchor: pos === 0 ? "start" : pos === indices.length - 1 ? "end" : "middle",
  }));
});

function buildMonotonePath(points: Array<{ x: number; y: number }>): string {
  const n = points.length;
  if (n === 0) return "";
  if (n === 1) return `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
  if (n === 2) {
    return `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)} L ${points[1].x.toFixed(1)} ${points[1].y.toFixed(1)}`;
  }

  // Fritsch-Carlson monotone cubic Hermite interpolation (smooth, zero overshoot).
  const dx: number[] = [];
  const dy: number[] = [];
  const m: number[] = [];
  for (let i = 0; i < n - 1; i += 1) {
    dx.push(points[i + 1].x - points[i].x || 1);
    dy.push(points[i + 1].y - points[i].y);
    m.push(dy[i] / dx[i]);
  }
  const tangents = new Array<number>(n);
  tangents[0] = m[0];
  tangents[n - 1] = m[n - 2];
  for (let i = 1; i < n - 1; i += 1) {
    if (m[i - 1] * m[i] <= 0) {
      tangents[i] = 0;
    } else {
      const w1 = 2 * dx[i] + dx[i - 1];
      const w2 = dx[i] + 2 * dx[i - 1];
      tangents[i] = (w1 + w2) / (w1 / m[i - 1] + w2 / m[i]);
    }
  }

  let d = `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
  for (let i = 0; i < n - 1; i += 1) {
    const segDx = dx[i] / 3;
    const cp1x = points[i].x + segDx;
    const cp1y = points[i].y + tangents[i] * segDx;
    const cp2x = points[i + 1].x - segDx;
    const cp2y = points[i + 1].y - tangents[i + 1] * segDx;
    d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${points[i + 1].x.toFixed(1)} ${points[i + 1].y.toFixed(1)}`;
  }
  return d;
}

const areaPoints = computed(() => {
  if (props.type !== "area") return [];
  const pts = activeSeries.value[0]?.data || [];
  const count = pts.length;
  const maxVal = maxYValue.value;
  return pts.map(([ts, rawVal], idx) => {
    const val = Math.max(0, Number(rawVal) || 0);
    const x = xForIndex(idx, count);
    const y = baselineY.value - (val / maxVal) * innerHeight.value;
    return { ts: Number(ts) || 0, value: val, x, y };
  });
});

const areaGeometry = computed(() => {
  const pts = areaPoints.value;
  if (!pts.length) return null;
  const linePath = buildMonotonePath(pts);
  const first = pts[0];
  const last = pts[pts.length - 1];
  const fillPath = `${linePath} L ${last.x.toFixed(1)} ${baselineY.value.toFixed(1)} L ${first.x.toFixed(1)} ${baselineY.value.toFixed(1)} Z`;
  return { linePath, fillPath };
});

const hoveredAreaPoint = computed(() => {
  if (props.type !== "area" || hoverIndex.value === null) return null;
  return areaPoints.value[hoverIndex.value] || null;
});

const barColumns = computed(() => {
  if (props.type !== "stacked-bar") return [];
  const tsList = timestamps.value;
  const count = tsList.length;
  if (!count) return [];
  const slotWidth = innerWidth.value / count;
  const barWidth = Math.max(3, Math.min(34, slotWidth * 0.58));
  const maxVal = maxYValue.value;

  const seriesLookups = activeSeries.value.map((s) => ({
    id: s.id,
    name: s.name,
    color: s.color,
    byTs: new Map<number, number>(s.data.map(([ts, val]) => [Number(ts) || 0, Number(val) || 0])),
  }));

  return tsList.map((ts, index) => {
    const centerX = padding.left + slotWidth * (index + 0.5);
    const barX = centerX - barWidth / 2;
    const bandX = padding.left + slotWidth * index;
    let stackTopY = baselineY.value;
    const rawSegments: Array<{
      key: string;
      seriesId: string;
      name: string;
      color: string;
      value: number;
      y: number;
      height: number;
      isTop: boolean;
    }> = [];
    for (const s of seriesLookups) {
      const value = Math.max(0, s.byTs.get(ts) || 0);
      if (value <= 0) continue;
      const segHeight = Math.max(1, (value / maxVal) * innerHeight.value);
      const y = Math.max(padding.top, stackTopY - segHeight);
      const clampedHeight = Math.max(0, stackTopY - y);
      stackTopY = y;
      rawSegments.push({
        key: `${index}-${s.id}`,
        seriesId: s.id,
        name: s.name,
        color: s.color,
        value,
        y,
        height: clampedHeight,
        isTop: false,
      });
    }
    if (rawSegments.length) {
      rawSegments[rawSegments.length - 1].isTop = true;
    }
    return {
      index,
      ts,
      centerX,
      barX,
      barWidth,
      bandX,
      bandWidth: slotWidth,
      segments: rawSegments,
    };
  });
});

const hoveredBarColumn = computed(() => {
  if (props.type !== "stacked-bar" || hoverIndex.value === null) return null;
  return barColumns.value[hoverIndex.value] || null;
});

function bucketIndexFromClientX(
  target: HTMLElement | null,
  clientX: number,
): number | null {
  const count = timestamps.value.length;
  if (!count || !target) return null;
  const rect = target.getBoundingClientRect();
  if (rect.width <= 0) return null;
  const scaleX = svgWidth.value / rect.width;
  const relX = (clientX - rect.left) * scaleX;
  if (relX < padding.left - 8 || relX > svgWidth.value - padding.right + 8) {
    return null;
  }
  const ratio = Math.max(0, Math.min(1, (relX - padding.left) / innerWidth.value));
  return props.type === "stacked-bar"
    ? Math.min(count - 1, Math.floor(ratio * count))
    : Math.round(ratio * (count - 1));
}

function handlePointerMove(event: PointerEvent) {
  if (event.pointerType === "touch") return;
  const idx = bucketIndexFromClientX(
    event.currentTarget as HTMLElement | null,
    event.clientX,
  );
  hoverIndex.value = idx;
  interactionSource.value = idx !== null ? "pointer" : null;
}

function handlePointerDown(event: PointerEvent) {
  if (event.pointerType !== "touch" && event.pointerType !== "pen") return;
  const idx = bucketIndexFromClientX(
    event.currentTarget as HTMLElement | null,
    event.clientX,
  );
  if (idx === null || (interactionSource.value === "touch" && hoverIndex.value === idx)) {
    hoverIndex.value = null;
    interactionSource.value = null;
    return;
  }
  hoverIndex.value = idx;
  interactionSource.value = "touch";
}

function handlePointerLeave(event: PointerEvent) {
  if (event.pointerType === "touch") return;
  if (interactionSource.value === "pointer") {
    hoverIndex.value = null;
    interactionSource.value = null;
  }
}

function handleStageKeydown(event: KeyboardEvent) {
  const count = timestamps.value.length;
  if (!count) return;
  if (event.key === "ArrowRight") {
    event.preventDefault();
    hoverIndex.value =
      hoverIndex.value === null ? 0 : Math.min(count - 1, hoverIndex.value + 1);
    interactionSource.value = "keyboard";
  } else if (event.key === "ArrowLeft") {
    event.preventDefault();
    hoverIndex.value =
      hoverIndex.value === null
        ? count - 1
        : Math.max(0, hoverIndex.value - 1);
    interactionSource.value = "keyboard";
  } else if (event.key === "Home") {
    event.preventDefault();
    hoverIndex.value = 0;
    interactionSource.value = "keyboard";
  } else if (event.key === "End") {
    event.preventDefault();
    hoverIndex.value = count - 1;
    interactionSource.value = "keyboard";
  } else if (event.key === "Escape") {
    event.preventDefault();
    hoverIndex.value = null;
    interactionSource.value = null;
  }
}

function handleStageBlur() {
  if (interactionSource.value === "keyboard") {
    hoverIndex.value = null;
    interactionSource.value = null;
  }
}

const tooltipData = computed(() => {
  if (hoverIndex.value === null) return null;
  if (props.type === "area") {
    const pt = hoveredAreaPoint.value;
    if (!pt) return null;
    return {
      anchorX: pt.x,
      title: formatTimestamp(pt.ts, true),
      rows: [
        {
          key: activeSeries.value[0]?.id || "area-0",
          label: activeSeries.value[0]?.name || "",
          value: formatTooltipVal(pt.value),
          color: areaColor.value,
        },
      ],
    };
  }
  const col = hoveredBarColumn.value;
  if (!col) return null;
  const rows = [...col.segments]
    .reverse()
    .map((seg) => ({
      key: seg.key,
      label: seg.name,
      value: formatTooltipVal(seg.value),
      color: seg.color,
    }));
  if (!rows.length) {
    rows.push({
      key: activeSeries.value[0]?.id || "empty-0",
      label: activeSeries.value[0]?.name || "—",
      value: formatTooltipVal(0),
      color: activeSeries.value[0]?.color || "#5865F2",
    });
  }
  return {
    anchorX: col.centerX,
    title: formatTimestamp(col.ts, true),
    rows,
  };
});

const accessibleReadout = computed(() => {
  if (
    interactionSource.value !== "keyboard" &&
    interactionSource.value !== "touch"
  ) {
    return "";
  }
  const data = tooltipData.value;
  if (!data) return "";
  const summary = data.rows.map((r) => `${r.label}: ${r.value}`).join(", ");
  return `${data.title} — ${summary}`;
});

const tooltipStyle = computed(() => {
  const data = tooltipData.value;
  if (!data) return {};
  const flipLeft = data.anchorX > svgWidth.value * 0.62;
  return flipLeft
    ? { right: `${Math.max(8, svgWidth.value - data.anchorX + 12)}px`, top: "10px" }
    : { left: `${Math.max(8, data.anchorX + 12)}px`, top: "10px" };
});
</script>

<style scoped>
.stats-svg-chart {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.stats-svg-legend {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 14px;
  min-height: 26px;
}

.stats-svg-legend-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 6px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--stats-muted, rgba(var(--v-theme-on-surface), 0.72));
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: opacity 150ms ease, background-color 150ms ease;
}

.stats-svg-legend-item:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.stats-svg-legend-item.is-muted {
  opacity: 0.42;
  text-decoration: line-through;
}

.stats-svg-legend-dot {
  width: 9px;
  height: 9px;
  border-radius: 3px;
  flex: none;
}

.stats-svg-legend-entry {
  display: inline-flex;
}

.stats-svg-stage {
  position: relative;
  width: 100%;
  user-select: none;
  touch-action: pan-y;
  border-radius: 8px;
}

.stats-svg-stage:focus-visible {
  outline: 2px solid var(--obs-indigo, #4856c8);
  outline-offset: 2px;
}

.stats-svg-canvas {
  display: block;
  width: 100%;
  height: 100%;
  overflow: visible;
}

.stats-svg-axis-label {
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}

.stats-svg-empty {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 13px;
  color: #4b5563;
}

.stats-svg-chart.is-dark .stats-svg-empty {
  color: #b2bcd0;
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

.stats-svg-tooltip {
  position: absolute;
  z-index: 6;
  pointer-events: none;
  min-width: 148px;
  max-width: 240px;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid rgba(20, 22, 28, 0.12);
  background: rgba(255, 255, 255, 0.96);
  color: #14161c;
  box-shadow: 0 8px 22px -10px rgba(20, 22, 28, 0.25);
  font-size: 12px;
  line-height: 1.4;
}

.stats-svg-chart.is-dark .stats-svg-tooltip {
  border-color: rgba(255, 255, 255, 0.14);
  background: rgba(20, 23, 32, 0.96);
  color: #edf0f7;
  box-shadow: 0 10px 26px -10px rgba(0, 0, 0, 0.6);
}

.stats-svg-tooltip-title {
  font-size: 11px;
  font-weight: 600;
  opacity: 0.72;
  margin-bottom: 4px;
  font-variant-numeric: tabular-nums;
}

.stats-svg-tooltip-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 2px 0;
  font-variant-numeric: tabular-nums;
}

.stats-svg-tooltip-name {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.stats-svg-tooltip-name span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.stats-svg-tooltip-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: none;
}
</style>
