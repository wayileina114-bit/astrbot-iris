import { I18N, REPO_URL } from './i18n.js';
import {
  initOptics,
  mountObservatory,
  animateThemeTransition,
  animateNumber,
  emitSparkles,
  refreshOptics,
  bindSpecular,
} from './optics.js';

const STORAGE_LANG_KEY = 'astrbot_iris_lang';
const STORAGE_THEME_KEY = 'astrbot_iris_theme';

const VALID_THEMES = new Set(['dark', 'light']);
const VALID_TABS = new Set(['memory', 'desk', 'mri', 'routing', 'life', 'studio']);
const VALID_LENSES = new Set(['resonance', 'associative', 'sleep']);
const VALID_INSTALL_TABS = new Set(['release', 'update', 'source']);
const VALID_OS = new Set(['win', 'unix']);
const VALID_MEMORIES = new Set(['mem-1', 'mem-2', 'mem-3', 'mem-4']);
const VALID_DESK_FILTERS = new Set(['all', 'note', 'capsule']);
const VALID_DESKS = new Set(['desk-1', 'desk-2', 'desk-3', 'desk-4']);
const VALID_NODES = new Set(['n1', 'n2', 'n3', 'n4', 'n5', 'n6', 'n7']);
const VALID_LIFE_SCENES = new Set(['morning', 'afternoon', 'night']);
const VALID_STUDIO_MODES = new Set(['card', 'meme', 'social']);
const VALID_CARD_VIEWS = new Set(['derivation', 'takeaway']);
const VALID_MEME_SCENARIOS = new Set(['comfort', 'celebrate', 'tease']);
const VALID_ATLAS_FILTERS = new Set(['all', 'soul', 'console', 'studio', 'ops']);

function isEnMirrorPath() {
  return /(?:^|\/)en(?:\/(?:index\.html)?)?$/i.test(window.location.pathname || '');
}

function resolveSiteAssetUrl(relPath) {
  try {
    return new URL(relPath, import.meta.url).href;
  } catch {
    return relPath;
  }
}

function readStorage(key) {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStorage(key, value) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Ignore storage failures in private browsing modes.
  }
}

function sniffLang() {
  const navLang = String(navigator.language || (navigator.languages && navigator.languages[0]) || '').trim().toLowerCase();
  return navLang.startsWith('zh') ? 'zh' : navLang ? 'en' : 'zh';
}

function sniffTheme() {
  if (window.matchMedia?.('(prefers-color-scheme: light)').matches) return 'light';
  return 'dark';
}

function sniffOs() {
  const raw = (
    navigator.userAgentData?.platform ||
    navigator.platform ||
    navigator.userAgent ||
    ''
  ).toLowerCase();
  return raw.includes('win') ? 'win' : 'unix';
}

function normalizeLang(raw) {
  if (typeof raw !== 'string') return null;
  const val = raw.trim().toLowerCase();
  if (/^zh(?:[-_][a-z0-9]+)*$/.test(val)) return 'zh';
  if (/^en(?:[-_][a-z0-9]+)*$/.test(val)) return 'en';
  return null;
}

function normalizeTheme(raw) {
  if (typeof raw !== 'string') return null;
  const val = raw.trim().toLowerCase();
  return VALID_THEMES.has(val) ? val : null;
}

function normalizeEnum(raw, validSet) {
  if (typeof raw !== 'string') return null;
  const val = raw.trim().toLowerCase();
  return validSet.has(val) ? val : null;
}

function resolveInitialState() {
  const params = new URLSearchParams(window.location.search);
  const qLang = normalizeLang(params.get('lang'));
  const qTheme = normalizeTheme(params.get('theme'));
  const qTab = normalizeEnum(params.get('tab'), VALID_TABS);
  const qLens = normalizeEnum(params.get('lens'), VALID_LENSES);
  const qInstall = normalizeEnum(params.get('install'), VALID_INSTALL_TABS);
  const qOs = normalizeEnum(params.get('os'), VALID_OS);
  const qMem = normalizeEnum(params.get('mem'), VALID_MEMORIES);
  const qDeskFilter = normalizeEnum(params.get('dfilter'), VALID_DESK_FILTERS);
  const qDesk = normalizeEnum(params.get('desk'), VALID_DESKS);
  const qNode = normalizeEnum(params.get('node'), VALID_NODES);
  const qLife = normalizeEnum(params.get('life'), VALID_LIFE_SCENES);
  const qStudio = normalizeEnum(params.get('studio'), VALID_STUDIO_MODES);
  const qCard = normalizeEnum(params.get('card'), VALID_CARD_VIEWS);
  const qMeme = normalizeEnum(params.get('meme'), VALID_MEME_SCENARIOS);
  const qAtlas = normalizeEnum(params.get('atlas'), VALID_ATLAS_FILTERS);
  const qOutage = params.get('outage') === '1';

  const storedLang = normalizeLang(readStorage(STORAGE_LANG_KEY));
  const storedTheme = normalizeTheme(readStorage(STORAGE_THEME_KEY));

  return {
    lang: qLang || (isEnMirrorPath() ? 'en' : null) || storedLang || sniffLang(),
    theme: qTheme || storedTheme || sniffTheme(),
    consoleTab: qTab || 'memory',
    selectedMemoryId: qMem || 'mem-1',
    deskFilter: qDeskFilter || 'all',
    selectedDeskId: qDesk || 'desk-3',
    mriLens: qLens || 'resonance',
    selectedNodeId: qNode || 'n1',
    simulateOutage: qOutage,
    lifeSceneId: qLife || 'afternoon',
    studioMode: qStudio || 'card',
    cardView: qCard || 'derivation',
    memeScenarioId: qMeme || 'comfort',
    atlasFilter: qAtlas || 'all',
    installTab: qInstall || 'release',
    updateOs: qOs || sniffOs(),
  };
}

const initial = resolveInitialState();

const state = {
  lang: initial.lang,
  theme: initial.theme,
  consoleTab: initial.consoleTab,
  selectedMemoryId: initial.selectedMemoryId,
  showVerify: true,
  highlightDelta: false,
  deskFilter: initial.deskFilter,
  selectedDeskId: initial.selectedDeskId,
  openedCapsules: new Set(),
  mriLens: initial.mriLens,
  selectedNodeId: initial.selectedNodeId,
  simulateOutage: initial.simulateOutage,
  cooldownSec: initial.simulateOutage ? 18 : 0,
  cooldownTimer: null,
  activeRouteLane: null,
  routeTiers: {
    chat: 'flagship',
    recall: 'balanced',
    diary: 'balanced',
    media: 'local',
  },
  lifeSceneId: initial.lifeSceneId,
  studioMode: initial.studioMode,
  cardView: initial.cardView,
  memeScenarioId: initial.memeScenarioId,
  qzoneDraftApproved: false,
  atlasFilter: initial.atlasFilter,
  releaseStatus: null,
  selectedLayerId: 'layer-core',
  pluginFilter: 'all',
  installTab: initial.installTab,
  updateOs: initial.updateOs,
  lastFocusBeforeLightbox: null,
};

let observatory = null;

/* Cached DOM refs built once per language for zero-jank in-place patching */
const dom = {
  dock: null,
  memory: null,
  desk: null,
  mri: null,
  routing: null,
  life: null,
  studio: null,
  atlas: null,
  arch: null,
  plugins: null,
};

function getByPath(obj, path) {
  return path.split('.').reduce((acc, part) => (acc && part in acc ? acc[part] : undefined), obj);
}

function formatTemplate(str, vars = {}) {
  return String(str).replace(/\{(\w+)\}/g, (_, key) => (key in vars ? String(vars[key]) : `{${key}}`));
}

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, val] of Object.entries(attrs)) {
    if (key === 'className') {
      node.className = val;
    } else if (key === 'textContent') {
      node.textContent = val;
    } else if (key.startsWith('on') && typeof val === 'function') {
      node.addEventListener(key.slice(2).toLowerCase(), val);
    } else if (val !== undefined && val !== null) {
      node.setAttribute(key, String(val));
    }
  }
  for (const child of children) {
    if (child === null || child === undefined) continue;
    node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
  }
  return node;
}

function svgEl(tag, attrs = {}) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, val] of Object.entries(attrs)) {
    node.setAttribute(key, String(val));
  }
  return node;
}

function dict() {
  return I18N[state.lang] || I18N.zh;
}

function announce(message) {
  const region = document.getElementById('live-announcer');
  if (!region || !message) return;
  region.textContent = '';
  requestAnimationFrame(() => {
    region.textContent = message;
  });
}

function buildViewUrl() {
  const url = new URL(window.location.href);
  const params = new URLSearchParams();
  params.set('lang', state.lang);
  params.set('theme', state.theme);
  params.set('tab', state.consoleTab);
  if (state.consoleTab === 'memory' && state.selectedMemoryId !== 'mem-1') {
    params.set('mem', state.selectedMemoryId);
  }
  if (state.consoleTab === 'desk') {
    if (state.deskFilter !== 'all') params.set('dfilter', state.deskFilter);
    if (state.selectedDeskId !== 'desk-3') params.set('desk', state.selectedDeskId);
  }
  if (state.consoleTab === 'mri' || state.mriLens !== 'resonance') {
    params.set('lens', state.mriLens);
    if (state.selectedNodeId !== 'n1') params.set('node', state.selectedNodeId);
  }
  if (state.consoleTab === 'routing' && state.simulateOutage) {
    params.set('outage', '1');
  }
  if (state.consoleTab === 'life' && state.lifeSceneId !== 'afternoon') {
    params.set('life', state.lifeSceneId);
  }
  if (state.consoleTab === 'studio') {
    if (state.studioMode !== 'card') params.set('studio', state.studioMode);
    if (state.studioMode === 'card' && state.cardView !== 'derivation') params.set('card', state.cardView);
    if (state.studioMode === 'meme' && state.memeScenarioId !== 'comfort') params.set('meme', state.memeScenarioId);
  }
  if (state.atlasFilter !== 'all') {
    params.set('atlas', state.atlasFilter);
  }
  if (state.installTab !== 'release') {
    params.set('install', state.installTab);
  }
  params.set('os', state.updateOs);
  url.search = params.toString();
  url.hash = '';
  return url;
}

function syncUrlState({ push = false } = {}) {
  try {
    const nextUrl = buildViewUrl().toString();
    if (push && nextUrl !== window.location.href) {
      window.history.pushState(null, '', nextUrl);
    } else {
      window.history.replaceState(null, '', nextUrl);
    }
  } catch {
    // Ignore history API restrictions in opaque file:// contexts.
  }
}

function getArchAssetRelPath() {
  const langSuffix = state.lang === 'en' ? '-en' : '';
  return `./assets/architecture${langSuffix}-${state.theme}.svg`;
}

function getArchAssetPath() {
  return resolveSiteAssetUrl(getArchAssetRelPath());
}

function syncThemeAndAssets({ immediate = false } = {}) {
  const t = dict();
  document.documentElement.setAttribute('data-theme', state.theme);
  document.documentElement.setAttribute('lang', state.lang === 'en' ? 'en' : 'zh-CN');

  const metaTheme = document.querySelector('meta[name="theme-color"]');
  if (metaTheme) {
    metaTheme.setAttribute('content', state.theme === 'light' ? '#ECEAE6' : '#0D0F16');
  }

  const sunIcon = document.getElementById('theme-icon-sun');
  const moonIcon = document.getElementById('theme-icon-moon');
  const themeLabel = document.getElementById('theme-label');
  const themeBtn = document.getElementById('theme-toggle');
  const isLight = state.theme === 'light';

  if (sunIcon && moonIcon) {
    sunIcon.toggleAttribute('hidden', isLight);
    moonIcon.toggleAttribute('hidden', !isLight);
  }
  if (themeLabel) {
    themeLabel.textContent = isLight ? t.nav.themeDark : t.nav.themeLight;
  }
  if (themeBtn) {
    themeBtn.setAttribute('aria-label', isLight ? t.nav.themeToDark : t.nav.themeToLight);
  }

  const winTitle = document.getElementById('console-win-title');
  if (winTitle) {
    winTitle.textContent = isLight ? t.console.winTitleLight : t.console.winTitleDark;
  }

  const langZh = document.getElementById('lang-zh');
  const langEn = document.getElementById('lang-en');
  if (langZh && langEn) {
    langZh.setAttribute('aria-pressed', String(state.lang === 'zh'));
    langEn.setAttribute('aria-pressed', String(state.lang === 'en'));
  }

  const archPath = getArchAssetPath();
  const archRelLabel = getArchAssetRelPath();
  const archImg = document.getElementById('arch-img');
  const archLabel = document.getElementById('arch-asset-label');
  const lightbox = document.getElementById('arch-lightbox');
  const lightboxImg = document.getElementById('arch-lightbox-img');
  if (archImg) {
    archImg.hidden = false;
    archImg.setAttribute('src', archPath);
    archImg.setAttribute('alt', t.arch.svgAlt);
  }
  if (archLabel) {
    archLabel.textContent = archRelLabel;
  }
  if (lightboxImg && lightbox && (lightbox.open || lightbox.hasAttribute('open'))) {
    lightboxImg.setAttribute('src', archPath);
    lightboxImg.setAttribute('alt', t.arch.svgAlt);
  }

  if (observatory) {
    observatory.setTheme(state.theme, immediate ? { immediate: true } : undefined);
  }
}

function applyStaticI18n() {
  const t = dict();
  document.title = t.meta.title;
  const desc = document.querySelector('meta[name="description"]');
  if (desc) desc.setAttribute('content', t.meta.description);

  document.querySelectorAll('[data-i18n]').forEach((node) => {
    const key = node.getAttribute('data-i18n');
    const val = getByPath(t, key);
    if (typeof val === 'string') {
      node.textContent = val;
    }
  });

  document.querySelectorAll('[data-i18n-aria]').forEach((node) => {
    const key = node.getAttribute('data-i18n-aria');
    const val = getByPath(t, key);
    if (typeof val === 'string') {
      node.setAttribute('aria-label', val);
    }
  });

  const heroTitle = document.getElementById('hero-title');
  if (heroTitle) {
    heroTitle.textContent = '';
    if (t.hero.titleLine1 && t.hero.titleLine2) {
      heroTitle.appendChild(el('span', { className: 'hero-title-line', textContent: t.hero.titleLine1 }));
      heroTitle.appendChild(document.createElement('br'));
      heroTitle.appendChild(el('span', { className: 'hero-title-line shimmer-text', textContent: t.hero.titleLine2 }));
    } else {
      heroTitle.textContent = t.hero.title;
    }
  }

  const menuBtn = document.getElementById('mobile-menu-btn');
  if (menuBtn) {
    const expanded = menuBtn.getAttribute('aria-expanded') === 'true';
    menuBtn.setAttribute('aria-label', expanded ? t.nav.menuClose : t.nav.menuOpen);
  }

  const zoomBtn = document.getElementById('arch-lightbox-zoom');
  const lightboxImg = document.getElementById('arch-lightbox-img');
  if (zoomBtn && lightboxImg) {
    const zoomed = lightboxImg.classList.contains('is-zoomed');
    zoomBtn.textContent = zoomed ? t.arch.zoomOut : t.arch.zoomIn;
    zoomBtn.setAttribute('aria-pressed', String(zoomed));
  }
}

function updateTabIndicator(tablistId, indicatorId) {
  const list = document.getElementById(tablistId);
  const indicator = document.getElementById(indicatorId);
  if (!list || !indicator) return;
  const active = list.querySelector('[role="tab"][aria-selected="true"]');
  if (!active) return;

  const listRect = list.getBoundingClientRect();
  const activeRect = active.getBoundingClientRect();
  const offsetX = activeRect.left - listRect.left - list.clientLeft + list.scrollLeft;
  const offsetY = activeRect.top - listRect.top - list.clientTop + list.scrollTop;
  indicator.style.width = `${activeRect.width}px`;
  indicator.style.height = `${activeRect.height}px`;
  indicator.style.transform = `translate3d(${Math.max(0, offsetX)}px, ${Math.max(0, offsetY)}px, 0)`;
}

function selectTabGroup(tablistId, indicatorId, attrName, value, panelPrefix) {
  const list = document.getElementById(tablistId);
  if (!list) return;
  list.querySelectorAll('[role="tab"]').forEach((tab) => {
    const selected = tab.getAttribute(attrName) === value;
    tab.setAttribute('aria-selected', String(selected));
    tab.setAttribute('tabindex', selected ? '0' : '-1');
    const panel = document.getElementById(`${panelPrefix}${tab.getAttribute(attrName)}`);
    if (panel) panel.hidden = !selected;
  });
  updateTabIndicator(tablistId, indicatorId);
}

function focusConsoleHeading(tabName) {
  const heading = document.getElementById(`panel-${tabName}-heading`);
  if (!heading) return;
  requestAnimationFrame(() => {
    heading.focus({ preventScroll: true });
  });
}

function navigateToConsoleTab(tabName, { scroll = true, focusHeading = true } = {}) {
  state.consoleTab = tabName;
  selectTabGroup('console-tablist', 'console-tab-indicator', 'data-console-tab', tabName, 'panel-');
  syncCooldownTimerState();
  syncUrlState();
  if (scroll) {
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    document.getElementById('console')?.scrollIntoView({ behavior: reduced ? 'auto' : 'smooth', block: 'start' });
  }
  if (focusHeading) {
    focusConsoleHeading(tabName);
  }
}

function locateMriNode(nodeId) {
  state.selectedNodeId = nodeId;
  navigateToConsoleTab('mri', { scroll: true, focusHeading: false });
  patchMri();
  patchHeroDock();
  requestAnimationFrame(() => {
    const ref = dom.mri?.nodeRefs.get(nodeId);
    ref?.g?.focus({ preventScroll: true });
  });
}

/* ---------------- Hero Live Telemetry Dock (build once per lang, patch live) ---------------- */

function buildHeroDock() {
  const t = dict().hero;
  const grid = document.getElementById('hero-dock-grid');
  if (!grid) return;

  grid.textContent = '';
  const tiles = new Map();

  for (const item of t.dockItems) {
    const metricEl = el('span', { className: `tone-pill ${item.tone} tabular mono`, textContent: item.metric });
    const subEl = el('span', { className: 'dock-tile-sub', textContent: item.sub });
    const tile = el(
      'button',
      {
        type: 'button',
        className: `dock-tile tone-${item.tone}`,
        'data-specular': '',
        onClick: () => {
          navigateToConsoleTab(item.tab, { scroll: true, focusHeading: true });
        },
      },
      [
        el('div', { className: 'dock-tile-top' }, [
          el('span', { className: 'dock-tile-title', textContent: item.label }),
          metricEl,
        ]),
        el('div', { className: 'dock-tile-foot' }, [
          subEl,
          el('span', { className: 'dock-tile-arrow', 'aria-hidden': 'true', textContent: '↗' }),
        ]),
        el('span', { className: 'dock-tile-bar', 'aria-hidden': 'true' }),
      ],
    );
    grid.appendChild(tile);
    bindSpecular?.(tile);
    tiles.set(item.tab, { tile, metricEl, subEl, baseItem: item });
  }

  dom.dock = { tiles };
  patchHeroDock();
}

function patchHeroDock() {
  if (!dom.dock) return;
  const t = dict();
  const h = t.hero;

  const memTile = dom.dock.tiles.get('memory');
  if (memTile) {
    const activeMem = t.console.memory.items.find((x) => x.id === state.selectedMemoryId) || t.console.memory.items[0];
    memTile.subEl.textContent = formatTemplate(h.dockMemorySub, { score: activeMem.confidenceScore });
  }

  const deskTile = dom.dock.tiles.get('desk');
  if (deskTile) {
    const totalCapsules = t.console.desk.items.filter((i) => i.type === 'capsule').length;
    const openedCount = state.openedCapsules.size;
    deskTile.metricEl.textContent = formatTemplate(h.dockCapsuleMetric, { opened: openedCount, total: totalCapsules });
    deskTile.metricEl.className = `tone-pill ${openedCount > 0 ? 'ok' : 'gold'} tabular mono`;
  }

  const mriTile = dom.dock.tiles.get('mri');
  if (mriTile) {
    const lensName = t.console.mri.lenses[state.mriLens] || t.console.mri.lenses.resonance;
    mriTile.subEl.textContent = formatTemplate(h.dockMriSub, { lens: lensName });
  }

  const routingTile = dom.dock.tiles.get('routing');
  if (routingTile) {
    if (state.simulateOutage) {
      routingTile.tile.className = 'dock-tile tone-warn';
      routingTile.metricEl.className = 'tone-pill warn tabular mono';
      routingTile.metricEl.textContent = formatTemplate(h.dockRoutingFallback, { sec: state.cooldownSec });
      routingTile.subEl.textContent = h.dockRoutingSubFallback;
    } else {
      routingTile.tile.className = 'dock-tile tone-ok';
      routingTile.metricEl.className = 'tone-pill ok tabular mono';
      routingTile.metricEl.textContent = h.dockRoutingHealthy;
      routingTile.subEl.textContent = h.dockRoutingSubHealthy;
    }
  }

  const lifeTile = dom.dock.tiles.get('life');
  if (lifeTile) {
    const scene = t.console.life.scenes.find((s) => s.id === state.lifeSceneId) || t.console.life.scenes[0];
    lifeTile.metricEl.textContent = formatTemplate(h.dockLifeMetric, { afterglow: scene.afterglow });
    lifeTile.subEl.textContent = formatTemplate(h.dockLifeSub, { scene: scene.label });
  }

  const studioTile = dom.dock.tiles.get('studio');
  if (studioTile) {
    const modeObj = t.console.studio.modes.find((m) => m.id === state.studioMode) || t.console.studio.modes[0];
    studioTile.metricEl.textContent = formatTemplate(h.dockStudioMetric, { mode: modeObj.label });
    if (state.studioMode === 'card') {
      const viewLabel = state.cardView === 'derivation'
        ? t.console.studio.card.toggleDerivation
        : t.console.studio.card.toggleTakeaway;
      studioTile.subEl.textContent = formatTemplate(h.dockStudioSubCard, { view: viewLabel });
    } else if (state.studioMode === 'meme') {
      const sc = t.console.studio.meme.scenarios.find((x) => x.id === state.memeScenarioId)
        || t.console.studio.meme.scenarios[0];
      studioTile.subEl.textContent = formatTemplate(h.dockStudioSubMeme, { scene: sc.label });
    } else {
      const draftShort = state.qzoneDraftApproved
        ? t.console.studio.social.qzoneShortApproved
        : t.console.studio.social.qzoneShortHeld;
      studioTile.subEl.textContent = formatTemplate(h.dockStudioSubSocial, { draft: draftShort });
    }
  }
}

/* ---------------- Console: Memory Trace (in-place patch) ---------------- */

function buildMemory() {
  const t = dict().console.memory;
  const list = document.getElementById('memory-list');
  const inspector = document.getElementById('memory-inspector');
  if (!list || !inspector) return;

  list.textContent = '';
  const items = new Map();

  for (const item of t.items) {
    const deltaTone = item.delta === 'updated' ? 'gold' : item.delta === 'compressed' ? 'cyan' : 'ok';
    const card = el(
      'button',
      {
        type: 'button',
        className: 'memory-item',
        'data-delta': item.delta,
        'data-specular': '',
        'aria-pressed': 'false',
        onClick: () => {
          state.selectedMemoryId = item.id;
          patchMemory(true);
          patchHeroDock();
        },
      },
      [
        el('div', { className: 'memory-item-top' }, [
          el('span', { className: 'memory-title', textContent: item.title }),
          el('span', { className: `tone-pill ${deltaTone}`, textContent: item.deltaText }),
        ]),
        el('p', { className: 'memory-summary', textContent: item.summary }),
        el('div', { className: 'memory-meta' }, [
          el('span', { textContent: item.kind }),
          el('span', { className: 'tabular', textContent: item.confidence }),
          el('span', { textContent: item.time }),
        ]),
      ],
    );
    list.appendChild(card);
    bindSpecular?.(card);
    items.set(item.id, { card, data: item });
  }

  inspector.textContent = '';
  const chainNodes = [];
  if (Array.isArray(t.chainSteps)) {
    t.chainSteps.forEach((step, idx) => {
      if (idx > 0) {
        chainNodes.push(el('span', { className: 'chain-arrow', 'aria-hidden': 'true', textContent: '→' }));
      }
      chainNodes.push(el('span', { className: `chain-step is-step-${idx + 1}`, textContent: step }));
    });
  }
  const chainEl = el('div', { className: 'provenance-chain', 'aria-label': t.inspectorTitle }, chainNodes);
  const authorityDd = el('dd');
  const sourceDd = el('dd', { className: 'mono' });
  const moduleDd = el('dd', { className: 'mono' });
  const snapshotDd = el('dd');
  const quoteDd = el('dd', { className: 'quote-box' });
  const quoteWrap = el('div', {}, [el('dt', { textContent: t.quoteLabel }), quoteDd]);

  const jumpBtn = el('button', {
    type: 'button',
    className: 'inspector-jump-btn',
    textContent: `↗ ${t.jumpToMri}`,
    onClick: () => {
      const targetId = jumpBtn.getAttribute('data-mri-node') || 'n1';
      locateMriNode(targetId);
    },
  });

  inspector.appendChild(el('h4', { className: 'inspector-title', textContent: t.inspectorTitle }));
  inspector.appendChild(chainEl);
  inspector.appendChild(
    el('dl', { className: 'inspector-kv' }, [
      el('div', {}, [el('dt', { textContent: t.authorityLabel }), authorityDd]),
      el('div', {}, [el('dt', { textContent: t.sourceLabel }), sourceDd]),
      el('div', {}, [el('dt', { textContent: t.moduleLabel }), moduleDd]),
      el('div', {}, [el('dt', { textContent: t.snapshotLabel }), snapshotDd]),
      quoteWrap,
    ]),
  );
  inspector.appendChild(jumpBtn);

  dom.memory = {
    items,
    chainEl,
    authorityDd,
    sourceDd,
    moduleDd,
    snapshotDd,
    quoteWrap,
    quoteDd,
    jumpBtn,
    confEl: document.getElementById('mem-metric-confidence'),
    redEl: document.getElementById('mem-metric-reduction'),
    offEl: document.getElementById('mem-metric-verified'),
  };

  patchMemory(false);
}

function patchMemory(shouldAnimateMetrics = false) {
  if (!dom.memory) return;
  const t = dict().console.memory;

  for (const [id, ref] of dom.memory.items.entries()) {
    const isSelected = id === state.selectedMemoryId;
    ref.card.classList.toggle('is-selected', isSelected);
    ref.card.classList.toggle('is-delta-highlight', state.highlightDelta);
    ref.card.setAttribute('aria-pressed', String(isSelected));
  }

  const active = t.items.find((x) => x.id === state.selectedMemoryId) || t.items[0];
  if (shouldAnimateMetrics) {
    if (dom.memory.confEl) animateNumber(dom.memory.confEl, active.confidenceScore);
    if (dom.memory.redEl) animateNumber(dom.memory.redEl, active.reduction);
    if (dom.memory.offEl) animateNumber(dom.memory.offEl, active.offsets);
  } else {
    if (dom.memory.confEl) dom.memory.confEl.textContent = active.confidenceScore;
    if (dom.memory.redEl) dom.memory.redEl.textContent = active.reduction;
    if (dom.memory.offEl) dom.memory.offEl.textContent = active.offsets;
  }

  dom.memory.chainEl.hidden = !state.showVerify;
  dom.memory.quoteWrap.hidden = !state.showVerify;
  dom.memory.authorityDd.textContent = `${active.confidence} · ${active.deltaText}`;
  dom.memory.sourceDd.textContent = active.source;
  dom.memory.moduleDd.textContent = active.module;
  dom.memory.snapshotDd.textContent = active.snapshot;
  dom.memory.quoteDd.textContent = active.quote;
  dom.memory.jumpBtn.setAttribute('data-mri-node', active.mriNodeId || 'n1');
}

/* ---------------- Console: Shared Desk (in-place patch, no nested buttons) ---------------- */

function buildDesk() {
  const t = dict().console.desk;
  const grid = document.getElementById('desk-grid');
  const mriBar = document.getElementById('desk-mri-bar');
  if (!grid || !mriBar) return;

  grid.textContent = '';
  const cards = new Map();

  for (const item of t.items) {
    if (item.type === 'capsule') {
      const badgePill = el('span', { className: `tone-pill ${item.accent}`, textContent: item.tag });
      const stateTag = el('span', {
        className: 'mono desk-state-tag',
        textContent: t.badgeSealed,
      });
      const openBody = el('span', { className: 'desk-card-body', textContent: item.body, hidden: '' });
      const sealedWrap = el('span', { className: 'desk-card-body is-sealed' }, [
        el('span', { className: 'wax-seal', 'aria-hidden': 'true' }, [
          el('span', { className: 'wax-seal-core' }),
        ]),
        el('span', { className: 'sealed-text', textContent: t.sealed }),
      ]);
      const metaEl = el('span', { className: 'desk-card-meta', textContent: item.meta });

      const card = el(
        'button',
        {
          type: 'button',
          className: 'desk-card is-capsule',
          'data-specular': '',
          'aria-expanded': 'false',
          onFocus: () => {
            state.selectedDeskId = item.id;
            patchDeskMriBar();
          },
          onClick: (e) => {
            state.selectedDeskId = item.id;
            const wasOpened = state.openedCapsules.has(item.id);
            if (wasOpened) {
              state.openedCapsules.delete(item.id);
            } else {
              state.openedCapsules.add(item.id);
              emitSparkles(e.currentTarget, 'gold');
            }
            patchDesk();
            patchHeroDock();
          },
        },
        [
          el('span', { className: 'desk-card-head' }, [badgePill, stateTag]),
          el('span', { className: 'desk-card-title', textContent: item.title }),
          sealedWrap,
          openBody,
          metaEl,
        ],
      );
      grid.appendChild(card);
      bindSpecular?.(card);
      cards.set(item.id, { type: 'capsule', item, card, badgePill, stateTag, sealedWrap, openBody, metaEl });
    } else {
      const jumpBtn = el('button', {
        type: 'button',
        className: 'inspector-jump-btn',
        textContent: `↗ ${t.jumpToMri}`,
        onClick: () => locateMriNode(item.mriNodeId || 'n1'),
      });
      const selectNote = () => {
        state.selectedDeskId = item.id;
        patchDeskMriBar();
      };
      const card = el(
        'article',
        {
          className: 'desk-card',
          'data-specular': '',
          tabindex: '0',
          onClick: selectNote,
          onFocus: selectNote,
          onKeydown: (e) => {
            if (e.target !== card) return;
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              selectNote();
            }
          },
        },
        [
          el('div', { className: 'desk-card-head' }, [
            el('span', { className: `tone-pill ${item.accent}`, textContent: item.tag }),
          ]),
          el('h4', { className: 'desk-card-title', textContent: item.title }),
          el('p', { className: 'desk-card-body', textContent: item.body }),
          el('div', { className: 'desk-card-meta', textContent: item.meta }),
          jumpBtn,
        ],
      );
      grid.appendChild(card);
      bindSpecular?.(card);
      cards.set(item.id, { type: 'note', item, card });
    }
  }

  mriBar.textContent = '';
  const barLabel = el('span', { className: 'desk-mri-label' });
  const barJump = el('button', {
    type: 'button',
    className: 'inspector-jump-btn',
    textContent: `↗ ${t.jumpToMri}`,
    onClick: () => {
      const targetId = barJump.getAttribute('data-mri-node') || 'n5';
      locateMriNode(targetId);
    },
  });
  mriBar.appendChild(barLabel);
  mriBar.appendChild(barJump);

  dom.desk = { cards, barLabel, barJump };
  patchDesk();
}

function patchDeskMriBar() {
  if (!dom.desk) return;
  const t = dict();
  const deskItem = t.console.desk.items.find((i) => i.id === state.selectedDeskId) || t.console.desk.items[0];
  const node = t.console.mri.nodes.find((n) => n.id === deskItem.mriNodeId) || t.console.mri.nodes[0];
  dom.desk.barLabel.textContent = `${t.console.desk.mriBarPrefix} ${deskItem.title} → ${node.label}`;
  dom.desk.barJump.setAttribute('data-mri-node', node.id);
}

function patchDesk() {
  if (!dom.desk) return;
  const t = dict().console.desk;

  document.querySelectorAll('[data-desk-filter]').forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.getAttribute('data-desk-filter') === state.deskFilter));
  });

  let firstVisibleId = null;
  let selectedVisible = false;
  for (const ref of dom.desk.cards.values()) {
    const visible = state.deskFilter === 'all' || ref.item.type === state.deskFilter;
    ref.card.hidden = !visible;
    if (visible && firstVisibleId === null) firstVisibleId = ref.item.id;
    if (visible && ref.item.id === state.selectedDeskId) selectedVisible = true;
    if (ref.type === 'capsule') {
      const opened = state.openedCapsules.has(ref.item.id);
      ref.card.classList.toggle('is-opened', opened);
      ref.card.setAttribute('aria-expanded', String(opened));
      ref.badgePill.className = `tone-pill ${opened ? 'ok' : ref.item.accent}`;
      ref.badgePill.textContent = opened ? t.opened : ref.item.tag;
      ref.stateTag.textContent = opened ? t.badgeOpen : t.badgeSealed;
      ref.sealedWrap.hidden = opened;
      ref.openBody.hidden = !opened;
      ref.metaEl.textContent = opened ? t.openHint : ref.item.meta;
    }
  }
  if (!selectedVisible && firstVisibleId !== null) {
    state.selectedDeskId = firstVisibleId;
  }

  patchDeskMriBar();
}

/* ---------------- Console: Subconscious MRI (build SVG once, patch in-place) ---------------- */

const MRI_TONE_HEX = {
  indigo: '#8B96FF',
  gold: '#F0BD6E',
  cyan: '#63E6F0',
  emerald: '#3DD68C',
  violet: '#B392FF',
  rose: '#F472B6',
};

function buildMri() {
  const t = dict().console.mri;
  const svg = document.getElementById('mri-svg');
  const noteBar = document.getElementById('mri-lens-note');
  const inspector = document.getElementById('mri-inspector');
  if (!svg || !noteBar || !inspector) return;

  svg.textContent = '';

  const defs = svgEl('defs');
  const glowFilter = svgEl('filter', { id: 'mri-soft-glow', x: '-60%', y: '-60%', width: '220%', height: '220%' });
  glowFilter.appendChild(svgEl('feGaussianBlur', { stdDeviation: '6', result: 'blur' }));
  defs.appendChild(glowFilter);
  svg.appendChild(defs);

  const bgGroup = svgEl('g', { 'aria-hidden': 'true', opacity: '0.55' });
  for (const r of [64, 118, 174]) {
    bgGroup.appendChild(
      svgEl('circle', {
        cx: 300,
        cy: 146,
        r,
        fill: 'none',
        stroke: 'rgba(200, 210, 255, 0.14)',
        'stroke-width': '0.9',
        'stroke-dasharray': r === 118 ? '2 6' : 'none',
      }),
    );
  }
  bgGroup.appendChild(
    svgEl('line', { x1: 68, y1: 146, x2: 532, y2: 146, stroke: 'rgba(200, 210, 255, 0.08)', 'stroke-width': '0.9' }),
  );
  bgGroup.appendChild(
    svgEl('line', { x1: 300, y1: 24, x2: 300, y2: 268, stroke: 'rgba(200, 210, 255, 0.08)', 'stroke-width': '0.9' }),
  );
  const bayTag = svgEl('text', {
    x: 16,
    y: 22,
    fill: 'rgba(200, 210, 255, 0.45)',
    'font-size': '9.5',
    'font-family': '"Cascadia Code", "JetBrains Mono", ui-monospace, monospace',
    'letter-spacing': '0.08em',
  });
  bayTag.textContent = t.bayTag;
  bgGroup.appendChild(bayTag);
  svg.appendChild(bgGroup);

  const nodeMap = new Map(t.nodes.map((n) => [n.id, n]));
  const coords = (node) => ({ cx: (node.x / 100) * 600, cy: (node.y / 100) * 280 });

  // Base structural edges
  const edgeEls = [];
  const seenEdges = new Set();
  for (const node of t.nodes) {
    const a = coords(node);
    for (const targetId of node.links) {
      const key = [node.id, targetId].sort().join('--');
      if (seenEdges.has(key)) continue;
      seenEdges.add(key);
      const target = nodeMap.get(targetId);
      if (!target) continue;
      const b = coords(target);
      const line = svgEl('line', {
        x1: a.cx,
        y1: a.cy,
        x2: b.cx,
        y2: b.cy,
        class: 'mri-edge',
      });
      svg.appendChild(line);
      edgeEls.push({ line, from: node.id, to: target.id });
    }
  }

  // Associative cross-diary dashed curved echo arcs
  const echoEls = [];
  for (const echo of t.echoes || []) {
    const aNode = nodeMap.get(echo.from);
    const bNode = nodeMap.get(echo.to);
    if (!aNode || !bNode) continue;
    const a = coords(aNode);
    const b = coords(bNode);
    const mx = (a.cx + b.cx) / 2;
    const my = (a.cy + b.cy) / 2 + echo.curve;
    const path = svgEl('path', {
      d: `M ${a.cx} ${a.cy} Q ${mx} ${my} ${b.cx} ${b.cy}`,
      fill: 'none',
      stroke: '#63E6F0',
      'stroke-width': '1.6',
      'stroke-dasharray': '5 5',
      'stroke-linecap': 'round',
      opacity: '0',
      class: 'mri-echo-arc',
      'aria-hidden': 'true',
    });
    svg.appendChild(path);
    echoEls.push({ path, from: echo.from, to: echo.to });
  }

  // 7 star nodes — each ALWAYS carries a permanent transparent focus ring!
  const nodeRefs = new Map();
  for (const node of t.nodes) {
    const { cx, cy } = coords(node);
    const color = MRI_TONE_HEX[node.tone] || '#8B96FF';

    const g = svgEl('g', {
      class: 'mri-node-btn',
      role: 'button',
      tabindex: '0',
      'aria-label': node.label,
      'aria-pressed': 'false',
    });

    const selectNode = () => {
      state.selectedNodeId = node.id;
      patchMri();
    };
    g.addEventListener('click', selectNode);
    g.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        selectNode();
      }
    });

    // Permanent transparent focus ring so ALL 7 nodes show crisp keyboard focus
    const focusRing = svgEl('circle', {
      cx,
      cy,
      r: '26',
      fill: 'none',
      stroke: 'transparent',
      'stroke-width': '2',
      class: 'mri-ring mri-focus-ring',
    });
    const glowCircle = svgEl('circle', {
      cx,
      cy,
      r: '24',
      fill: color,
      'fill-opacity': '0',
      filter: 'url(#mri-soft-glow)',
      'aria-hidden': 'true',
    });
    const ringCircle = svgEl('circle', {
      cx,
      cy,
      r: '20',
      fill: color,
      'fill-opacity': '0',
      stroke: color,
      'stroke-opacity': '0',
      'stroke-width': '1',
      class: 'mri-ring',
    });
    const coreCircle = svgEl('circle', {
      cx,
      cy,
      r: '11',
      fill: color,
      'fill-opacity': '0.64',
      stroke: '#0B0E17',
      'stroke-width': '2',
    });
    const labelText = svgEl('text', {
      x: cx,
      y: cy + 32,
      'text-anchor': 'middle',
      fill: '#CBD2E6',
      'font-size': '12',
      'font-weight': '500',
      stroke: '#0B0E17',
      'stroke-width': '4',
      'stroke-linejoin': 'round',
      'paint-order': 'stroke',
    });
    labelText.textContent = node.label;

    g.appendChild(focusRing);
    g.appendChild(glowCircle);
    g.appendChild(ringCircle);
    g.appendChild(coreCircle);
    g.appendChild(labelText);
    svg.appendChild(g);

    nodeRefs.set(node.id, { node, g, focusRing, glowCircle, ringCircle, coreCircle, labelText, cx, cy, color });
  }

  inspector.textContent = '';
  const titleEl = el('h4', { className: 'inspector-title' });
  const weightText = el('span', { className: 'tabular mono' });
  const weightFill = el('div', { className: 'weight-bar-fill' });
  const layerDd = el('dd', { className: 'mono' });
  const linksDd = el('dd', { className: 'tabular' });
  const descDd = el('dd', { className: 'mri-desc-text' });

  inspector.appendChild(titleEl);
  inspector.appendChild(
    el('dl', { className: 'inspector-kv' }, [
      el('div', {}, [
        el('dt', { textContent: t.nodeWeight }),
        el('dd', {}, [
          weightText,
          el('div', { className: 'weight-bar' }, [weightFill]),
        ]),
      ]),
      el('div', {}, [el('dt', { textContent: t.nodeLayer }), layerDd]),
      el('div', {}, [el('dt', { textContent: t.nodeLinks }), linksDd]),
      el('div', {}, [descDd]),
    ]),
  );

  const chipBar = document.getElementById('mri-chip-bar');
  const chipBtns = new Map();
  if (chipBar) {
    chipBar.textContent = '';
    for (const node of t.nodes) {
      const chip = el('button', {
        type: 'button',
        className: 'mri-chip',
        'aria-pressed': 'false',
        textContent: node.label,
        onClick: () => {
          state.selectedNodeId = node.id;
          patchMri();
        },
      });
      chipBar.appendChild(chip);
      chipBtns.set(node.id, chip);
    }
  }

  dom.mri = { noteBar, edgeEls, echoEls, nodeRefs, chipBtns, titleEl, weightText, weightFill, layerDd, linksDd, descDd };
  patchMri();
}

function patchMri() {
  if (!dom.mri) return;
  const t = dict().console.mri;
  const lens = state.mriLens;

  document.querySelectorAll('[data-mri-lens]').forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.getAttribute('data-mri-lens') === lens));
  });

  dom.mri.noteBar.textContent = t.lensNote[lens] || t.lensNote.resonance;

  const selected = t.nodes.find((n) => n.id === state.selectedNodeId) || t.nodes[0];

  for (const edge of dom.mri.edgeEls) {
    const isActive =
      edge.from === selected.id ||
      edge.to === selected.id ||
      (lens === 'sleep' && (edge.from === 'n3' || edge.to === 'n3'));
    edge.line.classList.toggle('is-active', isActive);
  }

  // Show real cross-diary dashed arcs on associative lens!
  for (const echo of dom.mri.echoEls) {
    const touchesSelected = echo.from === selected.id || echo.to === selected.id;
    const opacity = lens === 'associative' ? (touchesSelected ? '0.92' : '0.45') : '0';
    echo.path.setAttribute('opacity', opacity);
    echo.path.setAttribute('stroke-width', touchesSelected ? '2.2' : '1.4');
    echo.path.classList.toggle('is-active', lens === 'associative' && touchesSelected);
  }

  for (const [id, ref] of dom.mri.nodeRefs.entries()) {
    const isSelected = id === selected.id;
    const isLinked = selected.links.includes(id);
    const echoLinked =
      lens === 'associative' &&
      dom.mri.echoEls.some(
        (e) => (e.from === selected.id && e.to === id) || (e.to === selected.id && e.from === id),
      );

    let radius = 11;
    if (lens === 'resonance') radius = 8 + ref.node.weight * 8;
    else if (lens === 'associative') radius = isSelected || echoLinked ? 13.5 : 10;
    else if (lens === 'sleep') radius = id === 'n3' || ref.node.links.includes('n3') ? 14 : 9.5;

    ref.g.setAttribute('aria-pressed', String(isSelected));
    ref.focusRing.setAttribute('r', String(radius + 14));
    ref.glowCircle.setAttribute('r', String(radius + 12));
    ref.glowCircle.setAttribute('fill-opacity', isSelected ? '0.32' : echoLinked ? '0.16' : '0');

    const showRing = isSelected || isLinked || echoLinked;
    ref.ringCircle.setAttribute('r', String(radius + 9));
    ref.ringCircle.setAttribute('fill-opacity', isSelected ? '0.2' : showRing ? '0.09' : '0');
    ref.ringCircle.setAttribute('stroke-opacity', isSelected ? '0.95' : echoLinked ? '0.72' : isLinked ? '0.35' : '0');
    ref.ringCircle.setAttribute('stroke-width', isSelected ? '1.8' : '1');
    ref.ringCircle.classList.toggle('is-selected-ring', isSelected);

    ref.coreCircle.setAttribute('r', String(radius));
    ref.coreCircle.setAttribute('fill-opacity', isSelected ? '1' : isLinked || echoLinked ? '0.9' : '0.6');

    const ringOffset = showRing ? 9 : 0;
    ref.labelText.setAttribute('y', String(ref.cy + radius + ringOffset + 19));
    ref.labelText.setAttribute('fill', isSelected ? '#FFFFFF' : '#CBD2E6');
    ref.labelText.setAttribute('font-weight', isSelected ? '650' : '500');
  }

  if (dom.mri.chipBtns) {
    for (const [id, chip] of dom.mri.chipBtns.entries()) {
      chip.setAttribute('aria-pressed', String(id === selected.id));
    }
  }

  const pct = Math.round(
    selected.weight * 100 * (lens === 'associative' ? 0.94 : lens === 'sleep' && selected.id === 'n3' ? 1.06 : 1),
  );
  const clampedPct = Math.min(100, Math.max(10, pct));

  dom.mri.titleEl.textContent = `${t.inspectorTitle}: ${selected.label}`;
  dom.mri.weightText.textContent = `${clampedPct}%`;
  dom.mri.weightFill.style.width = `${clampedPct}%`;
  dom.mri.layerDd.textContent = `astrbot/core/companion/${selected.layer}`;
  dom.mri.linksDd.textContent = String(selected.links.length);
  dom.mri.descDd.textContent = selected.desc;
}

/* ---------------- Console: Model Routing & Live 4-Lane Pipeline (in-place patch) ---------------- */

const COOLDOWN_MAX = 18;
const RING_CIRCUMFERENCE = 56.55;

function stopCooldownTimer() {
  if (state.cooldownTimer !== null) {
    clearInterval(state.cooldownTimer);
    state.cooldownTimer = null;
  }
}

function shouldRunCooldownTimer() {
  return state.simulateOutage && state.consoleTab === 'routing' && !document.hidden;
}

function syncCooldownTimerState() {
  if (shouldRunCooldownTimer()) {
    if (state.cooldownTimer === null) {
      state.cooldownTimer = setInterval(tickCooldown, 1000);
    }
  } else {
    stopCooldownTimer();
  }
}

function tickCooldown() {
  if (!state.simulateOutage) {
    stopCooldownTimer();
    return;
  }
  state.cooldownSec -= 1;
  if (state.cooldownSec <= 0) {
    // Auto-recover cleanly to primary route!
    state.cooldownSec = 0;
    state.simulateOutage = false;
    stopCooldownTimer();
    const toggle = document.getElementById('toggle-outage');
    if (toggle) toggle.checked = false;
    patchRouting(true, { recovered: true });
    patchHeroDock();
    announce(dict().console.routing.recoveredNotice);
    return;
  }
  // Tick updates ONLY countdown text + arc offset (zero SVG rebuild!)
  patchCooldownTickOnly();
  patchHeroDock();
}

function patchCooldownTickOnly() {
  const t = dict().console.routing;
  const textEl = document.getElementById('cooldown-text');
  const arc = document.getElementById('cooldown-arc');
  const coreSub = document.getElementById('pipe-core-sub');
  if (textEl) {
    textEl.textContent = `${t.pipelineCooldownLabel} ${state.cooldownSec}s`;
  }
  if (arc) {
    const ratio = Math.max(0, Math.min(1, state.cooldownSec / COOLDOWN_MAX));
    arc.setAttribute('stroke-dashoffset', String((1 - ratio) * RING_CIRCUMFERENCE));
  }
  if (coreSub) {
    coreSub.textContent = `${t.pipelineCooldownLabel} (${state.cooldownSec}s)`;
  }
}

function computeEstimatedLatencyMs() {
  const t = dict().console.routing;
  const tierMs = t.tierLatencyMs || { flagship: 520, balanced: 320, local: 165 };
  let total = 0;
  for (const ch of t.channels) {
    const tier = state.routeTiers[ch.id] || ch.tier;
    total += tierMs[tier] || 320;
  }
  let avg = total / Math.max(1, t.channels.length);
  if (state.simulateOutage) {
    avg *= t.fallbackLatencyFactor || 0.82;
  }
  return Math.round(avg);
}

function getPipelinePalette() {
  const isLight = state.theme === 'light';
  return {
    isLight,
    nodeFill: isLight ? '#FFFFFF' : '#151826',
    textMain: isLight ? '#15171C' : '#E8EBF4',
    textSub: isLight ? '#555B68' : '#8D94A8',
    strokeSoft: isLight ? 'rgba(20,22,28,0.14)' : 'rgba(200,210,255,0.20)',
    primaryColor: isLight ? '#0C6E36' : '#3DD68C',
    warnColor: isLight ? '#8A4F10' : '#F5A524',
    errColor: isLight ? '#B03219' : '#FF7A59',
    indigoColor: isLight ? '#3F4BD8' : '#8B96FF',
    cyanColor: isLight ? '#076E84' : '#63E6F0',
    violetColor: isLight ? '#6D28D9' : '#B392FF',
  };
}

function buildRouting() {
  const t = dict().console.routing;
  const svg = document.getElementById('pipeline-svg');
  const list = document.getElementById('routing-list');
  if (!svg || !list) return;

  svg.textContent = '';
  const pal = getPipelinePalette();

  const defs = svgEl('defs');
  const cardShadow = svgEl('filter', { id: 'pipe-card-shadow', x: '-12%', y: '-20%', width: '124%', height: '150%' });
  const cardShadowBlur = svgEl('feDropShadow', {
    dx: '0',
    dy: pal.isLight ? '3' : '4',
    stdDeviation: pal.isLight ? '3.5' : '5',
    'flood-color': pal.isLight ? 'rgba(20,22,28,0.09)' : 'rgba(0,0,0,0.45)',
  });
  cardShadow.appendChild(cardShadowBlur);
  defs.appendChild(cardShadow);
  svg.appendChild(defs);

  // 4 input lanes mapped 1:1 to the 4 routing cards
  const laneYs = [32, 82, 132, 182];
  const laneColors = ['indigoColor', 'cyanColor', 'warnColor', 'violetColor'];
  const coreY = 107;
  const laneRefs = new Map();

  const makePin = (cx, cy, color) => {
    const pin = svgEl('circle', {
      cx,
      cy,
      r: '3.2',
      fill: color,
      stroke: pal.nodeFill,
      'stroke-width': '1.4',
    });
    svg.appendChild(pin);
    return pin;
  };

  t.channels.forEach((ch, idx) => {
    const y = laneYs[idx];
    const colorKey = laneColors[idx];
    const color = pal[colorKey];
    const d = `M 176 ${y} C 238 ${y}, 248 ${coreY}, 314 ${coreY}`;

    const group = svgEl('g', { class: 'pipe-lane', 'data-lane-id': ch.id });
    const traceBase = svgEl('path', {
      d,
      fill: 'none',
      stroke: color,
      'stroke-width': '3.5',
      'stroke-opacity': '0.14',
    });
    const traceFlow = svgEl('path', {
      d,
      fill: 'none',
      stroke: color,
      'stroke-width': '1.9',
      'stroke-opacity': '0.88',
      class: 'pipe-flow',
    });
    const rect = svgEl('rect', {
      x: 16,
      y: y - 16,
      width: 160,
      height: 32,
      rx: 8,
      fill: pal.nodeFill,
      stroke: pal.strokeSoft,
      'stroke-width': '1',
      filter: 'url(#pipe-card-shadow)',
    });
    const label = svgEl('text', {
      x: 84,
      y: y + 4,
      'text-anchor': 'middle',
      fill: pal.textMain,
      'font-size': '11.5',
      'font-weight': '600',
    });
    label.textContent = t.pipelineLanes[idx] || ch.name;
    const tierTag = svgEl('text', {
      x: 158,
      y: y + 3.5,
      'text-anchor': 'end',
      fill: color,
      'font-size': '9.5',
      'font-weight': '650',
      'font-family': '"Cascadia Code", "JetBrains Mono", ui-monospace, monospace',
    });
    const pin = svgEl('circle', {
      cx: 176,
      cy: y,
      r: '3.2',
      fill: color,
      stroke: pal.nodeFill,
      'stroke-width': '1.4',
    });

    group.appendChild(traceBase);
    group.appendChild(traceFlow);
    group.appendChild(rect);
    group.appendChild(label);
    group.appendChild(tierTag);
    group.appendChild(pin);
    svg.appendChild(group);

    laneRefs.set(ch.id, { group, traceBase, traceFlow, rect, label, tierTag, pin, colorKey });
  });

  // Output paths
  const dPrimary = `M 456 ${coreY} C 504 ${coreY}, 514 64, 562 64`;
  const dFallback = `M 456 ${coreY} C 504 ${coreY}, 514 150, 562 150`;
  const primaryEdgeBase = svgEl('path', { d: dPrimary, fill: 'none', stroke: pal.primaryColor, 'stroke-width': '4.5', 'stroke-opacity': '0.18' });
  const primaryEdgeFlow = svgEl('path', { d: dPrimary, fill: 'none', stroke: pal.primaryColor, 'stroke-width': '2.2', class: 'pipe-flow' });
  const fallbackEdgeBase = svgEl('path', { d: dFallback, fill: 'none', stroke: pal.strokeSoft, 'stroke-width': '1.4', 'stroke-opacity': '0.35' });
  const fallbackEdgeFlow = svgEl('path', { d: dFallback, fill: 'none', stroke: pal.strokeSoft, 'stroke-width': '1.3', class: 'pipe-flow is-idle' });
  svg.appendChild(primaryEdgeBase);
  svg.appendChild(primaryEdgeFlow);
  svg.appendChild(fallbackEdgeBase);
  svg.appendChild(fallbackEdgeFlow);

  // Route Core
  const corePulse = svgEl('rect', {
    x: 309,
    y: coreY - 33,
    width: 152,
    height: 66,
    rx: 15,
    fill: 'none',
    stroke: pal.warnColor,
    'stroke-opacity': '0',
    'stroke-width': '2',
    class: 'pipe-core-pulse',
  });
  const coreRect = svgEl('rect', {
    x: 314,
    y: coreY - 28,
    width: 142,
    height: 56,
    rx: 12,
    fill: pal.nodeFill,
    stroke: pal.indigoColor,
    'stroke-width': '1.8',
    filter: 'url(#pipe-card-shadow)',
  });
  svg.appendChild(corePulse);
  svg.appendChild(coreRect);
  const corePinIn = makePin(314, coreY, pal.indigoColor);
  const corePinOut = makePin(456, coreY, pal.primaryColor);
  const coreText = svgEl('text', {
    x: 385,
    y: coreY - 3,
    'text-anchor': 'middle',
    fill: pal.textMain,
    'font-size': '13',
    'font-weight': '700',
  });
  coreText.textContent = t.pipelineCore;
  const coreSub = svgEl('text', {
    id: 'pipe-core-sub',
    x: 385,
    y: coreY + 14,
    'text-anchor': 'middle',
    fill: pal.primaryColor,
    'font-size': '10.5',
    'font-weight': '600',
  });
  svg.appendChild(coreText);
  svg.appendChild(coreSub);

  // Primary Node box
  const primaryBox = svgEl('rect', {
    x: 562,
    y: 40,
    width: 182,
    height: 48,
    rx: 10,
    fill: pal.nodeFill,
    stroke: pal.primaryColor,
    'stroke-width': '1.8',
    filter: 'url(#pipe-card-shadow)',
  });
  svg.appendChild(primaryBox);
  const primaryPin = makePin(562, 64, pal.primaryColor);
  const primaryTitle = svgEl('text', {
    x: 653,
    y: 61,
    'text-anchor': 'middle',
    fill: pal.textMain,
    'font-size': '12.5',
    'font-weight': '650',
  });
  primaryTitle.textContent = t.pipelinePrimaryNode;
  const primarySub = svgEl('text', {
    x: 653,
    y: 77,
    'text-anchor': 'middle',
    fill: pal.primaryColor,
    'font-size': '10.5',
    'font-weight': '600',
  });
  svg.appendChild(primaryTitle);
  svg.appendChild(primarySub);

  // Fallback Node box
  const fallbackBox = svgEl('rect', {
    x: 562,
    y: 126,
    width: 182,
    height: 48,
    rx: 10,
    fill: pal.nodeFill,
    stroke: pal.strokeSoft,
    'stroke-width': '1.2',
    filter: 'url(#pipe-card-shadow)',
  });
  svg.appendChild(fallbackBox);
  const fallbackPin = makePin(562, 150, pal.warnColor);
  const fallbackTitle = svgEl('text', {
    x: 653,
    y: 147,
    'text-anchor': 'middle',
    fill: pal.textSub,
    'font-size': '12.5',
    'font-weight': '650',
  });
  fallbackTitle.textContent = t.pipelineFallbackNode;
  const fallbackSub = svgEl('text', {
    x: 653,
    y: 163,
    'text-anchor': 'middle',
    fill: pal.textSub,
    'font-size': '10.5',
    'font-weight': '600',
  });
  svg.appendChild(fallbackTitle);
  svg.appendChild(fallbackSub);

  // 4 routing cards built once per language
  list.textContent = '';
  const cards = new Map();
  for (const ch of t.channels) {
    const statusPill = el('span', { className: 'tone-pill ok', textContent: t.statusActive });
    const primaryNodeEl = el('div', { className: 'route-node is-live' });
    const primaryModelEl = el('span', { className: 'route-node-model mono' });
    primaryNodeEl.appendChild(el('span', { className: 'route-node-label', textContent: t.primaryLabel }));
    primaryNodeEl.appendChild(primaryModelEl);

    const fallbackNodeEl = el('div', { className: 'route-node' }, [
      el('span', { className: 'route-node-label', textContent: t.fallbackLabel }),
      el('span', { className: 'route-node-model mono', textContent: ch.fallback }),
    ]);

    const tierButtons = new Map();
    const tierGroup = el(
      'div',
      { className: 'tier-select', role: 'group', 'aria-label': ch.name },
      Object.entries(t.tierLabels).map(([tierKey, label]) => {
        const btn = el('button', {
          type: 'button',
          className: 'tier-btn',
          'aria-pressed': 'false',
          textContent: label,
          onClick: () => {
            state.routeTiers[ch.id] = tierKey;
            state.activeRouteLane = ch.id;
            patchRouting(true);
          },
        });
        tierButtons.set(tierKey, btn);
        return btn;
      }),
    );

    const setActiveLane = () => {
      if (state.activeRouteLane === ch.id) return;
      state.activeRouteLane = ch.id;
      patchPipelineLanesOnly();
    };
    const clearActiveLane = () => {
      if (state.activeRouteLane !== ch.id) return;
      state.activeRouteLane = null;
      patchPipelineLanesOnly();
    };

    const card = el(
      'div',
      {
        className: 'route-card',
        'data-specular': '',
        'data-route-id': ch.id,
        onMouseenter: setActiveLane,
        onMouseleave: clearActiveLane,
        onFocusin: setActiveLane,
        onFocusout: (e) => {
          if (e.relatedTarget && e.currentTarget.contains(e.relatedTarget)) return;
          clearActiveLane();
        },
      },
      [
        el('div', { className: 'route-top' }, [
          el('div', {}, [
            el('h4', { className: 'route-name', textContent: ch.name }),
            el('span', { className: 'route-file mono', textContent: ch.file }),
          ]),
          statusPill,
        ]),
        el('p', { className: 'route-note', textContent: ch.note }),
        el('div', { className: 'route-chain' }, [
          primaryNodeEl,
          el('span', { className: 'route-arrow', 'aria-hidden': 'true', textContent: '->' }),
          fallbackNodeEl,
        ]),
        tierGroup,
      ],
    );
    list.appendChild(card);
    bindSpecular?.(card);
    cards.set(ch.id, { ch, card, statusPill, primaryNodeEl, primaryModelEl, fallbackNodeEl, tierButtons });
  }

  dom.routing = {
    cardShadowBlur,
    laneRefs,
    primaryEdgeBase,
    primaryEdgeFlow,
    fallbackEdgeBase,
    fallbackEdgeFlow,
    corePulse,
    coreRect,
    corePinIn,
    corePinOut,
    coreText,
    coreSub,
    primaryBox,
    primaryPin,
    primaryTitle,
    primarySub,
    fallbackBox,
    fallbackPin,
    fallbackTitle,
    fallbackSub,
    cards,
    latencyEl: document.getElementById('pipeline-latency'),
    badge: document.getElementById('pipeline-cooldown-badge'),
    cooldownText: document.getElementById('cooldown-text'),
    cooldownArc: document.getElementById('cooldown-arc'),
  };

  patchRouting(false);
}

function patchPipelineLanesOnly() {
  if (!dom.routing) return;
  const t = dict().console.routing;
  const pal = getPipelinePalette();
  const hasFocus = Boolean(state.activeRouteLane);

  for (const [id, ref] of dom.routing.laneRefs.entries()) {
    const color = pal[ref.colorKey];
    const isActive = state.activeRouteLane === id;
    const tier = state.routeTiers[id] || 'balanced';
    const suffix = t.tierSuffixes?.[tier] || tier;

    ref.group.classList.toggle('is-active', isActive);
    ref.traceBase.setAttribute('stroke', color);
    ref.traceBase.setAttribute('stroke-width', isActive ? '6' : '3.5');
    ref.traceBase.setAttribute('stroke-opacity', isActive ? '0.28' : hasFocus ? '0.06' : '0.14');
    ref.traceFlow.setAttribute('stroke', color);
    ref.traceFlow.setAttribute('stroke-width', isActive ? '2.6' : '1.9');
    ref.traceFlow.setAttribute('stroke-opacity', isActive ? '1' : hasFocus ? '0.35' : '0.88');
    ref.rect.setAttribute('fill', pal.nodeFill);
    ref.rect.setAttribute('stroke', isActive ? color : pal.strokeSoft);
    ref.rect.setAttribute('stroke-width', isActive ? '1.8' : '1');
    ref.label.setAttribute('fill', pal.textMain);
    ref.tierTag.setAttribute('fill', color);
    ref.tierTag.textContent = suffix;
    ref.pin.setAttribute('fill', color);
    ref.pin.setAttribute('stroke', pal.nodeFill);
  }
}

function patchRouting(animateLatency = false, { recovered = false } = {}) {
  if (!dom.routing) return;
  const t = dict().console.routing;
  const pal = getPipelinePalette();
  const isDown = state.simulateOutage;

  const latencyMs = `${computeEstimatedLatencyMs()} ms`;
  if (dom.routing.cardShadowBlur) {
    dom.routing.cardShadowBlur.setAttribute('dy', pal.isLight ? '3' : '4');
    dom.routing.cardShadowBlur.setAttribute('stdDeviation', pal.isLight ? '3.5' : '5');
    dom.routing.cardShadowBlur.setAttribute(
      'flood-color',
      pal.isLight ? 'rgba(20,22,28,0.09)' : 'rgba(0,0,0,0.45)',
    );
  }
  if (dom.routing.latencyEl) {
    if (animateLatency) animateNumber(dom.routing.latencyEl, latencyMs);
    else dom.routing.latencyEl.textContent = latencyMs;
  }

  if (dom.routing.badge && dom.routing.cooldownText && dom.routing.cooldownArc) {
    if (isDown) {
      dom.routing.badge.classList.add('is-cooling');
      dom.routing.cooldownText.textContent = `${t.pipelineCooldownLabel} ${state.cooldownSec}s`;
      const ratio = Math.max(0, Math.min(1, state.cooldownSec / COOLDOWN_MAX));
      dom.routing.cooldownArc.setAttribute('stroke-dashoffset', String((1 - ratio) * RING_CIRCUMFERENCE));
    } else {
      dom.routing.badge.classList.remove('is-cooling');
      dom.routing.cooldownText.textContent = recovered ? t.recoveredNotice : t.pipelineReadyLabel;
      dom.routing.cooldownArc.setAttribute('stroke-dashoffset', '0');
    }
  }

  patchPipelineLanesOnly();

  dom.routing.primaryEdgeBase.setAttribute('stroke', isDown ? pal.errColor : pal.primaryColor);
  dom.routing.primaryEdgeBase.setAttribute('stroke-width', isDown ? '1.5' : '4.5');
  dom.routing.primaryEdgeBase.setAttribute('stroke-opacity', isDown ? '0.16' : pal.isLight ? '0.16' : '0.2');
  dom.routing.primaryEdgeFlow.setAttribute('stroke', isDown ? pal.errColor : pal.primaryColor);
  dom.routing.primaryEdgeFlow.setAttribute('stroke-width', isDown ? '1.5' : '2.2');
  dom.routing.primaryEdgeFlow.classList.toggle('is-idle', isDown);

  dom.routing.fallbackEdgeBase.setAttribute('stroke', isDown ? pal.warnColor : pal.strokeSoft);
  dom.routing.fallbackEdgeBase.setAttribute('stroke-width', isDown ? '5' : '1.4');
  dom.routing.fallbackEdgeBase.setAttribute('stroke-opacity', isDown ? (pal.isLight ? '0.18' : '0.24') : '0.35');
  dom.routing.fallbackEdgeFlow.setAttribute('stroke', isDown ? pal.warnColor : pal.strokeSoft);
  dom.routing.fallbackEdgeFlow.setAttribute('stroke-width', isDown ? '2.4' : '1.3');
  dom.routing.fallbackEdgeFlow.classList.toggle('is-idle', !isDown);

  dom.routing.corePulse.setAttribute('stroke', pal.warnColor);
  dom.routing.corePulse.setAttribute('stroke-opacity', isDown ? (pal.isLight ? '0.26' : '0.35') : '0');
  dom.routing.coreRect.setAttribute('fill', pal.nodeFill);
  dom.routing.coreRect.setAttribute('stroke', isDown ? pal.warnColor : pal.indigoColor);
  dom.routing.corePinIn.setAttribute('fill', isDown ? pal.warnColor : pal.indigoColor);
  dom.routing.corePinIn.setAttribute('stroke', pal.nodeFill);
  dom.routing.corePinOut.setAttribute('fill', isDown ? pal.warnColor : pal.primaryColor);
  dom.routing.corePinOut.setAttribute('stroke', pal.nodeFill);
  dom.routing.coreText.setAttribute('fill', pal.textMain);
  dom.routing.coreSub.setAttribute('fill', isDown ? pal.warnColor : pal.primaryColor);
  dom.routing.coreSub.textContent = isDown ? `${t.pipelineCooldownLabel} (${state.cooldownSec}s)` : t.statusActive;

  dom.routing.primaryBox.setAttribute('fill', pal.nodeFill);
  dom.routing.primaryBox.setAttribute('stroke', isDown ? pal.errColor : pal.primaryColor);
  dom.routing.primaryBox.setAttribute('stroke-width', isDown ? '1.3' : '1.8');
  dom.routing.primaryBox.setAttribute('fill-opacity', isDown ? '0.68' : '1');
  dom.routing.primaryPin.setAttribute('fill', isDown ? pal.errColor : pal.primaryColor);
  dom.routing.primaryPin.setAttribute('stroke', pal.nodeFill);
  dom.routing.primaryTitle.setAttribute('fill', isDown ? pal.textSub : pal.textMain);
  dom.routing.primarySub.setAttribute('fill', isDown ? pal.errColor : pal.primaryColor);
  dom.routing.primarySub.textContent = isDown ? t.http429 : t.httpOk;

  dom.routing.fallbackBox.setAttribute('fill', pal.nodeFill);
  dom.routing.fallbackBox.setAttribute('stroke', isDown ? pal.warnColor : pal.strokeSoft);
  dom.routing.fallbackBox.setAttribute('stroke-width', isDown ? '2' : '1.2');
  dom.routing.fallbackPin.setAttribute('fill', isDown ? pal.warnColor : pal.strokeSoft);
  dom.routing.fallbackPin.setAttribute('stroke', pal.nodeFill);
  dom.routing.fallbackTitle.setAttribute('fill', isDown ? pal.textMain : pal.textSub);
  dom.routing.fallbackSub.setAttribute('fill', isDown ? pal.warnColor : pal.textSub);
  dom.routing.fallbackSub.textContent = isDown ? t.nodeTakeover : t.nodeStandby;

  for (const [id, ref] of dom.routing.cards.entries()) {
    const activeTier = state.routeTiers[id] || ref.ch.tier;
    const tierSuffix = t.tierSuffixes?.[activeTier] || activeTier;

    ref.card.classList.toggle('is-fallback', isDown);
    ref.statusPill.className = `tone-pill ${isDown ? 'warn' : 'ok'}`;
    ref.statusPill.textContent = isDown ? t.statusFallback : t.statusActive;
    ref.primaryNodeEl.className = `route-node${isDown ? ' is-down' : ' is-live'}`;
    ref.primaryModelEl.textContent = `${ref.ch.primary} (${tierSuffix})`;
    ref.fallbackNodeEl.className = `route-node${isDown ? ' is-takeover' : ''}`;

    for (const [tierKey, btn] of ref.tierButtons.entries()) {
      btn.setAttribute('aria-pressed', String(activeTier === tierKey));
    }
  }
}

/* ---------------- Console: Life & Soul (24h Rhythm + Mood Physics) ---------------- */

function buildLife() {
  const t = dict().console.life;
  const pills = document.getElementById('life-scene-pills');
  const stage = document.getElementById('life-stage');
  if (!pills || !stage) return;

  pills.textContent = '';
  const sceneButtons = new Map();
  for (const scene of t.scenes) {
    const btn = el('button', {
      type: 'button',
      className: 'filter-pill',
      'aria-pressed': 'false',
      textContent: scene.label,
      onClick: () => {
        state.lifeSceneId = scene.id;
        patchLife(true);
        patchHeroDock();
      },
    });
    pills.appendChild(btn);
    sceneButtons.set(scene.id, btn);
  }

  stage.textContent = '';

  const moodPill = el('span', { className: 'tone-pill violet' });
  const clockEl = el('span', { className: 'mono tabular life-clock' });

  const makeGauge = (key, label) => {
    const valEl = el('span', { className: 'mono tabular life-gauge-val' });
    const fillEl = el('div', { className: `life-gauge-fill is-${key}` });
    const row = el('div', { className: 'life-gauge-row' }, [
      el('div', { className: 'life-gauge-head' }, [
        el('span', { className: 'life-gauge-label', textContent: label }),
        valEl,
      ]),
      el('div', { className: 'life-gauge-track' }, [fillEl]),
    ]);
    return { row, valEl, fillEl };
  };

  const gEnergy = makeGauge('energy', t.gaugeLabels.energy);
  const gFocus = makeGauge('focus', t.gaugeLabels.focus);
  const gAfterglow = makeGauge('afterglow', t.gaugeLabels.afterglow);

  const schedModEl = el('span', { className: 'mono life-mod-chip' });
  const schedWinEl = el('span', { className: 'life-sched-text' });

  const gaugesCard = el('div', { className: 'life-card', 'data-specular': '' }, [
    el('div', { className: 'life-card-head' }, [
      el('h4', { className: 'life-card-title', textContent: t.gaugesTitle }),
      moodPill,
    ]),
    clockEl,
    el('div', { className: 'life-gauges' }, [gEnergy.row, gFocus.row, gAfterglow.row]),
    el('div', { className: 'life-schedule-box' }, [
      el('div', { className: 'life-sched-top' }, [
        el('span', { className: 'life-sched-label', textContent: t.scheduleLabel }),
        schedModEl,
      ]),
      schedWinEl,
    ]),
  ]);

  const arcStagePill = el('span', { className: 'tone-pill cyan' });
  const arcNameEl = el('div', { className: 'life-arc-name' });
  const arcPctEl = el('span', { className: 'mono tabular life-gauge-val' });
  const arcFillEl = el('div', { className: 'life-gauge-fill is-arc' });
  const arcModEl = el('span', { className: 'mono life-mod-chip' });
  const arcNoteEl = el('p', { className: 'life-arc-note' });
  const jumpBtn = el('button', {
    type: 'button',
    className: 'inspector-jump-btn',
    textContent: `↗ ${t.jumpToMri}`,
    onClick: () => {
      const targetId = jumpBtn.getAttribute('data-mri-node') || 'n2';
      locateMriNode(targetId);
    },
  });

  const arcCard = el('div', { className: 'life-card', 'data-specular': '' }, [
    el('div', { className: 'life-card-head' }, [
      el('h4', { className: 'life-card-title', textContent: t.arcTitle }),
      arcStagePill,
    ]),
    el('div', { className: 'life-arc-head' }, [arcNameEl, arcPctEl]),
    el('div', { className: 'life-gauge-track' }, [arcFillEl]),
    arcNoteEl,
    el('div', { className: 'life-card-foot' }, [arcModEl, jumpBtn]),
  ]);

  const diaryTitleEl = el('h5', { className: 'life-entry-title' });
  const diaryBodyEl = el('p', { className: 'life-entry-body' });
  const diaryCard = el('article', { className: 'life-card', 'data-specular': '' }, [
    el('div', { className: 'life-card-head' }, [
      el('h4', { className: 'life-card-title mono', textContent: t.diaryHeading }),
      el('span', { className: 'tone-pill gold', textContent: t.demoTag }),
    ]),
    diaryTitleEl,
    diaryBodyEl,
  ]);

  const thoughtBodyEl = el('blockquote', { className: 'life-thought-quote' });
  const thoughtMetaEl = el('div', { className: 'mono life-mod-chip' });
  const thoughtCard = el('article', { className: 'life-card', 'data-specular': '' }, [
    el('div', { className: 'life-card-head' }, [
      el('h4', { className: 'life-card-title mono', textContent: t.thoughtHeading }),
    ]),
    thoughtBodyEl,
    thoughtMetaEl,
  ]);

  const colLeft = el('div', { className: 'life-col' }, [gaugesCard, arcCard]);
  const colRight = el('div', { className: 'life-col' }, [diaryCard, thoughtCard]);
  stage.appendChild(colLeft);
  stage.appendChild(colRight);

  [gaugesCard, arcCard, diaryCard, thoughtCard].forEach((c) => bindSpecular?.(c));

  dom.life = {
    sceneButtons,
    moodPill,
    clockEl,
    gEnergy,
    gFocus,
    gAfterglow,
    schedModEl,
    schedWinEl,
    arcStagePill,
    arcNameEl,
    arcPctEl,
    arcFillEl,
    arcModEl,
    arcNoteEl,
    jumpBtn,
    diaryTitleEl,
    diaryBodyEl,
    thoughtBodyEl,
    thoughtMetaEl,
  };

  patchLife(false);
}

function patchLife(shouldAnimate = false) {
  if (!dom.life) return;
  const t = dict().console.life;
  const scene = t.scenes.find((s) => s.id === state.lifeSceneId) || t.scenes[0];

  for (const [id, btn] of dom.life.sceneButtons.entries()) {
    btn.setAttribute('aria-pressed', String(id === scene.id));
  }

  dom.life.moodPill.className = `tone-pill ${scene.tone}`;
  dom.life.moodPill.textContent = scene.moodTag;
  dom.life.clockEl.textContent = scene.clock;

  const setGauge = (g, val) => {
    const label = `${val}%`;
    if (shouldAnimate) animateNumber(g.valEl, label);
    else g.valEl.textContent = label;
    g.fillEl.style.width = `${val}%`;
  };
  setGauge(dom.life.gEnergy, scene.energy);
  setGauge(dom.life.gFocus, scene.focus);
  setGauge(dom.life.gAfterglow, scene.afterglow);

  dom.life.schedModEl.textContent = `astrbot/core/companion/${scene.scheduleModule}`;
  dom.life.schedWinEl.textContent = scene.scheduleWindow;

  dom.life.arcStagePill.className = `tone-pill ${scene.tone}`;
  dom.life.arcStagePill.textContent = scene.arcStage;
  dom.life.arcNameEl.textContent = scene.arcName;
  if (shouldAnimate) animateNumber(dom.life.arcPctEl, `${scene.arcProgress}%`);
  else dom.life.arcPctEl.textContent = `${scene.arcProgress}%`;
  dom.life.arcFillEl.style.width = `${scene.arcProgress}%`;
  dom.life.arcModEl.textContent = `astrbot/core/companion/${scene.arcModule}`;
  dom.life.arcNoteEl.textContent = scene.arcNote;
  dom.life.jumpBtn.setAttribute('data-mri-node', scene.mriNodeId || 'n2');

  dom.life.diaryTitleEl.textContent = scene.diaryTitle;
  dom.life.diaryBodyEl.textContent = scene.diaryBody;
  dom.life.thoughtBodyEl.textContent = scene.thoughtBody;
  dom.life.thoughtMetaEl.textContent = `astrbot/core/companion/${scene.thoughtMeta}`;
}

/* ---------------- Console: Studio & Social (KaTeX Card + Meme Recall + Drawing/Social) ---------------- */

function buildStudio() {
  const t = dict().console.studio;
  const pills = document.getElementById('studio-mode-pills');
  const stage = document.getElementById('studio-stage');
  if (!pills || !stage) return;

  pills.textContent = '';
  const modeButtons = new Map();
  for (const m of t.modes) {
    const btn = el('button', {
      type: 'button',
      className: 'filter-pill',
      'aria-pressed': 'false',
      textContent: m.label,
      onClick: () => {
        state.studioMode = m.id;
        patchStudio();
        patchHeroDock();
      },
    });
    pills.appendChild(btn);
    modeButtons.set(m.id, btn);
  }

  stage.textContent = '';

  // --- Mode 1: Offline KaTeX Answer Card ---
  const btnDeriv = el('button', {
    type: 'button',
    className: 'filter-pill',
    'aria-pressed': 'true',
    textContent: t.card.toggleDerivation,
    onClick: () => {
      state.cardView = 'derivation';
      patchStudio();
      patchHeroDock();
    },
  });
  const btnTake = el('button', {
    type: 'button',
    className: 'filter-pill',
    'aria-pressed': 'false',
    textContent: t.card.toggleTakeaway,
    onClick: () => {
      state.cardView = 'takeaway';
      patchStudio();
      patchHeroDock();
    },
  });

  const derivList = el(
    'div',
    { className: 'katex-steps-grid' },
    t.card.derivationSteps.map((s) =>
      el('div', { className: 'katex-step-card' }, [
        el('span', { className: 'mono tabular katex-step-num', textContent: s.step }),
        el('strong', { className: 'katex-step-title', textContent: s.title }),
        el('p', { className: 'katex-step-body', textContent: s.body }),
      ]),
    ),
  );

  const takeawayBox = el('div', { className: 'katex-takeaway-box', hidden: '' }, [
    el('strong', { className: 'katex-takeaway-title', textContent: t.card.takeawayTitle }),
    el('p', { className: 'katex-takeaway-body', textContent: t.card.takeawayBody }),
    el(
      'ul',
      { className: 'katex-takeaway-list' },
      t.card.takeawayBullets.map((b) => el('li', { textContent: b })),
    ),
  ]);

  const cardPane = el('div', { className: 'studio-pane', 'data-studio-pane': 'card' }, [
    el('div', { className: 'katex-card-shell', 'data-specular': '' }, [
      el('div', { className: 'studio-pane-head' }, [
        el('span', { className: 'tone-pill ok', textContent: t.card.badge }),
        el('span', { className: 'mono life-mod-chip', textContent: `astrbot/core/companion/${t.card.module}` }),
      ]),
      el('h4', { className: 'katex-card-title', textContent: t.card.title }),
      el('p', { className: 'katex-card-sub', textContent: t.card.subtitle }),
      el('div', { className: 'katex-formula-well' }, [
        el('div', { className: 'katex-formula-main', 'aria-label': t.card.formulaMain }, [
          el('var', { textContent: 'M' }),
          '(',
          el('var', { textContent: 't' }),
          ') = ',
          el('var', { textContent: 'M' }),
          el('sub', { textContent: '0' }),
          ' · ',
          el('var', { textContent: 'e' }),
          el('sup', { textContent: '−λt' }),
          ' + ',
          el('span', { className: 'katex-integral' }, [
            el('span', { className: 'katex-int-sign', 'aria-hidden': 'true', textContent: '∫' }),
            el('span', { className: 'katex-int-limits' }, [
              el('span', { className: 'katex-int-hi', textContent: 't' }),
              el('span', { className: 'katex-int-lo', textContent: '0' }),
            ]),
          ]),
          ' ',
          el('var', { textContent: 'α' }),
          ' · ',
          el('var', { textContent: 'u' }),
          '(',
          el('var', { textContent: 'τ' }),
          ') · ',
          el('var', { textContent: 'e' }),
          el('sup', { textContent: '−λ(t−τ)' }),
          ' d',
          el('var', { textContent: 'τ' }),
        ]),
        el('div', { className: 'katex-formula-cap', textContent: t.card.formulaCaption }),
      ]),
      el('div', { className: 'katex-toggle-bar' }, [
        el('div', { className: 'filter-pills', role: 'group', 'aria-label': dict().aria.cardViewToggle }, [btnDeriv, btnTake]),
      ]),
      derivList,
      takeawayBox,
    ]),
  ]);

  // --- Mode 2: Semantic Meme Studio ---
  const memeScenarioButtons = new Map();
  const memeChipGroup = el(
    'div',
    { className: 'filter-pills meme-scenario-pills', role: 'group', 'aria-label': dict().aria.memeScenarios },
    t.meme.scenarios.map((sc) => {
      const btn = el('button', {
        type: 'button',
        className: 'filter-pill',
        'aria-pressed': 'false',
        textContent: sc.label,
        onClick: () => {
          state.memeScenarioId = sc.id;
          patchStudio();
          patchHeroDock();
        },
      });
      memeScenarioButtons.set(sc.id, btn);
      return btn;
    }),
  );
  const memeQueryEl = el('div', { className: 'meme-query-box' });
  const memeListEl = el('div', { className: 'meme-candidates' });

  const memePane = el('div', { className: 'studio-pane', 'data-studio-pane': 'meme', hidden: '' }, [
    el('div', { className: 'studio-box', 'data-specular': '' }, [
      el('div', { className: 'studio-pane-head' }, [
        el('span', { className: 'tone-pill cyan', textContent: t.meme.badge }),
        el('span', { className: 'mono life-mod-chip', textContent: t.meme.module }),
      ]),
      el('p', { className: 'studio-pane-desc', textContent: t.meme.desc }),
      memeChipGroup,
      memeQueryEl,
      memeListEl,
    ]),
  ]);

  // --- Mode 3: Drawing & Social Touchpoints ---
  const qzoneStatusPill = el('span', { className: 'tone-pill gold' });
  const qzoneApproveBtn = el('button', {
    type: 'button',
    className: 'studio-action-btn',
    'aria-pressed': 'false',
    textContent: t.social.qzoneBtnApprove,
    onClick: (e) => {
      state.qzoneDraftApproved = true;
      emitSparkles(e.currentTarget, 'ok');
      patchStudio();
      patchHeroDock();
      announce(t.social.qzoneAnnounceApproved);
    },
  });
  const qzoneHoldBtn = el('button', {
    type: 'button',
    className: 'studio-action-btn',
    'aria-pressed': 'true',
    textContent: t.social.qzoneBtnHold,
    onClick: () => {
      state.qzoneDraftApproved = false;
      patchStudio();
      patchHeroDock();
      announce(t.social.qzoneAnnounceHeld);
    },
  });

  const qzoneCard = el('div', { className: 'studio-box', 'data-specular': '' }, [
    el('div', { className: 'studio-pane-head' }, [
      el('h4', { className: 'life-card-title mono', textContent: t.social.qzoneHeading }),
      qzoneStatusPill,
    ]),
    el('span', { className: 'studio-demo-sub', textContent: t.social.qzoneDemoTag }),
    el('h5', { className: 'life-entry-title', textContent: t.social.qzoneTitle }),
    el('blockquote', { className: 'life-thought-quote', textContent: t.social.qzoneBody }),
    el('div', { className: 'studio-btn-row' }, [qzoneApproveBtn, qzoneHoldBtn]),
  ]);

  const drawingCard = el('div', { className: 'studio-box', 'data-specular': '' }, [
    el('div', { className: 'studio-pane-head' }, [
      el('h4', { className: 'life-card-title mono', textContent: t.social.drawingHeading }),
    ]),
    el('div', { className: 'drawing-compare' }, [
      el('div', { className: 'drawing-block' }, [
        el('span', { className: 'drawing-label', textContent: t.social.drawingRawLabel }),
        el('p', { className: 'drawing-raw', textContent: t.social.drawingRawText }),
      ]),
      el('div', { className: 'drawing-block is-opt' }, [
        el('span', { className: 'drawing-label', textContent: t.social.drawingOptLabel }),
        el('code', { className: 'drawing-opt mono', textContent: t.social.drawingOptText }),
      ]),
    ]),
    el('span', { className: 'tone-pill indigo mono', textContent: t.social.drawingBatchStatus }),
  ]);

  const touchGrid = el(
    'div',
    { className: 'touchpoints-grid' },
    t.social.touchpoints.map((tp) =>
      el('div', { className: 'touchpoint-card' }, [
        el('div', { className: 'touchpoint-top' }, [
          el('strong', { textContent: tp.title }),
          el('span', { className: `tone-pill ${tp.tone} mono`, textContent: tp.file }),
        ]),
        el('p', { textContent: tp.desc }),
      ]),
    ),
  );

  const socialPane = el('div', { className: 'studio-pane', 'data-studio-pane': 'social', hidden: '' }, [
    el('div', { className: 'social-top-grid' }, [qzoneCard, drawingCard]),
    el('div', { className: 'touchpoints-wrap' }, [
      el('h4', { className: 'touchpoints-heading', textContent: t.social.touchpointsHeading }),
      touchGrid,
    ]),
  ]);

  stage.appendChild(cardPane);
  stage.appendChild(memePane);
  stage.appendChild(socialPane);

  stage.querySelectorAll('[data-specular]').forEach((node) => bindSpecular?.(node));

  dom.studio = {
    modeButtons,
    cardPane,
    memePane,
    socialPane,
    btnDeriv,
    btnTake,
    derivList,
    takeawayBox,
    memeScenarioButtons,
    memeQueryEl,
    memeListEl,
    qzoneStatusPill,
    qzoneApproveBtn,
    qzoneHoldBtn,
  };

  patchStudio();
}

function patchStudio() {
  if (!dom.studio) return;
  const t = dict().console.studio;

  for (const [id, btn] of dom.studio.modeButtons.entries()) {
    btn.setAttribute('aria-pressed', String(id === state.studioMode));
  }

  dom.studio.cardPane.hidden = state.studioMode !== 'card';
  dom.studio.memePane.hidden = state.studioMode !== 'meme';
  dom.studio.socialPane.hidden = state.studioMode !== 'social';

  // Card toggle
  const isDeriv = state.cardView === 'derivation';
  dom.studio.btnDeriv.setAttribute('aria-pressed', String(isDeriv));
  dom.studio.btnTake.setAttribute('aria-pressed', String(!isDeriv));
  dom.studio.derivList.hidden = !isDeriv;
  dom.studio.takeawayBox.hidden = isDeriv;

  // Meme scenario candidates
  const sc = t.meme.scenarios.find((x) => x.id === state.memeScenarioId) || t.meme.scenarios[0];
  for (const [id, btn] of dom.studio.memeScenarioButtons.entries()) {
    btn.setAttribute('aria-pressed', String(id === sc.id));
  }
  dom.studio.memeQueryEl.textContent = sc.query;
  dom.studio.memeListEl.textContent = '';
  for (const cand of sc.candidates) {
    const row = el('div', { className: 'meme-cand-row' }, [
      el('div', { className: 'meme-cand-top' }, [
        el('strong', { className: 'meme-cand-title', textContent: cand.title }),
        el('span', { className: `tone-pill ${cand.tone} mono tabular`, textContent: `${t.meme.scoreLabel} ${(cand.score / 100).toFixed(2)}` }),
      ]),
      el('div', { className: 'life-gauge-track' }, [
        el('div', { className: `meme-score-fill tone-${cand.tone}`, style: `width: ${cand.score}%` }),
      ]),
      el('div', { className: 'meme-cand-foot' }, [
        el(
          'div',
          { className: 'meme-tags' },
          cand.tags.map((tg) => el('span', { className: 'meme-tag-chip', textContent: `#${tg}` })),
        ),
        el('span', { className: 'mono meme-status-tag', textContent: cand.status }),
      ]),
    ]);
    dom.studio.memeListEl.appendChild(row);
  }

  // Qzone draft toggle
  const approved = state.qzoneDraftApproved;
  dom.studio.qzoneStatusPill.className = `tone-pill ${approved ? 'ok' : 'gold'}`;
  dom.studio.qzoneStatusPill.textContent = approved ? t.social.qzoneStatusApproved : t.social.qzoneStatusHeld;
  dom.studio.qzoneApproveBtn.setAttribute('aria-pressed', String(approved));
  dom.studio.qzoneHoldBtn.setAttribute('aria-pressed', String(!approved));
}

/* ---------------- Full Capability Atlas (#atlas) ---------------- */

function buildAtlas() {
  const t = dict().atlas;
  const grid = document.getElementById('atlas-grid');
  if (!grid) return;

  grid.textContent = '';
  const cards = [];

  for (const item of t.cards) {
    const actionBtn = item.consoleTab
      ? el('button', {
          type: 'button',
          className: 'atlas-jump-btn',
          textContent: `↗ ${t.jumpConsole}`,
          onClick: () => navigateToConsoleTab(item.consoleTab, { scroll: true, focusHeading: true }),
        })
      : el('a', {
          className: 'atlas-jump-btn',
          href: '#install',
          textContent: `↓ ${t.jumpInstall}`,
        });

    const card = el('article', { className: 'atlas-card', 'data-specular': '' }, [
      el('div', { className: 'atlas-card-top' }, [
        el('span', { className: `tone-pill ${item.tone}`, textContent: item.badge }),
        el('span', { className: 'mono tabular atlas-metric', textContent: item.metric }),
      ]),
      el('h3', { className: 'atlas-card-title', textContent: item.title }),
      el('p', { className: 'atlas-card-desc', textContent: item.desc }),
      el(
        'div',
        { className: 'atlas-modules' },
        item.modules.map((mod) => el('code', { className: 'atlas-mod-chip mono', textContent: mod })),
      ),
      el('div', { className: 'atlas-card-foot' }, [
        el('a', {
          className: 'plugin-link',
          href: buildRepoPathUrl(item.repoPath),
          target: '_blank',
          rel: 'noopener noreferrer',
          'aria-label': formatTemplate(dict().aria.openPath, { path: item.repoPath }),
          textContent: `${t.viewDir} ↗`,
        }),
        actionBtn,
      ]),
    ]);
    grid.appendChild(card);
    bindSpecular?.(card);
    cards.push({ category: item.category, card });
  }

  dom.atlas = { cards };
  patchAtlas();
}

function patchAtlas() {
  if (!dom.atlas) return;
  document.querySelectorAll('[data-atlas-filter]').forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.getAttribute('data-atlas-filter') === state.atlasFilter));
  });
  for (const ref of dom.atlas.cards) {
    ref.card.hidden = !(state.atlasFilter === 'all' || ref.category === state.atlasFilter);
  }
}

/* ---------------- One-Turn Real Difference (#compare top card) ---------------- */

function renderOneTurnCompare() {
  const t = dict().compare.oneTurn;
  const host = document.getElementById('one-turn-compare');
  if (!host || !t) return;

  host.textContent = '';
  host.appendChild(
    el('div', { className: 'one-turn-head' }, [
      el('span', { className: 'tone-pill gold', textContent: t.badge }),
      el('div', { className: 'one-turn-prompt' }, [
        el('span', { className: 'one-turn-prompt-label', textContent: t.promptLabel }),
        el('p', { className: 'one-turn-prompt-text', textContent: t.promptText }),
      ]),
    ]),
  );

  const vanillaCol = el('div', { className: 'one-turn-col is-vanilla' }, [
    el('div', { className: 'one-turn-col-head' }, [
      el('h3', { textContent: t.vanillaTitle }),
      el('span', { className: 'one-turn-muted-tag', textContent: t.vanillaTag }),
    ]),
    el('p', { className: 'one-turn-reply', textContent: t.vanillaReply }),
    el(
      'div',
      { className: 'one-turn-signals' },
      t.vanillaSignals.map((sig) => el('span', { className: 'one-turn-muted-chip', textContent: sig })),
    ),
  ]);

  const irisCol = el('div', { className: 'one-turn-col is-iris' }, [
    el('div', { className: 'one-turn-col-head' }, [
      el('h3', { textContent: t.irisTitle }),
      el('span', { className: 'tone-pill indigo', textContent: t.irisTag }),
    ]),
    el('p', { className: 'one-turn-reply', textContent: t.irisReply }),
    el(
      'div',
      { className: 'one-turn-signals' },
      t.irisSignals.map((sig) => el('span', { className: `tone-pill ${sig.tone} mono`, textContent: sig.label })),
    ),
  ]);

  host.appendChild(el('div', { className: 'one-turn-grid' }, [vanillaCol, irisCol]));
}

/* ---------------- Optional Release Status Hydration (release-status.json) ---------------- */

function formatReleaseDate(isoStr) {
  if (typeof isoStr !== 'string') return '';
  const m = isoStr.trim().match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/);
  return m ? `${m[1]} ${m[2]} UTC` : isoStr.trim().slice(0, 16);
}

function patchReleaseStatus() {
  const status = state.releaseStatus;
  const installBadge = document.getElementById('install-release-status');
  const footerMeta = document.getElementById('footer-release-meta');

  if (!status) {
    if (installBadge) installBadge.hidden = true;
    if (footerMeta) footerMeta.textContent = 'Core v4.29.4 · AGPL-3.0';
    return;
  }

  const t = dict();
  const vars = {
    version: status.coreVersion,
    sha: status.shortSha,
    date: status.builtDate,
  };

  if (installBadge) {
    installBadge.textContent = formatTemplate(t.install.releaseStatusBadge, vars);
    installBadge.hidden = false;
  }
  if (footerMeta) {
    const suffix = formatTemplate(t.footer.releaseMeta, vars);
    footerMeta.textContent = `Core v${status.coreVersion} · AGPL-3.0 · ${suffix}`;
  }
}

async function hydrateReleaseStatus() {
  if (window.location.protocol !== 'http:' && window.location.protocol !== 'https:') return;
  try {
    const res = await fetch(resolveSiteAssetUrl('./release-status.json'), { cache: 'no-store' });
    if (!res.ok) return;
    const data = await res.json();
    if (!data || data.available !== true) return;
    const rawSha = typeof data.git_sha === 'string' ? data.git_sha.trim() : '';
    const rawBuilt = typeof data.built_at === 'string' ? data.built_at.trim() : '';
    if (!/^[0-9a-f]{7,40}$/i.test(rawSha) || !rawBuilt) return;
    const rawVer = typeof data.core_version === 'string' && /^[0-9]+\.[0-9]+(?:\.[0-9A-Za-z.-]+)?$/.test(data.core_version.trim())
      ? data.core_version.trim()
      : '4.29.4';
    state.releaseStatus = {
      coreVersion: rawVer,
      shortSha: rawSha.slice(0, 7),
      builtDate: formatReleaseDate(rawBuilt),
    };
    patchReleaseStatus();
  } catch {
    // Silent no-op on offline/404/local preview.
  }
}

/* ---------------- Architecture 5-Layer Probes + Band Highlight (in-place patch) ---------------- */

function buildRepoPathUrl(path) {
  const clean = path.replace(/^\/+|\/+$/g, '');
  const isDir = path.endsWith('/');
  return `${REPO_URL}/${isDir ? 'tree' : 'blob'}/main/${clean}`;
}

function buildArchitecture() {
  const t = dict().arch;
  const probes = document.getElementById('layer-probes');
  const detail = document.getElementById('probe-detail');
  if (!probes || !detail) return;

  probes.textContent = '';
  const buttons = new Map();

  for (const layer of t.layers) {
    const btn = el(
      'button',
      {
        type: 'button',
        className: 'probe-card',
        'data-specular': '',
        'aria-pressed': 'false',
        onClick: () => {
          state.selectedLayerId = layer.id;
          patchArchitecture();
        },
      },
      [
        el('span', { className: `tone-pill ${layer.tone} probe-pill`, textContent: layer.short }),
        el('span', { className: 'probe-title', textContent: layer.name }),
      ],
    );
    probes.appendChild(btn);
    bindSpecular?.(btn);
    buttons.set(layer.id, { layer, btn });
  }

  detail.textContent = '';
  const headingEl = el('h3');
  const summaryEl = el('p');
  const pathList = el('div', { className: 'path-list' });
  detail.appendChild(el('div', {}, [headingEl, summaryEl]));
  detail.appendChild(
    el('div', {}, [
      el('span', { className: 'probe-sub probe-path-label', textContent: t.pathLabel }),
      pathList,
    ]),
  );

  dom.arch = {
    buttons,
    headingEl,
    summaryEl,
    pathList,
    highlightEl: document.getElementById('arch-layer-highlight'),
  };

  patchArchitecture();
}

function patchArchitecture() {
  if (!dom.arch) return;
  const t = dict();
  const layers = t.arch.layers;

  for (const [id, ref] of dom.arch.buttons.entries()) {
    ref.btn.setAttribute('aria-pressed', String(id === state.selectedLayerId));
  }

  const active = layers.find((l) => l.id === state.selectedLayerId) || layers[0];
  dom.arch.headingEl.textContent = active.name;
  dom.arch.summaryEl.textContent = active.summary;

  dom.arch.pathList.textContent = '';
  for (const p of active.paths) {
    const link = el('a', {
      className: 'path-chip mono',
      href: buildRepoPathUrl(p),
      target: '_blank',
      rel: 'noopener noreferrer',
      'aria-label': formatTemplate(t.aria.openPath, { path: p }),
      textContent: `${p} ↗`,
    });
    dom.arch.pathList.appendChild(link);
  }

  if (dom.arch.highlightEl && active.band) {
    dom.arch.highlightEl.style.top = `${(active.band.top * 100).toFixed(2)}%`;
    dom.arch.highlightEl.style.height = `${(active.band.height * 100).toFixed(2)}%`;
    dom.arch.highlightEl.setAttribute('data-tone', active.tone);
  }
}

/* ---------------- Comparison Table ---------------- */

function renderComparison() {
  const t = dict().compare;
  const tbody = document.getElementById('compare-tbody');
  if (!tbody) return;
  tbody.textContent = '';

  for (const row of t.rows) {
    tbody.appendChild(
      el('tr', {}, [
        el('td', { textContent: row.dim }),
        el('td', { textContent: row.upstream }),
        el('td', { textContent: row.iris }),
      ]),
    );
  }
}

/* ---------------- Plugins Matrix (build once per lang, filter via hidden) ---------------- */

function buildPlugins() {
  const t = dict().plugins;
  const grid = document.getElementById('plugins-grid');
  if (!grid) return;

  grid.textContent = '';
  const cards = [];

  for (const item of t.items) {
    const isBuiltin = item.group === 'builtin';
    const card = el('article', { className: 'plugin-card', 'data-specular': '' }, [
      el('div', { className: 'plugin-top' }, [
        el('span', { className: `tone-pill ${isBuiltin ? 'ok' : 'gold'}`, textContent: isBuiltin ? t.builtinBadge : t.optionalBadge }),
        el('span', { className: 'mono tabular plugin-ver', textContent: item.version }),
      ]),
      el('h3', { className: 'plugin-title', textContent: item.display }),
      el('code', { className: 'plugin-id mono', textContent: item.name }),
      el('p', { className: 'plugin-desc', textContent: item.desc }),
      el('div', { className: 'plugin-foot' }, [
        el('span', { textContent: item.origin }),
        el('a', {
          className: 'plugin-link',
          href: item.url,
          target: '_blank',
          rel: 'noopener noreferrer',
          textContent: t.viewSource,
        }),
      ]),
    ]);
    grid.appendChild(card);
    bindSpecular?.(card);
    cards.push({ group: item.group, card });
  }

  dom.plugins = { cards };
  patchPlugins();
}

function patchPlugins() {
  if (!dom.plugins) return;
  document.querySelectorAll('[data-plugin-filter]').forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.getAttribute('data-plugin-filter') === state.pluginFilter));
  });
  for (const ref of dom.plugins.cards) {
    ref.card.hidden = !(state.pluginFilter === 'all' || ref.group === state.pluginFilter);
  }
}

/* ---------------- Install & Safe Update Workbench ---------------- */

function renderInstall() {
  const t = dict().install;
  const codeRelease = document.getElementById('code-release');
  const codeUpdate = document.getElementById('code-update');
  const codeSource = document.getElementById('code-source');
  const shellLabel = document.getElementById('update-shell-label');
  const whitelist = document.getElementById('whitelist-list');

  if (codeRelease) codeRelease.textContent = t.releaseCode;
  if (codeSource) codeSource.textContent = t.sourceCode;
  if (codeUpdate) {
    codeUpdate.textContent = state.updateOs === 'win' ? t.updateCodeWin : t.updateCodeUnix;
  }
  if (shellLabel) {
    shellLabel.textContent = state.updateOs === 'win' ? 'Windows PowerShell 5.1+' : 'Bash / Linux / macOS';
  }

  document.querySelectorAll('[data-os]').forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.getAttribute('data-os') === state.updateOs));
  });

  if (whitelist) {
    whitelist.textContent = '';
    for (const item of t.whitelistItems) {
      whitelist.appendChild(
        el('li', {}, [
          el('span', { className: 'whitelist-path mono', textContent: item.path }),
          el('span', { className: 'whitelist-note', textContent: item.note }),
        ]),
      );
    }
  }

  const faqCard = document.getElementById('install-faq');
  const faqList = document.getElementById('install-faq-list');
  if (faqList && Array.isArray(t.faqItems) && t.faqItems.length > 0) {
    faqList.textContent = '';
    for (const item of t.faqItems) {
      faqList.appendChild(
        el('details', { className: 'faq-item' }, [
          el('summary', { textContent: item.q }),
          el('p', { textContent: item.a }),
        ]),
      );
    }
    if (faqCard) faqCard.hidden = false;
  }
}

const copyResetTimers = new WeakMap();

function resetAllCopyStates() {
  const installCopyLabel = dict().install.copyBtn;
  document.querySelectorAll('[data-copy-target]').forEach((btn) => {
    const timer = copyResetTimers.get(btn);
    if (timer) {
      clearTimeout(timer);
      copyResetTimers.delete(btn);
    }
    btn.classList.remove('is-copied');
    const span = btn.querySelector('span');
    if (span) span.textContent = installCopyLabel;
    const block = btn.closest('.code-block');
    const hint = block?.querySelector('.copy-fallback-hint');
    if (hint) {
      hint.hidden = true;
      hint.textContent = '';
    }
  });
  const copyLinkBtn = document.getElementById('copy-view-link-btn');
  if (copyLinkBtn) {
    const timer = copyResetTimers.get(copyLinkBtn);
    if (timer) {
      clearTimeout(timer);
      copyResetTimers.delete(copyLinkBtn);
    }
    copyLinkBtn.classList.remove('is-copied');
    const span = copyLinkBtn.querySelector('span');
    if (span) span.textContent = dict().console.copyViewLink;
  }
}

function bindKeyboardTabs(tablistId, onSelect) {
  const list = document.getElementById(tablistId);
  if (!list) return;
  const tabs = Array.from(list.querySelectorAll('[role="tab"]'));
  list.addEventListener('keydown', (e) => {
    const idx = tabs.indexOf(document.activeElement);
    if (idx === -1) return;
    let next = idx;
    if (e.key === 'ArrowRight') next = (idx + 1) % tabs.length;
    else if (e.key === 'ArrowLeft') next = (idx - 1 + tabs.length) % tabs.length;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = tabs.length - 1;
    else return;
    e.preventDefault();
    tabs[next].focus();
    onSelect(tabs[next]);
  });
}

function selectNodeText(targetNode) {
  if (!targetNode || !window.getSelection) return;
  try {
    const range = document.createRange();
    range.selectNodeContents(targetNode);
    const sel = window.getSelection();
    sel?.removeAllRanges();
    sel?.addRange(range);
  } catch {
    // Ignore selection API errors in restricted environments.
  }
}

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback.
    }
  }
  const prevFocus = document.activeElement;
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.className = 'copy-temp-textarea';
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand('copy');
  } catch {
    ok = false;
  }
  document.body.removeChild(area);
  if (prevFocus && typeof prevFocus.focus === 'function') {
    try {
      prevFocus.focus({ preventScroll: true });
    } catch {
      // Ignore focus restoration errors.
    }
  }
  return ok;
}

function renderAll() {
  applyStaticI18n();
  syncThemeAndAssets({ immediate: true });
  buildMemory();
  buildDesk();
  buildMri();
  buildRouting();
  buildLife();
  buildStudio();
  buildHeroDock();
  buildAtlas();
  buildArchitecture();
  renderOneTurnCompare();
  renderComparison();
  buildPlugins();
  renderInstall();
  patchReleaseStatus();
  resetAllCopyStates();
  selectTabGroup('console-tablist', 'console-tab-indicator', 'data-console-tab', state.consoleTab, 'panel-');
  selectTabGroup('install-tablist', 'install-tab-indicator', 'data-install-tab', state.installTab, 'ipanel-');
  const toggleOutage = document.getElementById('toggle-outage');
  if (toggleOutage) toggleOutage.checked = state.simulateOutage;
  syncCooldownTimerState();
  refreshOptics();

  requestAnimationFrame(() => {
    updateTabIndicator('console-tablist', 'console-tab-indicator');
    updateTabIndicator('install-tablist', 'install-tab-indicator');
  });
}

function initEvents() {
  // Interactive optical pulse when clicking empty hero sky
  const heroSection = document.getElementById('hero');
  heroSection?.addEventListener('click', (e) => {
    if (e.target.closest('a, button, .telemetry-dock')) return;
    observatory?.pulse(e.clientX, e.clientY);
  });

  // Theme toggle with optical circular wave transition + astrolabe resonance
  const themeBtn = document.getElementById('theme-toggle');
  themeBtn?.addEventListener('click', () => {
    const nextTheme = state.theme === 'dark' ? 'light' : 'dark';
    const btnRect = themeBtn.getBoundingClientRect();
    animateThemeTransition(themeBtn, () => {
      state.theme = nextTheme;
      writeStorage(STORAGE_THEME_KEY, state.theme);
      syncThemeAndAssets({ immediate: true });
      patchRouting(false);
      syncUrlState();
      if (btnRect.width > 0) {
        observatory?.pulse(btnRect.left + btnRect.width * 0.5, btnRect.top + btnRect.height * 0.5);
      }
    });
  });

  // Language toggle (cleanly returns from /en/ mirror to root when switching to ZH)
  const setLang = (nextLang) => {
    if (state.lang === nextLang) return;
    state.lang = nextLang;
    writeStorage(STORAGE_LANG_KEY, nextLang);
    if (nextLang === 'zh' && isEnMirrorPath()) {
      const target = new URL('../', window.location.href);
      const nextParams = buildViewUrl().searchParams;
      nextParams.delete('lang');
      const qs = nextParams.toString();
      target.search = qs;
      target.hash = window.location.hash;
      window.location.assign(target.toString());
      return;
    }
    syncUrlState();
    renderAll();
  };
  document.getElementById('lang-zh')?.addEventListener('click', () => setLang('zh'));
  document.getElementById('lang-en')?.addEventListener('click', () => setLang('en'));

  // Mobile nav drawer with focus trap, inert background & auto-close on desktop resize
  const menuBtn = document.getElementById('mobile-menu-btn');
  const drawer = document.getElementById('mobile-drawer');
  const backdrop = document.getElementById('mobile-drawer-backdrop');
  const mainEl = document.querySelector('main');
  const footerEl = document.querySelector('footer');
  const setDrawer = (open, { restoreFocus = false } = {}) => {
    if (!menuBtn || !drawer) return;
    drawer.classList.toggle('is-open', open);
    if (backdrop) backdrop.hidden = !open;
    if (mainEl) {
      mainEl.toggleAttribute('inert', open);
      if (open) mainEl.setAttribute('aria-hidden', 'true');
      else mainEl.removeAttribute('aria-hidden');
    }
    if (footerEl) {
      footerEl.toggleAttribute('inert', open);
      if (open) footerEl.setAttribute('aria-hidden', 'true');
      else footerEl.removeAttribute('aria-hidden');
    }
    menuBtn.setAttribute('aria-expanded', String(open));
    const t = dict().nav;
    menuBtn.setAttribute('aria-label', open ? t.menuClose : t.menuOpen);
    if (open) {
      requestAnimationFrame(() => {
        drawer.querySelector('a')?.focus();
      });
    } else if (restoreFocus) {
      menuBtn.focus();
    }
  };
  menuBtn?.addEventListener('click', () => {
    setDrawer(!drawer?.classList.contains('is-open'));
  });
  backdrop?.addEventListener('click', () => setDrawer(false, { restoreFocus: true }));
  drawer?.querySelectorAll('a').forEach((a) => {
    a.addEventListener('click', () => setDrawer(false));
  });
  const desktopMq = window.matchMedia?.('(min-width: 861px)');
  const onDesktopChange = (e) => {
    if (e.matches && drawer?.classList.contains('is-open')) {
      setDrawer(false);
    }
  };
  if (desktopMq?.addEventListener) desktopMq.addEventListener('change', onDesktopChange);
  else if (desktopMq?.addListener) desktopMq.addListener(onDesktopChange);

  // Console tabs
  const setConsoleTab = (tabName) => {
    state.consoleTab = tabName;
    selectTabGroup('console-tablist', 'console-tab-indicator', 'data-console-tab', tabName, 'panel-');
    syncCooldownTimerState();
    syncUrlState({ push: true });
  };
  document.querySelectorAll('[data-console-tab]').forEach((tab) => {
    tab.addEventListener('click', () => setConsoleTab(tab.getAttribute('data-console-tab')));
  });
  bindKeyboardTabs('console-tablist', (tab) => setConsoleTab(tab.getAttribute('data-console-tab')));

  // Copy current deep-link view URL button
  const copyLinkBtn = document.getElementById('copy-view-link-btn');
  copyLinkBtn?.addEventListener('click', async () => {
    syncUrlState();
    const urlStr = buildViewUrl().toString();
    const ok = await copyText(urlStr);
    const label = copyLinkBtn.querySelector('span');
    const t = dict().console;
    if (ok) {
      emitSparkles(copyLinkBtn, 'ok');
      copyLinkBtn.classList.add('is-copied');
      if (label) label.textContent = t.copiedViewLink;
      announce(t.copiedViewLink);
    } else {
      if (label) label.textContent = t.copyLinkFallback;
      announce(t.copyLinkFallback);
    }
    const prevTimer = copyResetTimers.get(copyLinkBtn);
    if (prevTimer) clearTimeout(prevTimer);
    copyResetTimers.set(copyLinkBtn, setTimeout(() => {
      copyLinkBtn.classList.remove('is-copied');
      if (label) label.textContent = dict().console.copyViewLink;
      copyResetTimers.delete(copyLinkBtn);
    }, ok ? 1800 : 3200));
  });

  // Memory switches
  document.getElementById('toggle-verify')?.addEventListener('change', (e) => {
    state.showVerify = Boolean(e.target.checked);
    patchMemory(false);
  });
  document.getElementById('toggle-delta')?.addEventListener('change', (e) => {
    state.highlightDelta = Boolean(e.target.checked);
    patchMemory(false);
  });

  // Desk filters
  document.querySelectorAll('[data-desk-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.deskFilter = btn.getAttribute('data-desk-filter');
      patchDesk();
    });
  });

  // MRI lenses
  document.querySelectorAll('[data-mri-lens]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.mriLens = btn.getAttribute('data-mri-lens');
      patchMri();
      patchHeroDock();
      syncUrlState();
    });
  });

  // Routing 429 cooldown fallback switch (NO sparkles, pauses when hidden/off-tab, auto-recovers at 0)
  document.getElementById('toggle-outage')?.addEventListener('change', (e) => {
    state.simulateOutage = Boolean(e.target.checked);
    stopCooldownTimer();
    if (state.simulateOutage) {
      state.cooldownSec = COOLDOWN_MAX;
      syncCooldownTimerState();
      announce(dict().console.routing.outageStartedNotice);
    } else {
      state.cooldownSec = 0;
    }
    patchRouting(true);
    patchHeroDock();
  });

  // Pause/resume 429 timer on page visibility changes
  document.addEventListener('visibilitychange', () => {
    syncCooldownTimerState();
  });

  // Capability Atlas filters
  document.querySelectorAll('[data-atlas-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.atlasFilter = btn.getAttribute('data-atlas-filter');
      patchAtlas();
      syncUrlState();
    });
  });

  // Browser Back/Forward synchronization for console & deep-state snapshots
  window.addEventListener('popstate', () => {
    const next = resolveInitialState();
    const langChanged = next.lang !== state.lang;
    state.lang = next.lang;
    state.theme = next.theme;
    state.consoleTab = next.consoleTab;
    state.selectedMemoryId = next.selectedMemoryId;
    state.deskFilter = next.deskFilter;
    state.selectedDeskId = next.selectedDeskId;
    state.mriLens = next.mriLens;
    state.selectedNodeId = next.selectedNodeId;
    state.lifeSceneId = next.lifeSceneId;
    state.studioMode = next.studioMode;
    state.cardView = next.cardView;
    state.memeScenarioId = next.memeScenarioId;
    state.atlasFilter = next.atlasFilter;
    state.installTab = next.installTab;
    state.updateOs = next.updateOs;
    if (next.simulateOutage !== state.simulateOutage) {
      state.simulateOutage = next.simulateOutage;
      stopCooldownTimer();
      state.cooldownSec = state.simulateOutage ? COOLDOWN_MAX : 0;
    }
    if (langChanged) {
      renderAll();
    } else {
      syncThemeAndAssets({ immediate: true });
      patchMemory(false);
      patchDesk();
      patchMri();
      patchRouting(false);
      patchLife(false);
      patchStudio();
      patchHeroDock();
      patchAtlas();
      renderInstall();
      selectTabGroup('console-tablist', 'console-tab-indicator', 'data-console-tab', state.consoleTab, 'panel-');
      selectTabGroup('install-tablist', 'install-tab-indicator', 'data-install-tab', state.installTab, 'ipanel-');
      syncCooldownTimerState();
    }
  });

  // Plugin filters
  document.querySelectorAll('[data-plugin-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.pluginFilter = btn.getAttribute('data-plugin-filter');
      patchPlugins();
    });
  });

  // Install tabs & OS switch
  const setInstallTab = (tabName) => {
    state.installTab = tabName;
    selectTabGroup('install-tablist', 'install-tab-indicator', 'data-install-tab', tabName, 'ipanel-');
    syncUrlState();
  };
  document.querySelectorAll('[data-install-tab]').forEach((tab) => {
    tab.addEventListener('click', () => setInstallTab(tab.getAttribute('data-install-tab')));
  });
  bindKeyboardTabs('install-tablist', (tab) => setInstallTab(tab.getAttribute('data-install-tab')));

  document.querySelectorAll('[data-os]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.updateOs = btn.getAttribute('data-os');
      renderInstall();
      resetAllCopyStates();
      syncUrlState();
    });
  });

  // Copy buttons with optical sparkles on success + manual Ctrl+C fallback on failure
  document.querySelectorAll('[data-copy-target]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const targetId = btn.getAttribute('data-copy-target');
      const codeNode = document.getElementById(targetId);
      if (!codeNode) return;
      const hint = codeNode.closest('.code-block')?.querySelector('.copy-fallback-hint');
      const label = btn.querySelector('span');
      const t = dict().install;
      const ok = await copyText(codeNode.textContent || '');
      if (ok) {
        emitSparkles(btn, 'ok');
        if (hint) {
          hint.hidden = true;
          hint.textContent = '';
        }
        btn.classList.add('is-copied');
        if (label) label.textContent = t.copiedBtn;
        announce(t.copiedBtn);
        const prevTimer = copyResetTimers.get(btn);
        if (prevTimer) clearTimeout(prevTimer);
        copyResetTimers.set(btn, setTimeout(() => {
          btn.classList.remove('is-copied');
          if (label) label.textContent = dict().install.copyBtn;
          copyResetTimers.delete(btn);
        }, 1800));
      } else {
        selectNodeText(codeNode);
        if (hint) {
          hint.hidden = false;
          hint.textContent = t.copyFallback;
        }
        announce(t.copyFallback);
      }
    });
  });

  // Native <dialog> Architecture lightbox with 1x / 1.6x zoom & focus return
  const lightbox = document.getElementById('arch-lightbox');
  const lightboxImg = document.getElementById('arch-lightbox-img');
  const zoomToggleBtn = document.getElementById('arch-lightbox-zoom');
  const closeBtn = document.getElementById('arch-lightbox-close');

  const setLightboxZoom = (zoomed) => {
    if (!lightboxImg || !zoomToggleBtn) return;
    lightboxImg.classList.toggle('is-zoomed', zoomed);
    zoomToggleBtn.setAttribute('aria-pressed', String(zoomed));
    const t = dict().arch;
    zoomToggleBtn.textContent = zoomed ? t.zoomOut : t.zoomIn;
  };
  const isLightboxOpen = () => Boolean(lightbox && (lightbox.open || lightbox.hasAttribute('open')));
  const openLightbox = () => {
    if (!lightbox) return;
    if (lightboxImg) {
      lightboxImg.setAttribute('src', getArchAssetPath());
      lightboxImg.setAttribute('alt', dict().arch.svgAlt);
    }
    state.lastFocusBeforeLightbox = document.activeElement;
    setLightboxZoom(false);
    if (typeof lightbox.showModal === 'function') {
      lightbox.showModal();
    } else {
      lightbox.setAttribute('open', '');
      lightbox.setAttribute('aria-modal', 'true');
    }
    closeBtn?.focus();
  };
  const closeLightbox = () => {
    if (!isLightboxOpen()) return;
    if (typeof lightbox.close === 'function') {
      lightbox.close();
    } else {
      lightbox.removeAttribute('open');
      lightbox.removeAttribute('aria-modal');
      setLightboxZoom(false);
      state.lastFocusBeforeLightbox?.focus?.();
    }
  };

  document.getElementById('arch-zoom-btn')?.addEventListener('click', openLightbox);
  closeBtn?.addEventListener('click', closeLightbox);
  zoomToggleBtn?.addEventListener('click', () => {
    setLightboxZoom(!lightboxImg?.classList.contains('is-zoomed'));
  });
  lightboxImg?.addEventListener('click', () => {
    setLightboxZoom(!lightboxImg.classList.contains('is-zoomed'));
  });
  lightbox?.addEventListener('click', (e) => {
    if (e.target === lightbox) closeLightbox();
  });
  lightbox?.addEventListener('close', () => {
    setLightboxZoom(false);
    state.lastFocusBeforeLightbox?.focus?.();
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (drawer?.classList.contains('is-open')) {
        setDrawer(false, { restoreFocus: true });
        return;
      }
      if (isLightboxOpen() && typeof lightbox.showModal !== 'function') {
        closeLightbox();
        return;
      }
    }
    if (e.key === 'Tab' && drawer?.classList.contains('is-open')) {
      const focusables = [menuBtn, ...Array.from(drawer.querySelectorAll('a, button'))].filter(Boolean);
      if (!focusables.length) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const curIdx = focusables.indexOf(document.activeElement);
      if (curIdx === -1) {
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
      } else if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    }
  });

  // Floating glass pill header morph on scroll
  const header = document.getElementById('site-header');
  const onScroll = () => {
    if (!header) return;
    header.classList.toggle('is-scrolled', window.scrollY > 24);
  };
  window.addEventListener('scroll', onScroll, { passive: true });
  onScroll();

  // Keep sliding tab indicators aligned on resize
  window.addEventListener('resize', () => {
    updateTabIndicator('console-tablist', 'console-tab-indicator');
    updateTabIndicator('install-tablist', 'install-tab-indicator');
    observatory?.resize();
  });

  // Section nav active highlighting (clears when scrolled back to hero)
  const navLinks = Array.from(document.querySelectorAll('.nav-links .nav-link'));
  const clearNavHighlight = () => {
    navLinks.forEach((link) => link.classList.remove('is-active'));
  };
  if ('IntersectionObserver' in window) {
    const sections = ['console', 'atlas', 'architecture', 'compare', 'plugins', 'install']
      .map((id) => document.getElementById(id))
      .filter(Boolean);
    const io = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            const id = entry.target.id;
            navLinks.forEach((link) => {
              link.classList.toggle('is-active', link.getAttribute('href') === `#${id}`);
            });
          }
        }
      },
      { rootMargin: '-30% 0px -55% 0px', threshold: 0 },
    );
    sections.forEach((s) => io.observe(s));
    const heroEl = document.getElementById('hero');
    if (heroEl) {
      const heroIo = new IntersectionObserver(
        (entries) => {
          if (entries[0]?.isIntersecting && window.scrollY < 160) {
            clearNavHighlight();
          }
        },
        { threshold: 0 },
      );
      heroIo.observe(heroEl);
    }
  }
  window.addEventListener('scroll', () => {
    if (window.scrollY < 120) clearNavHighlight();
  }, { passive: true });
}

const observatoryCanvas = document.getElementById('hero-observatory');
if (observatoryCanvas) {
  observatory = mountObservatory(observatoryCanvas, state.theme);
}

initEvents();
renderAll();
initOptics();
hydrateReleaseStatus();
