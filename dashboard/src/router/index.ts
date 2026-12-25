import { nextTick } from 'vue';
import { createRouter, createWebHashHistory } from 'vue-router';
import MainRoutes from './MainRoutes';
import AuthRoutes from './AuthRoutes';
import ChatBoxRoutes from './ChatBoxRoutes';
import { useAuthStore } from '@/stores/auth';
import { useRouterLoadingStore } from '@/stores/routerLoading';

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

  // 如果用户已登录且试图访问登录页面，则重定向到首页
  if (to.path === '/auth/login' && auth.has_token()) {
    return next('/welcome');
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

const CHUNK_RELOAD_PREFIX = 'astrbot:chunk-reload:';
const CHUNK_RELOAD_WINDOW_MS = 15_000;

function isDynamicChunkLoadError(error: unknown): boolean {
  const message =
    error instanceof Error
      ? `${error.name} ${error.message}`
      : String(error || '');
  return /Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically imported module|Unable to preload CSS|ChunkLoadError|Loading chunk \d+ failed/i.test(
    message,
  );
}

router.afterEach((to) => {
  const loadingStore = useRouterLoadingStore();
  loadingStore.finish();
  try {
    sessionStorage.removeItem(`${CHUNK_RELOAD_PREFIX}${to.fullPath}`);
  } catch {
    // ignore storage errors
  }
  if (to.path !== '/chat' && !to.path.startsWith('/chat/')) {
    nextTick(() => {
      document.querySelector('.page-content')?.scrollTo({ top: 0 });
    });
  }
});

router.onError((error, to) => {
  const loadingStore = useRouterLoadingStore();
  loadingStore.finish();
  if (!isDynamicChunkLoadError(error)) {
    return;
  }
  const targetPath = to?.fullPath || router.currentRoute.value.fullPath || '/welcome';
  const guardKey = `${CHUNK_RELOAD_PREFIX}${targetPath}`;
  try {
    const lastTs = Number(sessionStorage.getItem(guardKey) || '0');
    if (Number.isFinite(lastTs) && Date.now() - lastTs < CHUNK_RELOAD_WINDOW_MS) {
      return;
    }
    sessionStorage.setItem(guardKey, String(Date.now()));
  } catch {
    // ignore storage errors and still attempt a single reload
  }
  const nextHash = `#${targetPath.startsWith('/') ? targetPath : `/${targetPath}`}`;
  if (window.location.hash !== nextHash) {
    window.location.hash = nextHash;
  }
  window.location.reload();
});
