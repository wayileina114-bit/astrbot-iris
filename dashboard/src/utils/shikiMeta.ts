export const SHIKI_THEMES = { light: "github-light", dark: "github-dark" } as const;
export const BUILT_IN_SHIKI_LANGUAGES = ["text", "plaintext", "plain"] as const;
export const LIMITED_SHIKI_LANGUAGE_NAMES: readonly string[] =
  "bash c cpp cpp-macro csharp css dart diff docker dockerfile glsl go graphql haml html html-derivative ini java javascript json jsx kotlin lua markdown markdown-vue php powershell python r regexp ruby rust scala shellscript sql swift tsx typescript vue vue-directives vue-interpolations vue-sfc-style-variable-injection xml yaml".split(" ");
const A =
  "powershell:bat ps ps1 pwsh;csharp:c# cs;cpp:c++ cc cxx h++ hh hpp;javascript:cjs js mjs;typescript:cts mts ts;bash:console shell shellscript sh zsh;dockerfile:docker;go:golang;graphql:gql;c:h;html:htm xhtml;kotlin:kt kts;markdown:md;text:plain plaintext text txt;ini:properties;python:py;ruby:rb;regexp:regex;rust:rs;xml:svg;yaml:yml";
export const LIMITED_SHIKI_LANGUAGE_ALIASES: Record<string, string> = Object.fromEntries(
  A.split(";").flatMap((g) => {
    const [t, ks] = g.split(":");
    return ks.split(" ").map((k) => [k, t]);
  }),
);
const aliasVals = Object.values(LIMITED_SHIKI_LANGUAGE_ALIASES);
export const LIMITED_SHIKI_SUPPORTED_LANGUAGES = new Set<string>([
  ...BUILT_IN_SHIKI_LANGUAGES, ...LIMITED_SHIKI_LANGUAGE_NAMES, ...Object.keys(LIMITED_SHIKI_LANGUAGE_ALIASES), ...aliasVals,
]);
export const LIMITED_SHIKI_PRELOAD_LANGS: string[] = [...new Set([...LIMITED_SHIKI_LANGUAGE_NAMES, ...aliasVals])];
export function normalizeLimitedShikiLanguage(language?: unknown): string {
  const n = String(language || "text").trim().split(/\s+/, 1)[0].split(":", 1)[0].toLowerCase();
  if (!n) return "text";
  return n in LIMITED_SHIKI_LANGUAGE_ALIASES ? LIMITED_SHIKI_LANGUAGE_ALIASES[n] : LIMITED_SHIKI_SUPPORTED_LANGUAGES.has(n) ? n : "text";
}
export function escapeHtml(v = ""): string {
  return String(v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
