export interface HeaderSlotTab {
  id: string;
  label: string;
  badge?: string | number;
}

export interface HeaderSlotAction {
  id: string;
  label: string;
  icon?: string;
}

export interface HeaderSlotSpec {
  active?: boolean;
  title?: string;
  tabs: HeaderSlotTab[];
  activeTab?: string;
  actions?: HeaderSlotAction[];
}

export interface PresencePayload {
  active?: boolean;
  text: string;
  tone?: 'ok' | 'warn' | 'idle';
  route?: string;
}

export interface HostCapabilities {
  headerSlot?: boolean;
  navigate?: boolean;
  presence?: boolean;
}

export type HeaderCommandHandler = (cmd: { kind: 'tab' | 'action'; id: string }) => void;

export interface PluginBridge {
  ready(): Promise<void>;
  getHostOrigin?(): string;
  apiGet<T = any>(path: string, params?: Record<string, any>): Promise<T>;
  apiPost<T = any>(path: string, body?: Record<string, any>): Promise<T>;
  subscribeSSE?(path: string, handlers: {
    onMessage(event: { parsed?: { revocation?: string; launcher_hidden?: boolean } }): void;
    onClose(): void;
    onError(): void;
  }, params?: Record<string, string>): Promise<string>;
  unsubscribeSSE?(id: string): Promise<unknown>;
  download?(path: string, params?: Record<string, any>): Promise<void>;
  onContext?(handler: (ctx: any) => void): () => void;
  setHeaderSlot?(spec: HeaderSlotSpec): void;
  onHeaderCommand?(handler: HeaderCommandHandler): () => void;
  navigateHost?(path: string, query?: Record<string, any>): void;
  updatePresence?(info: PresencePayload): void;
  setHostTheme?(theme: ThemePolarity): void;
  notifyCommandPalette?(open: boolean): void;
  forwardHostShortcut?(shortcut: 'commandPalette' | 'consoleDrawer'): void;
  onHostCapabilities?(handler: (caps: HostCapabilities) => void): () => void;
  isEmbedded?: boolean;
  hostHeaderSlot?: boolean;
}

declare global {
  interface Window {
    AstrBotPluginView?: PluginBridge;
    AstrBotPluginPage?: PluginBridge;
  }
}

const TIMEOUTS = {
  ready: 15_000,
  apiGet: 30_000,
  apiPost: 120_000,
  download: 90_000,
} as const;

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  return Promise.race([
    Promise.resolve(promise),
    new Promise<T>((_, reject) => {
      timer = setTimeout(() => {
        reject(new Error('请求超时，结果待核对，请稍后手动刷新确认'));
      }, ms);
    }),
  ]).finally(() => {
    if (timer) clearTimeout(timer);
  });
}

let cachedBridge: PluginBridge | null = null;
let cachedRaw: PluginBridge | null = null;

function isEmbeddedFrame(): boolean {
  try {
    return window.parent !== null && window.parent !== window &&
      new URLSearchParams(window.location.search).get('embed') === 'host';
  } catch {
    return false;
  }
}

function getAllowedHostOrigin(): string | null {
  try {
    const raw = window.AstrBotPluginView || window.AstrBotPluginPage;
    const origin = raw?.getHostOrigin?.() ?? new URL(window.location.href).origin;
    if (origin && origin !== 'null' && origin !== '*') {
      return origin;
    }
  } catch {
    // ignore restricted environments
  }
  return null;
}

function isAllowedHostOrigin(origin: string): boolean {
  const allowed = getAllowedHostOrigin();
  if (!allowed) return false;
  return origin === allowed;
}

function isSafeHostPath(path: string): boolean {
  return (
    typeof path === 'string' &&
    path.startsWith('/') &&
    !path.startsWith('//') &&
    !path.includes('\\')
  );
}

function postToHost(payload: Record<string, any>): boolean {
  if (!isEmbeddedFrame()) return false;
  const targetOrigin = getAllowedHostOrigin();
  if (!targetOrigin) return false;
  try {
    window.parent.postMessage(payload, targetOrigin);
    return true;
  } catch {
    return false;
  }
}

export function getBridge(): PluginBridge | null {
  const raw = window.AstrBotPluginView || window.AstrBotPluginPage || null;
  if (!raw) return null;
  if (cachedBridge && cachedRaw === raw) return cachedBridge;
  cachedRaw = raw;
  const embedded = isEmbeddedFrame();

  const setHeaderSlot = (spec: HeaderSlotSpec): void => {
    if (typeof raw.setHeaderSlot === 'function') {
      raw.setHeaderSlot(spec);
      return;
    }
    postToHost({ type: 'astrbot:host:headerSlot', ...spec });
  };

  const onHeaderCommand = (handler: HeaderCommandHandler): (() => void) => {
    if (typeof raw.onHeaderCommand === 'function') {
      return raw.onHeaderCommand(handler);
    }
    const listener = (event: MessageEvent) => {
      if (event.source !== window.parent || !isAllowedHostOrigin(event.origin)) return;
      const data = event.data;
      if (!data || data.type !== 'astrbot:plugin:headerCommand') return;
      if ((data.kind === 'tab' || data.kind === 'action') && typeof data.id === 'string') {
        handler({ kind: data.kind, id: data.id });
      }
    };
    window.addEventListener('message', listener);
    return () => window.removeEventListener('message', listener);
  };

  const navigateHost = (path: string, query?: Record<string, any>): void => {
    if (typeof raw.navigateHost === 'function') {
      raw.navigateHost(path, query);
      return;
    }
    if (!isSafeHostPath(path)) return;
    postToHost({ type: 'astrbot:host:navigate', path, query });
  };

  const updatePresence = (info: PresencePayload): void => {
    if (typeof raw.updatePresence === 'function') {
      raw.updatePresence(info);
      return;
    }
    postToHost({ type: 'astrbot:host:presence', ...info });
  };

  const setHostTheme = (theme: ThemePolarity): void => {
    if (theme !== 'dark' && theme !== 'light') return;
    if (typeof raw.setHostTheme === 'function') {
      raw.setHostTheme(theme);
      return;
    }
    postToHost({ type: 'astrbot:host:setTheme', theme });
  };

  const notifyCommandPalette = (open: boolean): void => {
    if (typeof raw.notifyCommandPalette === 'function') {
      raw.notifyCommandPalette(open);
      return;
    }
    postToHost({ type: 'astrbot:host:commandPalette', open: Boolean(open) });
  };

  const forwardHostShortcut = (shortcut: 'commandPalette' | 'consoleDrawer'): void => {
    if (typeof raw.forwardHostShortcut === 'function') {
      raw.forwardHostShortcut(shortcut);
      return;
    }
    postToHost({ type: 'astrbot:host:shortcut', shortcut });
  };

  const onHostCapabilities = (handler: (caps: HostCapabilities) => void): (() => void) => {
    if (typeof raw.onHostCapabilities === 'function') {
      return raw.onHostCapabilities(handler);
    }
    const listener = (event: MessageEvent) => {
      if (event.source !== window.parent || !isAllowedHostOrigin(event.origin)) return;
      const data = event.data;
      if (!data || data.type !== 'astrbot:plugin:hostCapabilities') return;
      handler({
        headerSlot: Boolean(data.headerSlot),
        navigate: Boolean(data.navigate),
        presence: Boolean(data.presence),
      });
    };
    window.addEventListener('message', listener);
    return () => window.removeEventListener('message', listener);
  };

  cachedBridge = {
    ready: () => withTimeout(raw.ready(), TIMEOUTS.ready),
    apiGet: <T = any>(path: string, params?: Record<string, any>) =>
      withTimeout(raw.apiGet<T>(path, params), TIMEOUTS.apiGet),
    apiPost: <T = any>(path: string, body?: Record<string, any>) =>
      withTimeout(raw.apiPost<T>(path, body), TIMEOUTS.apiPost),
    subscribeSSE: raw.subscribeSSE?.bind(raw),
    unsubscribeSSE: raw.unsubscribeSSE?.bind(raw),
    download: typeof raw.download === 'function'
      ? (path: string, params?: Record<string, any>) =>
          withTimeout(raw.download!(path, params), TIMEOUTS.download)
      : undefined,
    onContext: typeof raw.onContext === 'function'
      ? (handler: (ctx: any) => void) => raw.onContext!(handler)
      : undefined,
    setHeaderSlot,
    onHeaderCommand,
    navigateHost,
    updatePresence,
    setHostTheme,
    notifyCommandPalette,
    forwardHostShortcut,
    onHostCapabilities,
    isEmbedded: typeof raw.isEmbedded === 'boolean' ? raw.isEmbedded : embedded,
    get hostHeaderSlot() { return Boolean(raw.hostHeaderSlot); },
  };
  return cachedBridge;
}

export async function waitForBridge(timeoutMs = 3000): Promise<PluginBridge | null> {
  const immediate = getBridge();
  if (immediate) return immediate;
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 60));
    const found = getBridge();
    if (found) return found;
  }
  return null;
}

export function resetBridgeCache(): void {
  cachedBridge = null;
  cachedRaw = null;
}

export function isEditableKeyboardTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest('[contenteditable="true"], [contenteditable=""]'));
}

export function matchHostShellShortcut(
  event: KeyboardEvent,
): 'commandPalette' | 'consoleDrawer' | null {
  if (
    (event.ctrlKey || event.metaKey) &&
    !event.altKey &&
    !event.shiftKey &&
    event.key.toLowerCase() === 'k'
  ) {
    return 'commandPalette';
  }
  if (
    event.ctrlKey &&
    !event.metaKey &&
    !event.altKey &&
    !event.shiftKey &&
    (event.code === 'Backquote' || event.key === '`')
  ) {
    if (isEditableKeyboardTarget(event.target)) return null;
    return 'consoleDrawer';
  }
  return null;
}

export function sendHostShortcut(
  shortcut: 'commandPalette' | 'consoleDrawer',
  bridge?: PluginBridge | null,
): boolean {
  if (typeof bridge?.forwardHostShortcut === 'function') {
    bridge.forwardHostShortcut(shortcut);
    return true;
  }
  return postToHost({ type: 'astrbot:host:shortcut', shortcut });
}

export function safeExternalUrl(raw: string | undefined | null): string {
  if (!raw || typeof raw !== 'string') return '';
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > 2048) return '';
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    const origin = window.location.origin;
    if (!origin || origin === 'null') return '';
    try {
      parsed = new URL(trimmed, origin);
    } catch {
      return '';
    }
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return '';
  if (parsed.username || parsed.password) return '';
  return parsed.href.length <= 2048 ? parsed.href : '';
}

export function safeDataOrBlobImage(raw: string | undefined | null): string {
  if (!raw || typeof raw !== 'string') return '';
  const trimmed = raw.trim();
  if (/^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=\s]+$/i.test(trimmed)) return trimmed;
  if (trimmed.startsWith('blob:')) return trimmed;
  return '';
}

export type ThemePolarity = 'dark' | 'light';

import { changeTheme } from '../../../dashboard/src/utils/livingMotion';

const THEME_KEY = 'obsidian-deck:theme';

export function detectInitialTheme(): ThemePolarity {
  let embedded = false;
  try {
    const params = new URLSearchParams(window.location.search);
    const qTheme = (params.get('theme') || '').trim().toLowerCase();
    if (qTheme === 'light' || qTheme === 'dark') return qTheme;
    embedded = params.get('embed') === 'host';
  } catch {
    // ignore URL search restrictions
  }
  const attr = (
    document.documentElement.getAttribute('data-theme') ||
    document.documentElement.getAttribute('data-astrbot-theme') ||
    ''
  ).toLowerCase();
  if (embedded) {
    if (attr.includes('light')) return 'light';
    if (attr.includes('dark')) return 'dark';
  }
  try {
    const saved = window.localStorage.getItem(THEME_KEY);
    if (saved === 'dark' || saved === 'light') return saved;
  } catch {
    // ignore storage restrictions
  }
  if (attr.includes('light')) return 'light';
  if (attr.includes('dark')) return 'dark';
  try {
    if (window.matchMedia?.('(prefers-color-scheme: light)').matches) return 'light';
  } catch {
    // ignore matchMedia restrictions
  }
  return 'dark';
}

export function applyTheme(theme: ThemePolarity, persist = false): void {
  if (document.documentElement.getAttribute('data-theme') !== theme) {
    changeTheme(() => document.documentElement.setAttribute('data-theme', theme));
  }
  if (persist) {
    try {
      window.localStorage.setItem(THEME_KEY, theme);
    } catch {
      // ignore
    }
  }
}

export function formatClockNow(): string {
  return new Date().toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
}

export function formatRelativeTime(input: string | number | Date | undefined | null): string {
  if (input === null || input === undefined || input === '') return '';
  let date: Date;
  if (input instanceof Date) {
    date = input;
  } else if (typeof input === 'number') {
    date = new Date(input < 1e12 ? input * 1000 : input);
  } else {
    const trimmed = input.trim();
    if (/^\d+(?:\.\d+)?$/.test(trimmed)) {
      const n = Number(trimmed);
      date = new Date(n < 1e12 ? n * 1000 : n);
    } else {
      date = new Date(trimmed);
    }
  }
  if (Number.isNaN(date.getTime())) return '';
  const diffSec = Math.round((Date.now() - date.getTime()) / 1000);
  if (diffSec < 60 && diffSec >= -60) return '刚刚';
  if (diffSec >= 60 && diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
  if (diffSec >= 3600 && diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`;
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}
