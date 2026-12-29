import { PurpleTheme } from '@/theme/LightTheme';
import { PurpleThemeDark } from '@/theme/DarkTheme';

export type ThemePolarity = 'light' | 'dark';

export interface PolarityAccentColors {
  primary: string;
  secondary: string;
}

export interface AccentPreset {
  id: string;
  label: string;
  light: PolarityAccentColors;
  dark: PolarityAccentColors;
}

export const DEFAULT_THEME_COLORS: Record<
  ThemePolarity,
  PolarityAccentColors & { darkprimary: string; darksecondary: string }
> = {
  light: {
    primary: PurpleTheme.colors.primary ?? '#4856C8',
    secondary: PurpleTheme.colors.secondary ?? '#086E82',
    darkprimary: PurpleTheme.colors.darkprimary ?? '#3B48C9',
    darksecondary: PurpleTheme.colors.darksecondary ?? '#0B7489',
  },
  dark: {
    primary: PurpleThemeDark.colors.primary ?? '#94A4FF',
    secondary: PurpleThemeDark.colors.secondary ?? '#63E6F0',
    darkprimary: PurpleThemeDark.colors.darkprimary ?? '#5F71F0',
    darksecondary: PurpleThemeDark.colors.darksecondary ?? '#3EB8CC',
  },
};

export const ACCENT_PRESETS: readonly AccentPreset[] = [
  {
    id: 'obsidian-indigo',
    label: '曜石靛蓝',
    light: { primary: '#4856C8', secondary: '#086E82' },
    dark: { primary: '#94A4FF', secondary: '#63E6F0' },
  },
  {
    id: 'hearth-amber',
    label: '暖炉琥珀',
    light: { primary: '#9A5B14', secondary: '#0A8AA3' },
    dark: { primary: '#F0BD6E', secondary: '#63E6F0' },
  },
  {
    id: 'emerald-pulse',
    label: '松石翡翠',
    light: { primary: '#0F8241', secondary: '#0A8AA3' },
    dark: { primary: '#3DD68C', secondary: '#63E6F0' },
  },
  {
    id: 'sapphire-cyan',
    label: '星海青蓝',
    light: { primary: '#0B7489', secondary: '#3F4BD8' },
    dark: { primary: '#63E6F0', secondary: '#8B96FF' },
  },
  {
    id: 'iris-violet',
    label: '鸢尾星紫',
    light: { primary: '#6D28D9', secondary: '#0A8AA3' },
    dark: { primary: '#B392FF', secondary: '#63E6F0' },
  },
] as const;

const STORAGE_KEYS = {
  light: { primary: 'themePrimary:light', secondary: 'themeSecondary:light' },
  dark: { primary: 'themePrimary:dark', secondary: 'themeSecondary:dark' },
} as const;

const LEGACY_KEYS = {
  primary: 'themePrimary',
  secondary: 'themeSecondary',
} as const;

function normalizeHex(raw: string | null | undefined): string | null {
  if (!raw || typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  return /^#[0-9a-fA-F]{6}$/.test(trimmed) ? trimmed.toUpperCase() : null;
}

function safeGetItem(key: string): string | null {
  try {
    return typeof localStorage !== 'undefined' ? localStorage.getItem(key) : null;
  } catch {
    return null;
  }
}

function safeSetItem(key: string, value: string): void {
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(key, value);
  } catch {
    // Ignore storage restrictions.
  }
}

function safeRemoveItem(key: string): void {
  try {
    if (typeof localStorage !== 'undefined') localStorage.removeItem(key);
  } catch {
    // Ignore storage restrictions.
  }
}

function migrateLegacyThemeColors(): void {
  if (typeof window === 'undefined') return;
  const legacyPrimary = normalizeHex(safeGetItem(LEGACY_KEYS.primary));
  const legacySecondary = normalizeHex(safeGetItem(LEGACY_KEYS.secondary));
  if (!legacyPrimary && !legacySecondary) return;

  const lightDefaults = DEFAULT_THEME_COLORS.light;
  if (
    legacyPrimary &&
    !normalizeHex(safeGetItem(STORAGE_KEYS.light.primary)) &&
    legacyPrimary !== lightDefaults.primary.toUpperCase()
  ) {
    safeSetItem(STORAGE_KEYS.light.primary, legacyPrimary);
  }
  if (
    legacySecondary &&
    !normalizeHex(safeGetItem(STORAGE_KEYS.light.secondary)) &&
    legacySecondary !== lightDefaults.secondary.toUpperCase()
  ) {
    safeSetItem(STORAGE_KEYS.light.secondary, legacySecondary);
  }

  safeRemoveItem(LEGACY_KEYS.primary);
  safeRemoveItem(LEGACY_KEYS.secondary);
}

export function getStoredPolarityColors(polarity: ThemePolarity): PolarityAccentColors {
  const defaults = DEFAULT_THEME_COLORS[polarity];
  if (typeof window === 'undefined') {
    return { primary: defaults.primary, secondary: defaults.secondary };
  }
  // Migrate legacy single-polarity storage atomically without polluting dark mode.
  migrateLegacyThemeColors();
  const keys = STORAGE_KEYS[polarity];
  const primary = normalizeHex(safeGetItem(keys.primary));
  const secondary = normalizeHex(safeGetItem(keys.secondary));

  return {
    primary: primary || defaults.primary,
    secondary: secondary || defaults.secondary,
  };
}

export function savePolarityColors(
  polarity: ThemePolarity,
  colors: Partial<PolarityAccentColors>,
): void {
  if (typeof window === 'undefined') return;
  // Preserve any unmigrated legacy light color before writing polarity-specific keys.
  migrateLegacyThemeColors();
  const keys = STORAGE_KEYS[polarity];
  const defaults = DEFAULT_THEME_COLORS[polarity];
  if (colors.primary !== undefined) {
    const normalized = normalizeHex(colors.primary);
    if (!normalized || normalized === defaults.primary.toUpperCase()) {
      safeRemoveItem(keys.primary);
    } else {
      safeSetItem(keys.primary, normalized);
    }
  }
  if (colors.secondary !== undefined) {
    const normalized = normalizeHex(colors.secondary);
    if (!normalized || normalized === defaults.secondary.toUpperCase()) {
      safeRemoveItem(keys.secondary);
    } else {
      safeSetItem(keys.secondary, normalized);
    }
  }
}

export function clearAllCustomThemeColors(): void {
  if (typeof window === 'undefined') return;
  safeRemoveItem(STORAGE_KEYS.light.primary);
  safeRemoveItem(STORAGE_KEYS.light.secondary);
  safeRemoveItem(STORAGE_KEYS.dark.primary);
  safeRemoveItem(STORAGE_KEYS.dark.secondary);
  safeRemoveItem(LEGACY_KEYS.primary);
  safeRemoveItem(LEGACY_KEYS.secondary);
}

export function syncCustomThemeColors(themes: Record<string, any> | null | undefined): void {
  const light = getStoredPolarityColors('light');
  const dark = getStoredPolarityColors('dark');

  if (themes?.PurpleTheme?.colors) {
    const c = themes.PurpleTheme.colors;
    const isCustomPrimary =
      light.primary.toUpperCase() !== DEFAULT_THEME_COLORS.light.primary.toUpperCase();
    const isCustomSecondary =
      light.secondary.toUpperCase() !== DEFAULT_THEME_COLORS.light.secondary.toUpperCase();
    c.primary = light.primary;
    c.secondary = light.secondary;
    c.darkprimary = isCustomPrimary ? light.primary : DEFAULT_THEME_COLORS.light.darkprimary;
    c.darksecondary = isCustomSecondary
      ? light.secondary
      : DEFAULT_THEME_COLORS.light.darksecondary;
  }

  if (themes?.PurpleThemeDark?.colors) {
    const c = themes.PurpleThemeDark.colors;
    const isCustomPrimary =
      dark.primary.toUpperCase() !== DEFAULT_THEME_COLORS.dark.primary.toUpperCase();
    const isCustomSecondary =
      dark.secondary.toUpperCase() !== DEFAULT_THEME_COLORS.dark.secondary.toUpperCase();
    c.primary = dark.primary;
    c.secondary = dark.secondary;
    c.darkprimary = isCustomPrimary ? dark.primary : DEFAULT_THEME_COLORS.dark.darkprimary;
    c.darksecondary = isCustomSecondary
      ? dark.secondary
      : DEFAULT_THEME_COLORS.dark.darksecondary;
  }

  if (typeof document !== 'undefined') {
    const rootStyle = document.documentElement.style;
    if (light.primary.toUpperCase() !== DEFAULT_THEME_COLORS.light.primary.toUpperCase()) {
      rootStyle.setProperty('--obs-custom-indigo-light', light.primary);
    } else {
      rootStyle.removeProperty('--obs-custom-indigo-light');
    }
    if (dark.primary.toUpperCase() !== DEFAULT_THEME_COLORS.dark.primary.toUpperCase()) {
      rootStyle.setProperty('--obs-custom-indigo-dark', dark.primary);
    } else {
      rootStyle.removeProperty('--obs-custom-indigo-dark');
    }
  }
}
