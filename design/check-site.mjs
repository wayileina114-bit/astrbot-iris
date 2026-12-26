import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, '..');
const siteDir = path.join(rootDir, 'site');
const assetsDir = path.join(siteDir, 'assets');
const tokensPath = path.join(__dirname, 'tokens.json');

const errors = [];
const ok = [];

function check(label, fn) {
  try {
    const msg = fn();
    ok.push(msg ? `${label}: ${msg}` : label);
  } catch (err) {
    errors.push(`${label}: ${err.message}`);
  }
}

// 1. JS syntax validation
const jsFiles = ['site/app.js', 'site/i18n.js', 'site/optics.js', 'site/boot.js', 'design/build-en-mirror.mjs'];
for (const rel of jsFiles) {
  check(`syntax ${rel}`, () => {
    execFileSync(process.execPath, ['--check', path.join(rootDir, rel)], { stdio: 'pipe' });
  });
}

// 2. HTML CSP ordering & local asset references (including dynamic architecture SVGs)
const indexHtml = fs.readFileSync(path.join(siteDir, 'index.html'), 'utf8');
check('CSP meta precedes boot.js', () => {
  const cspIdx = indexHtml.indexOf('http-equiv="Content-Security-Policy"');
  const bootIdx = indexHtml.indexOf('src="./boot.js"');
  if (cspIdx === -1) throw new Error('missing CSP meta tag');
  if (bootIdx === -1) throw new Error('missing boot.js script tag');
  if (cspIdx > bootIdx) throw new Error('CSP meta appears AFTER boot.js');
});

check('static & dynamic local assets exist', () => {
  const required = [
    'boot.js',
    'site.webmanifest',
    'assets/og-cover.jpg',
    'assets/og-cover-en.jpg',
    'assets/favicon.svg',
    'assets/favicon-32.png',
    'assets/apple-touch-icon.png',
    'assets/architecture-dark.svg',
    'assets/architecture-light.svg',
    'assets/architecture-en-dark.svg',
    'assets/architecture-en-light.svg',
    'assets/hero-banner-dark.svg',
    'assets/hero-banner-light.svg',
    'assets/hero-banner-en-dark.svg',
    'assets/hero-banner-en-light.svg',
  ];
  const refRe = /\b(?:src|href)\s*=\s*["']([^"']+)["']/gi;
  let m;
  while ((m = refRe.exec(indexHtml)) !== null) {
    const ref = m[1].trim();
    if (!ref || /^(?:#|\/\/|data:|mailto:|https?:)/i.test(ref)) continue;
    const clean = decodeURIComponent(ref.split('?')[0].split('#')[0]).replace(/^\/+/, '');
    if (clean) required.push(clean);
  }
  const missing = [...new Set(required)].filter((rel) => !fs.existsSync(path.join(siteDir, rel)));
  if (missing.length) throw new Error(`missing: ${missing.join(', ')}`);
  return `${new Set(required).size} refs verified`;
});

check('no legacy og-cover.png reference', () => {
  if (/og-cover\.png/i.test(indexHtml)) throw new Error('site/index.html still references og-cover.png');
  if (fs.existsSync(path.join(assetsDir, 'og-cover.png'))) throw new Error('site/assets/og-cover.png still exists');
});

check('404.html CSP, local assets & zero external resources', () => {
  const nfPath = path.join(siteDir, '404.html');
  if (!fs.existsSync(nfPath)) throw new Error('missing site/404.html');
  const nfHtml = fs.readFileSync(nfPath, 'utf8');
  const cspIdx = nfHtml.indexOf('http-equiv="Content-Security-Policy"');
  const bootIdx = nfHtml.indexOf('src="./boot.js"');
  if (cspIdx === -1) throw new Error('missing CSP meta tag in 404.html');
  if (bootIdx === -1) throw new Error('missing boot.js in 404.html');
  if (cspIdx > bootIdx) throw new Error('CSP meta appears AFTER boot.js in 404.html');
  const assetRe = /<(?:script|link|img)\b[^>]*(?:src|href)\s*=\s*["']([^"']+)["'][^>]*>/gi;
  let m;
  let localCount = 0;
  while ((m = assetRe.exec(nfHtml)) !== null) {
    const ref = m[1].trim();
    if (/^(?:https?:)?\/\//i.test(ref)) throw new Error(`external resource in 404.html: ${ref}`);
    const clean = decodeURIComponent(ref.split('?')[0].split('#')[0]).replace(/^\/+/, '');
    if (clean && !fs.existsSync(path.join(siteDir, clean))) {
      throw new Error(`missing asset referenced by 404.html: ${clean}`);
    }
    localCount += 1;
  }
  return `${localCount} local asset refs clean`;
});

check('SoftwareSourceCode JSON-LD valid', () => {
  const m = indexHtml.match(/<script\s+type="application\/ld\+json"\s*>([\s\S]*?)<\/script>/i);
  if (!m) throw new Error('missing application/ld+json block in site/index.html');
  const parsed = JSON.parse(m[1]);
  if (parsed['@type'] !== 'SoftwareSourceCode') {
    throw new Error(`expected @type=SoftwareSourceCode, got ${parsed['@type']}`);
  }
  if (!parsed.codeRepository || !String(parsed.codeRepository).includes('astrbot-iris')) {
    throw new Error('JSON-LD missing valid codeRepository');
  }
  return `${parsed.name} v${parsed.softwareVersion}`;
});

check('release-status.json valid JSON', () => {
  const rsPath = path.join(siteDir, 'release-status.json');
  if (!fs.existsSync(rsPath)) return 'not present (optional)';
  const parsed = JSON.parse(fs.readFileSync(rsPath, 'utf8'));
  if (typeof parsed !== 'object' || parsed === null) throw new Error('invalid JSON object');
  return `available=${Boolean(parsed.available)}`;
});

check('pages.yml embedded Node scripts syntax', () => {
  const pagesPath = path.join(rootDir, '.github', 'workflows', 'pages.yml');
  if (!fs.existsSync(pagesPath)) return 'pages.yml not present';
  const yml = fs.readFileSync(pagesPath, 'utf8');
  const blocks = [...yml.matchAll(/node - <<'JS'\r?\n([\s\S]*?)\r?\n\s*JS/g)];
  if (!blocks.length) throw new Error('no embedded JS blocks found in pages.yml');
  blocks.forEach((m, idx) => {
    try {
      // eslint-disable-next-line no-new-func
      new Function(m[1]);
    } catch (err) {
      throw new Error(`block #${idx + 1}: ${err.message}`);
    }
  });
  return `${blocks.length} embedded JS block(s) valid`;
});

// 3. SVG basic XML validity & deprecated light hex ban
const BANNED_LIGHT_HEX = ['#0a8aa3', '#5a67e8', '#0f8241', '#9a5b14'];
const svgFiles = fs.readdirSync(assetsDir).filter((f) => f.endsWith('.svg')).sort();
check('hreflang & site.webmanifest valid', () => {
  for (const lang of ['zh-CN', 'en', 'x-default']) {
    if (!indexHtml.includes(`hreflang="${lang}"`)) {
      throw new Error(`missing hreflang="${lang}" in site/index.html`);
    }
  }
  const manifest = JSON.parse(fs.readFileSync(path.join(siteDir, 'site.webmanifest'), 'utf8'));
  if (!manifest.name || !Array.isArray(manifest.icons) || manifest.icons.length < 2) {
    throw new Error('site.webmanifest missing name or icons');
  }
  for (const icon of manifest.icons) {
    const rel = String(icon.src || '').replace(/^\.\//, '');
    if (!rel || !fs.existsSync(path.join(siteDir, rel))) {
      throw new Error(`site.webmanifest icon missing: ${icon.src}`);
    }
  }
  return `3 hreflang tags + ${manifest.icons.length} manifest icons valid`;
});

check('SVG banned legacy color, title & weight check', () => {
  const hits = [];
  const badWeightRe = /font-weight="(?:550|650|680|750)"/;
  for (const name of svgFiles) {
    const txt = fs.readFileSync(path.join(assetsDir, name), 'utf8');
    if (name.includes('light')) {
      const lower = txt.toLowerCase();
      for (const hex of BANNED_LIGHT_HEX) {
        if (lower.includes(hex)) hits.push(`${name} contains ${hex}`);
      }
    }
    if (!txt.includes('<svg') || !txt.includes('</svg>')) {
      hits.push(`${name} missing root <svg> tags`);
    }
    if (!txt.includes('<title>')) {
      hits.push(`${name} missing accessible <title>`);
    }
    if (badWeightRe.test(txt)) {
      hits.push(`${name} contains non-standard font-weight`);
    }
  }
  if (hits.length) throw new Error(hits.join('; '));
  return `${svgFiles.length} SVGs clean (titles, weights & light palette)`;
});

// Dry-run build-en-mirror.mjs in a disposable temp dir
const enMirrorMod = await import(pathToFileURL(path.join(__dirname, 'build-en-mirror.mjs')).href);
try {
  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'iris-en-mirror-'));
  try {
    fs.copyFileSync(path.join(siteDir, 'index.html'), path.join(tmpRoot, 'index.html'));
    fs.copyFileSync(path.join(siteDir, 'i18n.js'), path.join(tmpRoot, 'i18n.js'));
    fs.copyFileSync(path.join(siteDir, 'sitemap.xml'), path.join(tmpRoot, 'sitemap.xml'));
    const { enIndexPath, sitemapPath } = await enMirrorMod.buildEnMirror(tmpRoot);
    const enHtml = fs.readFileSync(enIndexPath, 'utf8');
    const smXml = fs.readFileSync(sitemapPath, 'utf8');
    if (!enHtml.includes('<html lang="en"')) throw new Error('en/index.html missing lang="en"');
    if (!enHtml.includes('og-cover-en.jpg')) throw new Error('en/index.html missing og-cover-en.jpg');
    if (!enHtml.includes('href="../styles.css"') || !enHtml.includes('src="../boot.js"')) {
      throw new Error('en/index.html did not rewrite relative ./ paths to ../');
    }
    // Ensure zero stray CJK in visible HTML outside comments/code/filenames
    const visibleOnly = enHtml
      .replace(/<script[\s\S]*?<\/script>/gi, '')
      .replace(/<style[\s\S]*?<\/style>/gi, '')
      .replace(/<code[\s\S]*?<\/code>/gi, '')
      .replace(/<!--[\s\S]*?-->/g, '')
      .replace(/更新Iris\.bat/g, '')
      .replace(/<[^>]+>/g, ' ');
    const cjk = visibleOnly.match(/[\u4e00-\u9fff]+/g);
    if (cjk) {
      throw new Error(`en/index.html still has untranslated CJK text: ${cjk.slice(0, 8).join(', ')}`);
    }
    if (!smXml.includes('/astrbot-iris/en/') || !smXml.includes('hreflang="en"')) {
      throw new Error('bilingual sitemap.xml missing /en/ or hreflang');
    }
    ok.push('build-en-mirror.mjs dry-run: zero-FOUC /en/index.html (0 stray CJK) + bilingual sitemap valid');
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
} catch (err) {
  errors.push(`build-en-mirror.mjs dry-run: ${err.message}`);
}

// 4. Asset byte budgets
function walkSize(dir) {
  let total = 0;
  let largest = { file: '', size: 0 };
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      const sub = walkSize(full);
      total += sub.total;
      if (sub.largest.size > largest.size) largest = sub.largest;
    } else {
      const size = fs.statSync(full).size;
      total += size;
      if (/\.(?:png|jpe?g|webp|gif|svg)$/i.test(entry.name) && size > largest.size) {
        largest = { file: path.relative(rootDir, full).replace(/\\/g, '/'), size };
      }
    }
  }
  return { total, largest };
}

check('site byte budget', () => {
  const { total, largest } = walkSize(siteDir);
  const MAX_SITE = 900 * 1024;
  const MAX_IMG = 200 * 1024;
  if (total > MAX_SITE) throw new Error(`site/ total ${total} B exceeds ${MAX_SITE} B`);
  if (largest.size > MAX_IMG) throw new Error(`${largest.file} (${largest.size} B) exceeds ${MAX_IMG} B`);
  return `total ${(total / 1024).toFixed(1)} KB, largest image ${largest.file} (${(largest.size / 1024).toFixed(1)} KB)`;
});

// 5. I18N symmetry & placeholder parity
const i18nMod = await import(pathToFileURL(path.join(siteDir, 'i18n.js')).href);
check('I18N.zh vs I18N.en symmetry & placeholders', () => {
  const extractVars = (s) => [...String(s).matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort().join(',');
  const problems = [];
  let keyCount = 0;

  function walk(a, b, prefix) {
    if (Array.isArray(a) || Array.isArray(b)) {
      if (!Array.isArray(a) || !Array.isArray(b)) {
        problems.push(`${prefix}: array/non-array mismatch`);
        return;
      }
      if (a.length !== b.length) {
        problems.push(`${prefix}: length zh=${a.length} vs en=${b.length}`);
        return;
      }
      for (let i = 0; i < a.length; i += 1) walk(a[i], b[i], `${prefix}[${i}]`);
      return;
    }
    if (a && typeof a === 'object' && b && typeof b === 'object') {
      const aKeys = Object.keys(a).sort();
      const bKeys = Object.keys(b).sort();
      for (const k of aKeys) if (!(k in b)) problems.push(`${prefix}.${k}: missing in en`);
      for (const k of bKeys) if (!(k in a)) problems.push(`${prefix}.${k}: missing in zh`);
      for (const k of aKeys) if (k in b) walk(a[k], b[k], prefix ? `${prefix}.${k}` : k);
      return;
    }
    keyCount += 1;
    if (typeof a !== typeof b) {
      problems.push(`${prefix}: type zh=${typeof a} vs en=${typeof b}`);
    } else if (typeof a === 'string') {
      const va = extractVars(a);
      const vb = extractVars(b);
      if (va !== vb) problems.push(`${prefix}: placeholders zh={${va}} vs en={${vb}}`);
    }
  }

  walk(i18nMod.I18N.zh, i18nMod.I18N.en, '');
  if (problems.length) throw new Error(problems.slice(0, 12).join('; '));
  return `${keyCount} leaf entries symmetric`;
});

check('6 console tabs & dock parity', () => {
  const expected = ['memory', 'desk', 'mri', 'routing', 'life', 'studio'];
  const htmlTabs = [...indexHtml.matchAll(/data-console-tab="([a-z0-9_-]+)"/g)].map((m) => m[1]);
  if (htmlTabs.join(',') !== expected.join(',')) {
    throw new Error(`HTML console tabs mismatch: got [${htmlTabs.join(',')}], expected [${expected.join(',')}]`);
  }
  for (const lang of ['zh', 'en']) {
    const i18nTabs = Object.keys(i18nMod.I18N[lang].console.tabs);
    if (i18nTabs.join(',') !== expected.join(',')) {
      throw new Error(`I18N.${lang}.console.tabs mismatch: [${i18nTabs.join(',')}]`);
    }
    const dockTabs = i18nMod.I18N[lang].hero.dockItems.map((d) => d.tab);
    if (dockTabs.join(',') !== expected.join(',')) {
      throw new Error(`I18N.${lang}.hero.dockItems mismatch: [${dockTabs.join(',')}]`);
    }
  }
  return `${expected.length} tabs synced across HTML, i18n & Hero Dock`;
});

// 6. Static WCAG AA contrast checks from design/tokens.json
const tokens = JSON.parse(fs.readFileSync(tokensPath, 'utf8'));
const hexToRgb = (h) => {
  const clean = h.replace('#', '');
  return [0, 2, 4].map((i) => parseInt(clean.slice(i, i + 2), 16));
};
const relLum = (rgb) => {
  const ch = (c) => {
    const v = c / 255;
    return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * ch(rgb[0]) + 0.7152 * ch(rgb[1]) + 0.0722 * ch(rgb[2]);
};
const contrast = (c1, c2) => {
  const l1 = relLum(c1);
  const l2 = relLum(c2);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
};
const mixRgb = (fg, bg, alpha) => fg.map((c, i) => Math.round(c * alpha + bg[i] * (1 - alpha)));

check('WCAG contrast assertions (tokens.json)', () => {
  const tones = ['indigo', 'gold', 'cyan', 'ok', 'warn', 'err', 'violet', 'rose'];
  const fails = [];
  for (const mode of ['dark', 'light']) {
    const t = tokens[mode];
    const surf = hexToRgb(t.surface);
    const canvas = hexToRgb(t.canvas);
    for (const tk of ['textPrimary', 'textSecondary', 'textMuted']) {
      const rSurf = contrast(hexToRgb(t[tk]), surf);
      const rCanv = contrast(hexToRgb(t[tk]), canvas);
      if (rSurf < 4.5 || rCanv < 4.5) {
        fails.push(`${mode}.${tk} surf=${rSurf.toFixed(2)} canvas=${rCanv.toFixed(2)}`);
      }
    }
    const rThumb = contrast(hexToRgb(t.textInverse), hexToRgb(t.indigo));
    if (rThumb < 3.0) fails.push(`${mode} switch thumb=${rThumb.toFixed(2)}`);
    for (const tone of tones) {
      const fg = hexToRgb(t[tone]);
      const pillBg = mixRgb(fg, surf, 0.11);
      const r = contrast(fg, pillBg);
      if (r < 4.5) fails.push(`${mode}.tone-pill.${tone}=${r.toFixed(2)}`);
    }
  }
  if (fails.length) throw new Error(fails.join('; '));
  return 'all text, switch thumb & tone-pill pairs >= AA';
});

// 7. No raw innerHTML / eval in site JS
check('zero unsafe DOM sinks in site JS', () => {
  const sinkRe = /\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval)\b/;
  const hits = [];
  for (const rel of jsFiles.filter((f) => f.startsWith('site/'))) {
    const txt = fs.readFileSync(path.join(rootDir, rel), 'utf8');
    const lines = txt.split(/\r?\n/);
    lines.forEach((line, idx) => {
      if (sinkRe.test(line) && !line.trim().startsWith('//')) {
        hits.push(`${rel}:${idx + 1}`);
      }
    });
  }
  if (hits.length) throw new Error(hits.join(', '));
});

for (const line of ok) console.log(`[check-site] OK: ${line}`);
if (errors.length) {
  console.error('[check-site] FAILED:');
  for (const err of errors) console.error(`  - ${err}`);
  process.exit(1);
}
console.log(`[check-site] All ${ok.length} checks passed.`);
