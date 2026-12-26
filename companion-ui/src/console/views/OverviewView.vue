<script setup lang="ts">
import { computed, ref } from 'vue';
import {
  ArrowRight,
  Database,
  FileCode2,
  LampDesk,
  Orbit,
  Search,
  Sparkles,
  Terminal,
  Activity,
} from '@lucide/vue';
import { NAV_ITEMS, type NavTarget } from '@shared/nav';
import { formatRelativeTime, type ThemePolarity } from '@shared/bridge';
import type { DeskState, LifeOverview, StatusPayload } from '@shared/types';
import { SCREEN_ICONS } from '../icons';
import SquircleIcon from '@shared/components/SquircleIcon.vue';
import MicroVial from '@shared/components/MicroVial.vue';
import StatusLed from '@shared/components/StatusLed.vue';
import PanelCard from '@shared/components/PanelCard.vue';

const props = defineProps<{
  theme: ThemePolarity;
  status: StatusPayload | null;
  desk: DeskState | null;
  life: LifeOverview | null;
  refreshing: boolean;
}>();

const emit = defineEmits<{
  navigate: [screen: NavTarget];
  refresh: [];
}>();

const toolFilter = ref('');

const heroBg = computed(() =>
  props.theme === 'dark' ? './scenes/atelier-hero-nocturne.webp' : './scenes/atelier-hero-dawn.webp',
);

const launchItems = computed(() => NAV_ITEMS.filter((item) => item.id !== 'overview'));

const deskLive = computed(() => props.desk?.presence?.status === 'live');
const postureTitle = computed(() => {
  const p = deskLive.value ? props.desk?.cat_posture : null;
  if (p && (p.label || p.mood_tag || p.ears || p.tail)) {
    return [p.label || p.mood_tag, p.ears ? `猫耳·${p.ears}` : '', p.tail ? `尾巴·${p.tail}` : '']
      .filter(Boolean)
      .join(' · ');
  }
  const past = props.life?.state;
  const fallback = past?.activity_timing?.last_scene || past?.activity_timing?.last_activity || past?.current_activity;
  return fallback ? String(fallback) : '猫猫此刻在书桌畔';
});

const postureLine = computed(() => {
  const p = deskLive.value ? props.desk?.cat_posture : null;
  if (p?.line || p?.mood_line) return String(p.line || p.mood_line);
  const stamp = Number(props.life?.state?.updated_at || 0);
  if (stamp > 0) return `上次记录 · ${formatRelativeTime(stamp)}`;
  return '随时准备陪主人聊聊天、看看星图或整理书桌。';
});

const moodMeters = computed(() => {
  const m = deskLive.value ? props.desk?.mood : null;
  if (!m) return [];
  const items: Array<{ label: string; value: number; tone: 'amber' | 'emerald' | 'cyan' }> = [];
  const warmth = Number(m.warmth ?? m.valence);
  const energy = Number(m.energy ?? m.arousal);
  const curiosity = Number(m.curiosity);
  if (Number.isFinite(warmth)) items.push({ label: '温暖', value: warmth, tone: 'amber' });
  if (Number.isFinite(energy)) items.push({ label: '活力', value: energy, tone: 'emerald' });
  if (Number.isFinite(curiosity)) items.push({ label: '好奇', value: curiosity, tone: 'cyan' });
  return items;
});

const activeObsession = computed(() => {
  const arc = props.life?.active_obsessions?.[0] || props.desk?.obsession || (Array.isArray(props.desk?.active_obsessions) ? props.desk!.active_obsessions[0] : null);
  return arc?.title || arc?.topic ? arc : null;
});

const skyLabel = computed(() => {
  const parts = [props.desk?.sky_phase?.label, props.desk?.clock?.local_time].filter(Boolean);
  return parts.join(' · ');
});

const unreadCount = computed(() => Number(props.desk?.unread_inbox || 0));

const memoryCount = computed(() => {
  const v = props.status?.records?.entries?.memory?.available;
  return typeof v === 'number' && Number.isFinite(v) ? v.toLocaleString('en-US') : '—';
});

const sourceCount = computed(() => {
  const v = props.status?.records?.source_records?.available;
  return typeof v === 'number' && Number.isFinite(v) ? v.toLocaleString('en-US') : '—';
});

const services = computed(() => {
  const st = props.status;
  const rows: Array<{ name: string; unit: string; state: 'ok' | 'warn' | 'err' | 'idle'; label: string }> = [
    {
      name: '主链状态',
      unit: 'companion.core',
      state: !st ? 'idle' : st.state === 'active' ? 'ok' : 'warn',
      label: !st ? '待读取' : st.state === 'active' ? 'active' : 'inactive',
    },
    {
      name: '自主调度',
      unit: 'life.scheduler',
      state: typeof st?.scheduler === 'boolean' ? (st.scheduler ? 'ok' : 'idle') : 'idle',
      label: typeof st?.scheduler === 'boolean' ? (st.scheduler ? 'enabled' : 'disabled') : 'unknown',
    },
    {
      name: '向量服务',
      unit: 'memory.vector',
      state: typeof st?.vector_index === 'boolean' ? (st.vector_index ? 'ok' : 'warn') : 'idle',
      label: typeof st?.vector_index === 'boolean' ? (st.vector_index ? 'online' : 'offline') : 'unknown',
    },
  ];
  const h = st?.records?.derived_index_health;
  if (h) {
    const healthy = h.state === 'healthy' && h.sqlite_ok !== false && h.fts_ok !== false;
    const extra = [
      typeof h.valid_vectors === 'number' ? `${h.valid_vectors} vec` : '',
      h.corrupted_vectors ? `${h.corrupted_vectors} bad` : '',
    ].filter(Boolean).join(' · ');
    rows.push({
      name: '派生索引',
      unit: 'sqlite.fts5',
      state: healthy ? 'ok' : 'warn',
      label: extra ? `${healthy ? 'ok' : 'check'} (${extra})` : healthy ? 'healthy' : 'review',
    });
  }
  return rows;
});

const KIND_LABELS: Record<string, string> = {
  live_activity: '日常',
  daily_moment: '日常',
  explore_web: '探索',
  explore_pixiv: 'Pixiv',
  create_art: '绘画',
  draft_qzone: '空间草稿',
  publish_qzone: 'QQ空间',
  journal: '随笔',
  proactive_reachout: '主动搭话',
  rest: '小憩',
};

const recentEntries = computed(() => (props.life?.entries || []).slice(0, 4));

const allTools = computed(() => (Array.isArray(props.status?.tools) ? props.status!.tools : []));
const filteredTools = computed(() => {
  const q = toolFilter.value.trim().toLowerCase();
  return q ? allTools.value.filter((name) => name.toLowerCase().includes(q)) : allTools.value;
});
</script>

<template>
  <div class="ov-grid">
    <!-- Top Bento Row -->
    <div class="ov-top-row">
      <!-- Hero Presence Card — unbleached mask-image artwork + 1px prism edge + Hearth Gold serif voice -->
      <section class="ov-hero od-prism-top">
        <div class="ov-hero-art" aria-hidden="true">
          <img :src="heroBg" alt="" class="ov-hero-img" />
        </div>
        <div class="ov-hero-content">
          <div class="ov-hero-badges">
            <span class="ov-chip mono">
              <StatusLed :state="deskLive ? 'live' : 'idle'" :size="6" />
              {{ deskLive ? 'PRESENCE · LIVE' : 'PRESENCE · IDLE' }}
            </span>
            <span v-if="skyLabel" class="ov-chip mono">{{ skyLabel }}</span>
            <span v-if="unreadCount > 0" class="ov-chip ov-chip--amber mono">
              INBOX · {{ unreadCount }}
            </span>
          </div>

          <h2 class="ov-hero-title">{{ postureTitle }}</h2>
          <p class="ov-hero-line">{{ postureLine }}</p>

          <div v-if="moodMeters.length" class="ov-mood-row">
            <MicroVial
              v-for="m in moodMeters"
              :key="m.label"
              :label="m.label"
              :value="m.value"
              :tone="m.tone"
            />
          </div>

          <div v-if="activeObsession" class="ov-obsession">
            <Sparkles :size="13" />
            <span class="truncate">近期在琢磨：{{ activeObsession.title || activeObsession.topic }}</span>

          </div>

          <div class="ov-hero-actions">
            <button type="button" class="od-btn od-btn--primary" @click="emit('navigate', 'shared-desk')">
              <LampDesk :size="14" />
              <span>打开共享书桌</span>
            </button>
            <button type="button" class="od-btn" @click="emit('navigate', 'subconscious-mri')">
              <Orbit :size="14" />
              <span>潜意识 MRI</span>
            </button>
          </div>
        </div>
      </section>

      <!-- Right Telemetry Stack -->
      <div class="ov-side-stack">
        <div class="ov-kpi-row">
          <button type="button" class="ov-kpi tone-cobalt" @click="emit('navigate', 'memory')">
            <div class="ov-kpi-head">
              <SquircleIcon tone="cobalt" size="xs"><Database /></SquircleIcon>
              <span class="mono">MEMORIES</span>
            </div>
            <strong class="ov-kpi-num tabular">{{ memoryCount }}</strong>
            <span class="ov-kpi-foot">长期记忆条目 <ArrowRight :size="12" /></span>
          </button>

          <button type="button" class="ov-kpi tone-emerald" @click="emit('navigate', 'memory')">
            <div class="ov-kpi-head">
              <SquircleIcon tone="emerald" size="xs"><FileCode2 /></SquircleIcon>
              <span class="mono">SOURCES</span>
            </div>
            <strong class="ov-kpi-num tabular">{{ sourceCount }}</strong>
            <span class="ov-kpi-foot">原始溯源记录 <ArrowRight :size="12" /></span>
          </button>
        </div>

        <PanelCard title="服务单元" subtitle="systemd-style live health" flush>
          <template #icon>
            <SquircleIcon tone="cyan" size="xs"><Terminal /></SquircleIcon>
          </template>
          <ul class="ov-svc-list">
            <li v-for="svc in services" :key="svc.unit" class="ov-svc-row">
              <div class="ov-svc-left">
                <StatusLed :state="svc.state" :size="7" />
                <span class="ov-svc-name">{{ svc.name }}</span>
                <span class="ov-svc-unit mono">{{ svc.unit }}</span>
              </div>
              <span class="ov-svc-state mono" :class="`is-${svc.state}`">{{ svc.label }}</span>
            </li>
          </ul>
        </PanelCard>
      </div>
    </div>

    <!-- OriginOS / iOS Colorful Squircle Launchpad -->
    <section class="ov-launch-wrap" aria-label="工作区快捷入口">
      <div class="ov-sec-head">
        <span class="ov-sec-title">快捷工作区</span>
        <span class="ov-sec-sub mono">{{ launchItems.length }} MODULES · ALT+1..9</span>
      </div>
      <div class="ov-launch-grid">
        <button
          v-for="item in launchItems"
          :key="item.id"
          type="button"
          class="ov-tile"
          @click="emit('navigate', item.id)"
        >
          <SquircleIcon :tone="item.tone" size="md" solid>
            <component :is="SCREEN_ICONS[item.id]" />
          </SquircleIcon>
          <span class="ov-tile-copy">
            <strong class="truncate">{{ item.label }}</strong>
            <small class="truncate">{{ item.desc }}</small>
          </span>
          <span class="ov-tile-tag mono">{{ item.tag }}</span>
        </button>
      </div>
    </section>

    <!-- Bottom 2-Column Activity & Tools -->
    <div class="ov-bottom-row">
      <PanelCard title="近期生活轨迹" subtitle="来自自主生活的真实记录">
        <template #icon>
          <SquircleIcon tone="emerald" size="xs"><Activity /></SquircleIcon>
        </template>
        <template #actions>
          <button type="button" class="od-btn od-btn--sm od-btn--ghost" @click="emit('navigate', 'life')">
            <span>全部</span>
            <ArrowRight :size="12" />
          </button>
        </template>
        <ul v-if="recentEntries.length" class="ov-recent-list">
          <li v-for="(entry, idx) in recentEntries" :key="entry.entry_id || entry.id || idx">
            <button type="button" class="ov-recent-row" @click="emit('navigate', 'life')">
              <div class="ov-recent-meta">
                <span class="od-pill">{{ KIND_LABELS[entry.kind || ''] || '日常' }}</span>
                <span class="mono ov-recent-time">{{ formatRelativeTime(entry.occurred_at) }}</span>
              </div>
              <strong class="ov-recent-title truncate">{{ entry.title || entry.activity || '日常记录' }}</strong>
              <p v-if="entry.thought" class="ov-recent-thought">{{ entry.thought }}</p>
            </button>
          </li>
        </ul>
        <p v-else class="ov-muted">暂无近期生活记录，稍后可在自主生活页查看或唤醒一次。</p>
      </PanelCard>

      <PanelCard title="已启用工具矩阵" :subtitle="`${allTools.length} 个运行时工具`">
        <template #icon>
          <SquircleIcon tone="slate" size="xs"><Terminal /></SquircleIcon>
        </template>
        <template #actions>
          <div class="ov-tool-search">
            <Search :size="12" />
            <input v-model="toolFilter" type="text" placeholder="过滤…" />
          </div>
        </template>
        <div v-if="filteredTools.length" class="ov-tools-wrap">
          <span v-for="name in filteredTools" :key="name" class="ov-tool-chip mono">
            <span class="ov-tool-sigil">›</span>{{ name }}
          </span>
        </div>
        <p v-else class="ov-muted">{{ allTools.length ? '没有匹配的工具名。' : '暂无已启用工具。' }}</p>
      </PanelCard>
    </div>
  </div>
</template>

<style scoped>
.ov-grid {
  display: flex;
  flex-direction: column;
  gap: 14px;
  max-width: 1480px;
  margin: 0 auto;
}

.ov-top-row {
  display: grid;
  grid-template-columns: minmax(0, 1.55fr) minmax(280px, 1fr);
  gap: 14px;
  align-items: stretch;
}

/* Hero Card — Obsidian Hearth */
.ov-hero {
  position: relative;
  min-height: 224px;
  border-radius: var(--radius-lg);
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  box-shadow: var(--shadow-card);
  overflow: hidden;
  display: flex;
  align-items: stretch;
}
.ov-hero-art {
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  width: 58%;
  pointer-events: none;
  -webkit-mask-image: linear-gradient(90deg, transparent 0%, rgba(0, 0, 0, 0.45) 26%, #000 58%, #000 100%);
  mask-image: linear-gradient(90deg, transparent 0%, rgba(0, 0, 0, 0.45) 26%, #000 58%, #000 100%);
}
.ov-hero-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  object-position: 62% 24%;
  display: block;
}
.ov-hero-content {
  position: relative;
  z-index: 1;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 10px;
  padding: 18px 20px;
  width: min(100%, 560px);
}
.ov-hero-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.ov-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 22px;
  padding: 0 9px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text-primary);
}
.ov-chip--amber {
  color: var(--accent-gold);
  background: var(--accent-gold-soft);
  border-color: color-mix(in srgb, var(--accent-gold) 35%, transparent);
}
.ov-hero-title {
  margin: 2px 0 0;
  font-family: var(--font-serif);
  font-size: clamp(19px, 2vw, 23px);
  font-weight: 700;
  letter-spacing: -0.01em;
  line-height: 1.3;
  color: var(--text-primary);
}
.ov-hero-line {
  margin: 0;
  padding-left: 10px;
  border-left: 2px solid var(--accent-gold);
  font-family: var(--font-serif);
  font-size: 13.5px;
  color: var(--text-secondary);
  line-height: 1.55;
}
.ov-mood-row {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  max-width: 400px;
}
.ov-obsession {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  width: fit-content;
  padding: 4px 10px;
  border-radius: 8px;
  font-size: 12px;
  color: var(--accent-gold);
  background: var(--accent-gold-soft);
  border: 1px solid color-mix(in srgb, var(--accent-gold) 28%, transparent);
}
.ov-hero-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 2px;
}

/* Right Stack */
.ov-side-stack {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}
.ov-kpi-row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
.ov-kpi {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 12px 14px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  box-shadow: var(--shadow-card);
  text-align: left;
  transition: border-color 140ms ease, transform 120ms ease;
}
.ov-kpi:hover {
  border-color: var(--border-strong);
  transform: translateY(-1px);
}
.ov-kpi-head {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.06em;
  color: var(--text-muted);
}
.ov-kpi-num {
  font-size: 26px;
  font-weight: 700;
  letter-spacing: -0.03em;
  line-height: 1.05;
  color: var(--text-primary);
}
.ov-kpi-foot {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11.5px;
  color: var(--text-muted);
}

/* Services list */
.ov-svc-list {
  list-style: none;
  margin: 0;
  padding: 0;
}
.ov-svc-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8.5px 14px;
  border-bottom: 1px solid var(--border-subtle);
  font-size: 12.5px;
}
.ov-svc-row:last-child {
  border-bottom: 0;
}
.ov-svc-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.ov-svc-name {
  font-weight: 500;
  color: var(--text-primary);
  white-space: nowrap;
}
.ov-svc-unit {
  font-size: 11px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ov-svc-state {
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
  color: var(--text-muted);
}
.ov-svc-state.is-ok { color: var(--status-ok); }
.ov-svc-state.is-warn { color: var(--status-warn); }
.ov-svc-state.is-err { color: var(--status-err); }

/* Launchpad */
.ov-launch-wrap {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.ov-sec-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  padding: 0 2px;
}
.ov-sec-title {
  font-size: 12.5px;
  font-weight: 650;
  color: var(--text-primary);
}
.ov-sec-sub {
  font-size: 11px;
  color: var(--text-muted);
  letter-spacing: 0.05em;
}
.ov-launch-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(188px, 1fr));
  gap: 9px;
}
.ov-tile {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  box-shadow: var(--shadow-card);
  text-align: left;
  transition: border-color 140ms ease, transform 120ms ease, background-color 140ms ease;
}
.ov-tile:hover {
  border-color: var(--border-strong);
  background: var(--bg-elevated);
  transform: translateY(-1px);
}
.ov-tile-copy {
  display: flex;
  flex-direction: column;
  min-width: 0;
  line-height: 1.25;
}
.ov-tile-copy strong {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.ov-tile-copy small {
  font-size: 11px;
  color: var(--text-muted);
  margin-top: 2px;
}
.ov-tile-tag {
  font-size: 11px;
  font-weight: 650;
  letter-spacing: 0.04em;
  color: var(--text-muted);
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  padding: 2px 6px;
  border-radius: 6px;
  white-space: nowrap;
}

/* Bottom Row */
.ov-bottom-row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
.ov-recent-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.ov-recent-row {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 9px 11px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  text-align: left;
  transition: border-color 120ms ease;
}
.ov-recent-row:hover {
  border-color: var(--border-strong);
}
.ov-recent-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.ov-recent-time {
  font-size: 11px;
  color: var(--text-muted);
}
.ov-recent-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.ov-recent-thought {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.ov-tool-search {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 8px;
  border-radius: 7px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-input);
  color: var(--text-muted);
}
.ov-tool-search input {
  width: 92px;
  border: 0;
  outline: 0;
  background: transparent;
  font-size: 11.5px;
  color: var(--text-primary);
}
.ov-tools-wrap {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  max-height: 240px;
  overflow-y: auto;
}
.ov-tool-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 8px;
  border-radius: 6px;
  font-size: 11.5px;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  color: var(--text-secondary);
}
.ov-tool-sigil {
  color: var(--accent-cobalt);
  font-weight: 700;
}
.ov-muted {
  margin: 0;
  font-size: 12.5px;
  color: var(--text-muted);
}

@media (max-width: 1020px) {
  .ov-top-row,
  .ov-bottom-row {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 560px) {
  .ov-mood-row {
    grid-template-columns: 1fr;
  }
  .ov-launch-grid {
    grid-template-columns: 1fr;
  }
}
</style>
