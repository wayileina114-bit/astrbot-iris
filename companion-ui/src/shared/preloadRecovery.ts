const PRELOAD_RELOAD_WINDOW_MS = 15_000;
const BANNER_ID = 'iris-preload-recovery-banner';

interface ReloadState {
  key: string;
  ts: number;
  count: number;
}

function readWindowNameState(key: string): { ok: boolean; state: ReloadState | null } {
  try {
    const raw = window.name;
    if (!raw) return { ok: true, state: null };
    const parsed = JSON.parse(raw);
    const rec = parsed?.__irisPreloadReload;
    if (
      rec &&
      typeof rec === 'object' &&
      rec.key === key &&
      typeof rec.ts === 'number' &&
      Number.isFinite(rec.ts) &&
      typeof rec.count === 'number' &&
      Number.isFinite(rec.count)
    ) {
      return { ok: true, state: { key: rec.key, ts: rec.ts, count: rec.count } };
    }
    return { ok: true, state: null };
  } catch {
    return { ok: true, state: null };
  }
}

function writeWindowNameState(state: ReloadState): boolean {
  try {
    let base: Record<string, any> = {};
    if (window.name && window.name.trim().startsWith('{')) {
      try {
        const parsed = JSON.parse(window.name);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          base = parsed;
        }
      } catch {
        base = {};
      }
    }
    base.__irisPreloadReload = state;
    const encoded = JSON.stringify(base);
    window.name = encoded;
    return window.name === encoded;
  } catch {
    return false;
  }
}

function readReloadState(key: string): { available: boolean; state: ReloadState | null; channel: 'session' | 'window_name' | 'none' } {
  try {
    const raw = window.sessionStorage.getItem(key);
    if (!raw) return { available: true, state: null, channel: 'session' };
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object' && typeof parsed.ts === 'number') {
        return {
          available: true,
          state: { key, ts: parsed.ts, count: Number(parsed.count || 1) },
          channel: 'session',
        };
      }
    } catch {
      const num = Number(raw);
      if (Number.isFinite(num) && num > 0) {
        return { available: true, state: { key, ts: num, count: 1 }, channel: 'session' };
      }
    }
    return { available: true, state: null, channel: 'session' };
  } catch {
    // Opaque-origin sandboxed iframe (no allow-same-origin): fall back to window.name
    try {
      const wn = readWindowNameState(key);
      return { available: wn.ok, state: wn.state, channel: 'window_name' };
    } catch {
      return { available: false, state: null, channel: 'none' };
    }
  }
}

function persistReloadState(channel: 'session' | 'window_name', state: ReloadState): boolean {
  if (channel === 'session') {
    try {
      window.sessionStorage.setItem(state.key, JSON.stringify(state));
      return true;
    } catch {
      return writeWindowNameState(state);
    }
  }
  return writeWindowNameState(state);
}

function hasUnsavedDraft(): boolean {
  try {
    return Boolean((window as any).__irisHasUnsavedDraft);
  } catch {
    return false;
  }
}

function notifyParentPreloadError(entry: 'companion' | 'routing'): void {
  try {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage({ type: 'iris:preload-error', entry }, '*');
    }
  } catch {
    // ignore postMessage restrictions
  }
}

export function announceBuildMeta(entry: 'companion' | 'routing', buildId: string): void {
  try {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage({ type: 'iris:build-meta', entry, buildId }, '*');
    }
  } catch {
    // ignore postMessage restrictions
  }
}

function showInlineRecoveryBanner(): void {
  if (typeof document === 'undefined' || !document.body) return;
  let banner = document.getElementById(BANNER_ID);
  if (banner) return;

  banner = document.createElement('div');
  banner.id = BANNER_ID;
  banner.className = 'iris-preload-recovery-banner';
  banner.setAttribute('role', 'alert');
  banner.setAttribute('aria-live', 'assertive');
  banner.style.cssText = [
    'position:fixed',
    'top:12px',
    'left:50%',
    'transform:translateX(-50%)',
    'z-index:2147483647',
    'max-width:min(520px,calc(100vw - 24px))',
    'display:flex',
    'align-items:center',
    'gap:12px',
    'padding:10px 14px',
    'border-radius:10px',
    'border:1px solid rgba(245,165,36,0.55)',
    'background:rgba(20,24,34,0.96)',
    'color:#F4F6FA',
    'font:500 13px/1.45 system-ui,-apple-system,sans-serif',
    'box-shadow:0 12px 32px rgba(0,0,0,0.42)',
  ].join(';');

  const msg = document.createElement('span');
  msg.textContent = '资源已更新或加载失败，点击刷新恢复';

  const btn = document.createElement('button');
  btn.type = 'button';
  btn.textContent = '刷新页面';
  btn.style.cssText = [
    'flex:0 0 auto',
    'padding:5px 12px',
    'border-radius:7px',
    'border:1px solid rgba(245,165,36,0.65)',
    'background:#F5A524',
    'color:#11151E',
    'font:600 12px/1.2 system-ui,-apple-system,sans-serif',
    'cursor:pointer',
  ].join(';');
  btn.addEventListener('click', () => {
    window.location.reload();
  });

  banner.append(msg, btn);
  document.body.appendChild(banner);
}

export function installPreloadErrorRecovery(entry: 'companion' | 'routing'): void {
  const key = entry === 'companion'
    ? 'astrbot:companion-console-preload-reload'
    : 'astrbot:companion-routing-preload-reload';

  window.addEventListener('vite:preloadError', (event) => {
    event.preventDefault();
    const now = Date.now();
    const current = readReloadState(key);

    const recentReload = Boolean(
      current.state &&
      now - current.state.ts >= 0 &&
      now - current.state.ts < PRELOAD_RELOAD_WINDOW_MS,
    );

    if (!current.available || current.channel === 'none' || recentReload || hasUnsavedDraft()) {
      notifyParentPreloadError(entry);
      showInlineRecoveryBanner();
      return;
    }

    const persisted = persistReloadState(current.channel, {
      key,
      ts: now,
      count: (current.state?.count ?? 0) + 1,
    });
    if (!persisted) {
      notifyParentPreloadError(entry);
      showInlineRecoveryBanner();
      return;
    }
    window.location.reload();
  });
}
