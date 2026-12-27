import type { PluginBridge } from '@shared/bridge';

// The dashboard iframe has an opaque origin. Only the authenticated host
// bridge can subscribe. Never broadcast identifiers or card data to tabs.
export function watchDeskRevocations(api: PluginBridge, changed: () => void) {
  const params = { watch: 'revocations' };
  let previous = '';
  let stopped = false;
  let channel = 0;
  let id = '';
  let retry: number | undefined;
  let delay = 1500;

  function observe(value: unknown) {
    if (typeof value !== 'string' || !/^[a-f0-9]{32}$/.test(value)) return false;
    const rotated = previous && previous !== value;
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
      if (stopped || attempt !== channel || !observe(result?.revocation)) return;
      if (!api.subscribeSSE || !api.unsubscribeSSE) { lost(); return; }
      const subscription = await api.subscribeSSE('page/events', {
        onMessage(event) {
          if (stopped || attempt !== channel) return;
          if (observe(event.parsed?.revocation)) delay = 1500;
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
      } else if (status !== 404) lost();
    }
  }

  function resume() {
    if (!document.hidden && !stopped) void connect();
  }

  document.addEventListener('visibilitychange', resume);
  window.addEventListener('pageshow', resume);
  void connect();
  return () => {
    stopped = true;
    document.removeEventListener('visibilitychange', resume);
    window.removeEventListener('pageshow', resume);
    disconnect();
  };
}
