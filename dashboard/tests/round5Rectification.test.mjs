import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";

import {
  createHighlighter,
  normalizeLimitedShikiLanguage,
} from "../src/utils/shikiLimitedBundle.js";

const DASHBOARD_ROOT = new URL("../", import.meta.url);

function transpileTsToCjs(source, fileName = "module.ts") {
  return ts.transpileModule(source, {
    fileName,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  }).outputText;
}

function loadTsModule(relPath, extraGlobals = {}, mockRequire = null) {
  const src = readFileSync(new URL(relPath, DASHBOARD_ROOT), "utf8");
  const cjs = transpileTsToCjs(src, relPath).replace(
    /\bimport\.meta\b/g,
    "__importMeta",
  );
  const mod = { exports: {} };
  const context = vm.createContext({
    module: mod,
    exports: mod.exports,
    require:
      mockRequire ||
      ((id) => {
        throw new Error(`Unexpected require(${id}) in ${relPath}`);
      }),
    __importMeta: { env: {} },
    Map,
    Set,
    WeakMap,
    Date,
    Math,
    Number,
    String,
    Array,
    Object,
    Boolean,
    Promise,
    JSON,
    console,
    setTimeout,
    clearTimeout,
    queueMicrotask,
    AbortController,
    ...extraGlobals,
  });
  vm.runInContext(cjs, context, { filename: relPath });
  return mod.exports;
}

function extractTsFunction(source, fnName) {
  const match = source.match(
    new RegExp(`(?:async\\s+)?function\\s+${fnName}\\s*\\(`),
  );
  if (!match || match.index == null) {
    throw new Error(`Could not find function ${fnName}`);
  }
  const start = match.index;
  const openBrace = source.indexOf("{", start);
  let depth = 0;
  let end = openBrace;
  for (let i = openBrace; i < source.length; i += 1) {
    const ch = source[i];
    if (ch === "{") depth += 1;
    else if (ch === "}") {
      depth -= 1;
      if (depth === 0) {
        end = i + 1;
        break;
      }
    }
  }
  return source.slice(start, end);
}

function hexContrastRatio(hexA, hexB) {
  const toLum = (hex) => {
    const clean = hex.replace("#", "");
    const channels = [0, 2, 4].map((offset) => {
      const c = parseInt(clean.slice(offset, offset + 2), 16) / 255;
      return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
  };
  const l1 = toLum(hexA);
  const l2 = toLum(hexB);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

// =========================================================================
// 5A-4: Bidirectional Bounded Sliding Window, Far-Jump & Return Pill
// =========================================================================

test("5A-4: bidirectional bounded window trims bottom on scroll-up and trims top on scroll-down (<=160)", () => {
  const mod = loadTsModule("src/components/chat/chatScrollWindow.ts");
  assert.equal(mod.SEGMENT_THRESHOLD, 120);
  assert.equal(mod.INITIAL_WINDOW_SIZE, 80);
  assert.equal(mod.BIDIRECTIONAL_EXPAND_STEP, 50);
  assert.equal(mod.MAX_RENDERED_WINDOW, 160);

  // <=120 mounts everything
  assert.deepEqual({ ...mod.computeInitialVisibleWindow(120) }, { start: 0, end: 120 });
  // 1000 rows mounts tail-80
  let win = { ...mod.computeInitialVisibleWindow(1000) };
  assert.deepEqual(win, { start: 920, end: 1000 });

  // Scroll upward 5 times by step 50: never exceeds MAX_RENDERED_WINDOW (160)
  win = { ...mod.expandWindowUpward(win.start, win.end, 1000) };
  assert.deepEqual(win, { start: 870, end: 1000 }); // 130 rows
  win = { ...mod.expandWindowUpward(win.start, win.end, 1000) };
  assert.deepEqual(win, { start: 820, end: 980 }); // trimmed bottom to 160 rows!
  assert.ok(win.end - win.start <= 160);
  win = { ...mod.expandWindowUpward(win.start, win.end, 1000) };
  assert.deepEqual(win, { start: 770, end: 930 });
  assert.equal(win.end - win.start, 160);

  // Scroll downward by step 50: expands bottom and trims far top to <=160
  win = { ...mod.expandWindowDownward(win.start, win.end, 1000) };
  assert.deepEqual(win, { start: 820, end: 980 });
  assert.equal(win.end - win.start, 160);
  win = { ...mod.expandWindowDownward(win.start, win.end, 1000) };
  assert.deepEqual(win, { start: 840, end: 1000 });
  assert.ok(win.end - win.start <= 160);
});

test("5A-4: centered far-distance jump mounts ONLY 80 rows instead of 1000 and return pill triggers", () => {
  const mod = loadTsModule("src/components/chat/chatScrollWindow.ts");

  // Jump from tail [920, 1000) to row 5 on 1000-row session -> [0, 80) = 80 rows!
  const jumpNearStart = { ...mod.computeBoundedWindowForTarget(920, 1000, 5, 1000) };
  assert.deepEqual(jumpNearStart, { start: 0, end: 80 });
  assert.equal(jumpNearStart.end - jumpNearStart.start, 80);

  // Jump to middle row 500 -> centered [460, 540) = 80 rows!
  const jumpMid = { ...mod.computeBoundedWindowForTarget(920, 1000, 500, 1000) };
  assert.deepEqual(jumpMid, { start: 460, end: 540 });
  assert.equal(jumpMid.end - jumpMid.start, 80);

  // Jump to row already in window -> unchanged
  const inWindow = { ...mod.computeBoundedWindowForTarget(460, 540, 490, 1000) };
  assert.deepEqual(inWindow, { start: 460, end: 540 });

  // Return-to-reading-position pill criteria
  assert.equal(mod.shouldShowReturnToReadingPill(980, 5, false), true);
  assert.equal(mod.shouldShowReturnToReadingPill(100, 120, true), true); // |120-100| = 20 > 15
  assert.equal(mod.shouldShowReturnToReadingPill(100, 105, false), true); // outside viewport
  assert.equal(mod.shouldShowReturnToReadingPill(100, 105, true), false); // nearby & visible
  assert.equal(mod.shouldShowReturnToReadingPill(100, 100, false), false); // same row
});

test("5A-4: reconcileVisibleWindow keeps streaming tail bounded <=160 and preserves mid-history reading window", () => {
  const mod = loadTsModule("src/components/chat/chatScrollWindow.ts");
  const first = { id: "m-0" };

  // Streaming at tail when window is already 160 rows -> advances start gently so DOM stays <=160
  const streamed = {
    ...mod.reconcileVisibleWindow(
      { length: 500, firstRef: first, firstId: "m-0", windowStart: 340, windowEnd: 500 },
      { length: 505, firstRef: first, firstId: "m-0" },
    ),
  };
  assert.deepEqual(streamed, { start: 345, end: 505 });
  assert.equal(streamed.end - streamed.start, 160);

  // New messages arrive while user is reading mid-history [100, 220) -> window untouched!
  const midReading = {
    ...mod.reconcileVisibleWindow(
      { length: 500, firstRef: first, firstId: "m-0", windowStart: 100, windowEnd: 220 },
      { length: 505, firstRef: first, firstId: "m-0" },
    ),
  };
  assert.deepEqual(midReading, { start: 100, end: 220 });
});

// =========================================================================
// 5C-2: Quote-Jump Timeout Cancels In-Flight Pagination Cleanly
// =========================================================================

test("5C-2: scrollToMessage aborts in-flight loadEarlierMessages on timeout and on superseding jump", async () => {
  const chatSrc = readFileSync(
    new URL("src/components/chat/Chat.vue", DASHBOARD_ROOT),
    "utf8",
  );
  const scrollSrc = extractTsFunction(chatSrc, "scrollToMessage");
  const cjs = transpileTsToCjs(scrollSrc, "scrollToMessage.ts");

  const capturedSignals = [];
  const toastErrors = [];
  const toastInfos = [];

  const context = vm.createContext({
    AbortController,
    Date,
    Promise,
    Math,
    Number,
    String,
    Array,
    Object,
    Boolean,
    CSS: { escape: (v) => String(v) },
    window: { setTimeout, clearTimeout },
    __ASTRBOT_QUOTE_JUMP_TIMEOUT_MS__: 60,
    currSessionId: { value: "s1" },
    quoteJumpSeq: 0,
    activeQuoteJumpCancel: null,
    quoteJumpSavedStick: null,
    quoteJumpUserScrolled: false,
    shouldStickToBottom: { value: true },
    activeMessages: { value: [{ id: "m-last" }] },
    paginationBySession: {
      s1: { loading: false, has_more: true, error: null },
    },
    messagesContainer: { value: null },
    toast: {
      error: (m) => toastErrors.push(m),
      info: (m) => toastInfos.push(m),
    },
    tm: (k) => k,
    nextTick: () => Promise.resolve(),
    waitForPaginationIdle: () => Promise.resolve("idle"),
    loadEarlierMessages: (_sid, opts) => {
      capturedSignals.push(opts?.signal || null);
      // Hang indefinitely until aborted so timeout triggers
      return new Promise((resolve) => {
        opts?.signal?.addEventListener("abort", () => resolve(), { once: true });
      });
    },
  });

  vm.runInContext(cjs, context, { filename: "scrollToMessage.ts" });

  // 1. Timeout must abort the in-flight AbortSignal and emit jumpTimeout
  await context.scrollToMessage("missing-target");
  assert.equal(capturedSignals.length, 1);
  assert.ok(capturedSignals[0], "loadEarlierMessages must receive AbortSignal");
  assert.equal(
    capturedSignals[0].aborted,
    true,
    "timed-out quote jump must abort in-flight loadEarlierMessages signal",
  );
  assert.deepEqual(toastErrors, ["reply.jumpTimeout"]);

  // 2. Superseding jump must immediately abort the earlier jump's signal
  context.__ASTRBOT_QUOTE_JUMP_TIMEOUT_MS__ = 5000;
  const firstJump = context.scrollToMessage("missing-1");
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(capturedSignals.length, 2);
  assert.equal(capturedSignals[1].aborted, false);

  context.activeMessages.value.push({ id: "found-2" });
  await context.scrollToMessage("found-2");
  await firstJump;
  assert.equal(
    capturedSignals[1].aborted,
    true,
    "superseding jump must abort prior in-flight pagination signal",
  );
});

// =========================================================================
// 5B-2: Shiki Lazy Per-Language Loader & Single-Language ThemeAwareMarkdownCodeBlock
// =========================================================================

test("5B-2: Shiki lazy loader isolates per-language chunks and ThemeAwareMarkdownCodeBlock uses single-lang + active theme", async () => {
  const hl = await createHighlighter({ themes: ["github-light"] });
  assert.ok(!hl.getLoadedLanguages().includes("python"));
  assert.ok(!hl.getLoadedLanguages().includes("rust"));

  await hl.loadLanguage("python");
  assert.ok(hl.getLoadedLanguages().includes("python"));
  assert.ok(!hl.getLoadedLanguages().includes("rust"));
  assert.ok(!hl.getLoadedLanguages().includes("java"));
  assert.equal(normalizeLimitedShikiLanguage("py"), "python");

  const blockSrc = readFileSync(
    new URL("src/components/shared/ThemeAwareMarkdownCodeBlock.vue", DASHBOARD_ROOT),
    "utf8",
  );
  assert.doesNotMatch(
    blockSrc,
    /LIMITED_SHIKI_PRELOAD_LANGS/,
    "ThemeAwareMarkdownCodeBlock must not preload all 32 Shiki languages",
  );
  assert.match(blockSrc, /normalizeLimitedShikiLanguage/);
  assert.match(blockSrc, /SHIKI_THEMES/);
  assert.match(blockSrc, /wordWrap/);
  assert.match(blockSrc, /code-block-copy-badge/);
  // Regression guard: `...attrs` must precede darkTheme/lightTheme/themes so
  // markstream-vue defaults (vitesse-*) can never override active GitHub theme.
  const bindingsMatch = blockSrc.match(/forwardedBindings\s*=\s*computed\(\(\)\s*=>\s*\(\{([\s\S]*?)\}\)\)/);
  assert.ok(bindingsMatch, "forwardedBindings computed must exist");
  const bindingsBody = bindingsMatch[1];
  assert.ok(
    bindingsBody.indexOf("...attrs") < bindingsBody.indexOf("darkTheme:") &&
      bindingsBody.indexOf("...attrs") < bindingsBody.indexOf("lightTheme:") &&
      bindingsBody.indexOf("...attrs") < bindingsBody.indexOf("themes:"),
    "...attrs must precede darkTheme/lightTheme/themes in ThemeAwareMarkdownCodeBlock",
  );
  // Regression guard: .code-block-ux-controls must not overlay <pre> with position: absolute
  const uxControlsBlock = blockSrc.match(/\.code-block-ux-controls\s*\{([\s\S]*?)\}/);
  assert.ok(uxControlsBlock, ".code-block-ux-controls style block must exist");
  assert.doesNotMatch(
    uxControlsBlock[1],
    /position\s*:\s*absolute/,
    ".code-block-ux-controls must not overlap code lines with position: absolute",
  );

  const workspaceSrc = readFileSync(
    new URL("src/components/chat/WorkspaceFilesPanel.vue", DASHBOARD_ROOT),
    "utf8",
  );
  assert.match(
    workspaceSrc,
    /ensureShikiLanguages/,
    "WorkspaceFilesPanel must load requested file language on demand",
  );
});

// =========================================================================
// 5C-2: ConsoleDisplayer & liveLogHub Backend Restart Epoch Reset
// =========================================================================

test("5C-2: liveLogHub detects backend epoch change and resets stale lastEventId cleanly", () => {
  const createdSources = [];
  class FakeEventSource {
    constructor(url, init) {
      this.url = url;
      this.init = init;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      this.closed = false;
      createdSources.push(this);
    }
    close() {
      this.closed = true;
    }
  }

  const hubMod = loadTsModule(
    "src/utils/liveLogHub.ts",
    {},
    (id) => {
      if (id === "event-source-polyfill") return { EventSourcePolyfill: FakeEventSource };
      if (id === "../api/http") {
        return {
          getToken: () => "tok-1",
          getStoredUsername: () => "admin",
        };
      }
      if (id === "./sessionBoundary.js") {
        return {
          getAuthGeneration: () => 1,
          observeSession: () => ({ check: () => true, dispose: () => {} }),
        };
      }
      throw new Error(`Unexpected require: ${id}`);
    },
  );

  const hub = hubMod.createLiveLogHub({
    EventSourceCtor: FakeEventSource,
    getToken: () => "tok-1",
    getUser: () => "admin",
    getAuthGeneration: () => 1,
    isHidden: () => false,
    addVisibilityListener: () => () => {},
    observeSession: () => ({ check: () => true, dispose: () => {} }),
  });

  const received = [];
  const sub = hub.subscribe("/api/live-log", {
    onMessage: (ev) => received.push(ev),
  });

  const src = createdSources[0];
  src.onopen?.();
  src.onmessage?.({
    data: JSON.stringify({ epoch: "ep1", seq: 1, data: "before restart 1" }),
    lastEventId: "ep1:1",
  });
  src.onmessage?.({
    data: JSON.stringify({ epoch: "ep1", seq: 2, data: "before restart 2" }),
    lastEventId: "ep1:2",
  });
  assert.equal(sub.getLastEventId(), "ep1:2");
  assert.equal(received[1].epochChanged, false);

  // Backend restarts with new epoch "ep2" and seq resetting back to 1
  src.onmessage?.({
    data: JSON.stringify({ epoch: "ep2", seq: 1, data: "after restart 1" }),
    lastEventId: "ep2:1",
  });
  assert.equal(received[2].epochChanged, true);
  assert.equal(received[2].serverEpoch, "ep2");
  assert.equal(sub.getLastEventId(), "ep2:1");

  sub.close();
});

test("5C-2: ConsoleDisplayer resets stale dedup state on backend epoch change so zero post-restart logs are dropped", () => {
  const consoleSrc = readFileSync(
    new URL("src/components/shared/ConsoleDisplayer.vue", DASHBOARD_ROOT),
    "utf8",
  );
  const resetStart = consoleSrc.indexOf("resetDedupForEpoch(nextEpoch");
  const processEnd = consoleSrc.indexOf("async fetchLogHistory(", resetStart);
  assert.ok(resetStart > 0 && processEnd > resetStart);
  const methodsBlock = consoleSrc.slice(resetStart, processEnd);

  const ctx = vm.createContext({
    markRaw: (v) => v,
    Map,
    Set,
    Number,
    String,
    Math,
    Infinity,
    document: {
      createDocumentFragment: () => ({
        childNodes: [],
        appendChild(node) {
          this.childNodes.push(node);
        },
      }),
    },
  });
  const methods = vm.runInContext(`({ ${methodsBlock} })`, ctx);

  const appended = [];
  const state = {
    isUnmounted: false,
    logKeys: new Map(),
    localLogCache: [],
    maxLogCacheLength: 1000,
    nextLogId: 1,
    serverLogEpoch: null,
    lastEventId: "ep1:3",
    $refs: {
      term: {
        scrollHeight: 100,
        scrollTop: 100,
        clientHeight: 100,
        firstElementChild: null,
      },
    },
    isLogVisible: () => true,
    buildLogElement: (row) => row,
    appendLogBatch: (_term, frag) => appended.push(...frag.childNodes),
    refreshDisplay: () => {},
    ...methods,
  };

  // Pre-restart epoch "ep1" with seq 1, 2, 3
  state.processNewLogs([
    { epoch: "ep1", seq: 1, time: 1000, level: "INFO", data: "boot-1" },
    { epoch: "ep1", seq: 2, time: 1001, level: "INFO", data: "boot-2" },
    { epoch: "ep1", seq: 3, time: 1002, level: "INFO", data: "boot-3" },
  ]);
  assert.equal(state.localLogCache.length, 3);
  assert.equal(state.serverLogEpoch, "ep1");

  // Duplicate in same epoch is skipped
  state.processNewLogs([
    { epoch: "ep1", seq: 2, time: 1001, level: "INFO", data: "boot-2" },
  ]);
  assert.equal(state.localLogCache.length, 3);

  // Backend restarts with new epoch "ep2" and seq restarts from 1, 2, 3
  state.processNewLogs([
    { epoch: "ep2", seq: 1, time: 1010, level: "INFO", data: "reboot-1" },
    { epoch: "ep2", seq: 2, time: 1011, level: "INFO", data: "reboot-2" },
    { epoch: "ep2", seq: 3, time: 1012, level: "INFO", data: "reboot-3" },
  ]);
  assert.equal(state.serverLogEpoch, "ep2");
  assert.equal(
    state.localLogCache.length,
    6,
    "zero post-restart logs should be dropped when seq resets in new epoch",
  );
  assert.deepEqual(
    state.localLogCache.slice(3).map((r) => r.data),
    ["reboot-1", "reboot-2", "reboot-3"],
  );

  // Duplicate within new epoch "ep2" is still deduplicated
  state.processNewLogs([
    { epoch: "ep2", seq: 1, time: 1010, level: "INFO", data: "reboot-1" },
  ]);
  assert.equal(state.localLogCache.length, 6);

  // Regression guard: pre-restart rows remain tracked under archived keys in logKeys
  // after epoch reset so refreshDisplay() ring-buffer checks never drop pre-restart logs!
  for (const row of state.localLogCache) {
    assert.ok(
      row._cacheKey && state.logKeys.has(row._cacheKey),
      `row ${row.data} must remain tracked in logKeys after epoch reset`,
    );
  }
});

// =========================================================================
// 5C-1 / 5C-2: Dark-Mode Contrast, Lightbox, PluginViewPage, BOM & Version
// =========================================================================

test("5C-1/5C-2: dark-mode solid button ink meets >=4.5:1 WCAG AA, PluginViewPage focus restore, and zero UTF-8 BOM", () => {
  const irisCss = readFileSync(new URL("public/iris.css", DASHBOARD_ROOT), "utf8");
  assert.match(irisCss, /--obs-on-accent-dark:\s*#08090D/i);
  assert.match(irisCss, /html\s+body\s+\.v-theme--PurpleThemeDark\s*\{[\s\S]*?--v-theme-on-primary:\s*8,\s*9,\s*13/);
  assert.match(irisCss, /--v-theme-on-primary:\s*8,\s*9,\s*13/);
  assert.match(irisCss, /--v-theme-on-error:\s*8,\s*9,\s*13/);
  assert.match(irisCss, /--v-theme-on-success:\s*8,\s*9,\s*13/);
  assert.match(irisCss, /--v-theme-on-warning:\s*8,\s*9,\s*13/);

  const darkAccents = {
    indigo: "#94A4FF",
    error: "#FF7A59",
    success: "#3DD68C",
    warning: "#F5A524",
    cyan: "#63E6F0",
  };
  for (const [name, bg] of Object.entries(darkAccents)) {
    const ratio = hexContrastRatio("#08090D", bg);
    assert.ok(
      ratio >= 4.5,
      `Dark-mode ${name} (${bg}) with #08090D ink must be >=4.5:1, got ${ratio.toFixed(2)}:1`,
    );
  }

  const pluginViewSrc = readFileSync(
    new URL("src/views/PluginViewPage.vue", DASHBOARD_ROOT),
    "utf8",
  );
  assert.match(pluginViewSrc, /paletteOpenedFromIframe/);
  assert.match(pluginViewSrc, /astrbot:plugin:focusRestore/);
  assert.match(pluginViewSrc, /plugin-view-skeleton/);

  const listSrc = readFileSync(
    new URL("src/components/chat/ChatMessageList.vue", DASHBOARD_ROOT),
    "utf8",
  );
  assert.match(listSrc, /newer-messages-bar/);
  assert.match(listSrc, /ArrowLeft/);
  assert.match(listSrc, /ArrowRight/);
  assert.match(listSrc, /handleLightboxWheel/);
  assert.match(listSrc, /toggleLightboxDoubleClickZoom/);

  // Verify zero UTF-8 BOM on all edited/created files and version preserved
  const touchedFiles = [
    "public/iris.css",
    "src/utils/shikiLimitedBundle.js",
    "src/utils/shiki.js",
    "src/components/shared/ThemeAwareMarkdownCodeBlock.vue",
    "src/components/chat/chatScrollWindow.ts",
    "src/components/chat/ChatMessageList.vue",
    "src/components/chat/Chat.vue",
    "src/components/chat/StandaloneChat.vue",
    "src/composables/useMessages.ts",
    "src/views/PluginViewPage.vue",
    "src/utils/liveLogHub.ts",
    "src/components/shared/ConsoleDisplayer.vue",
    "src/i18n/locales/zh-CN/features/chat.json",
    "src/i18n/locales/en-US/features/chat.json",
    "src/i18n/locales/ja-JP/features/chat.json",
    "src/i18n/locales/ru-RU/features/chat.json",
    "tests/shikiLimitedBundle.test.mjs",
    "tests/round5Rectification.test.mjs",
  ];
  for (const rel of touchedFiles) {
    const buf = readFileSync(new URL(rel, DASHBOARD_ROOT));
    assert.ok(
      !(buf.length >= 3 && buf[0] === 0xef && buf[1] === 0xbb && buf[2] === 0xbf),
      `${rel} must not contain UTF-8 BOM`,
    );
  }

  const versionText = readFileSync(
    new URL("public/assets/version", DASHBOARD_ROOT),
    "utf8",
  ).trim();
  assert.equal(versionText, "v4.29.4");
});

test("5A-4/5C-1 regression: returnToReadingPosition reconciles shifted window after earlier-page prepend and stream error activates failed lifecycle", async () => {
  const chatSrc = readFileSync(
    new URL("src/components/chat/Chat.vue", DASHBOARD_ROOT),
    "utf8",
  );
  const returnSrc = extractTsFunction(chatSrc, "returnToReadingPosition");
  const cjs = transpileTsToCjs(returnSrc, "returnToReadingPosition.ts");

  const setWindowCalls = [];
  const scrolledIds = [];
  const messages = Array.from({ length: 300 }, (_, i) => ({ id: `m-${i}` }));
  const context = vm.createContext({
    CSS: { escape: (v) => String(v) },
    Math,
    Number,
    String,
    Array,
    Promise,
    nextTick: () => Promise.resolve(),
    activeMessages: { value: messages },
    returnReadingAnchor: {
      value: {
        messageId: "m-290",
        index: 190, // stale pre-prepend index (100 earlier rows were prepended!)
        windowStart: 120,
        windowEnd: 200,
        scrollTop: 500,
      },
    },
    messageListRef: {
      value: {
        setVisibleWindow: async (start, end) => {
          setWindowCalls.push({ start, end });
        },
      },
    },
    messagesContainer: {
      value: {
        scrollTop: 0,
        querySelector: (sel) => ({
          scrollIntoView: () => scrolledIds.push(sel),
        }),
      },
    },
  });
  vm.runInContext(cjs, context, { filename: "returnToReadingPosition.ts" });

  await context.returnToReadingPosition();
  assert.equal(setWindowCalls.length, 1);
  assert.ok(
    setWindowCalls[0].start <= 290 && setWindowCalls[0].end > 290,
    `reconciled window [${setWindowCalls[0].start}, ${setWindowCalls[0].end}) must contain shifted m-290`,
  );
  assert.deepEqual(scrolledIds, ['[data-message-id="m-290"]']);

  const useMessagesSrc = readFileSync(
    new URL("src/composables/useMessages.ts", DASHBOARD_ROOT),
    "utf8",
  );
  assert.match(
    useMessagesSrc,
    /if\s*\(msgType === "error"\)\s*\{[\s\S]*?streamErrorBySession\[connection\.sessionId\]/,
    "SSE/WS error payload must activate failed stream lifecycle pill",
  );
});
