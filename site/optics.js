// AstrBot-Iris Optical Material & Physics Motion Engine
// Zero dependencies, zero external URLs, strict GPU & reduced-motion discipline.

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
    gold: [178, 114, 34],
    cyan: [10, 138, 163],
    ok: [15, 130, 65],
    warn: [154, 91, 20],
    err: [192, 58, 32],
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

// ---------------- Singleton State for initOptics / refreshOptics ----------------

const state = {
  initialized: false,
  progressBar: null,
  scrollRaf: 0,
  scrollCurrent: 0,
  scrollTarget: 0,

  pointerX: -9999,
  pointerY: -9999,
  pointerDirty: false,
  pointerRaf: 0,
  hoveredSpeculars: new Set(),

  tiltTargets: new Map(), // el -> { rx, ry, trx, try, scale, tScale }
  tiltRaf: 0,

  magTargets: new Map(), // el -> { x, y, tx, ty }
  magRaf: 0,

  revealObserver: null,
  revealTimers: new WeakMap(),

  numStates: new WeakMap(), // el -> { anims: Animation[], ghost: HTMLElement | null }
  activeSparkleLayers: new Set(),
};

function updateProgressBarFrame() {
  state.scrollRaf = 0;
  if (!state.progressBar) return;

  const diff = state.scrollTarget - state.scrollCurrent;
  if (media.reduced() || Math.abs(diff) < 0.001) {
    state.scrollCurrent = state.scrollTarget;
  } else {
    state.scrollCurrent += diff * 0.22;
    state.scrollRaf = window.requestAnimationFrame(updateProgressBarFrame);
  }

  state.progressBar.style.setProperty('--optics-scroll', state.scrollCurrent.toFixed(4));
  state.progressBar.classList.toggle('is-active', state.scrollCurrent > 0.002);
}

function scheduleScrollUpdate() {
  const maxScroll = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
  state.scrollTarget = maxScroll > 0 ? clamp(window.scrollY / maxScroll, 0, 1) : 0;
  if (!state.scrollRaf) {
    state.scrollRaf = window.requestAnimationFrame(updateProgressBarFrame);
  }
}

function runTiltLoop() {
  state.tiltRaf = 0;
  let keepGoing = false;
  const allow = allowSpatialMotion();

  state.tiltTargets.forEach((entry, el) => {
    if (!el.isConnected || !allow) {
      el.style.transform = '';
      el.classList.remove('is-tilting');
      state.tiltTargets.delete(el);
      return;
    }

    entry.rx = lerp(entry.rx, entry.trx, 0.14);
    entry.ry = lerp(entry.ry, entry.try, 0.14);
    entry.scale = lerp(entry.scale, entry.tScale, 0.14);

    const active =
      Math.abs(entry.rx) > 0.015 ||
      Math.abs(entry.ry) > 0.015 ||
      Math.abs(entry.scale - 1) > 0.001 ||
      Math.abs(entry.trx) > 0.015 ||
      Math.abs(entry.try) > 0.015;

    if (active) {
      el.classList.add('is-tilting');
      el.style.transform =
        `perspective(1100px) rotateX(${entry.rx.toFixed(3)}deg) rotateY(${entry.ry.toFixed(3)}deg) translateZ(0) scale(${entry.scale.toFixed(4)})`;
      if (
        Math.abs(entry.rx - entry.trx) > 0.012 ||
        Math.abs(entry.ry - entry.try) > 0.012 ||
        Math.abs(entry.scale - entry.tScale) > 0.0008
      ) {
        keepGoing = true;
      }
    } else {
      el.style.transform = '';
      el.classList.remove('is-tilting');
      state.tiltTargets.delete(el);
    }
  });

  if (keepGoing) {
    state.tiltRaf = window.requestAnimationFrame(runTiltLoop);
  }
}

function ensureTiltLoop() {
  if (!state.tiltRaf && state.tiltTargets.size > 0) {
    state.tiltRaf = window.requestAnimationFrame(runTiltLoop);
  }
}

function runMagneticLoop() {
  state.magRaf = 0;
  let keepGoing = false;
  const allow = allowSpatialMotion();

  state.magTargets.forEach((entry, el) => {
    if (!el.isConnected || !allow) {
      el.style.transform = '';
      el.classList.remove('is-magnetic-active');
      state.magTargets.delete(el);
      return;
    }

    entry.x = lerp(entry.x, entry.tx, 0.2);
    entry.y = lerp(entry.y, entry.ty, 0.2);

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
  }
}

function ensureMagneticLoop() {
  if (!state.magRaf && state.magTargets.size > 0) {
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

function resetSpatialTargets(exceptTilt, exceptMag) {
  state.tiltTargets.forEach((entry, el) => {
    if (el !== exceptTilt) {
      entry.trx = 0;
      entry.try = 0;
      entry.tScale = 1;
    }
  });
  state.magTargets.forEach((entry, el) => {
    if (el !== exceptMag) {
      entry.tx = 0;
      entry.ty = 0;
      if (el.isConnected) {
        el.style.setProperty('--btn-glow-o', '0');
      }
    }
  });
  ensureTiltLoop();
  ensureMagneticLoop();
}

function processPointerFrame() {
  state.pointerRaf = 0;
  if (!state.pointerDirty) return;
  state.pointerDirty = false;

  if (media.reduced() || !media.fine()) {
    clearSpeculars(null);
    resetSpatialTargets(null, null);
    return;
  }

  const target = document.elementFromPoint(state.pointerX, state.pointerY);
  if (!target) {
    clearSpeculars(null);
    resetSpatialTargets(null, null);
    return;
  }

  // 1. Specular tracking: support nested specular surfaces (e.g., card inside console shell)
  const activeSpeculars = new Set();
  let cur = target.closest?.('[data-specular]') || null;
  let depth = 0;
  while (cur && depth < 2) {
    activeSpeculars.add(cur);
    const rect = cur.getBoundingClientRect();
    const lx = state.pointerX - rect.left;
    const ly = state.pointerY - rect.top;
    cur.style.setProperty('--mx', `${lx.toFixed(1)}px`);
    cur.style.setProperty('--my', `${ly.toFixed(1)}px`);
    cur.style.setProperty('--specular-opacity', depth === 0 ? '1' : '0.72');
    state.hoveredSpeculars.add(cur);
    cur = cur.parentElement?.closest?.('[data-specular]') || null;
    depth += 1;
  }
  clearSpeculars(activeSpeculars);

  // 2. Restrained 3D optical tilt (<= 3.5deg max)
  let tiltEl = null;
  if (allowSpatialMotion()) {
    tiltEl = target.closest?.('[data-tilt]') || null;
    if (tiltEl) {
      const rect = tiltEl.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        const nx = clamp((state.pointerX - rect.left) / rect.width - 0.5, -0.5, 0.5) * 2;
        const ny = clamp((state.pointerY - rect.top) / rect.height - 0.5, -0.5, 0.5) * 2;
        const customMax = parseFloat(tiltEl.getAttribute('data-tilt-max') || '');
        const maxDeg = Number.isFinite(customMax) ? clamp(customMax, 0.5, 3.5) : 3.0;
        let entry = state.tiltTargets.get(tiltEl);
        if (!entry) {
          entry = { rx: 0, ry: 0, trx: 0, try: 0, scale: 1, tScale: 1 };
          state.tiltTargets.set(tiltEl, entry);
        }
        entry.trx = -ny * maxDeg;
        entry.try = nx * maxDeg;
        entry.tScale = 1.006;
      }
    }
  }

  // 3. Magnetic luminous button (<= 6px max pull + pointer glow)
  let magEl = null;
  if (allowSpatialMotion()) {
    magEl = target.closest?.('[data-magnetic]') || null;
    if (magEl && !magEl.disabled) {
      const rect = magEl.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        const lx = state.pointerX - rect.left;
        const ly = state.pointerY - rect.top;
        const nx = clamp((lx / rect.width - 0.5) * 2, -1, 1);
        const ny = clamp((ly / rect.height - 0.5) * 2, -1, 1);
        const customPull = parseFloat(magEl.getAttribute('data-magnetic-max') || '');
        const maxPx = Number.isFinite(customPull) ? clamp(customPull, 1, 6) : 5;
        let entry = state.magTargets.get(magEl);
        if (!entry) {
          entry = { x: 0, y: 0, tx: 0, ty: 0 };
          state.magTargets.set(magEl, entry);
        }
        entry.tx = nx * maxPx;
        entry.ty = ny * Math.min(maxPx, 4.5);
        magEl.style.setProperty('--bx', `${lx.toFixed(1)}px`);
        magEl.style.setProperty('--by', `${ly.toFixed(1)}px`);
        magEl.style.setProperty('--btn-glow-o', '1');
      }
    } else {
      magEl = null;
    }
  }

  resetSpatialTargets(tiltEl, magEl);
}

function handlePointerMove(e) {
  if (e.pointerType && e.pointerType !== 'mouse' && e.pointerType !== 'pen') return;
  state.pointerX = e.clientX;
  state.pointerY = e.clientY;
  state.pointerDirty = true;
  if (!state.pointerRaf) {
    state.pointerRaf = window.requestAnimationFrame(processPointerFrame);
  }
}

function handlePointerLeave() {
  state.pointerX = -9999;
  state.pointerY = -9999;
  clearSpeculars(null);
  resetSpatialTargets(null, null);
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
  const timerId = window.setTimeout(cleanup, delayMs + 720);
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

function enhanceSpecularElement(el) {
  if (!el || el.dataset.opticsSheen === '1') return;
  if (VOID_TAGS.has(el.tagName)) return;
  el.dataset.opticsSheen = '1';

  // Insert an unobtrusive specular sheen layer without disturbing existing ::before beams.
  const sheen = document.createElement('span');
  sheen.className = 'optics-specular-sheen';
  sheen.setAttribute('aria-hidden', 'true');
  el.insertBefore(sheen, el.firstChild);
}

// ---------------- Exported API 1: refreshOptics ----------------

export function refreshOptics() {
  if (typeof document === 'undefined') return;

  // Bind specular sheen layers safely (skip already bound nodes).
  document.querySelectorAll('[data-specular]').forEach(enhanceSpecularElement);

  // Bind reveal observer safely (skip already observed/revealed nodes).
  ensureRevealObserver();
  const vh = window.innerHeight || 900;
  const reduced = media.reduced();

  document.querySelectorAll('[data-reveal]').forEach((el) => {
    if (el.dataset.opticsRevealBound === '1' || el.classList.contains('is-revealed')) {
      // If a hidden panel just became visible, reveal it cleanly.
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
      // Reveal above-the-fold or currently visible items smoothly on first pass.
      revealElement(el, false);
    } else {
      state.revealObserver.observe(el);
    }
  });

  scheduleScrollUpdate();
}

// ---------------- Exported API 2: initOptics ----------------

export function initOptics() {
  if (typeof window === 'undefined' || typeof document === 'undefined') return;

  document.documentElement.classList.add('optics-ready');

  if (!state.initialized) {
    state.initialized = true;

    // 1. Mount top 2px prism reading progress bar once.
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

    // 2. Global passive listeners.
    window.addEventListener('scroll', scheduleScrollUpdate, { passive: true });
    window.addEventListener('resize', scheduleScrollUpdate, { passive: true });
    document.addEventListener('pointermove', handlePointerMove, { passive: true });
    document.addEventListener('pointerleave', handlePointerLeave, { passive: true });
    window.addEventListener('blur', handlePointerLeave, { passive: true });

    // 3. Respond live if user toggles prefers-reduced-motion.
    media.onReducedChange(() => {
      if (media.reduced()) {
        clearSpeculars(null);
        resetSpatialTargets(null, null);
        document.querySelectorAll('[data-reveal]').forEach((el) => revealElement(el, true));
      }
      scheduleScrollUpdate();
    });
  }

  refreshOptics();
}

// ---------------- Exported API 3: animateThemeTransition ----------------

function suppressTransitionsTemporarily() {
  const root = document.documentElement;
  root.classList.add('optics-no-transitions');
  return () => {
    window.requestAnimationFrame(() => {
      window.requestAnimationFrame(() => {
        root.classList.remove('optics-no-transitions');
      });
    });
  };
}

export function animateThemeTransition(originEl, applyThemeFn) {
  if (typeof applyThemeFn !== 'function') return;

  const canTransition =
    typeof document !== 'undefined' &&
    typeof document.startViewTransition === 'function' &&
    !media.reduced() &&
    document.visibilityState === 'visible';

  if (!canTransition) {
    const restore = suppressTransitionsTemporarily();
    applyThemeFn();
    // Force style flush so colors commit crisply with zero smearing.
    void document.documentElement.offsetHeight;
    restore();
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

  const root = document.documentElement;
  root.classList.add('optics-no-transitions');

  let vt;
  try {
    vt = document.startViewTransition(() => {
      applyThemeFn();
      void root.offsetHeight;
    });
  } catch {
    applyThemeFn();
    root.classList.remove('optics-no-transitions');
    return;
  }

  vt.ready
    .then(() => {
      root.animate(
        {
          clipPath: [
            `circle(0px at ${cx.toFixed(1)}px ${cy.toFixed(1)}px)`,
            `circle(${Math.ceil(maxRadius)}px at ${cx.toFixed(1)}px ${cy.toFixed(1)}px)`,
          ],
        },
        {
          duration: 540,
          easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
          pseudoElement: '::view-transition-new(root)',
        }
      );
    })
    .catch(() => {});

  vt.finished
    .catch(() => {})
    .finally(() => {
      window.requestAnimationFrame(() => {
        root.classList.remove('optics-no-transitions');
      });
    });
}

// ---------------- Exported API 4: animateNumber ----------------

export function animateNumber(el, nextText) {
  if (!el) return;
  const target = String(nextText ?? '');
  const prev = el.textContent ?? '';

  // Always commit exact final text immediately for screen readers & rapid switching.
  el.textContent = target;

  if (prev === target || media.reduced() || typeof el.animate !== 'function') {
    return;
  }

  // Cancel any in-flight roll animation on this element.
  const prevState = state.numStates.get(el);
  if (prevState) {
    prevState.anims.forEach((a) => {
      try {
        a.cancel();
      } catch {
        /* ignore */
      }
    });
    if (prevState.ghost && prevState.ghost.parentNode) {
      prevState.ghost.remove();
    }
    state.numStates.delete(el);
  }

  const rect = el.getBoundingClientRect();
  if (rect.width === 0 && rect.height === 0) return;

  const computed = window.getComputedStyle(el);
  const wasInline = computed.display === 'inline';
  if (wasInline) {
    el.classList.add('optics-num-rolling');
  }

  const anims = [];
  let ghost = null;

  // Render subtle outgoing ghost of previous text (aria-hidden) so cross-roll feels physical.
  if (prev.trim().length > 0 && document.body) {
    ghost = document.createElement('span');
    ghost.className = 'optics-num-ghost';
    ghost.setAttribute('aria-hidden', 'true');
    ghost.textContent = prev;
    ghost.style.left = `${rect.left}px`;
    ghost.style.top = `${rect.top}px`;
    ghost.style.width = `${rect.width}px`;
    ghost.style.height = `${rect.height}px`;
    ghost.style.fontFamily = computed.fontFamily;
    ghost.style.fontSize = computed.fontSize;
    ghost.style.fontWeight = computed.fontWeight;
    ghost.style.fontVariantNumeric = computed.fontVariantNumeric || 'tabular-nums';
    ghost.style.letterSpacing = computed.letterSpacing;
    ghost.style.lineHeight = computed.lineHeight;
    ghost.style.textAlign = computed.textAlign;
    ghost.style.color = computed.color;
    document.body.appendChild(ghost);

    const outAnim = ghost.animate(
      [
        { opacity: 0.92, transform: 'translate3d(0, 0, 0)', filter: 'blur(0px)' },
        { opacity: 0, transform: 'translate3d(0, -8px, 0)', filter: 'blur(2.5px)' },
      ],
      {
        duration: 180,
        easing: 'cubic-bezier(0.2, 0, 0, 1)',
        fill: 'forwards',
      }
    );
    anims.push(outAnim);
    outAnim.finished
      .catch(() => {})
      .finally(() => {
        if (ghost && ghost.parentNode) ghost.remove();
      });
  }

  const inAnim = el.animate(
    [
      { opacity: 0.12, transform: 'translate3d(0, 8px, 0)', filter: 'blur(2.5px)' },
      { opacity: 1, transform: 'translate3d(0, 0, 0)', filter: 'blur(0px)' },
    ],
    {
      duration: 280,
      easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
    }
  );
  anims.push(inAnim);

  state.numStates.set(el, { anims, ghost });

  inAnim.finished
    .catch(() => {})
    .finally(() => {
      if (wasInline) {
        el.classList.remove('optics-num-rolling');
      }
      const cur = state.numStates.get(el);
      if (cur && cur.anims === anims) {
        state.numStates.delete(el);
      }
    });
}

// ---------------- Exported API 5: emitSparkles ----------------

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

  const pal = PALETTES[getThemeName()];
  const baseRgb = pal[tone] || pal.indigo;
  const accentRgb = tone === 'gold' ? pal.indigo : pal.gold;
  const whiteRgb = getThemeName() === 'dark' ? [255, 255, 255] : baseRgb;

  const layer = document.createElement('div');
  layer.className = 'optics-sparkle-layer';
  layer.setAttribute('aria-hidden', 'true');
  document.body.appendChild(layer);
  state.activeSparkleLayers.add(layer);

  // 9 restrained 4-point stars + fine luminous dust motes.
  const count = 9;
  for (let i = 0; i < count; i += 1) {
    const isDust = i % 3 === 2;
    const angle = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.42;
    const distance = isDust ? 20 + Math.random() * 24 : 28 + Math.random() * 28;
    const dx = Math.cos(angle) * distance;
    const dy = Math.sin(angle) * distance - (4 + Math.random() * 6);
    const size = isDust ? 3.5 + Math.random() * 2 : 8 + Math.random() * 4.5;
    const color =
      i % 4 === 0 ? whiteRgb : i % 3 === 1 ? accentRgb : baseRgb;

    const p = document.createElement('span');
    p.className = isDust ? 'optics-sparkle is-dust' : 'optics-sparkle';
    p.style.width = `${size.toFixed(1)}px`;
    p.style.height = `${size.toFixed(1)}px`;
    p.style.background = rgba(color, isDust ? 0.9 : 0.95);
    p.style.boxShadow = `0 0 ${isDust ? 6 : 10}px ${rgba(color, getThemeName() === 'dark' ? 0.65 : 0.35)}`;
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

// ---------------- Exported API 6: mountObservatory ----------------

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
  let simTime = 0;

  let width = 1280;
  let height = 720;
  let dpr = 1;

  // Theme interpolation (0 = dark, 1 = light)
  let themeTarget = initialTheme === 'light' ? 1 : 0;
  let themeBlend = themeTarget;

  // Smoothly damped pointer parallax (-1..1)
  let pxTarget = 0;
  let pyTarget = 0;
  let px = 0;
  let py = 0;

  // Optical refraction ripples
  const ripples = [];

  // Deterministic dust & orbital nodes for calm, balanced composition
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
    { ringIdx: 0, angle: 0.35, speed: 0.042, size: 3.1, tone: 'indigo', trail: 0.42 },
    { ringIdx: 0, angle: 3.55, speed: 0.042, size: 2.3, tone: 'cyan', trail: 0.3 },
    { ringIdx: 1, angle: 1.85, speed: -0.028, size: 3.5, tone: 'gold', trail: 0.5 },
    { ringIdx: 1, angle: 5.05, speed: -0.028, size: 2.2, tone: 'indigo', trail: 0.28 },
    { ringIdx: 2, angle: 2.65, speed: 0.019, size: 2.9, tone: 'cyan', trail: 0.38 },
    { ringIdx: 3, angle: 0.95, speed: -0.014, size: 2.7, tone: 'gold', trail: 0.32 },
  ];

  // Cached soft radial sprites (rebuilt only when theme settles/changes minimally)
  const baseGlow = makeGlowSprite(256);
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

    ctx.clearRect(0, 0, width, height);

    // 1. Dual-temperature optical atmospheric ground wash
    const bgGrad = ctx.createLinearGradient(0, 0, 0, height);
    bgGrad.addColorStop(0, rgba(pal.groundTop, lerp(0.45, 0.35, isLight)));
    bgGrad.addColorStop(0.55, rgba(pal.groundBottom, lerp(0.16, 0.12, isLight)));
    bgGrad.addColorStop(1, rgba(pal.groundBottom, lerp(0.92, 0.9, isLight)));
    ctx.fillStyle = bgGrad;
    ctx.fillRect(0, 0, width, height);

    // 2. Flowing dual-temperature aurora field
    drawAurora(t, isLight);

    // 3. Precision astrolabe concentric rings (offset slightly upward for hero framing)
    const cx = width * 0.5 + px * 10;
    const cy = height * 0.44 + py * 7;
    const minDim = Math.min(width, height);
    const radii = [
      minDim * 0.23,
      minDim * 0.37,
      minDim * 0.54,
      minDim * 0.73,
    ];

    // Subtle hairline meridian crosshairs (broken near center so headline stays open)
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

    // Concentric rings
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

      // Delicate rotating vernier calibration arcs + optical pointer needles
      if (idx === 1 || idx === 2) {
        const arcRot = t * (idx === 1 ? 0.032 : -0.022);
        const arcColor = idx === 1 ? pal.indigo : pal.gold;
        ctx.beginPath();
        ctx.arc(cx + layerShiftX, cy + layerShiftY, rx, arcRot, arcRot + 0.95);
        ctx.strokeStyle = rgba(arcColor, lerp(0.38, 0.28, isLight));
        ctx.lineWidth = 1.35;
        ctx.stroke();

        // Vernier tip bead at leading end of arc
        const tipA = arcRot + 0.95;
        const tipX = cx + layerShiftX + Math.cos(tipA) * rx;
        const tipY = cy + layerShiftY + Math.sin(tipA) * rx;
        ctx.beginPath();
        ctx.arc(tipX, tipY, 2.2, 0, Math.PI * 2);
        ctx.fillStyle = rgba(arcColor, lerp(0.82, 0.62, isLight));
        ctx.fill();

        ctx.beginPath();
        ctx.arc(cx + layerShiftX, cy + layerShiftY, rx, arcRot + Math.PI, arcRot + Math.PI + 0.72);
        ctx.strokeStyle = rgba(pal.cyan, lerp(0.28, 0.22, isLight));
        ctx.lineWidth = 1.1;
        ctx.stroke();
      }

      // Secondary inner dashed optical track on ring 0
      if (idx === 0) {
        ctx.beginPath();
        ctx.setLineDash([2, 8]);
        ctx.arc(cx + layerShiftX, cy + layerShiftY, rx * 0.82, 0, Math.PI * 2);
        ctx.strokeStyle = rgba(pal.ring, lerp(0.11, 0.10, isLight));
        ctx.lineWidth = 0.85;
        ctx.stroke();
        ctx.setLineDash([]);
      }

      // Precision degree ticks on ring 2 (azimuth dial) + cardinal degree readouts
      if (idx === 2) {
        const tickCount = 72;
        const rot = t * 0.008;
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

        // Ultra-subtle cardinal degree numerals on wide viewports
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
            const lx = cx + layerShiftX + Math.cos(c.a) * (rx + 17);
            const ly = cy + layerShiftY + Math.sin(c.a) * (rx + 17);
            ctx.fillText(c.deg, lx, ly);
          }
        }
      }

      ctx.restore();
    });

    // Subtle iris aperture micro-reticle at center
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

    // 5. Orbital iris nodes + constellation arcs + fading trails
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

    // Delicate constellation connection arcs between close orbital nodes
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

    // Draw orbital trails & luminous nodes
    nodePositions.forEach(({ orb, a, r, ox, oy, x, y }) => {
      const rgb = pal[orb.tone] || pal.indigo;
      const trailDir = orb.speed >= 0 ? -1 : 1;
      ctx.beginPath();
      ctx.arc(
        ox,
        oy,
        r,
        a + trailDir * orb.trail,
        a,
        trailDir > 0
      );
      ctx.strokeStyle = rgba(rgb, lerp(0.32, 0.24, isLight));
      ctx.lineWidth = 1.25;
      ctx.stroke();

      // Soft optical halo
      const haloR = orb.size * 5.2;
      const hGrad = ctx.createRadialGradient(x, y, 0, x, y, haloR);
      hGrad.addColorStop(0, rgba(rgb, lerp(0.45, 0.28, isLight)));
      hGrad.addColorStop(1, rgba(rgb, 0));
      ctx.fillStyle = hGrad;
      ctx.beginPath();
      ctx.arc(x, y, haloR, 0, Math.PI * 2);
      ctx.fill();

      // Crisp optical star core
      ctx.beginPath();
      ctx.arc(x, y, orb.size, 0, Math.PI * 2);
      ctx.fillStyle = rgba(isLight ? rgb : [255, 255, 255], lerp(0.95, 0.9, isLight));
      ctx.fill();
    });

    // 6. Interactive optical refraction ripples (from pulse())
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

      // Soft inner glow crest
      const rGrad = ctx.createRadialGradient(
        rp.x, rp.y, Math.max(0, radius - 26),
        rp.x, rp.y, radius + 14
      );
      rGrad.addColorStop(0, rgba(pal.indigo, 0));
      rGrad.addColorStop(0.65, rgba(pal.cyan, fade * lerp(0.22, 0.16, isLight)));
      rGrad.addColorStop(0.85, rgba(pal.gold, fade * lerp(0.14, 0.11, isLight)));
      rGrad.addColorStop(1, rgba(pal.indigo, 0));
      ctx.fillStyle = rGrad;
      ctx.beginPath();
      ctx.arc(rp.x, rp.y, radius + 14, 0, Math.PI * 2);
      ctx.fill();

      // Primary crisp hairline wavefront
      ctx.beginPath();
      ctx.arc(rp.x, rp.y, radius, 0, Math.PI * 2);
      ctx.strokeStyle = rgba(pal.indigo, fade * lerp(0.55, 0.42, isLight));
      ctx.lineWidth = 1.2;
      ctx.stroke();

      // Subtle trailing secondary harmonic ring
      if (radius > 28) {
        ctx.beginPath();
        ctx.arc(rp.x, rp.y, radius * 0.78, 0, Math.PI * 2);
        ctx.strokeStyle = rgba(pal.gold, fade * lerp(0.32, 0.25, isLight));
        ctx.lineWidth = 0.85;
        ctx.stroke();
      }
    }

    // 7. Gentle bottom atmospheric feather so observatory merges seamlessly into canvas
    const featherGrad = ctx.createLinearGradient(0, height * 0.68, 0, height);
    featherGrad.addColorStop(0, rgba(pal.groundBottom, 0));
    featherGrad.addColorStop(1, rgba(pal.groundBottom, 0.96));
    ctx.fillStyle = featherGrad;
    ctx.fillRect(0, height * 0.68, width, height * 0.32);
  }

  function tick(now) {
    rafId = 0;
    if (destroyed || !visible || !pageVisible || media.reduced()) return;

    const dt = lastTime ? Math.min((now - lastTime) / 1000, 0.05) : 0.016;
    lastTime = now;
    simTime += dt;

    // Smooth parallax & theme blending
    px = lerp(px, pxTarget, 1 - Math.exp(-dt * 4.5));
    py = lerp(py, pyTarget, 1 - Math.exp(-dt * 4.5));
    if (Math.abs(themeBlend - themeTarget) > 0.002) {
      themeBlend = lerp(themeBlend, themeTarget, 1 - Math.exp(-dt * 6));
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

  function onPointerMove(e) {
    if (e.pointerType && e.pointerType !== 'mouse' && e.pointerType !== 'pen') return;
    const rect = canvasEl.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    const insideX = clamp((e.clientX - rect.left) / rect.width, 0, 1);
    const insideY = clamp((e.clientY - rect.top) / rect.height, 0, 1);
    pxTarget = (insideX - 0.5) * 2;
    pyTarget = (insideY - 0.5) * 2;
  }

  function onVisibilityChange() {
    pageVisible = document.visibilityState !== 'hidden';
    if (pageVisible && visible && !media.reduced()) {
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
  window.addEventListener('pointermove', onPointerMove, { passive: true });
  document.addEventListener('visibilitychange', onVisibilityChange);

  const visObserver = typeof IntersectionObserver !== 'undefined'
    ? new IntersectionObserver(
      (entries) => {
        const entry = entries[0];
        visible = entry ? entry.isIntersecting : true;
        if (visible && pageVisible && !media.reduced()) {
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

  // Initial sizing & crisp first frame
  resize();
  if (!media.reduced() && visible && pageVisible) {
    startLoop();
  }

  return {
    setTheme(nextTheme) {
      themeTarget = nextTheme === 'light' ? 1 : 0;
      if (media.reduced() || !rafId) {
        themeBlend = themeTarget;
        render(simTime);
      }
    },
    pulse(clientX, clientY) {
      if (destroyed || media.reduced()) return;
      const rect = canvasEl.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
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
      window.removeEventListener('pointermove', onPointerMove);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      unwatchReduced();
      ripples.length = 0;
    },
  };
}
