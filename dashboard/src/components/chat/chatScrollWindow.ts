export const SEGMENT_THRESHOLD = 120;
export const INITIAL_WINDOW_SIZE = 80;
export const EXPAND_STEP = 60;
export const BIDIRECTIONAL_EXPAND_STEP = 50;
export const MAX_RENDERED_WINDOW = 160;
export const AUTO_EXPAND_TOP_THRESHOLD = 400;
export const AUTO_EXPAND_BOTTOM_THRESHOLD = 400;
export const FAR_JUMP_RETURN_DISTANCE = 15;
export const CTRL_F_MAX_EXPAND = 1500;
export const ANCHOR_PINNED_BOTTOM_THRESHOLD = 40;
export const ANCHOR_DRIFT_EPSILON = 0.25;
export const ANCHOR_SCROLL_TOLERANCE = 1.5;
export const ANCHOR_COMPENSATION_GRACE_MS = 160;

export interface VisibleWindow {
  start: number;
  end: number;
}

export interface BidirectionalWindowReconcilePrev {
  length: number;
  firstRef: unknown;
  firstId: string | null;
  windowStart: number;
  windowEnd: number;
}

export interface ReadingPositionAnchor {
  messageId: string | null;
  index: number;
  windowStart: number;
  windowEnd: number;
  scrollTop: number;
}

export interface WindowReconcilePrev {
  length: number;
  firstRef: unknown;
  firstId: string | null;
  visibleStart: number;
}

export interface WindowReconcileNext {
  length: number;
  firstRef: unknown;
  firstId: string | null;
  shiftedFrontMatchesPrev?: boolean;
  sessionChanged?: boolean;
}

export interface AnchorRectLike {
  top: number;
  bottom: number;
  height?: number;
}

export interface AnchorRowLike {
  isConnected?: boolean;
  hasMedia?: boolean;
  hasPendingMedia?: boolean;
  getBoundingClientRect(): AnchorRectLike;
}

export interface ScrollContainerLike {
  scrollTop: number;
  scrollHeight: number;
  clientHeight: number;
  getBoundingClientRect(): AnchorRectLike;
}

export interface AnchorSnapshot<T extends AnchorRowLike = AnchorRowLike> {
  el: T;
  savedRelTop: number;
  expectedScrollTop: number;
  lastCompensatedAt: number;
}

export interface AnchorCompensationResult {
  compensated: boolean;
  delta: number;
  appliedScrollTop: number;
  reason:
    | "no_anchor"
    | "pinned_to_bottom"
    | "user_scrolled"
    | "within_epsilon"
    | "compensated";
}

export function computeInitialVisibleStart(
  totalCount: number,
  threshold = SEGMENT_THRESHOLD,
  initialWindow = INITIAL_WINDOW_SIZE,
): number {
  if (!Number.isFinite(totalCount) || totalCount <= threshold) {
    return 0;
  }
  return Math.max(0, totalCount - initialWindow);
}

export function computeNextVisibleStartOnExpand(
  currentStart: number,
  step = EXPAND_STEP,
): number {
  if (!Number.isFinite(currentStart) || currentStart <= 0) {
    return 0;
  }
  return Math.max(0, currentStart - Math.max(1, step));
}

export function computeVisibleStartForTarget(
  currentStart: number,
  targetIndex: number,
  totalCount: number,
  contextPadding = 10,
): number {
  if (
    !Number.isFinite(targetIndex) ||
    targetIndex < 0 ||
    targetIndex >= totalCount
  ) {
    return currentStart;
  }
  if (targetIndex >= currentStart) {
    return currentStart;
  }
  return Math.max(0, targetIndex - Math.max(0, contextPadding));
}

function isSameFrontRecord(
  aRef: unknown,
  aId: string | null,
  bRef: unknown,
  bId: string | null,
): boolean {
  if (aRef != null && aRef === bRef) return true;
  if (aId != null && aId !== "" && aId === bId) return true;
  return false;
}

export function reconcileVisibleStart(
  prev: WindowReconcilePrev,
  next: WindowReconcileNext,
  threshold = SEGMENT_THRESHOLD,
  initialWindow = INITIAL_WINDOW_SIZE,
): number {
  if (next.length <= threshold) {
    return 0;
  }
  if (next.sessionChanged || prev.length <= 0) {
    return computeInitialVisibleStart(next.length, threshold, initialWindow);
  }
  const sameFront = isSameFrontRecord(
    prev.firstRef,
    prev.firstId,
    next.firstRef,
    next.firstId,
  );
  if (next.length === prev.length) {
    if (sameFront) {
      return Math.max(0, Math.min(prev.visibleStart, next.length - 1));
    }
    return computeInitialVisibleStart(next.length, threshold, initialWindow);
  }
  if (next.length > prev.length) {
    if (sameFront) {
      // Tail append (streaming / new messages): keep mounted start stable.
      return Math.max(0, Math.min(prev.visibleStart, next.length - 1));
    }
    if (next.shiftedFrontMatchesPrev) {
      // Server pagination prepended earlier messages at the front.
      if (prev.visibleStart <= 0) {
        return 0;
      }
      const prepended = next.length - prev.length;
      return Math.max(
        0,
        Math.min(prev.visibleStart + prepended, next.length - 1),
      );
    }
    return computeInitialVisibleStart(next.length, threshold, initialWindow);
  }
  // next.length < prev.length
  if (sameFront) {
    // Tail truncated (e.g. edit & regenerate): clamp safely so tail stays visible.
    return Math.max(
      0,
      Math.min(prev.visibleStart, Math.max(0, next.length - initialWindow)),
    );
  }
  return computeInitialVisibleStart(next.length, threshold, initialWindow);
}

export function computeInitialVisibleWindow(
  totalCount: number,
  threshold = SEGMENT_THRESHOLD,
  initialWindow = INITIAL_WINDOW_SIZE,
): VisibleWindow {
  const safeTotal = Number.isFinite(totalCount) && totalCount > 0 ? Math.floor(totalCount) : 0;
  if (safeTotal <= threshold) {
    return { start: 0, end: safeTotal };
  }
  return {
    start: Math.max(0, safeTotal - initialWindow),
    end: safeTotal,
  };
}

export function expandWindowUpward(
  currentStart: number,
  currentEnd: number,
  totalCount: number,
  step = BIDIRECTIONAL_EXPAND_STEP,
  maxWindow = MAX_RENDERED_WINDOW,
): VisibleWindow {
  const safeTotal = Math.max(0, Math.floor(totalCount));
  const safeStart = Math.max(0, Math.min(currentStart, safeTotal));
  const safeEnd = Math.max(safeStart, Math.min(currentEnd, safeTotal));
  if (safeStart <= 0) {
    return { start: 0, end: Math.min(safeTotal, Math.min(safeEnd, maxWindow)) };
  }
  const nextStart = Math.max(0, safeStart - Math.max(1, step));
  let nextEnd = safeEnd;
  if (nextEnd - nextStart > maxWindow) {
    nextEnd = Math.min(safeTotal, nextStart + maxWindow);
  }
  return { start: nextStart, end: nextEnd };
}

export function expandWindowDownward(
  currentStart: number,
  currentEnd: number,
  totalCount: number,
  step = BIDIRECTIONAL_EXPAND_STEP,
  maxWindow = MAX_RENDERED_WINDOW,
): VisibleWindow {
  const safeTotal = Math.max(0, Math.floor(totalCount));
  const safeStart = Math.max(0, Math.min(currentStart, safeTotal));
  const safeEnd = Math.max(safeStart, Math.min(currentEnd, safeTotal));
  if (safeEnd >= safeTotal) {
    const trimmedStart =
      safeEnd - safeStart > maxWindow ? Math.max(0, safeEnd - maxWindow) : safeStart;
    return { start: trimmedStart, end: safeTotal };
  }
  const nextEnd = Math.min(safeTotal, safeEnd + Math.max(1, step));
  let nextStart = safeStart;
  if (nextEnd - nextStart > maxWindow) {
    nextStart = Math.max(0, nextEnd - maxWindow);
  }
  return { start: nextStart, end: nextEnd };
}

export function computeBoundedWindowForTarget(
  currentStart: number,
  currentEnd: number,
  targetIndex: number,
  totalCount: number,
  threshold = SEGMENT_THRESHOLD,
  initialWindow = INITIAL_WINDOW_SIZE,
): VisibleWindow {
  const safeTotal = Math.max(0, Math.floor(totalCount));
  const safeStart = Math.max(0, Math.min(currentStart, safeTotal));
  const safeEnd = Math.max(safeStart, Math.min(currentEnd, safeTotal));
  if (
    !Number.isFinite(targetIndex) ||
    targetIndex < 0 ||
    targetIndex >= safeTotal
  ) {
    return { start: safeStart, end: safeEnd };
  }
  if (safeTotal <= threshold) {
    return { start: 0, end: safeTotal };
  }
  if (targetIndex >= safeStart && targetIndex < safeEnd) {
    return { start: safeStart, end: safeEnd };
  }
  const half = Math.floor(initialWindow / 2);
  const start = Math.max(
    0,
    Math.min(targetIndex - half, Math.max(0, safeTotal - initialWindow)),
  );
  const end = Math.min(safeTotal, start + initialWindow);
  return { start, end };
}

export function reconcileVisibleWindow(
  prev: BidirectionalWindowReconcilePrev,
  next: WindowReconcileNext,
  threshold = SEGMENT_THRESHOLD,
  initialWindow = INITIAL_WINDOW_SIZE,
  maxWindow = MAX_RENDERED_WINDOW,
): VisibleWindow {
  const safeTotal = Math.max(0, Math.floor(next.length));
  if (safeTotal <= threshold) {
    return { start: 0, end: safeTotal };
  }
  if (next.sessionChanged || prev.length <= 0) {
    return computeInitialVisibleWindow(safeTotal, threshold, initialWindow);
  }
  const sameFront = isSameFrontRecord(
    prev.firstRef,
    prev.firstId,
    next.firstRef,
    next.firstId,
  );
  const prevStart = Math.max(0, Math.min(prev.windowStart, prev.length));
  const prevEnd = Math.max(prevStart, Math.min(prev.windowEnd, prev.length));
  const wasAtTail = prevEnd >= prev.length;

  if (safeTotal === prev.length) {
    if (sameFront) {
      return { start: prevStart, end: prevEnd };
    }
    return computeInitialVisibleWindow(safeTotal, threshold, initialWindow);
  }

  if (safeTotal > prev.length) {
    if (sameFront) {
      if (wasAtTail) {
        const nextEnd = safeTotal;
        const nextStart =
          nextEnd - prevStart > maxWindow
            ? Math.max(0, nextEnd - maxWindow)
            : prevStart;
        return { start: nextStart, end: nextEnd };
      }
      // User is reading an earlier window: keep mounted slice untouched.
      return { start: prevStart, end: prevEnd };
    }
    if (next.shiftedFrontMatchesPrev) {
      const prepended = safeTotal - prev.length;
      if (prevStart <= 0) {
        return {
          start: 0,
          end: Math.min(safeTotal, Math.max(initialWindow, Math.min(prevEnd + prepended, maxWindow))),
        };
      }
      const shiftedStart = Math.min(prevStart + prepended, safeTotal - 1);
      const shiftedEnd = Math.min(
        safeTotal,
        Math.min(prevEnd + prepended, shiftedStart + maxWindow),
      );
      return { start: shiftedStart, end: shiftedEnd };
    }
    return computeInitialVisibleWindow(safeTotal, threshold, initialWindow);
  }

  // safeTotal < prev.length (tail truncated e.g. edit & regenerate)
  if (sameFront) {
    const nextEnd = wasAtTail ? safeTotal : Math.min(prevEnd, safeTotal);
    let nextStart = Math.min(prevStart, Math.max(0, nextEnd - initialWindow));
    if (nextEnd - nextStart > maxWindow) {
      nextStart = Math.max(0, nextEnd - maxWindow);
    }
    return { start: nextStart, end: nextEnd };
  }
  return computeInitialVisibleWindow(safeTotal, threshold, initialWindow);
}

export function shouldShowReturnToReadingPill(
  preJumpIndex: number,
  targetIndex: number,
  targetWasVisibleInViewport: boolean,
  threshold = FAR_JUMP_RETURN_DISTANCE,
): boolean {
  if (!Number.isFinite(preJumpIndex) || preJumpIndex < 0) return false;
  if (!Number.isFinite(targetIndex) || targetIndex < 0) return false;
  if (preJumpIndex === targetIndex) return false;
  return (
    Math.abs(targetIndex - preJumpIndex) > threshold ||
    !targetWasVisibleInViewport
  );
}

export function resolveTargetMessageIndex<
  T extends { id?: string | number | null },
>(messages: readonly T[], messageIdOrIndex: string | number): number {
  if (messageIdOrIndex == null || messageIdOrIndex === "") return -1;
  const targetId = String(messageIdOrIndex);
  const byId = messages.findIndex(
    (msg) => msg.id != null && String(msg.id) === targetId,
  );
  if (byId >= 0) return byId;
  if (
    typeof messageIdOrIndex === "number" &&
    Number.isInteger(messageIdOrIndex) &&
    messageIdOrIndex >= 0 &&
    messageIdOrIndex < messages.length
  ) {
    return messageIdOrIndex;
  }
  return -1;
}

export function distanceFromBottom(scrollEl: ScrollContainerLike): number {
  return Math.max(
    0,
    scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight,
  );
}

export function pickAnchorRow<T extends AnchorRowLike>(
  rows: readonly T[],
  containerRect: AnchorRectLike,
): { el: T; relTop: number } | null {
  const visible: Array<{ row: T; rect: AnchorRectLike }> = [];
  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i];
    if (row.isConnected === false) continue;
    const rect = row.getBoundingClientRect();
    if (
      rect.bottom > containerRect.top + 1 &&
      rect.top < containerRect.bottom - 1
    ) {
      visible.push({ row, rect });
    }
  }
  if (!visible.length) return null;

  const nonMedia = visible.filter(
    (item) => !item.row.hasPendingMedia && !item.row.hasMedia,
  );
  const nonPending = visible.filter((item) => !item.row.hasPendingMedia);
  const candidates = nonMedia.length
    ? nonMedia
    : nonPending.length
    ? nonPending
    : visible;

  const viewportMid =
    containerRect.top + (containerRect.bottom - containerRect.top) / 2;

  let best = candidates[0];
  let bestDist = Infinity;
  for (let i = 0; i < candidates.length; i += 1) {
    const item = candidates[i];
    if (item.rect.top <= viewportMid && item.rect.bottom >= viewportMid) {
      best = item;
      break;
    }
    const rowMid = (item.rect.top + item.rect.bottom) / 2;
    const dist = Math.abs(rowMid - viewportMid);
    if (dist < bestDist) {
      bestDist = dist;
      best = item;
    }
  }

  return {
    el: best.row,
    relTop: best.rect.top - containerRect.top,
  };
}

export function isSelfCompensatedScroll(
  snapshot: AnchorSnapshot | null,
  currentScrollTop: number,
  now = Date.now(),
): boolean {
  if (!snapshot) return false;
  if (now - snapshot.lastCompensatedAt > ANCHOR_COMPENSATION_GRACE_MS) {
    return false;
  }
  return (
    Math.abs(currentScrollTop - snapshot.expectedScrollTop) <=
    ANCHOR_SCROLL_TOLERANCE
  );
}

export function computeAnchorCompensation<T extends AnchorRowLike>(params: {
  snapshot: AnchorSnapshot<T> | null;
  scrollEl: ScrollContainerLike;
  pinnedToBottom?: boolean;
  userScrolledExternally?: boolean;
  now?: number;
}): AnchorCompensationResult {
  const {
    snapshot,
    scrollEl,
    pinnedToBottom = false,
    userScrolledExternally = false,
    now = Date.now(),
  } = params;

  if (!snapshot || snapshot.el.isConnected === false) {
    return {
      compensated: false,
      delta: 0,
      appliedScrollTop: scrollEl.scrollTop,
      reason: "no_anchor",
    };
  }

  if (
    pinnedToBottom &&
    distanceFromBottom(scrollEl) <= ANCHOR_PINNED_BOTTOM_THRESHOLD
  ) {
    return {
      compensated: false,
      delta: 0,
      appliedScrollTop: scrollEl.scrollTop,
      reason: "pinned_to_bottom",
    };
  }

  if (
    userScrolledExternally ||
    Math.abs(scrollEl.scrollTop - snapshot.expectedScrollTop) >
      ANCHOR_SCROLL_TOLERANCE
  ) {
    return {
      compensated: false,
      delta: 0,
      appliedScrollTop: scrollEl.scrollTop,
      reason: "user_scrolled",
    };
  }

  const containerTop = scrollEl.getBoundingClientRect().top;
  const newRelTop = snapshot.el.getBoundingClientRect().top - containerTop;
  const delta = newRelTop - snapshot.savedRelTop;

  if (!Number.isFinite(delta) || Math.abs(delta) <= ANCHOR_DRIFT_EPSILON) {
    return {
      compensated: false,
      delta: 0,
      appliedScrollTop: scrollEl.scrollTop,
      reason: "within_epsilon",
    };
  }

  const nextScrollTop = Math.max(0, scrollEl.scrollTop + delta);
  scrollEl.scrollTop = nextScrollTop;
  snapshot.expectedScrollTop = scrollEl.scrollTop;
  snapshot.lastCompensatedAt = now;

  return {
    compensated: true,
    delta,
    appliedScrollTop: scrollEl.scrollTop,
    reason: "compensated",
  };
}

export function findNearestScrollContainer(
  el: HTMLElement | null,
): HTMLElement | null {
  if (!el || typeof window === "undefined") return null;
  let current: HTMLElement | null = el.parentElement;
  while (current) {
    const style = window.getComputedStyle(current);
    const overflowY = style.overflowY;
    if (
      overflowY === "auto" ||
      overflowY === "scroll" ||
      overflowY === "overlay"
    ) {
      return current;
    }
    current = current.parentElement;
  }
  return el.parentElement;
}
