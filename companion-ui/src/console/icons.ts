import type { Component } from 'vue';
import {
  Cpu,
  LayoutGrid,
  LampDesk,
  Orbit,
  Activity,
  BookOpen,
  MessageSquareQuote,
  Database,
  Sticker,
  Sparkles,
  Palette,
  Clapperboard,
  SlidersHorizontal,
} from '@lucide/vue';
import type { NavTarget } from '@shared/nav';

export const SCREEN_ICONS: Record<NavTarget, Component> = {
  overview: LayoutGrid,
  'shared-desk': LampDesk,
  'subconscious-mri': Orbit,
  life: Activity,
  diaries: BookOpen,
  thoughts: MessageSquareQuote,
  memory: Database,
  'meme-library': Sticker,
  qzone: Sparkles,
  drawing: Palette,
  media: Clapperboard,
  groups: SlidersHorizontal,
  routing: Cpu,
};
