<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { useDelayedLoading } from '../../../../dashboard/src/utils/livingMotion';
import {
  Activity,
  ArrowRight,
  ArrowUpRight,
  BookOpen,
  Compass,
  Crosshair,
  FlaskConical,
  LampDesk,
  Maximize2,
  MessageSquareText,
  Minimize2,
  Minus,
  MoonStar,
  Network,
  PanelRightClose,
  PanelRightOpen,
  Plus,
  Radio,
  RefreshCw,
  Search,
  Sparkles,
  Brain,
} from '@lucide/vue';
import type { PluginBridge, ThemePolarity } from '@shared/bridge';
import type { MriNode, MriSnapshot, ScreenId } from '@shared/types';
import MicroVial from '@shared/components/MicroVial.vue';
import Sparkline from '@shared/components/Sparkline.vue';

const props = defineProps<{
  backgrounded?: boolean;
  bridge: PluginBridge | null;
  bridgeReady: boolean;
  theme: ThemePolarity;
  refreshNonce: number;
  focusNodeId?: string;
  origin?: import('@shared/types').ReadingOrigin;
}>();

const emit = defineEmits<{
  navigate: [screen: ScreenId];
  toast: [tone: 'ok' | 'warn' | 'err', text: string];
  focusConsumed: [];
  returnReading: [];
}>();

const KIND_META: Record<string, { label: string; color: string }> = {
  all: { label: '全部', color: '#E8EBF4' },
  memory: { label: '记忆', color: '#7cb8ff' },
  aesthetic: { label: '审美', color: '#e8a0d4' },
  obsession: { label: '执念', color: '#ffbd75' },
  dream: { label: '梦境', color: '#a99cff' },
  mood: { label: '情绪', color: '#7be0bd' },
};

const KIND_ALIAS_LABELS: Record<string, string> = {
  taste: '审美',
  gene: '审美',
  style: '审美',
  preference: '审美',
  emotion: '情绪',
  feeling: '情绪',
  interest: '线索',
  arc: '执念',
  topic: '执念',
  diary: '手札',
  thought: '念头',
  note: '便签',
  capsule: '胶囊',
  life: '生活',
  event: '生活',
  activity: '生活',
  self: '记忆',
  scene: '观察',
};

function kindLabel(kind?: string): string {
  if (!kind) return '星点';
  const key = kind.trim().toLowerCase();
  if (KIND_META[key]) return KIND_META[key].label;
  if (KIND_ALIAS_LABELS[key]) return KIND_ALIAS_LABELS[key];
  return /[a-z]/i.test(kind) ? '星点' : kind;
}

const STAGE_LABEL_MAP: Record<string, string> = {
  discovery: '初次关注',
  tinkering: '继续尝试',
  struggle: '遇到困难',
  breakthrough: '有了突破',
  showcase: '作品展示',
  abandoned: '已放下',
  deepening: '持续深入',
  crystallized: '沉淀形成',
  active: '持续关注',
  resting: '暂歇',
  dormant: '休眠',
  completed: '已完成',
  archived: '已归档',
};

const SCREEN_LABEL_MAP: Partial<Record<ScreenId, string>> = {
  overview: '回到观星台',
  'shared-desk': '去共享书桌看回声',
  'subconscious-mri': '停留在潜意识 MRI',
  life: '去自主生活追线索',
  diaries: '翻开相关手札',
  thoughts: '回看内心独白',
  memory: '打开长期记忆库',
  'meme-library': '浏览表情图库',
  qzone: '去 QQ 空间查看',
  drawing: '查看绘图节点',
  media: '查看视频与语音',
  groups: '查看群聊与工具',
};

const FILTER_KEYS = ['all', 'memory', 'aesthetic', 'obsession', 'dream', 'mood'];

const stageRef = ref<HTMLElement | null>(null);
const canvasRef = ref<HTMLCanvasElement | null>(null);
const snapshot = shallowRef<MriSnapshot | null>(null);
const loading = ref(false);
const showScanProgress = useDelayedLoading(() => !snapshot.value && loading.value);
const scanFailed = ref(false);
const activeKind = ref('all');
const query = ref('');
const drawerOpen = ref(false);
const clues = computed(() => {
  const origin = props.origin;
  if (!origin) return [];
  return (snapshot.value?.nodes || []).flatMap(node => {
    if (node.id === origin.id || node.id === 'memory-' + origin.id) return [{ node, reason: '同一标识', rank: 1 }];
    if (origin.day && node.day_key === origin.day) return [{ node, reason: '同日', rank: 2 }];
    if (origin.title && node.label && node.label.length >= 2 && origin.title.includes(node.label))
      return [{ node, reason: '标题相近', rank: 3 }];
    return [];
  }).sort((a, b) => a.rank - b.rank);
});
const drawerTab = ref<'semantics' | 'telemetry'>('semantics');
const listOpen = ref(false);
const isFullscreen = ref(false);
const documentCanFullscreen = Boolean(document.fullscreenEnabled);
const selectedId = ref<string | null>(null);
const hoveredId = ref<string | null>(null);
const dreaming = ref(false);
const ambientEnabled = ref(false);
const whatifBusy = ref(false);
interface WhatifAxisDelta {
  key: string;
  label: string;
  before: number;
  after: number;
  delta: number;
}
interface WhatifResult {
  summary: string;
  activated: number;
  modeText: string;
  cacheDelta: number | null;
  axes: WhatifAxisDelta[];
  topNodes: Array<{ id: string; label: string; resonance: number }>;
  blockedContent: string[];
  firewallBlocked: boolean;
  dynamicTail: string;
}
const whatifResult = ref<WhatifResult | null>(null);
const whatifStrength = ref(0.6);

// Camera state in normalized canvas space
const cam = { x: 0, y: 0, zoom: 1 };
const zoomPercent = ref(100);
let panAnimId: number | null = null;
let drag: {
  active: boolean;
  moved: boolean;
  mode: 'pan' | 'node';
  nodeId: string | null;
  neighborIds: string[];
  sx: number;
  sy: number;
  cx: number;
  cy: number;
  wx: number;
  wy: number;
  startDx: number;
  startDy: number;
} = {
  active: false,
  moved: false,
  mode: 'pan',
  nodeId: null,
  neighborIds: [],
  sx: 0,
  sy: 0,
  cx: 0,
  cy: 0,
  wx: 0,
  wy: 0,
  startDx: 0,
  startDy: 0,
};

interface SpringOffset {
  dx: number;
  dy: number;
  vx: number;
  vy: number;
}
const springOffsets = new Map<string, SpringOffset>();

interface Shockwave {
  wx: number;
  wy: number;
  startMs: number;
  color: string;
}
const shockwaves: Shockwave[] = [];

const mriReduceMq = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
  ? window.matchMedia('(prefers-reduced-motion: reduce)')
  : null;
let mriReducedMotion = Boolean(mriReduceMq?.matches);
let mriInView = true;
let windowBlurred = false;
let mriIo: IntersectionObserver | undefined;
let animRaf: number | null = null;
let animElapsedMs = 0;
let lastAnimFrameMs: number | null = null;
let lastDrawMs = 0;
let forceDraw = false;
const AMBIENT_FRAME_MS = 32;

function getSpring(id: string): SpringOffset {
  let s = springOffsets.get(id);
  if (!s) {
    s = { dx: 0, dy: 0, vx: 0, vy: 0 };
    springOffsets.set(id, s);
  }
  return s;
}

function getEffectiveNodePos(node: MriNode): { nx: number; ny: number } {
  const s = springOffsets.get(node.id);
  return s ? { nx: node.x + s.dx, ny: node.y + s.dy } : { nx: node.x, ny: node.y };
}

function fireShockwave(wx: number, wy: number, color = '#5CD3E6') {
  if (mriReducedMotion) {
    scheduleDraw();
    return;
  }
  shockwaves.push({ wx, wy, startMs: performance.now(), color });
  if (shockwaves.length > 4) shockwaves.shift();
  ensureAnimLoop();
}

function hasActiveSprings(): boolean {
  for (const [id, s] of springOffsets) {
    if (drag.active && drag.mode === 'node' && drag.nodeId === id) return true;
    if (Math.hypot(s.dx, s.dy) > 0.0004 || Math.hypot(s.vx, s.vy) > 0.0004) return true;
  }
  return false;
}

function hasInteractiveMotion(): boolean {
  return shockwaves.length > 0 || hasActiveSprings();
}

function hasAmbientMotion(): boolean {
  return visibleNodes.value.length > 0;
}

function needsAnimLoop(): boolean {
  if (document.hidden || props.backgrounded || !mriInView || mriReducedMotion || windowBlurred) {
    return false;
  }
  const canvas = canvasRef.value;
  if (!canvas || canvas.clientWidth <= 0 || canvas.clientHeight <= 0) {
    return false;
  }
  return hasInteractiveMotion() || hasAmbientMotion();
}

function stopAnimLoop() {
  if (animRaf !== null) {
    cancelAnimationFrame(animRaf);
    animRaf = null;
  }
  lastAnimFrameMs = null;
}

function stepPhysics(nowMs: number) {
  const k = 0.16;
  const damping = 0.78;
  for (const [id, s] of springOffsets) {
    if (drag.active && drag.mode === 'node' && drag.nodeId === id) continue;
    const isPulledNeighbor = drag.active && drag.mode === 'node' && drag.neighborIds.includes(id);
    if (isPulledNeighbor) continue;
    s.vx = (s.vx - s.dx * k) * damping;
    s.vy = (s.vy - s.dy * k) * damping;
    s.dx += s.vx;
    s.dy += s.vy;
    if (Math.hypot(s.dx, s.dy) < 0.0003 && Math.hypot(s.vx, s.vy) < 0.0003) {
      springOffsets.delete(id);
    }
  }
  for (let i = shockwaves.length - 1; i >= 0; i--) {
    if (nowMs - shockwaves[i].startMs > 900) shockwaves.splice(i, 1);
  }
}

function tickAnim(ts: number) {
  animRaf = null;
  if (!needsAnimLoop()) {
    lastAnimFrameMs = null;
    return;
  }
  if (lastAnimFrameMs !== null) {
    animElapsedMs += Math.min(50, Math.max(0, ts - lastAnimFrameMs));
  }
  lastAnimFrameMs = ts;
  const interactive = hasInteractiveMotion();
  if (interactive) {
    stepPhysics(ts);
  }
  if (interactive || forceDraw || lastDrawMs === 0 || ts - lastDrawMs >= AMBIENT_FRAME_MS) {
    forceDraw = false;
    lastDrawMs = ts;
    if (panAnimId === null) {
      draw(ts);
    }
  }
  if (needsAnimLoop()) {
    animRaf = requestAnimationFrame(tickAnim);
  } else {
    lastAnimFrameMs = null;
  }
}

function ensureAnimLoop() {
  if (animRaf !== null) return;
  if (!needsAnimLoop()) {
    if (!document.hidden && !props.backgrounded && mriInView) {
      scheduleDraw();
    }
    return;
  }
  lastDrawMs = 0;
  animRaf = requestAnimationFrame(tickAnim);
}
let rafId: number | null = null;
let hoverFrame = 0;
let hoverX = 0;
let hoverY = 0;
function stopPanAnim() {
  if (panAnimId !== null) {
    cancelAnimationFrame(panAnimId);
    panAnimId = null;
  }
}
function stopHover() {
  cancelAnimationFrame(hoverFrame);
  hoverFrame = 0;
}
function clearHover() {
  stopHover();
  if (hoveredId.value) {
    hoveredId.value = null;
    scheduleDraw();
  }
}
let ro: ResizeObserver | null = null;

const visibleNodes = computed(() => {
  const nodes = snapshot.value?.nodes || [];
  const q = query.value.trim().toLowerCase();
  return nodes.filter((n) => {
    if (activeKind.value !== 'all' && n.kind !== activeKind.value) return false;
    if (q && !`${n.label} ${n.snippet || ''} ${n.category || ''} ${n.kind}`.toLowerCase().includes(q)) return false;
    return true;
  });
});

const visibleIdSet = computed(() => new Set(visibleNodes.value.map((n) => n.id)));
const visibleEdges = computed(() =>
  (snapshot.value?.edges || []).filter((e) => visibleIdSet.value.has(e.source) && visibleIdSet.value.has(e.target)),
);

const selectedNode = computed<MriNode | null>(() =>
  visibleNodes.value.find((n) => n.id === selectedId.value)
  || (snapshot.value?.nodes || []).find((n) => n.id === selectedId.value)
  || null,
);

const allNodeMap = computed(() => {
  const map = new Map<string, MriNode>();
  for (const n of snapshot.value?.nodes || []) map.set(n.id, n);
  return map;
});

const selectedStageLabel = computed(() => {
  const stage = selectedNode.value?.stage;
  if (!stage) return '';
  return STAGE_LABEL_MAP[stage] || stage;
});

const selectedSalienceInfo = computed(() => {
  const w = Number(selectedNode.value?.weight);
  if (!Number.isFinite(w)) return null;
  const pct = Math.max(0, Math.min(100, Math.round(w * 100)));
  const tier = w >= 1.05 ? '核心' : w >= 0.78 ? '清晰' : w >= 0.5 ? '常驻' : '微弱';
  return { raw: w.toFixed(2), tier, tooltip: `记忆权重 ${w.toFixed(2)}（相对强度 ${pct}%）` };
});

const snapshotClockLabel = computed(() => {
  const ts = Number(snapshot.value?.generated_at);
  if (!Number.isFinite(ts) || ts <= 0) return '';
  const d = new Date(ts > 1e12 ? ts : ts * 1000);
  if (Number.isNaN(d.getTime())) return '';
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  return `快照 ${hh}:${mm}`;
});

const selectedNeighbors = computed<Array<{ node: MriNode; weight: number }>>(() => {
  const target = selectedNode.value;
  if (!target) return [];
  const best = new Map<string, number>();
  for (const edge of snapshot.value?.edges || []) {
    if (edge.source === target.id && edge.target !== target.id) {
      const ew = Number(edge.weight ?? 0.5);
      best.set(edge.target, Math.max(best.get(edge.target) ?? -1, ew));
    } else if (edge.target === target.id && edge.source !== target.id) {
      const ew = Number(edge.weight ?? 0.5);
      best.set(edge.source, Math.max(best.get(edge.source) ?? -1, ew));
    }
  }
  const items: Array<{ node: MriNode; weight: number }> = [];
  for (const [id, ew] of best.entries()) {
    const node = allNodeMap.value.get(id);
    if (node) items.push({ node, weight: ew });
  }
  items.sort((a, b) => (b.weight - a.weight) || ((b.node.weight ?? 0) - (a.node.weight ?? 0)));
  return items;
});

function normalizeMoodPct(v: number): number {
  if (!Number.isFinite(v)) return 0;
  return v <= 1.2 ? Math.round(Math.max(0, Math.min(1, v)) * 100) : Math.round(Math.max(0, Math.min(100, v)));
}

const resonanceTone = computed(() => {
  const node = selectedNode.value;
  const mv = snapshot.value?.mood_vector || {};
  const warmth = typeof mv.warmth === 'number' ? normalizeMoodPct(mv.warmth) : null;
  const energy = typeof mv.energy === 'number' ? normalizeMoodPct(mv.energy) : null;
  const curiosity = typeof mv.curiosity === 'number' ? normalizeMoodPct(mv.curiosity) : null;
  const attachment = typeof mv.attachment === 'number' ? normalizeMoodPct(mv.attachment) : null;
  const pout = typeof mv.pout_level === 'number' ? normalizeMoodPct(mv.pout_level) : null;

  const pills: Array<{ key: string; label: string; color: string; title: string }> = [];
  if (warmth !== null) {
    pills.push({
      key: 'warmth',
      label: warmth >= 75 ? '暖意盈盈' : warmth >= 50 ? '余温柔和' : '微凉安静',
      color: '#F0BD6E',
      title: `温暖度 ${warmth}%`,
    });
  }
  if (energy !== null) {
    pills.push({
      key: 'energy',
      label: energy >= 75 ? '灵动充沛' : energy >= 48 ? '呼吸舒缓' : '轻声小憩',
      color: '#3DD68C',
      title: `活力 ${energy}%`,
    });
  }
  if (curiosity !== null) {
    pills.push({
      key: 'curiosity',
      label: curiosity >= 72 ? '好奇发芽' : curiosity >= 45 ? '静静观察' : '收拢思绪',
      color: '#63E6F0',
      title: `好奇心 ${curiosity}%`,
    });
  }
  if (attachment !== null && attachment >= 55) {
    pills.push({
      key: 'attachment',
      label: attachment >= 78 ? '依恋贴近' : '温柔挂念',
      color: '#F472B6',
      title: `依恋 ${attachment}%`,
    });
  }
  if (pout !== null && pout >= 35) {
    pills.push({
      key: 'pout',
      label: pout >= 60 ? '轻哼闹脾气' : '微带小别扭',
      color: '#B392FF',
      title: `小脾气 ${pout}%`,
    });
  }

  let headline = '思绪安稳停驻，像窗边静静亮着的一盏微灯';
  if (node?.kind === 'dream') {
    headline = '梦境余韵仍在荡漾，边缘带着失焦的紫雾';
  } else if (node?.kind === 'obsession') {
    headline = node.stage === 'breakthrough'
      ? '这条念头刚迎来一道亮光，兴奋余波尚未散去'
      : '一股细小而执着的引力，正持续牵动她的注意力';
  } else if (node?.kind === 'aesthetic') {
    headline = '偏爱与直觉在这里交汇，光影质地格外鲜明';
  } else if (node?.kind === 'mood') {
    headline = warmth !== null && warmth >= 70
      ? '心底温热柔和，正以轻盈的节奏感受周围'
      : '情绪像晚风拂过水面，留下一圈圈细小的涟漪';
  } else if (node?.kind === 'observation') {
    headline = '她正悄悄把眼前的细节折叠好，收进记忆夹层';
  } else if (node?.kind === 'fact') {
    headline = '这是一枚安静落定的锚点，稳稳支撑周围联想';
  } else if (node?.kind === 'memory') {
    headline = (node.weight ?? 0) >= 1
      ? '核心记忆持续发出暖光，是许多支线共同的起点'
      : '一段柔和沉淀的旧事，在想起时仍泛着微温';
  }

  const accent = node ? nodeColor(node) : '#8B96FF';
  return { headline, pills: pills.slice(0, 4), accent };
});

interface ThoughtThreadLink {
  screen: ScreenId;
  label: string;
  hint: string;
  icon: 'desk' | 'diary' | 'life' | 'thought' | 'memory' | 'compass';
  primary?: boolean;
}

const VALID_SCREENS = new Set<ScreenId>([
  'overview',
  'shared-desk',
  'subconscious-mri',
  'life',
  'diaries',
  'thoughts',
  'memory',
  'meme-library',
  'qzone',
  'drawing',
  'media',
  'groups',
]);

function iconForScreen(screen: ScreenId): ThoughtThreadLink['icon'] {
  if (screen === 'shared-desk') return 'desk';
  if (screen === 'diaries') return 'diary';
  if (screen === 'life') return 'life';
  if (screen === 'thoughts') return 'thought';
  if (screen === 'memory') return 'memory';
  return 'compass';
}

const thoughtThreads = computed<ThoughtThreadLink[]>(() => {
  const node = selectedNode.value;
  if (!node) return [];
  const list: ThoughtThreadLink[] = [];
  const add = (screen: ScreenId, label: string, hint: string, primary = false) => {
    if (!VALID_SCREENS.has(screen) || screen === 'subconscious-mri') return;
    if (list.some((item) => item.screen === screen)) return;
    list.push({ screen, label, hint, icon: iconForScreen(screen), primary });
  };

  if (node.kind === 'dream') {
    add('shared-desk', '去共享书桌看梦境回声', node.day_key ? `关联 ${node.day_key} 的梦卡` : '查看书桌上的梦境卡片', true);
    add('diaries', '翻开相关手札', '检索同一时期的日记摘录');
  } else if (node.kind === 'mood') {
    add('shared-desk', '去共享书桌看此刻心境', '看看她此刻在桌边的姿态与便签', true);
    add('thoughts', '回看内心独白', '翻阅最近流动的小念头');
  } else if (node.kind === 'obsession') {
    add('life', '去自主生活追这条线索', '在时间线与兴趣足迹里延续追踪', true);
    add('diaries', '翻开相关手札', '看看她写下的反思与进展');
  } else if (node.kind === 'memory') {
    add('memory', '打开长期记忆库', '核对记忆条目与来源记录', true);
    add('diaries', '翻开相关手札', '对照日记里的原话语境');
  } else if (node.kind === 'aesthetic') {
    add('diaries', '翻开审美手札', '阅读相关观察与偏爱记录', true);
    add('shared-desk', '去共享书桌看回声', '看看书桌上的灵感收藏');
  } else {
    const rawHint = (node.route_hint || '').replace(/^#/, '') as ScreenId;
    if (VALID_SCREENS.has(rawHint) && rawHint !== 'subconscious-mri') {
      add(rawHint, SCREEN_LABEL_MAP[rawHint] || '前往关联页面', '沿着节点线索跳转', true);
    }
    if (node.kind === 'observation') add('life', '去自主生活追线索', '查看日常观察时间线', list.length === 0);
    add('diaries', '翻开相关手札', '翻阅原版猫猫日记', list.length === 0);
    add('thoughts', '回看内心独白', '查看近期心声切片');
  }

  return list.slice(0, 2);
});

const brightestNode = computed<MriNode | null>(() => pickDefaultNode(snapshot.value?.nodes || []));

function pickDefaultNode(nodes: MriNode[]): MriNode | null {
  if (!nodes.length) return null;
  let best = nodes[0];
  let bestScore = -Infinity;
  for (const n of nodes) {
    const weight = Number.isFinite(Number(n.weight)) ? Number(n.weight) : 0.5;
    const hasSnippet = Boolean(n.snippet && n.snippet.trim().length > 0);
    const hits = Number.isFinite(Number(n.hits)) ? Number(n.hits) : 0;
    const kindBonus = n.kind === 'dream' || n.kind === 'obsession' || n.kind === 'memory' || n.kind === 'mood' ? 0.8 : 0;
    const score = weight * 10 + (hasSnippet ? 3 : 0) + Math.min(4, hits * 0.5) + (n.day_key ? 2.2 : 0) + kindBonus;
    if (score > bestScore) {
      bestScore = score;
      best = n;
    } else if (score === bestScore) {
      const aDay = n.day_key || '';
      const bDay = best.day_key || '';
      if (aDay > bDay || (aDay === bDay && hits > (best.hits || 0))) {
        best = n;
      }
    }
  }
  return best;
}

const hasTokenCache = computed(() =>
  Array.isArray(snapshot.value?.token_cache_hit) && snapshot.value!.token_cache_hit!.length > 0,
);
const tokenCacheStat = computed(() => {
  const v = snapshot.value?.stats?.token_cache_hit;
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
});
const cacheMode = ref<'token' | 'prefix'>('token');
const activeCacheSeries = computed(() => {
  if (cacheMode.value === 'token' && hasTokenCache.value) return snapshot.value!.token_cache_hit || [];
  return snapshot.value?.cache_hit || [];
});
const activeCacheLabel = computed(() =>
  cacheMode.value === 'token' && hasTokenCache.value ? '主模型 Token 缓存命中率' : '插件前缀命中率（二元）',
);
const cacheKpiTooltip = computed(() => {
  const st = snapshot.value?.stats;
  if (!st) return '';
  const parts: string[] = [];
  if (typeof st.total_cached_tokens === 'number' && typeof st.total_prompt_tokens === 'number' && st.total_prompt_tokens > 0) {
    parts.push(`累计命中 ${st.total_cached_tokens.toLocaleString()} / ${st.total_prompt_tokens.toLocaleString()} tokens`);
  }
  if (typeof st.prefix_cache_hit === 'number') parts.push(`插件前缀命中 ${Math.round(st.prefix_cache_hit)}%`);
  return parts.join(' · ');
});

const moodEntries = computed(() => {
  const mv = snapshot.value?.mood_vector || {};
  const map: Array<{ key: string; label: string; tone: 'amber' | 'emerald' | 'cyan' | 'violet' | 'pink' }> = [
    { key: 'warmth', label: '温暖度', tone: 'amber' },
    { key: 'energy', label: '活力', tone: 'emerald' },
    { key: 'curiosity', label: '好奇心', tone: 'cyan' },
    { key: 'attachment', label: '依恋', tone: 'pink' },
    { key: 'pout_level', label: '小脾气', tone: 'violet' },
  ];
  return map
    .filter((item) => typeof mv[item.key] === 'number' && Number.isFinite(mv[item.key]))
    .map((item) => ({ ...item, value: mv[item.key] }));
});

const warmthHistory = computed(() => {
  const data = snapshot.value;
  const history = data?.mood_history?.length ? data.mood_history : data?.mood_curve || [];
  return history.map(row => typeof row === 'number' ? row : row?.warmth ?? row?.valence)
    .filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
    .map(v => Math.round(Math.max(0, Math.min(1, v)) * 100));
});

function radarPoint(index: number, value: number) {
  const angle = index * 2 * Math.PI / moodEntries.value.length - Math.PI / 2;
  const radius = 44 * Math.min(1, Math.max(0, value));
  return [50 + radius * Math.cos(angle), 50 + radius * Math.sin(angle)].join(',');
}
const moodPolygon = computed(() => moodEntries.value.map((m, i) => radarPoint(i, m.value)).join(' '));

function nodeColor(node: MriNode): string {
  const raw = node.color || KIND_META[node.kind]?.color || '#7cb8ff';
  return typeof raw === 'string' && raw.trim() ? raw.trim() : '#7cb8ff';
}

function colorWithAlpha(color: string, alpha: number): string {
  const a = Math.max(0, Math.min(1, Number.isFinite(alpha) ? alpha : 1));
  const c = color.trim();
  const hex6 = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(c);
  if (hex6) {
    return `rgba(${parseInt(hex6[1], 16)}, ${parseInt(hex6[2], 16)}, ${parseInt(hex6[3], 16)}, ${a})`;
  }
  const hex3 = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/i.exec(c);
  if (hex3) {
    return `rgba(${parseInt(hex3[1] + hex3[1], 16)}, ${parseInt(hex3[2] + hex3[2], 16)}, ${parseInt(hex3[3] + hex3[3], 16)}, ${a})`;
  }
  const rgb = /^rgba?\(([^)]+)\)$/i.exec(c);
  if (rgb) {
    const parts = rgb[1].split(',').map((p) => Number.parseFloat(p.trim()));
    if (parts.length >= 3 && parts.slice(0, 3).every(Number.isFinite)) {
      return `rgba(${parts[0]}, ${parts[1]}, ${parts[2]}, ${a})`;
    }
  }
  return `rgba(124, 184, 255, ${a})`;
}

function getLayoutBox(w: number, h: number) {
  const padX = Math.max(40, Math.min(80, w * 0.07));
  const padY = Math.max(44, Math.min(72, h * 0.09));
  return { padX, padY, innerW: Math.max(100, w - padX * 2), innerH: Math.max(100, h - padY * 2) };
}

function worldToScreen(nx: number, ny: number, w: number, h: number) {
  const { padX, padY, innerW, innerH } = getLayoutBox(w, h);
  const bx = padX + nx * innerW;
  const by = padY + ny * innerH;
  const cx = w / 2;
  const cy = h / 2;
  return {
    x: cx + (bx - cx) * cam.zoom + cam.x,
    y: cy + (by - cy) * cam.zoom + cam.y,
  };
}

function nodeRadius(n: MriNode) {
  const w = Number(n.weight ?? 0.8);
  return Math.max(5.5, Math.min(16, 5.5 + w * 5.2)) * Math.max(0.75, Math.min(1.4, cam.zoom * 0.92));
}

function scheduleDraw() {
  const canvas = canvasRef.value;
  if (document.hidden || props.backgrounded || !canvas || canvas.clientWidth <= 0 || canvas.clientHeight <= 0) {
    return;
  }
  if (animRaf !== null) {
    forceDraw = true;
    return;
  }
  if (rafId !== null) return;
  rafId = requestAnimationFrame(() => {
    rafId = null;
    draw();
  });
}

const bgCache: { canvas: HTMLCanvasElement | null; w: number; h: number; dpr: number } = {
  canvas: null,
  w: 0,
  h: 0,
  dpr: 0,
};
const glowSpriteCache = new Map<string, HTMLCanvasElement>();
const GLOW_SPRITE_SIZE = 64;
const MAX_GLOW_SPRITES = 64;
let sweepSpriteCache: HTMLCanvasElement | null = null;

function ensureBgCache(w: number, h: number, dpr: number): HTMLCanvasElement | null {
  if (typeof document === 'undefined') return null;
  const tw = Math.round(w * dpr);
  const th = Math.round(h * dpr);
  if (bgCache.canvas && bgCache.w === tw && bgCache.h === th && bgCache.dpr === dpr) {
    return bgCache.canvas;
  }
  const off = bgCache.canvas || document.createElement('canvas');
  off.width = tw;
  off.height = th;
  const octx = off.getContext('2d');
  if (!octx) return null;
  octx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const bgGrad = octx.createRadialGradient(w * 0.5, h * 0.46, 20, w * 0.5, h * 0.46, Math.max(w, h) * 0.65);
  bgGrad.addColorStop(0, '#101420');
  bgGrad.addColorStop(0.65, '#090B10');
  bgGrad.addColorStop(1, '#08090C');
  octx.fillStyle = bgGrad;
  octx.fillRect(0, 0, w, h);
  bgCache.canvas = off;
  bgCache.w = tw;
  bgCache.h = th;
  bgCache.dpr = dpr;
  return off;
}

function getGlowSprite(color: string): HTMLCanvasElement | null {
  if (typeof document === 'undefined') return null;
  const hit = glowSpriteCache.get(color);
  if (hit) return hit;
  if (glowSpriteCache.size >= MAX_GLOW_SPRITES) {
    const oldest = glowSpriteCache.keys().next().value;
    if (oldest !== undefined) glowSpriteCache.delete(oldest);
  }
  const off = document.createElement('canvas');
  off.width = GLOW_SPRITE_SIZE;
  off.height = GLOW_SPRITE_SIZE;
  const octx = off.getContext('2d');
  if (!octx) return null;
  const half = GLOW_SPRITE_SIZE / 2;
  const g = octx.createRadialGradient(half, half, half * 0.08, half, half, half);
  g.addColorStop(0, colorWithAlpha(color, 1));
  g.addColorStop(0.45, colorWithAlpha(color, 0.36));
  g.addColorStop(1, colorWithAlpha(color, 0));
  octx.fillStyle = g;
  octx.fillRect(0, 0, GLOW_SPRITE_SIZE, GLOW_SPRITE_SIZE);
  glowSpriteCache.set(color, off);
  return off;
}

function getSweepSprite(): HTMLCanvasElement | null {
  if (typeof document === 'undefined') return null;
  if (sweepSpriteCache) return sweepSpriteCache;
  const size = 256;
  const off = document.createElement('canvas');
  off.width = size;
  off.height = size;
  const octx = off.getContext('2d');
  if (!octx) return null;
  const half = size / 2;
  const arcSpan = Math.PI * 0.28;
  const g = octx.createRadialGradient(half, half, half * 0.07, half, half, half);
  g.addColorStop(0, 'rgba(92, 211, 230, 0)');
  g.addColorStop(0.65, 'rgba(92, 211, 230, 0.055)');
  g.addColorStop(1, 'rgba(92, 211, 230, 0.015)');
  octx.fillStyle = g;
  octx.beginPath();
  octx.moveTo(half, half);
  octx.arc(half, half, half, -arcSpan, 0);
  octx.closePath();
  octx.fill();
  sweepSpriteCache = off;
  return off;
}

function draw(frameMs = performance.now()) {
  zoomPercent.value = Math.round(cam.zoom * 100);
  const canvas = canvasRef.value;
  if (!canvas) return;
  const w = canvas.clientWidth;
  const h = canvas.clientHeight;
  if (w <= 0 || h <= 0) return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const targetW = Math.round(w * dpr);
  const targetH = Math.round(h * dpr);
  if (canvas.width !== targetW || canvas.height !== targetH) {
    canvas.width = targetW;
    canvas.height = targetH;
  }
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  // Always-dark precision optical scanner bay in both Dark and Light themes.
  // Paint solid base then blit cached radial vignette to avoid per-frame gradient churn.
  ctx.fillStyle = '#08090C';
  ctx.fillRect(0, 0, w, h);
  const cachedBg = ensureBgCache(w, h, dpr);
  if (cachedBg) {
    ctx.drawImage(cachedBg, 0, 0, w, h);
  }

  // Subtle polar telemetry rings & precision crosshair ticks
  ctx.save();
  const center = worldToScreen(0.5, 0.46, w, h);
  const sweepR = 180 * cam.zoom;
  if (!mriReducedMotion) {
    // Calm polar radar sweep sector (18s rev, 5.5% cyan alpha) from pre-baked offscreen sprite.
    // Driven solely by accumulated active animation time so idle↔active transitions never jump.
    const angle = ((animElapsedMs / 18000) * Math.PI * 2) % (Math.PI * 2);
    const sweepSprite = getSweepSprite();
    if (sweepSprite) {
      ctx.save();
      ctx.translate(center.x, center.y);
      ctx.rotate(angle);
      ctx.drawImage(sweepSprite, -sweepR, -sweepR, sweepR * 2, sweepR * 2);
      ctx.restore();
    }
    ctx.strokeStyle = 'rgba(92, 211, 230, 0.14)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(center.x, center.y);
    ctx.lineTo(center.x + Math.cos(angle) * sweepR, center.y + Math.sin(angle) * sweepR);
    ctx.stroke();
  }
  ctx.strokeStyle = 'rgba(92, 211, 230, 0.08)';
  ctx.lineWidth = 1;
  for (const r of [90, 180]) {
    ctx.beginPath();
    ctx.arc(center.x, center.y, r * cam.zoom, 0, Math.PI * 2);
    ctx.stroke();
  }
  ctx.setLineDash([4, 6]);
  ctx.strokeStyle = 'rgba(139, 150, 255, 0.07)';
  ctx.beginPath();
  ctx.arc(center.x, center.y, 290 * cam.zoom, 0, Math.PI * 2);
  ctx.stroke();
  ctx.setLineDash([]);

  // Center crosshair & degree ticks on mid ring
  const arm = 10 * Math.max(0.8, Math.min(1.25, cam.zoom));
  ctx.strokeStyle = 'rgba(92, 211, 230, 0.16)';
  ctx.beginPath();
  ctx.moveTo(center.x - arm, center.y);
  ctx.lineTo(center.x + arm, center.y);
  ctx.moveTo(center.x, center.y - arm);
  ctx.lineTo(center.x, center.y + arm);
  ctx.stroke();

  const tickR = sweepR;
  ctx.strokeStyle = 'rgba(92, 211, 230, 0.13)';
  for (let i = 0; i < 24; i++) {
    const a = (i / 24) * Math.PI * 2;
    const len = i % 6 === 0 ? 7 : 3.5;
    ctx.beginPath();
    ctx.moveTo(center.x + Math.cos(a) * (tickR - len * 0.5), center.y + Math.sin(a) * (tickR - len * 0.5));
    ctx.lineTo(center.x + Math.cos(a) * (tickR + len * 0.5), center.y + Math.sin(a) * (tickR + len * 0.5));
    ctx.stroke();
  }
  ctx.restore();

  const nodes = visibleNodes.value;
  const posMap = new Map<string, { x: number; y: number; r: number; node: MriNode }>();
  for (const node of nodes) {
    const eff = getEffectiveNodePos(node);
    const pt = worldToScreen(eff.nx, eff.ny, w, h);
    posMap.set(node.id, { x: pt.x, y: pt.y, r: nodeRadius(node), node });
  }

  // Shockwave rings (under nodes, over grid)
  const activeWaves = shockwaves.map((sw) => {
    const p = worldToScreen(sw.wx, sw.wy, w, h);
    const t = Math.max(0, Math.min(1, (frameMs - sw.startMs) / 860));
    const ease = 1 - Math.pow(1 - t, 3);
    const radius = (8 + ease * 202) * cam.zoom;
    const alpha = Math.pow(1 - t, 1.8) * 0.68;
    return { x: p.x, y: p.y, radius, alpha, color: sw.color };
  });
  for (const wave of activeWaves) {
    if (wave.alpha <= 0.01) continue;
    ctx.save();
    ctx.strokeStyle = wave.color;
    ctx.globalAlpha = wave.alpha;
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    ctx.arc(wave.x, wave.y, wave.radius, 0, Math.PI * 2);
    ctx.stroke();
    ctx.globalAlpha = wave.alpha * 0.25;
    ctx.lineWidth = 7;
    ctx.beginPath();
    ctx.arc(wave.x, wave.y, wave.radius, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
  }

  // Edges (dim pass first, lit pass on top with subtle optical curve)
  const focusId = hoveredId.value || selectedId.value;
  const neighbors = new Set<string>();
  const dimEdges: Array<{ ax: number; ay: number; bx: number; by: number; cx: number; cy: number }> = [];
  const litEdges: Array<{ ax: number; ay: number; bx: number; by: number; cx: number; cy: number }> = [];
  for (const edge of visibleEdges.value) {
    const a = posMap.get(edge.source);
    const b = posMap.get(edge.target);
    if (!a || !b) continue;
    if (focusId && edge.source === focusId) neighbors.add(edge.target);
    if (focusId && edge.target === focusId) neighbors.add(edge.source);
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const dist = Math.hypot(dx, dy) || 1;
    const sign = edge.source < edge.target ? 1 : -1;
    const bend = Math.min(26, dist * 0.11) * sign;
    const seg = {
      ax: a.x,
      ay: a.y,
      bx: b.x,
      by: b.y,
      cx: (a.x + b.x) * 0.5 - (dy / dist) * bend,
      cy: (a.y + b.y) * 0.5 + (dx / dist) * bend,
    };
    const isLit = Boolean(focusId && (edge.source === focusId || edge.target === focusId));
    if (isLit) litEdges.push(seg);
    else dimEdges.push(seg);
  }
  ctx.save();
  ctx.lineCap = 'round';
  ctx.strokeStyle = focusId ? 'rgba(148, 163, 184, 0.10)' : 'rgba(148, 163, 184, 0.18)';
  ctx.lineWidth = 1;
  ctx.beginPath();
  for (const e of dimEdges) {
    ctx.moveTo(e.ax, e.ay);
    ctx.quadraticCurveTo(e.cx, e.cy, e.bx, e.by);
  }
  ctx.stroke();

  if (litEdges.length) {
    ctx.strokeStyle = 'rgba(92, 211, 230, 0.22)';
    ctx.lineWidth = 4.2;
    ctx.beginPath();
    for (const e of litEdges) {
      ctx.moveTo(e.ax, e.ay);
      ctx.quadraticCurveTo(e.cx, e.cy, e.bx, e.by);
    }
    ctx.stroke();

    ctx.strokeStyle = 'rgba(116, 226, 244, 0.86)';
    ctx.lineWidth = 1.65;
    ctx.beginPath();
    for (const e of litEdges) {
      ctx.moveTo(e.ax, e.ay);
      ctx.quadraticCurveTo(e.cx, e.cy, e.bx, e.by);
    }
    ctx.stroke();
  }

  // Traveling Bezier comet-tail synapse packets along lit edges (plus sparse ambient sparks)
  if (!mriReducedMotion) {
    const tBase = animElapsedMs / 1000;
    const drawComet = (e: { ax: number; ay: number; bx: number; by: number; cx: number; cy: number }, tRaw: number, colorHead: string, colorTail: string) => {
      for (let k = 3; k >= 0; k--) {
        const t = ((tRaw - k * 0.042) % 1 + 1) % 1;
        const u = 1 - t;
        const px = u * u * e.ax + 2 * u * t * e.cx + t * t * e.bx;
        const py = u * u * e.ay + 2 * u * t * e.cy + t * t * e.by;
        const alpha = k === 0 ? 0.96 : (0.58 - k * 0.15);
        const rad = k === 0 ? 2.4 : (1.9 - k * 0.35);
        ctx.fillStyle = k === 0 ? colorHead : colorTail;
        ctx.globalAlpha = Math.max(0.08, alpha);
        ctx.beginPath();
        ctx.arc(px, py, Math.max(0.8, rad), 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.globalAlpha = 1;
    };
    for (let i = 0; i < litEdges.length; i++) {
      const e = litEdges[i];
      const phase = ((tBase * (0.48 + (i % 3) * 0.07) + i * 0.27) % 1 + 1) % 1;
      drawComet(e, phase, '#E6FBFF', i % 2 === 0 ? '#5CD3E6' : '#F0BD6E');
    }
    if (!litEdges.length && dimEdges.length) {
      const step = Math.max(1, Math.floor(dimEdges.length / 5));
      for (let i = 0; i < dimEdges.length; i += step) {
        const e = dimEdges[i];
        const phase = ((tBase * 0.22 + i * 0.31) % 1 + 1) % 1;
        drawComet(e, phase, 'rgba(195, 224, 255, 0.72)', 'rgba(92, 211, 230, 0.45)');
      }
    }
  }
  ctx.restore();

  // Nodes
  for (const { x, y, r, node } of posMap.values()) {
    const col = nodeColor(node);
    const isSel = node.id === selectedId.value;
    const isHov = node.id === hoveredId.value;
    const isNeighbor = Boolean(focusId && neighbors.has(node.id));
    const dimmed = focusId && focusId !== node.id && !isNeighbor;
    let waveBoost = 0;
    for (const wave of activeWaves) {
      const distW = Math.abs(Math.hypot(x - wave.x, y - wave.y) - wave.radius);
      if (distW < 22 * cam.zoom) {
        waveBoost = Math.max(waveBoost, (1 - distW / (22 * cam.zoom)) * wave.alpha);
      }
    }
    ctx.save();
    ctx.globalAlpha = dimmed ? Math.min(1, 0.26 + waveBoost * 0.7) : 1;

    // Halo (pre-baked offscreen glow sprite; zero per-frame createRadialGradient allocations)
    const glowR = r * (isSel || isHov ? 3.4 : isNeighbor ? 2.6 : 2.2) * (1 + waveBoost * 0.75);
    const haloSprite = getGlowSprite(col);
    if (haloSprite) {
      const prevAlpha = ctx.globalAlpha;
      ctx.globalAlpha = prevAlpha * (isSel || isHov || isNeighbor ? 0.5 : 0.4);
      ctx.drawImage(haloSprite, x - glowR, y - glowR, glowR * 2, glowR * 2);
      ctx.globalAlpha = prevAlpha;
    }

    // Shape by kind
    ctx.fillStyle = col;
    ctx.beginPath();
    if (node.kind === 'dream' || node.kind === 'aesthetic') {
      const d = r * 1.15;
      ctx.moveTo(x, y - d);
      ctx.lineTo(x + d, y);
      ctx.lineTo(x, y + d);
      ctx.lineTo(x - d, y);
      ctx.closePath();
    } else {
      ctx.arc(x, y, r, 0, Math.PI * 2);
    }
    ctx.fill();

    // Specular core
    ctx.fillStyle = 'rgba(255,255,255,0.76)';
    ctx.beginPath();
    ctx.arc(x - r * 0.22, y - r * 0.22, Math.max(1.5, r * 0.34), 0, Math.PI * 2);
    ctx.fill();

    if (node.id === 'memory-self' || (node.weight || 0) >= 1.2) {
      ctx.beginPath();
      ctx.ellipse(x, y, r * 1.85, r * .54, -.39, 0, Math.PI * 2);
      ctx.strokeStyle = '#E9BD7A';
      ctx.lineWidth = 1.15;
      ctx.stroke();
    }
    if (isSel || isHov) {
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.arc(x, y, r + 4, 0, Math.PI * 2);
      ctx.stroke();
    } else if (isNeighbor) {
      ctx.strokeStyle = 'rgba(226, 236, 255, 0.52)';
      ctx.lineWidth = 1.25;
      ctx.beginPath();
      ctx.arc(x, y, r + 3.2, 0, Math.PI * 2);
      ctx.stroke();
    }
    ctx.restore();
  }

  // Two-tier collision-avoided labels: crisp primary/focus pills + subtle low-opacity micro-labels
  const ranked = [...posMap.values()].sort((a, b) => {
    const score = (item: typeof a) =>
      (item.node.id === selectedId.value ? 1000 : 0)
      + (item.node.id === hoveredId.value ? 900 : 0)
      + (neighbors.has(item.node.id) ? 300 : 0)
      + (item.node.weight ?? 0.5) * 10;
    return score(b) - score(a);
  });
  const isFocused = (id: string) => id === selectedId.value || id === hoveredId.value;
  const primaryCap = cam.zoom < 1.35 ? (w < 640 ? 5 : 7) : Math.min(16, Math.max(8, Math.round(cam.zoom * 10)));
  const totalCap = Math.min(34, Math.max(12, Math.floor((w * h) / 14500) + (cam.zoom >= 1.25 ? 8 : 0)));
  const placed: Array<{ x1: number; y1: number; x2: number; y2: number }> = [];
  const allPos = [...posMap.values()];
  let primaryShown = 0;
  let totalShown = 0;
  const topGuard = w < 640 ? 86 : 56;
  const bottomGuard = w < 640 ? 68 : 48;

  const seenKinds = new Set<string>();
  for (const item of ranked) {
    const focused = isFocused(item.node.id);
    const isNeighbor = Boolean(focusId && neighbors.has(item.node.id));
    const isPrimary = focused || isNeighbor || primaryShown < primaryCap;
    if (!focused && totalShown >= totalCap) continue;

    if (focusId && !isNeighbor && !focused) continue;
    const wideView = cam.zoom < .85 && !focused;
    if (wideView && seenKinds.has(item.node.kind)) continue;
    if (wideView) seenKinds.add(item.node.kind);
    const fontSize = focused ? 13 : isPrimary ? 12 : 11;
    const maxChars = focused ? 18 : isPrimary ? 14 : 10;
    const rawText = wideView ? kindLabel(item.node.kind) : item.node.label.length > maxChars ? `${item.node.label.slice(0, maxChars)}…` : item.node.label;
    ctx.font = `${focused ? '600' : '500'} ${fontSize}px "Inter", "PingFang SC", "Microsoft YaHei UI", sans-serif`;
    const tw = ctx.measureText(rawText).width;
    const padH = focused || isNeighbor ? 14 : isPrimary ? 10 : 6;
    const bw = tw + padH;
    const bh = focused ? 21 : isPrimary ? 19 : 15;
    const gap = isPrimary ? 8 : 6;
    const candidates = [
      { bx: item.x + item.r + gap, by: item.y - bh / 2 },
      { bx: item.x - item.r - gap - bw, by: item.y - bh / 2 },
      { bx: item.x - bw / 2, by: item.y - item.r - 6 - bh },
      { bx: item.x - bw / 2, by: item.y + item.r + 6 },
      // Small vertical/horizontal offsets (+/- 14px) to resolve dense cluster collisions cleanly
      { bx: item.x + item.r + gap, by: item.y - bh / 2 - 14 },
      { bx: item.x + item.r + gap, by: item.y - bh / 2 + 14 },
      { bx: item.x - item.r - gap - bw, by: item.y - bh / 2 - 14 },
      { bx: item.x - item.r - gap - bw, by: item.y - bh / 2 + 14 },
      { bx: item.x - bw / 2 + 14, by: item.y - item.r - 6 - bh - 12 },
      { bx: item.x - bw / 2 - 14, by: item.y + item.r + 6 + 12 },
    ];
    const inBounds = (box: { x1: number; y1: number; x2: number; y2: number }) =>
      box.x1 >= 6 && box.y1 >= topGuard && box.x2 <= w - 6 && box.y2 <= h - bottomGuard;
    const collidesLabel = (box: { x1: number; y1: number; x2: number; y2: number }) =>
      placed.some(
        (p) => !(box.x2 + 4 < p.x1 || box.x1 - 4 > p.x2 || box.y2 + 3 < p.y1 || box.y1 - 3 > p.y2),
      );
    const collidesNode = (box: { x1: number; y1: number; x2: number; y2: number }) =>
      allPos.some((other) => {
        if (other.node.id === item.node.id) return false;
        const nr = other.r + (isPrimary ? 4 : 5);
        return !(box.x2 < other.x - nr || box.x1 > other.x + nr || box.y2 < other.y - nr || box.y1 > other.y + nr);
      });

    let pick: { x1: number; y1: number; x2: number; y2: number } | null = null;
    // Pass 1: strictly avoid both placed labels AND other star nodes
    for (const c of candidates) {
      const box = { x1: c.bx, y1: c.by, x2: c.bx + bw, y2: c.by + bh };
      if (!inBounds(box)) continue;
      if (!collidesLabel(box) && !collidesNode(box)) {
        pick = box;
        break;
      }
    }
    // Pass 2 (focused hovered/selected labels only): prefer avoiding placed labels even if near another star
    if (!pick && focused) {
      for (const c of candidates) {
        const box = { x1: c.bx, y1: c.by, x2: c.bx + bw, y2: c.by + bh };
        if (!inBounds(box)) continue;
        if (!collidesLabel(box)) {
          pick = box;
          break;
        }
      }
    }
    // Pass 3 (focused fallback): guarantee hovered/selected label always stays visible
    if (!pick && focused) {
      const fallback = candidates.find((c) => inBounds({ x1: c.bx, y1: c.by, x2: c.bx + bw, y2: c.by + bh })) ?? candidates[0];
      pick = { x1: fallback.bx, y1: fallback.by, x2: fallback.bx + bw, y2: fallback.by + bh };
    }
    if (!pick) continue;
    placed.push(pick);
    totalShown += 1;
    if (isPrimary) primaryShown += 1;

    ctx.save();
    ctx.textBaseline = 'middle';
    const textX = pick.x1 + padH / 2;
    const textY = pick.y1 + bh / 2 + 0.5;
    if (focused) {
      ctx.fillStyle = 'rgba(11, 14, 22, 0.94)';
      ctx.strokeStyle = nodeColor(item.node);
      ctx.lineWidth = 1.15;
      roundRect(ctx, pick.x1, pick.y1, bw, bh, 6);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = '#F3F5FA';
      ctx.fillText(rawText, textX, textY);
    } else if (isNeighbor) {
      ctx.fillStyle = 'rgba(11, 14, 22, 0.86)';
      ctx.strokeStyle = colorWithAlpha(nodeColor(item.node), 0.6);
      ctx.lineWidth = 1;
      roundRect(ctx, pick.x1, pick.y1, bw, bh, 5);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = '#E8ECF6';
      ctx.fillText(rawText, textX, textY);
    } else if (isPrimary && cam.zoom >= 1.35) {
      ctx.fillStyle = 'rgba(13, 15, 21, 0.9)';
      ctx.strokeStyle = 'rgba(255,255,255,0.14)';
      ctx.lineWidth = 1;
      roundRect(ctx, pick.x1, pick.y1, bw, bh, 6);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = '#ECEDF1';
      ctx.fillText(rawText, textX, textY);
    } else if (isPrimary) {
      ctx.lineJoin = 'round';
      ctx.strokeStyle = 'rgba(9, 12, 20, 0.88)';
      ctx.lineWidth = 3.2;
      ctx.strokeText(rawText, textX, textY);
      ctx.fillStyle = focusId ? 'rgba(218, 224, 238, 0.52)' : 'rgba(232, 235, 244, 0.86)';
      ctx.fillText(rawText, textX, textY);
    } else {
      ctx.lineJoin = 'round';
      ctx.strokeStyle = 'rgba(8, 10, 16, 0.82)';
      ctx.lineWidth = 2.6;
      ctx.strokeText(rawText, textX, textY);
      ctx.fillStyle = focusId ? 'rgba(176, 186, 210, 0.28)' : 'rgba(196, 205, 226, 0.56)';
      ctx.fillText(rawText, textX, textY);
    }
    ctx.restore();
  }

  let labelOverlaps = 0;
  for (let i = 0; i < placed.length; i++) {
    const a = placed[i];
    for (let j = i + 1; j < placed.length; j++) {
      const b = placed[j];
      if (!(a.x2 <= b.x1 || a.x1 >= b.x2 || a.y2 <= b.y1 || a.y1 >= b.y2)) {
        labelOverlaps += 1;
      }
    }
  }
  canvas.dataset.placedLabels = String(placed.length);
  canvas.dataset.labelOverlaps = String(labelOverlaps);
}

function roundRect(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

function hitTest(clientX: number, clientY: number): MriNode | null {
  const canvas = canvasRef.value;
  if (!canvas) return null;
  const rect = canvas.getBoundingClientRect();
  const px = clientX - rect.left;
  const py = clientY - rect.top;
  let best: MriNode | null = null;
  let bestD = Infinity;
  for (const node of visibleNodes.value) {
    const eff = getEffectiveNodePos(node);
    const pt = worldToScreen(eff.nx, eff.ny, rect.width, rect.height);
    const r = nodeRadius(node) + 6;
    const d = Math.hypot(px - pt.x, py - pt.y);
    if (d <= r && d < bestD) {
      bestD = d;
      best = node;
    }
  }
  return best;
}

function onPointerDown(e: PointerEvent) {
  stopHover();
  stopPanAnim();
  if (windowBlurred && !document.hidden && !props.backgrounded) {
    windowBlurred = false;
    ensureAnimLoop();
  }
  const hit = hitTest(e.clientX, e.clientY);
  if (hit) {
    const neighborIds: string[] = [];
    for (const edge of visibleEdges.value) {
      if (edge.source === hit.id) neighborIds.push(edge.target);
      else if (edge.target === hit.id) neighborIds.push(edge.source);
    }
    const existing = springOffsets.get(hit.id);
    drag = {
      active: true,
      moved: false,
      mode: 'node',
      nodeId: hit.id,
      neighborIds,
      sx: e.clientX,
      sy: e.clientY,
      cx: cam.x,
      cy: cam.y,
      wx: hit.x,
      wy: hit.y,
      startDx: existing?.dx || 0,
      startDy: existing?.dy || 0,
    };
  } else {
    drag = {
      active: true,
      moved: false,
      mode: 'pan',
      nodeId: null,
      neighborIds: [],
      sx: e.clientX,
      sy: e.clientY,
      cx: cam.x,
      cy: cam.y,
      wx: 0,
      wy: 0,
      startDx: 0,
      startDy: 0,
    };
  }
  canvasRef.value?.setPointerCapture?.(e.pointerId);
}

function onPointerMove(e: PointerEvent) {
  if (drag.active) {
    const dx = e.clientX - drag.sx;
    const dy = e.clientY - drag.sy;
    if (Math.hypot(dx, dy) >= 4) drag.moved = true;
    if (drag.mode === 'node' && drag.nodeId) {
      if (drag.moved && canvasRef.value) {
        const box = getLayoutBox(canvasRef.value.clientWidth, canvasRef.value.clientHeight);
        const wdx = dx / (box.innerW * cam.zoom);
        const wdy = dy / (box.innerH * cam.zoom);
        const s = getSpring(drag.nodeId);
        s.dx = drag.startDx + wdx;
        s.dy = drag.startDy + wdy;
        s.vx = 0;
        s.vy = 0;
        for (const nid of drag.neighborIds) {
          const ns = getSpring(nid);
          ns.dx += (s.dx * 0.18 - ns.dx) * 0.35;
          ns.dy += (s.dy * 0.18 - ns.dy) * 0.35;
          ns.vx = 0;
          ns.vy = 0;
        }
        ensureAnimLoop();
      }
      return;
    }
    cam.x = drag.cx + dx;
    cam.y = drag.cy + dy;
    scheduleDraw();
    return;
  }
  hoverX = e.clientX;
  hoverY = e.clientY;
  if (hoverFrame) return;
  hoverFrame = requestAnimationFrame(() => {
    hoverFrame = 0;
    const nextId = hitTest(hoverX, hoverY)?.id || null;
    if (nextId !== hoveredId.value) {
      hoveredId.value = nextId;
      if (rafId === null && animRaf === null) draw();
      else {
        forceDraw = true;
        ensureAnimLoop();
      }
    }
  });
}

function onPointerUp(e: PointerEvent) {
  const wasNode = drag.mode === 'node' && drag.nodeId;
  const wasMoved = drag.moved;
  if (!wasMoved) {
    const hit = hitTest(e.clientX, e.clientY);
    if (hit) {
      selectedId.value = hit.id;
      drawerOpen.value = true;
      drawerTab.value = 'semantics';
      fireShockwave(hit.x, hit.y, nodeColor(hit));
    } else {
      selectedId.value = null;
    }
    scheduleDraw();
  } else if (wasNode) {
    ensureAnimLoop();
  }
  drag.active = false;
  drag.nodeId = null;
  drag.neighborIds = [];
}

function onWheel(e: WheelEvent) {
  e.preventDefault();
  const factor = e.deltaY < 0 ? 1.14 : 0.88;
  zoomBy(factor, { clientX: e.clientX, clientY: e.clientY });
}

function zoomBy(factor: number, anchor?: { clientX: number; clientY: number }) {
  stopPanAnim();
  const oldZoom = cam.zoom;
  const newZoom = Math.max(0.45, Math.min(3.5, oldZoom * factor));
  if (newZoom === oldZoom) return;
  const ratio = newZoom / oldZoom;
  const canvas = canvasRef.value;
  if (canvas && anchor) {
    const rect = canvas.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      const px = anchor.clientX - rect.left;
      const py = anchor.clientY - rect.top;
      const cx = rect.width / 2;
      const cy = rect.height / 2;
      cam.x = (px - cx) - ((px - cx) - cam.x) * ratio;
      cam.y = (py - cy) - ((py - cy) - cam.y) * ratio;
    } else {
      cam.x *= ratio;
      cam.y *= ratio;
    }
  } else {
    // Anchor zoom to viewport center when triggered from toolbar buttons
    cam.x *= ratio;
    cam.y *= ratio;
  }
  cam.zoom = newZoom;
  scheduleDraw();
}

function resetView() {
  stopPanAnim();
  cam.x = 0;
  cam.y = 0;
  cam.zoom = 1;
  scheduleDraw();
}

function focusNodeOnCanvas(nodeId: string, revealIfFiltered = true) {
  const target = allNodeMap.value.get(nodeId);
  if (!target) return;
  if (revealIfFiltered && !visibleIdSet.value.has(nodeId)) {
    activeKind.value = 'all';
    query.value = '';
  }
  selectedId.value = nodeId;
  drawerOpen.value = true;
  drawerTab.value = 'semantics';

  const canvas = canvasRef.value;
  if (!canvas || canvas.clientWidth <= 0 || canvas.clientHeight <= 0) {
    scheduleDraw();
    return;
  }
  const w = canvas.clientWidth;
  const h = canvas.clientHeight;
  const { padX, padY, innerW, innerH } = getLayoutBox(w, h);
  const bx = padX + target.x * innerW;
  const by = padY + target.y * innerH;
  const targetZoom = Math.max(cam.zoom, 1.08);
  const targetX = (w / 2 - bx) * targetZoom;
  const targetY = (h / 2 - by) * targetZoom;

  stopPanAnim();
  const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
  if (reduced) {
    cam.x = targetX;
    cam.y = targetY;
    cam.zoom = targetZoom;
    scheduleDraw();
    return;
  }
  const sx = cam.x;
  const sy = cam.y;
  const sz = cam.zoom;
  const start = performance.now();
  const duration = 280;
  const tick = (now: number) => {
    const t = Math.min(1, (now - start) / duration);
    const e = 1 - Math.pow(1 - t, 3);
    cam.x = sx + (targetX - sx) * e;
    cam.y = sy + (targetY - sy) * e;
    cam.zoom = sz + (targetZoom - sz) * e;
    draw();
    if (t < 1) {
      panAnimId = requestAnimationFrame(tick);
    } else {
      panAnimId = null;
    }
  };
  panAnimId = requestAnimationFrame(tick);
}

function onDrawerTabKeydown(e: KeyboardEvent) {
  if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
    e.preventDefault();
    drawerTab.value = drawerTab.value === 'semantics' ? 'telemetry' : 'semantics';
  }
}

async function toggleFullscreen() {
  const el = stageRef.value;
  if (!el) return;
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else if (isFullscreen.value) isFullscreen.value = false;
    else if (document.fullscreenEnabled && el.requestFullscreen) await el.requestFullscreen();
    else isFullscreen.value = true;
  } catch {
    isFullscreen.value = !isFullscreen.value;
  }
}

let readVersion = 0;
async function load() {
  if (!props.bridge || !props.bridgeReady) return;
  const version = ++readVersion;
  loading.value = true;
  scanFailed.value = false;
  try {
    const data = await props.bridge.apiGet<MriSnapshot>('page/mri/snapshot');
    if (version !== readVersion) return;
    if (data?.ok) {
      // Older snapshots may omit layout coordinates. A non-finite value
      // would abort the entire canvas draw, including unrelated nodes.
      const nodes = (Array.isArray(data.nodes) ? data.nodes : [])
        .filter((node) => node && typeof node.id === 'string')
        .map((node) => ({
          ...node,
          x: Number.isFinite(node.x) ? Math.min(1, Math.max(0, node.x)) : 0.5,
          y: Number.isFinite(node.y) ? Math.min(1, Math.max(0, node.y)) : 0.5,
          weight: Number.isFinite(node.weight) ? node.weight : undefined,
        }));
      snapshot.value = { ...data, nodes };
      ambientEnabled.value = Boolean(data.ambient?.enabled);
      const requestedFocusId = (props.focusNodeId || (!selectedId.value && props.origin ? clues.value[0]?.node.id : '') || '').trim();
      const matchedFocusNode = requestedFocusId
        ? nodes.find((n) => n.id === requestedFocusId)
        : null;
      if (matchedFocusNode) {
        selectedId.value = matchedFocusNode.id;
        drawerOpen.value = true;
      } else if (selectedId.value && !nodes.some(n => n.id === selectedId.value)) {
        selectedId.value = null;
      }
      await nextTick();
      if (version === readVersion) {
        if (requestedFocusId) {
          if (matchedFocusNode) {
            focusNodeOnCanvas(matchedFocusNode.id, true);
          } else {
            forceDraw = true;
            ensureAnimLoop();
          }
          emit('focusConsumed');
        } else {
          forceDraw = true;
          ensureAnimLoop();
        }
      }
    } else {
      scanFailed.value = true;
      emit('toast', 'warn', '潜意识 MRI 快照暂不可用');
    }
  } catch {
    if (version !== readVersion) return;
    scanFailed.value = true;
    emit('toast', 'warn', '潜意识 MRI 快照读取失败');
  } finally {
    if (version === readVersion) loading.value = false;
  }
}

async function dreamNow() {
  if (!props.bridge || dreaming.value) return;
  dreaming.value = true;
  try {
    const res = await props.bridge.apiPost<any>('page/mri/dream-now', {});
    if (res?.ok && res?.dream) {
      emit('toast', 'ok', `已生成 REM 梦境：《${res.dream.title || '新梦境'}》`);
      await load();
    } else {
      const code = String(res?.error || '').trim().toLowerCase();
      const map: Record<string, string> = {
        timeout: '造梦超时',
        disabled: '造梦功能未启用',
        cooldown: '造梦冷却中，请稍后再试',
        daily_cap: '今日造梦已达上限',
        no_provider: '未配置可用模型',
        empty: '暂无可用记忆素材',
      };
      emit('toast', 'warn', map[code] || '本次未能生成梦境');
    }
  } catch {
    emit('toast', 'err', '造梦请求失败');
  } finally {
    dreaming.value = false;
  }
}

async function runWhatif() {
  if (!props.bridge || whatifBusy.value) return;
  whatifBusy.value = true;
  whatifResult.value = null;
  try {
    const ids = selectedId.value ? [selectedId.value] : visibleNodes.value.slice(0, 6).map((n) => n.id);
    const res = await props.bridge.apiPost<any>('page/mri/whatif', {
      nodes: ids,
      parameters: { strength: whatifStrength.value, warmth: 0.6, curiosity: 0.6 },
    });
    const nodes = res?.activated_nodes ?? res?.activated_ids ?? res?.activated;
    if (!Array.isArray(nodes)) throw new Error('Missing simulation result');
    const act = nodes.length;
    const modeMap: Record<string, string> = {
      normal: '常态', calm: '平静', warm: '温暖', curious: '好奇', playful: '轻快',
      reflective: '沉思', dreamy: '梦游', focused: '专注', alert: '警觉',
      resting: '小憩', resonance: '共鸣', associative: '联想', analytical: '解析', narrative: '叙事',
    };
    const axisLabels: Record<string, string> = {
      curiosity: '好奇',
      warmth: '温暖',
      restraint: '克制',
      energy: '活力',
      pout_level: '小脾气',
      owner_fatigue_est: '疲惫感',
    };
    const modeKey = String(res?.predicted_mode || '').trim().toLowerCase();
    const modeText = modeMap[modeKey] || modeKey;
    const beforeObj = res?.before && typeof res.before === 'object' ? res.before : {};
    const afterObj = res?.after && typeof res.after === 'object' ? res.after : {};
    const axes: WhatifAxisDelta[] = Object.keys(axisLabels)
      .filter((k) => Number.isFinite(Number(beforeObj[k])) && Number.isFinite(Number(afterObj[k])))
      .map((k) => {
        const b = Math.max(0, Math.min(1, Number(beforeObj[k])));
        const a = Math.max(0, Math.min(1, Number(afterObj[k])));
        return { key: k, label: axisLabels[k], before: b, after: a, delta: a - b };
      });
    const topNodes = nodes
      .map((item: any) => {
        const id = typeof item === 'string' ? item : String(item?.id || '');
        const rawRes = typeof item === 'object' && item !== null ? Number(item.resonance) : NaN;
        const resonance = Number.isFinite(rawRes) ? Math.max(0, Math.min(1, rawRes)) : 0;
        const label = allNodeMap.value.get(id)?.label || id;
        return { id, label, resonance };
      })
      .filter((n) => n.id)
      .sort((a, b) => b.resonance - a.resonance)
      .slice(0, 5);
    const blockedContent = Array.isArray(res?.blocked_content)
      ? res.blocked_content.map((x: unknown) => String(x || '').trim()).filter(Boolean).slice(0, 6)
      : [];
    const fw = res?.firewall && typeof res.firewall === 'object' ? res.firewall : null;
    const firewallBlocked = Boolean(
      fw && (fw.allowed === false || fw.blocked === true || blockedContent.length > 0),
    );
    const cacheRaw = Number(res?.estimated_cache_delta);
    whatifResult.value = {
      activated: act,
      modeText,
      cacheDelta: Number.isFinite(cacheRaw) ? cacheRaw : null,
      axes,
      topNodes,
      blockedContent,
      firewallBlocked,
      dynamicTail: typeof res?.dynamic_tail === 'string' ? res.dynamic_tail.trim() : '',
      summary: modeText ? `模式 ${modeText} · 激活 ${act} 节点` : `共鸣激活 ${act} 颗节点`,
    };
    const focusNode = selectedId.value ? allNodeMap.value.get(selectedId.value) : null;
    fireShockwave(focusNode?.x ?? 0.5, focusNode?.y ?? 0.46, '#F0BD6E');
  } catch {
    emit('toast', 'warn', '沙盘推演暂不可用');
  } finally {
    whatifBusy.value = false;
  }
}

async function toggleAmbient() {
  if (!props.bridge) return;
  const next = !ambientEnabled.value;
  try {
    await props.bridge.apiPost('page/ambient/toggle', { enabled: next });
    ambientEnabled.value = next;
    emit('toast', 'ok', next ? '已开启本地环境共鸣' : '已暂停本地环境共鸣');
  } catch {
    emit('toast', 'warn', '切换环境共鸣失败');
  }
}

function jumpNodeRoute(screen: ScreenId, node?: MriNode | null) {
  const ev = new CustomEvent('iris:navigate-screen', {
    cancelable: true,
    detail: {
      screen,
      nodeId: node?.id,
      kind: node?.kind,
      dayKey: node?.day_key,
    },
  });
  window.dispatchEvent(ev);
  if (!ev.defaultPrevented) {
    emit('navigate', screen);
  }
}

watch([visibleNodes, () => props.theme, drawerOpen], () => {
  if (needsAnimLoop()) {
    forceDraw = true;
    ensureAnimLoop();
  } else {
    stopAnimLoop();
    scheduleDraw();
  }
});
watch(() => props.backgrounded, (hidden) => {
  if (hidden) stopAnimLoop();
  else ensureAnimLoop();
});
watch(() => props.refreshNonce, () => { void load(); });
watch(() => props.bridgeReady, (ready) => { if (ready) void load(); });
watch(() => props.focusNodeId, (rawId) => {
  const id = (rawId || '').trim();
  if (!id || !snapshot.value) return;
  if (allNodeMap.value.has(id)) {
    focusNodeOnCanvas(id, true);
  }
  emit('focusConsumed');
});

function exitExpanded(e: KeyboardEvent) {
  if (e.key !== 'Escape' || !isFullscreen.value || e.defaultPrevented ||
      document.querySelector('[role="dialog"], [role="listbox"], .od-sel-menu')) return;
  e.preventDefault();
  e.stopPropagation();
  void toggleFullscreen();
}
let previousDrawer = true;
watch(isFullscreen, expanded => {
  if (expanded) {
    previousDrawer = drawerOpen.value;
    drawerOpen.value = false;
  } else {
    drawerOpen.value = previousDrawer;
  }
});
function onFullscreenChange() {
  isFullscreen.value = Boolean(document.fullscreenElement);
}

function onMriVisibility() {
  if (document.hidden || props.backgrounded) stopAnimLoop();
  else if (needsAnimLoop()) ensureAnimLoop();
}

function onMriWindowBlur() {
  windowBlurred = true;
  stopAnimLoop();
}

function onMriWindowFocus() {
  windowBlurred = false;
  ensureAnimLoop();
}

function onMriReducedMotion(ev: MediaQueryListEvent) {
  mriReducedMotion = ev.matches;
  if (mriReducedMotion) {
    shockwaves.length = 0;
    springOffsets.clear();
    stopAnimLoop();
    scheduleDraw();
  } else {
    ensureAnimLoop();
  }
}

onMounted(() => {
  if (props.bridgeReady) void load();
  if (canvasRef.value && typeof ResizeObserver === 'function') {
    ro = new ResizeObserver(() => {
      if (needsAnimLoop()) {
        forceDraw = true;
        ensureAnimLoop();
      } else {
        stopAnimLoop();
        scheduleDraw();
      }
    });
    ro.observe(canvasRef.value);
  }
  if (canvasRef.value && typeof IntersectionObserver === 'function') {
    mriIo = new IntersectionObserver((entries) => {
      mriInView = entries.some((en) => en.isIntersecting);
      if (mriInView) ensureAnimLoop();
      else stopAnimLoop();
    }, { threshold: 0.05 });
    mriIo.observe(canvasRef.value);
  }
  document.addEventListener('visibilitychange', onMriVisibility);
  window.addEventListener('blur', onMriWindowBlur);
  window.addEventListener('focus', onMriWindowFocus);
  mriReduceMq?.addEventListener?.('change', onMriReducedMotion);
  window.addEventListener('keydown', exitExpanded, true);
  document.addEventListener('fullscreenchange', onFullscreenChange);
  ensureAnimLoop();
});

onBeforeUnmount(() => {
  readVersion++;
  stopHover();
  stopPanAnim();
  stopAnimLoop();
  ro?.disconnect();
  mriIo?.disconnect();
  document.removeEventListener('visibilitychange', onMriVisibility);
  window.removeEventListener('blur', onMriWindowBlur);
  window.removeEventListener('focus', onMriWindowFocus);
  mriReduceMq?.removeEventListener?.('change', onMriReducedMotion);
  window.removeEventListener('keydown', exitExpanded, true);
  document.removeEventListener('fullscreenchange', onFullscreenChange);
  if (rafId !== null) cancelAnimationFrame(rafId);
  for (const sprite of glowSpriteCache.values()) {
    sprite.width = 0;
    sprite.height = 0;
  }
  glowSpriteCache.clear();
  if (bgCache.canvas) {
    bgCache.canvas.width = 0;
    bgCache.canvas.height = 0;
    bgCache.canvas = null;
    bgCache.w = 0;
    bgCache.h = 0;
    bgCache.dpr = 0;
  }
  if (sweepSpriteCache) {
    sweepSpriteCache.width = 0;
    sweepSpriteCache.height = 0;
    sweepSpriteCache = null;
  }
});
</script>

<template>
  <div ref="stageRef" class="mri-layout" :class="{ 'no-drawer': !drawerOpen, 'is-fs': isFullscreen }">
    <!-- Main Canvas Observatory -->
    <div class="mri-stage">
      <canvas
        ref="canvasRef"
        class="mri-canvas"
        @pointerdown="onPointerDown"
        @pointermove="onPointerMove"
        @pointerup="onPointerUp"
        @pointercancel="drag.active = false; clearHover()"
        @pointerleave="clearHover"
        @wheel="onWheel"
      />

      <div v-if="showScanProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在读取记忆星图" />
      <Transition name="mri-scan">
        <div v-if="!snapshot && (showScanProgress || scanFailed)" role="status" class="mri-scan">
          <template v-if="showScanProgress"><i aria-hidden="true"></i>正在读取记忆星图</template>
          <button v-else type="button" class="mri-stat-chip mri-stat-btn" @click="load">读取失败 · 重试</button>
        </div>
      </Transition>
      <div class="mri-hud">
      <!-- Top Floating Filter HUD -->
      <div class="mri-hud-top">
        <div class="mri-filters" role="group" aria-label="星图分类筛选">
          <button
            v-for="key in FILTER_KEYS"
            :key="key"
            type="button"
            class="mri-pill" :aria-pressed="activeKind === key"
            :class="{ 'is-active': activeKind === key }"
            :style="{ '--pill-c': KIND_META[key].color }"
            @click="activeKind = key"
          >
            <span class="mri-dot" />
            <span>{{ KIND_META[key].label }}</span>
          </button>
        </div>

        <div v-if="origin" class="mri-origin">
          <button class="od-btn od-btn--sm" type="button" @click="emit('returnReading')">
            ← 返回{{ origin.tab === 'life' ? '足迹' : '手札' }}
          </button>
          <button v-for="clue in clues" :key="clue.node.id" class="od-btn od-btn--sm" type="button"
            @click="focusNodeOnCanvas(clue.node.id)">{{ clue.reason }} · {{ clue.node.label }}</button>
          <span v-if="snapshot && !clues.length">暂无对应线索，浏览全部记忆</span>
        </div>
        <div class="mri-hud-actions">
          <label class="mri-search">
            <Search :size="13" />
            <input v-model="query" type="search" aria-label="筛选星名" placeholder="筛选星名…" />
          </label>
          <button
            type="button"
            class="od-btn od-btn--sm"
            :class="{ 'is-ambient-on': ambientEnabled }"
            :title="ambientEnabled ? '暂停环境共鸣桥接' : '开启环境共鸣桥接'"
            @click="toggleAmbient"
          >
            <Radio :size="13" />
            <span>{{ ambientEnabled ? '共鸣中' : '共鸣' }}</span>
          </button>
          <button type="button" class="od-btn od-btn--sm" :disabled="dreaming || !bridgeReady" @click="dreamNow">
            <MoonStar :size="13" />
            <span>{{ dreaming ? '造梦中…' : '造梦' }}</span>
          </button>
          <button type="button" class="od-btn od-btn--sm od-btn--icon" aria-label="重新扫描" :disabled="loading" @click="load">
            <RefreshCw :size="13" :class="{ 'is-spinning': loading }" />
          </button>
          <button
            type="button"
            class="od-btn od-btn--sm od-btn--icon"
            :aria-label="drawerOpen ? '收起检视栏' : '展开检视栏'"
            @click="drawerOpen = !drawerOpen"
          >
            <PanelRightClose v-if="drawerOpen" :size="14" />
            <PanelRightOpen v-else :size="14" />
          </button>
        </div>
      </div>

      <div class="mri-controls">
      <div class="mri-hud-bl">
        <span v-if="snapshot" class="mri-stat-chip mono" :data-live="!scanFailed && snapshot.source === 'live'">
          <span class="mri-time">{{ scanFailed ? '未更新' : snapshotClockLabel || '未提供快照时间' }}</span>
          <span class="mri-active" title="活跃节点">活跃 {{ snapshot.stats?.active_nodes ?? '—' }}</span>
          · {{ visibleNodes.length }} 颗星 · {{ zoomPercent }}%
        </span>
        <button type="button" class="mri-stat-chip mri-stat-btn" @click="listOpen = !listOpen">
          {{ listOpen ? '隐藏节点索引' : '节点索引' }}
        </button>
      </div>

      <!-- Bottom-right Zoom Dock -->
      <div class="mri-zoom-dock" role="group" aria-label="画布缩放控制">
        <button type="button" title="放大" @click="zoomBy(1.22)"><Plus :size="14" /></button>
        <button type="button" title="缩小" @click="zoomBy(0.82)"><Minus :size="14" /></button>
        <button type="button" title="居中" @click="resetView"><Crosshair :size="14" /></button>
        <button type="button" :title="isFullscreen ? '退出展开' : (documentCanFullscreen ? '全屏' : '窗口内展开')" @click="toggleFullscreen">
          <Minimize2 v-if="isFullscreen" :size="14" />
          <Maximize2 v-else :size="14" />
        </button>
      </div>

      </div>
      <!-- Collapsible Keyboard-Friendly Node Index Overlay -->
      <div v-if="listOpen" class="mri-index-sheet">
        <div class="mri-index-grid">
          <button
            v-for="node in visibleNodes"
            :key="node.id"
            type="button"
            class="mri-index-item"
            :class="{ 'is-selected': node.id === selectedId }"
            @click="focusNodeOnCanvas(node.id, false)"
          >
            <span class="mri-dot" :style="{ background: nodeColor(node) }" />
            <span class="truncate">{{ node.label }}</span>
          </button>
        </div>
      </div>
      </div>
    </div>

    <!-- Right Collapsible Semantics & Telemetry Drawer -->
    <aside v-if="drawerOpen" class="mri-drawer" aria-label="星点语义与遥测检视">
      <!-- 2-Tab Pill Switcher -->
      <nav
        class="mri-drawer-tabs"
        role="tablist"
        aria-label="检视栏视图"
        @keydown="onDrawerTabKeydown"
      >
        <span
          class="mri-tab-thumb"
          :class="{ 'is-second': drawerTab === 'telemetry' }"
          aria-hidden="true"
        />
        <button
          id="mri-tab-semantics"
          type="button"
          role="tab"
          class="mri-tab-btn"
          :class="{ 'is-active': drawerTab === 'semantics' }"
          :aria-selected="drawerTab === 'semantics'"
          aria-controls="mri-panel-semantics"
          :tabindex="drawerTab === 'semantics' ? 0 : -1"
          @click="drawerTab = 'semantics'"
        >
          <Sparkles :size="12" />
          <span>星点语义</span>
          <i
            v-if="selectedNode"
            class="mri-tab-dot"
            :style="{ background: nodeColor(selectedNode) }"
            aria-hidden="true"
          />
        </button>
        <button
          id="mri-tab-telemetry"
          type="button"
          role="tab"
          class="mri-tab-btn"
          :class="{ 'is-active': drawerTab === 'telemetry' }"
          :aria-selected="drawerTab === 'telemetry'"
          aria-controls="mri-panel-telemetry"
          :tabindex="drawerTab === 'telemetry' ? 0 : -1"
          @click="drawerTab = 'telemetry'"
        >
          <Activity :size="12" />
          <span>遥测与沙盘</span>
        </button>
      </nav>

      <!-- Tab Panels with smooth cross-fade + vertical glide -->
      <Transition name="mri-tab-swap">
        <!-- Default Tab: Inner Semantics -->
        <div
          v-if="drawerTab === 'semantics'"
          key="semantics"
          id="mri-panel-semantics"
          class="mri-tab-panel mri-tab-semantics"
          role="tabpanel"
          aria-labelledby="mri-tab-semantics"
        >
        <template v-if="selectedNode">
          <!-- Selected Star Memory Card -->
          <section
            class="mri-card mri-star-hero"
            :style="{ '--star-c': nodeColor(selectedNode) }"
          >
            <header class="mri-star-badges">
              <span class="mri-kind-badge">
                <span class="mri-dot" :style="{ background: nodeColor(selectedNode) }" />
                <span>{{ kindLabel(selectedNode.kind) }}</span>
              </span>
              <span v-if="selectedStageLabel" class="mri-meta-chip">{{ selectedStageLabel }}</span>
              <span v-if="selectedNode.hits" class="mri-meta-chip mono">回响 ×{{ selectedNode.hits }}</span>
            </header>

            <h2 class="mri-star-title">{{ selectedNode.label }}</h2>

            <div class="mri-star-meta mono">
              <span
                v-if="selectedSalienceInfo"
                class="mri-meta-item"
                :title="selectedSalienceInfo.tooltip"
              >
                显著 · {{ selectedSalienceInfo.tier }} ({{ selectedSalienceInfo.raw }})
              </span>
              <span v-if="selectedNode.category && selectedNode.category !== selectedNode.kind && kindLabel(selectedNode.category) !== kindLabel(selectedNode.kind)" class="mri-meta-item">
                {{ kindLabel(selectedNode.category) }}
              </span>
              <span v-if="selectedNode.day_key" class="mri-meta-item">{{ selectedNode.day_key }}</span>
              <span v-else-if="snapshotClockLabel" class="mri-meta-item">{{ snapshotClockLabel }}</span>
            </div>

            <div class="mri-memory-body">
              <p v-if="selectedNode.snippet" class="mri-node-snippet">{{ selectedNode.snippet }}</p>
              <p v-else class="mri-muted">这颗星点尚未展开文字摘录，可以沿着下方连线或跳转链接继续追溯。</p>
            </div>
          </section>

          <!-- Emotional Resonance Tone (sensory summary, no RPG bar) -->
          <section
            class="mri-card mri-resonance-card"
            :style="{ '--res-c': resonanceTone.accent }"
          >
            <header class="mri-card-head">
              <span class="mri-halo-dot" aria-hidden="true" />
              <span>情绪共鸣</span>
            </header>
            <p class="mri-resonance-line">{{ resonanceTone.headline }}</p>
            <div v-if="resonanceTone.pills.length" class="mri-tone-pills">
              <span
                v-for="pill in resonanceTone.pills"
                :key="pill.key"
                class="mri-tone-pill"
                :style="{ '--tone-c': pill.color }"
                :title="pill.title"
              >
                <i class="mri-tone-dot" aria-hidden="true" />
                <span>{{ pill.label }}</span>
              </span>
            </div>
          </section>

          <!-- Connected Neighbor Stars -->
          <section class="mri-card mri-neighbors-card">
            <header class="mri-card-head mri-card-head--split">
              <span class="mri-card-head-title">
                <Network :size="13" />
                <span>相连星点</span>
              </span>
              <span class="mri-count-pill mono">{{ selectedNeighbors.length }}</span>
            </header>
            <div v-if="selectedNeighbors.length" class="mri-neighbor-list">
              <button
                v-for="item in selectedNeighbors"
                :key="item.node.id"
                type="button"
                class="mri-neighbor-item"
                :title="`聚焦到：${item.node.label}`"
                @click="focusNodeOnCanvas(item.node.id)"
              >
                <span class="mri-dot" :style="{ background: nodeColor(item.node) }" />
                <span class="mri-neighbor-name truncate">{{ item.node.label }}</span>
                <span class="mri-neighbor-kind">{{ kindLabel(item.node.kind) }}</span>
                <ArrowRight :size="12" class="mri-neighbor-arrow" />
              </button>
            </div>
            <p v-else class="mri-muted">这颗星点此刻安静独处，暂无直接连线。</p>
          </section>

          <!-- Cross-View Thought Thread Deep Links -->
          <section v-if="thoughtThreads.length" class="mri-card mri-threads-card">
            <header class="mri-card-head">
              <Compass :size="13" />
              <span>思绪线索</span>
            </header>
            <div class="mri-thread-list">
              <button
                v-for="thread in thoughtThreads"
                :key="thread.screen"
                type="button"
                class="mri-thread-btn"
                :class="{ 'is-primary': thread.primary }"
                @click="jumpNodeRoute(thread.screen, selectedNode)"
              >
                <span class="mri-thread-icon" aria-hidden="true">
                  <LampDesk v-if="thread.icon === 'desk'" :size="13" />
                  <BookOpen v-else-if="thread.icon === 'diary'" :size="13" />
                  <Sparkles v-else-if="thread.icon === 'life'" :size="13" />
                  <MessageSquareText v-else-if="thread.icon === 'thought'" :size="13" />
                  <Brain v-else-if="thread.icon === 'memory'" :size="13" />
                  <Compass v-else :size="13" />
                </span>
                <span class="mri-thread-copy">
                  <strong>{{ thread.label }} →</strong>
                  <small>{{ thread.hint }}</small>
                </span>
                <ArrowUpRight :size="13" class="mri-thread-ext" />
              </button>
            </div>
          </section>
        </template>

        <section v-else class="mri-card mri-empty-card">
          <header class="mri-card-head">
            <Sparkles :size="13" />
            <span>星点语义</span>
          </header>
          <p class="mri-muted">点击画布中的任意星点，检视记忆原文、情绪共鸣、相连星点与思绪线索。</p>
          <button
            v-if="brightestNode"
            type="button"
            class="od-btn od-btn--sm"
            @click="focusNodeOnCanvas(brightestNode.id)"
          >
            <Sparkles :size="12" />
            <span>聚焦最亮星点</span>
          </button>
        </section>
      </div>

      <!-- Secondary Tab: Telemetry & What-if Sandbox -->
        <div
          v-else
          key="telemetry"
          id="mri-panel-telemetry"
          class="mri-tab-panel mri-tab-telemetry"
          role="tabpanel"
          aria-labelledby="mri-tab-telemetry"
        >
        <!-- KPI Metrics -->
        <section v-if="snapshot" class="mri-kpi-grid">
          <div class="mri-mini-kpi" :title="cacheKpiTooltip">
            <span>{{ tokenCacheStat !== null ? '模型缓存命中率' : '前缀缓存命中率' }}</span>
            <strong class="tabular"><span v-count="Math.round(tokenCacheStat ?? snapshot.stats?.prefix_cache_hit ?? 0)">{{ Math.round(tokenCacheStat ?? snapshot.stats?.prefix_cache_hit ?? 0) }}</span><span>%</span></strong>
          </div>
          <div class="mri-mini-kpi">
            <span>平均组装耗时</span>
            <strong class="tabular"><span v-count="Math.round(snapshot.stats?.avg_assembly_ms || 0)">{{ Math.round(snapshot.stats?.avg_assembly_ms || 0) }}</span><span class="mri-unit">毫秒</span></strong>
          </div>
          <div class="mri-mini-kpi">
            <span>合并节省轮次</span>
            <strong class="tabular"><span v-count="snapshot.stats?.burst_turns_saved || 0">{{ snapshot.stats?.burst_turns_saved || 0 }}</span></strong>
          </div>
          <div class="mri-mini-kpi">
            <span>统计轮次</span>
            <strong class="tabular"><span v-count="snapshot.stats?.total_turns || 0">{{ snapshot.stats?.total_turns || 0 }}</span></strong>
          </div>
        </section>

        <!-- Sparklines -->
        <section v-if="snapshot" class="mri-card mri-spark-card">
          <header class="mri-card-head mri-card-head--split">
            <span>缓存命中与组装趋势</span>
            <span class="mono mri-head-meta">最近 {{ Math.max(activeCacheSeries.length, snapshot.latency?.length || 0) }} 轮</span>
          </header>
          <div v-if="hasTokenCache && snapshot.cache_hit?.length" class="mri-cache-switch" role="tablist" aria-label="缓存口径">
            <span
              class="mri-cache-thumb"
              :class="{ 'is-second': cacheMode === 'prefix' }"
              aria-hidden="true"
            />
            <button type="button" :class="{ 'is-active': cacheMode === 'token' }" @click="cacheMode = 'token'">主模型 Token</button>
            <button type="button" :class="{ 'is-active': cacheMode === 'prefix' }" @click="cacheMode = 'prefix'">前缀匹配</button>
          </div>
          <div class="mri-spark-block">
            <Sparkline
              :values="activeCacheSeries"
              stroke="var(--status-ok)"
              :min="0"
              :max="100"
              :height="54"
              :label="activeCacheLabel"
              unit="%"
              show-meta
            />
            <p v-if="!hasTokenCache" class="mri-cache-hint">当前快照暂未上报主模型 Token 缓存数据，暂显示插件前缀命中率。</p>
          </div>
          <div class="mri-spark-block">
            <Sparkline
              :values="snapshot.latency || []"
              stroke="var(--accent-indigo)"
              :height="54"
              label="组装耗时"
              unit="ms"
              show-meta
            />
          </div>
        </section>

        <!-- Mood Vector -->
        <section v-if="moodEntries.length || warmthHistory.length" class="mri-card mri-mood-card">
          <header class="mri-card-head"><span>情绪向量</span></header>
          <div v-if="moodEntries.length" class="mri-mood-profile">
            <svg v-if="moodEntries.length >= 3" class="mri-radar" viewBox="0 0 100 100" role="img"
              :aria-label="'从顶部顺时针依次为' + moodEntries.map(m => m.label).join('、')">
              <polygon v-for="level in [0.5, 1]" :key="level" fill="none" stroke="var(--border-strong)"
                :points="moodEntries.map((_, i) => radarPoint(i, level)).join(' ')" />
              <polygon :points="moodPolygon" fill="currentColor" fill-opacity=".15" stroke="currentColor" stroke-width="1.5" />
            </svg>
            <div class="mri-vials">
              <MicroVial v-for="m in moodEntries" :key="m.key" :label="m.label" :value="m.value" :tone="m.tone" />
            </div>
          </div>
          <Sparkline v-if="warmthHistory.length > 1" :values="warmthHistory" :min="0" :max="100" :height="48"
            stroke="var(--accent-gold)" label="温暖度变化" unit="%" show-meta />
        </section>

        <!-- What-if Dry Run -->
        <section class="mri-card mri-whatif-card">
          <header class="mri-card-head">
            <FlaskConical :size="13" />
            <span>共鸣沙盘 (只读)</span>
          </header>
          <p class="mri-anchor-hint truncate" :title="selectedNode ? selectedNode.label : '前 6 颗可见星点'">
            推演锚点：{{ selectedNode ? selectedNode.label : '前 6 颗可见星点' }}
          </p>
          <p class="mri-anchor-hint">仅基于当前图谱做启发式只读模拟（默认基线 60%），不代表真实历史召回因果。</p>
          <div class="mri-slider-row">
            <span class="mono">强度</span>
            <input v-model.number="whatifStrength" aria-label="推演强度" type="range" min="0.1" max="1" step="0.05" />
            <span class="mono">{{ Math.round(whatifStrength * 100) }}%</span>
          </div>
          <button type="button" class="od-btn od-btn--sm" :disabled="whatifBusy || !bridgeReady" @click="runWhatif">
            {{ whatifBusy ? '推演中…' : '运行一次干跑推演' }}
          </button>
          <div v-if="whatifResult" class="mri-whatif-out">
            <div class="mri-whatif-summary mono">
              <span>{{ whatifResult.summary }}</span>
              <span v-if="whatifResult.cacheDelta !== null" class="mri-whatif-cache">
                Δ缓存 {{ whatifResult.cacheDelta >= 0 ? '+' : '' }}{{ whatifResult.cacheDelta.toFixed(1) }}%
              </span>
            </div>
            <div v-if="whatifResult.axes.length" class="mri-whatif-axes">
              <div v-for="ax in whatifResult.axes" :key="ax.key" class="mri-whatif-axis">
                <span class="mri-whatif-axis-label">{{ ax.label }}</span>
                <div class="mri-whatif-track" :title="`${Math.round(ax.before * 100)}% → ${Math.round(ax.after * 100)}%`">
                  <i class="mri-whatif-bar-after" :style="{ width: `${Math.round(ax.after * 100)}%` }" />
                  <i class="mri-whatif-bar-before" :style="{ left: `${Math.round(ax.before * 100)}%` }" />
                </div>
                <span class="mri-whatif-delta mono" :class="ax.delta > 0.004 ? 'is-up' : ax.delta < -0.004 ? 'is-down' : ''">
                  {{ Math.round(ax.before * 100) }}→{{ Math.round(ax.after * 100) }}%
                </span>
              </div>
            </div>
            <div v-if="whatifResult.topNodes.length" class="mri-whatif-nodes">
              <button
                v-for="node in whatifResult.topNodes"
                :key="node.id"
                type="button"
                class="mri-whatif-node-chip"
                :title="`聚焦 ${node.label}`"
                @click="focusNodeOnCanvas(node.id)"
              >
                <span class="truncate">{{ node.label }}</span>
                <span v-if="node.resonance > 0" class="mono">{{ Math.round(node.resonance * 100) }}%</span>
              </button>
            </div>
            <div v-if="whatifResult.firewallBlocked || whatifResult.blockedContent.length" class="mri-whatif-firewall mono">
              <span>防火墙拦截{{ whatifResult.blockedContent.length ? ` · ${whatifResult.blockedContent.join(' / ')}` : '' }}</span>
            </div>
            <p v-if="whatifResult.dynamicTail" class="mri-whatif-tail">{{ whatifResult.dynamicTail }}</p>
          </div>
        </section>
        </div>
      </Transition>
    </aside>
  </div>
</template>

<style scoped>
.mri-layout {
  flex: 1;
  min-height: 0;
  height: 100%;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 304px;
  overflow: hidden;
}
.mri-layout.no-drawer {
  grid-template-columns: minmax(0, 1fr);
}
.mri-layout.is-fs {
  position: fixed;
  inset: 0;
  z-index: 300;
  background: var(--bg-canvas);
}

.mri-stage {
  --mri-hud-bg: rgba(12, 16, 26, 0.94);
  --mri-hud-edge: rgba(255, 255, 255, 0.14);
  --mri-hud-ink: #EEF0F5;
  --mri-hud-ink-2: #A4A9B6;
  --mri-hud-surface: #161B2A;
  position: relative;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  contain: strict;
  background: #0B0E17;
  box-shadow: inset -1px 0 0 rgba(255, 255, 255, 0.06), inset 0 1px 0 rgba(255, 255, 255, 0.04);
}
:is([data-theme="light"]) .mri-stage {
  box-shadow:
    inset -12px 0 24px -20px rgba(0, 0, 0, 0.85),
    inset 0 0 0 1px rgba(255, 255, 255, 0.06),
    inset 0 -1px 0 rgba(255, 255, 255, 0.04);
}
.mri-scan {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  pointer-events: none;
  color: var(--mri-hud-ink);
  font-size: 13px;
  letter-spacing: .06em;
}
.mri-scan button { pointer-events: auto; }
.mri-scan i {
  position: relative;
  width: 24px;
  height: 24px;
  border: 1px solid #77d4ec66;
  border-radius: 50%;
  animation: scan-orbit 2.8s linear infinite;
}
.mri-scan i::before {
  content: "";
  position: absolute;
  top: -2px;
  left: 9px;
  width: 5px;
  height: 5px;
  background: #a4e8ff;
  border-radius: 50%;
  box-shadow: 0 0 9px #6bcbff;
}
@keyframes scan-orbit { to { transform: rotate(360deg); } }
.mri-scan-leave-active { transition: opacity 240ms var(--ease-out); }
.mri-scan-leave-to { opacity: 0; }
.mri-canvas {
  display: block;
  width: 100%;
  height: 100%;
  cursor: grab;
  touch-action: none;
}
.mri-canvas:active {
  cursor: grabbing;
}

.mri-hud {
  position: absolute;
  inset: 12px 12px 12px 14px;
  container-type: inline-size;
  display: flex;
  flex-direction: column;
  gap: 6px;
  pointer-events: none;
}
.mri-hud-top {
  flex: none;
  margin-bottom: auto;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  pointer-events: none;
}
.mri-filters,
.mri-hud-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  pointer-events: auto;
}
.mri-pill {
  --pill-c: #8B96FF;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 11px;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.12);
  background: rgba(12, 16, 26, 0.92);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.07), 0 4px 12px -6px rgba(0, 0, 0, 0.55);
  color: #BFC5D4;
  font-size: 11.5px;
  font-weight: 500;
  transition: background-color 180ms ease, border-color 180ms ease, color 180ms ease, box-shadow 200ms ease, transform 140ms ease;
}
.mri-pill:hover {
  background: rgba(24, 29, 44, 0.96);
  border-color: color-mix(in srgb, var(--pill-c) 38%, rgba(255, 255, 255, 0.18));
  color: #EEF1F7;
}
.mri-pill:active {
  transform: scale(0.96);
}
.mri-pill.is-active {
  background: color-mix(in srgb, var(--pill-c) 22%, rgba(12, 16, 26, 0.96));
  border-color: color-mix(in srgb, var(--pill-c) 62%, rgba(255, 255, 255, 0.16));
  color: #F4F6FB;
  font-weight: 600;
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.12),
    0 4px 14px -6px color-mix(in srgb, var(--pill-c) 70%, transparent);
}
.mri-pill .mri-dot {
  background: var(--pill-c);
  transition: transform 180ms ease, box-shadow 180ms ease;
}
.mri-pill.is-active .mri-dot {
  transform: scale(1.12);
  box-shadow: 0 0 8px color-mix(in srgb, var(--pill-c) 82%, transparent);
}
.mri-hud-actions .od-btn {
  background: rgba(12, 16, 26, 0.92);
  border-color: rgba(255, 255, 255, 0.12);
  color: #C7CCD8;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.08), 0 4px 12px -6px rgba(0, 0, 0, 0.55);
}
.mri-hud-actions .od-btn:hover:not(:disabled) {
  background: rgba(26, 32, 48, 0.96);
  border-color: rgba(139, 150, 255, 0.45);
  color: #EEF0F5;
}
.mri-hud-actions .od-btn:disabled {
  background: rgba(12, 16, 26, 0.72);
  border-color: rgba(255, 255, 255, 0.08);
  color: rgba(199, 204, 216, 0.45);
}
.mri-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}
.mri-search {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 9px;
  border-radius: 8px;
  border: 1px solid rgba(255, 255, 255, 0.12);
  background: rgba(12, 16, 26, 0.92);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.07), 0 4px 12px -6px rgba(0, 0, 0, 0.55);
  color: #8A91A2;
  transition: border-color 160ms ease, background-color 160ms ease;
}
.mri-search:focus-within {
  border-color: rgba(139, 150, 255, 0.55);
  background: rgba(18, 22, 34, 0.96);
}
.mri-search input {
  width: 108px;
  border: 0;
  outline: 0;
  background: transparent;
  color: #ECEDF1;
  font-size: 12px;
}

.mri-controls {
  order: 1;
  display: flex;
  flex: none;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.mri-hud-bl { display: contents; }
@container (max-width: 490px) {
  .mri-hud-bl .mono { flex-basis: 100%; justify-content: center; }
}
.mri-controls > .mri-zoom-dock,
.mri-hud-bl > * { pointer-events: auto; }
.mri-hud-bl .mono {
  max-width: 100%;
  height: auto;
  min-height: 27px;
}
.mri-hud-bl .mri-stat-btn {
  flex: none;
}
.mri-controls .mri-stat-chip {
  display: flex;
  align-items: center;
  gap: 6px;
}
.mri-stat-chip {
  display: inline-flex;
  align-items: center;
  height: 27px;
  padding: 0 9px;
  border-radius: 8px;
  border: 1px solid rgba(255, 255, 255, 0.12);
  background: rgba(12, 16, 26, 0.92);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.07), 0 4px 12px -6px rgba(0, 0, 0, 0.55);
  font-size: 11px;
  color: #A3A7B3;
}
.mri-stat-btn:hover {
  color: #ECEDF1;
}

.mri-zoom-dock {
  margin-left: auto;
  flex: none;
  display: inline-flex;
  align-items: center;
  border-radius: 10px;
  border: 1px solid var(--mri-hud-edge);
  background: var(--mri-hud-bg);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.08), 0 4px 12px -6px rgba(0, 0, 0, 0.55);
  overflow: hidden;
}
.mri-zoom-dock button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 28px;
  border: 0;
  border-right: 1px solid rgba(255, 255, 255, 0.08);
  background: transparent;
  color: #A3A7B3;
}
.mri-zoom-dock button:last-child {
  border-right: 0;
}
.mri-zoom-dock button:hover {
  background: rgba(255, 255, 255, 0.08);
  color: #ECEDF1;
}

.mri-index-sheet {
  pointer-events: auto;
  min-height: 0;
  max-height: 180px;
  overflow-y: auto;
  padding: 8px;
  border-radius: var(--radius-md);
  border: 1px solid var(--mri-hud-edge);
  background: var(--mri-hud-bg);
}
.mri-index-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 150px), 1fr));
  gap: 5px;
}
.mri-index-item {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 8px;
  border-radius: 7px;
  border: 1px solid rgba(255, 255, 255, 0.1);
  background: var(--mri-hud-surface);
  font-size: 11.5px;
  color: var(--mri-hud-ink-2);
  text-align: left;
}
.mri-index-item:hover {
  border-color: rgba(255, 255, 255, 0.24);
  color: var(--mri-hud-ink);
}
.mri-index-item.is-selected {
  border-color: #8B96FF;
  color: var(--mri-hud-ink);
}

/* Right Drawer */
.mri-drawer {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px 10px 20px;
  border-left: 1px solid var(--border-strong);
  background: var(--bg-rail);
  overflow-y: auto;
  overflow-x: hidden;
  min-width: 0;
}
:is([data-theme="light"]) .mri-drawer {
  border-left: 1px solid rgba(20, 22, 28, 0.2);
  box-shadow: inset 1px 0 0 rgba(255, 255, 255, 0.72), -10px 0 24px -22px rgba(20, 22, 28, 0.35);
}

.mri-drawer-tabs {
  position: relative;
  isolation: isolate;
  flex: none;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0;
  padding: 3px;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  box-shadow: var(--shadow-well);
}
.mri-tab-thumb {
  position: absolute;
  inset: 3px auto 3px 3px;
  width: calc(50% - 3px);
  border-radius: 7px;
  background: var(--bg-surface);
  box-shadow: var(--shadow-card);
  pointer-events: none;
  z-index: 0;
  transform: translateX(0%);
  transition: transform 200ms cubic-bezier(0.2, 0, 0, 1);
}
.mri-tab-thumb.is-second {
  transform: translateX(100%);
}
.mri-tab-btn {
  position: relative;
  z-index: 1;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  min-width: 0;
  height: 29px;
  padding: 0 8px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  transition: color 150ms ease, transform 140ms var(--spring-snappy);
}
.mri-tab-btn:hover:not(.is-active) {
  color: var(--text-primary);
}
.mri-tab-btn:focus-visible {
  outline: 2px solid var(--border-focus);
  outline-offset: -1px;
}
.mri-tab-btn.is-active {
  background: transparent;
  color: var(--text-primary);
  font-weight: 600;
}
.mri-tab-swap-enter-active {
  transition: opacity 200ms var(--spring-smooth, cubic-bezier(0.16, 1, 0.3, 1)), transform 220ms var(--spring-smooth, cubic-bezier(0.16, 1, 0.3, 1));
}
.mri-tab-swap-leave-active {
  display: none !important;
}
.mri-tab-swap-enter-from {
  opacity: 0;
  transform: translateY(6px);
}
@media (prefers-reduced-motion: reduce) {
  .mri-tab-thumb,
  .mri-cache-thumb {
    transition: none;
  }
  .mri-tab-swap-enter-active,
  .mri-tab-swap-leave-active {
    transition: opacity 0.01ms linear;
  }
  .mri-tab-swap-enter-from,
  .mri-tab-swap-leave-to {
    transform: none;
  }
}
.mri-tab-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex: none;
  box-shadow: 0 0 0 1.5px color-mix(in srgb, var(--bg-surface) 75%, transparent);
}

.mri-tab-panel {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
}

.mri-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 11px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  min-width: 0;
  box-shadow: var(--specular-top);
}
.mri-card-head {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  font-weight: 650;
  color: var(--text-secondary);
}
.mri-card-head--split {
  justify-content: space-between;
  width: 100%;
}
.mri-card-head-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.mri-head-meta {
  font-size: 11px;
  font-weight: 500;
  color: var(--text-muted);
}
.mri-count-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  height: 18px;
  padding: 0 6px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  font-size: 10.5px;
  font-weight: 600;
  color: var(--text-muted);
}

/* Semantics Tab Cards */
.mri-star-hero {
  --star-c: #8B96FF;
  border-color: color-mix(in srgb, var(--star-c) 26%, var(--border-subtle));
  background:
    radial-gradient(240px 140px at 100% 0%, color-mix(in srgb, var(--star-c) 11%, transparent), transparent 72%),
    var(--bg-surface);
  gap: 9px;
}
.mri-star-badges {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
}
.mri-kind-badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 21px;
  padding: 0 8px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--star-c) 38%, transparent);
  background: color-mix(in srgb, var(--star-c) 14%, transparent);
  color: var(--text-primary);
  font-size: 11px;
  font-weight: 600;
}
.mri-meta-chip {
  display: inline-flex;
  align-items: center;
  height: 21px;
  padding: 0 7px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  color: var(--text-secondary);
  font-size: 11px;
}
.mri-star-title {
  margin: 0;
  font-size: 15px;
  font-weight: 650;
  line-height: 1.38;
  color: var(--text-primary);
  word-break: break-word;
}
.mri-star-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  font-size: 11px;
  color: var(--text-muted);
}
.mri-meta-item {
  white-space: nowrap;
}
.mri-memory-body {
  padding-left: 10px;
  border-left: 2px solid color-mix(in srgb, var(--star-c) 58%, transparent);
}
.mri-node-snippet {
  margin: 0;
  font-size: 12.5px;
  color: var(--text-secondary);
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
}

.mri-resonance-card {
  --res-c: #F0BD6E;
}
.mri-halo-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: none;
  background: var(--res-c);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--res-c) 22%, transparent), 0 0 10px color-mix(in srgb, var(--res-c) 60%, transparent);
}
.mri-resonance-line {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.56;
  color: var(--text-primary);
  font-family: var(--font-serif);
}
.mri-tone-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}
.mri-tone-pill {
  --tone-c: #F0BD6E;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 22px;
  padding: 0 8px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--tone-c) 28%, var(--border-subtle));
  background: color-mix(in srgb, var(--tone-c) 10%, var(--bg-elevated));
  color: var(--text-secondary);
  font-size: 11px;
  font-weight: 500;
  cursor: help;
}
.mri-tone-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--tone-c);
  flex: none;
}

.mri-neighbor-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.mri-neighbor-item {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
  min-width: 0;
  padding: 6px 8px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  color: var(--text-primary);
  font-size: 12px;
  text-align: left;
  transition: border-color 150ms var(--ease-out), background-color 150ms var(--ease-out), transform 140ms var(--spring-snappy);
}
.mri-neighbor-item:hover {
  border-color: var(--border-strong);
  background: var(--bg-hover);
}
.mri-neighbor-item:active {
  transform: scale(0.985);
}
.mri-neighbor-name {
  flex: 1;
  min-width: 0;
  font-weight: 500;
}
.mri-neighbor-kind {
  flex: none;
  font-size: 10.5px;
  color: var(--text-muted);
}
.mri-neighbor-arrow {
  flex: none;
  color: var(--text-muted);
  transition: transform 160ms var(--ease-out), color 150ms ease;
}
.mri-neighbor-item:hover .mri-neighbor-arrow {
  color: var(--text-primary);
  transform: translateX(2px);
}

.mri-thread-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.mri-thread-btn {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-width: 0;
  padding: 8px 9px;
  border-radius: 9px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  color: var(--text-primary);
  text-align: left;
  transition: border-color 160ms var(--ease-out), background-color 160ms var(--ease-out), transform 140ms var(--spring-snappy);
}
.mri-thread-btn.is-primary {
  border-color: color-mix(in srgb, var(--accent-indigo) 34%, var(--border-subtle));
  background: color-mix(in srgb, var(--accent-indigo) 8%, var(--bg-elevated));
}
.mri-thread-btn:hover {
  border-color: color-mix(in srgb, var(--accent-indigo) 56%, var(--border-strong));
  background: color-mix(in srgb, var(--accent-indigo) 12%, var(--bg-elevated));
}
.mri-thread-btn:active {
  transform: scale(0.985);
}
.mri-thread-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 7px;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  color: var(--accent-indigo);
  flex: none;
}
.mri-thread-copy {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.mri-thread-copy strong {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
  line-height: 1.3;
}
.mri-thread-copy small {
  font-size: 10.5px;
  color: var(--text-muted);
  line-height: 1.3;
}
.mri-thread-ext {
  flex: none;
  color: var(--text-muted);
}
.mri-empty-card {
  gap: 10px;
}
.mri-anchor-hint {
  margin: 0;
  font-size: 11.5px;
  color: var(--text-muted);
}
.mri-muted {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.5;
}

.mri-kpi-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}
.mri-mini-kpi {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 9px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
}
.mri-mini-kpi > span {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-muted);
}
.mri-mini-kpi strong {
  font-size: 17px;
  font-weight: 700;
  line-height: 1.4;
  color: var(--text-primary);
  white-space: nowrap;
}
.mri-mini-kpi .mri-unit {
  margin-inline-start: .25em;
  font-weight: 500;
  color: var(--text-muted);
}
.mri-spark-block {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.mri-spark-label {
  display: flex;
  justify-content: space-between;
  font-size: 11px;
  color: var(--text-muted);
}
.mri-vials {
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.mri-slider-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  color: var(--text-muted);
}
.mri-slider-row input {
  accent-color: var(--accent-indigo);
  flex: 1;
}
.mri-ambient-row {
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
}
.mri-ambient-label {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  font-weight: 500;
  color: var(--text-primary);
}

.mri-cache-switch {
  position: relative;
  isolation: isolate;
  display: inline-grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  padding: 3px;
  border-radius: 9px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  box-shadow: var(--shadow-well);
  align-self: flex-start;
}
.mri-cache-thumb {
  position: absolute;
  inset: 3px auto 3px 3px;
  width: calc(50% - 3px);
  border-radius: 6px;
  background: var(--bg-surface);
  box-shadow: var(--shadow-card);
  pointer-events: none;
  z-index: 0;
  transform: translateX(0%);
  transition: transform 200ms cubic-bezier(0.2, 0, 0, 1);
}
.mri-cache-thumb.is-second {
  transform: translateX(100%);
}
.mri-cache-switch button {
  position: relative;
  z-index: 1;
  border: 0;
  border-radius: 6px;
  padding: 3px 9px;
  font-size: 11px;
  white-space: nowrap;
  background: transparent;
  color: var(--text-muted);
  transition: color 150ms ease, transform 140ms var(--spring-snappy);
}
.mri-cache-switch button:hover:not(.is-active) {
  color: var(--text-primary);
}
.mri-cache-switch button:active { transform: scale(0.96); }
.mri-cache-switch button.is-active {
  background: transparent;
  color: var(--text-primary);
  font-weight: 600;
}
.mri-cache-hint {
  margin: 4px 0 0;
  font-size: 11px;
  color: var(--text-muted);
  line-height: 1.4;
}
.is-spinning {
  animation: mri-spin 0.8s linear infinite;
}
@keyframes mri-spin {
  to { transform: rotate(360deg); }
}

.mri-hud-actions .od-btn.is-ambient-on {
  border-color: rgba(61, 214, 140, 0.45);
  color: #3DD68C;
}
@media (max-width: 960px) {
  .mri-layout {
    display: flex;
    flex-direction: column;
    overflow-y: auto;
    overflow-x: hidden;
  }
  .mri-stage {
    flex: 0 0 auto;
    height: clamp(360px, 54vh, 540px);
    box-shadow: inset 0 -10px 20px -18px rgba(0, 0, 0, 0.8), inset 0 0 0 1px rgba(255, 255, 255, 0.05);
  }
  .mri-layout.no-drawer .mri-stage,
  .mri-layout.is-fs .mri-stage {
    flex: 1 1 auto;
    height: 100%;
    min-height: 360px;
  }
  .mri-drawer {
    flex: 0 0 auto;
    overflow: visible;
    max-height: none;
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 10px 12px 18px;
    border-left: 0;
    border-top: 1px solid var(--border-strong);
  }
  :is([data-theme="light"]) .mri-drawer {
    border-left: 0;
    border-top: 1px solid rgba(20, 22, 28, 0.2);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.72);
  }
  .mri-drawer-tabs {
    max-width: 340px;
    width: 100%;
  }
  .mri-tab-panel {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    align-items: start;
    gap: 8px;
  }
  .mri-tab-semantics > .mri-star-hero {
    grid-column: 1 / -1;
  }
  .mri-tab-semantics > .mri-resonance-card {
    grid-column: 1 / -1;
  }
  .mri-tab-semantics > .mri-empty-card {
    grid-column: 1 / -1;
  }
  .mri-tab-telemetry > .mri-kpi-grid {
    align-content: stretch;
  }
  .mri-tab-telemetry:has(.mri-mood-card) > .mri-spark-card {
    grid-row: span 2;
  }
  .mri-tab-telemetry > .mri-whatif-card:last-child {
    grid-column: 1 / -1;
  }
  .mri-vials {
    max-height: clamp(148px, 28vh, 260px);
    overflow-y: auto;
    scrollbar-width: thin;
  }
  .mri-vials > * { flex: none; }
}
@media (max-width: 680px) {
  .mri-drawer-tabs {
    max-width: none;
  }
  .mri-tab-panel {
    grid-template-columns: 1fr;
  }
  .mri-tab-telemetry:has(.mri-mood-card) > .mri-spark-card {
    grid-row: auto;
  }
}
.mri-whatif-out {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 6px;
  border-top: 1px dashed var(--border-subtle);
}
.mri-whatif-summary {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 6px;
  font-size: 11px;
  color: var(--text-secondary);
}
.mri-whatif-cache {
  color: var(--accent-cyan);
}
.mri-whatif-axes {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.mri-whatif-axis {
  display: grid;
  grid-template-columns: 42px minmax(0, 1fr) 64px;
  align-items: center;
  gap: 6px;
  font-size: 10.5px;
}
.mri-whatif-axis-label {
  color: var(--text-muted);
}
.mri-whatif-track {
  position: relative;
  height: 5px;
  border-radius: 999px;
  background: rgba(148, 163, 184, 0.18);
  overflow: visible;
}
.mri-whatif-bar-after {
  position: absolute;
  inset: 0 auto 0 0;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--accent-indigo), var(--accent-violet));
}
.mri-whatif-bar-before {
  position: absolute;
  top: -2px;
  width: 2px;
  height: 9px;
  border-radius: 1px;
  background: var(--accent-gold);
  transform: translateX(-1px);
}
.mri-whatif-delta {
  text-align: right;
  font-size: 10px;
  color: var(--text-muted);
  white-space: nowrap;
}
.mri-whatif-delta.is-up { color: var(--status-ok); }
.mri-whatif-delta.is-down { color: var(--status-err); }
.mri-whatif-nodes {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.mri-whatif-node-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  max-width: 100%;
  padding: 2px 7px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--accent-violet) 38%, transparent);
  background: var(--accent-violet-soft);
  color: var(--text-primary);
  font-size: 10.5px;
  cursor: pointer;
}
.mri-whatif-firewall {
  font-size: 10.5px;
  color: var(--status-warn);
}
.mri-whatif-tail {
  margin: 0;
  font-size: 11px;
  line-height: 1.45;
  color: var(--text-muted);
}
.mri-origin {
  display: flex; align-items: center; gap: 8px; max-width: 100%; overflow-x: auto;
  font-size: 12px; pointer-events: auto; color: var(--mri-hud-ink);
  background: var(--mri-hud-bg); padding: 4px 8px; border-radius: 12px;
}
.mri-origin > * { flex: none; white-space: nowrap; }
.mri-origin { order: 3; }
.mri-mood-profile { display: flex; gap: 10px; align-items: center; }
.mri-radar { flex: 0 0 27%; width: 27%; color: var(--accent-indigo); }
.mri-mood-profile .mri-vials { flex: 1; min-width: 0; }
@media (max-width: 540px) {
  .mri-filters, .mri-hud-actions { flex: 1 0 100%; min-width: 0; flex-wrap: nowrap; gap: 4px; }
  .mri-filters { justify-content: space-between; }
  .mri-pill { flex: 1; justify-content: center; gap: 3px; padding-inline: 2px; }
  .mri-search { flex: 1; min-width: 32px; }
  .mri-search input { min-width: 0; width: 100%; }
  .mri-hud-actions .od-btn { flex: none; padding-inline: 7px; }
  .mri-stage:has(.mri-origin) { min-height: 455px; }
}
</style>
