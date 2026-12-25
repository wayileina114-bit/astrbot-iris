import { markRaw, type Component } from 'vue';
import {
  BookSearch,
  Bot,
  Box,
  Clock3,
  Database,
  Hand,
  Heart,
  MessageSquare,
  PencilRuler,
  Puzzle,
  SlidersHorizontal,
  Workflow,
} from '@lucide/vue';

export interface menu {
  header?: string;
  headerFallback?: string;
  isRawHeader?: boolean;
  value?: string;
  title?: string;
  icon?: string | Component;
  logo?: string | null;
  to?: string;
  divider?: boolean;
  chip?: string;
  chipColor?: string;
  chipVariant?: string;
  chipIcon?: string;
  children?: menu[];
  disabled?: boolean;
  type?: string;
  subCaption?: string;
  isRawTitle?: boolean;
  collapsible?: boolean;
  pluginInfo?: {
    id: string;
    displayName?: string;
    author?: string | null;
    version?: string;
  };
  groupToggle?: boolean;
}

export const COMPANION_GROUP_KEY = 'core.navigation.groups.companion';
export const SOUL_GROUP_KEY = 'core.navigation.groups.soul';
export const ENGINE_GROUP_KEY = 'core.navigation.groups.engine';
export const SYSTEM_GROUP_KEY = 'core.navigation.groups.system';
export const EXTENSION_GROUP_KEY = SOUL_GROUP_KEY;

// 注意：这个文件包含 i18n 键值（新增分组同时提供 headerFallback 以兼容未同步的语言包）
// 在组件中使用时通过 t() / headerFallback 进行翻译
const sidebarItem: menu[] = [
  {
    header: COMPANION_GROUP_KEY,
    headerFallback: '伴生与对话',
  },
  {
    title: 'core.navigation.welcome',
    icon: markRaw(Hand),
    to: '/welcome',
  },
  {
    title: 'core.navigation.chat',
    icon: markRaw(MessageSquare),
    to: '/chat',
  },
  {
    title: 'core.navigation.platforms',
    icon: markRaw(Bot),
    to: '/platforms',
  },
  {
    title: 'core.navigation.sessionManagement',
    icon: markRaw(PencilRuler),
    to: '/session-management',
  },
  {
    header: EXTENSION_GROUP_KEY,
    headerFallback: '灵魂与能力',
    collapsible: true,
    groupToggle: true,
  },
  {
    title: 'core.navigation.persona',
    icon: markRaw(Heart),
    to: '/persona',
  },
  {
    title: 'core.navigation.knowledgeBase',
    icon: markRaw(BookSearch),
    to: '/knowledge-base',
  },
  {
    title: 'core.navigation.cron',
    icon: markRaw(Clock3),
    to: '/cron',
  },
  {
    title: 'core.navigation.subagent',
    icon: markRaw(Workflow),
    to: '/subagent',
  },
  {
    title: 'core.navigation.extension',
    icon: markRaw(Puzzle),
    to: '/extension',
  },
  {
    header: ENGINE_GROUP_KEY,
    headerFallback: '引擎与运维',
    collapsible: true,
  },
  {
    title: 'core.navigation.providers',
    icon: markRaw(Box),
    to: '/providers',
  },
  {
    title: 'core.navigation.config',
    icon: markRaw(SlidersHorizontal),
    to: '/config',
  },
  {
    title: 'core.navigation.data',
    icon: markRaw(Database),
    to: '/data',
  },
];

export default sidebarItem;
