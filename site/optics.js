// AstrBot-Iris Optical Material & Precision Observatory Engine
// Zero dependencies, zero external URLs, strict GPU & reduced-motion discipline.
// Progressive micro-chunked Observatory sprite baking (zero init Long Task),
// WeakMap+rectEpoch hover caching, Dock-to-Observatory optical resonance coupling,
// 3D tilted ecliptic orbit, orbital conjunction pulses, and 4-state adaptive pacing.

const VOID_TAGS = new Set([
  'AREA', 'BASE', 'BR', 'COL', 'EMBED', 'HR', 'IMG',
  'INPUT', 'LINK', 'META', 'PARAM', 'SOURCE', 'TRACK', 'WBR',
]);

const PALETTES = {
  dark: {
    indigo: [139, 150, 255], gold: [240, 189, 110], cyan: [99, 230, 240],
    ok: [61, 214, 140], warn: [245, 165, 36], err: [255, 122, 89],
    violet: [179, 146, 255], rose: [244, 114, 182], star: [232, 235, 244],
    ring: [200, 210, 255], groundTop: [8, 9, 13], groundBottom: [13, 15, 22],
  },
  light: {
    indigo: [63, 75, 216], gold: [138, 79, 16], cyan: [7, 110, 132],
    ok: [12, 110, 54], warn: [138, 79, 16], err: [176, 50, 25],
    violet: [109, 40, 217], rose: [190, 24, 93], star: [46, 56, 82],
    ring: [54, 64, 92], groundTop: [247, 246, 243], groundBottom: [236, 234, 230],
  },
};

const clamp = (v, min, max) => (v < min ? min : v > max ? max : v);
const lerp = (a, b, t) => a + (b - a) * t;
const damp = (cur, target, k, dt) => lerp(cur, target, 1 - Math.exp(-dt * k));
const rgba = (rgb, a) => `rgba(${rgb[0]}, ${rgb[1]}, ${rgb[2]}, ${a})`;
const lerpRgb = (c1, c2, t) => [
  Math.round(lerp(c1[0], c2[0], t)),
  Math.round(lerp(c1[1], c2[1], t)),
  Math.round(lerp(c1[2], c2[2], t)),
];

function getThemeName() {
  return document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
}

function scheduleIdle(fn, timeout = 300) {
  if (typeof window.requestIdleCallback === 'function') {
    const id = window.requestIdleCallback(fn, { timeout });
    return () => window.cancelIdleCallback?.(id);
  }
  const id = window.setTimeout(fn, 90);
  return () => window.clearTimeout(id);
}

const media = (() => {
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
})();

const allowSpatialMotion = () => !media.reduced() && media.fine() && window.innerWidth >= 768;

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
  scrollBound: false,
  scrollSubscribers: new Set(),

  rectEpoch: 1,
  rectCache: new WeakMap(),

  pointerX: -9999,
  pointerY: -9999,
  pointerTarget: null,
  pointerDirty: false,
  pointerRaf: 0,
  hoveredSpeculars: new Map(),
  specularHideTimers: new WeakMap(),
  specRaf: 0,
  specLastTime: 0,

  magTargets: new Map(),
  magRaf: 0,
  magLastTime: 0,

  observatoryHook: null,
  dockHoverActive: false,

  revealObserver: null,
  revealTimers: new WeakMap(),
  pauseObserver: null,
  numStates: new WeakMap(),
  activeSparkleLayers: new Set(),
  themeTransitionToken: 0,
};

function invalidateGeometryCache() {
  state.rectEpoch += 1;
}

function handleGlobalScroll() {
  invalidateGeometryCache();
  scheduleScrollUpdate();
  if (state.scrollSubscribers.size > 0) {
    state.scrollSubscribers.forEach((fn) => fn());
  }
}

function ensureGlobalScroll() {
  if (state.scrollBound || typeof window === 'undefined') return;
  state.scrollBound = true;
  window.addEventListener('scroll', handleGlobalScroll, { passive: true });
}

function getCachedRect(el) {
  const cached = state.rectCache.get(el);
  if (cached && cached.epoch === state.rectEpoch) return cached;
  const r = el.getBoundingClientRect();
  const mag = state.magTargets.get(el);
  const ox = mag ? mag.x : 0;
  const oy = mag ? mag.y : 0;
  const entry = { epoch: state.rectEpoch, left: r.left - ox, top: r.top - oy, width: r.width, height: r.height };
  state.rectCache.set(el, entry);
  return entry;
}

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
    state.scrollCurrent = damp(state.scrollCurrent, state.scrollTarget, 16, dt);
    state.scrollRaf = window.requestAnimationFrame(updateProgressBarFrame);
  }
  state.progressBar.style.transform = `scaleX(${state.scrollCurrent.toFixed(4)})`;
  state.progressBar.classList.toggle('is-active', state.scrollCurrent > 0.002);
}

function scheduleScrollUpdate() {
  const sy = window.scrollY;
  if (sy <= 0 && state.scrollCurrent <= 0.0008) {
    state.scrollTarget = 0;
    return;
  }
  if (state.maxScrollDirty) {
    state.maxScroll = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
    state.maxScrollDirty = false;
  }
  state.scrollTarget = state.maxScroll > 0 ? clamp(sy / state.maxScroll, 0, 1) : 0;
  if (!state.scrollRaf) {
    state.scrollLastTime = 0;
    state.scrollRaf = window.requestAnimationFrame(updateProgressBarFrame);
  }
}

function runSpecularLoop(now) {
  state.specRaf = 0;
  const dt = state.specLastTime ? Math.min(Math.max(0, (now - state.specLastTime) / 1000), 0.05) : 0.016;
  state.specLastTime = now;
  let keepGoing = false;
  state.hoveredSpeculars.forEach((entry, el) => {
    if (!el.isConnected) {
      state.hoveredSpeculars.delete(el);
      return;
    }
    entry.x = damp(entry.x, entry.tx, 22, dt);
    entry.y = damp(entry.y, entry.ty, 22, dt);
    if (Math.abs(entry.x - entry.tx) <= 0.35 && Math.abs(entry.y - entry.ty) <= 0.35) {
      entry.x = entry.tx;
      entry.y = entry.ty;
    } else {
      keepGoing = true;
    }
    el.style.setProperty('--mx', `${entry.x.toFixed(1)}px`);
    el.style.setProperty('--my', `${entry.y.toFixed(1)}px`);
  });
  if (keepGoing) {
    state.specRaf = window.requestAnimationFrame(runSpecularLoop);
  } else {
    state.specLastTime = 0;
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
    entry.x = damp(entry.x, entry.tx, 14, dt);
    entry.y = damp(entry.y, entry.ty, 14, dt);
    const active = Math.abs(entry.x) > 0.05 || Math.abs(entry.y) > 0.05 || Math.abs(entry.tx) > 0.05 || Math.abs(entry.ty) > 0.05;
    if (active) {
      el.classList.add('is-magnetic-active');
      el.style.transform = `translate3d(${entry.x.toFixed(2)}px, ${entry.y.toFixed(2)}px, 0)`;
      if (Math.abs(entry.x - entry.tx) > 0.05 || Math.abs(entry.y - entry.ty) > 0.05) keepGoing = true;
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

function activateSpecularSurface(el) {
  const pendingHide = state.specularHideTimers.get(el);
  if (pendingHide) {
    window.clearTimeout(pendingHide);
    state.specularHideTimers.delete(el);
  }
  if (!el.hasAttribute('data-specular-active')) el.setAttribute('data-specular-active', '1');
}

function clearSpeculars(exceptSet) {
  state.hoveredSpeculars.forEach((_, el) => {
    if (!exceptSet || !exceptSet.has(el)) {
      if (el.isConnected) {
        el.style.setProperty('--specular-opacity', '0');
        const prev = state.specularHideTimers.get(el);
        if (prev) window.clearTimeout(prev);
        const tid = window.setTimeout(() => {
          state.specularHideTimers.delete(el);
          if (el.isConnected && !state.hoveredSpeculars.has(el)) el.removeAttribute('data-specular-active');
        }, 340);
        state.specularHideTimers.set(el, tid);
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
      if (el.isConnected) el.style.setProperty('--btn-glow-o', '0');
    }
  });
  if (!state.magRaf && state.magTargets.size > 0) {
    state.magLastTime = 0;
    state.magRaf = window.requestAnimationFrame(runMagneticLoop);
  }
}

function processPointerFrame() {
  state.pointerRaf = 0;
  if (!state.pointerDirty) return;
  state.pointerDirty = false;

  if (media.reduced() || !media.fine()) {
    clearSpeculars(null);
    resetMagneticTargets(null);
    if (state.dockHoverActive) {
      state.dockHoverActive = false;
      state.observatoryHook?.setCoupling(false);
    }
    return;
  }

  const target = state.pointerTarget;
  if (!target || !target.isConnected) {
    clearSpeculars(null);
    resetMagneticTargets(null);
    if (state.dockHoverActive) {
      state.dockHoverActive = false;
      state.observatoryHook?.setCoupling(false);
    }
    return;
  }

  // Phase 1: read cached geometry
  const specReads = [];
  let cur = target.closest?.('[data-specular]') || null;
  let depth = 0;
  while (cur && depth < 2) {
    const rect = getCachedRect(cur);
    if (rect.width > 0 && rect.height > 0) {
      specReads.push({ el: cur, depth, lx: state.pointerX - rect.left, ly: state.pointerY - rect.top });
    }
    cur = cur.parentElement?.closest?.('[data-specular]') || null;
    depth += 1;
  }

  let magRead = null;
  if (allowSpatialMotion()) {
    const magEl = target.closest?.('[data-magnetic]') || null;
    if (magEl && !magEl.disabled) {
      const rect = getCachedRect(magEl);
      if (rect.width > 0 && rect.height > 0) {
        const lx = state.pointerX - rect.left;
        const ly = state.pointerY - rect.top;
        const customPull = parseFloat(magEl.getAttribute('data-magnetic-max') || '');
        const maxPx = Number.isFinite(customPull) ? clamp(customPull, 1, 6) : 5;
        magRead = {
          el: magEl, lx, ly,
          tx: clamp((lx / rect.width - 0.5) * 2, -1, 1) * maxPx,
          ty: clamp((ly / rect.height - 0.5) * 2, -1, 1) * Math.min(maxPx, 4.5),
        };
      }
    }
  }

  // Hero Dock & CTA optical coupling to Observatory
  const coupledEl = target.closest?.('.dock-tile, .hero-actions [data-magnetic]') || null;
  if (coupledEl) {
    state.dockHoverActive = true;
    const tone = coupledEl.getAttribute('data-tone') || (coupledEl.classList.contains('btn-primary') ? 'gold' : 'indigo');
    state.observatoryHook?.setCoupling(true, tone);
  } else if (state.dockHoverActive) {
    state.dockHoverActive = false;
    state.observatoryHook?.setCoupling(false);
  }

  // Phase 2: write styles
  const activeSpeculars = new Set();
  let needsSpecLerp = false;
  for (let i = 0; i < specReads.length; i += 1) {
    const item = specReads[i];
    activeSpeculars.add(item.el);
    activateSpecularSurface(item.el);
    let entry = state.hoveredSpeculars.get(item.el);
    if (!entry) {
      entry = { x: item.lx, y: item.ly, tx: item.lx, ty: item.ly };
      state.hoveredSpeculars.set(item.el, entry);
      item.el.style.setProperty('--mx', `${item.lx.toFixed(1)}px`);
      item.el.style.setProperty('--my', `${item.ly.toFixed(1)}px`);
    } else {
      entry.tx = item.lx;
      entry.ty = item.ly;
      if (Math.abs(entry.x - entry.tx) > 0.35 || Math.abs(entry.y - entry.ty) > 0.35) needsSpecLerp = true;
    }
    item.el.style.setProperty('--specular-opacity', item.depth === 0 ? '1' : '0.72');
  }
  clearSpeculars(activeSpeculars);
  if (needsSpecLerp && !state.specRaf && state.hoveredSpeculars.size > 0) {
    state.specLastTime = 0;
    state.specRaf = window.requestAnimationFrame(runSpecularLoop);
  }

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
  if (!state.pointerRaf) state.pointerRaf = window.requestAnimationFrame(processPointerFrame);
}

function handlePointerLeave() {
  state.pointerX = -9999;
  state.pointerY = -9999;
  state.pointerTarget = null;
  clearSpeculars(null);
  resetMagneticTargets(null);
  if (state.dockHoverActive) {
    state.dockHoverActive = false;
    state.observatoryHook?.setCoupling(false);
  }
}

function revealElement(el, immediate = false) {
  if (!el || el.classList.contains('is-revealed')) return;
  const rawDelay = parseFloat(el.getAttribute('data-reveal-delay') || '0');
  const delayMs = immediate || media.reduced() ? 0 : clamp(Number.isFinite(rawDelay) ? rawDelay : 0, 0, 600);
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
    if (ev.target === el && (ev.propertyName === 'opacity' || ev.propertyName === 'transform')) cleanup();
  };
  el.addEventListener('transitionend', onEnd);
  state.revealTimers.set(el, window.setTimeout(cleanup, delayMs + 600));
  window.requestAnimationFrame(() => el.classList.add('is-revealed'));
}

function ensureRevealObserver() {
  if (state.revealObserver || typeof IntersectionObserver === 'undefined') return;
  state.revealObserver = new IntersectionObserver(
    (entries) => {
      for (let i = 0; i < entries.length; i += 1) {
        if (entries[i].isIntersecting) {
          revealElement(entries[i].target, false);
          state.revealObserver?.unobserve(entries[i].target);
        }
      }
    },
    { threshold: 0, rootMargin: '0px 0px -6% 0px' }
  );
}

// ---------------- Exported API: bindSpecular / refreshOptics / initOptics ----------------

export function bindSpecular(el) {
  if (!el || el.nodeType !== 1 || el.dataset.opticsSheen === '1' || VOID_TAGS.has(el.tagName)) return;
  el.dataset.opticsSheen = '1';
  const sheen = document.createElement('span');
  sheen.className = 'optics-specular-sheen';
  sheen.setAttribute('aria-hidden', 'true');
  el.insertBefore(sheen, el.firstChild);
}

function collectMatches(root, selector) {
  const scope = root && typeof root.querySelectorAll === 'function' ? root : document;
  const nodes = [];
  if (scope !== document && typeof scope.matches === 'function' && scope.matches(selector)) nodes.push(scope);
  scope.querySelectorAll(selector).forEach((el) => nodes.push(el));
  return nodes;
}

function ensurePauseObserver(root = document) {
  if (typeof IntersectionObserver === 'undefined') return;
  if (!state.pauseObserver) {
    state.pauseObserver = new IntersectionObserver(
      (entries) => {
        for (let i = 0; i < entries.length; i += 1) {
          entries[i].target.toggleAttribute('data-optics-paused', !entries[i].isIntersecting);
        }
      },
      { threshold: 0, rootMargin: '120px 0px' }
    );
  }
  const targets = collectMatches(root, '[data-optics-pause-scope]');
  for (let i = 0; i < targets.length; i += 1) {
    if (targets[i].dataset.opticsPauseBound === '1') continue;
    targets[i].dataset.opticsPauseBound = '1';
    state.pauseObserver.observe(targets[i]);
  }
}

export function refreshOptics(root = document) {
  if (typeof document === 'undefined') return;
  ensureRevealObserver();
  const reduced = media.reduced();
  const revealNodes = collectMatches(root, '[data-reveal]');
  for (let i = 0; i < revealNodes.length; i += 1) {
    const el = revealNodes[i];
    if (el.classList.contains('is-revealed')) continue;
    if (reduced || !state.revealObserver) {
      el.dataset.opticsRevealBound = '1';
      revealElement(el, true);
      state.revealObserver?.unobserve(el);
    } else if (el.dataset.opticsRevealBound !== '1') {
      el.dataset.opticsRevealBound = '1';
      state.revealObserver.observe(el);
    }
  }
  const specNodes = collectMatches(root, '[data-specular]');
  for (let i = 0; i < specNodes.length; i += 1) bindSpecular(specNodes[i]);
  if (root === document) {
    state.maxScrollDirty = true;
    invalidateGeometryCache();
    if (window.scrollY > 0) scheduleScrollUpdate();
  }
  ensurePauseObserver(root);
}

export function initOptics() {
  if (typeof window === 'undefined' || typeof document === 'undefined') return;
  document.documentElement.classList.add('optics-ready');
  if (!state.initialized) {
    state.initialized = true;
    let bar = document.querySelector('.optics-progress-bar');
    if (!bar) {
      bar = document.createElement('div');
      bar.className = 'optics-progress-bar';
      bar.setAttribute('aria-hidden', 'true');
      document.body.insertBefore(bar, document.body.firstChild);
    }
    state.progressBar = bar;
    ensureGlobalScroll();
    window.addEventListener('resize', () => {
      state.maxScrollDirty = true;
      invalidateGeometryCache();
      scheduleScrollUpdate();
    }, { passive: true });
    if (typeof ResizeObserver !== 'undefined') {
      const ro = new ResizeObserver((entries) => {
        const boxH = entries[0]?.borderBoxSize?.[0]?.blockSize ?? entries[0]?.contentRect?.height;
        if (Number.isFinite(boxH) && boxH > 0) {
          state.maxScroll = Math.max(0, boxH - window.innerHeight);
          state.maxScrollDirty = false;
          if (window.scrollY > 0) scheduleScrollUpdate();
        } else {
          state.maxScrollDirty = true;
        }
        invalidateGeometryCache();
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
      if (state.themeTransitionToken === token) document.documentElement.classList.remove('optics-no-transitions');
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

  const maxRadius = Math.hypot(Math.max(cx, window.innerWidth - cx), Math.max(cy, window.innerHeight - cy));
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
  const safetyTimer = window.setTimeout(() => releaseTransitionsIfCurrent(myToken), 900);
  vt.ready.then(() => {
    if (state.themeTransitionToken !== myToken) return;
    root.animate(
      {
        clipPath: [
          `circle(0px at ${cx.toFixed(1)}px ${cy.toFixed(1)}px)`,
          `circle(${Math.ceil(maxRadius)}px at ${cx.toFixed(1)}px ${cy.toFixed(1)}px)`,
        ],
      },
      { duration: 500, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', pseudoElement: '::view-transition-new(root)' }
    );
  }).catch(() => {});
  vt.finished.catch(() => {}).finally(() => {
    window.clearTimeout(safetyTimer);
    releaseTransitionsIfCurrent(myToken);
  });
}

// ---------------- Exported API: animateNumber ----------------

let numTokenSeq = 0;

function settleNumberSlot(el, finalText, expectedToken) {
  const cur = state.numStates.get(el);
  if (cur && cur.token !== expectedToken) return;
  if (cur) {
    if (cur.cleanupTimer) window.clearTimeout(cur.cleanupTimer);
    cur.anims.forEach((a) => { try { a.cancel(); } catch { /* ignore */ } });
    state.numStates.delete(el);
  }
  el.classList.remove('optics-num-slot');
  el.textContent = finalText;
}

export function animateNumber(el, nextText) {
  if (!el) return;
  const target = String(nextText ?? '');
  const prevState = state.numStates.get(el);
  const prev = prevState ? prevState.target : (el.textContent ?? '');
  if (prevState) settleNumberSlot(el, prev, prevState.token);
  if (prev === target || media.reduced() || typeof el.animate !== 'function' || prev.trim().length === 0 || !el.getClientRects().length) {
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
  el.append(outSpan, inSpan);

  const outAnim = outSpan.animate(
    [{ opacity: 0.9, transform: 'translate3d(0,0%,0)' }, { opacity: 0, transform: 'translate3d(0,-100%,0)' }],
    { duration: 170, easing: 'cubic-bezier(0.2,0,0,1)', fill: 'forwards' }
  );
  const inAnim = inSpan.animate(
    [{ opacity: 0.15, transform: 'translate3d(0,100%,0)' }, { opacity: 1, transform: 'translate3d(0,0%,0)' }],
    { duration: 230, easing: 'cubic-bezier(0.22,1,0.36,1)', fill: 'forwards' }
  );
  const cleanupTimer = window.setTimeout(() => settleNumberSlot(el, target, token), 300);
  state.numStates.set(el, { anims: [outAnim, inAnim], target, token, cleanupTimer });
  inAnim.finished?.catch(() => {})?.finally(() => settleNumberSlot(el, target, token));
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

  const ring = document.createElement('span');
  ring.className = 'optics-sparkle-ring';
  ring.style.width = '18px';
  ring.style.height = '18px';
  ring.style.color = rgba(baseRgb, themeName === 'dark' ? 0.65 : 0.42);
  ring.style.transform = `translate3d(${(cx - 9).toFixed(1)}px,${(cy - 9).toFixed(1)}px,0) scale(0.4)`;
  layer.appendChild(ring);
  ring.animate?.(
    [
      { opacity: 0.8, transform: `translate3d(${(cx - 9).toFixed(1)}px,${(cy - 9).toFixed(1)}px,0) scale(0.45)` },
      { opacity: 0, transform: `translate3d(${(cx - 9).toFixed(1)}px,${(cy - 9).toFixed(1)}px,0) scale(3.2)` },
    ],
    { duration: 420, easing: 'cubic-bezier(0.22,1,0.36,1)', fill: 'forwards' }
  );

  for (let i = 0; i < 10; i += 1) {
    const isDust = i % 3 === 2;
    const angle = (Math.PI * 2 * i) / 10 + (Math.random() - 0.5) * 0.38;
    const dist = isDust ? 22 + Math.random() * 24 : 30 + Math.random() * 28;
    const dx = Math.cos(angle) * dist;
    const dy = Math.sin(angle) * dist - (4 + Math.random() * 6);
    const size = isDust ? 3.5 + Math.random() * 2 : 8.5 + Math.random() * 4.5;
    const color = i % 4 === 0 ? whiteRgb : i % 3 === 1 ? accentRgb : baseRgb;

    const p = document.createElement('span');
    p.className = isDust ? 'optics-sparkle is-dust' : 'optics-sparkle';
    p.style.width = `${size.toFixed(1)}px`;
    p.style.height = `${size.toFixed(1)}px`;
    p.style.background = rgba(color, isDust ? 0.92 : 0.96);
    p.style.boxShadow = `0 0 ${isDust ? 5 : 9}px ${rgba(color, themeName === 'dark' ? 0.6 : 0.28)}`;
    p.style.transform = `translate3d(${(cx - size * 0.5).toFixed(1)}px,${(cy - size * 0.5).toFixed(1)}px,0) scale(0.2)`;
    layer.appendChild(p);

    const rot0 = Math.round(Math.random() * 35);
    const rot1 = rot0 + (i % 2 === 0 ? 55 : -55);
    p.animate?.(
      [
        { opacity: 0, transform: `translate3d(${(cx - size * 0.5).toFixed(1)}px,${(cy - size * 0.5).toFixed(1)}px,0) scale(0.25) rotate(${rot0}deg)` },
        { opacity: 1, offset: 0.22, transform: `translate3d(${(cx + dx * 0.44 - size * 0.5).toFixed(1)}px,${(cy + dy * 0.44 - size * 0.5).toFixed(1)}px,0) scale(1.06) rotate(${Math.round((rot0 + rot1) * 0.4)}deg)` },
        { opacity: 0, transform: `translate3d(${(cx + dx - size * 0.5).toFixed(1)}px,${(cy + dy - size * 0.5).toFixed(1)}px,0) scale(0.1) rotate(${rot1}deg)` },
      ],
      { duration: 440 + Math.round(Math.random() * 90), delay: Math.round(Math.random() * 50), easing: 'cubic-bezier(0.22,1,0.36,1)', fill: 'forwards' }
    );
  }

  window.setTimeout(() => {
    state.activeSparkleLayers.delete(layer);
    if (layer.parentNode) layer.remove();
  }, 620);
}

// ---------------- Observatory Offscreen Sprite Builders ----------------

function createSeededRandom(seed) {
  let s = seed >>> 0;
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0;
    return s / 4294967296;
  };
}

function makeOffscreen(w, h) {
  const c = document.createElement('canvas');
  c.width = w;
  c.height = h;
  return c;
}

function releaseCanvas(c) {
  if (c && typeof c.width === 'number') {
    c.width = 0;
    c.height = 0;
  }
}

function makeGlowSprite(size = 128) {
  const off = makeOffscreen(size, size);
  const g = off.getContext('2d');
  if (!g) return null;
  const h = size * 0.5;
  const grad = g.createRadialGradient(h, h, 0, h, h, h);
  grad.addColorStop(0, 'rgba(255,255,255,1)');
  grad.addColorStop(0.26, 'rgba(255,255,255,0.54)');
  grad.addColorStop(0.6, 'rgba(255,255,255,0.13)');
  grad.addColorStop(1, 'rgba(255,255,255,0)');
  g.fillStyle = grad;
  g.fillRect(0, 0, size, size);
  return off;
}

function tintGlow(sprite, rgb, alpha) {
  if (!sprite) return null;
  const c = makeOffscreen(sprite.width, sprite.height);
  const t = c.getContext('2d');
  if (!t) return null;
  t.drawImage(sprite, 0, 0);
  t.globalCompositeOperation = 'source-in';
  t.fillStyle = rgba(rgb, alpha);
  t.fillRect(0, 0, c.width, c.height);
  return c;
}

function makeStarFlareSprite(rgb, isLight, size = 96) {
  const off = makeOffscreen(size, size);
  const s = off.getContext('2d');
  if (!s) return null;
  const h = size * 0.5;
  const core = isLight ? rgb : [255, 255, 255];

  const halo = s.createRadialGradient(h, h, 0, h, h, h * 0.82);
  halo.addColorStop(0, rgba(core, isLight ? 0.52 : 0.74));
  halo.addColorStop(0.2, rgba(rgb, isLight ? 0.34 : 0.48));
  halo.addColorStop(0.54, rgba(rgb, isLight ? 0.08 : 0.14));
  halo.addColorStop(1, rgba(rgb, 0));
  s.fillStyle = halo;
  s.fillRect(0, 0, size, size);

  const sa = isLight ? 0.58 : 0.88;
  const hGrad = s.createLinearGradient(0, h, size, h);
  hGrad.addColorStop(0, rgba(rgb, 0));
  hGrad.addColorStop(0.35, rgba(rgb, sa * 0.45));
  hGrad.addColorStop(0.5, rgba(core, sa));
  hGrad.addColorStop(0.65, rgba(rgb, sa * 0.45));
  hGrad.addColorStop(1, rgba(rgb, 0));
  s.fillStyle = hGrad;
  s.beginPath();
  s.moveTo(size * 0.06, h);
  s.quadraticCurveTo(h, h - 1.8, size * 0.94, h);
  s.quadraticCurveTo(h, h + 1.8, size * 0.06, h);
  s.fill();

  const vGrad = s.createLinearGradient(h, 0, h, size);
  vGrad.addColorStop(0, rgba(rgb, 0));
  vGrad.addColorStop(0.35, rgba(rgb, sa * 0.45));
  vGrad.addColorStop(0.5, rgba(core, sa));
  vGrad.addColorStop(0.65, rgba(rgb, sa * 0.45));
  vGrad.addColorStop(1, rgba(rgb, 0));
  s.fillStyle = vGrad;
  s.beginPath();
  s.moveTo(h, size * 0.06);
  s.quadraticCurveTo(h - 1.8, h, h, size * 0.94);
  s.quadraticCurveTo(h + 1.8, h, h, size * 0.06);
  s.fill();

  s.save();
  s.translate(h, h);
  s.rotate(Math.PI * 0.25);
  s.scale(0.46, 0.46);
  s.globalAlpha = isLight ? 0.34 : 0.46;
  s.fillStyle = hGrad;
  s.fillRect(-h, -1.1, size, 2.2);
  s.fillStyle = vGrad;
  s.fillRect(-1.1, -h, 2.2, size);
  s.restore();

  s.beginPath();
  s.arc(h, h, 2.1, 0, Math.PI * 2);
  s.fillStyle = rgba(core, isLight ? 0.92 : 0.98);
  s.fill();
  return off;
}

function makeDustSprite(rgb, isLight, size = 20) {
  const off = makeOffscreen(size, size);
  const d = off.getContext('2d');
  if (!d) return null;
  const h = size * 0.5;
  const g = d.createRadialGradient(h, h, 0, h, h, h);
  g.addColorStop(0, rgba(isLight ? rgb : [255, 255, 255], isLight ? 0.85 : 0.96));
  g.addColorStop(0.34, rgba(rgb, isLight ? 0.55 : 0.72));
  g.addColorStop(0.7, rgba(rgb, isLight ? 0.12 : 0.18));
  g.addColorStop(1, rgba(rgb, 0));
  d.fillStyle = g;
  d.fillRect(0, 0, size, size);
  return off;
}

function makeRingCrestSprite(pal, isLight, size = 160) {
  const off = makeOffscreen(size, size);
  const r = off.getContext('2d');
  if (!r) return null;
  const h = size * 0.5;
  const grad = r.createRadialGradient(h, h, h * 0.62, h, h, h);
  grad.addColorStop(0, rgba(pal.indigo, 0));
  grad.addColorStop(0.34, rgba(pal.gold, isLight ? 0.24 : 0.30));
  grad.addColorStop(0.58, rgba(pal.cyan, isLight ? 0.30 : 0.44));
  grad.addColorStop(0.80, rgba(pal.indigo, isLight ? 0.28 : 0.38));
  grad.addColorStop(1, rgba(pal.indigo, 0));
  r.fillStyle = grad;
  r.fillRect(0, 0, size, size);
  return off;
}

function makeLensBloomSprite(pal, isLight, size = 160) {
  const off = makeOffscreen(size, size);
  const l = off.getContext('2d');
  if (!l) return null;
  const h = size * 0.5;
  const g = l.createRadialGradient(h, h, 0, h, h, h);
  if (isLight) {
    g.addColorStop(0, 'rgba(255,255,255,0.42)');
    g.addColorStop(0.28, rgba(pal.indigo, 0.10));
    g.addColorStop(0.58, rgba(pal.gold, 0.055));
    g.addColorStop(1, rgba(pal.indigo, 0));
  } else {
    g.addColorStop(0, rgba(pal.cyan, 0.18));
    g.addColorStop(0.32, rgba(pal.indigo, 0.13));
    g.addColorStop(0.66, rgba(pal.gold, 0.045));
    g.addColorStop(1, rgba(pal.indigo, 0));
  }
  l.fillStyle = g;
  l.fillRect(0, 0, size, size);
  return off;
}

function makeDialSprite(radius, dpr, pal, isLight, includeLabels) {
  const pad = includeLabels ? 34 : 18;
  const logical = Math.ceil((radius + pad) * 2);
  const off = makeOffscreen(Math.ceil(logical * dpr), Math.ceil(logical * dpr));
  const d = off.getContext('2d');
  if (!d) return null;
  d.setTransform(dpr, 0, 0, dpr, 0, 0);
  const c = logical * 0.5;

  d.beginPath();
  for (let i = 1; i < 144; i += 2) {
    const a = (i / 144) * Math.PI * 2;
    const cos = Math.cos(a);
    const sin = Math.sin(a);
    d.moveTo(c + cos * (radius - 2.4), c + sin * (radius - 2.4));
    d.lineTo(c + cos * (radius + 0.8), c + sin * (radius + 0.8));
  }
  d.strokeStyle = rgba(pal.ring, isLight ? 0.11 : 0.10);
  d.lineWidth = 0.65;
  d.stroke();

  d.beginPath();
  for (let i = 0; i < 72; i += 1) {
    const a = (i / 72) * Math.PI * 2;
    const len = i % 18 === 0 ? 14 : i % 6 === 0 ? 8.5 : 4;
    const cos = Math.cos(a);
    const sin = Math.sin(a);
    d.moveTo(c + cos * (radius - len), c + sin * (radius - len));
    d.lineTo(c + cos * (radius + 2), c + sin * (radius + 2));
  }
  d.strokeStyle = rgba(pal.ring, isLight ? 0.32 : 0.24);
  d.lineWidth = 0.95;
  d.stroke();

  const cardinals = [
    { deg: '000°', a: -Math.PI * 0.5, col: pal.indigo },
    { deg: '090°', a: 0, col: pal.cyan },
    { deg: '180°', a: Math.PI * 0.5, col: pal.gold },
    { deg: '270°', a: Math.PI, col: pal.cyan },
  ];
  for (let i = 0; i < cardinals.length; i += 1) {
    const item = cardinals[i];
    d.beginPath();
    d.arc(c + Math.cos(item.a) * (radius + 5.5), c + Math.sin(item.a) * (radius + 5.5), 1.8, 0, Math.PI * 2);
    d.fillStyle = rgba(item.col, isLight ? 0.72 : 0.80);
    d.fill();
  }
  if (includeLabels) {
    d.font = '600 9.5px "Cascadia Code", "JetBrains Mono", ui-monospace, monospace';
    d.fillStyle = rgba(pal.ring, isLight ? 0.48 : 0.34);
    d.textAlign = 'center';
    d.textBaseline = 'middle';
    for (let i = 0; i < cardinals.length; i += 1) {
      const item = cardinals[i];
      d.fillText(item.deg, c + Math.cos(item.a) * (radius + 21), c + Math.sin(item.a) * (radius + 21));
    }
  }
  return { canvas: off, logical };
}

function makeApertureSprite(radius, dpr, pal, isLight) {
  const pad = 16;
  const logical = Math.ceil((radius + pad) * 2);
  const off = makeOffscreen(Math.ceil(logical * dpr), Math.ceil(logical * dpr));
  const a = off.getContext('2d');
  if (!a) return null;
  a.setTransform(dpr, 0, 0, dpr, 0, 0);
  const c = logical * 0.5;
  const innerR = radius * 0.76;

  a.beginPath();
  a.setLineDash([2, 7]);
  a.arc(c, c, innerR, 0, Math.PI * 2);
  a.strokeStyle = rgba(pal.ring, isLight ? 0.20 : 0.16);
  a.lineWidth = 0.85;
  a.stroke();
  a.setLineDash([]);

  a.beginPath();
  for (let i = 0; i < 36; i += 1) {
    const ang = (i / 36) * Math.PI * 2;
    const len = i % 6 === 0 ? 6.5 : 3.2;
    const cos = Math.cos(ang);
    const sin = Math.sin(ang);
    a.moveTo(c + cos * (innerR - len), c + sin * (innerR - len));
    a.lineTo(c + cos * (innerR + 1), c + sin * (innerR + 1));
  }
  a.strokeStyle = rgba(pal.ring, isLight ? 0.22 : 0.18);
  a.lineWidth = 0.75;
  a.stroke();

  const bOut = radius * 0.54;
  const bIn = radius * 0.28;
  for (let i = 0; i < 6; i += 1) {
    const a0 = (i / 6) * Math.PI * 2;
    const a1 = a0 + 0.68;
    a.beginPath();
    a.moveTo(c + Math.cos(a0) * bOut, c + Math.sin(a0) * bOut);
    a.quadraticCurveTo(
      c + Math.cos(a0 + 0.34) * ((bOut + bIn) * 0.45),
      c + Math.sin(a0 + 0.34) * ((bOut + bIn) * 0.45),
      c + Math.cos(a1) * bIn,
      c + Math.sin(a1) * bIn
    );
    a.strokeStyle = rgba(i % 2 === 0 ? pal.indigo : pal.gold, isLight ? 0.20 : 0.17);
    a.lineWidth = 0.9;
    a.stroke();
  }

  a.beginPath();
  a.arc(c, c, Math.max(5, bIn * 0.72), 0, Math.PI * 2);
  a.strokeStyle = rgba(pal.cyan, isLight ? 0.26 : 0.24);
  a.setLineDash([3, 4]);
  a.lineWidth = 0.9;
  a.stroke();
  a.setLineDash([]);
  return { canvas: off, logical };
}

// ---------------- Exported API: mountObservatory ----------------

export function mountObservatory(canvasEl, initialTheme = 'dark') {
  const noop = { setTheme() {}, pulse() {}, resize() {}, destroy() {} };
  if (!canvasEl || typeof canvasEl.getContext !== 'function') return noop;
  let ctx = null;
  try { ctx = canvasEl.getContext('2d', { alpha: true }); } catch { return noop; }
  if (!ctx) return noop;

  let destroyed = false;
  let visible = true;
  let pageVisible = document.visibilityState !== 'hidden';
  let rafId = 0;
  let lastTime = 0;
  let lastDrawTime = 0;
  let lastInteractTime = performance.now();
  let lastScrollTime = 0;
  let scrollResumeTimer = 0;
  let scrollPaused = false;
  let simTime = 0;
  let drawMsEma = 2.0;
  let frameCount = 0;
  // 4-stage progressive micro-chunked baking (eliminates 100ms init Long Task):
  // 0: skeleton rings+ecliptic (<2ms) -> 1: aurora glows -> 2: star flares+dust+staticLayer -> 3: dial+aperture
  let bakeStage = 0;
  let sized = false;
  let anchorDirty = true;
  let cancelIdleWarm = null;

  let width = 1280;
  let height = 720;
  let dpr = 1;
  let hostDocLeft = 0;
  let hostDocTop = 0;

  let themeTarget = initialTheme === 'light' ? 1 : 0;
  let themeBlend = themeTarget;

  let staticLayer = null;
  let staticLayerTheme = -1;
  let staticLayerW = -1;
  let staticLayerH = -1;

  const AURORA_W = 360;
  const AURORA_H = 210;
  let auroraCanvas = null;
  let auroraCtx = null;

  let cachedBgGrad = null;
  let cachedFeatherGrad = null;
  let cachedGradTheme = -1;
  let cachedGradH = -1;

  // Lazily baked sprites (zero synchronous offscreen canvas work inside mountObservatory)
  let baseGlow = null;
  const glowPacks = { dark: null, light: null };
  const starPacks = { dark: null, light: null };
  const dials = { dark: null, light: null };
  const apertures = { dark: null, light: null };
  const crests = { dark: null, light: null };
  const blooms = { dark: null, light: null };

  function ensureGlowPack(key) {
    if (glowPacks[key]) return glowPacks[key];
    if (!baseGlow) baseGlow = makeGlowSprite(128);
    if (!auroraCanvas) {
      auroraCanvas = makeOffscreen(AURORA_W, AURORA_H);
      auroraCtx = auroraCanvas.getContext('2d');
    }
    const isLight = key === 'light';
    const pal = PALETTES[key];
    glowPacks[key] = isLight
      ? {
          indigo: tintGlow(baseGlow, pal.indigo, 0.068),
          gold: tintGlow(baseGlow, pal.gold, 0.056),
          cyan: tintGlow(baseGlow, pal.cyan, 0.052),
          violet: tintGlow(baseGlow, [255, 255, 255], 0.56),
        }
      : {
          indigo: tintGlow(baseGlow, pal.indigo, 0.28),
          gold: tintGlow(baseGlow, pal.gold, 0.21),
          cyan: tintGlow(baseGlow, pal.cyan, 0.18),
          violet: tintGlow(baseGlow, pal.violet, 0.13),
        };
    return glowPacks[key];
  }

  function ensureStarPack(key) {
    if (starPacks[key]) return starPacks[key];
    const isLight = key === 'light';
    const pal = PALETTES[key];
    starPacks[key] = {
      flares: {
        indigo: makeStarFlareSprite(pal.indigo, isLight, 96),
        gold: makeStarFlareSprite(pal.gold, isLight, 96),
        cyan: makeStarFlareSprite(pal.cyan, isLight, 96),
      },
      dust: {
        indigo: makeDustSprite(pal.indigo, isLight, 20),
        gold: makeDustSprite(pal.gold, isLight, 20),
        cyan: makeDustSprite(pal.cyan, isLight, 20),
        star: makeDustSprite(pal.star, isLight, 20),
      },
    };
    return starPacks[key];
  }

  function ensureRotatables(key) {
    if (dials[key] && apertures[key]) return;
    const isLight = key === 'light';
    const minDim = Math.min(width, height);
    if (!dials[key]) dials[key] = makeDialSprite(minDim * 0.54 * 1.03, dpr, PALETTES[key], isLight, width >= 900);
    if (!apertures[key]) apertures[key] = makeApertureSprite(minDim * 0.23, dpr, PALETTES[key], isLight);
  }

  function ensureCrest(key) {
    if (!crests[key]) crests[key] = makeRingCrestSprite(PALETTES[key], key === 'light', 160);
    return crests[key];
  }

  function ensureBloom(key) {
    if (!blooms[key]) blooms[key] = makeLensBloomSprite(PALETTES[key], key === 'light', 160);
    return blooms[key];
  }

  // Smoothly damped state + Dock optical coupling
  let pxTarget = 0, pyTarget = 0, px = 0, py = 0;
  let cursorX = 0, cursorY = 0, cursorTargetX = 0, cursorTargetY = 0;
  let cursorEnergy = 0, cursorEnergyTarget = 0;
  let scrollPhaseTarget = 0, scrollPhase = 0;
  let dockResonance = 0, dockResonanceTarget = 0, dockTone = 'indigo';

  const ripples = [];
  const rand = createSeededRandom(20260419);
  const dust = Array.from({ length: 64 }, (_, i) => {
    const isNear = i < 8;
    return {
      x: rand(), y: rand() * 0.90,
      r: isNear ? 2.1 + rand() * 1.4 : 0.75 + rand() * 1.25,
      baseAlpha: isNear ? 0.24 + rand() * 0.28 : 0.16 + rand() * 0.34,
      phase: rand() * Math.PI * 2, speed: 0.32 + rand() * 0.78,
      depth: isNear ? 0.85 + rand() * 0.35 : 0.25 + rand() * 0.6,
      tone: rand() > 0.74 ? 'gold' : rand() > 0.44 ? 'indigo' : rand() > 0.22 ? 'cyan' : 'star',
      isNear,
    };
  });

  const orbitals = [
    { ringIdx: 0, angle: 0.35, speed: 0.044, size: 3.1, tone: 'indigo', trail: 0.50 },
    { ringIdx: 0, angle: 3.55, speed: 0.044, size: 2.3, tone: 'cyan', trail: 0.36 },
    { ringIdx: 1, angle: 1.85, speed: -0.029, size: 3.5, tone: 'gold', trail: 0.58 },
    { ringIdx: 1, angle: 5.05, speed: -0.029, size: 2.2, tone: 'indigo', trail: 0.34 },
    { ringIdx: 2, angle: 2.65, speed: 0.020, size: 3.0, tone: 'cyan', trail: 0.46 },
    { ringIdx: 3, angle: 0.95, speed: -0.015, size: 2.8, tone: 'gold', trail: 0.40 },
  ];
  const eclipticStar = { angle: 0.72, speed: 0.036, trail: 0.62 };

  // Quantized palette & pre-built stroke strings (zero per-frame GC)
  let cachedPalTheme = -1;
  let cachedPal = null;
  function getPalette() {
    if (cachedPal && Math.abs(cachedPalTheme - themeBlend) < 0.008) return cachedPal;
    const t = themeBlend;
    const d = PALETTES.dark;
    const l = PALETTES.light;
    const pal = {
      indigo: lerpRgb(d.indigo, l.indigo, t), gold: lerpRgb(d.gold, l.gold, t),
      cyan: lerpRgb(d.cyan, l.cyan, t), violet: lerpRgb(d.violet, l.violet, t),
      star: lerpRgb(d.star, l.star, t), ring: lerpRgb(d.ring, l.ring, t),
      groundTop: lerpRgb(d.groundTop, l.groundTop, t), groundBottom: lerpRgb(d.groundBottom, l.groundBottom, t),
    };
    pal.strRingBase = rgba(pal.ring, lerp(0.11, 0.13, t));
    pal.strRingPrimary = rgba(pal.ring, lerp(0.15, 0.18, t));
    pal.strArcIndigo = rgba(pal.indigo, lerp(0.52, 0.44, t));
    pal.strArcGold = rgba(pal.gold, lerp(0.46, 0.38, t));
    pal.strArcCyan = rgba(pal.cyan, lerp(0.36, 0.30, t));
    pal.strTipIndigo = rgba(pal.indigo, lerp(0.92, 0.80, t));
    pal.strTipGold = rgba(pal.gold, lerp(0.90, 0.76, t));
    pal.strEclipticFront = rgba(pal.indigo, lerp(0.28, 0.28, t));
    pal.strEclipticBack = rgba(pal.ring, lerp(0.13, 0.16, t));
    pal.strEclipticArc = rgba(pal.gold, lerp(0.58, 0.46, t));
    pal.strLensArc = rgba(pal.cyan, lerp(0.56, 0.44, t));
    pal.strDockMap = {
      indigo: rgba(pal.indigo, lerp(0.62, 0.48, t)),
      gold: rgba(pal.gold, lerp(0.62, 0.48, t)),
      cyan: rgba(pal.cyan, lerp(0.62, 0.48, t)),
      ok: rgba(lerpRgb(d.ok, l.ok, t), lerp(0.56, 0.44, t)),
      violet: rgba(pal.violet, lerp(0.58, 0.44, t)),
    };
    pal.strConstellation = [
      rgba(pal.indigo, lerp(0.06, 0.05, t)),
      rgba(pal.indigo, lerp(0.12, 0.09, t)),
      rgba(pal.indigo, lerp(0.20, 0.15, t)),
      rgba(pal.cyan, lerp(0.24, 0.18, t)),
    ];
    pal.strTrails = {
      indigo: [0.05, 0.13, 0.25, 0.42].map((a) => rgba(pal.indigo, a * lerp(1, 0.78, t))),
      gold: [0.05, 0.13, 0.25, 0.42].map((a) => rgba(pal.gold, a * lerp(1, 0.78, t))),
      cyan: [0.05, 0.13, 0.25, 0.42].map((a) => rgba(pal.cyan, a * lerp(1, 0.78, t))),
    };
    pal.strRippleA = rgba(pal.indigo, lerp(0.58, 0.44, t));
    pal.strRippleB = rgba(pal.gold, lerp(0.38, 0.28, t));
    pal.strRippleC = rgba(pal.cyan, lerp(0.26, 0.20, t));
    cachedPal = pal;
    cachedPalTheme = t;
    return pal;
  }

  function ensureLinearGradients(pal) {
    if (cachedBgGrad && cachedFeatherGrad && cachedGradH === height && Math.abs(cachedGradTheme - themeBlend) < 0.015) return;
    const isLight = themeBlend;
    const bg = ctx.createLinearGradient(0, 0, 0, height);
    bg.addColorStop(0, rgba(pal.groundTop, lerp(0.48, 0.56, isLight)));
    bg.addColorStop(0.55, rgba(pal.groundBottom, lerp(0.16, 0.14, isLight)));
    bg.addColorStop(1, rgba(pal.groundBottom, lerp(0.92, 0.90, isLight)));
    cachedBgGrad = bg;

    const feather = ctx.createLinearGradient(0, height * 0.68, 0, height);
    feather.addColorStop(0, rgba(pal.groundBottom, 0));
    feather.addColorStop(1, rgba(pal.groundBottom, 0.97));
    cachedFeatherGrad = feather;
    cachedGradH = height;
    cachedGradTheme = themeBlend;
  }

  function bakeStaticLayer(pal) {
    const bw = Math.round(width * dpr);
    const bh = Math.round(height * dpr);
    if (!staticLayer) staticLayer = makeOffscreen(bw, bh);
    else if (staticLayer.width !== bw || staticLayer.height !== bh) {
      staticLayer.width = bw;
      staticLayer.height = bh;
    }
    const s = staticLayer.getContext('2d');
    if (!s) return;
    s.setTransform(dpr, 0, 0, dpr, 0, 0);
    s.clearRect(0, 0, width, height);

    const isLight = themeBlend;
    const ringScale = lerp(1, 1.22, isLight);
    const cx = width * 0.5;
    const cy = height * 0.41;
    const minDim = Math.min(width, height);
    const radii = [minDim * 0.23, minDim * 0.37, minDim * 0.54, minDim * 0.73];

    const innerGap = radii[0] * 0.54;
    const outerReach = radii[3] * 1.12;
    s.beginPath();
    s.moveTo(cx - outerReach, cy); s.lineTo(cx - innerGap, cy);
    s.moveTo(cx + innerGap, cy); s.lineTo(cx + outerReach, cy);
    s.moveTo(cx, cy - outerReach * 0.85); s.lineTo(cx, cy - innerGap * 0.85);
    s.moveTo(cx, cy + innerGap * 0.85); s.lineTo(cx, cy + outerReach * 0.85);
    s.strokeStyle = rgba(pal.ring, lerp(0.075, 0.095, isLight));
    s.lineWidth = 1;
    s.stroke();

    const dStart = radii[1] * 0.88;
    const dEnd = radii[2] * 1.04;
    s.beginPath();
    for (let i = 0; i < 4; i += 1) {
      const ang = Math.PI * 0.25 + i * Math.PI * 0.5;
      const cos = Math.cos(ang);
      const sin = Math.sin(ang);
      s.moveTo(cx + cos * dStart, cy + sin * dStart);
      s.lineTo(cx + cos * dEnd, cy + sin * dEnd);
    }
    s.strokeStyle = rgba(pal.ring, lerp(0.05, 0.065, isLight));
    s.lineWidth = 0.75;
    s.stroke();

    for (let idx = 0; idx < radii.length; idx += 1) {
      const rx = radii[idx] * (1 + idx * 0.015);
      s.beginPath();
      s.arc(cx, cy, rx, 0, Math.PI * 2);
      s.strokeStyle = rgba(pal.ring, (idx === 1 ? 0.15 : 0.095) * ringScale);
      s.lineWidth = idx === 1 ? 1.15 : 0.85;
      s.stroke();
      if (idx === 1) {
        s.beginPath();
        s.arc(cx, cy, rx + 3.5, 0, Math.PI * 2);
        s.strokeStyle = rgba(pal.ring, lerp(0.055, 0.07, isLight));
        s.lineWidth = 0.65;
        s.stroke();
      }
    }
    staticLayerW = width;
    staticLayerH = height;
    staticLayerTheme = themeBlend;
  }

  function scheduleIdleWarmup() {
    cancelIdleWarm?.();
    cancelIdleWarm = scheduleIdle(() => {
      if (destroyed) return;
      const activeKey = themeTarget > 0.5 ? 'light' : 'dark';
      const otherKey = activeKey === 'light' ? 'dark' : 'light';
      ensureCrest(activeKey);
      ensureBloom(activeKey);
      ensureGlowPack(otherKey);
      ensureStarPack(otherKey);
      ensureRotatables(otherKey);
    }, 650);
  }

  function applyCanvasSize(w, h) {
    width = Math.max(320, Math.round(w || window.innerWidth || 1280));
    height = Math.max(260, Math.round(h || Math.min(window.innerHeight || 720, 900)));
    dpr = Math.min(window.devicePixelRatio || 1, width > 1600 ? 1.75 : 2);
    const bw = Math.round(width * dpr);
    const bh = Math.round(height * dpr);
    if (canvasEl.width !== bw || canvasEl.height !== bh) {
      canvasEl.width = bw;
      canvasEl.height = bh;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    cachedGradH = -1;
    staticLayerW = -1;
    anchorDirty = true;
    sized = true;
    releaseCanvas(dials.dark?.canvas); dials.dark = null;
    releaseCanvas(dials.light?.canvas); dials.light = null;
    releaseCanvas(apertures.dark?.canvas); apertures.dark = null;
    releaseCanvas(apertures.light?.canvas); apertures.light = null;
    bakeStage = 0;
  }

  function resize(roRect) {
    if (destroyed) return;
    let nextW, nextH;
    if (roRect && roRect.width > 0 && roRect.height > 0) {
      nextW = Math.max(320, Math.round(roRect.width));
      nextH = Math.max(260, Math.round(roRect.height));
    } else {
      const host = canvasEl.parentElement || canvasEl;
      const rect = host.getBoundingClientRect();
      nextW = Math.max(320, Math.round(rect.width || window.innerWidth || 1280));
      nextH = Math.max(260, Math.round(rect.height || Math.min(window.innerHeight || 720, 900)));
      hostDocLeft = rect.left + window.scrollX;
      hostDocTop = rect.top + window.scrollY;
      anchorDirty = false;
    }
    const nextDpr = Math.min(window.devicePixelRatio || 1, nextW > 1600 ? 1.75 : 2);
    if (sized && nextW === width && nextH === height && nextDpr === dpr) return;

    applyCanvasSize(nextW, nextH);
    scrollPaused = window.scrollY > height * 0.50;
    if (media.reduced()) {
      const activeKey = themeTarget > 0.5 ? 'light' : 'dark';
      ensureGlowPack(activeKey);
      ensureStarPack(activeKey);
      bakeStaticLayer(getPalette());
      ensureRotatables(activeKey);
      bakeStage = 3;
      render(simTime);
    } else if (visible && !scrollPaused && pageVisible) {
      startLoop();
    }
    scheduleIdleWarmup();
  }

  function drawAurora(t, isLight, scrollingNow) {
    if (bakeStage < 1 || !auroraCtx || !auroraCanvas) return;
    const shouldRedraw = !scrollingNow && (drawMsEma < 6.5 || (frameCount & 1) === 0);
    if (shouldRedraw || frameCount <= 2) {
      auroraCtx.clearRect(0, 0, AURORA_W, AURORA_H);
      const sx = AURORA_W / width;
      const sy = AURORA_H / height;
      const maxD = Math.max(AURORA_W, AURORA_H);
      const bands = [
        { k: 'indigo', cx: AURORA_W * (0.24 + Math.sin(t * 0.17) * 0.045) + px * 18 * sx, cy: AURORA_H * (0.34 + Math.cos(t * 0.14) * 0.05) + py * 12 * sy, rx: maxD * 0.56, ry: maxD * 0.42 },
        { k: 'gold', cx: AURORA_W * (0.82 + Math.cos(t * 0.13) * 0.04) + px * 22 * sx, cy: AURORA_H * (0.14 + Math.sin(t * 0.15) * 0.045) + py * 14 * sy, rx: maxD * 0.52, ry: maxD * 0.38 },
        { k: 'cyan', cx: AURORA_W * (0.64 + Math.sin(t * 0.19 + 1.2) * 0.05) + px * 14 * sx, cy: AURORA_H * (0.68 + Math.cos(t * 0.16 + 0.6) * 0.04) + py * 10 * sy, rx: maxD * 0.46, ry: maxD * 0.32 },
        { k: 'violet', cx: AURORA_W * (0.48 + Math.cos(t * 0.12 + 2.1) * 0.05) + px * 10 * sx, cy: AURORA_H * (0.20 + Math.sin(t * 0.18 + 0.8) * 0.03) + py * 8 * sy, rx: maxD * 0.44, ry: maxD * 0.34 },
      ];
      const darkA = 1 - isLight;
      const pDark = darkA > 0.02 ? ensureGlowPack('dark') : null;
      const pLight = isLight > 0.02 ? ensureGlowPack('light') : null;
      for (let i = 0; i < bands.length; i += 1) {
        const b = bands[i];
        const ratio = b.ry / b.rx;
        if (pDark && pDark[b.k]) {
          auroraCtx.save();
          auroraCtx.globalAlpha = darkA;
          auroraCtx.translate(b.cx, b.cy);
          auroraCtx.scale(1, ratio);
          auroraCtx.drawImage(pDark[b.k], -b.rx, -b.rx, b.rx * 2, b.rx * 2);
          auroraCtx.restore();
        }
        if (pLight && pLight[b.k]) {
          auroraCtx.save();
          auroraCtx.globalAlpha = isLight;
          auroraCtx.translate(b.cx, b.cy);
          auroraCtx.scale(1, ratio);
          auroraCtx.drawImage(pLight[b.k], -b.rx, -b.rx, b.rx * 2, b.rx * 2);
          auroraCtx.restore();
        }
      }
    }
    ctx.drawImage(auroraCanvas, 0, 0, width, height);
  }

  function render(t) {
    if (destroyed || !ctx) return;
    const pal = getPalette();
    const isLight = themeBlend;
    const darkA = 1 - isLight;
    const scrollingNow = (performance.now() - lastScrollTime) < 120;

    ensureLinearGradients(pal);
    if (bakeStage >= 2 && (staticLayerW !== width || staticLayerH !== height || Math.abs(staticLayerTheme - themeBlend) >= 0.015)) {
      bakeStaticLayer(pal);
    }

    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = cachedBgGrad;
    ctx.fillRect(0, 0, width, height);

    drawAurora(t, isLight, scrollingNow);

    const cx = width * 0.5 + px * 10;
    const cy = height * 0.41 + py * 7;
    const minDim = Math.min(width, height);
    const radii = [minDim * 0.23, minDim * 0.37, minDim * 0.54, minDim * 0.73];

    if (staticLayer && staticLayerW === width && staticLayerH === height) {
      ctx.drawImage(staticLayer, px * 10, py * 7, width, height);
    } else {
      // Lightweight Frame-0 baseline rings before Stage-1 staticLayer arrives next rAF
      for (let idx = 0; idx < radii.length; idx += 1) {
        ctx.beginPath();
        ctx.arc(cx, cy, radii[idx] * (1 + idx * 0.015), 0, Math.PI * 2);
        ctx.strokeStyle = idx === 1 ? pal.strRingPrimary : pal.strRingBase;
        ctx.lineWidth = idx === 1 ? 1.15 : 0.85;
        ctx.stroke();
      }
    }

    // 3D Tilted Ecliptic Orbit (-14deg + subtle pointer pitch)
    const ecRx = Math.min(width * 0.43, minDim * 0.67);
    const ecRy = ecRx * (0.86 - py * 0.035);
    const ecTilt = -0.2443 + px * 0.028;
    const ecX = cx + px * 4.5;
    const ecY = cy + py * 3.2;

    ctx.save();
    ctx.translate(ecX, ecY);
    ctx.rotate(ecTilt);
    ctx.beginPath();
    ctx.setLineDash([3, 6]);
    ctx.ellipse(0, 0, ecRx, ecRy, 0, Math.PI, Math.PI * 2);
    ctx.strokeStyle = pal.strEclipticBack;
    ctx.lineWidth = 0.85;
    ctx.stroke();
    ctx.setLineDash([]);

    ctx.beginPath();
    ctx.ellipse(0, 0, ecRx, ecRy, 0, 0, Math.PI);
    ctx.strokeStyle = pal.strEclipticFront;
    ctx.lineWidth = 1.1;
    ctx.stroke();

    const ecA = eclipticStar.angle + t * eclipticStar.speed;
    ctx.beginPath();
    ctx.ellipse(0, 0, ecRx, ecRy, 0, ecA - eclipticStar.trail, ecA);
    ctx.strokeStyle = pal.strEclipticArc;
    ctx.lineWidth = 1.45;
    ctx.stroke();

    const cosT = Math.cos(ecTilt);
    const sinT = Math.sin(ecTilt);
    const elx = Math.cos(ecA) * ecRx;
    const ely = Math.sin(ecA) * ecRy;
    const ecStarX = ecX + elx * cosT - ely * sinT;
    const ecStarY = ecY + elx * sinT + ely * cosT;
    ctx.restore();

    // Rotating pre-baked outer dial + counter-rotating inner vernier aperture
    const dialRot = t * 0.008 + scrollPhase;
    const dialX = cx + px * 2.1;
    const dialY = cy + py * 1.5;
    if (bakeStage >= 3) {
      if (darkA > 0.02 && !dials.dark) ensureRotatables('dark');
      if (isLight > 0.02 && !dials.light) ensureRotatables('light');
      ctx.save();
      ctx.translate(dialX, dialY);
      ctx.rotate(dialRot);
      if (darkA > 0.02 && dials.dark) {
        ctx.globalAlpha = darkA;
        ctx.drawImage(dials.dark.canvas, -dials.dark.logical * 0.5, -dials.dark.logical * 0.5, dials.dark.logical, dials.dark.logical);
      }
      if (isLight > 0.02 && dials.light) {
        ctx.globalAlpha = isLight;
        ctx.drawImage(dials.light.canvas, -dials.light.logical * 0.5, -dials.light.logical * 0.5, dials.light.logical, dials.light.logical);
      }
      ctx.globalAlpha = 1;
      ctx.restore();

      const apRot = -t * 0.024 - scrollPhase * 0.85 - dockResonance * 0.12;
      const apScale = 1 + Math.sin(t * 0.45) * 0.018 + scrollPhase * 0.14 + dockResonance * 0.032;
      ctx.save();
      ctx.translate(cx - px * 5.2, cy - py * 3.6);
      ctx.rotate(apRot);
      ctx.scale(apScale, apScale);
      if (darkA > 0.02 && apertures.dark) {
        ctx.globalAlpha = darkA;
        ctx.drawImage(apertures.dark.canvas, -apertures.dark.logical * 0.5, -apertures.dark.logical * 0.5, apertures.dark.logical, apertures.dark.logical);
      }
      if (isLight > 0.02 && apertures.light) {
        ctx.globalAlpha = isLight;
        ctx.drawImage(apertures.light.canvas, -apertures.light.logical * 0.5, -apertures.light.logical * 0.5, apertures.light.logical, apertures.light.logical);
      }
      ctx.globalAlpha = 1;
      ctx.restore();
    }

    // Dynamic precision tracking arcs on rings 1 & 2
    for (let idx = 1; idx <= 2; idx += 1) {
      const rx = radii[idx] * (1 + idx * 0.015);
      const sx = cx + px * (idx - 1.5) * 4.2;
      const sy = cy + py * (idx - 1.5) * 3.0;
      const arcRot = t * (idx === 1 ? 0.034 : -0.024);
      ctx.beginPath();
      ctx.arc(sx, sy, rx, arcRot, arcRot + 0.96);
      ctx.strokeStyle = idx === 1 ? pal.strArcIndigo : pal.strArcGold;
      ctx.lineWidth = 1.4;
      ctx.stroke();

      const tipA = arcRot + 0.96;
      ctx.beginPath();
      ctx.arc(sx + Math.cos(tipA) * rx, sy + Math.sin(tipA) * rx, 2.2, 0, Math.PI * 2);
      ctx.fillStyle = idx === 1 ? pal.strTipIndigo : pal.strTipGold;
      ctx.fill();

      ctx.beginPath();
      ctx.arc(sx, sy, rx, arcRot + Math.PI, arcRot + Math.PI + 0.74);
      ctx.strokeStyle = pal.strArcCyan;
      ctx.lineWidth = 1.1;
      ctx.stroke();
    }

    // Layered stardust with subtle gravitational cursor lensing (available from Stage 2+)
    const lensActive = cursorEnergy > 0.02;
    const dustSet = bakeStage >= 2 ? ensureStarPack(isLight > 0.5 ? 'light' : 'dark').dust : null;
    if (dustSet) {
      for (let i = 0; i < dust.length; i += 1) {
        const d = dust[i];
        let sx = d.x * width + px * d.depth * 20;
        let sy = d.y * height + py * d.depth * 14;
        let boost = 1;
        if (lensActive) {
          const dx = sx - cursorX;
          const dy = sy - cursorY;
          const distSq = dx * dx + dy * dy;
          if (distSq < 34225 && distSq > 4) {
            const dist = Math.sqrt(distSq);
            const pull = (1 - dist / 185) * cursorEnergy;
            const shift = pull * pull * 10 * d.depth;
            sx += (dx / dist) * shift;
            sy += (dy / dist) * shift;
            boost = 1 + pull * 0.85;
          }
        }
        const alpha = clamp(d.baseAlpha * (0.62 + 0.38 * Math.sin(t * d.speed + d.phase)) * boost * lerp(1, 0.72, isLight), 0, 1);
        const sprite = dustSet[d.tone] || dustSet.star;
        if (sprite) {
          const sz = d.r * (d.isNear ? 6.2 : 4.4);
          ctx.globalAlpha = alpha;
          ctx.drawImage(sprite, sx - sz * 0.5, sy - sz * 0.5, sz, sz);
        }
      }
      ctx.globalAlpha = 1;
    }

    // Orbital nodes + constellation resonance pulses + 4-point optical star flares
    const nodePos = [];
    for (let i = 0; i < orbitals.length; i += 1) {
      const orb = orbitals[i];
      const r = radii[orb.ringIdx] * (1 + orb.ringIdx * 0.015);
      const ox = cx + px * (orb.ringIdx - 1.5) * 4.2;
      const oy = cy + py * (orb.ringIdx - 1.5) * 3.0;
      const a = orb.angle + t * orb.speed;
      nodePos.push({ orb, a, r, ox, oy, x: ox + Math.cos(a) * r, y: oy + Math.sin(a) * r });
    }

    const flaresDark = bakeStage >= 2 && darkA > 0.02 ? ensureStarPack('dark').flares : null;
    const flaresLight = bakeStage >= 2 && isLight > 0.02 ? ensureStarPack('light').flares : null;
    const maxArcDist = minDim * 0.70;

    for (let i = 0; i < nodePos.length; i += 1) {
      const a = nodePos[i];
      for (let j = i + 1; j < nodePos.length; j += 1) {
        const b = nodePos[j];
        const dist = Math.hypot(a.x - b.x, a.y - b.y);
        if (dist < maxArcDist) {
          const prox = 1 - dist / maxArcDist;
          const midX = (a.x + b.x) * 0.5 + (cx - (a.x + b.x) * 0.5) * 0.22;
          const midY = (a.y + b.y) * 0.5 + (cy - (a.y + b.y) * 0.5) * 0.22;
          ctx.beginPath();
          ctx.moveTo(a.x, a.y);
          ctx.quadraticCurveTo(midX, midY, b.x, b.y);
          ctx.strokeStyle = pal.strConstellation[Math.min(3, Math.floor(prox * 4))];
          ctx.lineWidth = 0.85;
          ctx.stroke();

          // Orbital conjunction resonance pulse (flare + breathing micro halo ring)
          if (prox > 0.60 && drawMsEma < 6.5 && !scrollingNow) {
            const pA = clamp((prox - 0.60) * 2.3, 0, 1);
            const fx = (a.x + b.x) * 0.25 + midX * 0.5;
            const fy = (a.y + b.y) * 0.25 + midY * 0.5;
            const flare = isLight > 0.5 ? flaresLight?.cyan : flaresDark?.cyan;
            if (flare) {
              ctx.globalAlpha = pA * lerp(0.84, 0.60, isLight);
              ctx.drawImage(flare, fx - 14, fy - 14, 28, 28);
            }
            const pulseR = 6 + ((t * 0.7 + i * 0.37) % 1) * 14;
            ctx.globalAlpha = pA * (1 - (pulseR - 6) / 14) * lerp(0.5, 0.36, isLight);
            ctx.beginPath();
            ctx.arc(fx, fy, pulseR, 0, Math.PI * 2);
            ctx.strokeStyle = pal.strArcCyan;
            ctx.lineWidth = 0.85;
            ctx.stroke();
            ctx.globalAlpha = 1;
          }
        }
      }
    }

    for (let i = 0; i < nodePos.length; i += 1) {
      const { orb, a, r, ox, oy, x, y } = nodePos[i];
      const dir = orb.speed >= 0 ? -1 : 1;
      const tCols = pal.strTrails[orb.tone] || pal.strTrails.indigo;
      for (let s = 0; s < 4; s += 1) {
        const f0 = s * 0.25;
        const f1 = (s + 1) * 0.25;
        ctx.beginPath();
        ctx.arc(ox, oy, r, a + dir * orb.trail * (1 - f0), a + dir * orb.trail * (1 - f1), dir > 0);
        ctx.strokeStyle = tCols[s];
        ctx.lineWidth = lerp(0.55, 1.55, f1);
        ctx.stroke();
      }
      const fR = orb.size * 7.8;
      if (flaresDark?.[orb.tone]) {
        ctx.globalAlpha = darkA;
        ctx.drawImage(flaresDark[orb.tone], x - fR, y - fR, fR * 2, fR * 2);
      }
      if (flaresLight?.[orb.tone]) {
        ctx.globalAlpha = isLight;
        ctx.drawImage(flaresLight[orb.tone], x - fR, y - fR, fR * 2, fR * 2);
      }
      ctx.globalAlpha = 1;
    }

    // 3D ecliptic voyager star flare
    if (flaresDark?.gold) {
      ctx.globalAlpha = darkA * 0.95;
      ctx.drawImage(flaresDark.gold, ecStarX - 26, ecStarY - 26, 52, 52);
    }
    if (flaresLight?.gold) {
      ctx.globalAlpha = isLight * 0.9;
      ctx.drawImage(flaresLight.gold, ecStarX - 26, ecStarY - 26, 52, 52);
    }
    ctx.globalAlpha = 1;

    // Cursor lens caustic + quadrant highlight + Dock resonance harmonic arc
    if (lensActive) {
      const bDark = darkA > 0.02 ? ensureBloom('dark') : null;
      const bLight = isLight > 0.02 ? ensureBloom('light') : null;
      if (bDark) {
        ctx.globalAlpha = darkA * cursorEnergy;
        ctx.drawImage(bDark, cursorX - 160, cursorY - 160, 320, 320);
      }
      if (bLight) {
        ctx.globalAlpha = isLight * cursorEnergy;
        ctx.drawImage(bLight, cursorX - 160, cursorY - 160, 320, 320);
      }
      ctx.globalAlpha = 1;

      const cAng = Math.atan2(cursorY - dialY, cursorX - dialX);
      const dialR = radii[2] * 1.03;
      ctx.save();
      ctx.globalAlpha = cursorEnergy * lerp(0.85, 0.72, isLight);
      ctx.beginPath();
      ctx.arc(dialX, dialY, dialR, cAng - 0.34, cAng + 0.34);
      ctx.strokeStyle = dockResonance > 0.05 ? (pal.strDockMap[dockTone] || pal.strLensArc) : pal.strLensArc;
      ctx.lineWidth = 1.65 + dockResonance * 0.55;
      ctx.stroke();
      ctx.restore();
    }

    // Chromatic dispersion ripples
    for (let i = ripples.length - 1; i >= 0; i -= 1) {
      const rp = ripples[i];
      const prog = rp.age / rp.duration;
      if (prog >= 1) {
        ripples.splice(i, 1);
        continue;
      }
      const radius = 14 + (1 - Math.pow(1 - prog, 3)) * rp.maxRadius;
      const fade = (1 - prog) * (1 - prog);
      const crest = ensureCrest(isLight > 0.5 ? 'light' : 'dark');
      if (crest) {
        const cR = radius + 16;
        ctx.globalAlpha = fade * lerp(0.72, 0.52, isLight);
        ctx.drawImage(crest, rp.x - cR, rp.y - cR, cR * 2, cR * 2);
        ctx.globalAlpha = 1;
      }
      ctx.save();
      ctx.globalAlpha = fade;
      ctx.beginPath();
      ctx.arc(rp.x, rp.y, radius, 0, Math.PI * 2);
      ctx.strokeStyle = pal.strRippleA;
      ctx.lineWidth = 1.25;
      ctx.stroke();
      if (radius > 22) {
        ctx.beginPath();
        ctx.arc(rp.x, rp.y, radius * 0.86, 0, Math.PI * 2);
        ctx.strokeStyle = pal.strRippleB;
        ctx.lineWidth = 0.95;
        ctx.stroke();
      }
      if (radius > 44) {
        ctx.beginPath();
        ctx.arc(rp.x, rp.y, radius * 0.70, 0, Math.PI * 2);
        ctx.strokeStyle = pal.strRippleC;
        ctx.lineWidth = 0.75;
        ctx.stroke();
      }
      ctx.restore();
    }

    ctx.fillStyle = cachedFeatherGrad;
    ctx.fillRect(0, height * 0.68, width, height * 0.32);
  }

  function isInteractive(now) {
    return (
      bakeStage < 3 ||
      ripples.length > 0 ||
      (now - lastInteractTime) < 2000 ||
      Math.abs(px - pxTarget) > 0.008 ||
      Math.abs(py - pyTarget) > 0.008 ||
      Math.abs(cursorEnergy - cursorEnergyTarget) > 0.015 ||
      Math.abs(dockResonance - dockResonanceTarget) > 0.015 ||
      Math.abs(themeBlend - themeTarget) > 0.002
    );
  }

  function tick(now) {
    rafId = 0;
    if (destroyed || !visible || scrollPaused || !pageVisible || media.reduced()) return;
    if (!sized) applyCanvasSize(window.innerWidth, Math.min(window.innerHeight || 720, 900));

    // 4-stage progressive micro-chunked baking across early rAF ticks (<5ms/frame, 0 init Long Task)
    const activeKey = themeTarget > 0.5 ? 'light' : 'dark';
    if (bakeStage === 0) {
      ensureGlowPack(activeKey);
      bakeStage = 1;
    } else if (bakeStage === 1) {
      ensureStarPack(activeKey);
      bakeStaticLayer(getPalette());
      bakeStage = 2;
    } else if (bakeStage === 2) {
      ensureRotatables(activeKey);
      bakeStage = 3;
    }

    const scrollingNow = (now - lastScrollTime) < 120;
    const minInterval = scrollingNow ? 64 : isInteractive(now) ? 0 : 35;
    if (minInterval > 0 && lastDrawTime && (now - lastDrawTime) < minInterval) {
      rafId = window.requestAnimationFrame(tick);
      return;
    }

    const dt = lastTime ? Math.min(Math.max(0, (now - lastTime) / 1000), 0.05) : 0.016;
    lastTime = now;
    lastDrawTime = now;
    simTime += dt;
    frameCount += 1;

    px = damp(px, pxTarget, 4.8, dt);
    py = damp(py, pyTarget, 4.8, dt);
    cursorX = damp(cursorX, cursorTargetX, 11, dt);
    cursorY = damp(cursorY, cursorTargetY, 11, dt);
    cursorEnergy = damp(cursorEnergy, cursorEnergyTarget, 6.5, dt);
    dockResonance = damp(dockResonance, dockResonanceTarget, 8, dt);
    scrollPhase = damp(scrollPhase, scrollPhaseTarget, 6.5, dt);
    themeBlend = Math.abs(themeBlend - themeTarget) > 0.002 ? damp(themeBlend, themeTarget, 7, dt) : themeTarget;
    for (let i = 0; i < ripples.length; i += 1) ripples[i].age += dt;

    const t0 = performance.now();
    render(simTime);
    drawMsEma = drawMsEma * 0.9 + (performance.now() - t0) * 0.1;
    rafId = window.requestAnimationFrame(tick);
  }

  function startLoop() {
    if (destroyed || rafId || !visible || scrollPaused || !pageVisible || media.reduced()) return;
    lastTime = 0;
    rafId = window.requestAnimationFrame(tick);
  }

  function stopLoop() {
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    }
  }

  function syncAnchorIfDirty() {
    if (!anchorDirty) return;
    const rect = (canvasEl.parentElement || canvasEl).getBoundingClientRect();
    hostDocLeft = rect.left + window.scrollX;
    hostDocTop = rect.top + window.scrollY;
    anchorDirty = false;
  }

  function onPointerMove(e) {
    if (!visible || !pageVisible || width <= 0 || height <= 0) return;
    if (e.pointerType && e.pointerType !== 'mouse' && e.pointerType !== 'pen') return;
    syncAnchorIfDirty();
    const lx = e.clientX - (hostDocLeft - window.scrollX);
    const ly = e.clientY - (hostDocTop - window.scrollY);
    pxTarget = (clamp(lx / width, 0, 1) - 0.5) * 2;
    pyTarget = (clamp(ly / height, 0, 1) - 0.5) * 2;
    if (lx >= 0 && lx <= width && ly >= 0 && ly <= height) {
      if (cursorEnergy < 0.02) { cursorX = lx; cursorY = ly; }
      cursorTargetX = lx;
      cursorTargetY = ly;
      cursorEnergyTarget = 1;
    } else {
      cursorEnergyTarget = 0;
    }
    lastInteractTime = performance.now();
  }

  function onPointerLeave() {
    cursorEnergyTarget = 0;
    dockResonanceTarget = 0;
  }

  function onScroll() {
    const sy = window.scrollY;
    const shouldPause = sy > height * 0.50;
    if (shouldPause !== scrollPaused) {
      scrollPaused = shouldPause;
      if (scrollPaused) {
        if (scrollResumeTimer) { window.clearTimeout(scrollResumeTimer); scrollResumeTimer = 0; }
        stopLoop();
        return;
      }
      if (visible && pageVisible && !media.reduced()) {
        lastInteractTime = performance.now();
        startLoop();
      }
    }
    if (!visible || scrollPaused) return;
    lastScrollTime = performance.now();
    if (!media.reduced()) {
      scrollPhaseTarget = clamp(sy / Math.max(window.innerHeight || 600, 600), 0, 1) * 0.44;
    }
    if (scrollResumeTimer) window.clearTimeout(scrollResumeTimer);
    scrollResumeTimer = window.setTimeout(() => {
      scrollResumeTimer = 0;
      if (!destroyed && visible && !scrollPaused && pageVisible && !media.reduced()) {
        lastInteractTime = performance.now();
        startLoop();
      }
    }, 120);
  }

  function onVisibilityChange() {
    pageVisible = document.visibilityState !== 'hidden';
    if (pageVisible && visible && !scrollPaused && !media.reduced()) {
      lastInteractTime = performance.now();
      startLoop();
    } else {
      stopLoop();
    }
  }

  const host = canvasEl.parentElement || canvasEl;
  const resizeObserver = typeof ResizeObserver !== 'undefined'
    ? new ResizeObserver((entries) => {
        const cr = entries[0]?.contentRect;
        resize(cr && cr.width > 0 ? cr : null);
      })
    : null;
  if (resizeObserver) resizeObserver.observe(host);
  const onWinResize = () => resize(null);
  window.addEventListener('resize', onWinResize, { passive: true });
  ensureGlobalScroll();
  state.scrollSubscribers.add(onScroll);
  window.addEventListener('pointermove', onPointerMove, { passive: true });
  document.addEventListener('pointerleave', onPointerLeave, { passive: true });
  document.addEventListener('visibilitychange', onVisibilityChange);

  const visObserver = typeof IntersectionObserver !== 'undefined'
    ? new IntersectionObserver((entries) => {
        visible = entries[0] ? entries[0].isIntersecting : true;
        if (visible && !scrollPaused && pageVisible && !media.reduced()) {
          lastInteractTime = performance.now();
          startLoop();
        } else {
          stopLoop();
        }
      }, { threshold: 0 })
    : null;
  if (visObserver) visObserver.observe(canvasEl);

  const unwatchReduced = media.onReducedChange(() => {
    if (media.reduced()) {
      stopLoop();
      ripples.length = 0;
      cursorEnergy = 0;
      cursorEnergyTarget = 0;
      themeBlend = themeTarget;
      const activeKey = themeTarget > 0.5 ? 'light' : 'dark';
      ensureGlowPack(activeKey);
      ensureStarPack(activeKey);
      ensureRotatables(activeKey);
      bakeStaticLayer(getPalette());
      bakeStage = 3;
      render(simTime);
    } else if (visible && !scrollPaused && pageVisible) {
      lastInteractTime = performance.now();
      startLoop();
    }
  });

  state.observatoryHook = {
    setCoupling(active, tone = 'indigo') {
      dockResonanceTarget = active ? 1 : 0;
      if (active) {
        dockTone = tone;
        lastInteractTime = performance.now();
      }
    },
  };

  // Zero synchronous layout/canvas baking inside mountObservatory:
  // ResizeObserver delivers layout-free initial size asynchronously; fallback rAF guarantees boot.
  if (!resizeObserver) {
    window.requestAnimationFrame(() => resize(null));
  } else if (media.reduced()) {
    window.requestAnimationFrame(() => { if (!sized) resize(null); });
  }

  return {
    setTheme(nextTheme, opts = {}) {
      const nextKey = nextTheme === 'light' ? 'light' : 'dark';
      themeTarget = nextKey === 'light' ? 1 : 0;
      lastInteractTime = performance.now();
      if (!sized) applyCanvasSize(window.innerWidth, Math.min(window.innerHeight || 720, 900));
      ensureGlowPack(nextKey);
      ensureStarPack(nextKey);
      ensureRotatables(nextKey);
      if (opts?.immediate === true || media.reduced() || !rafId) {
        themeBlend = themeTarget;
        cachedGradTheme = -1;
        staticLayerTheme = -1;
        cachedPalTheme = -1;
        bakeStaticLayer(getPalette());
        bakeStage = 3;
        render(simTime);
      }
    },
    pulse(clientX, clientY) {
      if (destroyed || media.reduced() || width <= 0 || height <= 0) return;
      syncAnchorIfDirty();
      const lx = Number.isFinite(clientX) ? clientX - (hostDocLeft - window.scrollX) : width * 0.5;
      const ly = Number.isFinite(clientY) ? clientY - (hostDocTop - window.scrollY) : height * 0.41;
      ripples.push({ x: lx, y: ly, age: 0, duration: 1.4, maxRadius: Math.max(width, height) * 0.36 });
      if (ripples.length > 6) ripples.shift();
      lastInteractTime = performance.now();
      startLoop();
    },
    resize: () => resize(null),
    destroy() {
      if (destroyed) return;
      destroyed = true;
      cancelIdleWarm?.();
      if (scrollResumeTimer) { window.clearTimeout(scrollResumeTimer); scrollResumeTimer = 0; }
      stopLoop();
      if (state.observatoryHook) state.observatoryHook = null;
      resizeObserver?.disconnect();
      visObserver?.disconnect();
      window.removeEventListener('resize', onWinResize);
      state.scrollSubscribers.delete(onScroll);
      window.removeEventListener('pointermove', onPointerMove);
      document.removeEventListener('pointerleave', onPointerLeave);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      unwatchReduced();
      ripples.length = 0;
      cachedBgGrad = null;
      cachedFeatherGrad = null;
      releaseCanvas(staticLayer);
      releaseCanvas(auroraCanvas);
      releaseCanvas(baseGlow);
      for (const key of ['dark', 'light']) {
        releaseCanvas(dials[key]?.canvas);
        releaseCanvas(apertures[key]?.canvas);
        releaseCanvas(crests[key]);
        releaseCanvas(blooms[key]);
        if (glowPacks[key]) {
          for (const k of Object.keys(glowPacks[key])) releaseCanvas(glowPacks[key][k]);
          glowPacks[key] = null;
        }
        if (starPacks[key]) {
          for (const g of [starPacks[key].flares, starPacks[key].dust]) {
            for (const k of Object.keys(g)) releaseCanvas(g[k]);
          }
          starPacks[key] = null;
        }
      }
    },
  };
}
