export const CHUNK_RELOAD_PREFIX = 'astrbot:chunk-reload:';
export const CHUNK_RELOAD_WINDOW_MS = 15_000;
export const CHUNK_RELOAD_FAILED_EVENT = 'astrbot:chunk-load-failed';

const WINDOW_NAME_PREFIX = 'ASTRBOT_CHUNK_GUARD:';
const RECOVERY_BANNER_ID = 'astrbot-chunk-recovery-banner';

export interface ChunkReloadEnv {
  sessionStorage?: Storage | null;
  windowObj?: {
    name?: string;
    location?: { hash: string; reload: () => void };
    dispatchEvent?: (event: Event) => boolean;
  } | null;
  documentObj?: Document | null;
  now?: () => number;
}

export interface ChunkReloadDecision {
  shouldReload: boolean;
  throttled: boolean;
  mechanism: 'sessionStorage' | 'windowName' | 'none';
}

export function isDynamicChunkLoadError(error: unknown): boolean {
  const message =
    error instanceof Error
      ? `${error.name} ${error.message}`
      : String(error || '');
  return /Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically imported module|Unable to preload CSS|ChunkLoadError|Loading chunk \d+ failed/i.test(
    message,
  );
}

function resolveEnv(env?: ChunkReloadEnv) {
  const windowObj =
    env && 'windowObj' in env
      ? env.windowObj
      : typeof window !== 'undefined'
        ? window
        : null;
  let storage: Storage | null = null;
  if (env && 'sessionStorage' in env) {
    storage = env.sessionStorage ?? null;
  } else {
    try {
      storage = typeof sessionStorage !== 'undefined' ? sessionStorage : null;
    } catch {
      storage = null;
    }
  }
  const documentObj =
    env && 'documentObj' in env
      ? env.documentObj
      : typeof document !== 'undefined'
        ? document
        : null;
  const now = env?.now ?? (() => Date.now());
  return { sessionStorage: storage, windowObj, documentObj, now };
}

function readWindowNameMap(
  windowObj: ChunkReloadEnv['windowObj'],
): { usable: boolean; data: Record<string, number> } {
  if (!windowObj) return { usable: false, data: {} };
  try {
    const raw = windowObj.name;
    if (typeof raw !== 'string') return { usable: false, data: {} };
    if (!raw) return { usable: true, data: {} };
    if (!raw.startsWith(WINDOW_NAME_PREFIX)) {
      // Do not overwrite unrelated window.name data owned by the host/app.
      return { usable: false, data: {} };
    }
    const parsed = JSON.parse(raw.slice(WINDOW_NAME_PREFIX.length));
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { usable: true, data: {} };
    }
    return { usable: true, data: parsed as Record<string, number> };
  } catch {
    return { usable: false, data: {} };
  }
}

function writeWindowNameMap(
  windowObj: ChunkReloadEnv['windowObj'],
  data: Record<string, number>,
): boolean {
  if (!windowObj) return false;
  try {
    const keys = Object.keys(data);
    const serialized = keys.length
      ? `${WINDOW_NAME_PREFIX}${JSON.stringify(data)}`
      : '';
    windowObj.name = serialized;
    return windowObj.name === serialized;
  } catch {
    return false;
  }
}

export function tryRecordChunkReload(
  guardKey: string,
  windowMs = CHUNK_RELOAD_WINDOW_MS,
  env?: ChunkReloadEnv,
): ChunkReloadDecision {
  const { sessionStorage: storage, windowObj, now } = resolveEnv(env);
  const currentTs = now();

  // Tier 1: sessionStorage with readback verification
  if (storage) {
    try {
      const lastTs = Number(storage.getItem(guardKey) || '0');
      if (
        Number.isFinite(lastTs) &&
        lastTs > 0 &&
        currentTs - lastTs < windowMs
      ) {
        return {
          shouldReload: false,
          throttled: true,
          mechanism: 'sessionStorage',
        };
      }
      const encoded = String(currentTs);
      storage.setItem(guardKey, encoded);
      if (storage.getItem(guardKey) === encoded) {
        return {
          shouldReload: true,
          throttled: false,
          mechanism: 'sessionStorage',
        };
      }
    } catch {
      // Fall through to window.name fallback
    }
  }

  // Tier 2: window.name JSON fallback (persists across same-tab reloads even when storage is blocked)
  const wn = readWindowNameMap(windowObj);
  if (wn.usable) {
    const lastTs = Number(wn.data[guardKey] || 0);
    if (
      Number.isFinite(lastTs) &&
      lastTs > 0 &&
      currentTs - lastTs < windowMs
    ) {
      return { shouldReload: false, throttled: true, mechanism: 'windowName' };
    }
    const nextData: Record<string, number> = {};
    for (const [key, ts] of Object.entries(wn.data)) {
      if (typeof ts === 'number' && currentTs - ts < windowMs * 4) {
        nextData[key] = ts;
      }
    }
    nextData[guardKey] = currentTs;
    if (writeWindowNameMap(windowObj, nextData)) {
      return { shouldReload: true, throttled: false, mechanism: 'windowName' };
    }
  }

  // Tier 3: Neither storage nor window.name works — NEVER unconditionally reload!
  return { shouldReload: false, throttled: true, mechanism: 'none' };
}

export function clearChunkReloadGuard(
  guardKey: string,
  env?: ChunkReloadEnv,
): void {
  const { sessionStorage: storage, windowObj, documentObj } = resolveEnv(env);
  if (storage) {
    try {
      storage.removeItem(guardKey);
    } catch {
      // ignore storage errors
    }
  }
  const wn = readWindowNameMap(windowObj);
  if (wn.usable && guardKey in wn.data) {
    delete wn.data[guardKey];
    writeWindowNameMap(windowObj, wn.data);
  }
  try {
    documentObj?.getElementById?.(RECOVERY_BANNER_ID)?.remove();
  } catch {
    // ignore DOM cleanup errors
  }
}

export function showChunkRecoveryBanner(
  targetPath: string,
  env?: ChunkReloadEnv,
): void {
  const { windowObj, documentObj } = resolveEnv(env);
  if (!documentObj?.body || typeof documentObj.createElement !== 'function') {
    return;
  }
  if (documentObj.getElementById(RECOVERY_BANNER_ID)) {
    return;
  }

  const banner = documentObj.createElement('div');
  banner.id = RECOVERY_BANNER_ID;
  banner.setAttribute('role', 'alert');
  banner.setAttribute('aria-live', 'assertive');
  banner.style.cssText = [
    'position:fixed',
    'bottom:36px',
    'right:20px',
    'z-index:2147483000',
    'max-width:420px',
    'display:flex',
    'align-items:center',
    'gap:12px',
    'padding:12px 14px',
    'border-radius:10px',
    'background:#161b26',
    'color:#e8eaf0',
    'border:1px solid rgba(200,210,255,0.22)',
    'box-shadow:0 12px 32px rgba(0,0,0,0.45)',
    'font:13px/1.45 system-ui,-apple-system,sans-serif',
  ].join(';');

  const text = documentObj.createElement('span');
  text.textContent =
    'A page asset failed to load (the app may have been updated). Reload manually to retry.';
  text.style.flex = '1';

  const reloadBtn = documentObj.createElement('button');
  reloadBtn.type = 'button';
  reloadBtn.textContent = 'Reload';
  reloadBtn.style.cssText =
    'padding:6px 12px;border:0;border-radius:7px;background:#4856c8;color:#fff;font:600 12px/1 system-ui,sans-serif;cursor:pointer;white-space:nowrap;';
  reloadBtn.onclick = () => {
    try {
      windowObj?.location?.reload();
    } catch {
      // ignore
    }
  };

  const dismissBtn = documentObj.createElement('button');
  dismissBtn.type = 'button';
  dismissBtn.textContent = '×';
  dismissBtn.setAttribute('aria-label', 'Dismiss');
  dismissBtn.style.cssText =
    'padding:4px 8px;border:0;border-radius:6px;background:transparent;color:#a4adbf;font:16px/1 system-ui,sans-serif;cursor:pointer;';
  dismissBtn.onclick = () => {
    banner.remove();
  };

  banner.dataset.targetPath = targetPath;
  banner.appendChild(text);
  banner.appendChild(reloadBtn);
  banner.appendChild(dismissBtn);
  documentObj.body.appendChild(banner);
}

export function handleDynamicChunkLoadError(
  error: unknown,
  targetPath: string,
  env?: ChunkReloadEnv,
): { handled: boolean; reloaded: boolean; mechanism?: ChunkReloadDecision['mechanism'] } {
  if (!isDynamicChunkLoadError(error)) {
    return { handled: false, reloaded: false };
  }
  const { windowObj } = resolveEnv(env);
  const guardKey = `${CHUNK_RELOAD_PREFIX}${targetPath}`;
  const decision = tryRecordChunkReload(guardKey, CHUNK_RELOAD_WINDOW_MS, env);

  if (!decision.shouldReload) {
    if (windowObj?.dispatchEvent && typeof CustomEvent === 'function') {
      windowObj.dispatchEvent(
        new CustomEvent(CHUNK_RELOAD_FAILED_EVENT, {
          detail: { targetPath, error, mechanism: decision.mechanism },
        }),
      );
    }
    showChunkRecoveryBanner(targetPath, env);
    return { handled: true, reloaded: false, mechanism: decision.mechanism };
  }

  const nextHash = `#${targetPath.startsWith('/') ? targetPath : `/${targetPath}`}`;
  if (windowObj?.location && windowObj.location.hash !== nextHash) {
    windowObj.location.hash = nextHash;
  }
  windowObj?.location?.reload();
  return { handled: true, reloaded: true, mechanism: decision.mechanism };
}
