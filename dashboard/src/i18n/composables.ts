import { ref, computed } from 'vue';
import { localeLoaders } from './translations';
import type { Locale } from './types';

export type LocaleLoaderMap = Record<Locale, () => Promise<Record<string, any>>>;

export interface LoadedTranslationResult {
  locale: Locale;
  translations: Record<string, any> | null;
  ok: boolean;
  error?: unknown;
}

export function createI18nController(loaders: LocaleLoaderMap = localeLoaders) {
  const currentLocale = ref<Locale>('zh-CN');
  const translations = ref<Record<string, any>>({});
  const localeLoadError = ref<string | null>(null);
  let localeSwitchSeq = 0;

  /**
   * Pure async loader: returns loaded translations without mutating global state.
   */
  async function loadTranslations(
    locale: Locale,
    options: { allowFallback?: boolean } = {},
  ): Promise<LoadedTranslationResult> {
    const loader = loaders[locale];
    if (!loader) {
      return {
        locale,
        translations: null,
        ok: false,
        error: new Error(`Unsupported locale: ${locale}`),
      };
    }
    try {
      const data = await loader();
      return { locale, translations: data, ok: true };
    } catch (error) {
      console.error(`Failed to load translations for ${locale}:`, error);
      if (options.allowFallback && locale !== 'zh-CN' && loaders['zh-CN']) {
        try {
          console.log('Falling back to zh-CN');
          const fallbackData = await loaders['zh-CN']();
          return { locale: 'zh-CN', translations: fallbackData, ok: true, error };
        } catch (fallbackError) {
          return { locale, translations: null, ok: false, error: fallbackError };
        }
      }
      return { locale, translations: null, ok: false, error };
    }
  }

  /**
   * 初始化i18n系统（统一纳入 localeSwitchSeq 竞态保护）
   */
  async function initI18n(locale: Locale = 'zh-CN'): Promise<boolean> {
    const seq = ++localeSwitchSeq;
    const result = await loadTranslations(locale, { allowFallback: true });
    if (seq !== localeSwitchSeq) return false;
    if (!result.ok || !result.translations) {
      localeLoadError.value =
        result.error instanceof Error
          ? result.error.message
          : String(result.error || 'Failed to load translations');
      return false;
    }
    translations.value = result.translations;
    currentLocale.value = result.locale;
    localeLoadError.value = null;
    if (typeof document !== 'undefined') {
      document.documentElement.lang = result.locale;
    }
    return true;
  }

  /**
   * 切换语言（无条件递增 localeSwitchSeq，确保 zh -> en(slow) -> zh 取消慢请求，
   * 仅在 seq === localeSwitchSeq 且加载成功时原子提交状态与事件）
   */
  async function setLocale(newLocale: Locale): Promise<boolean> {
    const seq = ++localeSwitchSeq;

    // Switching back to the already-active locale cancels any in-flight switch
    // immediately without clobbering active translations.
    if (
      newLocale === currentLocale.value &&
      Object.keys(translations.value).length > 0
    ) {
      localeLoadError.value = null;
      if (typeof document !== 'undefined') {
        document.documentElement.lang = newLocale;
      }
      try {
        localStorage.setItem('astrbot-locale', newLocale);
      } catch {
        // Ignore storage restrictions.
      }
      return true;
    }

    const result = await loadTranslations(newLocale, { allowFallback: false });
    if (seq !== localeSwitchSeq) return false;

    if (!result.ok || !result.translations) {
      localeLoadError.value =
        result.error instanceof Error
          ? result.error.message
          : String(result.error || `Failed to load translations for ${newLocale}`);
      return false;
    }

    translations.value = result.translations;
    currentLocale.value = result.locale;
    localeLoadError.value = null;

    if (typeof document !== 'undefined') {
      document.documentElement.lang = result.locale;
    }

    try {
      localStorage.setItem('astrbot-locale', result.locale);
    } catch {
      // Ignore storage restrictions.
    }

    if (
      typeof window !== 'undefined' &&
      typeof window.dispatchEvent === 'function' &&
      typeof CustomEvent === 'function'
    ) {
      window.dispatchEvent(
        new CustomEvent('astrbot-locale-changed', {
          detail: { locale: result.locale },
        }),
      );
    }
    return true;
  }

  return {
    currentLocale,
    translations,
    localeLoadError,
    loadTranslations,
    initI18n,
    setLocale,
  };
}

const defaultController = createI18nController(localeLoaders);
const {
  currentLocale,
  translations,
  localeLoadError,
  initI18n,
  setLocale: defaultSetLocale,
} = defaultController;

export { initI18n };

/**
 * 主要的翻译函数组合
 */
export function useI18n() {
  // 翻译函数
  const t = (key: string, params?: Record<string, string | number>): string => {
    const keys = key.split('.');
    let value: any = translations.value;

    // 遍历键路径
    for (const k of keys) {
      if (value && typeof value === 'object' && k in value) {
        value = value[k];
      } else {
        console.warn(`Translation key not found: ${key}`);
        // 返回带括号的键名，便于在开发时识别缺失的翻译
        return `[MISSING: ${key}]`;
      }
    }

    if (typeof value !== 'string') {
      console.warn(`Translation value is not string: ${key}`, value);
      // 返回带括号的键名，便于在开发时识别类型错误的翻译
      return `[INVALID: ${key}]`;
    }

    // 此时value确定是string类型
    let result: string = value;

    // 处理参数插值
    if (params) {
      result = result.replace(/\{(\w+)\}/g, (match: string, paramKey: string) => {
        return params[paramKey]?.toString() || match;
      });
    }

    return result;
  };

  // 获取当前语言
  const locale = computed(() => currentLocale.value);

  // 获取可用语言列表
  const availableLocales: Locale[] = ['zh-CN', 'en-US', 'ru-RU', 'ja-JP'];

  // 检查是否已加载
  const isLoaded = computed(() => Object.keys(translations.value).length > 0);

  return {
    t,
    locale,
    setLocale: defaultSetLocale,
    localeLoadError: computed(() => localeLoadError.value),
    availableLocales,
    isLoaded
  };
}

/**
 * 模块特定的翻译函数
 */
export function useModuleI18n(moduleName: string) {
  const { t } = useI18n();

  const tm = (key: string, params?: Record<string, string | number>): string => {
    // 将斜杠转换为点号以匹配嵌套对象结构
    const normalizedModuleName = moduleName.replace(/\//g, '.');
    return t(`${normalizedModuleName}.${key}`, params);
  };

  // 获取原始翻译值（可能是字符串、数组或对象）
  const getRaw = (key: string): any => {
    const normalizedModuleName = moduleName.replace(/\//g, '.');
    const fullKey = `${normalizedModuleName}.${key}`;
    const keys = fullKey.split('.');
    let value: any = translations.value;

    for (const k of keys) {
      if (value && typeof value === 'object' && k in value) {
        value = value[k];
      } else {
        return null;
      }
    }

    return value;
  };

  return { tm, getRaw };
}

/**
 * 语言切换器组合函数
 */
export function useLanguageSwitcher() {
  const { locale, setLocale, availableLocales } = useI18n();

  const languageOptions = computed(() => [
    { value: 'zh-CN', label: '简体中文', flag: '🇨🇳' },
    { value: 'en-US', label: 'English', flag: '🇺🇸' },
    { value: 'ru-RU', label: 'Русский', flag: '🇷🇺' },
    { value: 'ja-JP', label: '日本語', flag: '🇯🇵' }
  ]);

  const currentLanguage = computed(() => {
    return languageOptions.value.find(lang => lang.value === locale.value);
  });

  const switchLanguage = async (newLocale: Locale) => {
    await setLocale(newLocale);
  };

  return {
    locale,
    languageOptions,
    currentLanguage,
    switchLanguage,
    availableLocales
  };
}

/**
 * 将动态翻译数据（如插件提供的 i18n）合并到当前翻译中。
 * @param modulePath 模块路径，如 'features.config-metadata'
 * @param allLocaleData 所有语言的翻译数据，如 { "zh-CN": {...}, "en-US": {...} }
 */
export function mergeDynamicTranslations(modulePath: string, allLocaleData: Record<string, any>) {
  const locale = currentLocale.value;
  const localeData = allLocaleData[locale];
  if (!localeData || typeof localeData !== 'object') return;

  const pathParts = modulePath.split('.');
  let target: any = translations.value;
  for (const part of pathParts) {
    if (!(part in target) || typeof target[part] !== 'object') {
      target[part] = {};
    }
    target = target[part];
  }

  deepMerge(target, localeData);

  // 触发响应式更新
  translations.value = { ...translations.value };
}

function deepMerge(target: Record<string, any>, source: Record<string, any>) {
  for (const key of Object.keys(source)) {
    if (source[key] && typeof source[key] === 'object' && !Array.isArray(source[key])) {
      if (!(key in target) || typeof target[key] !== 'object') {
        target[key] = {};
      }
      deepMerge(target[key], source[key]);
    } else {
      target[key] = source[key];
    }
  }
}

// 初始化函数（在应用启动时调用）
export async function setupI18n() {
  // 从localStorage获取保存的语言设置
  let savedLocale: Locale | null = null;
  try {
    savedLocale = localStorage.getItem('astrbot-locale') as Locale;
  } catch {
    savedLocale = null;
  }
  const initialLocale = savedLocale && ['zh-CN', 'en-US', 'ru-RU', 'ja-JP'].includes(savedLocale)
    ? savedLocale
    : 'zh-CN';

  await initI18n(initialLocale);
} 
