import { defineStore } from 'pinia';
import { advanceAuthSession } from '@/utils/sessionBoundary';
import { router } from '@/router';
import {
  authApi,
  pluginApi,
  providerApi,
  systemConfigApi,
  UPGRADE_RECOVERY_EVENT,
  UPGRADE_RECOVERY_TOKEN_KEY,
  type ApiEnvelope,
  type VersionData,
} from '@/api/v1';
import {
  clearAuthSessionStorage,
  getToken,
  httpClient,
  isAuthStorageUnavailable,
  registerUnauthorizedCleanup,
  setAuthSession,
} from '@/api/http';
import {
  pluginSidebarState,
  resetPluginSidebarState,
} from '@/composables/usePluginSidebarItems';
import { useProviderModelSelection } from '@/composables/useProviderModelSelection';

const DEFAULT_HOME_KEY = 'astrbot:default_home';
const HOME_REDIRECTED_KEY = 'astrbot:home_redirected';

export function isSafeReturnUrl(raw: unknown): raw is string {
  if (typeof raw !== 'string') return false;
  const rawReturnUrl = raw.trim();
  return (
    rawReturnUrl.startsWith('/') &&
    !rawReturnUrl.startsWith('//') &&
    !rawReturnUrl.startsWith('/\\') &&
    !rawReturnUrl.startsWith('/auth/login') &&
    !rawReturnUrl.startsWith('/auth/setup')
  );
}

/**
 * Bare root landing paths ('/' and '/welcome' with no query/hash) are default
 * entry points rather than explicit deep links, so post-login landing should
 * continue evaluating default-home and onboarding priority instead of
 * double-redirecting through WelcomePage.
 */
export function isDeepLinkReturnUrl(raw: unknown): raw is string {
  if (!isSafeReturnUrl(raw)) return false;
  const trimmed = raw.trim();
  return trimmed !== '/' && trimmed !== '/welcome';
}

async function resolveEnabledDefaultHomeRoute(): Promise<string | null> {
  try {
    if (localStorage.getItem(DEFAULT_HOME_KEY) !== 'companion') return null;
  } catch {
    return null;
  }
  const pickCompanion = (list: any[]) => {
    const entry = list.find(
      (item) =>
        item?.name === 'astrbot_plugin_cat_companion' &&
        item?.activated &&
        Array.isArray(item?.pages) &&
        item.pages.length > 0,
    );
    if (!entry) return null;
    const page = entry.pages.includes('companion') ? 'companion' : entry.pages[0];
    return `/plugin-view/${encodeURIComponent(entry.name)}/${encodeURIComponent(page)}`;
  };
  let target = pickCompanion(pluginSidebarState.plugins);
  if (!target && pluginSidebarState.plugins.length === 0) {
    try {
      const res = await pluginApi.list();
      if (res.data?.status === 'ok' && Array.isArray(res.data.data)) {
        pluginSidebarState.plugins = res.data.data;
        target = pickCompanion(res.data.data);
      }
    } catch {
      return null;
    }
  }
  return target;
}

export const useAuthStore = defineStore("auth", {
  state: () => ({
    // @ts-ignore
    username: '',
    returnUrl: null as string | null,
    storageUnavailable: isAuthStorageUnavailable(),
  }),
  actions: {
    async finishAuthenticatedSession(data: any): Promise<void> {
      this.username = data.username;
      resetPluginSidebarState();
      try {
        sessionStorage.removeItem(HOME_REDIRECTED_KEY);
      } catch {
        // ignore storage limits
      }
      const { storageUnavailable } = setAuthSession(
        String(data.token || ''),
        String(this.username || ''),
      );
      this.storageUnavailable = storageUnavailable;
      advanceAuthSession(Boolean(data.token), 'login');
      const passwordUpgradeRequired = !!data?.password_upgrade_required;
      const md5PwdHint = !!data?.md5_pwd_hint;
      const passwordWarning =
        !!data?.change_pwd_hint ||
        (md5PwdHint && !passwordUpgradeRequired);
      try {
        if (passwordWarning) {
          localStorage.setItem('change_pwd_hint', 'true');
          if (md5PwdHint && !passwordUpgradeRequired) {
            localStorage.setItem('md5_pwd_hint', 'true');
          } else {
            localStorage.removeItem('md5_pwd_hint');
          }
        } else {
          localStorage.removeItem('change_pwd_hint');
          localStorage.removeItem('md5_pwd_hint');
        }
        if (passwordUpgradeRequired) {
          localStorage.setItem('password_upgrade_required', 'true');
        } else {
          localStorage.removeItem('password_upgrade_required');
        }
      } catch {
        // ignore storage limits
      }

      // Landing priority (§2.8): auth/setup -> valid safe deep-link returnUrl -> enabled & available default home -> fallback
      if (passwordWarning) {
        router.push('/auth/setup');
        return;
      }
      const landing = await this.resolvePostAuthLandingRoute();
      router.push(landing);
    },
    async resolvePostAuthLandingRoute(): Promise<string> {
      const rawReturnUrl = typeof this.returnUrl === 'string' ? this.returnUrl.trim() : '';
      this.returnUrl = null;
      if (isDeepLinkReturnUrl(rawReturnUrl)) {
        const resolved = router.resolve(rawReturnUrl);
        if (resolved.matched.length > 0) {
          return rawReturnUrl;
        }
      }
      const defaultHome = await resolveEnabledDefaultHomeRoute();
      if (defaultHome) {
        try {
          sessionStorage.setItem(HOME_REDIRECTED_KEY, '1');
        } catch {
          // ignore storage limits
        }
        return defaultHome;
      }
      const onboardingCompleted = await this.checkOnboardingCompleted();
      return onboardingCompleted ? '/dashboard/default' : '/welcome';
    },
    async login(
      username: string,
      password: string,
      code?: string,
      trustDeviceToken = false,
    ): Promise<'totp_required' | 'upgrade_recovery_required' | void> {
      try {
        const res = await authApi.login({
          username,
          password,
          code,
          trust_device_flag: trustDeviceToken,
        });

        if (res.data.status === 'error') {
          return Promise.reject(res.data.message);
        }

        const legacyToken = String(res.data.data?.token || '');
        if (res.legacyFallback && legacyToken) {
          const versionRes = await httpClient.get<ApiEnvelope<VersionData>>(
            '/api/stat/version',
            {
              headers: {
                Authorization: `Bearer ${legacyToken}`,
              },
              validateStatus: () => true,
            },
          );
          const versionData = versionRes.data?.data || {};
          const coreVersion = String(versionData.version || '')
            .trim()
            .replace(/^v/i, '');
          const dashboardVersion = String(versionData.dashboard_version || '')
            .trim()
            .replace(/^v/i, '');
          if (
            versionRes.status < 400 &&
            coreVersion &&
            dashboardVersion &&
            coreVersion !== dashboardVersion
          ) {
            try {
              sessionStorage.setItem(UPGRADE_RECOVERY_TOKEN_KEY, legacyToken);
            } catch {
              // ignore storage limits
            }
            window.dispatchEvent(
              new CustomEvent(UPGRADE_RECOVERY_EVENT, {
                detail: {
                  version: versionData.version,
                  dashboard_version: versionData.dashboard_version,
                  blocking: true,
                },
              }),
            );
            return 'upgrade_recovery_required';
          }
        }

        await this.finishAuthenticatedSession(res.data.data);
      } catch (error: any) {
        if (error?.response?.status === 401 && error.response?.data?.data?.totp_required) {
          return 'totp_required';
        }
        return Promise.reject(error?.response?.data?.message || error);
      }
    },
    async setup(
      username: string,
      password: string,
      confirmPassword: string,
    ): Promise<void> {
      try {
        const res = await authApi.setup({
          username,
          password,
          confirm_password: confirmPassword,
        });

        if (res.data.status === 'error') {
          return Promise.reject(res.data.message);
        }

        await this.finishAuthenticatedSession(res.data.data);
      } catch (error) {
        return Promise.reject(error);
      }
    },
    async checkOnboardingCompleted(): Promise<boolean> {
      try {
        // 1. 检查平台配置
        const platformRes = await systemConfigApi.get();
        const systemConfig = (platformRes.data.data as any).config || {};
        const hasPlatform = (systemConfig.platform || []).length > 0;
        if (!hasPlatform) return false;

        // 2. 检查提供者配置
        const providerRes = await providerApi.schema();
        const providers = providerRes.data.data?.providers || [];
        const sources = providerRes.data.data?.provider_sources || [];
        const sourceMap = new Map();
        sources.forEach((s: any) => sourceMap.set(s.id, s.provider_type));
        
        const hasProvider = providers.some((provider: any) => {
          if (provider.provider_type) return provider.provider_type === 'chat_completion';
          if (provider.provider_source_id) {
            const type = sourceMap.get(provider.provider_source_id);
            if (type === 'chat_completion') return true;
          }
          return String(provider.type || '').includes('chat_completion');
        });

        return hasProvider;
      } catch (e) {
        console.error('Failed to check onboarding status:', e);
        return false;
      }
    },
    logout() {
      this.username = '';
      this.returnUrl = null;
      useProviderModelSelection().setSelection('');
      resetPluginSidebarState();
      clearAuthSessionStorage();
      this.storageUnavailable = isAuthStorageUnavailable();
      advanceAuthSession(false, 'logout');
      void authApi.logout().catch(() => undefined);
      router.push('/auth/login');
    },
    has_token(): boolean {
      return Boolean(getToken());
    }
  }
});

registerUnauthorizedCleanup(() => {
  try {
    const authStore = useAuthStore();
    authStore.username = '';
    authStore.returnUrl = null;
    authStore.storageUnavailable = isAuthStorageUnavailable();
  } catch {
    // Pinia may not be active yet in isolated calls.
  }
  useProviderModelSelection().setSelection('');
  resetPluginSidebarState();
});
