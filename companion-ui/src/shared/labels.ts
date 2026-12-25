export const STAGE_LABELS: Record<string, string> = {
  discovery: '萌芽探索',
  deepening: '持续深入',
  crystallized: '沉淀形成',
  active: '持续关注',
  resting: '暂歇',
  dormant: '休眠',
  completed: '已完成',
  archived: '已归档',
};

export const CAPSULE_LABELS: Record<string, string> = {
  sealed: '已封存',
  opened: '已拆开',
  archived: '已归档',
  pending: '待拆封',
};

export const JOB_STATE_LABELS: Record<string, string> = {
  idle: '空闲',
  queued: '排队中',
  pending: '待启动',
  running: '运行中',
  paused: '已暂停',
  pausing: '暂停中',
  completed: '已完成',
  done: '已完成',
  failed: '失败',
  error: '异常',
  cancelled: '已取消',
  canceled: '已取消',
  recovered: '已恢复',
  stale: '状态过期',
  unknown: '未知状态',
};

export const DIARY_KIND_LABELS: Record<string, string> = {
  daily: '日常日记',
  diary: '日记',
  journal: '随笔',
  night: '夜记',
  evening: '晚记',
  morning: '晨记',
  dream: '梦记',
  reflection: '反思',
  life: '生活',
  weekly: '周记',
  monthly: '月记',
  summary: '小结',
};

export const MRI_MODE_LABELS: Record<string, string> = {
  calm: '平静',
  warm: '温暖',
  curious: '好奇',
  playful: '轻快',
  reflective: '沉思',
  dreamy: '梦游',
  focused: '专注',
  alert: '警觉',
  resting: '小憩',
  resonance: '共鸣',
  associative: '联想',
  analytical: '解析',
  narrative: '叙事',
};

export const INDEX_STATE_LABELS: Record<string, string> = {
  healthy: '健康',
  rebuilt: '已重建',
  mismatch: '索引与记录不一致',
  corrupted: '完整性异常',
  complete: '已完成',
  ok: '正常',
  degraded: '降级',
  stale: '待更新',
  corrupt: '损坏',
  missing: '缺失',
  rebuilding: '重建中',
  error: '异常',
  failed: '失败',
  unavailable: '暂不可用',
  unknown: '未知状态',
};

export const SAVE_STATE_LABELS: Record<string, string> = {
  saved: '已保存',
  saved_reload_failed: '已保存，但重载失败',
  available: '已同步',
  committed: '已提交',
  stale: '版本过期',
  conflict: '存在冲突',
  invalid: '校验未通过',
  unauthorized: '无权限',
  unavailable: '暂不可用',
  error: '异常',
  unknown: '未知状态',
};

export const ERROR_CODE_LABELS: Record<string, string> = {
  timeout: '请求超时',
  disabled: '功能未启用',
  cooldown: '冷却中',
  daily_cap: '已达今日上限',
  rate_limited: '频率受限',
  unavailable: '暂不可用',
  no_provider: '未配置模型',
  empty: '暂无可用素材',
  not_found: '未找到目标',
  busy: '正在忙',
};

export const MOOD_LABELS: Record<string, string> = {
  warm: '温暖',
  calm: '平静',
  happy: '开心',
  cozy: '惬意',
  curious: '好奇',
  playful: '俏皮',
  sleepy: '犯困',
  tired: '略累',
  shy: '害羞',
  affectionate: '依恋',
  clingy: '粘人',
  thoughtful: '沉思',
  nostalgic: '怀念',
  dreamy: '朦胧',
  focused: '专注',
  excited: '雀跃',
  peaceful: '安宁',
  content: '满足',
  soft: '轻柔',
  melancholic: '微醺忧郁',
  neutral: '平和',
};

export function mapLabel(
  dict: Record<string, string>,
  raw: string | null | undefined,
  fallback?: string,
): string {
  const key = String(raw ?? '').trim();
  if (!key) return fallback ?? '';
  const lower = key.toLowerCase();
  if (Object.hasOwn(dict, key)) return dict[key];
  if (Object.hasOwn(dict, lower)) return dict[lower];
  return fallback ?? key;
}

export function formatApiState(raw: string | null | undefined): string {
  const key = String(raw ?? '').trim().toLowerCase();
  if (!key) return '未知状态';
  if (Object.hasOwn(SAVE_STATE_LABELS, key)) return SAVE_STATE_LABELS[key];
  if (Object.hasOwn(JOB_STATE_LABELS, key)) return JOB_STATE_LABELS[key];
  if (Object.hasOwn(INDEX_STATE_LABELS, key)) return INDEX_STATE_LABELS[key];
  return '异常状态';
}

export function normalizeUnitPercent(raw: unknown): number | null {
  if (raw === null || raw === undefined || raw === '' || typeof raw === 'boolean') return null;
  const n = Number(raw);
  if (!Number.isFinite(n)) return null;
  const pct = n > 1 ? n : n * 100;
  return Math.max(0, Math.min(100, Math.round(pct)));
}
