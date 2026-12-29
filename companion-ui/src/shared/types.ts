export type AccentTone =
  | 'cobalt'
  | 'cyan'
  | 'emerald'
  | 'amber'
  | 'rose'
  | 'violet'
  | 'indigo'
  | 'pink'
  | 'slate';

export type ScreenId =
  | 'overview'
  | 'shared-desk'
  | 'subconscious-mri'
  | 'life'
  | 'diaries'
  | 'thoughts'
  | 'memory'
  | 'meme-library'
  | 'qzone'
  | 'drawing'
  | 'media'
  | 'groups';

export interface StatusPayload {
  state: 'active' | 'inactive' | string;
  scheduler?: boolean;
  vector_index?: boolean;
  tools?: string[];
  records?: {
    entries?: { memory?: { available?: number } };
    source_records?: { available?: number };
    derived_index_health?: {
      state?: string;
      valid_vectors?: number;
      corrupted_vectors?: number;
      sqlite_ok?: boolean;
      fts_ok?: boolean;
    };
  };
}

export interface DeskPosture {
  label?: string;
  mood_tag?: string;
  ears?: string;
  tail?: string;
  line?: string;
  mood_line?: string;
}

export interface DeskMood {
  warmth?: number;
  valence?: number;
  energy?: number;
  arousal?: number;
  curiosity?: number;
  pout_level?: number;
  owner_fatigue_est?: number;
}

export type DeskDraft = {
  text: string;
  link: string;
  receipt?: string;
  photo?: File;
  reply?: { id: string; version: string; experienceKey?: string };
};

export interface DeskItem {
  id: string;
  kind?: string;
  author?: string;
  title?: string;
  text?: string;
  body?: string;
  content?: string;
  url?: string;
  link?: string;
  media?: string;
  sha256?: string;
  pinned?: boolean;
  x?: number;
  y?: number;
  created_at?: string | number;
  timestamp?: string | number;
  source_ref?: string;
  reply_to?: string;
  mood_tag?: string;
  dream_id?: string;
  [key: string]: any;
}

export interface ObsessionArc {
  id?: string;
  history?: { topic: string; progress: string; occurred_at: string; kind: string }[];
  arc_id?: string;
  title?: string;
  topic?: string;
  stage?: string;
  progress?: number;
  intensity?: number;
  evidence_count?: number;
  notes?: string[];
}

export interface DreamCard {
  dream_id?: string;
  id?: string;
  title?: string;
  day_key?: string;
  narrative?: string;
  summary?: string;
  shown_on_desk?: boolean;
  created_at?: string | number;
}

export interface DeskState {
  ok: boolean;
  presence?: { status?: string; activity_kind?: string };
  state_meta?: { status?: string };
  sky_phase?: { label?: string; phase?: string };
  clock?: { local_time?: string };
  cat_posture?: DeskPosture;
  mood?: DeskMood;
  unread_inbox?: number;
  obsession?: ObsessionArc;
  active_obsessions?: ObsessionArc[];
  dream_cards?: DreamCard[];
  items?: DeskItem[];
  ambient?: { enabled?: boolean; active?: boolean; label?: string; summary?: string };
  [key: string]: any;
}

export interface LifeEntry {
  entry_id?: string;
  id?: string;
  kind?: string;
  title?: string;
  activity?: string;
  thought?: string;
  summary?: string;
  location?: string;
  mood?: string;
  occurred_at?: string | number;
  artifact_url?: string;
  has_artifact?: boolean;
  sha256?: string;
  [key: string]: any;
}

export interface LifeOverview {
  active_obsessions?: ObsessionArc[];
  state: {
    mood?: string;
    location?: string;
    current_activity?: string;
    energy?: number;
    interests?: string[];
    pending_shares?: any[];
    updated_at?: number;
    activity_timing?: { last_scene?: string; last_activity?: string };
    [key: string]: any;
  };
  schedule?: {
    enabled?: boolean;
    next_think_at?: number | null;
    next_wake_at?: string | number;
    daily_count?: number;
    day?: string;
    last_outcome?: string;
    quiet_hours_active?: boolean;
    [key: string]: any;
  };
  quiet_hours_active?: boolean;
  today_count?: number;
  counts_by_kind?: Record<string, number>;
  entries: LifeEntry[];
  settings?: Record<string, any>;
}

export interface MriNode {
  id: string;
  kind: string;
  domain?: string;
  type?: string;
  label: string;
  x: number;
  y: number;
  weight?: number;
  color?: string;
  snippet?: string;
  stage?: string;
  category?: string;
  hits?: number;
  day_key?: string;
  route_hint?: string;
}

export interface MriEdge {
  source: string;
  target: string;
  weight?: number;
}

export interface MriSnapshot {
  ok: boolean;
  generated_at?: number;
  source?: string;
  stats: {
    prefix_cache_hit?: number;
    avg_assembly_ms?: number;
    avg_history_ms?: number;
    avg_memory_ms?: number;
    burst_turns_saved?: number;
    active_nodes?: number;
    connections?: number;
    total_prompt_tokens?: number;
    total_cached_tokens?: number;
    token_cache_hit?: number;
    total_turns?: number;
  };
  latency?: number[];
  cache_hit?: number[];
  token_cache_hit?: number[];
  mood_curve?: number[];
  mood_history?: Array<number | { warmth?: number; valence?: number }>;
  mood_vector?: Record<string, number>;
  nodes: MriNode[];
  edges: MriEdge[];
  genes?: Array<{ tag?: string; category?: string; weight?: number; hit_count?: number }>;
  dream_cards?: DreamCard[];
  active_obsessions?: ObsessionArc[];
  aesthetic_genes?: Array<{ tag?: string; category?: string; weight?: number; hit_count?: number }>;
  ambient?: { enabled?: boolean };
  cat_posture?: DeskPosture;
  sky_phase?: { label?: string };
}

export interface LifePage {
  day: string;
  kind: string;
  cursor?: string;
  limit: number;
}

export interface ReadingOrigin {
  lifePage?: LifePage;
  tab: 'diaries' | 'life';
  id: string;
  day: string;
  title: string;
}

export interface DiarySummary {
  entry_id: string;
  date: string;
  title?: string;
  kind?: string;
  revision: number;
}

export interface ThoughtEntry {
  kind?: string;
  mode?: string;
  time?: string | number;
  text: string;
}

export interface SettingsField {
  path: string;
  key?: string;
  label: string;
  group?: string;
  type: 'bool' | 'int' | 'float' | 'text' | 'textarea' | 'select' | 'provider' | string;
  value: any;
  hint?: string;
  min?: number;
  max?: number;
  step?: number;
  choices?: Array<{ value: any; label: string }>;
  options?: Array<{ value: any; label: string } | string>;
  allowed_nodes?: string[];
  required?: boolean;
  placeholder?: string;
}

export interface SettingsSnapshot {
  state: string;
  revision: number | string;
  applied_revision?: number | string | null;
  reload_state?: 'ok' | 'reload_failed' | string;
  fields: SettingsField[];
}

export interface ModelRouteItem {
  task?: string;
  id?: string;
  path?: string;
  adapter?: string;
  model?: string;
  provider?: string;
  note?: string;
  state: string;
  fallback?: string;
  tier?: string;
  tierLabel?: string;
}

export interface ModelRouteGroup {
  plugin: string;
  name: string;
  active: boolean;
  routes: ModelRouteItem[];
}

export interface ModelRoutesSnapshot {
  state: string;
  defaults: ModelRouteItem[];
  groups: ModelRouteGroup[];
  providers: ModelRouteItem[];
  participation_diagnostic?: {
    status?: string;
    outcome?: string;
    // Legacy diagnostic field names returned by earlier hosts.
    decision?: string;
    model?: string;
    reason?: string;
    error_category?: string;
    final_decision?: string;
    final_model?: string;
    final_reason?: string;
    abort_error_category?: string;
    attempt_error_category?: string;
    elapsed_ms?: number;
    observed_at?: string | number;
    decision_calls?: number;
    fallback_calls?: number;
  };
}
