import type { PluginBridge } from '@shared/bridge';

// The dashboard iframe has an opaque origin. Only the authenticated host
// bridge can subscribe. Never broadcast identifiers or card data to tabs.
export function watchDeskRevocations(
  api: PluginBridge,
  changed: () => void,
  onLauncherHidden: (hidden: boolean) => void,
  onVerified: () => void,
) {
  const params: Record<string, string> = { watch: 'revocations' };
  const ancestors = location.ancestorOrigins;
  const desktop = ancestors?.length === 2 && ancestors[0] === location.origin &&
    /^https?:\/\/tauri\.localhost$/.test(ancestors[1]);
  if (desktop) params.launcher = '1';
  let previous = '';
  let stopped = false;
  let channel = 0;
  let id = '';
  let retry: number | undefined;
  let delay = 1500;
  let verifying = 0;
  let markerVersion = 0;

  function observe(value: unknown) {
    if (typeof value !== 'string' || !/^[a-f0-9]{32}$/.test(value)) return false;
    const rotated = previous && previous !== value;
    if (value !== previous) markerVersion++;
    previous = value;
    if (rotated) changed();
    return true;
  }

  function disconnect() {
    channel++;
    if (id) void api.unsubscribeSSE?.(id).catch(() => {});
    id = '';
    window.clearTimeout(retry);
  }

  async function connect() {
    disconnect();
    const attempt = channel;
    function lost() {
      if (stopped || attempt !== channel) return;
      disconnect();
      retry = window.setTimeout(connect, delay);
      delay = Math.min(delay * 2, 15000);
    }
    try {
      const result = await api.apiGet('page/live-revision', params);
      if (stopped || attempt !== channel) return;
      if (!observe(result?.revocation)) { lost(); return; }
      onVerified();
      if (!api.subscribeSSE || !api.unsubscribeSSE) { lost(); return; }
      const subscription = await api.subscribeSSE('page/events', {
        onMessage(event) {
          if (stopped || attempt !== channel) return;
          if (observe(event.parsed?.revocation)) {
            delay = 1500;
            const hidden = event.parsed?.launcher_hidden;
            if (desktop && typeof hidden === 'boolean') onLauncherHidden(hidden);
          }
        },
        onClose: lost,
        onError: lost,
      }, params);
      if (stopped || attempt !== channel) {
        void api.unsubscribeSSE(subscription).catch(() => {});
      } else id = subscription;
    } catch (error) {
      if (stopped || attempt !== channel) return;
      const status = (error as { status?: number })?.status;
      if (status === 401 || status === 403 || status === 409) {
        document.dispatchEvent(new CustomEvent('iris:session-reset'));
      } else lost();
    }
  }

  // A queued visibility packet is not proof that the current scope still
  // matches. Keep the stream open while validating a native-only wake, with
  // a bounded retry cap so rapid revocation rotation cannot recurse forever.
  const MAX_VERIFY_WAKE_RETRIES = 4;
  async function verifyWake(retriesLeft = MAX_VERIFY_WAKE_RETRIES) {
    const attempt = ++verifying;
    const version = markerVersion;
    const stream = channel;
    try {
      const result = await api.apiGet('page/live-revision', params);
      if (stopped || attempt !== verifying || stream !== channel) return;
      if (version !== markerVersion) {
        if (retriesLeft > 0) {
          void verifyWake(retriesLeft - 1);
        } else {
          void connect();
        }
        return;
      }
      if (!observe(result?.revocation)) {
        void connect();
        return;
      }
      onVerified();
    } catch (error) {
      if (stopped || attempt !== verifying || stream !== channel) return;
      if ([401, 403, 409].includes((error as { status?: number })?.status ?? 0)) {
        document.dispatchEvent(new CustomEvent('iris:session-reset'));
      } else void connect();
    }
  }

  function resume() {
    if (!document.hidden && !stopped) void connect();
  }

  function restored(event: PageTransitionEvent) {
    // Initial pageshow can race the first subscription. Only a BFCache
    // restore needs a new channel in the absence of a visibility change.
    if (event.persisted) resume();
  }

  document.addEventListener('visibilitychange', resume);
  window.addEventListener('pageshow', restored);
  void connect();
  function stop() {
    stopped = true;
    document.removeEventListener('visibilitychange', resume);
    window.removeEventListener('pageshow', restored);
    disconnect();
  }
  return { stop, verifyWake, cancelWake: () => { verifying++; } };
}
