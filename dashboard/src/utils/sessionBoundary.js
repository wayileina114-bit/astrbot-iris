// The dashboard owns credentials. The iframe receives only a local generation.
const eventName = 'astrbot:session-changed';

export function notifySessionChanged() {
  window.dispatchEvent(new Event(eventName));
}

/** @param {(authenticated: boolean) => void} change */
export function observeSession(change) {
  let user = localStorage.getItem('user');
  let token = localStorage.getItem('token');
  const check = () => {
    const nextUser = localStorage.getItem('user');
    const nextToken = localStorage.getItem('token');
    if (user === nextUser && token === nextToken) return true;
    user = nextUser;
    token = nextToken;
    change(Boolean(token));
    return false;
  };
  const storage = (event) => {
    if (event.key === null || event.key === 'user' || event.key === 'token') check();
  };
  window.addEventListener(eventName, check);
  window.addEventListener('storage', storage);
  document.addEventListener('visibilitychange', check);
  window.addEventListener('pageshow', check);
  return {
    check,
    dispose() {
      window.removeEventListener(eventName, check);
      window.removeEventListener('storage', storage);
      document.removeEventListener('visibilitychange', check);
      window.removeEventListener('pageshow', check);
      user = token = null;
    },
  };
}
