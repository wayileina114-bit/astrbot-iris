<script setup lang="ts">
import { useDelayedLoading, useReceipt } from '../../../../dashboard/src/utils/livingMotion';
import { Check as ReceiptCheck } from '@lucide/vue';
import { nextTick, computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  Activity,
  BellOff,
  Clock,
  Compass,
  MapPin,
  Orbit,
  Plus,
  RefreshCw,
  Sparkles,
  Trash2,
  X,
  Zap,
} from '@lucide/vue';
import { formatRelativeTime, type PluginBridge } from '@shared/bridge';
import type { DeskState, LifeEntry, LifeOverview, LifePage, ObsessionArc, ReadingOrigin } from '@shared/types';
import PanelCard from '@shared/components/PanelCard.vue';
import SquircleIcon from '@shared/components/SquircleIcon.vue';
import StatusLed from '@shared/components/StatusLed.vue';
import MicroVial from '@shared/components/MicroVial.vue';
import EmptyState from '@shared/components/EmptyState.vue';
import OdSelect from '@shared/components/OdSelect.vue';
import LifeAstrolabe from './LifeAstrolabe.vue';

const props = defineProps<{
  bridge: PluginBridge | null;
  bridgeReady: boolean;
  refreshNonce: number;
  focusEntry?: string;
  initialPage?: LifePage;
  theme?: 'dark' | 'light';
  desk?: DeskState | null;
}>();

const requestedEntry = ref<HTMLElement>();
let didReveal = false;
function entryDay(value?: number | string) {
  if (!value) return '';
  if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}/.test(value)) return value.slice(0, 10);
  const time = Number(value);
  const day = new Date(time < 1e12 ? time * 1000 : time);
  return Number.isFinite(day.valueOf()) ? day.toLocaleDateString('sv-SE') : '';
}
const isLight = ref(props.theme ? props.theme === 'light' : document.documentElement.dataset.theme === 'light');
let themeObserver: MutationObserver | undefined;
watch(() => props.theme, (val) => {
  if (val) isLight.value = val === 'light';
});

const emit = defineEmits<{
  explore: [origin: ReadingOrigin];
  toast: [tone: 'ok' | 'warn' | 'err', text: string];
}>();

const overview = ref<LifeOverview | null>(null);
const obsessions = ref<ObsessionArc[]>([]);
const loading = ref(false);
const hasLoaded = ref(false);
const loadError = ref(false);
const showTimelineProgress = useDelayedLoading(
  () => (loading.value || (!hasLoaded.value && props.bridgeReady)) && !loadError.value && !overview.value?.entries?.length,
);
const refreshed = useReceipt();
const waking = ref(false);
const armedClearShares = ref(false);
const newInterest = ref('');
const dayFilter = ref(props.initialPage?.day || '');
const kindFilter = ref(props.initialPage?.kind || '');
// Keep only the query that fetched each entry. Returning always checks the current scope.
const sourcePages = new Map<string, LifePage>();
function exploreEntry(entry: LifeEntry) {
  const id = entry.entry_id || entry.id;
  if (!id) return;
  emit('explore', {
    tab: 'life', id, day: entryDay(entry.occurred_at),
    title: entry.title || entry.activity || '', lifePage: sourcePages.get(id),
  });
}
const nextCursor = ref('');
const pageSize = 20;
const legacyLimit = ref(0);

const KIND_LABELS: Record<string, string> = {
  live_activity: '日常',
  daily_moment: '日常',
  explore_web: '上网探索',
  explore_pixiv: '逛 Pixiv',
  create_art: '绘画',
  draft_qzone: '空间草稿',
  publish_qzone: 'QQ 空间',
  journal: '随笔',
  proactive_reachout: '主动搭话',
  rest: '小憩',
};

const KIND_DISPLAY_LABELS: Record<string, string> = {
  ...KIND_LABELS,
  thought: '念头',
  observation: '观察',
  craft: '手作',
  dream: '梦境',
  reflection: '反思',
  mood: '心情',
  note: '随笔',
  music: '听歌',
  reading: '阅读',
  chat: '闲聊',
  memory: '记忆',
  photo: '拍照',
  artwork: '画作',
  spark: '灵光',
  hobby: '兴趣',
  wander: '闲逛',
  study: '学习',
  play: '玩耍',
  snack: '小点心',
  drink: '饮品',
  activity: '日常',
  milestone: '里程碑',
  event: '事件',
  auto: '自动',
  paused: '已暂停',
};

const STAGE_LABELS: Record<string, string> = {
  discovery: '初次关注',
  tinkering: '继续尝试',
  struggle: '遇到困难',
  breakthrough: '有了突破',
  showcase: '作品展示',
  completed: '已完成',
  abandoned: '已放下',
  deepening: '持续深入',
  crystallized: '沉淀形成',
  active: '持续关注',
  resting: '暂歇',
  fermenting: '酝酿中',
  spark: '萌芽灵光',
  sprout: '刚冒头',
  simmering: '慢慢酝酿',
  growing: '生长中',
  blooming: '绽放中',
  dormant: '休眠中',
  paused: '已暂停',
  archived: '已归档',
  fading: '渐淡',
  quiet: '沉淀中',
};

function formatEnumLabel(dict: Record<string, string>, raw: string | null | undefined, fallback = ''): string {
  const key = String(raw ?? '').trim();
  if (!key) return fallback;
  const lower = key.toLowerCase();
  const norm = lower.replace(/[\s-]+/g, '_');
  return dict[key] ?? dict[lower] ?? dict[norm] ?? fallback ?? key;
}

const OUTCOME_LABELS: Record<string, string> = {
  acted: '已执行',
  spoke: '已主动搭话',
  dispatched: '已安排唤醒',
  stay_silent: '保持安静',
  skipped: '本轮跳过',
  quiet: '免打扰静默',
  quiet_hours: '免打扰静默',
  daily_cap: '已达今日上限',
  global_cooldown: '全局冷却中',
  target_cooldown: '目标冷却中',
  target_unavailable: '会话暂不可用',
  wake_unavailable: '唤醒暂不可用',
  idle: '继续观察',
  idle_rest: '安静小憩',
  rest: '小憩',
  think: '自主思考',
  observe: '安静观察',
  nap: '打了个盹',
  read: '静心阅读',
  write: '随手记录',
  sleep: '栖息中',
  wake: '刚醒来',
  no_action: '未触发动作',
  deferred: '本轮暂缓',
  active_chat_deferred: '对话中暂缓',
  private_plan_deferred: '计划中暂缓',
  waiting: '等待调度',
  error: '上次异常',
  rate_limited: '频率受限',
  disabled: '未启用',
};

const quietHours = computed(() =>
  Boolean(overview.value?.quiet_hours_active || overview.value?.schedule?.quiet_hours_active),
);

function localDateKey(d = new Date()): string {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function formatDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return '';
  if (seconds < 60) return `${Math.round(seconds)} 秒`;
  const mins = Math.round(seconds / 60);
  if (mins < 60) return `${mins} 分钟`;
  const hrs = Math.floor(mins / 60);
  const rem = mins % 60;
  return rem ? `${hrs} 小时 ${rem} 分钟` : `${hrs} 小时`;
}

function formatStamp(raw: number | string | null | undefined): string {
  const d = parseEntryDate(raw);
  if (!d) return '';
  const sameDay = localDateKey(d) === localDateKey(new Date());
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  if (sameDay) return `${hh}:${mm}`;
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${hh}:${mm}`;
}

const clock = ref(Date.now());
let clockTimer: number | undefined;
function syncClock() {
  window.clearInterval(clockTimer);
  if (document.hidden) return;
  clock.value = Date.now();
  clockTimer = window.setInterval(() => { clock.value = Date.now(); }, 15_000);
}
const nextThinkText = computed(() => {
  const sch = overview.value?.schedule;
  if (!sch) return '状态待确认';
  if (sch.enabled === false) return '自主唤醒已关闭';
  const due = sch.next_think_at ?? sch.next_wake_at;
  const formatted = formatStamp(due);
  if (!formatted) return '待安排';
  const sec = Number(due);
  if (Number.isFinite(sec) && sec > 0) {
    const diffSec = Math.round((sec < 1e12 ? sec * 1000 : sec - 0) / 1000 - clock.value / 1000);
    if (diffSec > 0 && diffSec < 86400) return `${formatted}（约 ${formatDuration(diffSec)}后）`;
    if (diffSec <= 0 && diffSec > -600) return `${formatted}（即将触发）`;
  }
  return formatted;
});

const dailyRhythmItems = computed<Array<{ label: string; value: string; tone?: string }>>(() => {
  const sch = overview.value?.schedule;
  const st = overview.value?.state;
  const today = localDateKey(new Date(clock.value));
  const items: Array<{ label: string; value: string; tone?: string }> = [];
  if (st?.day === today && Number.isFinite(Number(st.daily_actions_count))) {
    const lim = overview.value?.settings?.life_daily_action_limit;
    items.push({
      label: '行动',
      value: typeof lim === 'number' && lim > 0 ? `${st.daily_actions_count}/${lim}` : `${st.daily_actions_count} 次`,
    });
  }
  if (typeof sch?.daily_count === 'number' && sch.daily_count >= 0) {
    const count = !sch.day || sch.day === today ? sch.daily_count : 0;
    items.push({ label: '搭话', value: `${count} 次` });
  }
  if (typeof sch?.last_outcome === 'string' && sch.last_outcome.trim()) {
    const key = sch.last_outcome.trim();
    const mapped = formatEnumLabel(
      OUTCOME_LABELS,
      key,
      formatEnumLabel(KIND_DISPLAY_LABELS, key, key.replace(/_/g, ' ')),
    );
    items.push({
      label: '上次',
      value: mapped,
      tone: key === 'error' ? 'warn' : key === 'dispatched' || key === 'spoke' || key === 'acted' ? 'ok' : undefined,
    });
  }
  return items;
});

const hasRichProgress = computed(() => {
  const t = timingInfo.value;
  if (!t) return false;
  return Boolean(t.pct !== null || t.completedStep || t.nextIntent || t.uncertain);
});

const timingInfo = computed(() => {
  const t: any = overview.value?.state?.activity_timing;
  if (!t || typeof t !== 'object') return null;
  const elapsed = Number(t.elapsed_seconds);
  const remaining = Number(t.remaining_seconds);
  const uncertain = Boolean(t.last_activity);
  const hasEstimate = !uncertain && Number.isFinite(elapsed) && elapsed >= 0 && Number.isFinite(remaining) && remaining > 0;
  const pct = hasEstimate ? Math.max(2, Math.min(99, Math.round((elapsed / (elapsed + remaining)) * 100))) : null;
  return {
    uncertain,
    elapsed: Number.isFinite(elapsed) && elapsed >= 0 ? formatDuration(elapsed) : '',
    remaining: Number.isFinite(remaining) && remaining > 0 ? formatDuration(remaining) : '',
    pct,
    status: String(t.status || ''),
    completedStep: String(t.completed_step || '').trim(),
    nextIntent: String(t.next_intent || '').trim(),
  };
});

const statusFacts = computed(() => {
  const st = overview.value?.state;
  if (!st) return [];
  const w = st.weather_snapshot || {};
  const weatherText = [w.city, w.summary, w.temperature].filter((v) => v != null && v !== '').join(' · ');
  return [
    st.mood ? { label: '心情', value: String(st.mood) } : null,
    weatherText ? { label: '天气', value: weatherText } : null,
    st.outfit ? { label: '装扮', value: String(st.outfit) } : null,
    st.ongoing_arc ? { label: '主线', value: String(st.ongoing_arc) } : null,
  ].filter(Boolean) as Array<{ label: string; value: string }>;
});

interface InterestChip {
  topic: string;
  why?: string;
  progress?: string;
}

const interests = computed<InterestChip[]>(() => {
  const st = overview.value?.state;
  const active = Array.isArray(st?.active_interests) ? st!.active_interests : [];
  const plain = Array.isArray(st?.interests) ? st!.interests : [];
  const seen = new Set<string>();
  const out: InterestChip[] = [];
  for (const item of [...active, ...plain]) {
    if (typeof item === 'string') {
      const topic = item.trim();
      if (topic && !seen.has(topic)) {
        seen.add(topic);
        out.push({ topic });
      }
    } else if (item && typeof item === 'object') {
      const topic = String(item.topic || '').trim();
      if (topic && !seen.has(topic)) {
        seen.add(topic);
        out.push({
          topic,
          why: item.why ? String(item.why).trim() : '',
          progress: item.progress ? String(item.progress).trim() : '',
        });
      }
    }
  }
  return out;
});

const pendingShares = computed<any[]>(() =>
  Array.isArray(overview.value?.state?.pending_shares) ? overview.value!.state.pending_shares! : [],
);

function clampUnit(v: unknown): number | null {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  if (!Number.isFinite(n)) return null;
  return Math.max(0, Math.min(1, n));
}

const warmthVal = computed(() => clampUnit(props.desk?.mood?.warmth ?? props.desk?.mood?.valence));
const curiosityVal = computed(() => clampUnit(props.desk?.mood?.curiosity));
const energyVal = computed(() => {
  const raw: unknown = overview.value?.state?.energy;
  if (raw === null || raw === undefined || raw === '') return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
});
const astrolabeEnergy = computed(() => {
  // Backend life.state.energy is strictly an integer in [0, 100]; desk.mood is [0, 1].
  if (energyVal.value !== null) {
    return Math.max(0, Math.min(1, energyVal.value / 100));
  }
  return clampUnit(props.desk?.mood?.energy ?? props.desk?.mood?.arousal);
});

const astrolabeNow = computed(() => new Date(clock.value));
const astrolabeClock = computed(() => {
  const d = astrolabeNow.value;
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
});
const circadianPhase = computed(() => {
  const h = astrolabeNow.value.getHours();
  if (h < 5) return '深夜栖息';
  if (h < 8) return '晨光微醒';
  if (h < 12) return '上午漫步';
  if (h < 17) return '午后日暖';
  if (h < 20) return '暮色归巢';
  return '夜灯静读';
});

const roomStops = computed<Array<{ name: string; time: string; current: boolean }>>(() => {
  const list = [...(overview.value?.entries || [])].reverse();
  const stops: Array<{ name: string; time: string; current: boolean }> = [];
  for (const e of list) {
    const loc = String(e.location || '').trim();
    if (!loc) continue;
    if (!stops.length || stops[stops.length - 1].name !== loc) {
      stops.push({ name: loc, time: formatStamp(e.occurred_at), current: false });
    }
  }
  const curLoc = String(overview.value?.state?.location || '').trim();
  if (curLoc && (!stops.length || stops[stops.length - 1].name !== curLoc)) {
    stops.push({ name: curLoc, time: '此刻', current: true });
  } else if (stops.length) {
    stops[stops.length - 1].current = true;
  }
  return stops.slice(-5);
});

function parseEntryDate(raw: number | string | null | undefined): Date | null {
  if (raw == null || raw === '') return null;
  const num = Number(raw);
  const d = Number.isFinite(num) && num > 0
    ? new Date(num < 1e12 ? num * 1000 : num)
    : new Date(String(raw));
  return Number.isNaN(d.getTime()) ? null : d;
}

const rhythmStats = computed(() => {
  const all = overview.value?.entries || [];
  if (!all.length) return null;
  const todayKey = localDateKey(astrolabeNow.value);
  const todayEntries = all.filter((e) => {
    const d = parseEntryDate(e.occurred_at);
    return d ? localDateKey(d) === todayKey : false;
  });
  const isToday = todayEntries.length > 0;
  const scoped = isToday ? todayEntries : all;

  const hourCounts = Array.from({ length: 24 }, () => 0);
  const catMap = new Map<string, { label: string; count: number; tones: Map<string, number> }>();
  let minTs = Infinity;
  let maxTs = -Infinity;
  let minD: Date | null = null;
  let maxD: Date | null = null;

  for (const e of scoped) {
    const d = parseEntryDate(e.occurred_at);
    if (d) {
      hourCounts[d.getHours()] += 1;
      const ms = d.getTime();
      if (ms < minTs) { minTs = ms; minD = d; }
      if (ms > maxTs) { maxTs = ms; maxD = d; }
    }
    const label = formatEnumLabel(KIND_DISPLAY_LABELS, e.kind, '日常');
    const tone = entryTone(e.kind);
    let bucket = catMap.get(label);
    if (!bucket) {
      bucket = { label, count: 0, tones: new Map() };
      catMap.set(label, bucket);
    }
    bucket.count += 1;
    bucket.tones.set(tone, (bucket.tones.get(tone) || 0) + 1);
  }

  const maxCount = Math.max(1, ...hourCounts);
  const currentHour = astrolabeNow.value.getHours();
  const fmtHm = (d: Date) =>
    `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  const span = minD && maxD
    ? (fmtHm(minD) === fmtHm(maxD) ? fmtHm(minD) : `${fmtHm(minD)}–${fmtHm(maxD)}`)
    : '';

  const categories = [...catMap.values()]
    .map((b) => {
      let dominantTone = 'gold';
      let best = -1;
      for (const [t, c] of b.tones) {
        if (c > best) { best = c; dominantTone = t; }
      }
      return { label: b.label, count: b.count, tone: dominantTone };
    })
    .sort((a, b) => b.count - a.count)
    .slice(0, 6);

  const bars = hourCounts.map((count, hour) => ({
    hour,
    label: String(hour).padStart(2, '0'),
    count,
    pct: count > 0 ? Math.max(16, Math.round((count / maxCount) * 100)) : 0,
    isCurrent: isToday && hour === currentHour,
  }));

  return {
    heading: isToday ? '今日节律' : '近期节律',
    total: scoped.length,
    span,
    bars,
    categories,
  };
});

function entryTone(kindRaw: string | null | undefined): string {
  const k = String(kindRaw || '').trim().toLowerCase();
  if (k === 'thought' || k === 'reflection' || k === 'journal' || k === 'note') return 'violet';
  if (k === 'observation' || k === 'reading' || k === 'wander') return 'cyan';
  if (k === 'craft' || k === 'create_art' || k === 'artwork' || k === 'spark') return 'gold';
  if (k === 'rest' || k === 'dream') return 'indigo';
  if (k === 'proactive_reachout' || k === 'publish_qzone' || k === 'draft_qzone') return 'pink';
  if (k.startsWith('explore_')) return 'emerald';
  return 'gold';
}

function entryTimeOfDay(raw: number | string | null | undefined): string {
  const d = raw == null ? null : new Date(typeof raw === 'number' ? (raw < 1e12 ? raw * 1000 : raw) : raw);
  if (!d || !Number.isFinite(d.getTime())) return '';
  const h = d.getHours();
  if (h < 6) return 'tod-night';
  if (h < 11) return 'tod-morning';
  if (h < 17) return 'tod-day';
  if (h < 20) return 'tod-dusk';
  return 'tod-night';
}

let readVersion = 0;
onBeforeUnmount(() => {
  readVersion++;
  window.clearInterval(clockTimer);
  document.removeEventListener('visibilitychange', syncClock);
  themeObserver?.disconnect();
});
async function load(manual = false, more = false) {
  if (more && (loading.value || !nextCursor.value)) return;
  if (!props.bridge || !props.bridgeReady) return;
  const version = ++readVersion;
  if (manual) refreshed.reset();
  loading.value = true;
  loadError.value = false;
  try {
    const legacy = more && legacyLimit.value > 0;
    const initial = !hasLoaded.value && !more && !manual ? props.initialPage : undefined;
    const params: Record<string, any> = {
      limit: legacy ? legacyLimit.value + pageSize : initial?.limit || pageSize,
      paged: '1',
    };
    if (initial?.cursor) params.cursor = initial.cursor;
    if (more && !legacy) params.cursor = nextCursor.value;
    if (/^\d{4}-\d{2}-\d{2}$/.test(dayFilter.value)) params.day = dayFilter.value;
    if (kindFilter.value) params.kind = kindFilter.value;
    const life = await props.bridge.apiGet<LifeOverview>('page/life/overview', params);
    if (version !== readVersion) return;
    if (!life?.state || !Array.isArray(life.entries)) throw new Error('Invalid life response');
    const cursor = (life as LifeOverview & { next_cursor?: string }).next_cursor;
    legacyLimit.value = !Object.hasOwn(life, 'next_cursor') && life.entries.length >= params.limit && params.limit < 100 ? params.limit : 0;
    nextCursor.value = cursor || (legacyLimit.value ? 'legacy' : '');
    if (!more || legacy) sourcePages.clear();
    const page: LifePage = {
      day: dayFilter.value, kind: kindFilter.value, limit: params.limit, cursor: params.cursor,
    };
    for (const entry of life.entries) {
      const id = entry.entry_id || entry.id;
      if (id && !sourcePages.has(id)) sourcePages.set(id, page);
    }
    if (more && !legacy && overview.value) {
      const ids = new Set(overview.value.entries.map(e => e.entry_id || e.id));
      overview.value.entries.push(...life.entries.filter(e => !ids.has(e.entry_id || e.id)));
      return;
    }
    overview.value = life;
    obsessions.value = Array.isArray(life.active_obsessions) ? life.active_obsessions : [];
    if (!didReveal && props.focusEntry) {
      await nextTick();
      if (version !== readVersion) return;
      didReveal = true;
      if (requestedEntry.value) {
        requestedEntry.value.focus({ preventScroll: true });
        requestedEntry.value.scrollIntoView({ block: 'center' });
      } else emit('toast', 'warn', '原页中未找到这段足迹，记录可能已更新');
    }
    if (manual) refreshed.confirm();
  } catch {
    if (version === readVersion) {
      loadError.value = true;
      emit('toast', 'warn', '自主生活状态读取失败');
    }
  } finally {
    if (version === readVersion) {
      loading.value = false;
      hasLoaded.value = true;
    }
  }
}

const woke = useReceipt();
async function wakeNow() {
  if (!props.bridge || waking.value || !overview.value?.schedule?.enabled) return;
  woke.reset();
  waking.value = true;
  try {
    const res = await props.bridge.apiPost<any>('page/life/trigger', {});
    if (res?.state === 'completed') {
      const code = String(res.outcome || '');
      const completed: Record<string, string> = {
        rest: '本轮选择休息', daily_moment: '已更新生活动态', live_activity: '已更新生活状态',
        journal: '已完成随笔活动', stay_silent: '本轮选择保持安静', acted: '本轮已执行',
        spoke: '本轮已主动搭话', dispatched: '已安排唤醒',
      };
      const deferred: Record<string, string> = {
        private_plan_deferred: '私人计划暂缓，本轮稍后再试', deferred: '本轮已暂缓',
        active_chat_deferred: '正在对话，本轮已暂缓', waiting: '等待调度中', error: '本轮执行出错',
      };
      if (Object.hasOwn(completed, code)) {
        woke.confirm();
        emit('toast', 'ok', completed[code]);
      } else {
        const reason = Object.hasOwn(deferred, code) ? deferred[code] :
          Object.hasOwn(OUTCOME_LABELS, code) ? OUTCOME_LABELS[code] : '本轮结果未确认';
        emit('toast', code === 'error' ? 'err' : 'warn', reason);
      }
      await load();
    } else {
      emit('toast', 'warn', '未能触发自主思考');
    }
  } catch {
    emit('toast', 'err', '触发自主思考失败');
  } finally {
    waking.value = false;
  }
}

async function addInterest() {
  const val = newInterest.value.trim();
  if (!val || !props.bridge) return;
  try {
    const res = await props.bridge.apiPost<any>('page/life/interests', { add: val });
    if (res?.state === 'completed' && res.life_state && overview.value) {
      overview.value = { ...overview.value, state: res.life_state };
    }
    if (res?.state !== 'completed') throw new Error('Interest update failed');
    if (newInterest.value.trim() === val) newInterest.value = '';
    emit('toast', 'ok', '已记下新的兴趣线索');
  } catch {
    emit('toast', 'warn', '兴趣更新失败');
  }
}

async function removeInterest(val: string) {
  if (!props.bridge) return;
  try {
    const res = await props.bridge.apiPost<any>('page/life/interests', { remove: val });
    if (res?.state === 'completed' && res.life_state && overview.value) {
      overview.value = { ...overview.value, state: res.life_state };
    }
  } catch {
    emit('toast', 'warn', '移除兴趣失败');
  }
}

async function clearShares() {
  if (!props.bridge) return;
  if (!armedClearShares.value) {
    armedClearShares.value = true;
    emit('toast', 'warn', '再次点击「确认清空」以清空待分享队列');
    return;
  }
  armedClearShares.value = false;
  try {
    const res = await props.bridge.apiPost<any>('page/life/shares', { clear_all: true });
    if (res?.state === 'completed' && res.life_state && overview.value) {
      overview.value = { ...overview.value, state: res.life_state };
    }
    emit('toast', 'ok', '已清空待分享队列');
  } catch {
    emit('toast', 'warn', '清空失败');
  }
}

const pendingSharePreviews = computed(() =>
  pendingShares.value.slice(0, 3).map((item: any) =>
    typeof item === 'string'
      ? item
      : String(item?.title || item?.text || item?.summary || item?.topic || '待分享内容'),
  ),
);

watch([dayFilter, kindFilter], () => { nextCursor.value = ''; if (overview.value) overview.value.entries = []; void load(); });
watch(() => props.refreshNonce, () => { void load(); });
watch(() => props.bridgeReady, (ready) => { if (ready) void load(); });

onMounted(() => {
  syncClock();
  document.addEventListener('visibilitychange', syncClock);
  if (!props.theme && typeof MutationObserver !== 'undefined') {
    themeObserver = new MutationObserver(() => {
      isLight.value = document.documentElement.dataset.theme === 'light';
    });
    themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
  }
  if (props.bridgeReady) void load();
});
</script>

<template>
  <div class="lf-layout" :data-keep-mounted="newInterest ? '' : undefined"
    :class="{ 'has-history': obsessions.length || (!hasLoaded && !loadError) }">
    <!-- Left Summary Column -->
    <div class="lf-side">
      <!-- Consolidated Profile Card -->
      <PanelCard title="猫猫此刻名片" :subtitle="typeof overview?.today_count === 'number' ? `今日 ${overview.today_count} 条足迹` : circadianPhase">
        <template #icon><SquircleIcon tone="emerald" size="xs"><Activity /></SquircleIcon></template>
        <template #actions>
          <span v-if="quietHours" class="lf-quiet-dot" title="免打扰时段，生活更新静默记录" aria-label="免打扰">
            <BellOff :size="12" />
          </span>
          <span v-if="hasLoaded || overview" class="od-pill">
            <StatusLed :state="overview?.schedule?.enabled ? 'live' : 'idle'" :size="6" />
            <span>{{ overview?.schedule?.enabled == null ? '待确认' : overview.schedule.enabled ? '自动中' : '已暂停' }}</span>
          </span>
        </template>

        <div class="lf-now-block">
          <span v-if="loadError" class="lf-stale" role="status">{{ overview ? '未更新，显示上次读取的记录' : '生活状态未同步' }}</span>
          <div class="lf-now-line">
            <span v-if="hasLoaded || overview" class="lf-loc-chip">
              <MapPin :size="12" />
              <span>{{ overview?.state?.location || '书桌畔' }}</span>
            </span>
            <span v-if="timingInfo?.elapsed" class="lf-elapsed-chip mono">
              {{ timingInfo.uncertain ? '已过预计 · ' : '进行 ' }}{{ timingInfo.elapsed }}
            </span>
          </div>
          <strong class="lf-activity">{{ (hasLoaded || overview) ? (overview?.state?.current_activity || overview?.state?.mood || '暂无活动记录') : '\u00A0' }}</strong>

          <div class="lf-meta-strip">
            <div class="lf-meta-line">
              <Clock :size="11" />
              <span class="lf-meta-k">下次思考</span>
              <span class="mono lf-meta-v">{{ nextThinkText }}</span>
            </div>
            <div v-if="statusFacts.length" class="lf-kv-list">
              <div v-for="fact in statusFacts.slice(0, 3)" :key="fact.label" class="lf-kv-row">
                <span class="lf-kv-k">{{ fact.label }}</span>
                <span class="lf-kv-v">{{ fact.value }}</span>
              </div>
            </div>
            <div v-if="dailyRhythmItems.length" class="lf-rhythm-chips">
              <span
                v-for="item in dailyRhythmItems"
                :key="item.label"
                class="lf-rhythm-chip"
                :class="item.tone ? `is-${item.tone}` : ''"
              >
                <span class="lf-rhythm-k">{{ item.label }}</span>
                <span class="lf-rhythm-v mono">{{ item.value }}</span>
              </span>
            </div>
          </div>

          <div v-if="hasRichProgress && timingInfo && (timingInfo.pct !== null || timingInfo.completedStep || timingInfo.nextIntent)" class="lf-progress-hair">
            <div v-if="timingInfo.pct !== null" class="lf-progress-track" role="progressbar" :aria-valuenow="timingInfo.pct" aria-valuemin="0" aria-valuemax="100">
              <i :style="{ width: `${timingInfo.pct}%` }" />
            </div>
            <p v-if="timingInfo.nextIntent" class="lf-progress-note"><b>{{ timingInfo.uncertain ? '打算' : '接着' }}：</b>{{ timingInfo.nextIntent }}</p>
          </div>

          <div class="lf-action-inline" :class="{ 'has-energy': energyVal !== null }">
            <div v-if="energyVal !== null" class="lf-energy-wrap">
              <MicroVial label="精力" :value="energyVal" :max="100" tone="emerald" />
            </div>
            <button
              type="button"
              class="od-btn od-btn--sm od-btn--primary lf-wake-btn"
              :disabled="waking || !overview?.schedule?.enabled"
              :title="waking ? '正在思考中…' : !overview ? '正在读取自主调度状态' : !overview.schedule?.enabled ? '自主唤醒当前未启用，可在机架中枢开启' : '立即触发一次自主思考'"
              @click="wakeNow"
            >
              <ReceiptCheck v-if="!waking && woke.done.value" class="motion-check" :size="13"/><Zap v-else :class="{ 'is-spinning': waking }" :size="13" />
              <span>{{ waking ? '思考中…' : '唤醒思考' }}</span>
            </button>
          </div>
        </div>
      </PanelCard>

      <!-- Room Trajectory x 24h Circadian Arc -->
      <PanelCard class="lf-circadian-card" title="今日动线 × 24h 昼夜弧" :subtitle="`${astrolabeClock} · ${circadianPhase}`">
        <div class="lf-circadian-body">
          <LifeAstrolabe
            embedded
            :now="astrolabeNow"
            :clock="astrolabeClock"
            :light="isLight"
            :entries="overview?.entries || []"
            :warmth="warmthVal"
            :energy="astrolabeEnergy"
            :curiosity="curiosityVal"
            @sync="load()"
          />
          <div class="lf-route-col">
            <ol v-if="roomStops.length" class="lf-route" aria-label="今日空间动线">
              <li v-for="(stop, idx) in roomStops" :key="`${stop.name}-${idx}`" :class="{ 'is-current': stop.current }">
                <span class="lf-route-dot" aria-hidden="true" />
                <span class="lf-route-name">{{ stop.name }}</span>
                <span v-if="stop.time" class="lf-route-time mono">{{ stop.time }}</span>
              </li>
            </ol>
            <p v-else-if="hasLoaded" class="lf-muted">今天还在安静落座中，点击左侧星盘可查看最近足迹。</p>
          </div>
        </div>

        <div v-if="rhythmStats" class="lf-rhythm-footer">
          <div class="lf-rhythm-head">
            <span class="lf-rhythm-title">{{ rhythmStats.heading }}</span>
            <span class="lf-rhythm-span mono">
              <template v-if="rhythmStats.span">{{ rhythmStats.span }} · </template>{{ rhythmStats.total }} 条
            </span>
          </div>
          <div class="lf-density-well" aria-label="24 小时活动密度">
            <div class="lf-density-bars">
              <span
                v-for="bar in rhythmStats.bars"
                :key="bar.hour"
                class="lf-density-slot"
                :class="{ 'is-active': bar.count > 0, 'is-current': bar.isCurrent }"
                :title="`${bar.label}:00 · ${bar.count} 条`"
              >
                <i :style="bar.count > 0 ? { height: `${bar.pct}%` } : undefined" />
              </span>
            </div>
            <div class="lf-density-axis mono" aria-hidden="true">
              <span>00</span>
              <span>06</span>
              <span>12</span>
              <span>18</span>
              <span>24</span>
            </div>
          </div>
          <div v-if="rhythmStats.categories.length" class="lf-cat-pills">
            <span
              v-for="cat in rhythmStats.categories"
              :key="cat.label"
              class="lf-cat-pill"
              :class="`tone-${cat.tone}`"
            >
              <i class="lf-cat-dot" aria-hidden="true" />
              <span>{{ cat.label }}</span>
              <b class="mono">{{ cat.count }}</b>
            </span>
          </div>
        </div>
      </PanelCard>

      <PanelCard class="lf-interests" title="兴趣线索" subtitle="随手夹下的书签">
        <template #icon><SquircleIcon tone="amber" size="xs"><Compass /></SquircleIcon></template>
        <TransitionGroup tag="div" name="lf-tag" class="lf-tags" tabindex="0" aria-label="兴趣线索列表">
          <span v-for="item in interests" :key="item.topic" class="lf-bookmark" :title="[item.why, item.progress].filter(Boolean).join(' · ') || item.topic">
            <span class="lf-bm-body">
              <strong>{{ item.topic }}</strong>
              <span v-if="item.progress" class="lf-tag-prog mono">{{ item.progress }}</span>
            </span>
            <button type="button" class="lf-bm-remove" aria-label="移除兴趣" @click="removeInterest(item.topic)"><X :size="11" /></button>
          </span>
          <span key="empty-interest" v-if="hasLoaded && !interests.length" class="lf-muted">暂无兴趣线索</span>
        </TransitionGroup>
        <form class="lf-add-row" @submit.prevent="addInterest">
          <input v-model="newInterest" class="od-input lf-bm-in" type="text" placeholder="夹入新兴趣线索…" />
          <button type="submit" class="od-btn od-btn--sm od-btn--icon" :disabled="!newInterest.trim()">
            <Plus :size="13" />
          </button>
        </form>
      </PanelCard>

      <PanelCard v-if="obsessions.length" class="lf-history" title="兴趣足迹" :subtitle="`近期关注 · ${obsessions.length} 个主题`">
        <template #icon><SquircleIcon tone="violet" size="xs"><Sparkles /></SquircleIcon></template>
        <ul class="lf-obs-list lf-scroll" tabindex="0" aria-label="兴趣足迹列表">
          <li v-for="arc in obsessions" :key="arc.id || arc.title">
            <div class="lf-obs-head">
              <strong>{{ arc.title || arc.topic || '探索中' }}</strong>
              <span class="od-pill">{{ formatEnumLabel(STAGE_LABELS, arc.stage, '探索') }}</span>
            </div>
            <p v-if="arc.history?.length" class="lf-trace">{{ arc.history[0].progress || arc.title }}</p>
            <template v-else-if="arc.notes?.length && arc.notes.at(-1) !== 'First spark'">
              <details v-if="String(arc.notes.at(-1)).length > 54" class="lf-record lf-note">
                <summary><span class="lf-trace">{{ arc.notes.at(-1) }}</span><span class="lf-toggle"><span>展开全文</span><span>收起</span></span></summary>
              </details>
              <p v-else class="lf-trace">{{ arc.notes.at(-1) }}</p>
            </template>
            <details v-if="arc.history?.length" class="lf-record">
              <summary>查看经历 · {{ arc.history.length }} 条</summary>
              <div v-for="item in arc.history" :key="item.occurred_at" class="lf-trace">
                <time class="mono">{{ item.occurred_at.slice(5,16).replace('T',' ') }}</time>
                <span v-if="item.kind === '共同经历'">共同经历 · </span>{{ item.progress || item.topic }}
              </div>
            </details>
          </li>
        </ul>
      </PanelCard>

      <PanelCard v-if="pendingShares.length" title="待分享队列" :subtitle="`${pendingShares.length} 条未发送`">
        <template #actions>
          <button
            type="button"
            class="od-btn od-btn--sm"
            :class="armedClearShares ? 'od-btn--danger' : 'od-btn--ghost'"
            @click="clearShares"
          >
            <Trash2 :size="12" /><span>{{ armedClearShares ? '确认清空' : '清空' }}</span>
          </button>
        </template>
        <ul v-if="pendingSharePreviews.length" class="lf-obs-list" style="margin-bottom: 6px">
          <li v-for="(txt, idx) in pendingSharePreviews" :key="idx">
            <span class="lf-muted truncate" style="display: block">{{ txt }}</span>
          </li>
        </ul>
        <p class="lf-muted">下次合适时机猫猫会考虑分享。</p>
      </PanelCard>
    </div>

    <!-- Main Timeline -->
    <PanelCard title="生活时间线" subtitle="按时间倒序记录真实活动与念头" class="lf-main">
      <template #actions>
        <input v-model="dayFilter" class="od-input lf-filter-in" type="date" aria-label="按日期筛选" />
        <OdSelect
          v-model="kindFilter"
          class="lf-filter-sel"
          aria-label="按类型筛选"
          :options="[{ label: '全部类型', value: '' }, ...Object.entries(KIND_LABELS).map(([k, label]) => ({ label, value: k }))]"
        />
        <button type="button" class="od-btn od-btn--sm od-btn--icon" aria-label="刷新" @click="load(true)">
          <ReceiptCheck v-if="!loading && refreshed.done.value" class="motion-check motion-ok" :size="13"/><RefreshCw v-else :size="13" :class="{ 'is-spinning': loading }" />
        </button>
      </template>

      <div v-if="showTimelineProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在加载生活时间线" />
      <Transition name="motion-settle">
        <div v-if="(loading || !hasLoaded) && !loadError && !overview?.entries?.length" key="timeline-loading" class="lf-timeline" />
        <TransitionGroup tag="div" name="lf-entry" v-else-if="overview?.entries?.length" key="timeline-list" class="lf-timeline">
          <article
            v-for="(entry, idx) in overview.entries"
            :key="entry.entry_id || entry.id || idx"
            class="lf-entry" tabindex="-1"
            :ref="el => { if (el && focusEntry && (entry.entry_id || entry.id) === focusEntry) requestedEntry = el as HTMLElement }"
            :class="[`tone-${entryTone(entry.kind)}`, entryTimeOfDay(entry.occurred_at), { 'has-thought': Boolean(entry.thought || entry.summary) }]"
          >
            <span class="lf-node" aria-hidden="true" />
            <div class="lf-entry-head">
              <span class="od-pill lf-kind-pill">{{ formatEnumLabel(KIND_DISPLAY_LABELS, entry.kind, '日常') }}</span>
              <span v-if="entry.location" class="lf-entry-loc">
                <MapPin :size="11" />{{ entry.location }}
              </span>
              <span class="mono lf-entry-time">{{ formatRelativeTime(entry.occurred_at) }}</span>
            </div>
            <button v-if="entry.entry_id || entry.id" type="button" class="lf-stars"
              @click="exploreEntry(entry)">
              <Orbit :size="13" /> 去星图
            </button>
            <h3 class="lf-entry-title">{{ entry.title || entry.activity || '日常记录' }}</h3>
            <p v-if="entry.thought || entry.summary" class="lf-entry-body">{{ entry.thought || entry.summary }}</p>
          </article>
          <button key="more-entries" v-if="nextCursor" type="button" class="od-btn lf-more" :disabled="loading" @click="load(false, true)">
            加载更多
          </button>
        </TransitionGroup>
        <EmptyState v-else key="timeline-empty" title="暂无生活记录" description="可以调整筛选条件，或稍后等待自主调度唤醒。" />
      </Transition>
    </PanelCard>
  </div>
</template>

<style scoped>
.lf-layout {
  display: grid;
  grid-template-columns: 310px minmax(0, 1fr);
  gap: 14px;
  max-width: 1440px;
  margin: 0 auto;
  align-items: start;
}
.lf-side {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
@media (min-width: 961px) {
  .lf-side {
    position: sticky;
    top: 0;
    align-self: start;
    max-height: calc(100dvh - 134px);
    overflow-y: auto;
    padding: 0 3px 16px 0;
  }
}
.lf-now-block {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.lf-now-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--text-muted);
}
.lf-loc-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--text-secondary);
}
.lf-elapsed-chip {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--text-muted);
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
}
.lf-activity {
  font-size: 16px;
  font-weight: 650;
  letter-spacing: -0.01em;
  line-height: 1.4;
  color: var(--text-primary);
}
.lf-quiet {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  padding: 5px 9px;
  border-radius: 8px;
  font-size: 11.5px;
  background: var(--accent-amber-soft);
  color: var(--accent-amber);
}
.lf-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 8px;
}
.lf-bookmark {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  padding: 4px 7px 4px 9px;
  border-radius: 3px 8px 8px 3px;
  font-size: 12px;
  line-height: 1.35;
  background: color-mix(in srgb, var(--accent-gold) 7%, var(--bg-elevated));
  border: 1px solid var(--border-subtle);
  border-left: 2.5px solid color-mix(in srgb, var(--accent-gold) 72%, transparent);
  transition: border-color 150ms ease, background-color 150ms ease;
}
.lf-bookmark:hover,
.lf-bookmark:focus-within {
  border-color: color-mix(in srgb, var(--accent-gold) 44%, var(--border-strong));
  border-left-color: var(--accent-gold);
  background: color-mix(in srgb, var(--accent-gold) 12%, var(--bg-elevated));
}
.lf-bm-body {
  display: flex;
  flex-direction: column;
  min-width: 0;
  gap: 1px;
}
.lf-bm-body strong { font-weight: 560; overflow-wrap: anywhere; }
.lf-bm-remove {
  border: 0;
  background: transparent;
  color: var(--text-muted);
  display: inline-flex;
  padding: 2px;
  border-radius: 4px;
  opacity: 0.25;
  transition: opacity 150ms ease, color 150ms ease;
}
.lf-bookmark:hover .lf-bm-remove,
.lf-bookmark:focus-within .lf-bm-remove { opacity: 1; }
.lf-bm-remove:hover { color: var(--accent-rose); }
@media (hover: none) {
  .lf-bm-remove { opacity: 0.72; }
}
.lf-bm-in { height: 29px; font-size: 12px; }
.lf-quiet-dot {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border-radius: 999px;
  background: var(--accent-amber-soft);
  color: var(--accent-amber);
}
.lf-meta-strip {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 7px 9px;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--bg-elevated) 78%, transparent);
}
.lf-meta-line {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  color: var(--text-secondary);
}
.lf-meta-k { color: var(--text-muted); }
.lf-meta-v { margin-left: auto; font-size: 11px; font-weight: 600; color: var(--text-primary); }
.lf-progress-hair { display: flex; flex-direction: column; gap: 4px; }
.lf-action-inline {
  display: flex;
  align-items: center;
  gap: 10px;
  padding-top: 2px;
}
.lf-action-inline.has-energy {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
}
.lf-circadian-card {
  display: flex;
  flex-direction: column;
}
.lf-circadian-card :deep(.od-panel-body) {
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 12px;
}
.lf-circadian-body {
  display: flex;
  align-items: center;
  gap: 12px;
}
.lf-rhythm-footer {
  display: flex;
  flex-direction: column;
  gap: 8px;
  border-top: 1px solid var(--border-subtle);
  padding-top: 10px;
}
.lf-rhythm-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}
.lf-rhythm-title {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.lf-rhythm-span {
  font-size: 10.5px;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.lf-density-well {
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  padding: 6px 8px 4px;
}
.lf-density-bars {
  display: grid;
  grid-template-columns: repeat(24, minmax(0, 1fr));
  align-items: end;
  gap: 2px;
  height: 28px;
}
.lf-density-slot {
  position: relative;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  height: 100%;
  border-radius: 2px;
}
.lf-density-slot > i {
  display: block;
  width: 100%;
  height: 2px;
  border-radius: 2px;
  background: color-mix(in srgb, var(--text-muted) 22%, transparent);
  transition: background-color 150ms ease, height 220ms var(--ease-out);
}
.lf-density-slot.is-active > i {
  background: color-mix(in srgb, var(--accent-indigo) 68%, var(--accent-gold) 32%);
}
.lf-density-slot.is-current > i {
  background: var(--accent-gold);
  box-shadow: 0 0 0 1px color-mix(in srgb, var(--accent-gold) 45%, transparent);
}
.lf-density-slot.is-current::before {
  content: "";
  position: absolute;
  top: -3px;
  left: 50%;
  width: 3px;
  height: 3px;
  border-radius: 50%;
  transform: translateX(-50%);
  background: var(--accent-gold);
}
.lf-density-axis {
  display: flex;
  justify-content: space-between;
  margin-top: 4px;
  font-size: 9.5px;
  line-height: 1;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
  opacity: 0.78;
}
.lf-cat-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}
.lf-cat-pill {
  --cat-c: var(--accent-gold);
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  line-height: 1.45;
  color: var(--text-secondary);
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
}
.lf-cat-pill.tone-violet { --cat-c: var(--accent-violet); }
.lf-cat-pill.tone-cyan { --cat-c: var(--accent-cyan); }
.lf-cat-pill.tone-gold { --cat-c: var(--accent-gold); }
.lf-cat-pill.tone-indigo { --cat-c: var(--accent-indigo); }
.lf-cat-pill.tone-pink { --cat-c: var(--accent-pink); }
.lf-cat-pill.tone-emerald { --cat-c: var(--accent-emerald); }
.lf-cat-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--cat-c);
}
.lf-cat-pill b {
  font-size: 10.5px;
  font-weight: 600;
  color: var(--text-primary);
  font-variant-numeric: tabular-nums;
}
.lf-route-col { flex: 1; min-width: 0; }
.lf-route {
  list-style: none;
  margin: 0;
  padding: 0;
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.lf-route::before {
  content: "";
  position: absolute;
  left: 4px;
  top: 7px;
  bottom: 7px;
  width: 1px;
  background: linear-gradient(180deg, color-mix(in srgb, var(--accent-gold) 22%, transparent), color-mix(in srgb, var(--accent-gold) 68%, transparent));
}
.lf-route li {
  position: relative;
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 11.5px;
  line-height: 1.3;
  color: var(--text-secondary);
}
.lf-route-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  flex-shrink: 0;
  border: 1.5px solid color-mix(in srgb, var(--accent-gold) 62%, transparent);
  background: var(--bg-surface);
  position: relative;
  z-index: 1;
}
.lf-route li.is-current { color: var(--text-primary); font-weight: 600; }
.lf-route li.is-current .lf-route-dot {
  background: var(--accent-gold);
  border-color: var(--accent-gold);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent-gold) 20%, transparent), 0 0 8px color-mix(in srgb, var(--accent-gold) 45%, transparent);
}
.lf-route-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.lf-route-time { margin-left: auto; font-size: 10.5px; color: var(--text-muted); flex-shrink: 0; font-variant-numeric: tabular-nums; }
.lf-add-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 6px;
}
.lf-obs-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.lf-obs-list > li { min-width: 0; }
.lf-obs-head .od-pill { flex-shrink: 0; }
.lf-trace { margin: 4px 0; overflow-wrap: anywhere; font-size: 12px; line-height: 1.6; color: var(--text-secondary); }
.lf-record summary { cursor: pointer; color: var(--accent-violet); font-size: 12px; }
.lf-record time { display: block; color: var(--text-muted); }
.lf-obs-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-bottom: 5px;
  font-size: 12.5px;
}
.lf-filter-in {
  width: 132px;
  height: 28px;
  font-size: 12px;
  padding: 0 8px;
}
.lf-filter-sel {
  width: 106px;
  height: 28px;
  font-size: 12px;
  padding: 0 6px;
}
.lf-timeline {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding-left: 20px;
}
.lf-timeline::before {
  content: "";
  position: absolute;
  left: 6px;
  top: 10px;
  bottom: 14px;
  width: 1px;
  background: linear-gradient(180deg, color-mix(in srgb, var(--accent-gold) 55%, transparent), color-mix(in srgb, var(--accent-violet) 32%, transparent) 55%, transparent);
}
.lf-entry {
  --entry-c: var(--accent-gold);
  position: relative;
  padding: 13px 16px;
  border-radius: 12px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  transition: border-color 160ms var(--ease-out), background-color 160ms var(--ease-out), box-shadow 180ms var(--ease-out);
}
.lf-entry.tone-violet { --entry-c: var(--accent-violet); }
.lf-entry.tone-cyan { --entry-c: var(--accent-cyan); }
.lf-entry.tone-gold { --entry-c: var(--accent-gold); }
.lf-entry.tone-indigo { --entry-c: var(--accent-indigo); }
.lf-entry.tone-pink { --entry-c: var(--accent-pink); }
.lf-entry.tone-emerald { --entry-c: var(--accent-emerald); }
.lf-entry.tod-morning { background-image: linear-gradient(125deg, color-mix(in srgb, var(--accent-amber) 4%, transparent), transparent 48%); }
.lf-entry.tod-dusk { background-image: linear-gradient(125deg, color-mix(in srgb, var(--accent-pink) 4.5%, transparent), transparent 52%); }
.lf-entry.tod-night { background-image: linear-gradient(125deg, color-mix(in srgb, var(--accent-indigo) 4.5%, transparent), transparent 52%); }
.lf-node {
  position: absolute;
  left: -18px;
  top: 19px;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--entry-c);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--entry-c) 18%, var(--bg-surface)), 0 0 9px color-mix(in srgb, var(--entry-c) 45%, transparent);
}
.lf-entry:hover {
  border-color: color-mix(in srgb, var(--entry-c) 34%, var(--border-strong));
  background-color: color-mix(in srgb, var(--bg-elevated) 60%, var(--bg-surface));
  box-shadow: var(--specular-top);
}
.lf-entry.has-thought {
  border-left: 2px solid color-mix(in srgb, var(--entry-c) 56%, transparent);
}
.lf-entry-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.lf-kind-pill {
  color: var(--entry-c);
  border-color: color-mix(in srgb, var(--entry-c) 28%, var(--border-subtle));
  background: color-mix(in srgb, var(--entry-c) 9%, transparent);
}
.lf-entry-loc {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 11.5px;
  color: var(--text-muted);
}
.lf-entry-time {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}
.lf-entry-title {
  margin: 0;
  font-size: 14px;
  font-weight: 620;
  letter-spacing: -0.005em;
  color: var(--text-primary);
}
.lf-entry-body {
  margin: 7px 0 0;
  font-family: var(--font-serif);
  font-size: 13.5px;
  color: var(--text-secondary);
  line-height: 1.78;
  white-space: pre-wrap;
}
.lf-more {
  align-self: center;
}
.lf-muted {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
}
.lf-schedule-box,
.lf-progress-box {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
}
.lf-schedule-row {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-secondary);
}
.lf-schedule-label {
  color: var(--text-muted);
}
.lf-schedule-val {
  margin-left: auto;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.lf-kv-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 5px 0 2px;
  border-top: 1px solid var(--border-subtle);
}
.lf-kv-row {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}
.lf-kv-k {
  width: 28px;
  font-size: 11px;
  font-weight: 500;
  color: var(--text-muted);
  white-space: nowrap;
  flex-shrink: 0;
}
.lf-kv-v {
  flex: 1 1 auto;
  font-size: 11.5px;
  font-weight: 400;
  line-height: 1.5;
  color: var(--text-primary);
  min-width: 0;
  word-break: break-word;
}
.lf-rhythm-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding-top: 4px;
  border-top: 1px solid var(--border-subtle);
}
.lf-rhythm-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
}
.lf-rhythm-k {
  color: var(--text-muted);
  white-space: nowrap;
  flex-shrink: 0;
}
.lf-rhythm-v {
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-primary);
}
.lf-rhythm-chip.is-ok {
  border-color: color-mix(in srgb, var(--accent-emerald) 28%, transparent);
  background: color-mix(in srgb, var(--accent-emerald) 8%, var(--bg-surface));
}
.lf-rhythm-chip.is-ok .lf-rhythm-v { color: var(--accent-emerald); }
.lf-rhythm-chip.is-warn {
  border-color: color-mix(in srgb, var(--accent-amber) 32%, transparent);
  background: color-mix(in srgb, var(--accent-amber) 9%, var(--bg-surface));
}
.lf-rhythm-chip.is-warn .lf-rhythm-v { color: var(--accent-amber); }
.lf-progress-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 4px 8px;
  font-size: 11px;
  color: var(--text-secondary);
}
.lf-progress-track {
  height: 5px;
  border-radius: 999px;
  overflow: hidden;
  background: color-mix(in srgb, var(--accent-indigo) 14%, transparent);
}
.lf-progress-track > i {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--accent-indigo);
}
.lf-progress-note {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--text-secondary);
}
.lf-progress-note b {
  font-weight: 600;
  color: var(--text-primary);
}
.lf-facts {
  display: flex;
  flex-direction: column;
  padding: 2px 11px;
  border-radius: 10px;
  border: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--bg-elevated) 72%, transparent);
}
.lf-fact-row {
  display: grid;
  grid-template-columns: 38px minmax(0, 1fr);
  align-items: baseline;
  gap: 10px;
  padding: 6px 0;
  font-size: 12px;
  line-height: 1.45;
}
.lf-fact-row + .lf-fact-row {
  border-top: 1px solid var(--border-subtle);
}
.lf-fact-k {
  font-size: 11px;
  font-weight: 500;
  color: var(--text-muted);
}
.lf-fact-v {
  color: var(--text-secondary);
  word-break: break-word;
}
.lf-action-row {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding-top: 2px;
}
.lf-energy-wrap {
  min-width: 0;
}
.lf-wake-btn {
  justify-content: center;
  white-space: nowrap;
}
.lf-tag-prog {
  font-size: 11px;
  color: var(--text-muted);
}

.is-spinning { animation: lf-spin 0.8s linear infinite; }
@keyframes lf-spin { to { transform: rotate(360deg); } }

@media (max-width: 960px) {
  .lf-layout { grid-template-columns: 1fr; }
  .lf-action-row.has-energy {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 14px;
  }
  .lf-action-row:not(.has-energy) .lf-wake-btn {
    align-self: flex-start;
  }
  .lf-wake-btn {
    padding-inline: 16px;
  }
}
@media (min-width: 640px) and (max-width: 960px) {
  .lf-side {
    display: grid;
    grid-template-columns: minmax(0, 1.08fr) minmax(0, 0.92fr);
    align-items: stretch;
    gap: 10px;
  }
  .lf-side > :last-child:nth-child(odd) {
    grid-column: 1 / -1;
  }
}
@media (max-width: 560px) {
  .lf-action-row.has-energy {
    display: flex;
    flex-direction: column;
    align-items: stretch;
  }
}

.lf-side > * { flex: none; }
.lf-tags, .lf-scroll {
  overflow-y: auto;
  scrollbar-width: thin;
  scrollbar-color: var(--border-strong) transparent;
  padding: 2px 5px 2px 1px;
  max-height: clamp(190px, 40vh, 380px);
}
.lf-tags { align-content: start; }
.lf-tag { min-width: 0; max-width: 100%; overflow-wrap: anywhere; }
.lf-tag:has(.lf-tag-prog) {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  width: 100%;
  padding: 8px 10px;
  border-radius: 12px;
  line-height: 1.55;
}
.lf-tag-prog { grid-column: 1; }
.lf-tag button { grid-column: 2; grid-row: 1; padding: 4px; }
.lf-scroll > li { overflow-wrap: anywhere; flex: none; }
.lf-scroll > li + li { padding-top: 10px; border-top: 1px solid var(--border-subtle); }
.lf-scroll li:has(.lf-record) > p, .lf-note:not([open]) .lf-trace {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
}
.lf-note summary { list-style: none; }
.lf-note .lf-trace { display: block; }
.lf-note:not([open]) .lf-toggle span:last-child,
.lf-note[open] .lf-toggle span:first-child { display: none; }
.lf-entry, .lf-activity, .lf-obs-head strong { overflow-wrap: anywhere; min-width: 0; }
@media (min-width: 640px) and (max-width: 960px) {
  .lf-side > .lf-interests, .lf-side > .lf-history { align-self: stretch; }
  .lf-circadian-card :deep(.ps-astrolabe.is-embedded) {
    width: 104px;
    height: 104px;
  }
  .lf-tags { max-height: 112px; }
  .has-history .lf-history :deep(.od-panel-body) {
    flex: 1;
    display: flex;
    flex-direction: column;
    min-height: 0;
  }
  .has-history .lf-history .lf-scroll {
    flex: 1;
    min-height: 0;
    max-height: 152px;
  }
}
@media (min-width: 961px) {
  .lf-tags, .lf-scroll { max-height: none; overflow: visible; }
  .lf-side { scrollbar-width: thin; }
}
.lf-entry:focus { outline: 2px solid var(--accent-gold); outline-offset: 2px; }
.lf-stars { float: right; display: inline-flex; gap: 5px; align-items: center; padding: 6px; font-size: 12px; color: var(--accent-indigo); background: none; border: none; cursor: pointer; }
</style>
