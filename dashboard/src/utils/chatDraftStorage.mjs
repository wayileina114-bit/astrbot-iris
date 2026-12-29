export const CHAT_DRAFT_STORAGE_PREFIX = "astrbot.chat.draft.";
const SCOPED_DRAFT_PREFIX = `${CHAT_DRAFT_STORAGE_PREFIX}scope:`;

// Volatile fallback when storage is unavailable or no trusted authenticated scope exists.
const memoryDrafts = new Map();

function isStorageLike(value) {
  return (
    value != null &&
    typeof value === "object" &&
    typeof value.getItem === "function" &&
    typeof value.setItem === "function" &&
    typeof value.removeItem === "function"
  );
}

function resolveOptions(storageOrOptions) {
  if (isStorageLike(storageOrOptions)) {
    return {
      storage: storageOrOptions,
      scope: undefined,
      origin: undefined,
      authGeneration: undefined,
    };
  }
  if (storageOrOptions && typeof storageOrOptions === "object") {
    return {
      storage: storageOrOptions.storage,
      scope: storageOrOptions.scope,
      origin: storageOrOptions.origin,
      authGeneration:
        typeof storageOrOptions.authGeneration === "number"
          ? storageOrOptions.authGeneration
          : undefined,
    };
  }
  return {
    storage: undefined,
    scope: undefined,
    origin: undefined,
    authGeneration: undefined,
  };
}

function getStorage(explicitStorage) {
  if (explicitStorage !== undefined) return explicitStorage;
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

function getOrigin(explicitOrigin) {
  if (typeof explicitOrigin === "string") return explicitOrigin.trim();
  try {
    const origin = globalThis.location?.origin;
    return typeof origin === "string" && origin !== "null" ? origin.trim() : "";
  } catch {
    return "";
  }
}

/**
 * Derive a stable, non-credential scope identifier for the active authenticated account/instance.
 * Never embeds raw tokens or passwords. Returns null when unauthenticated or storage is unavailable.
 *
 * @param {Storage | { storage?: Storage | null, origin?: string, authGeneration?: number }} [storageOrOptions]
 * @returns {string | null}
 */
export function resolveChatDraftScope(storageOrOptions) {
  const opts = resolveOptions(storageOrOptions);
  try {
    const target = getStorage(opts.storage);
    if (!target) return null;
    const token = target.getItem("token");
    const user = target.getItem("user");
    const normalizedUser = typeof user === "string" ? user.trim() : "";
    if (!token || !normalizedUser) return null;
    const origin = getOrigin(opts.origin);
    return origin ? `${origin}::${normalizedUser}` : normalizedUser;
  } catch {
    return null;
  }
}

function buildScopedKey(scope, sessionId) {
  const safeScope = encodeURIComponent(scope);
  const safeSession = encodeURIComponent(sessionId || "new");
  return `${SCOPED_DRAFT_PREFIX}${safeScope}.${safeSession}`;
}

function buildMemoryKey(scope, sessionId, authGeneration) {
  const baseScope = scope || "ephemeral";
  const genSuffix =
    typeof authGeneration === "number" ? `#g${authGeneration}` : "";
  return `${baseScope}${genSuffix}\0${sessionId || "new"}`;
}

export function clearInMemoryChatDrafts(scope, authGeneration) {
  if (!scope && typeof authGeneration !== "number") {
    memoryDrafts.clear();
    return;
  }
  const genSuffix =
    typeof authGeneration === "number" ? `#g${authGeneration}` : "";
  const prefix = scope
    ? `${scope}${genSuffix}\0`
    : genSuffix
      ? `${genSuffix}\0`
      : "";
  for (const key of Array.from(memoryDrafts.keys())) {
    if (scope ? key.startsWith(prefix) : key.includes(prefix)) {
      memoryDrafts.delete(key);
    }
  }
}

/**
 * Remove persisted chat drafts belonging strictly to a specific scope (and clear volatile drafts).
 * Never wipes unrelated browser storage keys.
 *
 * @param {string | null | undefined} scope
 * @param {Storage | null} [storage]
 */
export function clearChatDraftsForScope(scope, storage) {
  clearInMemoryChatDrafts(scope || undefined);
  if (!scope) return;
  try {
    const target = getStorage(storage);
    if (!target) return;
    const scopePrefix = `${SCOPED_DRAFT_PREFIX}${encodeURIComponent(scope)}.`;
    for (let index = target.length - 1; index >= 0; index--) {
      const key = target.key(index);
      if (key && key.startsWith(scopePrefix)) {
        target.removeItem(key);
      }
    }
  } catch {
    // Storage availability must not prevent logout or account switch cleanup.
  }
}

/**
 * Read the text draft for a session or the new-conversation composer.
 * Legacy un-scoped keys are never read or reassigned to another user.
 *
 * @param {string} sessionId The active session ID, or an empty string for a new conversation.
 * @param {Storage | { storage?: Storage | null, scope?: string | null, origin?: string, authGeneration?: number }} [storageOrOptions]
 * @returns {string} The stored draft, or an empty string when unavailable.
 */
export function readChatDraft(sessionId, storageOrOptions) {
  const opts = resolveOptions(storageOrOptions);
  const target = getStorage(opts.storage);
  const scope =
    opts.scope !== undefined
      ? opts.scope
      : resolveChatDraftScope({ storage: target, origin: opts.origin });

  if (!scope) {
    return memoryDrafts.get(buildMemoryKey(null, sessionId, opts.authGeneration)) || "";
  }

  try {
    if (target) {
      return target.getItem(buildScopedKey(scope, sessionId)) || "";
    }
  } catch {
    // Fall back to in-memory-only storage below.
  }
  return memoryDrafts.get(buildMemoryKey(scope, sessionId, opts.authGeneration)) || "";
}

/**
 * Persist or remove the text draft for a session or new conversation.
 * Falls back to in-memory-only when storage is unavailable or no trusted scope exists.
 *
 * @param {string} sessionId The active session ID, or an empty string for a new conversation.
 * @param {string} draft The draft text to persist.
 * @param {Storage | { storage?: Storage | null, scope?: string | null, origin?: string, authGeneration?: number }} [storageOrOptions]
 * @returns {void}
 */
export function writeChatDraft(sessionId, draft, storageOrOptions) {
  const opts = resolveOptions(storageOrOptions);
  const target = getStorage(opts.storage);
  const scope =
    opts.scope !== undefined
      ? opts.scope
      : resolveChatDraftScope({ storage: target, origin: opts.origin });

  if (!scope) {
    const memKey = buildMemoryKey(null, sessionId, opts.authGeneration);
    if (draft) {
      memoryDrafts.set(memKey, draft);
    } else {
      memoryDrafts.delete(memKey);
    }
    return;
  }

  const key = buildScopedKey(scope, sessionId);
  try {
    if (target) {
      if (draft) {
        target.setItem(key, draft);
      } else {
        target.removeItem(key);
      }
      memoryDrafts.delete(buildMemoryKey(scope, sessionId, opts.authGeneration));
      return;
    }
  } catch {
    // Draft persistence falls back to in-memory-only without throwing.
  }
  const memKey = buildMemoryKey(scope, sessionId, opts.authGeneration);
  if (draft) {
    memoryDrafts.set(memKey, draft);
  } else {
    memoryDrafts.delete(memKey);
  }
}

/**
 * Migrate a draft from a temporary scope (e.g. "" / "new") to a newly created sessionId
 * ONLY when authGeneration, scope, and optional expected text still match.
 *
 * @param {string} fromSessionId
 * @param {string} toSessionId
 * @param {{ storage?: Storage | null, scope?: string | null, origin?: string, authGeneration?: number, expectedScope?: string | null, expectedText?: string, isCurrentAuthGeneration?: (gen: number) => boolean }} [options]
 * @returns {{ migrated: boolean, reason?: string }}
 */
export function migrateChatDraft(fromSessionId, toSessionId, options = {}) {
  if (!toSessionId) {
    return { migrated: false, reason: "missing-target" };
  }
  const opts = resolveOptions(options);
  if (
    typeof options?.isCurrentAuthGeneration === "function" &&
    typeof opts.authGeneration === "number" &&
    !options.isCurrentAuthGeneration(opts.authGeneration)
  ) {
    return { migrated: false, reason: "auth-changed" };
  }
  const target = getStorage(opts.storage);
  const liveScope = resolveChatDraftScope({ storage: target, origin: opts.origin });
  if (options?.expectedScope !== undefined && liveScope !== options.expectedScope) {
    return { migrated: false, reason: "scope-changed" };
  }
  const effectiveOpts = { ...opts, scope: opts.scope !== undefined ? opts.scope : liveScope };
  const sourceDraft = readChatDraft(fromSessionId, effectiveOpts);
  if (options?.expectedText !== undefined && sourceDraft !== options.expectedText) {
    return { migrated: false, reason: "draft-modified" };
  }
  if (sourceDraft) {
    writeChatDraft(toSessionId, sourceDraft, effectiveOpts);
  }
  writeChatDraft(fromSessionId, "", effectiveOpts);
  return { migrated: true };
}

/**
 * Clear a session's stored draft ONLY if it still matches expectedText (or no expectedText is given)
 * and the auth generation/scope still match.
 *
 * @param {string} sessionId
 * @param {string} expectedText
 * @param {{ storage?: Storage | null, scope?: string | null, origin?: string, authGeneration?: number, isCurrentAuthGeneration?: (gen: number) => boolean }} [options]
 * @returns {boolean}
 */
export function clearChatDraftIfMatches(sessionId, expectedText, options = {}) {
  const opts = resolveOptions(options);
  if (
    typeof options?.isCurrentAuthGeneration === "function" &&
    typeof opts.authGeneration === "number" &&
    !options.isCurrentAuthGeneration(opts.authGeneration)
  ) {
    return false;
  }
  const current = readChatDraft(sessionId, opts);
  if (expectedText !== undefined && current !== expectedText) {
    return false;
  }
  writeChatDraft(sessionId, "", opts);
  return true;
}
