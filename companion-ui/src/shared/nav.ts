import type { AccentTone, ScreenId } from './types';

export type NavTarget = ScreenId | 'routing';

export interface NavItem {
  id: NavTarget;
  label: string;
  shortLabel: string;
  tag: string;
  desc: string;
  tone: AccentTone;
  group: 'core' | 'journal' | 'config';
  keycap?: string;
}

export const NAV_ITEMS: NavItem[] = [
  { id: 'overview', label: '观星台', shortLabel: '观星', tag: 'HOME', desc: '栖息主舞台、服务健康与实时遥测', tone: 'cobalt', group: 'core', keycap: '1' },
  { id: 'shared-desk', label: '共享书桌', shortLabel: '书桌', tag: 'DESK', desc: '便签、照片、时间胶囊与互动仪式', tone: 'amber', group: 'core', keycap: '2' },
  { id: 'subconscious-mri', label: '潜意识 MRI', shortLabel: 'MRI', tag: 'MRI', desc: '记忆星图、审美基因与缓存遥测', tone: 'cyan', group: 'core', keycap: '3' },
  { id: 'diaries', label: '猫猫日记', shortLabel: '日记', tag: 'DIARY', desc: '手札典籍 · 按日期阅读原版日记（Alt+4 切回手札典籍上次子页）', tone: 'violet', group: 'journal' },
  { id: 'thoughts', label: '内心独白', shortLabel: '独白', tag: 'MIND', desc: '手札典籍 · 筛选与搜索近期心声', tone: 'pink', group: 'journal' },
  { id: 'life', label: '自主生活', shortLabel: '生活', tag: 'LIFE', desc: '手札典籍 · 此刻状态与真实时间线', tone: 'emerald', group: 'journal' },
  { id: 'memory', label: '记忆与维护', shortLabel: '记忆', tag: 'MEM', desc: '机架中枢 · 自主设置、来源修订与索引体检（Alt+5 切回机架中枢上次子页）', tone: 'indigo', group: 'config' },
  { id: 'meme-library', label: '表情图库', shortLabel: '图库', tag: 'MEME', desc: '机架中枢 · 图包浏览、词条校订与语义作业', tone: 'rose', group: 'config' },
  { id: 'qzone', label: 'QQ 空间', shortLabel: '空间', tag: 'QZONE', desc: '机架中枢 · 草稿审校、发布模式与空间配置', tone: 'amber', group: 'config' },
  { id: 'drawing', label: '绘图节点', shortLabel: '绘图', tag: 'ART', desc: '机架中枢 · 普通画图与自拍模型及节点配置', tone: 'pink', group: 'config' },
  { id: 'media', label: '视频与语音', shortLabel: '音视', tag: 'MEDIA', desc: '机架中枢 · 视频抽帧、识图与语音合成模型', tone: 'cyan', group: 'config' },
  { id: 'groups', label: '群聊与工具', shortLabel: '群组', tag: 'GRP', desc: '机架中枢 · 打卡、点赞、戳一戳与解析开关', tone: 'slate', group: 'config' },
  { id: 'routing', label: '模型分工', shortLabel: '分工', tag: 'PATCH', desc: '机架中枢 · 跨模块任务路由与提供商配线架', tone: 'cyan', group: 'config' },
];

export const NAV_MAP = new Map<NavTarget, NavItem>(NAV_ITEMS.map((item) => [item.id, item]));

export const HASH_ALIASES: Record<string, { screen: NavTarget; subtab?: string }> = {
  'qzone-review': { screen: 'qzone', subtab: 'drafts' },
  'record-management': { screen: 'memory', subtab: 'maintenance' },
};
