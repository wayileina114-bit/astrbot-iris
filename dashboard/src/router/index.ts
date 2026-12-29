import { nextTick } from 'vue';
import { createRouter, createWebHashHistory } from 'vue-router';
import MainRoutes from './MainRoutes';
import AuthRoutes from './AuthRoutes';
import ChatBoxRoutes from './ChatBoxRoutes';
import { useAuthStore } from '@/stores/auth';
import { useRouterLoadingStore } from '@/stores/routerLoading';
import {
  CHUNK_RELOAD_PREFIX,
  clearChunkReloadGuard,
  handleDynamicChunkLoadError,
} from '@/utils/chunkReloadGuard';

export const router = createRouter({
  history: createWebHashHistory(import.meta.env.BASE_URL),
  routes: [
    MainRoutes,
    AuthRoutes,
    ChatBoxRoutes
  ]
});

interface AuthStore {
  username: string;
  returnUrl: string | null;
  login(
    username: string,
    password: string,
    code?: string,
    trustDeviceToken?: boolean,
  ): Promise<void | 'totp_required' | 'upgrade_recovery_required'>;
  logout(): void;
  has_token(): boolean;
  resolvePostAuthLandingRoute(): Promise<string>;
}

router.beforeEach(async (to, from, next) => {
  const samePluginList = to.meta.pluginView && from.meta.pluginView &&
    !to.params.pluginId && !from.params.pluginId;
  if (from.name && from.path !== to.path && !samePluginList) {
    const loadingStore = useRouterLoadingStore();
    loadingStore.start();
  }

  const publicPages = ['/auth/login', '/auth/setup'];
  const authRequired = !publicPages.includes(to.path);
  const auth: AuthStore = useAuthStore();

  // 如果用户已登录且试图访问登录页面，按 §2.8 单跳优先级直达目标页
  if (to.path === '/auth/login' && auth.has_token()) {
    const queryRedirect =
      (typeof to.query.redirect === 'string' ? to.query.redirect.trim() : '') ||
      (new URLSearchParams(window.location.search).get('redirect') || '').trim();
    if (queryRedirect) {
      auth.returnUrl = queryRedirect;
    }
    const landing = await auth.resolvePostAuthLandingRoute();
    return next(landing);
  }

  if (to.matched.some((record) => record.meta.requiresAuth)) {
    if (authRequired && !auth.has_token()) {
      auth.returnUrl = to.fullPath;
      return next('/auth/login');
    }
    return next();
  } else {
    next();
  }
});

router.afterEach((to) => {
  const loadingStore = useRouterLoadingStore();
  loadingStore.finish();
  clearChunkReloadGuard(`${CHUNK_RELOAD_PREFIX}${to.fullPath}`);
  if (to.path !== '/chat' && !to.path.startsWith('/chat/')) {
    nextTick(() => {
      document.querySelector('.page-content')?.scrollTo({ top: 0 });
    });
  }
});

router.onError((error, to) => {
  const loadingStore = useRouterLoadingStore();
  loadingStore.finish();
  const targetPath = to?.fullPath || router.currentRoute.value.fullPath || '/welcome';
  handleDynamicChunkLoadError(error, targetPath);
});
