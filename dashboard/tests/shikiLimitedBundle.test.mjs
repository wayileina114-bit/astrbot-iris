import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  LANG_LOADERS,
  LIMITED_SHIKI_SUPPORTED_LANGUAGES,
  THEME_LOADERS,
  createHighlighter,
  normalizeLimitedShikiLanguage,
} from "../src/utils/shikiLimitedBundle.js";

const languageCases = {
  c: ["c", "h"],
  cpp: ["cpp", "c++", "cc", "cxx", "h++", "hh", "hpp"],
  csharp: ["csharp", "cs"],
  dart: ["dart"],
  go: ["go", "golang"],
  kotlin: ["kotlin", "kt", "kts"],
  lua: ["lua"],
  php: ["php"],
  r: ["r"],
  ruby: ["ruby"],
  rust: ["rust", "rs"],
  scala: ["scala"],
  swift: ["swift"],
};

test("shikiLimitedBundle has zero static language or theme imports", () => {
  const src = readFileSync(
    new URL("../src/utils/shikiLimitedBundle.js", import.meta.url),
    "utf8",
  );
  assert.doesNotMatch(
    src,
    /^\s*import\s+[^\n]*["']shiki\/langs\//m,
    "must not statically import shiki/langs/*.mjs",
  );
  assert.doesNotMatch(
    src,
    /^\s*import\s+[^\n]*["']shiki\/themes\//m,
    "must not statically import shiki/themes/*.mjs",
  );
  assert.equal(Object.keys(LANG_LOADERS).length, 32);
  assert.deepEqual(Object.keys(THEME_LOADERS).sort(), [
    "github-dark",
    "github-light",
    "vitesse-dark",
    "vitesse-light",
  ]);
});

test("normalizes aliases for the expanded language set", () => {
  for (const [language, aliases] of Object.entries(languageCases)) {
    assert.equal(normalizeLimitedShikiLanguage(language), language);
    for (const alias of aliases) {
      assert.equal(normalizeLimitedShikiLanguage(alias), language, alias);
    }
    assert.ok(LIMITED_SHIKI_SUPPORTED_LANGUAGES.has(language), language);
  }

  assert.equal(normalizeLimitedShikiLanguage("unknown-language"), "text");
  assert.equal(normalizeLimitedShikiLanguage("c extra"), "c");
  assert.equal(normalizeLimitedShikiLanguage("rust:rust"), "rust");
});

test("lazy per-language and on-demand theme loading only loads requested chunks", async () => {
  const highlighter = await createHighlighter({ themes: ["github-light"] });

  // Initially zero non-builtin languages and only the requested theme are loaded
  const initialLangs = highlighter.getLoadedLanguages();
  assert.ok(!initialLangs.includes("python"));
  assert.ok(!initialLangs.includes("rust"));
  assert.ok(!initialLangs.includes("java"));
  assert.deepEqual(highlighter.getLoadedThemes(), ["github-light"]);

  // Synchronous highlight of an unloaded language safely falls back to plain text without throwing
  const fallbackHtml = highlighter.codeToHtml("def foo(): pass", {
    lang: "python",
    theme: "github-light",
  });
  assert.match(fallbackHtml, /def foo\(\): pass/);

  // Loading python (concurrently via alias + canonical) loads ONLY python, NOT rust/java
  await Promise.all([
    highlighter.loadLanguage("py"),
    highlighter.loadLanguage("python"),
  ]);
  const afterPython = highlighter.getLoadedLanguages();
  assert.ok(afterPython.includes("python"));
  assert.ok(!afterPython.includes("rust"));
  assert.ok(!afterPython.includes("java"));

  // Unsupported language resolves cleanly as no-op
  await highlighter.loadLanguage("not-a-real-lang");

  const pythonHtml = highlighter.codeToHtml("def foo(x):\n    return x + 1", {
    lang: "py",
    theme: "github-light",
  });
  assert.match(pythonHtml, /<span[^>]+style=/);

  // On-demand theme loading loads only the requested theme (not vitesse-*)
  await highlighter.loadTheme("github-dark");
  const themes = highlighter.getLoadedThemes();
  assert.ok(themes.includes("github-light"));
  assert.ok(themes.includes("github-dark"));
  assert.ok(!themes.includes("vitesse-dark"));
  assert.ok(!themes.includes("vitesse-light"));

  const darkPythonHtml = highlighter.codeToHtml("def foo(x): return x", {
    lang: "python",
    theme: "github-dark",
  });
  assert.match(darkPythonHtml, /<span[^>]+style=/);
});

test("highlights every expanded language once loaded on demand", async () => {
  const highlighter = await createHighlighter({ themes: ["github-light"] });
  const samples = {
    c: "int main() { return 0; }",
    cpp: "std::vector<int> values;",
    csharp: "public class Sample {}",
    dart: "void main() {}",
    go: "package main\nfunc main() {}",
    kotlin: "fun main() {}",
    lua: "local value = 1",
    php: "<?php echo 'ok';",
    r: "value <- 1",
    ruby: "puts 'ok'",
    rust: "fn main() {}",
    scala: "object Main extends App {}",
    swift: "let value = 1",
  };

  for (const [language, code] of Object.entries(samples)) {
    await highlighter.loadLanguage(language);
    assert.equal(highlighter.getLanguage(language)?.name, language, language);
    const html = highlighter.codeToHtml(code, {
      lang: language,
      theme: "github-light",
    });
    assert.match(html, /<span[^>]+style=/, language);
  }
});
