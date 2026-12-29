import { EventSourcePolyfill } from "event-source-polyfill";
import {
  getStoredUsername as getHttpStoredUsername,
  getToken as getHttpToken,
} from "../api/http";
import {
  getAuthGeneration as defaultGetAuthGeneration,
  observeSession as defaultObserveSession,
} from "./sessionBoundary.js";

export interface LiveLogOpenMeta {
  alreadyOpen?: boolean;
  reconnected?: boolean;
  lastEventId: string | null;
}

export interface LiveLogMessageEvent {
  data: string;
  lastEventId: string;
  serverEpoch?: string | null;
  epochChanged?: boolean;
}

export function extractLogEventEpoch(
  lastEventId?: string | null,
  data?: string,
): string | null {
  if (typeof lastEventId === "string" && lastEventId.includes(":")) {
    const prefix = lastEventId.slice(0, lastEventId.indexOf(":")).trim();
    if (prefix) return prefix;
  }
  if (typeof data === "string" && data.includes("epoch")) {
    try {
      const parsed = JSON.parse(data);
      if (
        parsed &&
        parsed.epoch !== undefined &&
        parsed.epoch !== null &&
        String(parsed.epoch).trim() !== ""
      ) {
        return String(parsed.epoch).trim();
      }
    } catch {
      // Ignore non-JSON payloads
    }
  }
  return null;
}

export interface LiveLogSubscriber {
  onOpen?: (meta: LiveLogOpenMeta) => void;
  onMessage?: (event: LiveLogMessageEvent) => void;
  onError?: (err: unknown) => void;
}

export interface LiveLogSubscription {
  close: () => void;
  getLastEventId: () => string | null;
}

export interface SessionObserverHandle {
  check: () => boolean;
  dispose: () => void;
}

export interface LiveLogHubOptions {
  EventSourceCtor?: new (
    url: string,
    init?: Record<string, unknown>,
  ) => EventSourceLike;
  getToken?: () => string;
  getUser?: () => string;
  getAuthGeneration?: () => number;
  isHidden?: () => boolean;
  addVisibilityListener?: (cb: () => void) => () => void;
  observeSession?: (
    cb: (authenticated: boolean) => void,
  ) => SessionObserverHandle;
  scheduleTimer?: (cb: () => void, ms: number) => ReturnType<typeof setTimeout>;
  cancelTimer?: (id: ReturnType<typeof setTimeout>) => void;
  maxRetryAttempts?: number;
  baseRetryDelay?: number;
  maxRetryDelay?: number;
  heartbeatTimeout?: number;
}

export interface EventSourceLike {
  onopen: ((ev?: unknown) => void) | null;
  onmessage: ((ev: { data: string; lastEventId?: string }) => void) | null;
  onerror: ((ev: unknown) => void) | null;
  close: () => void;
}

interface SessionChannel {
  key: string;
  url: string;
  user: string;
  token: string;
  authGeneration: number;
  epoch: number;
  invalidated: boolean;
  authRejected: boolean;
  subscribers: Set<LiveLogSubscriber>;
  source: EventSourceLike | null;
  isOpen: boolean;
  hasOpenedOnce: boolean;
  lastEventId: string | null;
  serverEpoch: string | null;
  retryTimer: ReturnType<typeof setTimeout> | null;
  retryAttempts: number;
}

export function createLiveLogHub(options: LiveLogHubOptions = {}) {
  const EventSourceCtor =
    options.EventSourceCtor ??
    (EventSourcePolyfill as unknown as new (
      url: string,
      init?: Record<string, unknown>,
    ) => EventSourceLike);
  const getToken =
    options.getToken ??
    (() => {
      try {
        return (typeof getHttpToken === "function" ? getHttpToken() : null) || "";
      } catch {
        return "";
      }
    });
  const getUser =
    options.getUser ??
    (() => {
      try {
        return (
          (typeof getHttpStoredUsername === "function"
            ? getHttpStoredUsername()
            : null) || ""
        );
      } catch {
        return "";
      }
    });
  const getAuthGeneration =
    options.getAuthGeneration ??
    (typeof defaultGetAuthGeneration === "function"
      ? defaultGetAuthGeneration
      : () => 0);
  const isHidden =
    options.isHidden ??
    (() => typeof document !== "undefined" && Boolean(document.hidden));
  const scheduleTimer =
    options.scheduleTimer ??
    ((cb: () => void, ms: number) => setTimeout(cb, ms));
  const cancelTimer =
    options.cancelTimer ??
    ((id: ReturnType<typeof setTimeout>) => clearTimeout(id));
  const observeSessionFn =
    options.observeSession ??
    (typeof window !== "undefined" ? defaultObserveSession : undefined);
  const maxRetryAttempts = options.maxRetryAttempts ?? 10;
  const baseRetryDelay = options.baseRetryDelay ?? 1000;
  const maxRetryDelay = options.maxRetryDelay ?? 30000;
  const heartbeatTimeout = options.heartbeatTimeout ?? 300000;

  const channels = new Map<string, SessionChannel>();
  // Hub-level auth rejection memory keyed by (authGeneration, endpointKey) so
  // unmounting/closing the last subscriber does not forget 401/403 under the
  // same authGeneration.
  const rejectedEndpoints = new Map<string, boolean>();
  let removeVisibilityListener: (() => void) | null = null;
  let sessionObserver: SessionObserverHandle | null = null;
  let sessionEpoch = 0;
  let trackedAuthGeneration = getAuthGeneration();
  let trackedIdentity = `${getUser()}\0${getToken()}`;

  function currentIdentity() {
    return `${getUser()}\0${getToken()}`;
  }

  function rejectionKey(
    authGen: number,
    url: string,
    user: string,
    token: string,
  ) {
    return `${authGen}\0${url}\0${user}\0${token}`;
  }

  function invalidateChannel(ch: SessionChannel) {
    ch.invalidated = true;
    ch.lastEventId = null;
    ch.serverEpoch = null;
    ch.hasOpenedOnce = false;
    ch.retryAttempts = 0;
    disconnectChannel(ch);
    channels.delete(ch.key);
  }

  function invalidateAllChannelsForIdentityChange() {
    sessionEpoch += 1;
    trackedAuthGeneration = getAuthGeneration();
    trackedIdentity = currentIdentity();
    rejectedEndpoints.clear();
    for (const ch of Array.from(channels.values())) {
      invalidateChannel(ch);
    }
    teardownHooksIfIdle();
  }

  function syncIdentityIfChanged() {
    const next = currentIdentity();
    const nextAuthGen = getAuthGeneration();
    if (next !== trackedIdentity || nextAuthGen !== trackedAuthGeneration) {
      invalidateAllChannelsForIdentityChange();
      return true;
    }
    return false;
  }

  function retryAuth(url?: string) {
    if (!url) {
      rejectedEndpoints.clear();
    } else {
      for (const key of Array.from(rejectedEndpoints.keys())) {
        const parts = key.split("\0");
        if (parts[1] === url) {
          rejectedEndpoints.delete(key);
        }
      }
    }
    for (const ch of channels.values()) {
      if (url && ch.url !== url) continue;
      ch.authRejected = false;
      ch.retryAttempts = 0;
      if (
        !ch.invalidated &&
        ch.subscribers.size > 0 &&
        !ch.source &&
        !ch.retryTimer &&
        !isHidden()
      ) {
        connectChannel(ch);
      }
    }
  }

  function ensureHooks() {
    if (!sessionObserver && observeSessionFn) {
      sessionObserver = observeSessionFn(() => {
        invalidateAllChannelsForIdentityChange();
      });
    }
    if (removeVisibilityListener) return;
    const onVisibilityChange = () => {
      sessionObserver?.check();
      if (syncIdentityIfChanged()) return;
      if (isHidden()) {
        for (const ch of channels.values()) {
          disconnectChannel(ch);
        }
      } else {
        const liveToken = getToken();
        const liveUser = getUser();
        for (const ch of Array.from(channels.values())) {
          if (
            ch.invalidated ||
            ch.epoch !== sessionEpoch ||
            ch.token !== liveToken ||
            ch.user !== liveUser
          ) {
            invalidateChannel(ch);
            continue;
          }
          if (ch.authRejected || !liveToken) {
            continue;
          }
          if (ch.subscribers.size > 0 && !ch.source) {
            connectChannel(ch);
          }
        }
        teardownHooksIfIdle();
      }
    };
    if (options.addVisibilityListener) {
      removeVisibilityListener = options.addVisibilityListener(onVisibilityChange);
    } else if (
      typeof document !== "undefined" &&
      typeof document.addEventListener === "function"
    ) {
      document.addEventListener("visibilitychange", onVisibilityChange);
      removeVisibilityListener = () => {
        document.removeEventListener("visibilitychange", onVisibilityChange);
      };
    }
  }

  function teardownHooksIfIdle() {
    if (channels.size === 0) {
      if (removeVisibilityListener) {
        removeVisibilityListener();
        removeVisibilityListener = null;
      }
      if (sessionObserver) {
        sessionObserver.dispose();
        sessionObserver = null;
      }
    }
  }

  function disconnectChannel(ch: SessionChannel) {
    if (ch.retryTimer !== null) {
      cancelTimer(ch.retryTimer);
      ch.retryTimer = null;
    }
    const src = ch.source;
    ch.source = null;
    ch.isOpen = false;
    if (src) {
      src.onopen = null;
      src.onmessage = null;
      src.onerror = null;
      try {
        src.close();
      } catch {
        // Ignore close errors during teardown.
      }
    }
  }

  function isChannelActive(ch: SessionChannel, src?: EventSourceLike) {
    if (ch.invalidated || ch.epoch !== sessionEpoch || ch.subscribers.size === 0) {
      return false;
    }
    if (ch.token !== getToken() || ch.user !== getUser()) {
      return false;
    }
    if (src && ch.source !== src) return false;
    return true;
  }

  function connectChannel(ch: SessionChannel) {
    if (
      ch.invalidated ||
      ch.authRejected ||
      !ch.token ||
      ch.epoch !== sessionEpoch ||
      ch.subscribers.size === 0 ||
      isHidden()
    ) {
      return;
    }
    if (ch.token !== getToken() || ch.user !== getUser()) {
      invalidateChannel(ch);
      teardownHooksIfIdle();
      return;
    }
    disconnectChannel(ch);

    const headers: Record<string, string> = {
      Authorization: ch.token ? `Bearer ${ch.token}` : "",
    };
    if (ch.lastEventId) {
      headers["Last-Event-ID"] = ch.lastEventId;
    }

    const src = new EventSourceCtor(ch.url, {
      headers,
      heartbeatTimeout,
      withCredentials: true,
    });
    ch.source = src;

    src.onopen = () => {
      if (!isChannelActive(ch, src)) {
        try {
          src.close();
        } catch {
          // ignore
        }
        return;
      }
      const reconnected = ch.hasOpenedOnce || ch.retryAttempts > 0;
      ch.isOpen = true;
      ch.hasOpenedOnce = true;
      ch.retryAttempts = 0;
      for (const sub of Array.from(ch.subscribers)) {
        if (!isChannelActive(ch, src)) break;
        try {
          sub.onOpen?.({
            alreadyOpen: false,
            reconnected,
            lastEventId: ch.lastEventId,
          });
        } catch (err) {
          console.error("Live log subscriber onOpen error:", err);
        }
      }
    };

    src.onmessage = (event) => {
      if (!isChannelActive(ch, src)) {
        try {
          src.close();
        } catch {
          // ignore
        }
        return;
      }
      const incomingEpoch = extractLogEventEpoch(event.lastEventId, event.data);
      let epochChanged = false;
      if (incomingEpoch !== null) {
        if (ch.serverEpoch !== null && ch.serverEpoch !== incomingEpoch) {
          epochChanged = true;
          // Backend restarted: discard stale lastEventId from the previous epoch.
          ch.lastEventId = null;
        }
        ch.serverEpoch = incomingEpoch;
      }
      if (event.lastEventId) {
        ch.lastEventId = event.lastEventId;
      }
      const msg: LiveLogMessageEvent = {
        data: event.data,
        lastEventId: event.lastEventId || "",
        serverEpoch: incomingEpoch ?? ch.serverEpoch,
        epochChanged,
      };
      for (const sub of Array.from(ch.subscribers)) {
        if (!isChannelActive(ch, src)) break;
        try {
          sub.onMessage?.(msg);
        } catch (err) {
          console.error("Live log subscriber onMessage error:", err);
        }
      }
    };

    src.onerror = (err) => {
      if (ch.source !== src) return;
      const wasActive = isChannelActive(ch, src);
      disconnectChannel(ch);
      if (!wasActive) return;

      const status = (err as { status?: number })?.status;
      if (status === 401 || status === 403) {
        ch.authRejected = true;
        ch.lastEventId = null;
        rejectedEndpoints.set(
          rejectionKey(ch.authGeneration, ch.url, ch.user, ch.token),
          true,
        );
      }

      for (const sub of Array.from(ch.subscribers)) {
        if (ch.invalidated || ch.epoch !== sessionEpoch) break;
        try {
          sub.onError?.(err);
        } catch (subErr) {
          console.error("Live log subscriber onError error:", subErr);
        }
      }

      if (
        ch.invalidated ||
        ch.authRejected ||
        ch.epoch !== sessionEpoch ||
        ch.subscribers.size === 0 ||
        isHidden()
      ) {
        return;
      }
      if (ch.retryAttempts >= maxRetryAttempts) {
        return;
      }
      const delay = Math.min(
        baseRetryDelay * Math.pow(2, ch.retryAttempts),
        maxRetryDelay,
      );
      ch.retryAttempts += 1;
      const retryEpoch = ch.epoch;
      ch.retryTimer = scheduleTimer(() => {
        ch.retryTimer = null;
        if (
          !ch.invalidated &&
          !ch.authRejected &&
          ch.epoch === sessionEpoch &&
          retryEpoch === sessionEpoch &&
          ch.subscribers.size > 0 &&
          !isHidden()
        ) {
          connectChannel(ch);
        }
      }, delay);
    };
  }

  function subscribe(
    url: string,
    subscriber: LiveLogSubscriber,
  ): LiveLogSubscription {
    sessionObserver?.check();
    syncIdentityIfChanged();

    const token = getToken();
    const user = getUser();
    const authGen = getAuthGeneration();
    const key = `${url}\0${user}\0${token}`;

    // Close ALL channels belonging to a stale identity even if old subscribers remain mounted.
    for (const existingChannel of Array.from(channels.values())) {
      if (
        existingChannel.token !== token ||
        existingChannel.user !== user ||
        existingChannel.authGeneration !== authGen
      ) {
        invalidateChannel(existingChannel);
      }
    }

    const alreadyRejected = rejectedEndpoints.has(
      rejectionKey(authGen, url, user, token),
    );
    let ch = channels.get(key);
    if (!ch || ch.invalidated) {
      ch = {
        key,
        url,
        user,
        token,
        authGeneration: authGen,
        epoch: sessionEpoch,
        invalidated: false,
        authRejected: alreadyRejected,
        subscribers: new Set(),
        source: null,
        isOpen: false,
        hasOpenedOnce: false,
        lastEventId: null,
        serverEpoch: null,
        retryTimer: null,
        retryAttempts: 0,
      };
      channels.set(key, ch);
    } else if (alreadyRejected) {
      ch.authRejected = true;
    }

    let closed = false;
    const subscribedChannel = ch;
    const subscribedEpoch = ch.epoch;
    subscribedChannel.subscribers.add(subscriber);
    ensureHooks();

    if (subscribedChannel.isOpen) {
      const lastEventId = subscribedChannel.lastEventId;
      queueMicrotask(() => {
        if (
          !closed &&
          !subscribedChannel.invalidated &&
          subscribedChannel.epoch === sessionEpoch &&
          subscribedEpoch === sessionEpoch &&
          subscribedChannel.subscribers.has(subscriber)
        ) {
          subscriber.onOpen?.({
            alreadyOpen: true,
            reconnected: false,
            lastEventId,
          });
        }
      });
    } else if (
      !subscribedChannel.source &&
      !subscribedChannel.retryTimer &&
      !subscribedChannel.authRejected &&
      !isHidden()
    ) {
      connectChannel(subscribedChannel);
    }

    return {
      close() {
        if (closed) return;
        closed = true;
        subscribedChannel.subscribers.delete(subscriber);
        if (subscribedChannel.subscribers.size === 0) {
          invalidateChannel(subscribedChannel);
          teardownHooksIfIdle();
        }
      },
      getLastEventId() {
        if (subscribedChannel.invalidated || subscribedChannel.epoch !== sessionEpoch) {
          return null;
        }
        return subscribedChannel.lastEventId;
      },
    };
  }

  function getActiveChannelCount() {
    return channels.size;
  }

  function getSubscriberCount(url?: string) {
    let total = 0;
    for (const ch of channels.values()) {
      if (!url || ch.url === url) total += ch.subscribers.size;
    }
    return total;
  }

  return {
    subscribe,
    retryAuth,
    getActiveChannelCount,
    getSubscriberCount,
    resetForIdentityChange: invalidateAllChannelsForIdentityChange,
  };
}

const defaultLiveLogHub = createLiveLogHub();

export function subscribeLiveLogStream(
  url: string,
  subscriber: LiveLogSubscriber,
): LiveLogSubscription {
  return defaultLiveLogHub.subscribe(url, subscriber);
}

export function retryLiveLogAuth(url?: string): void {
  defaultLiveLogHub.retryAuth(url);
}
