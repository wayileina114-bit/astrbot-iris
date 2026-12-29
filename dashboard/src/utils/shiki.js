import {
  SHIKI_THEMES,
  escapeHtml,
  normalizeLimitedShikiLanguage,
} from "./shikiMeta";

export { SHIKI_THEMES, escapeHtml };

let highlighterPromise;

function normalizeLanguage(language) {
  return normalizeLimitedShikiLanguage(language);
}

function resolveThemesForColorMode(colorMode = "auto") {
  if (colorMode === "dark") return [SHIKI_THEMES.dark];
  if (colorMode === "light") return [SHIKI_THEMES.light];
  return [SHIKI_THEMES.light, SHIKI_THEMES.dark];
}

export async function getShikiHighlighter() {
  if (!highlighterPromise) {
    highlighterPromise = import("./shikiLimitedBundle").then(
      ({ createHighlighter }) =>
        createHighlighter({
          themes: [],
          langs: [],
        }),
    );
  }

  return highlighterPromise;
}

export async function ensureShikiLanguages(
  languages = [],
  colorMode = "auto",
) {
  const highlighter = await getShikiHighlighter();
  const normalizedLangs = [
    ...new Set(
      (Array.isArray(languages) ? languages : [languages])
        .map((lang) => normalizeLanguage(lang))
        .filter((lang) => lang && lang !== "text"),
    ),
  ];
  const requestedThemes = resolveThemesForColorMode(colorMode);

  await Promise.all([
    requestedThemes.length
      ? highlighter.loadTheme(...requestedThemes)
      : Promise.resolve(),
    normalizedLangs.length
      ? highlighter.loadLanguage(...normalizedLangs)
      : Promise.resolve(),
  ]);

  return highlighter;
}

export function renderShikiCode(highlighter, code, language, colorMode = "auto") {
  const normalizedLanguage = normalizeLanguage(language);
  const options =
    colorMode === "dark"
      ? { lang: normalizedLanguage, theme: SHIKI_THEMES.dark }
      : colorMode === "light"
        ? { lang: normalizedLanguage, theme: SHIKI_THEMES.light }
        : { lang: normalizedLanguage, themes: SHIKI_THEMES };

  try {
    return highlighter.codeToHtml(code, options);
  } catch (err) {
    console.warn(
      `Failed to render code with Shiki language "${normalizedLanguage}". Falling back to plain text.`,
      err,
    );

    const fallbackOptions =
      colorMode === "dark"
        ? { lang: "text", theme: SHIKI_THEMES.dark }
        : colorMode === "light"
          ? { lang: "text", theme: SHIKI_THEMES.light }
          : { lang: "text", themes: SHIKI_THEMES };

    return highlighter.codeToHtml(code, fallbackOptions);
  }
}

export function collectMarkdownFenceLanguages(markdownIt, markdown) {
  if (!markdown) return [];

  return markdownIt
    .parse(markdown, {})
    .filter((token) => token.type === "fence")
    .map((token) => normalizeLanguage(token.info));
}

export function normalizeShikiLanguage(language) {
  return normalizeLanguage(language);
}
