import type { Component } from 'vue';
import {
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
import type { ScreenId } from '@shared/types';

export const SCREEN_ICONS: Record<ScreenId, Component> = {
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
};
