import { I18N } from './i18n.js';
import {
  initOptics,
  mountObservatory,
  animateThemeTransition,
  animateNumber,
  emitSparkles,
  refreshOptics,
} from './optics.js';

const STORAGE_LANG_KEY = 'astrbot_iris_lang';
const STORAGE_THEME_KEY = 'astrbot_iris_theme';

const state = {
  lang: readStorage(STORAGE_LANG_KEY) === 'en' ? 'en' : 'zh',
  theme: readStorage(STORAGE_THEME_KEY) === 'light' ? 'light' : 'dark',
  consoleTab: 'memory',
  selectedMemoryId: 'mem-1',
  showVerify: true,
  highlightDelta: false,
  deskFilter: 'all',
  openedCapsules: new Set(),
  mriLens: 'resonance',
  selectedNodeId: 'n1',
  simulateOutage: false,
  cooldownSec: 0,
  cooldownTimer: null,
  routeTiers: {
    chat: 'flagship',
    recall: 'balanced',
    diary: 'balanced',
    media: 'local',
  },
  selectedLayerId: 'layer-soul',
  pluginFilter: 'all',
  installTab: 'release',
  updateOs: 'win',
  lastFocusBeforeLightbox: null,
};

let observatory = null;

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

function getByPath(obj, path) {
  return path.split('.').reduce((acc, part) => (acc && part in acc ? acc[part] : undefined), obj);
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

function getArchAssetPath() {
  const langSuffix = state.lang === 'en' ? '-en' : '';
  return `./assets/architecture${langSuffix}-${state.theme}.svg`;
}

function syncThemeAndAssets() {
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

  const langZh = document.getElementById('lang-zh');
  const langEn = document.getElementById('lang-en');
  if (langZh && langEn) {
    langZh.setAttribute('aria-pressed', String(state.lang === 'zh'));
    langEn.setAttribute('aria-pressed', String(state.lang === 'en'));
  }

  const archPath = getArchAssetPath();
  const archImg = document.getElementById('arch-img');
  const archLabel = document.getElementById('arch-asset-label');
  const lightboxImg = document.getElementById('arch-lightbox-img');
  if (archImg) {
    archImg.setAttribute('src', archPath);
    archImg.setAttribute('alt', t.arch.svgAlt);
  }
  if (archLabel) {
    archLabel.textContent = archPath;
  }
  if (lightboxImg) {
    lightboxImg.setAttribute('src', archPath);
    lightboxImg.setAttribute('alt', t.arch.svgAlt);
  }

  if (observatory) {
    observatory.setTheme(state.theme);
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
}

function updateTabIndicator(tablistId, indicatorId) {
  const list = document.getElementById(tablistId);
  const indicator = document.getElementById(indicatorId);
  if (!list || !indicator) return;
  const active = list.querySelector('[role="tab"][aria-selected="true"]');
  if (!active) return;

  const listRect = list.getBoundingClientRect();
  const activeRect = active.getBoundingClientRect();
  const offsetX = activeRect.left - listRect.left + list.scrollLeft - 3;
  indicator.style.width = `${activeRect.width}px`;
  indicator.style.transform = `translateX(${Math.max(0, offsetX)}px)`;
}

/* ---------------- Hero Live Telemetry Dock ---------------- */

function renderHeroDock() {
  const t = dict().hero;
  const grid = document.getElementById('hero-dock-grid');
  if (!grid) return;
  grid.textContent = '';

  for (const item of t.dockItems) {
    const tile = el(
      'button',
      {
        type: 'button',
        className: `dock-tile tone-${item.tone}`,
        'data-specular': '',
        onClick: (e) => {
          emitSparkles(e.currentTarget, item.tone);
          state.consoleTab = item.tab;
          selectTabGroup('console-tablist', 'console-tab-indicator', 'data-console-tab', item.tab, 'panel-');
          document.getElementById('console')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
        },
      },
      [
        el('div', { className: 'dock-tile-top' }, [
          el('span', { className: 'dock-tile-title', textContent: item.label }),
          el('span', { className: `tone-pill ${item.tone} tabular mono`, textContent: item.metric }),
        ]),
        el('div', { className: 'dock-tile-foot' }, [
          el('span', { className: 'dock-tile-sub', textContent: item.sub }),
          el('span', { className: 'dock-tile-arrow', 'aria-hidden': 'true', textContent: '↗' }),
        ]),
        el('span', { className: 'dock-tile-bar', 'aria-hidden': 'true' }),
      ],
    );
    grid.appendChild(tile);
  }
}

/* ---------------- Console: Memory Trace ---------------- */

function renderMemory(shouldAnimateMetrics = false) {
  const t = dict().console.memory;
  const list = document.getElementById('memory-list');
  const inspector = document.getElementById('memory-inspector');
  if (!list || !inspector) return;

  list.textContent = '';
  for (const item of t.items) {
    const isSelected = item.id === state.selectedMemoryId;
    const deltaTone = item.delta === 'updated' ? 'gold' : item.delta === 'compressed' ? 'cyan' : 'ok';
    const cls = ['memory-item'];
    if (isSelected) cls.push('is-selected');
    if (state.highlightDelta) cls.push('is-delta-highlight');

    const card = el(
      'button',
      {
        type: 'button',
        className: cls.join(' '),
        'data-delta': item.delta,
        'data-specular': '',
        'aria-pressed': String(isSelected),
        onClick: () => {
          state.selectedMemoryId = item.id;
          renderMemory(true);
          refreshOptics();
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
  }

  const active = t.items.find((x) => x.id === state.selectedMemoryId) || t.items[0];
  const confEl = document.getElementById('mem-metric-confidence');
  const redEl = document.getElementById('mem-metric-reduction');
  const offEl = document.getElementById('mem-metric-verified');

  if (shouldAnimateMetrics) {
    if (confEl) animateNumber(confEl, active.confidenceScore);
    if (redEl) animateNumber(redEl, active.reduction);
    if (offEl) animateNumber(offEl, active.offsets);
  } else {
    if (confEl) confEl.textContent = active.confidenceScore;
    if (redEl) redEl.textContent = active.reduction;
    if (offEl) offEl.textContent = active.offsets;
  }

  inspector.textContent = '';
  inspector.appendChild(el('h4', { className: 'inspector-title', textContent: t.inspectorTitle }));

  if (state.showVerify && Array.isArray(t.chainSteps)) {
    const chainNodes = [];
    t.chainSteps.forEach((step, idx) => {
      if (idx > 0) {
        chainNodes.push(el('span', { className: 'chain-arrow', 'aria-hidden': 'true', textContent: '→' }));
      }
      chainNodes.push(el('span', { className: `chain-step is-step-${idx + 1}`, textContent: step }));
    });
    inspector.appendChild(
      el('div', { className: 'provenance-chain', 'aria-label': t.inspectorTitle }, chainNodes),
    );
  }

  const dl = el('dl', { className: 'inspector-kv' }, [
    el('div', {}, [
      el('dt', { textContent: t.authorityLabel }),
      el('dd', { textContent: `${active.confidence} · ${active.deltaText}` }),
    ]),
    el('div', {}, [
      el('dt', { textContent: t.sourceLabel }),
      el('dd', { className: 'mono', textContent: active.source }),
    ]),
    el('div', {}, [
      el('dt', { textContent: t.moduleLabel }),
      el('dd', { className: 'mono', textContent: active.module }),
    ]),
    el('div', {}, [
      el('dt', { textContent: t.snapshotLabel }),
      el('dd', { textContent: active.snapshot }),
    ]),
  ]);

  if (state.showVerify) {
    dl.appendChild(
      el('div', {}, [
        el('dt', { textContent: t.quoteLabel }),
        el('dd', { className: 'quote-box', textContent: active.quote }),
      ]),
    );
  }

  inspector.appendChild(dl);
}

/* ---------------- Console: Shared Desk ---------------- */

function renderDesk() {
  const t = dict().console.desk;
  const grid = document.getElementById('desk-grid');
  if (!grid) return;

  document.querySelectorAll('[data-desk-filter]').forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.getAttribute('data-desk-filter') === state.deskFilter));
  });

  grid.textContent = '';
  const visible = t.items.filter((item) => state.deskFilter === 'all' || item.type === state.deskFilter);

  for (const item of visible) {
    if (item.type === 'capsule') {
      const opened = state.openedCapsules.has(item.id);
      const card = el(
        'button',
        {
          type: 'button',
          className: `desk-card is-capsule${opened ? ' is-opened' : ''}`,
          'data-specular': '',
          'aria-expanded': String(opened),
          onClick: (e) => {
            const wasOpened = state.openedCapsules.has(item.id);
            if (wasOpened) {
              state.openedCapsules.delete(item.id);
            } else {
              state.openedCapsules.add(item.id);
              emitSparkles(e.currentTarget, 'gold');
            }
            renderDesk();
            refreshOptics();
          },
        },
        [
          el('div', { className: 'desk-card-head' }, [
            el('span', { className: `tone-pill ${opened ? 'ok' : item.accent}`, textContent: opened ? t.opened : item.tag }),
            el('span', { className: 'mono', style: 'font-size:0.78rem;color:var(--text-muted);', textContent: opened ? 'OPEN' : 'SEALED' }),
          ]),
          el('h4', { className: 'desk-card-title', textContent: item.title }),
          opened
            ? el('p', { className: 'desk-card-body', textContent: item.body })
            : el('div', { className: 'desk-card-body is-sealed' }, [
                el('span', { className: 'wax-seal', 'aria-hidden': 'true' }, [
                  el('span', { className: 'wax-seal-core' }),
                ]),
                el('span', { className: 'sealed-text', textContent: t.sealed }),
              ]),
          el('div', { className: 'desk-card-meta', textContent: opened ? t.openHint : item.meta }),
        ],
      );
      grid.appendChild(card);
    } else {
      const card = el('article', { className: 'desk-card', 'data-specular': '' }, [
        el('div', { className: 'desk-card-head' }, [
          el('span', { className: `tone-pill ${item.accent}`, textContent: item.tag }),
        ]),
        el('h4', { className: 'desk-card-title', textContent: item.title }),
        el('p', { className: 'desk-card-body', textContent: item.body }),
        el('div', { className: 'desk-card-meta', textContent: item.meta }),
      ]);
      grid.appendChild(card);
    }
  }
}

/* ---------------- Console: Subconscious MRI ---------------- */

const MRI_TONE_HEX = {
  indigo: '#8B96FF',
  gold: '#F0BD6E',
  cyan: '#63E6F0',
  emerald: '#3DD68C',
  violet: '#B392FF',
  rose: '#F472B6',
};

function renderMri() {
  const t = dict().console.mri;
  const svg = document.getElementById('mri-svg');
  const noteBar = document.getElementById('mri-lens-note');
  const inspector = document.getElementById('mri-inspector');
  if (!svg || !noteBar || !inspector) return;

  document.querySelectorAll('[data-mri-lens]').forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.getAttribute('data-mri-lens') === state.mriLens));
  });

  noteBar.textContent = t.lensNote[state.mriLens] || t.lensNote.resonance;
  svg.textContent = '';

  // Optical darkroom defs & subtle radial reticle background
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
  bayTag.textContent = 'MRI BAY · 0B0E17';
  bgGroup.appendChild(bayTag);
  svg.appendChild(bgGroup);

  const nodeMap = new Map(t.nodes.map((n) => [n.id, n]));
  const selected = nodeMap.get(state.selectedNodeId) || t.nodes[0];
  const coords = (node) => ({ cx: (node.x / 100) * 600, cy: (node.y / 100) * 280 });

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
      const isActive =
        node.id === selected.id ||
        target.id === selected.id ||
        (state.mriLens === 'sleep' && (node.id === 'n3' || target.id === 'n3'));

      svg.appendChild(
        svgEl('line', {
          x1: a.cx,
          y1: a.cy,
          x2: b.cx,
          y2: b.cy,
          class: `mri-edge${isActive ? ' is-active' : ''}`,
        }),
      );
    }
  }

  for (const node of t.nodes) {
    const { cx, cy } = coords(node);
    const isSelected = node.id === selected.id;
    const isLinked = selected.links.includes(node.id);
    const color = MRI_TONE_HEX[node.tone] || '#8B96FF';
    const radius = state.mriLens === 'resonance' ? 8 + node.weight * 8 : 11;

    const g = svgEl('g', {
      class: 'mri-node-btn',
      role: 'button',
      tabindex: '0',
      'aria-label': node.label,
      'aria-pressed': String(isSelected),
    });

    const selectNode = () => {
      state.selectedNodeId = node.id;
      renderMri();
    };
    g.addEventListener('click', selectNode);
    g.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        selectNode();
      }
    });

    if (isSelected || isLinked) {
      if (isSelected) {
        g.appendChild(
          svgEl('circle', {
            cx,
            cy,
            r: radius + 12,
            fill: color,
            'fill-opacity': '0.32',
            filter: 'url(#mri-soft-glow)',
          }),
        );
      }
      g.appendChild(
        svgEl('circle', {
          cx,
          cy,
          r: radius + 9,
          fill: color,
          'fill-opacity': isSelected ? '0.2' : '0.09',
          stroke: color,
          'stroke-opacity': isSelected ? '0.95' : '0.35',
          'stroke-width': isSelected ? '1.8' : '1',
          class: `mri-ring${isSelected ? ' is-selected-ring' : ''}`,
        }),
      );
    }

    g.appendChild(
      svgEl('circle', {
        cx,
        cy,
        r: radius,
        fill: color,
        'fill-opacity': isSelected ? '1' : isLinked ? '0.88' : '0.64',
        stroke: '#0B0E17',
        'stroke-width': '2',
      }),
    );

    const ringOffset = isSelected || isLinked ? 9 : 0;
    const text = svgEl('text', {
      x: cx,
      y: cy + radius + ringOffset + 19,
      'text-anchor': 'middle',
      fill: isSelected ? '#FFFFFF' : '#CBD2E6',
      'font-size': '12',
      'font-weight': isSelected ? '650' : '500',
      stroke: '#0B0E17',
      'stroke-width': '4',
      'stroke-linejoin': 'round',
      'paint-order': 'stroke',
    });
    text.textContent = node.label;
    g.appendChild(text);

    svg.appendChild(g);
  }

  inspector.textContent = '';
  inspector.appendChild(el('h4', { className: 'inspector-title', textContent: `${t.inspectorTitle}: ${selected.label}` }));
  inspector.appendChild(
    el('dl', { className: 'inspector-kv' }, [
      el('div', {}, [
        el('dt', { textContent: t.nodeWeight }),
        el('dd', {}, [
          el('span', { className: 'tabular mono', textContent: `${Math.round(selected.weight * 100)}%` }),
          el('div', { className: 'weight-bar' }, [
            el('div', { className: 'weight-bar-fill', style: `width:${Math.round(selected.weight * 100)}%` }),
          ]),
        ]),
      ]),
      el('div', {}, [
        el('dt', { textContent: t.nodeLayer }),
        el('dd', { className: 'mono', textContent: `astrbot/core/companion/${selected.layer}` }),
      ]),
      el('div', {}, [
        el('dt', { textContent: t.nodeLinks }),
        el('dd', { className: 'tabular', textContent: String(selected.links.length) }),
      ]),
      el('div', {}, [
        el('dd', { style: 'color:var(--text-secondary);', textContent: selected.desc }),
      ]),
    ]),
  );
}

/* ---------------- Console: Model Routing & Live Signal Pipeline ---------------- */

const COOLDOWN_MAX = 18;
const RING_CIRCUMFERENCE = 56.55;

function stopCooldownTimer() {
  if (state.cooldownTimer !== null) {
    clearInterval(state.cooldownTimer);
    state.cooldownTimer = null;
  }
}

function updateCooldownVisual() {
  const t = dict().console.routing;
  const badge = document.getElementById('pipeline-cooldown-badge');
  const textEl = document.getElementById('cooldown-text');
  const arc = document.getElementById('cooldown-arc');
  if (!badge || !textEl || !arc) return;

  if (state.simulateOutage) {
    badge.classList.add('is-cooling');
    textEl.textContent = `${t.pipelineCooldownLabel} ${state.cooldownSec}s`;
    const ratio = Math.max(0, Math.min(1, state.cooldownSec / COOLDOWN_MAX));
    arc.setAttribute('stroke-dashoffset', String((1 - ratio) * RING_CIRCUMFERENCE));
  } else {
    badge.classList.remove('is-cooling');
    textEl.textContent = t.pipelineReadyLabel;
    arc.setAttribute('stroke-dashoffset', '0');
  }
}

function renderPipelineSvg() {
  const t = dict().console.routing;
  const svg = document.getElementById('pipeline-svg');
  if (!svg) return;
  svg.textContent = '';

  const isDown = state.simulateOutage;
  const isLight = state.theme === 'light';
  const nodeFill = isLight ? '#FFFFFF' : '#151826';
  const textMain = isLight ? '#15171C' : '#E8EBF4';
  const textSub = isLight ? '#555B68' : '#8D94A8';
  const strokeSoft = isLight ? 'rgba(20,22,28,0.14)' : 'rgba(200,210,255,0.20)';
  const primaryColor = isLight ? '#0F8241' : '#3DD68C';
  const warnColor = isLight ? '#9A5B14' : '#F5A524';
  const errColor = isLight ? '#C03A20' : '#FF7A59';
  const indigoColor = isLight ? '#3F4BD8' : '#8B96FF';
  const cyanColor = isLight ? '#0A8AA3' : '#63E6F0';

  const defs = svgEl('defs');
  const cardShadow = svgEl('filter', { id: 'pipe-card-shadow', x: '-12%', y: '-20%', width: '124%', height: '150%' });
  cardShadow.appendChild(
    svgEl('feDropShadow', {
      dx: '0',
      dy: isLight ? '3' : '4',
      stdDeviation: isLight ? '3.5' : '5',
      'flood-color': isLight ? 'rgba(20,22,28,0.09)' : 'rgba(0,0,0,0.45)',
    }),
  );
  defs.appendChild(cardShadow);
  svg.appendChild(defs);

  const lanes = [
    { label: t.pipelineLanes[0], y: 34, color: indigoColor },
    { label: t.pipelineLanes[1], y: 85, color: cyanColor },
    { label: t.pipelineLanes[2], y: 136, color: warnColor },
  ];

  const drawPin = (cx, cy, color, active = true) => {
    svg.appendChild(
      svgEl('circle', {
        cx,
        cy,
        r: active ? '3.2' : '2.4',
        fill: active ? color : strokeSoft,
        stroke: nodeFill,
        'stroke-width': '1.4',
      }),
    );
  };

  // Input lane dual-layer optical traces into central Route Core
  for (const lane of lanes) {
    const d = `M 164 ${lane.y} C 232 ${lane.y}, 244 85, 314 85`;
    svg.appendChild(
      svgEl('path', {
        d,
        fill: 'none',
        stroke: lane.color,
        'stroke-width': '3.5',
        'stroke-opacity': isLight ? '0.12' : '0.16',
      }),
    );
    svg.appendChild(
      svgEl('path', {
        d,
        fill: 'none',
        stroke: lane.color,
        'stroke-width': '1.9',
        'stroke-opacity': '0.88',
        class: 'pipe-flow',
      }),
    );

    svg.appendChild(
      svgEl('rect', {
        x: 16,
        y: lane.y - 16,
        width: 148,
        height: 32,
        rx: 8,
        fill: nodeFill,
        stroke: strokeSoft,
        'stroke-width': '1',
        filter: 'url(#pipe-card-shadow)',
      }),
    );
    const lbl = svgEl('text', {
      x: 90,
      y: lane.y + 4.5,
      'text-anchor': 'middle',
      fill: textMain,
      'font-size': '12',
      'font-weight': '600',
    });
    lbl.textContent = lane.label;
    svg.appendChild(lbl);
    drawPin(164, lane.y, lane.color, true);
  }

  // Output path to Primary node (base rail + animated stream)
  const dPrimary = 'M 456 85 C 504 85, 514 48, 562 48';
  svg.appendChild(
    svgEl('path', {
      d: dPrimary,
      fill: 'none',
      stroke: isDown ? errColor : primaryColor,
      'stroke-width': isDown ? '1.5' : '4.5',
      'stroke-opacity': isDown ? '0.16' : isLight ? '0.16' : '0.2',
    }),
  );
  svg.appendChild(
    svgEl('path', {
      d: dPrimary,
      fill: 'none',
      stroke: isDown ? errColor : primaryColor,
      'stroke-width': isDown ? '1.5' : '2.2',
      class: `pipe-flow${isDown ? ' is-idle' : ''}`,
    }),
  );

  // Output path to Fallback node (base rail + animated stream)
  const dFallback = 'M 456 85 C 504 85, 514 122, 562 122';
  svg.appendChild(
    svgEl('path', {
      d: dFallback,
      fill: 'none',
      stroke: isDown ? warnColor : strokeSoft,
      'stroke-width': isDown ? '5' : '1.4',
      'stroke-opacity': isDown ? (isLight ? '0.18' : '0.24') : '0.35',
    }),
  );
  svg.appendChild(
    svgEl('path', {
      d: dFallback,
      fill: 'none',
      stroke: isDown ? warnColor : strokeSoft,
      'stroke-width': isDown ? '2.4' : '1.3',
      class: `pipe-flow${isDown ? '' : ' is-idle'}`,
    }),
  );

  // Central Route Core (+ subtle warm pulse aura during 429 cooldown)
  if (isDown) {
    svg.appendChild(
      svgEl('rect', {
        x: 309,
        y: 52,
        width: 152,
        height: 66,
        rx: 15,
        fill: 'none',
        stroke: warnColor,
        'stroke-opacity': isLight ? '0.26' : '0.35',
        'stroke-width': '2',
        class: 'pipe-core-pulse',
      }),
    );
  }
  svg.appendChild(
    svgEl('rect', {
      x: 314,
      y: 57,
      width: 142,
      height: 56,
      rx: 12,
      fill: nodeFill,
      stroke: isDown ? warnColor : indigoColor,
      'stroke-width': '1.8',
      filter: 'url(#pipe-card-shadow)',
    }),
  );
  drawPin(314, 85, isDown ? warnColor : indigoColor, true);
  drawPin(456, 85, isDown ? warnColor : primaryColor, true);
  const coreText = svgEl('text', {
    x: 385,
    y: 82,
    'text-anchor': 'middle',
    fill: textMain,
    'font-size': '13',
    'font-weight': '700',
  });
  coreText.textContent = t.pipelineCore;
  svg.appendChild(coreText);
  const coreSub = svgEl('text', {
    x: 385,
    y: 99,
    'text-anchor': 'middle',
    fill: isDown ? warnColor : primaryColor,
    'font-size': '10.5',
    'font-weight': '600',
  });
  coreSub.textContent = isDown ? `${t.pipelineCooldownLabel} (${state.cooldownSec}s)` : t.statusActive;
  svg.appendChild(coreSub);

  // Primary Node box
  svg.appendChild(
    svgEl('rect', {
      x: 562,
      y: 24,
      width: 182,
      height: 48,
      rx: 10,
      fill: nodeFill,
      stroke: isDown ? errColor : primaryColor,
      'stroke-width': isDown ? '1.3' : '1.8',
      'fill-opacity': isDown ? '0.68' : '1',
      filter: 'url(#pipe-card-shadow)',
    }),
  );
  drawPin(562, 48, isDown ? errColor : primaryColor, !isDown);
  const pTxt = svgEl('text', {
    x: 653,
    y: 45,
    'text-anchor': 'middle',
    fill: isDown ? textSub : textMain,
    'font-size': '12.5',
    'font-weight': '650',
  });
  pTxt.textContent = t.pipelinePrimaryNode;
  svg.appendChild(pTxt);
  const pSub = svgEl('text', {
    x: 653,
    y: 61,
    'text-anchor': 'middle',
    fill: isDown ? errColor : primaryColor,
    'font-size': '10.5',
    'font-weight': '600',
  });
  pSub.textContent = isDown ? 'HTTP 429' : 'OK · 200';
  svg.appendChild(pSub);

  // Fallback Node box
  svg.appendChild(
    svgEl('rect', {
      x: 562,
      y: 98,
      width: 182,
      height: 48,
      rx: 10,
      fill: nodeFill,
      stroke: isDown ? warnColor : strokeSoft,
      'stroke-width': isDown ? '2' : '1.2',
      filter: 'url(#pipe-card-shadow)',
    }),
  );
  drawPin(562, 122, warnColor, isDown);
  const fTxt = svgEl('text', {
    x: 653,
    y: 119,
    'text-anchor': 'middle',
    fill: isDown ? textMain : textSub,
    'font-size': '12.5',
    'font-weight': '650',
  });
  fTxt.textContent = t.pipelineFallbackNode;
  svg.appendChild(fTxt);
  const fSub = svgEl('text', {
    x: 653,
    y: 135,
    'text-anchor': 'middle',
    fill: isDown ? warnColor : textSub,
    'font-size': '10.5',
    'font-weight': '600',
  });
  fSub.textContent = isDown ? 'ACTIVE · TAKEOVER' : 'STANDBY';
  svg.appendChild(fSub);
}

function renderRouting(animateLatency = false) {
  const t = dict().console.routing;
  const list = document.getElementById('routing-list');
  const latencyEl = document.getElementById('pipeline-latency');
  if (!list) return;

  const nextLatency = state.simulateOutage ? t.latencyFallback : t.latencyPrimary;
  if (latencyEl) {
    if (animateLatency) animateNumber(latencyEl, nextLatency);
    else latencyEl.textContent = nextLatency;
  }

  updateCooldownVisual();
  renderPipelineSvg();

  list.textContent = '';
  for (const ch of t.channels) {
    const activeTier = state.routeTiers[ch.id] || ch.tier;
    const isDown = state.simulateOutage;
    const tierSuffix = activeTier === 'flagship' ? 'Pro' : activeTier === 'balanced' ? 'Std' : 'Lite';
    const primaryName = `${ch.primary} (${tierSuffix})`;

    const card = el('div', { className: `route-card${isDown ? ' is-fallback' : ''}`, 'data-specular': '' }, [
      el('div', { className: 'route-top' }, [
        el('div', {}, [
          el('h4', { className: 'route-name', textContent: ch.name }),
          el('span', { className: 'route-file mono', textContent: ch.file }),
        ]),
        el('span', {
          className: `tone-pill ${isDown ? 'warn' : 'ok'}`,
          textContent: isDown ? t.statusFallback : t.statusActive,
        }),
      ]),
      el('p', { className: 'route-note', textContent: ch.note }),
      el('div', { className: 'route-chain' }, [
        el('div', { className: `route-node${isDown ? ' is-down' : ' is-live'}` }, [
          el('span', { className: 'route-node-label', textContent: t.primaryLabel }),
          el('span', { className: 'route-node-model mono', textContent: primaryName }),
        ]),
        el('span', { className: 'route-arrow', 'aria-hidden': 'true', textContent: '->' }),
        el('div', { className: `route-node${isDown ? ' is-takeover' : ''}` }, [
          el('span', { className: 'route-node-label', textContent: t.fallbackLabel }),
          el('span', { className: 'route-node-model mono', textContent: ch.fallback }),
        ]),
      ]),
      el(
        'div',
        { className: 'tier-select', role: 'group', 'aria-label': ch.name },
        Object.entries(t.tierLabels).map(([tierKey, label]) =>
          el('button', {
            type: 'button',
            className: 'tier-btn',
            'aria-pressed': String(activeTier === tierKey),
            textContent: label,
            onClick: () => {
              state.routeTiers[ch.id] = tierKey;
              renderRouting(false);
              refreshOptics();
            },
          }),
        ),
      ),
    ]);
    list.appendChild(card);
  }
}

/* ---------------- Architecture Probes ---------------- */

function renderArchitecture() {
  const t = dict().arch;
  const probes = document.getElementById('layer-probes');
  const detail = document.getElementById('probe-detail');
  if (!probes || !detail) return;

  probes.textContent = '';
  for (const layer of t.layers) {
    const isSelected = layer.id === state.selectedLayerId;
    probes.appendChild(
      el(
        'button',
        {
          type: 'button',
          className: 'probe-card',
          'data-specular': '',
          'aria-pressed': String(isSelected),
          onClick: () => {
            state.selectedLayerId = layer.id;
            renderArchitecture();
            refreshOptics();
          },
        },
        [
          el('span', { className: `tone-pill ${layer.tone}`, style: 'align-self:flex-start;', textContent: layer.short }),
          el('span', { className: 'probe-title', textContent: layer.name }),
        ],
      ),
    );
  }

  const active = t.layers.find((l) => l.id === state.selectedLayerId) || t.layers[0];
  detail.textContent = '';
  detail.appendChild(
    el('div', {}, [
      el('h3', { textContent: active.name }),
      el('p', { textContent: active.summary }),
    ]),
  );
  detail.appendChild(
    el('div', {}, [
      el('span', { className: 'probe-sub', style: 'font-weight:600;', textContent: t.pathLabel }),
      el(
        'div',
        { className: 'path-list' },
        active.paths.map((p) => el('code', { className: 'path-chip mono', textContent: p })),
      ),
    ]),
  );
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

/* ---------------- Plugins Matrix ---------------- */

function renderPlugins() {
  const t = dict().plugins;
  const grid = document.getElementById('plugins-grid');
  if (!grid) return;

  document.querySelectorAll('[data-plugin-filter]').forEach((btn) => {
    btn.setAttribute('aria-pressed', String(btn.getAttribute('data-plugin-filter') === state.pluginFilter));
  });

  grid.textContent = '';
  const items = t.items.filter((item) => state.pluginFilter === 'all' || item.group === state.pluginFilter);

  for (const item of items) {
    const isBuiltin = item.group === 'builtin';
    grid.appendChild(
      el('article', { className: 'plugin-card', 'data-specular': '' }, [
        el('div', { className: 'plugin-top' }, [
          el('span', { className: `tone-pill ${isBuiltin ? 'ok' : 'gold'}`, textContent: isBuiltin ? t.builtinBadge : t.optionalBadge }),
          el('span', { className: 'mono tabular', style: 'font-size:0.8rem;color:var(--text-muted);', textContent: item.version }),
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
      ]),
    );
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

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback.
    }
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.style.position = 'fixed';
  area.style.left = '-9999px';
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand('copy');
  } catch {
    ok = false;
  }
  document.body.removeChild(area);
  return ok;
}

function renderAll() {
  applyStaticI18n();
  syncThemeAndAssets();
  renderHeroDock();
  renderMemory(false);
  renderDesk();
  renderMri();
  renderRouting(false);
  renderArchitecture();
  renderComparison();
  renderPlugins();
  renderInstall();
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

  // Theme toggle with optical circular wave transition
  const themeBtn = document.getElementById('theme-toggle');
  themeBtn?.addEventListener('click', () => {
    animateThemeTransition(themeBtn, () => {
      state.theme = state.theme === 'dark' ? 'light' : 'dark';
      writeStorage(STORAGE_THEME_KEY, state.theme);
      syncThemeAndAssets();
      renderPipelineSvg();
    });
  });

  // Language toggle
  document.getElementById('lang-zh')?.addEventListener('click', () => {
    if (state.lang === 'zh') return;
    state.lang = 'zh';
    writeStorage(STORAGE_LANG_KEY, 'zh');
    renderAll();
  });
  document.getElementById('lang-en')?.addEventListener('click', () => {
    if (state.lang === 'en') return;
    state.lang = 'en';
    writeStorage(STORAGE_LANG_KEY, 'en');
    renderAll();
  });

  // Mobile nav drawer
  const menuBtn = document.getElementById('mobile-menu-btn');
  const drawer = document.getElementById('mobile-drawer');
  const setDrawer = (open) => {
    if (!menuBtn || !drawer) return;
    drawer.classList.toggle('is-open', open);
    menuBtn.setAttribute('aria-expanded', String(open));
    const t = dict().nav;
    menuBtn.setAttribute('aria-label', open ? t.menuClose : t.menuOpen);
  };
  menuBtn?.addEventListener('click', () => {
    setDrawer(!drawer?.classList.contains('is-open'));
  });
  drawer?.querySelectorAll('a').forEach((a) => {
    a.addEventListener('click', () => setDrawer(false));
  });

  // Console tabs
  const setConsoleTab = (tabName) => {
    state.consoleTab = tabName;
    selectTabGroup('console-tablist', 'console-tab-indicator', 'data-console-tab', tabName, 'panel-');
  };
  document.querySelectorAll('[data-console-tab]').forEach((tab) => {
    tab.addEventListener('click', () => setConsoleTab(tab.getAttribute('data-console-tab')));
  });
  bindKeyboardTabs('console-tablist', (tab) => setConsoleTab(tab.getAttribute('data-console-tab')));

  // Memory switches
  document.getElementById('toggle-verify')?.addEventListener('change', (e) => {
    state.showVerify = Boolean(e.target.checked);
    renderMemory(false);
    refreshOptics();
  });
  document.getElementById('toggle-delta')?.addEventListener('change', (e) => {
    state.highlightDelta = Boolean(e.target.checked);
    renderMemory(false);
    refreshOptics();
  });

  // Desk filters
  document.querySelectorAll('[data-desk-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.deskFilter = btn.getAttribute('data-desk-filter');
      renderDesk();
      refreshOptics();
    });
  });

  // MRI lenses
  document.querySelectorAll('[data-mri-lens]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.mriLens = btn.getAttribute('data-mri-lens');
      renderMri();
    });
  });

  // Routing 429 cooldown fallback switch
  const outageWrap = document.getElementById('outage-switch-wrap');
  document.getElementById('toggle-outage')?.addEventListener('change', (e) => {
    state.simulateOutage = Boolean(e.target.checked);
    stopCooldownTimer();

    if (state.simulateOutage) {
      state.cooldownSec = COOLDOWN_MAX;
      if (outageWrap) emitSparkles(outageWrap, 'gold');
      state.cooldownTimer = setInterval(() => {
        if (!state.simulateOutage) {
          stopCooldownTimer();
          return;
        }
        state.cooldownSec = state.cooldownSec > 1 ? state.cooldownSec - 1 : COOLDOWN_MAX;
        updateCooldownVisual();
        renderPipelineSvg();
      }, 1000);
    } else {
      state.cooldownSec = 0;
    }

    renderRouting(true);
    refreshOptics();
  });

  // Plugin filters
  document.querySelectorAll('[data-plugin-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.pluginFilter = btn.getAttribute('data-plugin-filter');
      renderPlugins();
      refreshOptics();
    });
  });

  // Install tabs & OS switch
  const setInstallTab = (tabName) => {
    state.installTab = tabName;
    selectTabGroup('install-tablist', 'install-tab-indicator', 'data-install-tab', tabName, 'ipanel-');
  };
  document.querySelectorAll('[data-install-tab]').forEach((tab) => {
    tab.addEventListener('click', () => setInstallTab(tab.getAttribute('data-install-tab')));
  });
  bindKeyboardTabs('install-tablist', (tab) => setInstallTab(tab.getAttribute('data-install-tab')));

  document.querySelectorAll('[data-os]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.updateOs = btn.getAttribute('data-os');
      renderInstall();
    });
  });

  // Copy buttons with optical sparkles
  document.querySelectorAll('[data-copy-target]').forEach((btn) => {
    let resetTimer = null;
    btn.addEventListener('click', async () => {
      const targetId = btn.getAttribute('data-copy-target');
      const codeNode = document.getElementById(targetId);
      if (!codeNode) return;
      const ok = await copyText(codeNode.textContent || '');
      if (!ok) return;
      emitSparkles(btn, 'ok');
      const label = btn.querySelector('span');
      const t = dict().install;
      btn.classList.add('is-copied');
      if (label) label.textContent = t.copiedBtn;
      if (resetTimer) clearTimeout(resetTimer);
      resetTimer = setTimeout(() => {
        btn.classList.remove('is-copied');
        if (label) label.textContent = dict().install.copyBtn;
      }, 1800);
    });
  });

  // Architecture lightbox
  const lightbox = document.getElementById('arch-lightbox');
  const closeBtn = document.getElementById('arch-lightbox-close');
  const openLightbox = () => {
    if (!lightbox) return;
    state.lastFocusBeforeLightbox = document.activeElement;
    lightbox.hidden = false;
    closeBtn?.focus();
  };
  const closeLightbox = () => {
    if (!lightbox || lightbox.hidden) return;
    lightbox.hidden = true;
    state.lastFocusBeforeLightbox?.focus?.();
  };
  document.getElementById('arch-zoom-btn')?.addEventListener('click', openLightbox);
  closeBtn?.addEventListener('click', closeLightbox);
  lightbox?.addEventListener('click', (e) => {
    if (e.target === lightbox) closeLightbox();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      closeLightbox();
      setDrawer(false);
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

  // Section nav active highlighting
  if ('IntersectionObserver' in window) {
    const sections = ['console', 'architecture', 'compare', 'plugins', 'install']
      .map((id) => document.getElementById(id))
      .filter(Boolean);
    const navLinks = Array.from(document.querySelectorAll('.nav-links .nav-link'));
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
  }
}

const observatoryCanvas = document.getElementById('hero-observatory');
if (observatoryCanvas) {
  observatory = mountObservatory(observatoryCanvas, state.theme);
}

initEvents();
renderAll();
initOptics();
