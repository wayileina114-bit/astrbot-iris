// AstrBot-Iris Optical Material & Physics Motion Engine
// Zero dependencies, zero external URLs, strict GPU & reduced-motion discipline.
// Refactor: compositor-only reveals, no 3D tilt, delegated read-before-write pointer
// tracking, dt-independent exponential springs, token-guarded theme wave transition,
// anchored slot number roll (no fixed ghosts, no blur), sprite-reused adaptive Observatory.

const VOID_TAGS = new Set([
  'AREA', 'BASE', 'BR', 'COL', 'EMBED', 'HR', 'IMG',
  'INPUT', 'LINK', 'META', 'PARAM', 'SOURCE', 'TRACK', 'WBR',
]);

const PALETTES = {
  dark: {
    indigo: [139, 150, 255],
    gold: [240, 189, 110],
    cyan: [99, 230, 240],
    ok: [61, 214, 140],
    warn: [245, 165, 36],
    err: [255, 122, 89],
    violet: [179, 146, 255],
    rose: [244, 114, 182],
    star: [232, 235, 244],
    ring: [200, 210, 255],
    groundTop: [8, 9, 13],
    groundBottom: [13, 15, 22],
  },
  light: {
    indigo: [63, 75, 216],
    gold: [138, 79, 16],
    cyan: [7, 110, 132],
    ok: [12, 110, 54],
    warn: [138, 79, 16],
    err: [176, 50, 25],
    violet: [109, 40, 217],
    rose: [190, 24, 93],
    star: [58, 66, 88],
    ring: [46, 54, 78],
    groundTop: [243, 241, 236],
    groundBottom: [236, 234, 230],
  },
};

function clamp(v, min, max) {
  return v < min ? min : v > max ? max : v;
}

function lerp(a, b, t) {
  return a + (b - a) * t;
}

function damp(current, target, k, dt) {
  return lerp(current, target, 1 - Math.exp(-dt * k));
}

function lerpRgb(c1, c2, t) {
  return [
    Math.round(lerp(c1[0], c2[0], t)),
    Math.round(lerp(c1[1], c2[1], t)),
    Math.round(lerp(c1[2], c2[2], t)),
  ];
}

function rgba(rgb, alpha) {
  return `rgba(${rgb[0]}, ${rgb[1]}, ${rgb[2]}, ${alpha})`;
}

function getThemeName() {
  return document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
}

function createMediaWatcher() {
  const reducedMq = window.matchMedia?.('(prefers-reduced-motion: reduce)');
  const fineMq = window.matchMedia?.('(pointer: fine)');
  return {
    reduced: () => Boolean(reducedMq?.matches),
    fine: () => Boolean(fineMq ? fineMq.matches : true),
    onReducedChange(fn) {
      if (!reducedMq) return () => {};
      if (reducedMq.addEventListener) {
        reducedMq.addEventListener('change', fn);
        return () => reducedMq.removeEventListener('change', fn);
      }
      if (reducedMq.addListener) {
        reducedMq.addListener(fn);
        return () => reducedMq.removeListener(fn);
      }
      return () => {};
    },
  };
}

const media = createMediaWatcher();

function allowSpatialMotion() {
  return !media.reduced() && media.fine() && window.innerWidth >= 768;
}

// ---------------- Singleton State ----------------

const state = {
  initialized: false,
  progressBar: null,
  scrollRaf: 0,
  scrollLastTime: 0,
  scrollCurrent: 0,
  scrollTarget: 0,
  maxScroll: 0,
  maxScrollDirty: true,

  pointerX: -9999,
  pointerY: -9999,
  pointerTarget: null,
  pointerDirty: false,
  pointerRaf: 0,
  hoveredSpeculars: new Set(),

  magTargets: new Map(), // el -> { x, y, tx, ty }
  magRaf: 0,
  magLastTime: 0,

  revealObserver: null,
  revealTimers: new WeakMap(),
  pauseObserver: null,

  numStates: new WeakMap(), // el -> { anims: Animation[], target: string, cleanupTimer: number }
  activeSparkleLayers: new Set(),
  themeTransitionToken: 0,
};

function updateProgressBarFrame(now) {
  state.scrollRaf = 0;
  if (!state.progressBar) return;

  const dt = state.scrollLastTime ? Math.min(Math.max(0, (now - state.scrollLastTime) / 1000), 0.05) : 0.016;
  state.scrollLastTime = now;

  const diff = state.scrollTarget - state.scrollCurrent;
  if (media.reduced() || Math.abs(diff) < 0.0008) {
    state.scrollCurrent = state.scrollTarget;
    state.scrollLastTime = 0;
  } else {
    state.scrollCurrent = damp(state.scrollCurrent, state.scrollTarget, 15, dt);
    state.scrollRaf = window.requestAnimationFrame(updateProgressBarFrame);
  }

  state.progressBar.style.setProperty('--optics-scroll', state.scrollCurrent.toFixed(4));
  state.progressBar.classList.toggle('is-active', state.scrollCurrent > 0.002);
}

function measureMaxScroll() {
  state.maxScroll = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
  state.maxScrollDirty = false;
}

function scheduleScrollUpdate() {
  if (state.maxScrollDirty) {
    measureMaxScroll();
  }
  state.scrollTarget = state.maxScroll > 0 ? clamp(window.scrollY / state.maxScroll, 0, 1) : 0;
  if (!state.scrollRaf) {
    state.scrollLastTime = 0;
    state.scrollRaf = window.requestAnimationFrame(updateProgressBarFrame);
  }
}

function runMagneticLoop(now) {
  state.magRaf = 0;
  const dt = state.magLastTime ? Math.min(Math.max(0, (now - state.magLastTime) / 1000), 0.05) : 0.016;
  state.magLastTime = now;
  let keepGoing = false;
  const allow = allowSpatialMotion();

  state.magTargets.forEach((entry, el) => {
    if (!el.isConnected || !allow) {
      el.style.transform = '';
      el.classList.remove('is-magnetic-active');
      state.magTargets.delete(el);
      return;
    }

    // Time-independent exponential spring: identical feel across 60Hz–240Hz
    entry.x = damp(entry.x, entry.tx, 14, dt);
    entry.y = damp(entry.y, entry.ty, 14, dt);

    const active =
      Math.abs(entry.x) > 0.05 ||
      Math.abs(entry.y) > 0.05 ||
      Math.abs(entry.tx) > 0.05 ||
      Math.abs(entry.ty) > 0.05;

    if (active) {
      el.classList.add('is-magnetic-active');
      el.style.transform = `translate3d(${entry.x.toFixed(2)}px, ${entry.y.toFixed(2)}px, 0)`;
      if (Math.abs(entry.x - entry.tx) > 0.05 || Math.abs(entry.y - entry.ty) > 0.05) {
        keepGoing = true;
      }
    } else {
      el.style.transform = '';
      el.classList.remove('is-magnetic-active');
      state.magTargets.delete(el);
    }
  });

  if (keepGoing) {
    state.magRaf = window.requestAnimationFrame(runMagneticLoop);
  } else {
    state.magLastTime = 0;
  }
}

function ensureMagneticLoop() {
  if (!state.magRaf && state.magTargets.size > 0) {
    state.magLastTime = 0;
    state.magRaf = window.requestAnimationFrame(runMagneticLoop);
  }
}

function clearSpeculars(exceptSet) {
  state.hoveredSpeculars.forEach((el) => {
    if (!exceptSet || !exceptSet.has(el)) {
      if (el.isConnected) {
        el.style.setProperty('--specular-opacity', '0');
      }
      state.hoveredSpeculars.delete(el);
    }
  });
}

function resetMagneticTargets(exceptMag) {
  state.magTargets.forEach((entry, el) => {
    if (el !== exceptMag) {
      entry.tx = 0;
      entry.ty = 0;
      if (el.isConnected) {
        el.style.setProperty('--btn-glow-o', '0');
      }
    }
  });
  ensureMagneticLoop();
}

// Delegated pointer processing: zero elementFromPoint, strict read-before-write batching
function processPointerFrame() {
  state.pointerRaf = 0;
  if (!state.pointerDirty) return;
  state.pointerDirty = false;

  if (media.reduced() || !media.fine()) {
    clearSpeculars(null);
    resetMagneticTargets(null);
    return;
  }

  const target = state.pointerTarget;
  if (!target || !target.isConnected) {
    clearSpeculars(null);
    resetMagneticTargets(null);
    return;
  }

  // ---- PHASE 1: READ ALL GEOMETRY ----
  const specReads = [];
  let cur = target.closest?.('[data-specular]') || null;
  let depth = 0;
  while (cur && depth < 2) {
    const rect = cur.getBoundingClientRect();
    specReads.push({
      el: cur,
      depth,
      lx: state.pointerX - rect.left,
      ly: state.pointerY - rect.top,
    });
    cur = cur.parentElement?.closest?.('[data-specular]') || null;
    depth += 1;
  }

  let magRead = null;
  if (allowSpatialMotion()) {
    const magEl = target.closest?.('[data-magnetic]') || null;
    if (magEl && !magEl.disabled) {
      const rect = magEl.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        const lx = state.pointerX - rect.left;
        const ly = state.pointerY - rect.top;
        const customPull = parseFloat(magEl.getAttribute('data-magnetic-max') || '');
        const maxPx = Number.isFinite(customPull) ? clamp(customPull, 1, 6) : 5;
        magRead = {
          el: magEl,
          lx,
          ly,
          tx: clamp((lx / rect.width - 0.5) * 2, -1, 1) * maxPx,
          ty: clamp((ly / rect.height - 0.5) * 2, -1, 1) * Math.min(maxPx, 4.5),
        };
      }
    }
  }

  // ---- PHASE 2: WRITE ALL STYLES ----
  const activeSpeculars = new Set();
  for (let i = 0; i < specReads.length; i += 1) {
    const item = specReads[i];
    activeSpeculars.add(item.el);
    item.el.style.setProperty('--mx', `${item.lx.toFixed(1)}px`);
    item.el.style.setProperty('--my', `${item.ly.toFixed(1)}px`);
    item.el.style.setProperty('--specular-opacity', item.depth === 0 ? '1' : '0.72');
    state.hoveredSpeculars.add(item.el);
  }
  clearSpeculars(activeSpeculars);

  let magEl = null;
  if (magRead) {
    magEl = magRead.el;
    let entry = state.magTargets.get(magEl);
    if (!entry) {
      entry = { x: 0, y: 0, tx: 0, ty: 0 };
      state.magTargets.set(magEl, entry);
    }
    entry.tx = magRead.tx;
    entry.ty = magRead.ty;
    magEl.style.setProperty('--bx', `${magRead.lx.toFixed(1)}px`);
    magEl.style.setProperty('--by', `${magRead.ly.toFixed(1)}px`);
    magEl.style.setProperty('--btn-glow-o', '1');
  }
  resetMagneticTargets(magEl);
}

function handlePointerMove(e) {
  if (e.pointerType && e.pointerType !== 'mouse' && e.pointerType !== 'pen') return;
  state.pointerX = e.clientX;
  state.pointerY = e.clientY;
  state.pointerTarget = e.target instanceof Element ? e.target : null;
  state.pointerDirty = true;
  if (!state.pointerRaf) {
    state.pointerRaf = window.requestAnimationFrame(processPointerFrame);
  }
}

function handlePointerLeave() {
  state.pointerX = -9999;
  state.pointerY = -9999;
  state.pointerTarget = null;
  clearSpeculars(null);
  resetMagneticTargets(null);
}

function revealElement(el, immediate = false) {
  if (!el || el.classList.contains('is-revealed')) return;

  const rawDelay = parseFloat(el.getAttribute('data-reveal-delay') || '0');
  const delayMs = immediate || media.reduced()
    ? 0
    : clamp(Number.isFinite(rawDelay) ? rawDelay : 0, 0, 600);

  el.style.setProperty('--optics-reveal-delay', `${delayMs}ms`);

  if (immediate || media.reduced()) {
    el.classList.remove('is-reveal-pending');
    el.classList.add('is-revealed', 'is-reveal-settled');
    el.style.willChange = '';
    return;
  }

  el.classList.add('is-reveal-pending');

  const cleanup = () => {
    const existing = state.revealTimers.get(el);
    if (existing) {
      window.clearTimeout(existing);
      state.revealTimers.delete(el);
    }
    el.classList.remove('is-reveal-pending');
    el.classList.add('is-reveal-settled');
    el.style.willChange = '';
    el.removeEventListener('transitionend', onEnd);
  };

  const onEnd = (ev) => {
    if (ev.target === el && (ev.propertyName === 'opacity' || ev.propertyName === 'transform')) {
      cleanup();
    }
  };

  el.addEventListener('transitionend', onEnd);
  const timerId = window.setTimeout(cleanup, delayMs + 620);
  state.revealTimers.set(el, timerId);

  window.requestAnimationFrame(() => {
    el.classList.add('is-revealed');
  });
}

function ensureRevealObserver() {
  if (state.revealObserver || typeof IntersectionObserver === 'undefined') return;
  state.revealObserver = new IntersectionObserver(
    (entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          revealElement(entry.target, false);
          state.revealObserver?.unobserve(entry.target);
        }
      });
    },
    {
      threshold: 0,
      rootMargin: '0px 0px -6% 0px',
    }
  );
}

// ---------------- Exported API: bindSpecular ----------------

export function bindSpecular(el) {
  if (!el || el.nodeType !== 1) return;
  if (el.dataset.opticsSheen === '1') return;
  if (VOID_TAGS.has(el.tagName)) return;
  el.dataset.opticsSheen = '1';

  const sheen = document.createElement('span');
  sheen.className = 'optics-specular-sheen';
  sheen.setAttribute('aria-hidden', 'true');
  el.insertBefore(sheen, el.firstChild);
}

function collectMatches(root, selector) {
  const scope = root && typeof root.querySelectorAll === 'function' ? root : document;
  const nodes = [];
  if (scope !== document && typeof scope.matches === 'function' && scope.matches(selector)) {
    nodes.push(scope);
  }
  scope.querySelectorAll(selector).forEach((el) => nodes.push(el));
  return nodes;
}

// ---------------- Exported API: refreshOptics ----------------

export function refreshOptics(root = document) {
  if (typeof document === 'undefined') return;

  collectMatches(root, '[data-specular]').forEach(bindSpecular);

  ensureRevealObserver();
  const vh = window.innerHeight || 900;
  const reduced = media.reduced();

  collectMatches(root, '[data-reveal]').forEach((el) => {
    if (el.dataset.opticsRevealBound === '1' || el.classList.contains('is-revealed')) {
      if (!el.classList.contains('is-revealed') && el.getClientRects().length > 0) {
        const rect = el.getBoundingClientRect();
        if (rect.top < vh * 0.96 && rect.bottom > 0) {
          revealElement(el, reduced);
          state.revealObserver?.unobserve(el);
        }
      }
      return;
    }

    el.dataset.opticsRevealBound = '1';

    if (reduced || !state.revealObserver) {
      revealElement(el, true);
      return;
    }

    const rect = el.getBoundingClientRect();
    const isVisible = el.getClientRects().length > 0;
    if (isVisible && rect.top < vh * 0.94 && rect.bottom > 0) {
      revealElement(el, false);
    } else {
      state.revealObserver.observe(el);
    }
  });

  if (root === document) {
    state.maxScrollDirty = true;
    scheduleScrollUpdate();
  }
  ensurePauseObserver(root);
}

function ensurePauseObserver(root = document) {
  if (typeof IntersectionObserver === 'undefined') return;
  if (!state.pauseObserver) {
    state.pauseObserver = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          entry.target.toggleAttribute('data-optics-paused', !entry.isIntersecting);
        }
      },
      { threshold: 0, rootMargin: '120px 0px' }
    );
  }
  const targets = collectMatches(root, '[data-optics-pause-scope]');
  for (const el of targets) {
    if (el.dataset.opticsPauseBound === '1') continue;
    el.dataset.opticsPauseBound = '1';
    state.pauseObserver.observe(el);
  }
}

// ---------------- Exported API: initOptics ----------------

export function initOptics() {
  if (typeof window === 'undefined' || typeof document === 'undefined') return;

  document.documentElement.classList.add('optics-ready');

  if (!state.initialized) {
    state.initialized = true;

    const existingBar = document.querySelector('.optics-progress-bar');
    if (existingBar) {
      state.progressBar = existingBar;
    } else {
      const bar = document.createElement('div');
      bar.className = 'optics-progress-bar';
      bar.setAttribute('aria-hidden', 'true');
      document.body.insertBefore(bar, document.body.firstChild);
      state.progressBar = bar;
    }

    window.addEventListener('scroll', scheduleScrollUpdate, { passive: true });
    window.addEventListener('resize', () => {
      state.maxScrollDirty = true;
      scheduleScrollUpdate();
    }, { passive: true });
    if (typeof ResizeObserver !== 'undefined') {
      const ro = new ResizeObserver(() => {
        state.maxScrollDirty = true;
      });
      ro.observe(document.documentElement);
    }
    document.addEventListener('pointermove', handlePointerMove, { passive: true });
    document.addEventListener('pointerleave', handlePointerLeave, { passive: true });
    window.addEventListener('blur', handlePointerLeave, { passive: true });

    media.onReducedChange(() => {
      if (media.reduced()) {
        clearSpeculars(null);
        resetMagneticTargets(null);
        document.querySelectorAll('[data-reveal]').forEach((el) => revealElement(el, true));
      }
      scheduleScrollUpdate();
    });
  }

  refreshOptics(document);
}

// ---------------- Exported API: animateThemeTransition ----------------

function releaseTransitionsIfCurrent(token) {
  window.requestAnimationFrame(() => {
    window.requestAnimationFrame(() => {
      if (state.themeTransitionToken === token) {
        document.documentElement.classList.remove('optics-no-transitions');
      }
    });
  });
}

export function animateThemeTransition(originEl, applyThemeFn) {
  if (typeof applyThemeFn !== 'function') return;

  const myToken = (state.themeTransitionToken += 1);
  const root = document.documentElement;
  root.classList.add('optics-no-transitions');

  const canTransition =
    typeof document !== 'undefined' &&
    typeof document.startViewTransition === 'function' &&
    !media.reduced() &&
    document.visibilityState === 'visible';

  if (!canTransition) {
    applyThemeFn();
    void root.offsetHeight;
    releaseTransitionsIfCurrent(myToken);
    return;
  }

  let cx = window.innerWidth * 0.5;
  let cy = window.innerHeight * 0.5;
  if (originEl && typeof originEl.getBoundingClientRect === 'function') {
    const rect = originEl.getBoundingClientRect();
    if (rect.width > 0 || rect.height > 0) {
      cx = rect.left + rect.width * 0.5;
      cy = rect.top + rect.height * 0.5;
    }
  } else if (originEl && Number.isFinite(originEl.x) && Number.isFinite(originEl.y)) {
    cx = originEl.x;
    cy = originEl.y;
  }

  const maxRadius = Math.hypot(
    Math.max(cx, window.innerWidth - cx),
    Math.max(cy, window.innerHeight - cy)
  );

  let vt;
  try {
    vt = document.startViewTransition(() => {
      applyThemeFn();
      void root.offsetHeight;
    });
  } catch {
    applyThemeFn();
    releaseTransitionsIfCurrent(myToken);
    return;
  }

  const safetyTimer = window.setTimeout(() => {
    releaseTransitionsIfCurrent(myToken);
  }, 900);

  vt.ready
    .then(() => {
      if (state.themeTransitionToken !== myToken) return;
      root.animate(
        {
          clipPath: [
            `circle(0px at ${cx.toFixed(1)}px ${cy.toFixed(1)}px)`,
            `circle(${Math.ceil(maxRadius)}px at ${cx.toFixed(1)}px ${cy.toFixed(1)}px)`,
          ],
        },
        {
          duration: 520,
          easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
          pseudoElement: '::view-transition-new(root)',
        }
      );
    })
    .catch(() => {});

  vt.finished
    .catch(() => {})
    .finally(() => {
      window.clearTimeout(safetyTimer);
      releaseTransitionsIfCurrent(myToken);
    });
}

// ---------------- Exported API: animateNumber ----------------
// Anchored relative slot-roll inside `el` itself: zero fixed ghosts, zero blur,
// scrolls faithfully with the page.

function settleNumberSlot(el, finalText, expectedToken) {
  const cur = state.numStates.get(el);
  if (cur && cur.token !== expectedToken) return;
  if (cur) {
    if (cur.cleanupTimer) window.clearTimeout(cur.cleanupTimer);
    cur.anims.forEach((a) => {
      try {
        a.cancel();
      } catch {
        /* ignore */
      }
    });
    state.numStates.delete(el);
  }
  el.classList.remove('optics-num-slot');
  el.textContent = finalText;
}

let numTokenSeq = 0;

export function animateNumber(el, nextText) {
  if (!el) return;
  const target = String(nextText ?? '');

  // Cancel any in-flight roll cleanly and read true committed text
  const prevState = state.numStates.get(el);
  const prev = prevState ? prevState.target : (el.textContent ?? '');
  if (prevState) {
    settleNumberSlot(el, prev, prevState.token);
  }

  if (prev === target || media.reduced() || typeof el.animate !== 'function' || prev.trim().length === 0) {
    el.textContent = target;
    return;
  }

  if (!el.getClientRects().length) {
    el.textContent = target;
    return;
  }

  const token = (numTokenSeq += 1);
  el.classList.add('optics-num-slot');
  el.textContent = '';

  const outSpan = document.createElement('span');
  outSpan.className = 'optics-num-out';
  outSpan.setAttribute('aria-hidden', 'true');
  outSpan.textContent = prev;

  const inSpan = document.createElement('span');
  inSpan.className = 'optics-num-in';
  inSpan.textContent = target;

  el.appendChild(outSpan);
  el.appendChild(inSpan);

  const outAnim = outSpan.animate(
    [
      { opacity: 0.9, transform: 'translate3d(0, 0%, 0)' },
      { opacity: 0, transform: 'translate3d(0, -100%, 0)' },
    ],
    {
      duration: 180,
      easing: 'cubic-bezier(0.2, 0, 0, 1)',
      fill: 'forwards',
    }
  );

  const inAnim = inSpan.animate(
    [
      { opacity: 0.15, transform: 'translate3d(0, 100%, 0)' },
      { opacity: 1, transform: 'translate3d(0, 0%, 0)' },
    ],
    {
      duration: 240,
      easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
      fill: 'forwards',
    }
  );

  const anims = [outAnim, inAnim];
  const cleanupTimer = window.setTimeout(() => settleNumberSlot(el, target, token), 320);
  state.numStates.set(el, { anims, target, token, cleanupTimer });

  inAnim.finished
    ?.catch(() => {})
    ?.finally(() => settleNumberSlot(el, target, token));
}

// ---------------- Exported API: emitSparkles ----------------

export function emitSparkles(originEl, tone = 'indigo') {
  if (typeof document === 'undefined' || media.reduced()) return;

  let cx = 0;
  let cy = 0;
  if (originEl && typeof originEl.getBoundingClientRect === 'function') {
    const rect = originEl.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) return;
    cx = rect.left + rect.width * 0.5;
    cy = rect.top + rect.height * 0.5;
  } else if (originEl && Number.isFinite(originEl.x) && Number.isFinite(originEl.y)) {
    cx = originEl.x;
    cy = originEl.y;
  } else {
    return;
  }

  const themeName = getThemeName();
  const pal = PALETTES[themeName];
  const baseRgb = pal[tone] || pal.indigo;
  const accentRgb = tone === 'gold' ? pal.indigo : pal.gold;
  const whiteRgb = themeName === 'dark' ? [255, 255, 255] : baseRgb;

  const layer = document.createElement('div');
  layer.className = 'optics-sparkle-layer';
  layer.setAttribute('aria-hidden', 'true');
  document.body.appendChild(layer);
  state.activeSparkleLayers.add(layer);

  const count = 9;
  for (let i = 0; i < count; i += 1) {
    const isDust = i % 3 === 2;
    const angle = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.42;
    const distance = isDust ? 20 + Math.random() * 24 : 28 + Math.random() * 28;
    const dx = Math.cos(angle) * distance;
    const dy = Math.sin(angle) * distance - (4 + Math.random() * 6);
    const size = isDust ? 3.5 + Math.random() * 2 : 8 + Math.random() * 4.5;
    const color = i % 4 === 0 ? whiteRgb : i % 3 === 1 ? accentRgb : baseRgb;

    const p = document.createElement('span');
    p.className = isDust ? 'optics-sparkle is-dust' : 'optics-sparkle';
    p.style.width = `${size.toFixed(1)}px`;
    p.style.height = `${size.toFixed(1)}px`;
    p.style.background = rgba(color, isDust ? 0.9 : 0.95);
    p.style.boxShadow = `0 0 ${isDust ? 6 : 10}px ${rgba(color, themeName === 'dark' ? 0.65 : 0.35)}`;
    p.style.transform = `translate3d(${(cx - size * 0.5).toFixed(1)}px, ${(cy - size * 0.5).toFixed(1)}px, 0) scale(0.2)`;
    layer.appendChild(p);

    const delay = Math.round(Math.random() * 55);
    const duration = 450 + Math.round(Math.random() * 90);
    const rotStart = Math.round(Math.random() * 35);
    const rotEnd = rotStart + (i % 2 === 0 ? 55 : -55);

    if (typeof p.animate === 'function') {
      p.animate(
        [
          {
            opacity: 0,
            transform: `translate3d(${(cx - size * 0.5).toFixed(1)}px, ${(cy - size * 0.5).toFixed(1)}px, 0) scale(0.25) rotate(${rotStart}deg)`,
          },
          {
            opacity: 1,
            offset: 0.24,
            transform: `translate3d(${(cx + dx * 0.42 - size * 0.5).toFixed(1)}px, ${(cy + dy * 0.42 - size * 0.5).toFixed(1)}px, 0) scale(1.08) rotate(${Math.round((rotStart + rotEnd) * 0.4)}deg)`,
          },
          {
            opacity: 0,
            transform: `translate3d(${(cx + dx - size * 0.5).toFixed(1)}px, ${(cy + dy - size * 0.5).toFixed(1)}px, 0) scale(0.12) rotate(${rotEnd}deg)`,
          },
        ],
        {
          duration,
          delay,
          easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
          fill: 'forwards',
        }
      );
    }
  }

  window.setTimeout(() => {
    state.activeSparkleLayers.delete(layer);
    if (layer.parentNode) layer.remove();
  }, 620);
}

// ---------------- Exported API: mountObservatory ----------------

function createSeededRandom(seed) {
  let s = seed >>> 0;
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0;
    return s / 4294967296;
  };
}

function makeGlowSprite(size = 256) {
  const off = document.createElement('canvas');
  off.width = size;
  off.height = size;
  const gctx = off.getContext('2d');
  if (!gctx) return null;
  const half = size * 0.5;
  const grad = gctx.createRadialGradient(half, half, 0, half, half, half);
  grad.addColorStop(0, 'rgba(255,255,255,1)');
  grad.addColorStop(0.28, 'rgba(255,255,255,0.52)');
  grad.addColorStop(0.62, 'rgba(255,255,255,0.12)');
  grad.addColorStop(1, 'rgba(255,255,255,0)');
  gctx.fillStyle = grad;
  gctx.fillRect(0, 0, size, size);
  return off;
}

function makeRingCrestSprite(size = 256) {
  const off = document.createElement('canvas');
  off.width = size;
  off.height = size;
  const rctx = off.getContext('2d');
  if (!rctx) return null;
  const half = size * 0.5;
  const grad = rctx.createRadialGradient(half, half, half * 0.68, half, half, half);
  grad.addColorStop(0, 'rgba(139,150,255,0)');
  grad.addColorStop(0.45, 'rgba(99,230,240,0.42)');
  grad.addColorStop(0.75, 'rgba(240,189,110,0.26)');
  grad.addColorStop(1, 'rgba(139,150,255,0)');
  rctx.fillStyle = grad;
  rctx.fillRect(0, 0, size, size);
  return off;
}

function tintGlow(sprite, rgb, alpha) {
  if (!sprite) return null;
  const c = document.createElement('canvas');
  c.width = sprite.width;
  c.height = sprite.height;
  const tctx = c.getContext('2d');
  if (!tctx) return null;
  tctx.drawImage(sprite, 0, 0);
  tctx.globalCompositeOperation = 'source-in';
  tctx.fillStyle = rgba(rgb, alpha);
  tctx.fillRect(0, 0, c.width, c.height);
  return c;
}

export function mountObservatory(canvasEl, initialTheme = 'dark') {
  const noop = {
    setTheme() {},
    pulse() {},
    resize() {},
    destroy() {},
  };

  if (!canvasEl || typeof canvasEl.getContext !== 'function') return noop;

  let ctx = null;
  try {
    ctx = canvasEl.getContext('2d', { alpha: true });
  } catch {
    return noop;
  }
  if (!ctx) return noop;

  let destroyed = false;
  let visible = true;
  let pageVisible = document.visibilityState !== 'hidden';
  let rafId = 0;
  let lastTime = 0;
  let lastDrawTime = 0;
  let simTime = 0;

  let width = 1280;
  let height = 720;
  let dpr = 1;
  let canvasRect = null;
  let rectDirty = true;

  // Theme interpolation (0 = dark, 1 = light)
  let themeTarget = initialTheme === 'light' ? 1 : 0;
  let themeBlend = themeTarget;

  // Cached linear gradients (rebuilt only on resize or themeBlend shift)
  let cachedBgGrad = null;
  let cachedFeatherGrad = null;
  let cachedGradTheme = -1;
  let cachedGradH = -1;

  // Smoothly damped pointer parallax (-1..1) and scroll phase
  let pxTarget = 0;
  let pyTarget = 0;
  let px = 0;
  let py = 0;
  let scrollPhaseTarget = 0;
  let scrollPhase = 0;

  const ripples = [];

  const rand = createSeededRandom(20260419);
  const dust = Array.from({ length: 48 }, () => ({
    x: rand(),
    y: rand() * 0.92,
    r: 0.65 + rand() * 1.35,
    baseAlpha: 0.14 + rand() * 0.34,
    phase: rand() * Math.PI * 2,
    speed: 0.35 + rand() * 0.75,
    depth: 0.35 + rand() * 0.65,
    tone: rand() > 0.72 ? 'gold' : rand() > 0.42 ? 'indigo' : rand() > 0.2 ? 'cyan' : 'star',
  }));

  const orbitals = [
    { ringIdx: 0, angle: 0.35, speed: 0.042, size: 3.1, tone: 'indigo', trail: 0.46 },
    { ringIdx: 0, angle: 3.55, speed: 0.042, size: 2.3, tone: 'cyan', trail: 0.34 },
    { ringIdx: 1, angle: 1.85, speed: -0.028, size: 3.5, tone: 'gold', trail: 0.54 },
    { ringIdx: 1, angle: 5.05, speed: -0.028, size: 2.2, tone: 'indigo', trail: 0.32 },
    { ringIdx: 2, angle: 2.65, speed: 0.019, size: 2.9, tone: 'cyan', trail: 0.42 },
    { ringIdx: 3, angle: 0.95, speed: -0.014, size: 2.7, tone: 'gold', trail: 0.36 },
  ];

  // Pre-baked radial sprites (shared across aurora bands, orbital halos, and ripple crests)
  const baseGlow = makeGlowSprite(256);
  const rippleCrestSprite = makeRingCrestSprite(256);
  const glows = {
    dark: {
      indigo: tintGlow(baseGlow, PALETTES.dark.indigo, 0.27),
      gold: tintGlow(baseGlow, PALETTES.dark.gold, 0.20),
      cyan: tintGlow(baseGlow, PALETTES.dark.cyan, 0.17),
      violet: tintGlow(baseGlow, PALETTES.dark.violet, 0.14),
    },
    light: {
      indigo: tintGlow(baseGlow, PALETTES.light.indigo, 0.095),
      gold: tintGlow(baseGlow, PALETTES.light.gold, 0.085),
      cyan: tintGlow(baseGlow, PALETTES.light.cyan, 0.07),
      violet: tintGlow(baseGlow, PALETTES.light.violet, 0.055),
    },
  };
  const nodeHalos = {
    dark: {
      indigo: tintGlow(baseGlow, PALETTES.dark.indigo, 0.46),
      gold: tintGlow(baseGlow, PALETTES.dark.gold, 0.44),
      cyan: tintGlow(baseGlow, PALETTES.dark.cyan, 0.44),
    },
    light: {
      indigo: tintGlow(baseGlow, PALETTES.light.indigo, 0.28),
      gold: tintGlow(baseGlow, PALETTES.light.gold, 0.26),
      cyan: tintGlow(baseGlow, PALETTES.light.cyan, 0.26),
    },
  };

  function samplePalette() {
    const t = themeBlend;
    const d = PALETTES.dark;
    const l = PALETTES.light;
    return {
      indigo: lerpRgb(d.indigo, l.indigo, t),
      gold: lerpRgb(d.gold, l.gold, t),
      cyan: lerpRgb(d.cyan, l.cyan, t),
      violet: lerpRgb(d.violet, l.violet, t),
      star: lerpRgb(d.star, l.star, t),
      ring: lerpRgb(d.ring, l.ring, t),
      groundTop: lerpRgb(d.groundTop, l.groundTop, t),
      groundBottom: lerpRgb(d.groundBottom, l.groundBottom, t),
    };
  }

  function ensureLinearGradients(pal) {
    if (
      cachedBgGrad &&
      cachedFeatherGrad &&
      cachedGradH === height &&
      Math.abs(cachedGradTheme - themeBlend) < 0.015
    ) {
      return;
    }
    const isLight = themeBlend;
    const bg = ctx.createLinearGradient(0, 0, 0, height);
    bg.addColorStop(0, rgba(pal.groundTop, lerp(0.45, 0.35, isLight)));
    bg.addColorStop(0.55, rgba(pal.groundBottom, lerp(0.16, 0.12, isLight)));
    bg.addColorStop(1, rgba(pal.groundBottom, lerp(0.92, 0.9, isLight)));
    cachedBgGrad = bg;

    const feather = ctx.createLinearGradient(0, height * 0.68, 0, height);
    feather.addColorStop(0, rgba(pal.groundBottom, 0));
    feather.addColorStop(1, rgba(pal.groundBottom, 0.96));
    cachedFeatherGrad = feather;

    cachedGradH = height;
    cachedGradTheme = themeBlend;
  }

  function updateCachedRect() {
    if (destroyed || !visible) return;
    canvasRect = canvasEl.getBoundingClientRect();
    rectDirty = false;
  }

  function resize() {
    if (destroyed) return;
    const host = canvasEl.parentElement || canvasEl;
    const rect = host.getBoundingClientRect();
    width = Math.max(320, Math.round(rect.width || window.innerWidth));
    height = Math.max(260, Math.round(rect.height || 620));
    dpr = Math.min(window.devicePixelRatio || 1, 2);

    const backingW = Math.round(width * dpr);
    const backingH = Math.round(height * dpr);
    if (canvasEl.width !== backingW || canvasEl.height !== backingH) {
      canvasEl.width = backingW;
      canvasEl.height = backingH;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    cachedGradH = -1;
    canvasRect = canvasEl.getBoundingClientRect();
    rectDirty = false;
    render(simTime);
  }

  function drawAurora(t, isLightWeight) {
    const bands = [
      {
        key: 'indigo',
        cx: width * (0.24 + Math.sin(t * 0.17) * 0.045) + px * 18,
        cy: height * (0.34 + Math.cos(t * 0.14) * 0.05) + py * 12,
        rx: Math.max(width, height) * 0.56,
        ry: Math.max(width, height) * 0.42,
      },
      {
        key: 'gold',
        cx: width * (0.82 + Math.cos(t * 0.13) * 0.04) + px * 22,
        cy: height * (0.14 + Math.sin(t * 0.15) * 0.045) + py * 14,
        rx: Math.max(width, height) * 0.52,
        ry: Math.max(width, height) * 0.38,
      },
      {
        key: 'cyan',
        cx: width * (0.64 + Math.sin(t * 0.19 + 1.2) * 0.05) + px * 14,
        cy: height * (0.68 + Math.cos(t * 0.16 + 0.6) * 0.04) + py * 10,
        rx: Math.max(width, height) * 0.46,
        ry: Math.max(width, height) * 0.32,
      },
      {
        key: 'violet',
        cx: width * (0.45 + Math.cos(t * 0.12 + 2.1) * 0.05) + px * 10,
        cy: height * (0.18 + Math.sin(t * 0.18 + 0.8) * 0.03) + py * 8,
        rx: Math.max(width, height) * 0.42,
        ry: Math.max(width, height) * 0.32,
      },
    ];

    const darkAlpha = 1 - isLightWeight;
    const lightAlpha = isLightWeight;

    bands.forEach((b) => {
      if (darkAlpha > 0.02 && glows.dark[b.key]) {
        ctx.save();
        ctx.globalAlpha = darkAlpha;
        ctx.translate(b.cx, b.cy);
        ctx.scale(1, b.ry / b.rx);
        ctx.drawImage(glows.dark[b.key], -b.rx, -b.rx, b.rx * 2, b.rx * 2);
        ctx.restore();
      }
      if (lightAlpha > 0.02 && glows.light[b.key]) {
        ctx.save();
        ctx.globalAlpha = lightAlpha;
        ctx.translate(b.cx, b.cy);
        ctx.scale(1, b.ry / b.rx);
        ctx.drawImage(glows.light[b.key], -b.rx, -b.rx, b.rx * 2, b.rx * 2);
        ctx.restore();
      }
    });
  }

  function render(t) {
    if (destroyed || !ctx) return;

    const pal = samplePalette();
    const isLight = themeBlend;
    const ringAlphaScale = lerp(1, 0.78, isLight);

    ensureLinearGradients(pal);
    ctx.clearRect(0, 0, width, height);

    // 1. Atmospheric ground wash (cached gradient)
    ctx.fillStyle = cachedBgGrad;
    ctx.fillRect(0, 0, width, height);

    // 2. Flowing dual-temperature aurora field (pre-baked sprites)
    drawAurora(t, isLight);

    // 3. Precision astrolabe concentric rings
    const cx = width * 0.5 + px * 10;
    const cy = height * 0.44 + py * 7;
    const minDim = Math.min(width, height);
    const radii = [
      minDim * 0.23,
      minDim * 0.37,
      minDim * 0.54,
      minDim * 0.73,
    ];

    ctx.save();
    ctx.strokeStyle = rgba(pal.ring, 0.065 * ringAlphaScale);
    ctx.lineWidth = 1;
    const innerGap = radii[0] * 0.55;
    const outerReach = radii[3] * 1.12;
    ctx.beginPath();
    ctx.moveTo(cx - outerReach, cy);
    ctx.lineTo(cx - innerGap, cy);
    ctx.moveTo(cx + innerGap, cy);
    ctx.lineTo(cx + outerReach, cy);
    ctx.moveTo(cx, cy - outerReach * 0.85);
    ctx.lineTo(cx, cy - innerGap * 0.85);
    ctx.moveTo(cx, cy + innerGap * 0.85);
    ctx.lineTo(cx, cy + outerReach * 0.85);
    ctx.stroke();
    ctx.restore();

    radii.forEach((r, idx) => {
      const rx = r * (1 + idx * 0.015);
      const layerShiftX = px * (idx - 1.5) * 4.2;
      const layerShiftY = py * (idx - 1.5) * 3.0;

      ctx.save();
      ctx.beginPath();
      ctx.arc(cx + layerShiftX, cy + layerShiftY, rx, 0, Math.PI * 2);
      ctx.strokeStyle = rgba(pal.ring, (idx === 1 ? 0.135 : 0.085) * ringAlphaScale);
      ctx.lineWidth = idx === 1 ? 1.1 : 0.85;
      ctx.stroke();

      if (idx === 1 || idx === 2) {
        const arcRot = t * (idx === 1 ? 0.032 : -0.022);
        const arcColor = idx === 1 ? pal.indigo : pal.gold;
        ctx.beginPath();
        ctx.arc(cx + layerShiftX, cy + layerShiftY, rx, arcRot, arcRot + 0.95);
        ctx.strokeStyle = rgba(arcColor, lerp(0.38, 0.28, isLight));
        ctx.lineWidth = 1.35;
        ctx.stroke();

        const tipA = arcRot + 0.95;
        ctx.beginPath();
        ctx.arc(cx + layerShiftX + Math.cos(tipA) * rx, cy + layerShiftY + Math.sin(tipA) * rx, 2.2, 0, Math.PI * 2);
        ctx.fillStyle = rgba(arcColor, lerp(0.82, 0.62, isLight));
        ctx.fill();

        ctx.beginPath();
        ctx.arc(cx + layerShiftX, cy + layerShiftY, rx, arcRot + Math.PI, arcRot + Math.PI + 0.72);
        ctx.strokeStyle = rgba(pal.cyan, lerp(0.28, 0.22, isLight));
        ctx.lineWidth = 1.1;
        ctx.stroke();
      }

      if (idx === 0) {
        ctx.beginPath();
        ctx.setLineDash([2, 8]);
        ctx.arc(cx + layerShiftX, cy + layerShiftY, rx * 0.82, 0, Math.PI * 2);
        ctx.strokeStyle = rgba(pal.ring, lerp(0.11, 0.10, isLight));
        ctx.lineWidth = 0.85;
        ctx.stroke();
        ctx.setLineDash([]);
      }

      if (idx === 2) {
        const tickCount = 72;
        const rot = t * 0.008 + scrollPhase;
        ctx.beginPath();
        for (let i = 0; i < tickCount; i += 1) {
          const a = rot + (i / tickCount) * Math.PI * 2;
          const isMajor = i % 6 === 0;
          const isCardinal = i % 18 === 0;
          const len = isCardinal ? 12 : isMajor ? 7.5 : 3.2;
          const cos = Math.cos(a);
          const sin = Math.sin(a);
          ctx.moveTo(cx + layerShiftX + cos * (rx - len), cy + layerShiftY + sin * (rx - len));
          ctx.lineTo(cx + layerShiftX + cos * (rx + 1.5), cy + layerShiftY + sin * (rx + 1.5));
        }
        ctx.strokeStyle = rgba(pal.ring, lerp(0.16, 0.14, isLight));
        ctx.lineWidth = 0.85;
        ctx.stroke();

        if (width >= 900) {
          ctx.font = '500 9.5px "Cascadia Code", "JetBrains Mono", ui-monospace, monospace';
          ctx.fillStyle = rgba(pal.ring, lerp(0.22, 0.24, isLight));
          ctx.textAlign = 'center';
          ctx.textBaseline = 'middle';
          const cardinals = [
            { deg: '000°', a: rot - Math.PI * 0.5 },
            { deg: '090°', a: rot },
            { deg: '180°', a: rot + Math.PI * 0.5 },
            { deg: '270°', a: rot + Math.PI },
          ];
          for (const c of cardinals) {
            ctx.fillText(c.deg, cx + layerShiftX + Math.cos(c.a) * (rx + 17), cy + layerShiftY + Math.sin(c.a) * (rx + 17));
          }
        }
      }

      ctx.restore();
    });

    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, Math.max(4, radii[0] * 0.18), 0, Math.PI * 2);
    ctx.strokeStyle = rgba(pal.indigo, lerp(0.16, 0.13, isLight));
    ctx.setLineDash([2, 5]);
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.restore();

    // 4. Slow-breathing ambient stardust
    for (let i = 0; i < dust.length; i += 1) {
      const d = dust[i];
      const sx = d.x * width + px * d.depth * 18;
      const sy = d.y * height + py * d.depth * 12;
      const twinkle = 0.62 + 0.38 * Math.sin(t * d.speed + d.phase);
      const alpha = d.baseAlpha * twinkle * lerp(1, 0.55, isLight);
      const rgb = pal[d.tone] || pal.star;
      ctx.beginPath();
      ctx.arc(sx, sy, d.r, 0, Math.PI * 2);
      ctx.fillStyle = rgba(rgb, alpha);
      ctx.fill();
    }

    // 5. Orbital iris nodes + constellation arcs + gradient-decay trails
    const nodePositions = orbitals.map((orb) => {
      const r = radii[orb.ringIdx] * (1 + orb.ringIdx * 0.015);
      const layerShiftX = px * (orb.ringIdx - 1.5) * 4.2;
      const layerShiftY = py * (orb.ringIdx - 1.5) * 3.0;
      const a = orb.angle + t * orb.speed;
      return {
        orb,
        a,
        r,
        ox: cx + layerShiftX,
        oy: cy + layerShiftY,
        x: cx + layerShiftX + Math.cos(a) * r,
        y: cy + layerShiftY + Math.sin(a) * r,
      };
    });

    const maxArcDist = minDim * 0.72;
    for (let i = 0; i < nodePositions.length; i += 1) {
      for (let j = i + 1; j < nodePositions.length; j += 1) {
        const a = nodePositions[i];
        const b = nodePositions[j];
        const dist = Math.hypot(a.x - b.x, a.y - b.y);
        if (dist < maxArcDist) {
          const proximity = 1 - dist / maxArcDist;
          const midX = (a.x + b.x) * 0.5 + (cx - (a.x + b.x) * 0.5) * 0.22;
          const midY = (a.y + b.y) * 0.5 + (cy - (a.y + b.y) * 0.5) * 0.22;
          ctx.beginPath();
          ctx.moveTo(a.x, a.y);
          ctx.quadraticCurveTo(midX, midY, b.x, b.y);
          ctx.strokeStyle = rgba(pal.indigo, proximity * lerp(0.18, 0.13, isLight));
          ctx.lineWidth = 0.85;
          ctx.stroke();
        }
      }
    }

    const darkAlpha = 1 - isLight;
    const trailSteps = 4;
    nodePositions.forEach(({ orb, a, r, ox, oy, x, y }) => {
      const rgb = pal[orb.tone] || pal.indigo;
      const trailDir = orb.speed >= 0 ? -1 : 1;
      const peakTrailAlpha = lerp(0.38, 0.28, isLight);

      // Segmented gradient-decay tail (smooth taper, zero flat cut-off)
      for (let s = 0; s < trailSteps; s += 1) {
        const f0 = s / trailSteps;
        const f1 = (s + 1) / trailSteps;
        const segStart = a + trailDir * orb.trail * (1 - f0);
        const segEnd = a + trailDir * orb.trail * (1 - f1);
        ctx.beginPath();
        ctx.arc(ox, oy, r, segStart, segEnd, trailDir > 0);
        ctx.strokeStyle = rgba(rgb, peakTrailAlpha * f1 * f1);
        ctx.lineWidth = lerp(0.55, 1.45, f1);
        ctx.stroke();
      }

      // Reuse pre-baked glow sprite instead of per-frame createRadialGradient
      const haloR = orb.size * 5.2;
      if (darkAlpha > 0.02 && nodeHalos.dark[orb.tone]) {
        ctx.globalAlpha = darkAlpha;
        ctx.drawImage(nodeHalos.dark[orb.tone], x - haloR, y - haloR, haloR * 2, haloR * 2);
      }
      if (isLight > 0.02 && nodeHalos.light[orb.tone]) {
        ctx.globalAlpha = isLight;
        ctx.drawImage(nodeHalos.light[orb.tone], x - haloR, y - haloR, haloR * 2, haloR * 2);
      }
      ctx.globalAlpha = 1;

      // Crisp optical star core
      ctx.beginPath();
      ctx.arc(x, y, orb.size, 0, Math.PI * 2);
      ctx.fillStyle = rgba(isLight > 0.5 ? rgb : [255, 255, 255], lerp(0.95, 0.9, isLight));
      ctx.fill();
    });

    // 6. Interactive optical refraction ripples (pre-baked crest sprite, zero createRadialGradient)
    for (let i = ripples.length - 1; i >= 0; i -= 1) {
      const rp = ripples[i];
      const progress = rp.age / rp.duration;
      if (progress >= 1) {
        ripples.splice(i, 1);
        continue;
      }
      const eased = 1 - Math.pow(1 - progress, 3);
      const radius = 12 + eased * rp.maxRadius;
      const fade = (1 - progress) * (1 - progress);

      if (rippleCrestSprite) {
        const crestR = radius + 14;
        ctx.globalAlpha = fade * lerp(0.65, 0.45, isLight);
        ctx.drawImage(rippleCrestSprite, rp.x - crestR, rp.y - crestR, crestR * 2, crestR * 2);
        ctx.globalAlpha = 1;
      }

      ctx.beginPath();
      ctx.arc(rp.x, rp.y, radius, 0, Math.PI * 2);
      ctx.strokeStyle = rgba(pal.indigo, fade * lerp(0.55, 0.42, isLight));
      ctx.lineWidth = 1.2;
      ctx.stroke();

      if (radius > 28) {
        ctx.beginPath();
        ctx.arc(rp.x, rp.y, radius * 0.78, 0, Math.PI * 2);
        ctx.strokeStyle = rgba(pal.gold, fade * lerp(0.32, 0.25, isLight));
        ctx.lineWidth = 0.85;
        ctx.stroke();
      }
    }

    // 7. Bottom atmospheric feather (cached gradient)
    ctx.fillStyle = cachedFeatherGrad;
    ctx.fillRect(0, height * 0.68, width, height * 0.32);
  }

  function isInteractive() {
    return (
      ripples.length > 0 ||
      Math.abs(px - pxTarget) > 0.008 ||
      Math.abs(py - pyTarget) > 0.008 ||
      Math.abs(scrollPhase - scrollPhaseTarget) > 0.003 ||
      Math.abs(themeBlend - themeTarget) > 0.002
    );
  }

  function tick(now) {
    rafId = 0;
    if (destroyed || !visible || !pageVisible || media.reduced()) return;

    // Adaptive frame pacing: ~36fps when calm/idle, full 60fps when interactive
    const interactive = isInteractive();
    const minInterval = interactive ? 0 : 27.5;
    if (minInterval > 0 && lastDrawTime && (now - lastDrawTime) < minInterval) {
      rafId = window.requestAnimationFrame(tick);
      return;
    }

    const dt = lastTime ? Math.min(Math.max(0, (now - lastTime) / 1000), 0.05) : 0.016;
    lastTime = now;
    lastDrawTime = now;
    simTime += dt;

    px = damp(px, pxTarget, 4.5, dt);
    py = damp(py, pyTarget, 4.5, dt);
    scrollPhase = damp(scrollPhase, scrollPhaseTarget, 6.5, dt);
    if (Math.abs(themeBlend - themeTarget) > 0.002) {
      themeBlend = damp(themeBlend, themeTarget, 6, dt);
    } else {
      themeBlend = themeTarget;
    }

    for (let i = 0; i < ripples.length; i += 1) {
      ripples[i].age += dt;
    }

    render(simTime);
    rafId = window.requestAnimationFrame(tick);
  }

  function startLoop() {
    if (destroyed || rafId || !visible || !pageVisible || media.reduced()) return;
    lastTime = 0;
    rafId = window.requestAnimationFrame(tick);
  }

  function stopLoop() {
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    }
  }

  // Zero layout measurements when scrolled offscreen (!visible early return + cached canvasRect)
  function onPointerMove(e) {
    if (!visible || !pageVisible) return;
    if (e.pointerType && e.pointerType !== 'mouse' && e.pointerType !== 'pen') return;
    if (rectDirty || !canvasRect) {
      updateCachedRect();
    }
    if (!canvasRect || canvasRect.width <= 0 || canvasRect.height <= 0) return;
    const insideX = clamp((e.clientX - canvasRect.left) / canvasRect.width, 0, 1);
    const insideY = clamp((e.clientY - canvasRect.top) / canvasRect.height, 0, 1);
    pxTarget = (insideX - 0.5) * 2;
    pyTarget = (insideY - 0.5) * 2;
  }

  function onScroll() {
    if (!visible) return;
    rectDirty = true;
    if (!media.reduced()) {
      const denom = Math.max(window.innerHeight || 600, 600);
      scrollPhaseTarget = clamp(window.scrollY / denom, 0, 1) * 0.42;
    }
  }

  function onVisibilityChange() {
    pageVisible = document.visibilityState !== 'hidden';
    if (pageVisible && visible && !media.reduced()) {
      rectDirty = true;
      startLoop();
    } else {
      stopLoop();
    }
  }

  const host = canvasEl.parentElement || canvasEl;
  const resizeObserver = typeof ResizeObserver !== 'undefined'
    ? new ResizeObserver(() => resize())
    : null;
  if (resizeObserver) resizeObserver.observe(host);
  window.addEventListener('resize', resize, { passive: true });
  window.addEventListener('scroll', onScroll, { passive: true });
  window.addEventListener('pointermove', onPointerMove, { passive: true });
  document.addEventListener('visibilitychange', onVisibilityChange);

  const visObserver = typeof IntersectionObserver !== 'undefined'
    ? new IntersectionObserver(
      (entries) => {
        const entry = entries[0];
        visible = entry ? entry.isIntersecting : true;
        if (visible && pageVisible && !media.reduced()) {
          rectDirty = true;
          startLoop();
        } else {
          stopLoop();
        }
      },
      { threshold: 0 }
    )
    : null;
  if (visObserver) visObserver.observe(canvasEl);

  const unwatchReduced = media.onReducedChange(() => {
    if (media.reduced()) {
      stopLoop();
      ripples.length = 0;
      themeBlend = themeTarget;
      render(simTime);
    } else if (visible && pageVisible) {
      startLoop();
    }
  });

  resize();
  if (!media.reduced() && visible && pageVisible) {
    startLoop();
  }

  return {
    setTheme(nextTheme, opts = {}) {
      themeTarget = nextTheme === 'light' ? 1 : 0;
      // Immediate sync redraw eliminates startViewTransition snapshot tearing
      if (opts?.immediate === true || media.reduced() || !rafId) {
        themeBlend = themeTarget;
        cachedGradTheme = -1;
        render(simTime);
      }
    },
    pulse(clientX, clientY) {
      if (destroyed || media.reduced()) return;
      if (rectDirty || !canvasRect) {
        updateCachedRect();
      }
      const rect = canvasRect;
      if (!rect || rect.width <= 0 || rect.height <= 0) return;
      const lx = Number.isFinite(clientX) ? clientX - rect.left : width * 0.5;
      const ly = Number.isFinite(clientY) ? clientY - rect.top : height * 0.44;
      ripples.push({
        x: lx,
        y: ly,
        age: 0,
        duration: 1.35,
        maxRadius: Math.max(width, height) * 0.34,
      });
      if (ripples.length > 6) {
        ripples.shift();
      }
      startLoop();
    },
    resize,
    destroy() {
      if (destroyed) return;
      destroyed = true;
      stopLoop();
      resizeObserver?.disconnect();
      visObserver?.disconnect();
      window.removeEventListener('resize', resize);
      window.removeEventListener('scroll', onScroll);
      window.removeEventListener('pointermove', onPointerMove);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      unwatchReduced();
      ripples.length = 0;
      canvasRect = null;
      cachedBgGrad = null;
      cachedFeatherGrad = null;
      const releaseCanvas = (c) => {
        if (c && typeof c.width === 'number') {
          c.width = 0;
          c.height = 0;
        }
      };
      releaseCanvas(baseGlow);
      releaseCanvas(rippleCrestSprite);
      for (const map of [glows.dark, glows.light, nodeHalos.dark, nodeHalos.light]) {
        for (const key of Object.keys(map)) {
          releaseCanvas(map[key]);
          map[key] = null;
        }
      }
    },
  };
}
