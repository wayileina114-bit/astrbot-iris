import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, '..');

function parseArgs(argv) {
  let siteDir = path.join(rootDir, 'site');
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--site-dir' && argv[i + 1]) {
      siteDir = path.resolve(argv[i + 1]);
      i += 1;
    }
  }
  return { siteDir };
}

function getByPath(obj, keyPath) {
  return String(keyPath).split('.').reduce((acc, part) => (acc && part in acc ? acc[part] : undefined), obj);
}

function escHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function escAttr(str) {
  return escHtml(str).replace(/"/g, '&quot;');
}

export async function buildEnMirror(siteDir) {
  const indexPath = path.join(siteDir, 'index.html');
  const i18nPath = path.join(siteDir, 'i18n.js');
  const sitemapPath = path.join(siteDir, 'sitemap.xml');

  const html = fs.readFileSync(indexPath, 'utf8');
  const eol = html.includes('\r\n') ? '\r\n' : '\n';
  const i18nMod = await import(pathToFileURL(i18nPath).href);
  const en = i18nMod.I18N.en;
  if (!en || !en.meta) {
    throw new Error('I18N.en missing from site/i18n.js');
  }

  const enOgAlt = 'AstrBot-Iris cover card: verifiable long-term memory, Shared Desk, Subconscious MRI, and multi-model routing with Iris Observatory graphics';
  const baseUrl = 'https://wayileina114-bit.github.io/astrbot-iris/';
  const enUrl = `${baseUrl}en/`;

  let out = html;

  // 1. HTML lang & head metadata
  out = out.replace(/<html\s+lang="zh-CN"/i, '<html lang="en"');
  out = out.replace(/<title>[^<]*<\/title>/i, `<title>${escHtml(en.meta.title)}</title>`);
  out = out.replace(
    /(<meta\s+name="description"\s+content=")[^"]*(")/i,
    `$1${escAttr(en.meta.description)}$2`,
  );
  out = out.replace(
    /(<link\s+rel="canonical"\s+href=")[^"]*(")/i,
    `$1${enUrl}$2`,
  );
  out = out.replace(
    /(<meta\s+property="og:title"\s+content=")[^"]*(")/i,
    `$1${escAttr(en.meta.title)}$2`,
  );
  out = out.replace(
    /(<meta\s+property="og:description"\s+content=")[^"]*(")/i,
    `$1${escAttr(en.meta.description)}$2`,
  );
  out = out.replace(
    /(<meta\s+property="og:url"\s+content=")[^"]*(")/i,
    `$1${enUrl}$2`,
  );
  out = out.replace(
    /(content="https:\/\/[^"]*\/assets\/)og-cover\.jpg((?:\?v=[^"]*)?")/g,
    '$1og-cover-en.jpg$2',
  );
  out = out.replace(
    /(<meta\s+property="og:image:alt"\s+content=")[^"]*(")/i,
    `$1${escAttr(enOgAlt)}$2`,
  );
  out = out.replace(
    /(<meta\s+property="og:locale"\s+content=")zh_CN(")/i,
    '$1en_US$2',
  );
  out = out.replace(
    /(<meta\s+property="og:locale:alternate"\s+content=")en_US(")/i,
    '$1zh_CN$2',
  );
  out = out.replace(
    /(<meta\s+name="twitter:title"\s+content=")[^"]*(")/i,
    `$1${escAttr(en.meta.title)}$2`,
  );
  out = out.replace(
    /(<meta\s+name="twitter:description"\s+content=")[^"]*(")/i,
    `$1${escAttr(en.meta.description)}$2`,
  );
  out = out.replace(
    /(<meta\s+name="twitter:image:alt"\s+content=")[^"]*(")/i,
    `$1${escAttr(enOgAlt)}$2`,
  );

  // 2. Rewrite relative ./ asset URLs to ../ for /en/ subdirectory
  out = out.replace(/\b(href|src)="\.\/([^"]+)"/g, '$1="../$2"');

  // 3. Pre-populate every data-i18n element text with I18N.en (zero Chinese FOUC)
  out = out.replace(
    /(<[a-z0-9-]+\b[^>]*\bdata-i18n="([^"]+)"[^>]*>)([^<]*)(<\/[a-z0-9-]+>)/gi,
    (full, openTag, key, _inner, closeTag) => {
      const val = getByPath(en, key);
      return typeof val === 'string' ? `${openTag}${escHtml(val)}${closeTag}` : full;
    },
  );

  // 4. Pre-populate data-i18n-aria aria-label attributes
  out = out.replace(
    /(<[a-z0-9-]+\b[^>]*\bdata-i18n-aria="([^"]+)"[^>]*>)/gi,
    (tag, _full, key) => {
      const val = getByPath(en, key);
      if (typeof val !== 'string') return tag;
      if (/\baria-label="[^"]*"/i.test(tag)) {
        return tag.replace(/\baria-label="[^"]*"/i, `aria-label="${escAttr(val)}"`);
      }
      return tag.replace(/>$/, ` aria-label="${escAttr(val)}">`);
    },
  );

  // 5. Localize hero title lines, theme/menu controls, lang buttons, and noscript arch SVG
  out = out.replace(
    /(<h1\b[^>]*\bid="hero-title"[^>]*>)[\s\S]*?(<\/h1>)/i,
    `$1<span class="hero-title-line">${escHtml(en.hero.titleLine1)}</span><br><span class="hero-title-line shimmer-text">${escHtml(en.hero.titleLine2)}</span>$2`,
  );
  out = out.replace(
    /(<span\b[^>]*\bid="theme-label"[^>]*>)[^<]*(<\/span>)/i,
    `$1${escHtml(en.nav.themeLight)}$2`,
  );
  out = out.replace(
    /(<button\b[^>]*\bid="theme-toggle"[^>]*\baria-label=")[^"]*(")/i,
    `$1${escAttr(en.nav.themeToLight)}$2`,
  );
  out = out.replace(
    /(<button\b[^>]*\bid="mobile-menu-btn"[^>]*\baria-label=")[^"]*(")/i,
    `$1${escAttr(en.nav.menuOpen)}$2`,
  );
  out = out.replace(
    /(<button\b[^>]*\bid="lang-zh"[^>]*\baria-pressed=")true(")/i,
    '$1false$2',
  );
  out = out.replace(
    /(<button\b[^>]*\bid="lang-en"[^>]*\baria-pressed=")false(")/i,
    '$1true$2',
  );
  out = out.replace(
    /(<span\b[^>]*\bid="console-win-title"[^>]*>)[^<]*(<\/span>)/i,
    `$1${escHtml(en.console.winTitleDark)}$2`,
  );
  out = out.replace(
    /(<span\b[^>]*\bid="arch-asset-label"[^>]*>)[^<]*(<\/span>)/i,
    '$1./assets/architecture-en-dark.svg$2',
  );
  out = out.replace(
    /\.\.\/assets\/architecture-dark\.svg/g,
    '../assets/architecture-en-dark.svg',
  );
  out = out.replace(
    /(<img\b[^>]*class="arch-img"[^>]*\balt=")[^"]*(")/gi,
    `$1${escAttr(en.arch.svgAlt)}$2`,
  );
  out = out.replace(
    /(<span\b[^>]*\bid="cooldown-text"[^>]*>)[^<]*(<\/span>)/i,
    `$1${escHtml(en.console.routing.healthyBadge)}$2`,
  );
  out = out.replace(
    /<p><strong>Release 快速安装（已禁用 JavaScript） \/ Quick install \(JS disabled\):<\/strong><\/p>/i,
    '<p><strong>Release quick install (JavaScript disabled):</strong></p>',
  );

  // Strip any remaining Chinese characters in visible fallback text (check cleanly)
  const enDir = path.join(siteDir, 'en');
  fs.mkdirSync(enDir, { recursive: true });
  const enIndexPath = path.join(enDir, 'index.html');
  fs.writeFileSync(enIndexPath, out, 'utf8');

  // 6. Upgrade sitemap.xml with bilingual / and /en/ entries + xhtml:link hreflang
  const oldSitemap = fs.existsSync(sitemapPath) ? fs.readFileSync(sitemapPath, 'utf8') : '';
  const smEol = oldSitemap.includes('\r\n') ? '\r\n' : '\n';
  const lastmodMatch = oldSitemap.match(/<lastmod>([^<]+)<\/lastmod>/);
  const lastmodLine = lastmodMatch ? `${smEol}    <lastmod>${lastmodMatch[1].trim()}</lastmod>` : '';
  const alternates = [
    `    <xhtml:link rel="alternate" hreflang="zh-CN" href="${baseUrl}"/>`,
    `    <xhtml:link rel="alternate" hreflang="en" href="${enUrl}"/>`,
    `    <xhtml:link rel="alternate" hreflang="x-default" href="${baseUrl}"/>`,
  ].join(smEol);

  const newSitemap = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">',
    '  <url>',
    `    <loc>${baseUrl}</loc>${lastmodLine}`,
    alternates,
    '  </url>',
    '  <url>',
    `    <loc>${enUrl}</loc>${lastmodLine}`,
    alternates,
    '  </url>',
    '</urlset>',
    '',
  ].join(smEol);

  fs.writeFileSync(sitemapPath, newSitemap, 'utf8');
  return { enIndexPath, sitemapPath };
}

if (process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url))) {
  const { siteDir } = parseArgs(process.argv.slice(2));
  const res = await buildEnMirror(siteDir);
  console.log(`[build-en-mirror] Generated ${path.relative(rootDir, res.enIndexPath)} and updated ${path.relative(rootDir, res.sitemapPath)}`);
}
