<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useDelayedLoading } from '../../../../../dashboard/src/utils/livingMotion';
import {
  Activity,
  ChevronDown,
  Download,
  Eye,
  MessageSquareReply,
  RefreshCw,
  Send,
  Sparkles,
  XCircle,
  RotateCcw,
} from '@lucide/vue';
import { formatRelativeTime, type PluginBridge } from '@shared/bridge';
import PanelCard from '@shared/components/PanelCard.vue';
import SquircleIcon from '@shared/components/SquircleIcon.vue';
import EmptyState from '@shared/components/EmptyState.vue';

const props = defineProps<{ bridge: PluginBridge | null; bridgeReady: boolean; refreshNonce?: number }>();
const emit = defineEmits<{ toast: [tone: 'ok' | 'warn' | 'err', text: string] }>();

type DraftErrorKind = 'none' | 'unauthorized' | 'conflict' | 'timeout' | 'unavailable';
type ReceiptState = 'idle' | 'ok' | 'empty' | 'unreadable';
type ActivityOp = 'publish' | 'comment' | 'reply';

interface OwnerVisibility {
  state: string;
  label: string;
  identity_status?: string;
  more_possible?: boolean;
  reason?: string;
  comment_state?: string;
  like_state?: string;
  counts?: Record<string, number>;
  reasons?: Record<string, number>;
}

interface FunnelData {
  upstream?: Record<string, number>;
  detail?: Record<string, number>;
  candidate?: Record<string, number>;
  decision?: Record<string, number>;
  outbound?: Record<string, Record<string, number>>;
}

interface ReceiptRow {
  source: 'patrol' | 'action_job';
  operation: ActivityOp;
  manual: boolean;
  entry?: string;
  stage?: string;
  reason?: string;
  error_code?: string;
  stop_reason?: string;
  has_samples?: boolean;
  publish_started?: boolean;
  is_draft?: boolean;
  status: string;
  started_at?: number | null;
  finished_at?: number | null;
  confirmed?: number;
  unknown?: number;
  failed?: number;
  not_submitted?: number;
  skipped_unresolved?: number;
  unreadable?: number;
  viewed?: number;
  commented?: number;
  liked?: number;
  replied?: number;
  published?: number;
  unique_posts?: number;
  confirmed_posts?: number;
  confirmed_posts_complete?: boolean;
  metric_version?: number;
  uploaded_count?: number;
  outbound?: Record<string, Record<string, number>>;
  reasons?: Record<string, number>;
  funnel?: FunnelData;
  owner_visibility?: OwnerVisibility;
}

const CATEGORY_META: Array<{ op: ActivityOp; label: string; desc: string; icon: any; tone: string }> = [
  { op: 'publish', label: '发动态', desc: '主动发布与草稿发布', icon: Sparkles, tone: 'amber' },
  { op: 'comment', label: '看好友动态', desc: '巡访动态与互动', icon: Eye, tone: 'cyan' },
  { op: 'reply', label: '回复留言', desc: '自有与相关动态回评', icon: MessageSquareReply, tone: 'indigo' },
];

const STATUS_LABELS: Record<string, { label: string; tone: string }> = {
  confirmed: { label: '已确认', tone: 'ok' },
  no_action: { label: '无新动作', tone: 'idle' },
  partial_read: { label: '局部读取', tone: 'warn' },
  partial_success: { label: '部分确认', tone: 'warn' },
  sticky_unresolved: { label: '旧账未决', tone: 'warn' },
  incomplete: { label: '未完成', tone: 'err' },
  unknown: { label: '待核对', tone: 'warn' },
  failed: { label: '失败', tone: 'err' },
  not_submitted: { label: '未提交', tone: 'idle' },
  cooldown: { label: '冷却中', tone: 'idle' },
  skipped: { label: '本次未发', tone: 'idle' },
  draft_created: { label: '仅生成草稿', tone: 'idle' },
  review_rejected: { label: '审核拒绝', tone: 'warn' },
  review_failed: { label: '审核失败', tone: 'err' },
  auth_changed: { label: '授权已变化', tone: 'warn' },
  uploaded_not_published: { label: '已上传未发', tone: 'warn' },
};

const ENTRY_LABELS: Record<string, string> = {
  draft: '草稿审校',
  life: '自主生活',
  scheduled: '定时任务',
  delayed: '延迟子任务',
  manual: '手动触发',
};

const STAGE_LABELS: Record<string, string> = {
  authorize: '授权',
  cooldown: '冷却',
  context: '生活上下文',
  caption: '文案',
  art_plan: '画稿',
  drawing: '绘图',
  media: '媒体校验',
  self_review: '自审',
  draft: '草稿',
  upload: '上传',
  publish: '发布',
  ledger: '入账',
  derive: '派生',
};

const STOP_REASON_LABELS: Record<string, string> = {
  target_reached: '达到单轮上限',
  window_exhausted: '扫描窗口已完',
  page_step_limit: '达到翻页上限',
  empty_page_limit: '连续空页停止',
  cyclic_cursor: '游标循环停止',
  missing_cursor: '缺少续页游标',
  no_cursor: '无后续页',
  complete: '已无后续页',
  auth_changed: '授权已变化',
  feed_unavailable: '好友流暂不可读',
  unknown: '停止原因未知',
};

const OWNER_STATE_LABELS: Record<string, string> = {
  no_usable_observation: '本轮没有可用观察',
  identity_undetermined: '身份未确定',
  not_seen_in_scanned_range: '已读范围未出现',
  returned_unread_tail: '好友流返回，未走到处理该项',
  returned_detail_unreadable: '已返回，详情不可读',
  blocked_or_unreadable: '不可读或已阻断',
  pre_submit_source_changed: '提交前来源变化',
  not_sent_to_provider: '未送入提供商请求',
  provider_transmission_unknown: '传输结果未知',
  model_skipped: '她选择不参与',
  action_outcome: '已记录外发结果',
  mixed_outcomes: '存在混合结果',
};

const OUTBOUND_CHANNEL_LABELS: Record<string, string> = {
  comment: '评',
  like: '赞',
  reply: '回',
};

const OUTBOUND_STATE_LABELS: Record<string, string> = {
  confirmed: '确认',
  unknown: '待核对',
  not_submitted: '未提交',
  rejected: '拒绝',
  skipped: '跳过',
  failed: '失败',
};

const REASON_LABELS: Record<string, string> = {
  qzone_action_identity_missing: '回执缺少标识',
  qzone_media_invalid: '媒体校验未通过',
  qzone_self_review_rejected: '自审未放行',
  qzone_self_review_failed: '自审技术失败',
  qzone_upload_failed: '上传失败',
  qzone_upload_unknown: '上传结果未知',
  qzone_publish_failed: '发布失败',
  qzone_publish_unknown: '发布结果未知',
  qzone_publish_rejected: '发布被拒',
  qzone_cooldown: '冷却跳过',
  recent_qzone_post_cooldown: '冷却跳过',
  qzone_auth_changed: '授权已变化',
  publication_changed: '授权或发布上下文已变',
  invalid_grounding: '引用资格不符',
  invalid_post_prompt: '生成提示无效',
  life_generation_skipped: '生活文案跳过',
  post_generation_skipped: '文案跳过',
  quiet_day: '今日安静跳过',
  life_text_check_rejected: '生活文本校验未过',
  comment_evidence_changed: '提交前来源变化',
  comment_image_evidence_unavailable: '媒体证据不完整',
  provider_transmission_unknown: '传输结果未知',
  type_error: '类型错误',
  value_error: '参数错误',
  key_error: '字段缺失',
  detail_unavailable: '详情暂不可读',
};

const drafts = ref<any[]>([]);
const reviewScope = ref('');
const edits = ref<Record<string, string>>({});
const busy = ref(false);
const hasLoaded = ref(false);
const reasons = ref<Record<string, string>>({});
const uncertain = ref(new Set<string>());
const errorKind = ref<DraftErrorKind>('none');
const armed = ref<Record<string, string>>({});

const activityOpen = ref(true);
const patrolReceipts = ref<ReceiptRow[]>([]);
const publishReceipts = ref<ReceiptRow[]>([]);
const patrolState = ref<ReceiptState>('idle');
const publishState = ref<ReceiptState>('idle');

let requestSeq = 0;
let scopeEpoch = 0;
const INVALIDATION_EVENTS = ['iris:auth-changed', 'iris:session-reset', 'iris:source-revoked'];

const error = computed(() => errorKind.value !== 'none');
const showProgress = useDelayedLoading(() => !hasLoaded.value && (busy.value || props.bridgeReady) && !error.value && !drafts.value.length);

const draftErrorCopy = computed(() => {
  switch (errorKind.value) {
    case 'unauthorized':
      return '登录状态已失效，请重新登录后再刷新。';
    case 'conflict':
      return '账号或草稿作用域已切换，请刷新重新核对。';
    case 'timeout':
      return '读取超时，结果待核对，请稍后手动刷新。';
    case 'unavailable':
      return '草稿暂未同步，请稍后重试。';
    default:
      return '';
  }
});

const subtitleText = computed(() => {
  if (errorKind.value === 'unauthorized') return '登录已失效';
  if (errorKind.value === 'conflict') return '作用域已变更';
  if (errorKind.value === 'timeout') return '读取超时';
  if (errorKind.value === 'unavailable') return '未同步';
  return `${drafts.value.length} 份草稿`;
});

function nonNegInt(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null;
}

function sanitizeIntMap(raw: unknown): Record<string, number> | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const out: Record<string, number> = {};
  for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
    const n = nonNegInt(v);
    if (/^[a-z0-9_]{1,80}$/.test(k) && n !== null) out[k] = n;
  }
  return Object.keys(out).length ? out : undefined;
}

function sanitizeOutboundMap(raw: unknown): Record<string, Record<string, number>> | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const out: Record<string, Record<string, number>> = {};
  for (const ch of ['comment', 'like', 'reply']) {
    const inner = sanitizeIntMap((raw as Record<string, unknown>)[ch]);
    if (inner) out[ch] = inner;
  }
  return Object.keys(out).length ? out : undefined;
}

function normalizeFunnel(raw: unknown): FunnelData | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const src = raw as Record<string, unknown>;
  const out: FunnelData = {};
  for (const layer of ['upstream', 'detail', 'candidate', 'decision'] as const) {
    const m = sanitizeIntMap(src[layer]);
    if (m) out[layer] = m;
  }
  const ob = sanitizeOutboundMap(src.outbound);
  if (ob) out.outbound = ob;
  return Object.keys(out).length ? out : undefined;
}

function normalizeOwnerVisibility(raw: unknown): OwnerVisibility | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const src = raw as Record<string, unknown>;
  const state = typeof src.state === 'string' ? src.state : '';
  if (!state || !OWNER_STATE_LABELS[state]) return undefined;
  const rawLabel = typeof src.label === 'string' ? src.label.trim() : '';
  // Never render "看过" from an unverified label; fall back to controlled copy.
  const label = rawLabel && rawLabel.length <= 120 && !rawLabel.includes('看过')
    ? rawLabel
    : OWNER_STATE_LABELS[state];
  const out: OwnerVisibility = { state, label };
  if (typeof src.identity_status === 'string' && ['unbound', 'ambiguous', 'resolved'].includes(src.identity_status)) {
    out.identity_status = src.identity_status;
  }
  if (typeof src.more_possible === 'boolean') out.more_possible = src.more_possible;
  if (typeof src.reason === 'string' && /^[a-z0-9_]{1,80}$/.test(src.reason)) out.reason = src.reason;
  if (typeof src.comment_state === 'string') out.comment_state = src.comment_state;
  if (typeof src.like_state === 'string') out.like_state = src.like_state;
  const counts = sanitizeIntMap(src.counts);
  if (counts) out.counts = counts;
  const reasons = sanitizeIntMap(src.reasons);
  if (reasons) out.reasons = reasons;
  return out;
}

function normalizeReceipt(raw: any, source: 'patrol' | 'action_job'): ReceiptRow | null {
  if (!raw || typeof raw !== 'object') return null;
  const op = raw.operation;
  if (op !== 'publish' && op !== 'comment' && op !== 'reply') return null;
  const manual = typeof raw.manual === 'boolean' ? raw.manual : false;
  const status = typeof raw.status === 'string' && raw.status ? raw.status : 'unknown';
  return {
    source,
    operation: op,
    manual,
    entry: typeof raw.entry === 'string' ? raw.entry : undefined,
    stage: typeof raw.stage === 'string' ? raw.stage : undefined,
    reason: typeof raw.reason === 'string' ? raw.reason : undefined,
    error_code: typeof raw.error_code === 'string' ? raw.error_code : undefined,
    stop_reason: typeof raw.stop_reason === 'string' ? raw.stop_reason : undefined,
    has_samples: typeof raw.has_samples === 'boolean' ? raw.has_samples : undefined,
    publish_started: typeof raw.publish_started === 'boolean' ? raw.publish_started : undefined,
    is_draft: typeof raw.is_draft === 'boolean' ? raw.is_draft : undefined,
    status,
    started_at: typeof raw.started_at === 'number' && Number.isFinite(raw.started_at) ? raw.started_at : null,
    finished_at: typeof raw.finished_at === 'number' && Number.isFinite(raw.finished_at) ? raw.finished_at : null,
    confirmed: nonNegInt(raw.confirmed) ?? undefined,
    unknown: nonNegInt(raw.unknown) ?? undefined,
    failed: nonNegInt(raw.failed) ?? undefined,
    not_submitted: nonNegInt(raw.not_submitted) ?? undefined,
    skipped_unresolved: nonNegInt(raw.skipped_unresolved) ?? undefined,
    unreadable: nonNegInt(raw.unreadable) ?? undefined,
    viewed: nonNegInt(raw.viewed) ?? undefined,
    commented: nonNegInt(raw.commented) ?? undefined,
    liked: nonNegInt(raw.liked) ?? undefined,
    replied: nonNegInt(raw.replied) ?? undefined,
    published: nonNegInt(raw.published) ?? undefined,
    unique_posts: nonNegInt(raw.unique_posts) ?? undefined,
    confirmed_posts: nonNegInt(raw.confirmed_posts) ?? undefined,
    confirmed_posts_complete: typeof raw.confirmed_posts_complete === 'boolean' ? raw.confirmed_posts_complete : undefined,
    metric_version: nonNegInt(raw.metric_version) ?? undefined,
    uploaded_count: nonNegInt(raw.uploaded_count) ?? undefined,
    outbound: sanitizeOutboundMap(raw.outbound),
    reasons: sanitizeIntMap(raw.reasons),
    funnel: normalizeFunnel(raw.funnel),
    owner_visibility: normalizeOwnerVisibility(raw.owner_visibility),
  };
}

function clearScopeState(nextError: DraftErrorKind = 'none') {
  scopeEpoch += 1;
  requestSeq += 1;
  drafts.value = [];
  reviewScope.value = '';
  edits.value = {};
  reasons.value = {};
  uncertain.value = new Set<string>();
  armed.value = {};
  patrolReceipts.value = [];
  publishReceipts.value = [];
  patrolState.value = 'idle';
  publishState.value = 'idle';
  errorKind.value = nextError;
  busy.value = false;
}

function classifyError(err: any): DraftErrorKind {
  const status = Number(err?.status);
  if (status === 401) return 'unauthorized';
  if (status === 409) return 'conflict';
  const msg = String(err?.message || '');
  if (status === 408 || status === 504 || /超时|timeout/i.test(msg)) return 'timeout';
  return 'unavailable';
}

function onInvalidation(event: Event) {
  const reason = (event as CustomEvent)?.detail?.reason;
  if (reason === 'bridge_http_401' || reason === 'http_401') {
    clearScopeState('unauthorized');
    return;
  }
  clearScopeState('none');
}

const groupedActivity = computed(() => {
  const merged = new Map<string, ReceiptRow>();
  for (const row of [...patrolReceipts.value, ...publishReceipts.value]) {
    const key = `${row.operation}:${row.manual ? 'manual' : 'auto'}`;
    const prev = merged.get(key);
    if (!prev) {
      merged.set(key, row);
      continue;
    }
    const curFin = row.finished_at ?? row.started_at ?? -1;
    const prevFin = prev.finished_at ?? prev.started_at ?? -1;
    if (curFin > prevFin) {
      merged.set(key, row);
    } else if (curFin === prevFin) {
      const curStart = row.started_at ?? -1;
      const prevStart = prev.started_at ?? -1;
      // Prefer the patrol settlement snapshot over action_job fallback on exact tie
      // so a newer skip/cooldown/failure is never masked by an older job timestamp.
      if (curStart > prevStart || (curStart === prevStart && row.source === 'patrol' && prev.source !== 'patrol')) {
        merged.set(key, row);
      }
    }
  }
  return CATEGORY_META.map((cat) => {
    const rows = [merged.get(`${cat.op}:auto`), merged.get(`${cat.op}:manual`)].filter(
      (r): r is ReceiptRow => Boolean(r),
    );
    const unreadable = cat.op === 'publish'
      ? publishState.value === 'unreadable' && !rows.length
      : patrolState.value === 'unreadable' && !rows.length;
    return { ...cat, rows, unreadable };
  });
});

const activitySummaryBadge = computed(() => {
  if (errorKind.value === 'unauthorized') return { text: '未授权', tone: 'err' };
  if (errorKind.value === 'conflict') return { text: '作用域变化', tone: 'warn' };
  if (errorKind.value === 'timeout') return { text: '超时', tone: 'warn' };
  if (patrolState.value === 'idle' && publishState.value === 'idle') return { text: '未读取', tone: 'idle' };
  const allRows = groupedActivity.value.flatMap((g) => g.rows);
  if (patrolState.value === 'unreadable' || publishState.value === 'unreadable') {
    return { text: allRows.length ? '部分账本不可读' : '账本暂不可读', tone: 'warn' };
  }
  if (!allRows.length) return { text: '暂无记录', tone: 'idle' };
  const hasAttention = allRows.some(
    (r) =>
      (r.unknown ?? 0) > 0 ||
      (r.failed ?? 0) > 0 ||
      (r.skipped_unresolved ?? 0) > 0 ||
      (r.unreadable ?? 0) > 0 ||
      [
        'incomplete',
        'partial_read',
        'partial_success',
        'sticky_unresolved',
        'unknown',
        'failed',
        'review_rejected',
        'review_failed',
        'auth_changed',
        'uploaded_not_published',
      ].includes(r.status),
  );
  return hasAttention
    ? { text: '有待核对项', tone: 'warn' }
    : { text: `${allRows.length} 项最近结果`, tone: 'ok' };
});

function statusMeta(status: string) {
  return STATUS_LABELS[status] ?? { label: '状态不详', tone: 'idle' };
}

function formatReceiptMetrics(row: ReceiptRow): string {
  const actionParts: string[] = [];
  const hasActionDetail =
    row.commented !== undefined ||
    row.liked !== undefined ||
    row.replied !== undefined ||
    row.published !== undefined;

  if (row.viewed !== undefined) actionParts.push(`查看 ${row.viewed}`);
  if ((row.published ?? 0) > 0) actionParts.push(`发布 ${row.published}`);
  if ((row.commented ?? 0) > 0) actionParts.push(`评论 ${row.commented}`);
  if ((row.replied ?? 0) > 0) actionParts.push(`回复 ${row.replied}`);
  if ((row.liked ?? 0) > 0) actionParts.push(`点赞 ${row.liked}`);

  // Legacy records without breakdown dimensions must never be inferred into comment/like counts.
  let mainSummary = actionParts.join('、');
  if (!hasActionDetail && (row.confirmed ?? 0) > 0) {
    mainSummary = `确认 ${row.confirmed} 项操作`;
  }
  // Legacy records without metric_version>=2 or confirmed_posts must not display old unique_posts
  // because older snapshots counted skipped/attempted posts alongside confirmed ones.
  const confirmedPosts = row.confirmed_posts !== undefined
    ? row.confirmed_posts
    : ((row.metric_version ?? 0) >= 2 ? row.unique_posts : undefined);
  if (mainSummary && (confirmedPosts ?? 0) > 0 && ((row.confirmed ?? 0) > 0 || (row.commented ?? 0) > 0 || (row.liked ?? 0) > 0 || (row.replied ?? 0) > 0 || (row.published ?? 0) > 0)) {
    mainSummary += row.confirmed_posts_complete === false
      ? `（至少 ${confirmedPosts} 条原帖）`
      : `（${confirmedPosts} 条原帖）`;
  }

  const parts: string[] = [];
  if (mainSummary) parts.push(mainSummary);
  if (row.status === 'draft_created' || row.is_draft === true) {
    if (!mainSummary) parts.push('仅生成草稿');
  }
  if (row.status === 'uploaded_not_published' || (row.publish_started === false && (row.uploaded_count ?? 0) > 0)) {
    parts.push(`已上传 ${row.uploaded_count ?? 0} 张未发`);
  }
  if ((row.unreadable ?? 0) > 0) parts.push(`不可读 ${row.unreadable} 条`);
  if ((row.skipped_unresolved ?? 0) > 0) parts.push(`旧未决 ${row.skipped_unresolved} 项`);
  if ((row.unknown ?? 0) > 0) parts.push(`待核对 ${row.unknown} 项`);
  if ((row.failed ?? 0) > 0) parts.push(`失败 ${row.failed} 项`);
  if ((row.not_submitted ?? 0) > 0) parts.push(`未提交 ${row.not_submitted} 项`);

  if (!parts.length) {
    parts.push(statusMeta(row.status).label);
  }
  return parts.join(' · ');
}

function formatReceiptMeta(row: ReceiptRow): string {
  const meta: string[] = [];
  if (row.entry && ENTRY_LABELS[row.entry]) meta.push(ENTRY_LABELS[row.entry]);
  if (row.stage && STAGE_LABELS[row.stage]) meta.push(`阶段：${STAGE_LABELS[row.stage]}`);
  if (row.stop_reason) {
    const stopLabel = STOP_REASON_LABELS[row.stop_reason];
    if (stopLabel) meta.push(`停止：${stopLabel}`);
  }
  const code = row.reason || row.error_code;
  if (code && REASON_LABELS[code]) meta.push(REASON_LABELS[code]);
  return meta.join(' · ');
}

function formatFunnelLayers(funnel?: FunnelData): Array<{ key: string; label: string; text: string }> {
  if (!funnel) return [];
  const layers: Array<{ key: string; label: string; text: string }> = [];

  if (funnel.upstream) {
    const u = funnel.upstream;
    const p: string[] = [];
    if (u.pages !== undefined) p.push(`${u.pages} 页`);
    if (u.raw_count !== undefined) p.push(`原始 ${u.raw_count}`);
    if (u.available_count !== undefined) p.push(`可用 ${u.available_count}`);
    if ((u.unknown_author_count ?? 0) > 0) p.push(`未知作者 ${u.unknown_author_count}`);
    if (p.length) layers.push({ key: 'upstream', label: '上游', text: p.join(' / ') });
  }
  if (funnel.detail) {
    const d = funnel.detail;
    const p: string[] = [];
    if (d.selected !== undefined) p.push(`选中 ${d.selected}`);
    if ((d.detail_unavailable ?? 0) > 0) p.push(`不可读 ${d.detail_unavailable}`);
    if ((d.business_rejected ?? 0) > 0) p.push(`拒读 ${d.business_rejected}`);
    if ((d.permission_denied ?? 0) > 0) p.push(`权限拒 ${d.permission_denied}`);
    if ((d.empty_detail ?? 0) > 0) p.push(`空详情 ${d.empty_detail}`);
    if ((d.auth_failed ?? 0) > 0) p.push(`鉴权失败 ${d.auth_failed}`);
    if (p.length) layers.push({ key: 'detail', label: '详情', text: p.join(' / ') });
  }
  if (funnel.candidate) {
    const c = funnel.candidate;
    const p: string[] = [];
    if (c.selected_for_decision !== undefined) p.push(`入决策 ${c.selected_for_decision}`);
    if (c.unique_posts !== undefined) p.push(`原帖 ${c.unique_posts}`);
    if ((c.tail_unprocessed ?? 0) > 0) p.push(`未处理尾部 ${c.tail_unprocessed}`);
    if ((c.already_commented ?? 0) > 0) p.push(`已评 ${c.already_commented}`);
    const blocked = (c.blocked_unresolved_comment ?? 0) + (c.blocked_unresolved_generation ?? 0);
    if (blocked > 0) p.push(`旧未决 ${blocked}`);
    if (p.length) layers.push({ key: 'candidate', label: '候选', text: p.join(' / ') });
  }
  if (funnel.decision) {
    const dec = funnel.decision;
    const p: string[] = [];
    if (dec.provider_attempts !== undefined) p.push(`尝试 ${dec.provider_attempts}`);
    if (dec.transmitted !== undefined) p.push(`送达 ${dec.transmitted}`);
    if (dec.skipped !== undefined) p.push(`跳过 ${dec.skipped}`);
    if (dec.commented !== undefined) p.push(`已评 ${dec.commented}`);
    if ((dec.pre_submit_source_changed ?? 0) > 0) p.push(`提交前变化 ${dec.pre_submit_source_changed}`);
    if ((dec.unknown_transmission ?? 0) > 0) p.push(`传输未知 ${dec.unknown_transmission}`);
    if (p.length) layers.push({ key: 'decision', label: '决策', text: p.join(' / ') });
  }
  if (funnel.outbound) {
    const p: string[] = [];
    for (const ch of ['comment', 'like', 'reply']) {
      const bucket = funnel.outbound[ch];
      if (!bucket) continue;
      const inner: string[] = [];
      for (const st of ['confirmed', 'unknown', 'not_submitted', 'rejected', 'skipped', 'failed']) {
        if ((bucket[st] ?? 0) > 0) inner.push(`${OUTBOUND_STATE_LABELS[st]}${bucket[st]}`);
      }
      if (inner.length) p.push(`${OUTBOUND_CHANNEL_LABELS[ch]} ${inner.join('/')}`);
    }
    if (p.length) layers.push({ key: 'outbound', label: '外发', text: p.join(' · ') });
  }
  return layers;
}

function ownerTone(owner: OwnerVisibility): string {
  if (owner.state === 'action_outcome') return 'ok';
  if (
    owner.state === 'mixed_outcomes'
    || owner.state === 'returned_detail_unreadable'
    || owner.state === 'pre_submit_source_changed'
    || owner.state === 'provider_transmission_unknown'
    || owner.state === 'blocked_or_unreadable'
    || owner.state === 'returned_unread_tail'
  ) {
    return 'warn';
  }
  return 'idle';
}

function formatOwnerText(owner: OwnerVisibility): string {
  let text = owner.label;
  if (owner.state === 'not_seen_in_scanned_range' && owner.more_possible === true) {
    text += '（可能仍有后续页）';
  }
  if (owner.reason && REASON_LABELS[owner.reason] && !text.includes(REASON_LABELS[owner.reason])) {
    text += ` · ${REASON_LABELS[owner.reason]}`;
  }
  return text;
}

function formatExactTime(ts: number | null | undefined): string {
  if (typeof ts !== 'number' || !Number.isFinite(ts) || ts <= 0) return '';
  const d = new Date(ts < 1e12 ? ts * 1000 : ts);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
}

async function load() {
  if (!props.bridge || !props.bridgeReady) return;
  const seq = ++requestSeq;
  const epoch = scopeEpoch;
  busy.value = true;
  armed.value = {};
  try {
    const res = await props.bridge.apiGet<any>('page/qzone/drafts');
    if (seq !== requestSeq || epoch !== scopeEpoch) return;
    if (res?.state === 'unauthenticated') {
      clearScopeState('unauthorized');
      emit('toast', 'warn', '登录状态已失效');
      return;
    }
    if (res?.state === 'account_changed') {
      clearScopeState('conflict');
      emit('toast', 'warn', '账号作用域已变化，请重新核对');
      return;
    }
    if (res?.state === 'available' && Array.isArray(res.drafts)) {
      if (typeof res.review_scope !== 'string' || !res.review_scope) {
        const err = new Error('Missing review scope');
        (err as any).status = 409;
        throw err;
      }
      const previous = new Map(drafts.value.map((d) => [d.draft_id, d]));
      if (reviewScope.value !== res.review_scope) {
        previous.clear();
        drafts.value = [];
        edits.value = {};
        uncertain.value = new Set<string>();
        reasons.value = {};
        patrolReceipts.value = [];
        publishReceipts.value = [];
        patrolState.value = 'idle';
        publishState.value = 'idle';
      }
      errorKind.value = 'none';
      reviewScope.value = res.review_scope;
      drafts.value = res.drafts;
      const next: Record<string, string> = {};
      for (const d of res.drafts) {
        const old = previous.get(d.draft_id);
        const same = old && old.revision === d.revision && old.state === d.state;
        if (!same) delete reasons.value[d.draft_id];
        next[d.draft_id] = (same ? edits.value[d.draft_id] : undefined) ?? String(d.content || d.text || '');
      }
      edits.value = next;

      // Consume real receipts independently so unreadable ledgers never lock drafts.
      if (res.patrol_receipts === null) {
        patrolReceipts.value = [];
        patrolState.value = 'unreadable';
      } else if (Array.isArray(res.patrol_receipts)) {
        const parsed = res.patrol_receipts
          .map((item: any) => normalizeReceipt(item, 'patrol'))
          .filter((x: ReceiptRow | null): x is ReceiptRow => Boolean(x));
        patrolReceipts.value = parsed;
        patrolState.value = parsed.length ? 'ok' : 'empty';
      } else {
        patrolReceipts.value = [];
        patrolState.value = 'empty';
      }

      if (res.publish_receipts === null) {
        publishReceipts.value = [];
        publishState.value = 'unreadable';
      } else if (Array.isArray(res.publish_receipts)) {
        const parsed = res.publish_receipts
          .map((item: any) => normalizeReceipt(item, 'action_job'))
          .filter((x: ReceiptRow | null): x is ReceiptRow => Boolean(x));
        publishReceipts.value = parsed;
        publishState.value = parsed.length ? 'ok' : 'empty';
      } else {
        publishReceipts.value = [];
        publishState.value = 'empty';
      }
    } else {
      throw new Error('Drafts unavailable');
    }
  } catch (err: any) {
    if (seq !== requestSeq || epoch !== scopeEpoch) return;
    const kind = classifyError(err);
    if (kind === 'unauthorized' || kind === 'conflict') {
      clearScopeState(kind);
    } else {
      errorKind.value = kind;
    }
    emit('toast', 'warn', kind === 'timeout' ? '读取草稿超时' : kind === 'unauthorized' ? '登录状态已失效' : kind === 'conflict' ? '作用域已变化，请刷新核对' : '无法读取空间草稿');
  } finally {
    if (seq === requestSeq && epoch === scopeEpoch) {
      busy.value = false;
      hasLoaded.value = true;
    }
  }
}

async function mutate(draft: any, op: 'edit' | 'publish' | 'reject' | 'recall') {
  if (!props.bridge || busy.value) return;
  if (draft.state !== 'pending' || !reviewScope.value) return;
  if (op === 'publish' && (edits.value[draft.draft_id] !== draft.content || uncertain.value.has(draft.draft_id))) {
    emit('toast', 'warn', '请先保存修改并核对发布状态');
    return;
  }
  if (op !== 'edit' && armed.value[draft.draft_id] !== op) {
    armed.value = { [draft.draft_id]: op };
    emit('toast', 'warn', `再次点击确认执行「${op}」`);
    return;
  }
  armed.value = { ...armed.value, [draft.draft_id]: '' };
  const epoch = scopeEpoch;
  busy.value = true;
  try {
    const body: Record<string, any> = {
      operation: op,
      draft_id: draft.draft_id,
      expected_revision: draft.revision,
    };
    if (reviewScope.value) body.review_scope = reviewScope.value;
    if (op === 'reject') body.reason = reasons.value[draft.draft_id]?.trim() ?? '';
    if (op === 'edit') body.content = edits.value[draft.draft_id] || '';
    const res = await props.bridge.apiPost<any>('page/qzone/drafts', body);
    if (epoch !== scopeEpoch) return;
    if (['committed', 'acknowledged', 'unknown'].includes(res?.state)) {
      emit('toast', res.state === 'unknown' ? 'warn' : 'ok', res.state === 'unknown' ? '发布结果待核对，不会自动重发' : '草稿操作已完成');
      if (op === 'publish' && res.state === 'unknown') uncertain.value.add(draft.draft_id);
      busy.value = false;
      await load();
    } else {
      emit('toast', 'warn', '草稿状态未确认，请刷新核对');
    }
  } catch (err: any) {
    if (epoch !== scopeEpoch) return;
    if (err?.status === 401) {
      clearScopeState('unauthorized');
      emit('toast', 'warn', '登录状态已失效');
    } else if (err?.status === 409) {
      busy.value = false;
      await load();
      emit('toast', 'warn', '草稿或账号状态已变化，请重新核对');
    } else {
      if (op === 'publish') uncertain.value.add(draft.draft_id);
      emit('toast', 'warn', '操作结果未确认，请核对后再操作');
    }
  } finally {
    if (epoch === scopeEpoch) busy.value = false;
  }
}

async function downloadImg(draft: any, idx: number) {
  if (!props.bridge?.download) return;
  try {
    await props.bridge.download('page/qzone/draft-image', {
      draft_id: draft.draft_id,
      expected_revision: draft.revision,
      position: idx,
      ...(reviewScope.value ? { review_scope: reviewScope.value } : {}),
    });
    emit('toast', 'ok', '已请求下载原图');
  } catch {
    emit('toast', 'warn', '原图下载失败');
  }
}

watch(() => props.bridgeReady, (ready) => {
  if (ready) void load();
  else clearScopeState('none');
});
watch(() => props.refreshNonce, async () => {
  if (drafts.value.some((d) => edits.value[d.draft_id] !== String(d.content || d.text || ''))) {
    emit('toast', 'warn', '已保留未保存的草稿，请处理后再刷新');
    return;
  }
  await load();
});

onMounted(() => {
  for (const name of INVALIDATION_EVENTS) document.addEventListener(name, onInvalidation);
  if (props.bridgeReady) void load();
});

onBeforeUnmount(() => {
  scopeEpoch += 1;
  requestSeq += 1;
  for (const name of INVALIDATION_EVENTS) document.removeEventListener(name, onInvalidation);
});
</script>

<template>
  <PanelCard title="QQ 空间草稿审校" :subtitle="subtitleText">
    <template #icon><SquircleIcon tone="amber" size="xs"><Sparkles /></SquircleIcon></template>
    <template #actions>
      <button type="button" class="od-btn od-btn--sm od-btn--icon" aria-label="刷新空间草稿与最近活动" title="刷新" @click="load">
        <RefreshCw :size="13" :class="{ 'is-spinning': busy }" />
      </button>
    </template>

    <div class="qz-layout">
      <!-- Drafts primary column -->
      <div class="qz-drafts-col">
        <div v-if="showProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="正在加载空间草稿" />
        <Transition name="motion-settle">
        <div v-if="!hasLoaded && !error && !drafts.length" key="qz-loading" class="qz-list" />
        <div v-else-if="!error && drafts.length" key="qz-list" class="qz-list">
          <article v-for="d in drafts" :key="d.draft_id" class="qz-card">
            <header class="qz-head">
              <span class="od-pill od-pill--mono">{{ d.state || 'pending' }}</span>
              <span class="mono qz-id">{{ d.draft_id }}</span>
              <span class="od-pill od-pill--mono">REV {{ d.revision }}</span>
            </header>
            <textarea
              v-model="edits[d.draft_id]"
              class="od-textarea"
              rows="4"
              :readonly="busy || d.state !== 'pending'"
              @input="armed = {}"
            />
            <input
              v-if="armed[d.draft_id] === 'reject'"
              v-model="reasons[d.draft_id]"
              class="od-input"
              placeholder="拒稿理由（可选，投稿人可能收到）"
            />
            <p v-if="d.publication_state || uncertain.has(d.draft_id)" class="qz-draft-receipt">
              发布回执 · {{ d.publication_state || '待核对' }}
            </p>
            <div class="qz-actions">
              <template v-if="d.state === 'pending'">
                <button type="button" class="od-btn od-btn--sm" @click="mutate(d, 'edit')">保存修改</button>
                <button
                  type="button"
                  class="od-btn od-btn--sm od-btn--primary"
                  :disabled="busy || edits[d.draft_id] !== d.content || uncertain.has(d.draft_id)"
                  @click="mutate(d, 'publish')"
                >
                  <Send :size="12" /><span>{{ armed[d.draft_id] === 'publish' ? '确认发布' : '发布' }}</span>
                </button>
                <button type="button" class="od-btn od-btn--sm od-btn--danger" @click="mutate(d, 'reject')">
                  <XCircle :size="12" /><span>{{ armed[d.draft_id] === 'reject' ? '确认拒稿' : '拒稿' }}</span>
                </button>
                <button type="button" class="od-btn od-btn--sm od-btn--danger" @click="mutate(d, 'recall')">
                  <RotateCcw :size="12" /><span>{{ armed[d.draft_id] === 'recall' ? '确认撤回草稿' : '撤回草稿' }}</span>
                </button>
              </template>
              <button
                v-for="(_, idx) in (d.media || [])"
                :key="idx"
                type="button"
                class="od-btn od-btn--sm"
                @click="downloadImg(d, idx)"
              >
                <Download :size="12" /><span>原图 {{ idx + 1 }}</span>
              </button>
            </div>
          </article>
        </div>
        <div v-else-if="error" key="qz-err" class="qz-error-box" role="alert" :data-error-kind="errorKind">
          <span>{{ draftErrorCopy }}</span>
          <button type="button" class="od-btn od-btn--sm" @click="load">重试</button>
        </div>
        <EmptyState v-else key="qz-empty" title="暂无待处理的空间草稿" description="当猫猫拟好新的 QQ 空间说说时，会出现在这里。" />
        </Transition>
      </div>

      <!-- Expandable Recent Activity panel -->
      <aside class="qz-activity" aria-label="最近活动">
        <button
          type="button"
          class="qz-activity-toggle"
          :aria-expanded="activityOpen"
          aria-controls="qz-activity-body"
          @click="activityOpen = !activityOpen"
        >
          <span class="qz-activity-title">
            <Activity :size="13" />
            <span>最近活动</span>
          </span>
          <span class="qz-activity-meta">
            <span class="qz-badge" :class="`is-${activitySummaryBadge.tone}`">{{ activitySummaryBadge.text }}</span>
            <ChevronDown :size="14" class="qz-chevron" :class="{ 'is-open': activityOpen }" />
          </span>
        </button>

        <div id="qz-activity-body" class="qz-activity-collapse" :class="{ 'is-open': activityOpen }">
          <div class="qz-activity-inner">
            <p v-if="error" class="qz-activity-note" :data-activity-state="errorKind">
              {{ errorKind === 'unauthorized' ? '登录后可查看当前账号的最近活动。' : errorKind === 'conflict' ? '作用域已变化，已清空旧活动记录。' : errorKind === 'timeout' ? '活动读取超时，结果待核对。' : '当前无法读取活动记录，草稿功能不受影响。' }}
            </p>
            <template v-else>
              <div class="qz-activity-groups">
                <section
                  v-for="cat in groupedActivity"
                  :key="cat.op"
                  class="qz-group"
                  :data-activity-op="cat.op"
                >
                  <header class="qz-group-head">
                    <component :is="cat.icon" :size="13" class="qz-group-icon" />
                    <span class="qz-group-name">{{ cat.label }}</span>
                    <span class="qz-group-desc">{{ cat.desc }}</span>
                  </header>

                  <div v-if="cat.rows.length" class="qz-group-rows">
                    <div
                      v-for="row in cat.rows"
                      :key="`${row.operation}-${row.manual ? 'manual' : 'auto'}`"
                      class="qz-row"
                      :data-activity-mode="row.manual ? 'manual' : 'auto'"
                      :data-activity-status="row.status"
                    >
                      <div class="qz-row-top">
                        <span class="qz-mode-tag" :class="row.manual ? 'is-manual' : 'is-auto'">
                          {{ row.manual ? '手动' : '自动' }}
                        </span>
                        <span class="qz-badge" :class="`is-${statusMeta(row.status).tone}`">
                          {{ statusMeta(row.status).label }}
                        </span>
                        <span
                          v-if="row.finished_at || row.started_at"
                          class="qz-row-time mono"
                          :title="formatExactTime(row.finished_at || row.started_at)"
                        >
                          {{ formatRelativeTime(row.finished_at || row.started_at) }}
                        </span>
                      </div>
                      <p class="qz-row-metrics">{{ formatReceiptMetrics(row) }}</p>
                      <p v-if="formatReceiptMeta(row)" class="qz-row-meta">{{ formatReceiptMeta(row) }}</p>
                      <div
                        v-if="row.owner_visibility"
                        class="qz-owner-line"
                        :class="`is-${ownerTone(row.owner_visibility)}`"
                        :data-owner-state="row.owner_visibility.state"
                      >
                        <span class="qz-owner-tag">主人动态</span>
                        <span class="qz-owner-text">{{ formatOwnerText(row.owner_visibility) }}</span>
                      </div>
                      <dl v-if="formatFunnelLayers(row.funnel).length" class="qz-funnel" aria-label="五层摘要">
                        <div v-for="layer in formatFunnelLayers(row.funnel)" :key="layer.key" class="qz-funnel-row" :data-funnel-layer="layer.key">
                          <dt>{{ layer.label }}</dt>
                          <dd>{{ layer.text }}</dd>
                        </div>
                      </dl>
                    </div>
                  </div>
                  <p v-else-if="cat.unreadable" class="qz-row-empty is-warn" data-activity-state="unreadable">
                    账本暂不可读，不影响草稿审校
                  </p>
                  <p v-else class="qz-row-empty" data-activity-state="empty">
                    暂无记录
                  </p>
                </section>
              </div>
              <p class="qz-activity-foot">仅展示当前作用域各类型最近一次真实回执，不包含历史趋势。</p>
            </template>
          </div>
        </div>
      </aside>
    </div>
  </PanelCard>
</template>

<style scoped>
.qz-layout {
  display: grid;
  grid-template-columns: minmax(0, 1.35fr) minmax(248px, 0.95fr);
  gap: 14px;
  align-items: start;
}
.qz-drafts-col { position: relative; min-width: 0; }
.qz-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
  max-height: clamp(300px, 62vh, 760px);
  overflow-y: auto;
  scrollbar-width: thin;
  padding: 2px 4px;
}
.qz-list > * { flex: none; min-width: 0; }
.qz-head .qz-id { overflow-wrap: anywhere; }
.qz-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
}
.qz-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.qz-id { font-size: 11px; color: var(--text-muted); margin-right: auto; }
.qz-draft-receipt { margin: 0; font-size: 11.5px; color: var(--text-secondary); }
.qz-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.qz-error-box {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 12px 14px;
  border-radius: var(--radius-sm);
  border: 1px solid color-mix(in srgb, var(--status-warn) 38%, transparent);
  background: color-mix(in srgb, var(--status-warn) 9%, var(--bg-elevated));
  color: var(--text-primary);
  font-size: 12.5px;
}

.qz-activity {
  min-width: 0;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  overflow: hidden;
}
.qz-activity-toggle {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 12px;
  border: 0;
  background: var(--panel-head-sheen, transparent);
  color: var(--text-primary);
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  transition: background-color 140ms var(--ease-out);
}
.qz-activity-toggle:hover { background: var(--bg-hover); }
.qz-activity-toggle:focus-visible { outline: 2px solid var(--border-focus); outline-offset: -2px; }
.qz-activity-title { display: inline-flex; align-items: center; gap: 6px; min-width: 0; }
.qz-activity-meta { display: inline-flex; align-items: center; gap: 6px; flex-shrink: 0; }
.qz-chevron {
  color: var(--text-muted);
  transition: transform 200ms var(--spring-smooth, var(--ease-out));
}
.qz-chevron.is-open { transform: rotate(180deg); }

.qz-activity-collapse {
  display: grid;
  grid-template-rows: 0fr;
  opacity: 0;
  transition: grid-template-rows 240ms var(--spring-smooth, var(--ease-out)), opacity 180ms var(--ease-out);
}
.qz-activity-collapse.is-open {
  grid-template-rows: 1fr;
  opacity: 1;
}
.qz-activity-inner {
  overflow: hidden;
  min-height: 0;
  border-top: 1px solid var(--border-subtle);
  padding: 10px 12px;
}
.qz-activity-groups {
  display: flex;
  flex-direction: column;
  gap: 9px;
}
.qz-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
}
.qz-group-head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex-wrap: wrap;
}
.qz-group-icon { color: var(--text-secondary); flex-shrink: 0; }
.qz-group-name { font-size: 12px; font-weight: 600; color: var(--text-primary); }
.qz-group-desc { font-size: 11px; color: var(--text-muted); margin-left: auto; }
.qz-group-rows { display: flex; flex-direction: column; gap: 6px; }
.qz-row {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--bg-input);
  border: 1px solid var(--border-subtle);
}
.qz-row-top {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.qz-mode-tag {
  font-size: 10.5px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  line-height: 1.45;
}
.qz-mode-tag.is-auto {
  color: var(--accent-cyan);
  background: var(--accent-cyan-soft);
  border-color: color-mix(in srgb, var(--accent-cyan) 30%, transparent);
}
.qz-mode-tag.is-manual {
  color: var(--accent-indigo);
  background: var(--accent-indigo-soft);
  border-color: color-mix(in srgb, var(--accent-indigo) 30%, transparent);
}
.qz-badge {
  display: inline-flex;
  align-items: center;
  font-size: 10.5px;
  font-weight: 560;
  padding: 1px 6px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle);
  color: var(--text-secondary);
  background: var(--bg-surface);
  white-space: nowrap;
  line-height: 1.45;
}
.qz-badge.is-ok {
  color: var(--status-ok);
  border-color: color-mix(in srgb, var(--status-ok) 32%, transparent);
  background: color-mix(in srgb, var(--status-ok) 10%, transparent);
}
.qz-badge.is-warn {
  color: var(--status-warn);
  border-color: color-mix(in srgb, var(--status-warn) 35%, transparent);
  background: color-mix(in srgb, var(--status-warn) 11%, transparent);
}
.qz-badge.is-err {
  color: var(--status-err);
  border-color: color-mix(in srgb, var(--status-err) 35%, transparent);
  background: color-mix(in srgb, var(--status-err) 11%, transparent);
}
.qz-row-time { font-size: 10.5px; color: var(--text-muted); margin-left: auto; }
.qz-row-metrics { margin: 0; font-size: 11.5px; color: var(--text-primary); line-height: 1.42; overflow-wrap: anywhere; }
.qz-row-meta { margin: 0; font-size: 10.5px; color: var(--text-muted); line-height: 1.38; overflow-wrap: anywhere; }
.qz-owner-line {
  display: flex;
  align-items: baseline;
  gap: 5px;
  flex-wrap: wrap;
  margin-top: 2px;
  padding: 3px 6px;
  border-radius: 5px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  font-size: 10.5px;
  line-height: 1.38;
  color: var(--text-secondary);
}
.qz-owner-line.is-ok {
  border-color: color-mix(in srgb, var(--status-ok) 28%, transparent);
  background: color-mix(in srgb, var(--status-ok) 7%, var(--bg-surface));
}
.qz-owner-line.is-warn {
  border-color: color-mix(in srgb, var(--status-warn) 32%, transparent);
  background: color-mix(in srgb, var(--status-warn) 8%, var(--bg-surface));
}
.qz-owner-tag {
  font-weight: 600;
  color: var(--text-primary);
  flex-shrink: 0;
}
.qz-owner-text {
  color: var(--text-secondary);
  overflow-wrap: anywhere;
}
.qz-funnel {
  margin: 3px 0 0;
  padding: 4px 6px;
  border-radius: 5px;
  border: 1px dashed var(--border-subtle);
  background: color-mix(in srgb, var(--bg-surface) 70%, transparent);
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.qz-funnel-row {
  display: grid;
  grid-template-columns: 30px minmax(0, 1fr);
  gap: 5px;
  font-size: 10px;
  line-height: 1.35;
}
.qz-funnel-row dt {
  margin: 0;
  color: var(--text-muted);
  font-weight: 600;
}
.qz-funnel-row dd {
  margin: 0;
  color: var(--text-secondary);
  overflow-wrap: anywhere;
  font-variant-numeric: tabular-nums;
}
.qz-row-empty { margin: 0; font-size: 11.5px; color: var(--text-muted); }
.qz-row-empty.is-warn { color: var(--status-warn); }
.qz-activity-note { margin: 0; font-size: 12px; color: var(--text-secondary); line-height: 1.45; }
.qz-activity-foot { margin: 8px 0 0; font-size: 10.5px; color: var(--text-muted); line-height: 1.4; }

.is-spinning { animation: qz-spin 0.8s linear infinite; }
@keyframes qz-spin { to { transform: rotate(360deg); } }

@media (max-width: 820px) {
  .qz-layout { grid-template-columns: 1fr; }
  .qz-group-desc { margin-left: 0; }
}

@media (prefers-reduced-motion: reduce) {
  .qz-activity-collapse,
  .qz-chevron,
  .qz-activity-toggle { transition-duration: 0.01ms !important; }
  .is-spinning { animation: none !important; }
}
</style>
