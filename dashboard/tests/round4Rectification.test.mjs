import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";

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

function loadTsModule(relPath, extraGlobals = {}) {
  const src = readFileSync(new URL(relPath, DASHBOARD_ROOT), "utf8");
  const cjs = transpileTsToCjs(src, relPath).replace(
    /\bimport\.meta\b/g,
    "__importMeta",
  );
  const mod = { exports: {} };
  const context = vm.createContext({
    module: mod,
    exports: mod.exports,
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
    ...extraGlobals,
  });
  vm.runInContext(cjs, context, { filename: relPath });
  return mod.exports;
}

// =========================================================================
// N01-A: Segmented Tail-Window Rendering Helpers & Component Contracts
// =========================================================================

test("N01-A: segmented tail-window renders <=120 rows in full and >120 rows as tail-80 window", () => {
  const mod = loadTsModule("src/components/chat/chatScrollWindow.ts");
  assert.equal(mod.SEGMENT_THRESHOLD, 120);
  assert.equal(mod.INITIAL_WINDOW_SIZE, 80);
  assert.equal(mod.EXPAND_STEP, 60);

  for (const count of [0, 1, 50, 100, 120]) {
    assert.equal(
      mod.computeInitialVisibleStart(count),
      0,
      `count=${count} must mount all rows with zero overhead`,
    );
  }
  assert.equal(mod.computeInitialVisibleStart(121), 41);
  assert.equal(mod.computeInitialVisibleStart(1000), 920);
  assert.equal(mod.computeInitialVisibleStart(5000), 4920);
});

test("N01-A: upward expand steps by 60 and ensureMessageRendered includes target index", () => {
  const mod = loadTsModule("src/components/chat/chatScrollWindow.ts");

  // Upward expansion step
  let start = mod.computeInitialVisibleStart(1000);
  assert.equal(start, 920);
  start = mod.computeNextVisibleStartOnExpand(start);
  assert.equal(start, 860);
  assert.equal(mod.computeNextVisibleStartOnExpand(40), 0);
  assert.equal(mod.computeNextVisibleStartOnExpand(0), 0);

  // Target index inclusion
  const messages = Array.from({ length: 1000 }, (_, i) => ({ id: `m-${i}` }));
  const targetIdx = mod.resolveTargetMessageIndex(messages, "m-150");
  assert.equal(targetIdx, 150);
  const expandedStart = mod.computeVisibleStartForTarget(920, targetIdx, 1000);
  assert.ok(expandedStart <= targetIdx, "visibleStartIndex must include target index");
  assert.equal(expandedStart, 140);

  // Target already within mounted window does not change visibleStartIndex
  assert.equal(mod.computeVisibleStartForTarget(920, 950, 1000), 920);

  // Numeric index fallback and out-of-range safety
  const noIdMessages = Array.from({ length: 200 }, () => ({}));
  assert.equal(mod.resolveTargetMessageIndex(noIdMessages, 25), 25);
  assert.equal(mod.resolveTargetMessageIndex(noIdMessages, 999), -1);
  assert.equal(mod.computeVisibleStartForTarget(120, -1, 200), 120);
});

test("N01-A: reconcileVisibleStart handles tail append, server prepend, truncation, and session switch", () => {
  const mod = loadTsModule("src/components/chat/chatScrollWindow.ts");
  const firstA = { id: "a-0" };
  const firstB = { id: "b-0" };

  // Initial load from empty -> 1000 rows
  assert.equal(
    mod.reconcileVisibleStart(
      { length: 0, firstRef: null, firstId: null, visibleStart: 0 },
      { length: 1000, firstRef: firstA, firstId: "a-0" },
    ),
    920,
  );

  // Streaming / new message append at tail preserves visibleStart
  assert.equal(
    mod.reconcileVisibleStart(
      { length: 1000, firstRef: firstA, firstId: "a-0", visibleStart: 920 },
      { length: 1002, firstRef: firstA, firstId: "a-0" },
    ),
    920,
  );

  // Server pagination prepend while visibleStart === 0 stays at 0
  assert.equal(
    mod.reconcileVisibleStart(
      { length: 200, firstRef: firstA, firstId: "a-0", visibleStart: 0 },
      {
        length: 220,
        firstRef: firstB,
        firstId: "b-0",
        shiftedFrontMatchesPrev: true,
      },
    ),
    0,
  );

  // Server pagination prepend while visibleStart > 0 shifts by +delta
  assert.equal(
    mod.reconcileVisibleStart(
      { length: 200, firstRef: firstA, firstId: "a-0", visibleStart: 120 },
      {
        length: 220,
        firstRef: firstB,
        firstId: "b-0",
        shiftedFrontMatchesPrev: true,
      },
    ),
    140,
  );

  // Session switch resets window to tail-80
  assert.equal(
    mod.reconcileVisibleStart(
      { length: 500, firstRef: firstA, firstId: "a-0", visibleStart: 100 },
      { length: 300, firstRef: firstB, firstId: "b-0", sessionChanged: true },
    ),
    220,
  );

  // Tail truncation (edit & regenerate) clamps safely
  assert.equal(
    mod.reconcileVisibleStart(
      { length: 300, firstRef: firstA, firstId: "a-0", visibleStart: 220 },
      { length: 250, firstRef: firstA, firstId: "a-0" },
    ),
    170,
  );
});

test("N01-A: ChatMessageList, Chat, and StandaloneChat wire segmented window, ensureMessageRendered, role=log, and non-blocking Ctrl+F", () => {
  const listSrc = readFileSync(
    new URL("src/components/chat/ChatMessageList.vue", DASHBOARD_ROOT),
    "utf8",
  );
  const chatSrc = readFileSync(
    new URL("src/components/chat/Chat.vue", DASHBOARD_ROOT),
    "utf8",
  );
  const standaloneSrc = readFileSync(
    new URL("src/components/chat/StandaloneChat.vue", DASHBOARD_ROOT),
    "utf8",
  );

  assert.match(listSrc, /defineExpose\(\{[\s\S]*ensureMessageRendered/);
  assert.match(listSrc, /role="log"/);
  assert.match(listSrc, /handleFindKeydown/);
  assert.doesNotMatch(
    listSrc.slice(
      listSrc.indexOf("function handleFindKeydown"),
      listSrc.indexOf("function detachScrollListeners"),
    ),
    /preventDefault\s*\(/,
    "Ctrl+F handler must be non-blocking (never call preventDefault)",
  );

  assert.match(chatSrc, /ref="messageListRef"/);
  assert.match(chatSrc, /messageListRef\.value\?\.ensureMessageRendered/);
  assert.match(
    chatSrc,
    /useInstantJump/,
    "Chat.vue scrollToMessage must use instant jump + RAF settle for cross-window quote jumps",
  );
  assert.match(
    listSrc,
    /const preAnchor = scrollEl/,
    "ChatMessageList.vue applyWindowExpansion must lock to pre-expansion DOM anchor row",
  );
  assert.match(
    listSrc,
    /INLINE_MEDIA_MARKUP_RE/,
    "ChatMessageList.vue hasMediaPart must also disable content-visibility on inline markdown media",
  );
  assert.match(standaloneSrc, /defineExpose\(\{[\s\S]*ensureMessageRendered/);
  assert.match(standaloneSrc, /role="log"/);
  assert.match(
    standaloneSrc,
    /earlier-messages-bar[\s\S]*<div ref="messagesListRef" class="message-list" role="log">/,
    "StandaloneChat.vue must keep earlier-messages-bar outside role=log",
  );
});

// =========================================================================
// N01-B: Scroll-Up Mixed-Media Anchor Compensation
// =========================================================================

test("N01-B: scroll-anchor drift of +2719.91px above anchor row is compensated to 0.0px", () => {
  const mod = loadTsModule("src/components/chat/chatScrollWindow.ts");

  let scrollTop = 1000;
  let totalAboveGrowth = 0;
  const containerTop = 40;
  const initialAnchorDocTop = 1290; // relTop = 1290 - 1000 = 290

  const scrollEl = {
    get scrollTop() {
      return scrollTop;
    },
    set scrollTop(v) {
      scrollTop = v;
    },
    get scrollHeight() {
      return 4000 + totalAboveGrowth;
    },
    clientHeight: 700,
    getBoundingClientRect: () => ({ top: containerTop, bottom: containerTop + 700 }),
  };

  const anchorRow = {
    isConnected: true,
    hasMedia: false,
    hasPendingMedia: false,
    getBoundingClientRect: () => {
      const top = containerTop + (initialAnchorDocTop + totalAboveGrowth - scrollTop);
      return { top, bottom: top + 90 };
    },
  };

  const mediaRowAbove = {
    isConnected: true,
    hasMedia: true,
    hasPendingMedia: true,
    getBoundingClientRect: () => {
      const top = containerTop + 40;
      return { top, bottom: top + 120 };
    },
  };

  // pickAnchorRow prefers stable non-media text row over loading media row
  const picked = mod.pickAnchorRow([mediaRowAbove, anchorRow], scrollEl.getBoundingClientRect());
  assert.ok(picked);
  assert.equal(picked.el, anchorRow);
  assert.equal(picked.relTop, 290);

  const snapshot = {
    el: picked.el,
    savedRelTop: picked.relTop,
    expectedScrollTop: scrollEl.scrollTop,
    lastCompensatedAt: 0,
  };

  // Simulate 6 slow images + 1 audio + 1 video expanding incrementally by +2719.91px total
  const increments = [380, 410.5, 360.25, 420.16, 390, 405, 84, 270];
  let now = 1000;
  for (const inc of increments) {
    totalAboveGrowth += inc;
    now += 50;
    const res = mod.computeAnchorCompensation({
      snapshot,
      scrollEl,
      pinnedToBottom: false,
      now,
    });
    assert.equal(res.compensated, true);
    assert.equal(
      mod.isSelfCompensatedScroll(snapshot, scrollEl.scrollTop, now + 16),
      true,
      "async scroll event from our own compensation must be recognized",
    );
  }

  const finalRelTop =
    anchorRow.getBoundingClientRect().top - scrollEl.getBoundingClientRect().top;
  const drift = Math.abs(finalRelTop - snapshot.savedRelTop);
  assert.ok(
    drift <= 0.01,
    `expected ~0px drift after +${totalAboveGrowth.toFixed(2)}px growth, got ${drift}px`,
  );
  assert.ok(Math.abs(scrollTop - (1000 + 2719.91)) < 0.01);
});

test("N01-B: anchor compensation is ignored when pinned to bottom or on user-initiated scroll", () => {
  const mod = loadTsModule("src/components/chat/chatScrollWindow.ts");

  // 1. Pinned to bottom (distanceFromBottom <= 40)
  const pinnedScrollEl = {
    scrollTop: 3300,
    scrollHeight: 4000,
    clientHeight: 700,
    getBoundingClientRect: () => ({ top: 0, bottom: 700 }),
  };
  const anchorEl = {
    isConnected: true,
    getBoundingClientRect: () => ({ top: 550, bottom: 630 }),
  };
  const pinnedSnapshot = {
    el: anchorEl,
    savedRelTop: 200,
    expectedScrollTop: 3300,
    lastCompensatedAt: 0,
  };
  const pinnedRes = mod.computeAnchorCompensation({
    snapshot: pinnedSnapshot,
    scrollEl: pinnedScrollEl,
    pinnedToBottom: true,
    now: 2000,
  });
  assert.equal(pinnedRes.compensated, false);
  assert.equal(pinnedRes.reason, "pinned_to_bottom");
  assert.equal(pinnedScrollEl.scrollTop, 3300);

  // 2. User manually scrolled (scrollTop changed away from expectedScrollTop)
  const userScrollEl = {
    scrollTop: 850,
    scrollHeight: 4000,
    clientHeight: 700,
    getBoundingClientRect: () => ({ top: 0, bottom: 700 }),
  };
  const userSnapshot = {
    el: anchorEl,
    savedRelTop: 200,
    expectedScrollTop: 1200,
    lastCompensatedAt: 0,
  };
  const userRes = mod.computeAnchorCompensation({
    snapshot: userSnapshot,
    scrollEl: userScrollEl,
    pinnedToBottom: false,
    now: 2100,
  });
  assert.equal(userRes.compensated, false);
  assert.equal(userRes.reason, "user_scrolled");
  assert.equal(userScrollEl.scrollTop, 850);

  // 3. CSS disables content-visibility: auto on media rows
  const listSrc = readFileSync(
    new URL("src/components/chat/ChatMessageList.vue", DASHBOARD_ROOT),
    "utf8",
  );
  assert.match(
    listSrc,
    /\.message-row\.message-row--has-media\s*\{[\s\S]*content-visibility:\s*visible;[\s\S]*contain-intrinsic-size:\s*none;/,
  );
});

// =========================================================================
// N02: Secondary Token Callers & FullLayout Storage Unavailable Notice
// =========================================================================

test("N02: BackupDialog, UpgradeRecoveryDialog, and restartAstrBot use getToken() from @/api/http", () => {
  const targets = [
    "src/components/shared/BackupDialog.vue",
    "src/components/shared/UpgradeRecoveryDialog.vue",
    "src/utils/restartAstrBot.ts",
  ];
  for (const rel of targets) {
    const src = readFileSync(new URL(rel, DASHBOARD_ROOT), "utf8");
    assert.doesNotMatch(
      src,
      /localStorage\.getItem\(\s*['"]token['"]\s*\)/,
      `${rel} must not read localStorage.getItem('token') directly`,
    );
    assert.match(
      src,
      /import\s*\{[^}]*\bgetToken\b[^}]*\}\s*from\s*['"]@\/api\/http['"]/,
      `${rel} must import getToken from @/api/http`,
    );
    assert.match(src, /\bgetToken\(\)/, `${rel} must invoke getToken()`);
  }
});

test("N02: FullLayout renders dismissible storageUnavailable notice only when storageUnavailable is true, localized across all 4 locales", () => {
  const layoutSrc = readFileSync(
    new URL("src/layouts/full/FullLayout.vue", DASHBOARD_ROOT),
    "utf8",
  );
  assert.match(layoutSrc, /useAuthStore/);
  assert.match(layoutSrc, /authStore\.storageUnavailable/);
  assert.match(layoutSrc, /v-if="showStorageNotice"/);
  assert.match(layoutSrc, /features\.auth\.storageUnavailableNotice/);

  const locales = ["zh-CN", "en-US", "ja-JP", "ru-RU"];
  const values = {};
  for (const loc of locales) {
    const data = JSON.parse(
      readFileSync(
        new URL(`src/i18n/locales/${loc}/features/auth.json`, DASHBOARD_ROOT),
        "utf8",
      ),
    );
    assert.ok(
      typeof data.storageUnavailableNotice === "string" &&
        data.storageUnavailableNotice.trim().length > 0,
      `${loc} missing features.auth.storageUnavailableNotice`,
    );
    values[loc] = data.storageUnavailableNotice;
  }
  assert.notEqual(values["ja-JP"], values["en-US"]);
  assert.notEqual(values["ru-RU"], values["en-US"]);
});

// =========================================================================
// N04: Residual Host Copy & Cross-Bundle Build Stamp
// =========================================================================

test("N04: ProviderPage.vue and WelcomePage.vue have zero remaining hardcoded Chinese UI literals", () => {
  for (const rel of ["src/views/ProviderPage.vue", "src/views/WelcomePage.vue"]) {
    const src = readFileSync(new URL(rel, DASHBOARD_ROOT), "utf8");
    assert.doesNotMatch(
      src,
      /[\u4e00-\u9fff]/,
      `${rel} must not contain hardcoded Chinese UI literals`,
    );
  }

  const locales = ["zh-CN", "en-US", "ja-JP", "ru-RU"];
  const welcomeByLocale = {};
  const providerByLocale = {};
  for (const loc of locales) {
    welcomeByLocale[loc] = JSON.parse(
      readFileSync(
        new URL(`src/i18n/locales/${loc}/features/welcome.json`, DASHBOARD_ROOT),
        "utf8",
      ),
    );
    providerByLocale[loc] = JSON.parse(
      readFileSync(
        new URL(`src/i18n/locales/${loc}/features/provider.json`, DASHBOARD_ROOT),
        "utf8",
      ),
    );
  }

  for (const loc of locales) {
    assert.ok(welcomeByLocale[loc].status?.providerReady);
    assert.ok(welcomeByLocale[loc].portals?.observatory?.title);
    assert.ok(welcomeByLocale[loc].utilities?.providers);
    assert.ok(welcomeByLocale[loc].onboard?.expandGuide);
    assert.ok(providerByLocale[loc].messages?.error?.update);
    assert.ok(providerByLocale[loc].messages?.error?.add);
    assert.ok(providerByLocale[loc].messages?.error?.providerNotEnabled);
  }
  assert.notEqual(
    welcomeByLocale["ja-JP"].portals.observatory.title,
    welcomeByLocale["en-US"].portals.observatory.title,
  );
  assert.notEqual(
    welcomeByLocale["ru-RU"].portals.observatory.title,
    welcomeByLocale["en-US"].portals.observatory.title,
  );
});

test("N04: vite.config.ts emits assets/build-meta.json, keeps public/assets/version intact, and buildMeta detects iframe drift", () => {
  const viteSrc = readFileSync(new URL("vite.config.ts", DASHBOARD_ROOT), "utf8");
  assert.match(viteSrc, /assets\/build-meta\.json/);
  assert.match(viteSrc, /import\.meta\.env\.VITE_ASTRBOT_BUILD_ID/);

  const versionFile = readFileSync(
    new URL("public/assets/version", DASHBOARD_ROOT),
    "utf8",
  ).trim();
  assert.equal(versionFile, "v4.29.4");

  const pluginViewSrc = readFileSync(
    new URL("src/views/PluginViewPage.vue", DASHBOARD_ROOT),
    "utf8",
  );
  assert.match(pluginViewSrc, /message\.type === "iris:build-meta"/);

  const buildMetaMod = loadTsModule("src/utils/buildMeta.ts", {
    __importMeta: { env: { VITE_ASTRBOT_BUILD_ID: "iris-build-1" } },
  });
  assert.equal(buildMetaMod.getHostBuildId(), "iris-build-1");
  buildMetaMod.resetIframeBuildMetaRegistry();

  const first = buildMetaMod.recordIframeBuildMeta(
    "companion",
    "iris-build-1",
    "iris-build-1",
  );
  assert.equal(first.changed, false);
  assert.equal(first.hostMismatch, false);

  const same = buildMetaMod.recordIframeBuildMeta(
    "companion",
    "iris-build-1",
    "iris-build-1",
  );
  assert.equal(same.changed, false);
  assert.equal(same.previousBuildId, "iris-build-1");

  const updated = buildMetaMod.recordIframeBuildMeta(
    "companion",
    "iris-build-2",
    "iris-build-1",
  );
  assert.equal(updated.changed, true);
  assert.equal(updated.hostMismatch, true);
  assert.equal(updated.previousBuildId, "iris-build-1");

  // Independent companion/routing bundle prefixes must not trigger false hostMismatch
  buildMetaMod.resetIframeBuildMetaRegistry();
  const compFirst = buildMetaMod.recordIframeBuildMeta(
    "companion",
    "companion-6960bcfc85be",
    "iris-20261229-abc",
  );
  assert.equal(compFirst.changed, false);
  assert.equal(compFirst.hostMismatch, false);
  const compNext = buildMetaMod.recordIframeBuildMeta(
    "companion",
    "companion-next9999",
    "iris-20261229-abc",
  );
  assert.equal(compNext.changed, true);
  assert.equal(compNext.hostMismatch, false);
});
