// The dashboard owns credentials. The iframe receives only a local generation.
const eventName = 'astrbot:session-changed';

function safeReadStorage(key) {
  try {
    return typeof localStorage !== 'undefined' ? localStorage.getItem(key) : null;
  } catch {
    return null;
  }
}

let currentAuthGeneration = 0;
let currentAuthenticated = Boolean(safeReadStorage('token'));
let currentAuthReason = 'init';

/** @returns {number} */
export function getAuthGeneration() {
  return currentAuthGeneration;
}

/**
 * @param {number} generation
 * @returns {boolean}
 */
export function isCurrentAuthGeneration(generation) {
  return generation === currentAuthGeneration;
}

function dispatchSessionBoundaryEvent(detail) {
  if (typeof window === 'undefined' || typeof window.dispatchEvent !== 'function') {
    return;
  }
  if (typeof CustomEvent === 'function') {
    window.dispatchEvent(new CustomEvent(eventName, { detail }));
  } else if (typeof Event === 'function') {
    const ev = new Event(eventName);
    try {
      ev.detail = detail;
    } catch {
      // Ignore non-writable detail in minimal environments.
    }
    window.dispatchEvent(ev);
  }
}

/**
 * Monotonically advance the tab auth generation and notify all observers,
 * even when localStorage is unavailable (e.g. SecurityError / disabled storage).
 *
 * @param {boolean} authenticated
 * @param {string} [reason]
 * @returns {number}
 */
export function advanceAuthSession(authenticated, reason = 'session-changed') {
  currentAuthGeneration += 1;
  currentAuthenticated = Boolean(authenticated);
  currentAuthReason = reason || 'session-changed';
  dispatchSessionBoundaryEvent({
    generation: currentAuthGeneration,
    authenticated: currentAuthenticated,
    reason: currentAuthReason,
  });
  return currentAuthGeneration;
}

export function notifySessionChanged() {
  dispatchSessionBoundaryEvent(null);
}

/**
 * @param {(authenticated: boolean, meta?: { generation: number, reason: string }) => void} change
 */
export function observeSession(change) {
  let user = safeReadStorage('user');
  let token = safeReadStorage('token');
  let seenGeneration = currentAuthGeneration;
  let disposed = false;

  const check = (event) => {
    if (disposed) return true;
    const nextUser = safeReadStorage('user');
    const nextToken = safeReadStorage('token');
    const detail = event && typeof event === 'object' ? event.detail : null;

    if (
      detail &&
      typeof detail.generation === 'number' &&
      detail.generation !== seenGeneration
    ) {
      seenGeneration = detail.generation;
      user = nextUser;
      token = nextToken;
      change(Boolean(detail.authenticated), {
        generation: seenGeneration,
        reason: typeof detail.reason === 'string' ? detail.reason : 'session-changed',
      });
      return false;
    }

    const storageChanged = user !== nextUser || token !== nextToken;
    const generationChanged = seenGeneration !== currentAuthGeneration;

    if (!storageChanged && !generationChanged) {
      return true;
    }

    if (storageChanged && !generationChanged) {
      currentAuthGeneration += 1;
      currentAuthenticated = Boolean(nextToken);
      currentAuthReason =
        event && event.type === 'storage' ? 'storage-event' : 'session-changed';
    }

    seenGeneration = currentAuthGeneration;
    user = nextUser;
    token = nextToken;
    const authenticated = storageChanged
      ? Boolean(nextToken)
      : Boolean(currentAuthenticated);
    change(authenticated, {
      generation: seenGeneration,
      reason: currentAuthReason,
    });
    return false;
  };

  const storage = (event) => {
    if (event.key === null || event.key === 'user' || event.key === 'token') {
      check(event);
    }
  };
  if (typeof window !== 'undefined') {
    window.addEventListener(eventName, check);
    window.addEventListener('storage', storage);
    window.addEventListener('pageshow', check);
  }
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', check);
  }
  return {
    check: () => check(null),
    dispose() {
      disposed = true;
      if (typeof window !== 'undefined') {
        window.removeEventListener(eventName, check);
        window.removeEventListener('storage', storage);
        window.removeEventListener('pageshow', check);
      }
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', check);
      }
      user = token = null;
    },
  };
}
