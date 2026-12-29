import { createHighlighterCore } from "shiki/core";
import { createJavaScriptRegexEngine } from "shiki/engine/javascript";

export const LANG_LOADERS = {
  bash: () => import("shiki/langs/bash.mjs"),
  c: () => import("shiki/langs/c.mjs"),
  cpp: () => import("shiki/langs/cpp.mjs"),
  csharp: () => import("shiki/langs/csharp.mjs"),
  css: () => import("shiki/langs/css.mjs"),
  dart: () => import("shiki/langs/dart.mjs"),
  diff: () => import("shiki/langs/diff.mjs"),
  dockerfile: () => import("shiki/langs/dockerfile.mjs"),
  go: () => import("shiki/langs/go.mjs"),
  html: () => import("shiki/langs/html.mjs"),
  ini: () => import("shiki/langs/ini.mjs"),
  java: () => import("shiki/langs/java.mjs"),
  javascript: () => import("shiki/langs/javascript.mjs"),
  json: () => import("shiki/langs/json.mjs"),
  jsx: () => import("shiki/langs/jsx.mjs"),
  kotlin: () => import("shiki/langs/kotlin.mjs"),
  lua: () => import("shiki/langs/lua.mjs"),
  markdown: () => import("shiki/langs/markdown.mjs"),
  php: () => import("shiki/langs/php.mjs"),
  powershell: () => import("shiki/langs/powershell.mjs"),
  python: () => import("shiki/langs/python.mjs"),
  r: () => import("shiki/langs/r.mjs"),
  ruby: () => import("shiki/langs/ruby.mjs"),
  rust: () => import("shiki/langs/rust.mjs"),
  scala: () => import("shiki/langs/scala.mjs"),
  sql: () => import("shiki/langs/sql.mjs"),
  swift: () => import("shiki/langs/swift.mjs"),
  tsx: () => import("shiki/langs/tsx.mjs"),
  typescript: () => import("shiki/langs/typescript.mjs"),
  vue: () => import("shiki/langs/vue.mjs"),
  xml: () => import("shiki/langs/xml.mjs"),
  yaml: () => import("shiki/langs/yaml.mjs"),
};

export const THEME_LOADERS = {
  "github-dark": () => import("shiki/themes/github-dark.mjs"),
  "github-light": () => import("shiki/themes/github-light.mjs"),
  "vitesse-dark": () => import("shiki/themes/vitesse-dark.mjs"),
  "vitesse-light": () => import("shiki/themes/vitesse-light.mjs"),
};

const BUILT_IN_LANGUAGES = ["text", "plaintext", "plain"];
const BUILT_IN_LANGUAGE_SET = new Set(BUILT_IN_LANGUAGES);

export const LIMITED_SHIKI_LANGUAGE_ALIASES = {
  bat: "powershell",
  "c#": "csharp",
  "c++": "cpp",
  cc: "cpp",
  cjs: "javascript",
  cxx: "cpp",
  console: "bash",
  cts: "typescript",
  cs: "csharp",
  docker: "dockerfile",
  golang: "go",
  h: "c",
  "h++": "cpp",
  hh: "cpp",
  hpp: "cpp",
  htm: "html",
  js: "javascript",
  kt: "kotlin",
  kts: "kotlin",
  md: "markdown",
  mjs: "javascript",
  mts: "typescript",
  plain: "text",
  plaintext: "text",
  properties: "ini",
  ps: "powershell",
  ps1: "powershell",
  pwsh: "powershell",
  py: "python",
  rb: "ruby",
  rs: "rust",
  shell: "bash",
  shellscript: "bash",
  sh: "bash",
  svg: "xml",
  text: "text",
  ts: "typescript",
  txt: "text",
  xhtml: "html",
  yml: "yaml",
  zsh: "bash",
};

export const LIMITED_SHIKI_SUPPORTED_LANGUAGES = new Set([
  ...BUILT_IN_LANGUAGES,
  ...Object.keys(LANG_LOADERS),
  ...Object.keys(LIMITED_SHIKI_LANGUAGE_ALIASES),
]);

const loadedLangModuleCache = new Map();
const inFlightLangModuleLoads = new Map();
const loadedThemeModuleCache = new Map();
const inFlightThemeModuleLoads = new Map();

export function normalizeLimitedShikiLanguage(language) {
  const normalized = String(language || "text")
    .trim()
    .split(/\s+/, 1)[0]
    .split(":", 1)[0]
    .toLowerCase();

  if (!normalized) return "text";
  if (normalized in LIMITED_SHIKI_LANGUAGE_ALIASES) {
    return LIMITED_SHIKI_LANGUAGE_ALIASES[normalized];
  }

  return normalized in LANG_LOADERS ? normalized : "text";
}

function normalizeThemeName(theme) {
  if (typeof theme !== "string") return null;
  const trimmed = theme.trim();
  return trimmed || null;
}

function unwrapLangExport(mod) {
  const raw = mod && typeof mod === "object" && "default" in mod ? mod.default : mod;
  if (!raw) return [];
  return Array.isArray(raw) ? raw : [raw];
}

function unwrapThemeExport(mod) {
  const raw = mod && typeof mod === "object" && "default" in mod ? mod.default : mod;
  return raw || null;
}

async function importLanguageGrammars(canonical) {
  if (!canonical || BUILT_IN_LANGUAGE_SET.has(canonical)) return [];
  const loader = LANG_LOADERS[canonical];
  if (!loader) return [];

  if (loadedLangModuleCache.has(canonical)) {
    return loadedLangModuleCache.get(canonical);
  }
  if (inFlightLangModuleLoads.has(canonical)) {
    return inFlightLangModuleLoads.get(canonical);
  }

  const loadPromise = Promise.resolve()
    .then(() => loader())
    .then((mod) => {
      const grammars = unwrapLangExport(mod);
      loadedLangModuleCache.set(canonical, grammars);
      return grammars;
    })
    .finally(() => {
      inFlightLangModuleLoads.delete(canonical);
    });

  inFlightLangModuleLoads.set(canonical, loadPromise);
  return loadPromise;
}

async function importThemeRegistration(themeName) {
  const name = normalizeThemeName(themeName);
  if (!name) return null;
  const loader = THEME_LOADERS[name];
  if (!loader) return null;

  if (loadedThemeModuleCache.has(name)) {
    return loadedThemeModuleCache.get(name);
  }
  if (inFlightThemeModuleLoads.has(name)) {
    return inFlightThemeModuleLoads.get(name);
  }

  const loadPromise = Promise.resolve()
    .then(() => loader())
    .then((mod) => {
      const theme = unwrapThemeExport(mod);
      if (theme) {
        loadedThemeModuleCache.set(name, theme);
      }
      return theme;
    })
    .finally(() => {
      inFlightThemeModuleLoads.delete(name);
    });

  inFlightThemeModuleLoads.set(name, loadPromise);
  return loadPromise;
}

async function resolveLanguageInputs(langs, alreadyLoadedSet = null) {
  const items = Array.isArray(langs) ? langs.flat(Infinity) : [langs];
  const canonicalQueue = [];
  const seenCanonical = new Set();
  const inlineRegistrations = [];

  for (const item of items) {
    if (!item) continue;
    if (typeof item === "string") {
      const canonical = normalizeLimitedShikiLanguage(item);
      if (
        BUILT_IN_LANGUAGE_SET.has(canonical) ||
        !(canonical in LANG_LOADERS) ||
        seenCanonical.has(canonical) ||
        (alreadyLoadedSet && alreadyLoadedSet.has(canonical))
      ) {
        continue;
      }
      seenCanonical.add(canonical);
      canonicalQueue.push(canonical);
    } else if (typeof item === "object") {
      inlineRegistrations.push(item);
    }
  }

  const importedGroups = await Promise.all(
    canonicalQueue.map((canonical) => importLanguageGrammars(canonical)),
  );

  const registrations = [];
  const seenNames = new Set();
  for (const grammar of [...importedGroups.flat(), ...inlineRegistrations]) {
    if (!grammar || typeof grammar !== "object") continue;
    const name = grammar.name;
    if (name && seenNames.has(name)) continue;
    if (name) seenNames.add(name);
    registrations.push(grammar);
  }

  return registrations;
}

async function resolveThemeInputs(themes, alreadyLoadedSet = null) {
  const items = Array.isArray(themes) ? themes.flat(Infinity) : [themes];
  const nameQueue = [];
  const seenNames = new Set();
  const inlineThemes = [];

  for (const item of items) {
    if (!item) continue;
    if (typeof item === "string") {
      const name = normalizeThemeName(item);
      if (
        !name ||
        !(name in THEME_LOADERS) ||
        seenNames.has(name) ||
        (alreadyLoadedSet && alreadyLoadedSet.has(name))
      ) {
        continue;
      }
      seenNames.add(name);
      nameQueue.push(name);
    } else if (typeof item === "object") {
      const objName = item.name;
      if (objName && alreadyLoadedSet && alreadyLoadedSet.has(objName)) {
        continue;
      }
      inlineThemes.push(item);
    }
  }

  const imported = await Promise.all(
    nameQueue.map((name) => importThemeRegistration(name)),
  );

  const result = [];
  const seenResult = new Set();
  for (const theme of [...imported, ...inlineThemes]) {
    if (!theme || typeof theme !== "object") continue;
    const name = theme.name;
    if (name && seenResult.has(name)) continue;
    if (name) seenResult.add(name);
    result.push(theme);
  }
  return result;
}

function normalizeCodeOptions(options, getLoadedLanguages, getLoadedThemes) {
  if (!options || typeof options !== "object") return options;

  const loadedLangs = new Set([
    ...getLoadedLanguages(),
    ...BUILT_IN_LANGUAGES,
  ]);
  const normalizedLang = normalizeLimitedShikiLanguage(options.lang);
  const safeLang = loadedLangs.has(normalizedLang) ? normalizedLang : "text";

  const next = {
    ...options,
    lang: safeLang,
  };

  if (typeof getLoadedThemes === "function") {
    const loadedThemes = getLoadedThemes();
    const loadedThemeSet = new Set(loadedThemes);
    const fallbackTheme = loadedThemes[0];

    if (
      typeof next.theme === "string" &&
      next.theme !== "none" &&
      !loadedThemeSet.has(next.theme)
    ) {
      next.theme = fallbackTheme || "none";
    } else if (next.themes && typeof next.themes === "object") {
      const safeThemes = {};
      for (const [mode, themeVal] of Object.entries(next.themes)) {
        if (
          typeof themeVal === "string" &&
          themeVal !== "none" &&
          !loadedThemeSet.has(themeVal)
        ) {
          safeThemes[mode] = fallbackTheme || "none";
        } else {
          safeThemes[mode] = themeVal;
        }
      }
      next.themes = safeThemes;
    }
  }

  return next;
}

function wrapLimitedHighlighter(highlighter) {
  const codeToHtml = highlighter.codeToHtml.bind(highlighter);
  const codeToTokens = highlighter.codeToTokens.bind(highlighter);
  const codeToHast = highlighter.codeToHast.bind(highlighter);
  const getLanguage = highlighter.getLanguage.bind(highlighter);
  const getLoadedLanguages = highlighter.getLoadedLanguages.bind(highlighter);
  const getLoadedThemes = highlighter.getLoadedThemes?.bind(highlighter);
  const rawLoadLanguage = highlighter.loadLanguage.bind(highlighter);
  const rawLoadTheme = highlighter.loadTheme.bind(highlighter);
  const rawLoadLanguageSync = highlighter.loadLanguageSync?.bind(highlighter);
  const rawLoadThemeSync = highlighter.loadThemeSync?.bind(highlighter);

  const inFlightInstanceLangs = new Map();
  const inFlightInstanceThemes = new Map();

  async function loadSingleCanonicalLang(canonical) {
    if (
      !canonical ||
      BUILT_IN_LANGUAGE_SET.has(canonical) ||
      !(canonical in LANG_LOADERS)
    ) {
      return;
    }
    const loadedNow = new Set(getLoadedLanguages());
    if (loadedNow.has(canonical)) return;

    if (inFlightInstanceLangs.has(canonical)) {
      return inFlightInstanceLangs.get(canonical);
    }

    const promise = (async () => {
      const grammars = await importLanguageGrammars(canonical);
      if (grammars.length) {
        await rawLoadLanguage(...grammars);
      }
    })().finally(() => {
      inFlightInstanceLangs.delete(canonical);
    });

    inFlightInstanceLangs.set(canonical, promise);
    return promise;
  }

  async function loadSingleThemeName(name) {
    const normalized = normalizeThemeName(name);
    if (!normalized || !(normalized in THEME_LOADERS)) {
      return;
    }
    const loadedNow = new Set(getLoadedThemes ? getLoadedThemes() : []);
    if (loadedNow.has(normalized)) return;

    if (inFlightInstanceThemes.has(normalized)) {
      return inFlightInstanceThemes.get(normalized);
    }

    const promise = (async () => {
      const theme = await importThemeRegistration(normalized);
      if (theme) {
        await rawLoadTheme(theme);
      }
    })().finally(() => {
      inFlightInstanceThemes.delete(normalized);
    });

    inFlightInstanceThemes.set(normalized, promise);
    return promise;
  }

  return {
    ...highlighter,
    codeToHast(code, options) {
      return codeToHast(
        code,
        normalizeCodeOptions(options, getLoadedLanguages, getLoadedThemes),
      );
    },
    codeToHtml(code, options) {
      return codeToHtml(
        code,
        normalizeCodeOptions(options, getLoadedLanguages, getLoadedThemes),
      );
    },
    codeToTokens(code, options) {
      return codeToTokens(
        code,
        normalizeCodeOptions(options, getLoadedLanguages, getLoadedThemes),
      );
    },
    getLanguage(language) {
      const normalized = normalizeLimitedShikiLanguage(language);
      try {
        return getLanguage(normalized);
      } catch {
        return undefined;
      }
    },
    getLoadedLanguages() {
      return [...new Set([...getLoadedLanguages(), ...BUILT_IN_LANGUAGES])];
    },
    async loadLanguage(...langs) {
      const items = langs.flat(Infinity);
      const tasks = [];
      const inlineObjects = [];
      const seenCanonical = new Set();

      for (const item of items) {
        if (!item) continue;
        if (typeof item === "string") {
          const canonical = normalizeLimitedShikiLanguage(item);
          if (seenCanonical.has(canonical)) continue;
          seenCanonical.add(canonical);
          tasks.push(loadSingleCanonicalLang(canonical));
        } else if (typeof item === "object") {
          inlineObjects.push(item);
        }
      }

      if (inlineObjects.length) {
        tasks.push(rawLoadLanguage(...inlineObjects));
      }

      if (tasks.length) {
        await Promise.all(tasks);
      }
    },
    loadLanguageSync(...langs) {
      if (!rawLoadLanguageSync) return;
      const inlineObjects = langs
        .flat(Infinity)
        .filter((item) => item && typeof item === "object");
      if (inlineObjects.length) {
        rawLoadLanguageSync(...inlineObjects);
      }
    },
    async loadTheme(...themes) {
      const items = themes.flat(Infinity);
      const tasks = [];
      const inlineObjects = [];
      const seenNames = new Set();

      for (const item of items) {
        if (!item) continue;
        if (typeof item === "string") {
          const name = normalizeThemeName(item);
          if (!name || seenNames.has(name)) continue;
          seenNames.add(name);
          tasks.push(loadSingleThemeName(name));
        } else if (typeof item === "object") {
          inlineObjects.push(item);
        }
      }

      if (inlineObjects.length) {
        tasks.push(rawLoadTheme(...inlineObjects));
      }

      if (tasks.length) {
        await Promise.all(tasks);
      }
    },
    loadThemeSync(...themes) {
      if (!rawLoadThemeSync) return;
      const resolved = [];
      for (const item of themes.flat(Infinity)) {
        if (!item) continue;
        if (typeof item === "string") {
          const cached = loadedThemeModuleCache.get(normalizeThemeName(item));
          if (cached) resolved.push(cached);
        } else if (typeof item === "object") {
          resolved.push(item);
        }
      }
      if (resolved.length) {
        rawLoadThemeSync(...resolved);
      }
    },
  };
}

export async function createHighlighter(options = {}) {
  const requestedLangs = Array.isArray(options.langs) ? options.langs : [];
  const requestedThemes = Array.isArray(options.themes) ? options.themes : [];

  const [langs, themes] = await Promise.all([
    resolveLanguageInputs(requestedLangs),
    resolveThemeInputs(requestedThemes),
  ]);

  const highlighter = await createHighlighterCore({
    ...options,
    engine: options.engine || createJavaScriptRegexEngine(),
    langs,
    themes,
  });

  return wrapLimitedHighlighter(highlighter);
}
