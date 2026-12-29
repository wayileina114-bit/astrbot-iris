import {
  advanceAuthSession,
  getAuthGeneration,
  isCurrentAuthGeneration,
} from '../utils/sessionBoundary.js';
import {
  clearChatDraftsForScope,
  clearInMemoryChatDrafts,
  resolveChatDraftScope,
} from '../utils/chatDraftStorage.mjs';
import axios, {
  type AxiosError,
  type AxiosInstance,
  type InternalAxiosRequestConfig,
} from 'axios';

const AUTH_HEADER = 'Authorization';
const LOCALE_HEADER = 'Accept-Language';
const HOME_REDIRECTED_KEY = 'astrbot:home_redirected';

interface AuthTaggedAxiosConfig extends InternalAxiosRequestConfig {
  __astrbotAuthGen?: number;
  __astrbotSentToken?: string | null;
}

interface EphemeralAuthState {
  token: string | null;
  username: string | null;
}

let configured = false;
let originalFetch: typeof window.fetch | null = null;
const unauthorizedCleanupHandlers = new Set<() => void>();
let ephemeralAuth: EphemeralAuthState = { token: null, username: null };
let storageUnavailableFlag = false;

export function registerUnauthorizedCleanup(handler: () => void): () => void {
  unauthorizedCleanupHandlers.add(handler);
  return () => {
    unauthorizedCleanupHandlers.delete(handler);
  };
}

export function isAuthStorageUnavailable(): boolean {
  return storageUnavailableFlag;
}

export function setAuthSession(
  token: string,
  username: string,
): { storageUnavailable: boolean } {
  const normalizedToken = typeof token === 'string' ? token : '';
  const normalizedUser = typeof username === 'string' ? username : '';
  ephemeralAuth = {
    token: normalizedToken || null,
    username: normalizedUser || null,
  };

  let persisted = false;
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem('user', normalizedUser);
      localStorage.setItem('token', normalizedToken);
      persisted =
        localStorage.getItem('token') === normalizedToken &&
        localStorage.getItem('user') === normalizedUser;
    }
  } catch {
    persisted = false;
  }

  storageUnavailableFlag = Boolean(normalizedToken) && !persisted;
  return { storageUnavailable: storageUnavailableFlag };
}

export function clearAuthSessionStorage() {
  ephemeralAuth = { token: null, username: null };
  try {
    clearChatDraftsForScope(resolveChatDraftScope());
  } catch {
    // Storage availability must not prevent session cleanup.
  }
  try {
    clearInMemoryChatDrafts();
  } catch {
    // Ignore cleanup errors.
  }
  let storageCleared = true;
  try {
    if (typeof localStorage !== 'undefined') {
      [
        'user',
        'token',
        'change_pwd_hint',
        'md5_pwd_hint',
        'password_upgrade_required',
        'data_last_tab',
      ].forEach((key) => localStorage.removeItem(key));
      for (let index = localStorage.length - 1; index >= 0; index--) {
        const key = localStorage.key(index);
        if (key?.startsWith('chat.sessionProvider.')) {
          localStorage.removeItem(key);
        }
      }
      if (localStorage.getItem('token') || localStorage.getItem('user')) {
        storageCleared = false;
      }
    }
  } catch {
    // Read-only or blocked storage must keep ephemeral mode active so stale
    // undeletable tokens cannot resurrect after logout or trigger redirect loops.
    storageCleared = false;
  }
  storageUnavailableFlag = !storageCleared;
  try {
    sessionStorage.removeItem(HOME_REDIRECTED_KEY);
  } catch {
    // Ignore sessionStorage restrictions.
  }
}

export const httpClient = axios;
export const apiV1Client = axios.create({ baseURL: '/api/v1' });

export function getToken(): string | null {
  if (storageUnavailableFlag) {
    return ephemeralAuth.token;
  }
  try {
    if (typeof localStorage !== 'undefined') {
      return localStorage.getItem('token');
    }
    return ephemeralAuth.token;
  } catch {
    storageUnavailableFlag = true;
    return ephemeralAuth.token;
  }
}

export function getStoredUsername(): string | null {
  if (storageUnavailableFlag) {
    return ephemeralAuth.username;
  }
  try {
    if (typeof localStorage !== 'undefined') {
      return localStorage.getItem('user');
    }
    return ephemeralAuth.username;
  } catch {
    storageUnavailableFlag = true;
    return ephemeralAuth.username;
  }
}

function getLocale(): string | null {
  try {
    return localStorage.getItem('astrbot-locale');
  } catch {
    return null;
  }
}

function setAxiosHeader(
  headers: InternalAxiosRequestConfig['headers'],
  key: string,
  value: string,
) {
  if (typeof headers.set === 'function') {
    headers.set(key, value);
    return;
  }
  headers[key] = value;
}

function attachAxiosHeaders(config: InternalAxiosRequestConfig) {
  // Dashboard credentials must not be attached to third-party requests.
  try {
    const requestUrl = new URL(axios.getUri(config), window.location.href);
    if (requestUrl.origin !== window.location.origin) return config;
  } catch {
    return config;
  }

  const tagged = config as AuthTaggedAxiosConfig;
  tagged.__astrbotAuthGen = getAuthGeneration();

  const token = getToken();
  tagged.__astrbotSentToken = token;
  if (token) {
    setAxiosHeader(config.headers, AUTH_HEADER, `Bearer ${token}`);
  }

  const locale = getLocale();
  if (locale) {
    setAxiosHeader(config.headers, LOCALE_HEADER, locale);
  }

  return config;
}

function normalizeAxiosError(error: AxiosError) {
  if (error.response?.status === 401) {
    let requestPath = '';
    try {
      const url = error.config?.url || '';
      const baseURL = error.config?.baseURL;
      const resolvedUrl =
        url && baseURL && !/^([a-z][a-z\d+\-.]*:)?\/\//i.test(url)
          ? `${baseURL.replace(/\/+$/, '')}/${url.replace(/^\/+/, '')}`
          : url;
      const requestUrl = new URL(resolvedUrl || '/', window.location.origin);
      if (requestUrl.origin === window.location.origin) {
        requestPath = requestUrl.pathname;
      }
    } catch {
      requestPath = '';
    }

    const isAuthChallenge =
      [
        '/api/auth/login',
        '/api/auth/setup',
        '/api/auth/setup-status',
        '/api/v1/auth/login',
        '/api/v1/auth/setup',
        '/api/v1/auth/setup-status',
      ].includes(requestPath) ||
      Boolean(
        (
          error.response.data as
            | { data?: { totp_required?: boolean } }
            | undefined
        )?.data?.totp_required,
      );

    if (requestPath.startsWith('/api/') && !isAuthChallenge) {
      const tagged = error.config as AuthTaggedAxiosConfig | undefined;
      // A late 401 from a previous auth generation must not disturb a newer
      // session or re-trigger cleanup after logout (even when current === null).
      if (
        typeof tagged?.__astrbotAuthGen === 'number' &&
        !isCurrentAuthGeneration(tagged.__astrbotAuthGen)
      ) {
        return Promise.reject(error);
      }
      const headers = error.config?.headers;
      const sent =
        headers && typeof headers.get === 'function'
          ? headers.get(AUTH_HEADER)
          : headers?.[AUTH_HEADER] ?? headers?.[AUTH_HEADER.toLowerCase()];
      const current = getToken();
      if (current && sent !== `Bearer ${current}`) return Promise.reject(error);
      if (!current && !tagged?.__astrbotSentToken && !sent) {
        return Promise.reject(error);
      }
      clearAuthSessionStorage();
      for (const cleanup of Array.from(unauthorizedCleanupHandlers)) {
        try {
          cleanup();
        } catch {
          // Ignore individual cleanup errors.
        }
      }
      advanceAuthSession(false, 'http-401');

      if (!window.location.hash.startsWith('#/auth/login')) {
        window.location.hash = '/auth/login';
      }
    }
  }

  if (error.response?.status === 429) {
    const data = error.response.data as { message?: string } | undefined;
    if (data?.message) {
      return Promise.reject(data.message);
    }
  }
  return Promise.reject(error);
}

function installAxiosInterceptors(instance: AxiosInstance) {
  instance.interceptors.request.use(attachAxiosHeaders);
  instance.interceptors.response.use((response) => response, normalizeAxiosError);
}

export function fetchWithAuth(input: RequestInfo | URL, init?: RequestInit) {
  const fetchImpl = originalFetch ?? window.fetch.bind(window);
  // The global fetch wrapper also handles public, cross-origin resources.
  try {
    const requestUrl = new URL(
      input instanceof Request ? input.url : input,
      window.location.href,
    );
    if (requestUrl.origin !== window.location.origin) {
      return fetchImpl(input, init);
    }
  } catch {
    return fetchImpl(input, init);
  }

  const token = getToken();
  const locale = getLocale();

  if (!token && !locale) {
    return fetchImpl(input, init);
  }

  const requestHeaders =
    typeof input !== 'string' && 'headers' in input
      ? (input as Request).headers
      : undefined;
  const headers = new Headers(init?.headers || requestHeaders);

  if (token && !headers.has(AUTH_HEADER)) {
    headers.set(AUTH_HEADER, `Bearer ${token}`);
  }
  if (locale && !headers.has(LOCALE_HEADER)) {
    headers.set(LOCALE_HEADER, locale);
  }

  return fetchImpl(input, { ...init, headers });
}

export function setupHttpClient() {
  if (configured) {
    return;
  }

  installAxiosInterceptors(axios);
  installAxiosInterceptors(apiV1Client);

  originalFetch = window.fetch.bind(window);
  window.fetch = fetchWithAuth;

  configured = true;
}
