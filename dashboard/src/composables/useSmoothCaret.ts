import {
  computed,
  onBeforeUnmount,
  reactive,
  ref,
  watch,
  type Ref,
} from "vue";

const MIRROR_STYLE_PROPS = [
  "direction",
  "fontFamily",
  "fontSize",
  "fontStyle",
  "fontVariant",
  "fontWeight",
  "letterSpacing",
  "lineHeight",
  "overflowWrap",
  "paddingBottom",
  "paddingLeft",
  "paddingRight",
  "paddingTop",
  "tabSize",
  "textAlign",
  "textIndent",
  "textTransform",
  "wordBreak",
  "wordSpacing",
] as const;

export interface UseSmoothCaretOptions {
  isComposing: Ref<boolean>;
  disabled: Ref<boolean>;
  textSource: Ref<string>;
}

export function useSmoothCaret(
  textareaRef: Ref<HTMLTextAreaElement | null>,
  options: UseSmoothCaretOptions,
) {
  const isFocused = ref(false);
  const state = reactive({
    visible: false,
    x: 0,
    y: 0,
    height: 19,
    moving: false,
    snapping: true,
  });

  let mirrorEl: HTMLDivElement | null = null;
  let rafId = 0;
  let snapClearRafId = 0;
  let moveTimer: ReturnType<typeof setTimeout> | null = null;
  let resizeObserver: ResizeObserver | null = null;
  let boundEl: HTMLTextAreaElement | null = null;
  let lastX = Number.NaN;
  let lastY = Number.NaN;

  const prefersReducedMotion = () =>
    typeof window !== "undefined" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function ensureMirror(): HTMLDivElement | null {
    if (typeof document === "undefined") return null;
    if (!mirrorEl) {
      mirrorEl = document.createElement("div");
      mirrorEl.setAttribute("aria-hidden", "true");
      mirrorEl.style.position = "fixed";
      mirrorEl.style.top = "-9999px";
      mirrorEl.style.left = "-9999px";
      mirrorEl.style.visibility = "hidden";
      mirrorEl.style.pointerEvents = "none";
      mirrorEl.style.overflow = "hidden";
      mirrorEl.style.whiteSpace = "pre-wrap";
      mirrorEl.style.wordWrap = "break-word";
      mirrorEl.style.boxSizing = "border-box";
      mirrorEl.style.borderWidth = "0px";
      document.body.appendChild(mirrorEl);
    }
    return mirrorEl;
  }

  function markMoving() {
    state.moving = true;
    if (moveTimer) clearTimeout(moveTimer);
    moveTimer = setTimeout(() => {
      state.moving = false;
      moveTimer = null;
    }, 420);
  }

  function clearTimers() {
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
    if (snapClearRafId) {
      cancelAnimationFrame(snapClearRafId);
      snapClearRafId = 0;
    }
    if (moveTimer) {
      clearTimeout(moveTimer);
      moveTimer = null;
    }
  }

  function hideCaret() {
    state.visible = false;
    state.moving = false;
    state.snapping = true;
    lastX = Number.NaN;
    lastY = Number.NaN;
  }

  function measure(instant = false) {
    const el = textareaRef.value;
    if (
      !el ||
      !isFocused.value ||
      options.disabled.value ||
      prefersReducedMotion() ||
      document.activeElement !== el
    ) {
      hideCaret();
      return;
    }

    const start = el.selectionStart ?? 0;
    const end = el.selectionEnd ?? start;
    if (!options.isComposing.value && start !== end) {
      hideCaret();
      return;
    }
    const caretOffset = options.isComposing.value ? end : start;

    const mirror = ensureMirror();
    if (!mirror) return;

    const cs = window.getComputedStyle(el);
    mirror.style.width = `${el.clientWidth}px`;
    for (const prop of MIRROR_STYLE_PROPS) {
      mirror.style[prop] = cs[prop];
    }

    const beforeText = el.value.slice(0, caretOffset);
    mirror.textContent = beforeText;
    const marker = document.createElement("span");
    marker.textContent = "\u200b";
    mirror.appendChild(marker);

    const fontSize = Number.parseFloat(cs.fontSize) || 14;
    const lineHeight = marker.offsetHeight || Number.parseFloat(cs.lineHeight) || 22;
    const caretHeight = Math.max(14, Math.min(lineHeight, Math.round(fontSize * 1.36)));

    const nextX = Math.round(
      (el.offsetLeft + el.clientLeft + marker.offsetLeft - el.scrollLeft) * 10,
    ) / 10;
    const nextY = Math.round(
      (el.offsetTop +
        el.clientTop +
        marker.offsetTop -
        el.scrollTop +
        (lineHeight - caretHeight) / 2) *
        10,
    ) / 10;

    if (nextY + caretHeight < 0 || nextY > el.clientHeight + 2) {
      state.visible = false;
      return;
    }

    const wasVisible = state.visible;
    const moved =
      wasVisible &&
      (Math.abs(nextX - lastX) > 0.25 || Math.abs(nextY - lastY) > 0.25);

    if (instant || !wasVisible) {
      state.snapping = true;
      if (snapClearRafId) cancelAnimationFrame(snapClearRafId);
      snapClearRafId = requestAnimationFrame(() => {
        snapClearRafId = 0;
        state.snapping = false;
      });
    } else {
      state.snapping = false;
    }

    state.x = nextX;
    state.y = nextY;
    state.height = caretHeight;
    state.visible = true;
    lastX = nextX;
    lastY = nextY;

    if (moved) {
      markMoving();
    }
  }

  function scheduleMeasure(instant = false) {
    if (rafId) cancelAnimationFrame(rafId);
    rafId = requestAnimationFrame(() => {
      rafId = 0;
      measure(instant);
    });
  }

  const onFocus = () => {
    isFocused.value = true;
    scheduleMeasure(true);
  };
  const onBlur = () => {
    isFocused.value = false;
    hideCaret();
  };
  const onActivity = () => scheduleMeasure(false);
  const onScroll = () => scheduleMeasure(true);
  const onSelectionChange = () => {
    if (isFocused.value && document.activeElement === textareaRef.value) {
      scheduleMeasure(false);
    }
  };

  function unbind(el: HTMLTextAreaElement | null) {
    if (!el) return;
    el.removeEventListener("focus", onFocus);
    el.removeEventListener("blur", onBlur);
    el.removeEventListener("input", onActivity);
    el.removeEventListener("compositionstart", onActivity);
    el.removeEventListener("compositionupdate", onActivity);
    el.removeEventListener("compositionend", onActivity);
    el.removeEventListener("keydown", onActivity);
    el.removeEventListener("keyup", onActivity);
    el.removeEventListener("pointerup", onActivity);
    el.removeEventListener("click", onActivity);
    el.removeEventListener("scroll", onScroll);
    document.removeEventListener("selectionchange", onSelectionChange);
    resizeObserver?.disconnect();
    resizeObserver = null;
  }

  function bind(el: HTMLTextAreaElement) {
    el.addEventListener("focus", onFocus);
    el.addEventListener("blur", onBlur);
    el.addEventListener("input", onActivity);
    el.addEventListener("compositionstart", onActivity);
    el.addEventListener("compositionupdate", onActivity);
    el.addEventListener("compositionend", onActivity);
    el.addEventListener("keydown", onActivity);
    el.addEventListener("keyup", onActivity);
    el.addEventListener("pointerup", onActivity);
    el.addEventListener("click", onActivity);
    el.addEventListener("scroll", onScroll, { passive: true });
    document.addEventListener("selectionchange", onSelectionChange);
    if (typeof ResizeObserver !== "undefined") {
      let lastWidth = el.clientWidth;
      resizeObserver = new ResizeObserver(() => {
        const nextWidth = el.clientWidth;
        const widthChanged = nextWidth !== lastWidth;
        lastWidth = nextWidth;
        scheduleMeasure(widthChanged);
      });
      resizeObserver.observe(el);
    }
    if (document.activeElement === el) {
      isFocused.value = true;
      scheduleMeasure(true);
    }
  }

  watch(
    textareaRef,
    (el) => {
      if (boundEl === el) return;
      unbind(boundEl);
      boundEl = el;
      if (el) bind(el);
    },
    { immediate: true },
  );

  watch(options.isComposing, () => {
    if (isFocused.value) scheduleMeasure(false);
  });

  watch(options.disabled, (disabled) => {
    if (disabled) hideCaret();
    else if (isFocused.value) scheduleMeasure(true);
  });

  watch(options.textSource, () => {
    if (isFocused.value) scheduleMeasure(false);
  });

  onBeforeUnmount(() => {
    unbind(boundEl);
    boundEl = null;
    clearTimers();
    if (mirrorEl) {
      mirrorEl.remove();
      mirrorEl = null;
    }
  });

  const caretActive = computed(
    () =>
      state.visible &&
      isFocused.value &&
      !options.disabled.value,
  );

  const caretStyle = computed(() => ({
    transform: `translate3d(${state.x}px, ${state.y}px, 0)`,
    height: `${state.height}px`,
  }));

  return {
    caretActive,
    caretMoving: computed(() => state.moving),
    caretSnapping: computed(() => state.snapping),
    caretStyle,
    syncCaret: scheduleMeasure,
  };
}
