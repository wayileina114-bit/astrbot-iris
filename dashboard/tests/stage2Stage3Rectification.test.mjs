import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";
import { compileTemplate, parse } from "vue/compiler-sfc";

const CORE_ROOT = new URL("../../", import.meta.url);

function transpileTs(source, filename = "module.ts") {
  return ts.transpileModule(source, {
    fileName: filename,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  }).outputText;
}

function loadModuleFromTs(relativePath, mocks = {}) {
  const source = readFileSync(new URL(relativePath, CORE_ROOT), "utf8");
  const js = transpileTs(source, relativePath);
  const exportsObj = {};
  const mod = { exports: exportsObj };
  const requireFn = (id) => {
    if (id in mocks) return mocks[id];
    throw new Error(`Unexpected require: ${id}`);
  };
  const fn = new Function("require", "module", "exports", "console", js);
  fn(requireFn, mod, exportsObj, console);
  return mod.exports;
}

function extractTsFunction(source, fnName) {
  const ast = ts.createSourceFile(
    "file.ts",
    source,
    ts.ScriptTarget.Latest,
    true,
  );
  let text = "";
  const visit = (node) => {
    if (ts.isFunctionDeclaration(node) && node.name?.text === fnName) {
      text = node.getText(ast).replace(/^export\s+/, "");
    }
    ts.forEachChild(node, visit);
  };
  visit(ast);
  assert.ok(text, `Function ${fnName} not found`);
  return text;
}

function hexLuminance(hex) {
  const raw = hex.replace("#", "");
  const [r, g, b] = [0, 2, 4].map((i) => {
    const c = parseInt(raw.slice(i, i + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrastRatio(hex1, hex2) {
  const l1 = hexLuminance(hex1);
  const l2 = hexLuminance(hex2);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

test("createStreamDeltaBatcher coalesces plain deltas per frame, handles hidden tabs, preserves reasoning/plain order, and discards on snapshot", () => {
  const src = readFileSync(
    new URL("dashboard/src/composables/useMessages.ts", CORE_ROOT),
    "utf8",
  );
  const code = extractTsFunction(src, "createStreamDeltaBatcher");
  const context = vm.createContext({ Map, Array, document: undefined });
  vm.runInContext(transpileTs(code), context);

  const applied = [];
  const rafQueue = [];
  const timerQueue = [];
  let hidden = false;

  const batcher = context.createStreamDeltaBatcher({
    onApply: (record, kind, text, sessionId) => {
      applied.push({ id: record.id, kind, text, sessionId });
    },
    isHidden: () => hidden,
    scheduleRaf: (cb) => {
      rafQueue.push(cb);
      return rafQueue.length;
    },
    cancelRaf: () => {
      rafQueue.length = 0;
    },
    scheduleTimer: (cb) => {
      timerQueue.push(cb);
      return timerQueue.length;
    },
    cancelTimer: () => {
      timerQueue.length = 0;
    },
  });

  const rec = { id: "bot-1" };
  batcher.enqueue(rec, "plain", "Hel", "s1");
  batcher.enqueue(rec, "plain", "lo ", "s1");
  batcher.enqueue(rec, "plain", "world", "s1");
  assert.equal(applied.length, 0);
  assert.equal(rafQueue.length, 1);
  assert.equal(timerQueue.length, 0);

  // One rAF flushes all 3 deltas as a single apply.
  rafQueue.shift()();
  assert.deepEqual(applied, [
    { id: "bot-1", kind: "plain", text: "Hello world", sessionId: "s1" },
  ]);

  // Transitioning reasoning -> plain flushes reasoning immediately to preserve ordering.
  batcher.enqueue(rec, "reasoning", "step1 ", "s1");
  batcher.enqueue(rec, "reasoning", "step2", "s1");
  batcher.enqueue(rec, "plain", "answer", "s1");
  assert.deepEqual(applied[1], {
    id: "bot-1",
    kind: "reasoning",
    text: "step1 step2",
    sessionId: "s1",
  });
  batcher.flush(rec);
  assert.deepEqual(applied[2], {
    id: "bot-1",
    kind: "plain",
    text: "answer",
    sessionId: "s1",
  });

  // Hidden tab uses timer fallback instead of stalling on rAF.
  hidden = true;
  batcher.enqueue(rec, "plain", "bg-chunk", "s1");
  assert.equal(rafQueue.length, 0);
  assert.equal(timerQueue.length, 1);
  timerQueue.shift()();
  assert.deepEqual(applied[3], {
    id: "bot-1",
    kind: "plain",
    text: "bg-chunk",
    sessionId: "s1",
  });

  // Discard (run_snapshot) drops pending stale deltas without applying.
  batcher.enqueue(rec, "plain", "stale-delta", "s1");
  batcher.discard(rec);
  batcher.flushAll();
  assert.equal(applied.length, 4);
});

test("createLiveLogHub ref-counts shared EventSource across Console & Trace, preserves lastEventId, pauses when hidden, and isolates tokens", async () => {
  const { createLiveLogHub } = loadModuleFromTs(
    "dashboard/src/utils/liveLogHub.ts",
    {
      "event-source-polyfill": { EventSourcePolyfill: class {} },
      "../api/http": { getToken: () => null, getStoredUsername: () => null },
      "./sessionBoundary.js": {
        observeSession: () => ({ check: () => true, dispose: () => {} }),
      },
    },
  );

  const created = [];
  let token = "tok-a";
  let hidden = false;
  let visibilityCb = null;
  const timers = [];

  class FakeEventSource {
    constructor(url, init) {
      this.url = url;
      this.init = init;
      this.closed = false;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      created.push(this);
    }
    close() {
      this.closed = true;
    }
  }

  const hub = createLiveLogHub({
    EventSourceCtor: FakeEventSource,
    getToken: () => token,
    isHidden: () => hidden,
    addVisibilityListener: (cb) => {
      visibilityCb = cb;
      return () => {
        visibilityCb = null;
      };
    },
    scheduleTimer: (cb) => {
      timers.push(cb);
      return timers.length;
    },
    cancelTimer: () => {},
  });

  const consoleEvents = [];
  const traceEvents = [];
  const sub1 = hub.subscribe("/api/log/live", {
    onOpen: (m) => consoleEvents.push({ open: m }),
    onMessage: (e) => consoleEvents.push({ msg: e }),
  });
  assert.equal(created.length, 1);
  assert.equal(hub.getSubscriberCount(), 1);

  created[0].onopen();
  created[0].onmessage({ data: '{"type":"log"}', lastEventId: "evt-42" });

  // Second subscriber (TraceDisplayer) reuses the exact same EventSource!
  const sub2 = hub.subscribe("/api/log/live", {
    onOpen: (m) => traceEvents.push({ open: m }),
    onMessage: (e) => traceEvents.push({ msg: e }),
  });
  assert.equal(created.length, 1);
  assert.equal(hub.getSubscriberCount(), 2);
  await Promise.resolve();
  assert.deepEqual(traceEvents[0], {
    open: { alreadyOpen: true, reconnected: false, lastEventId: "evt-42" },
  });

  // Messages fan out to both subscribers.
  created[0].onmessage({ data: '{"type":"trace"}', lastEventId: "evt-43" });
  assert.equal(consoleEvents.length, 3);
  assert.equal(traceEvents.length, 2);
  assert.equal(sub1.getLastEventId(), "evt-43");

  // Going hidden closes underlying EventSource; returning visible reconnects with Last-Event-ID.
  hidden = true;
  visibilityCb();
  assert.equal(created[0].closed, true);
  hidden = false;
  visibilityCb();
  assert.equal(created.length, 2);
  assert.equal(created[1].init.headers["Last-Event-ID"], "evt-43");

  // Closing sub1 keeps channel alive for sub2; closing sub2 closes channel completely.
  sub1.close();
  assert.equal(created[1].closed, false);
  sub2.close();
  assert.equal(created[1].closed, true);
  assert.equal(hub.getActiveChannelCount(), 0);
  assert.equal(visibilityCb, null);

  // Different auth token opens an isolated session channel.
  token = "tok-b";
  const sub3 = hub.subscribe("/api/log/live", {});
  assert.equal(created.length, 3);
  assert.equal(created[2].init.headers.Authorization, "Bearer tok-b");
  sub3.close();
});

test("light theme tokens and SquircleIcon solid gradients satisfy WCAG AA >= 4.5:1 without contrast inversion", () => {
  const tokens = JSON.parse(
    readFileSync(new URL("design/tokens.json", CORE_ROOT), "utf8"),
  );
  const l = tokens.light;

  // No contrast inversion: primary darker than secondary, secondary darker than muted.
  assert.ok(
    hexLuminance(l.textPrimary) < hexLuminance(l.textSecondary),
    "textPrimary must be darker than textSecondary",
  );
  assert.ok(
    hexLuminance(l.textSecondary) < hexLuminance(l.textMuted),
    "textSecondary must be darker than textMuted (no inversion)",
  );

  // All key foreground tokens >= 4.5:1 on light well (#EFECE6) and surface (#FDFCF9).
  for (const key of ["textPrimary", "textSecondary", "textMuted", "cyan", "gold", "ok", "err"]) {
    const ratioWell = contrastRatio(l[key], l.well);
    assert.ok(
      ratioWell >= 4.5,
      `light.${key} (${l[key]}) on well (${l.well}) contrast ${ratioWell.toFixed(2)} < 4.5`,
    );
  }

  // All SquircleIcon .is-solid gradient stops >= 4.5:1 against white (#ffffff).
  const squircleSrc = readFileSync(
    new URL("companion-ui/src/shared/components/SquircleIcon.vue", CORE_ROOT),
    "utf8",
  );
  const solidLines = squircleSrc
    .split("\n")
    .filter((line) => line.includes(".is-solid.tone-"));
  assert.equal(solidLines.length, 9);
  for (const line of solidLines) {
    const hexes = line.match(/#[0-9a-fA-F]{6}/g) || [];
    assert.ok(hexes.length >= 2, `Expected gradient stops in: ${line}`);
    for (const hex of hexes) {
      const ratio = contrastRatio(hex, "#ffffff");
      assert.ok(
        ratio >= 4.5,
        `SquircleIcon solid stop ${hex} vs #ffffff contrast ${ratio.toFixed(2)} < 4.5 in: ${line}`,
      );
    }
  }
});

test("dashboard/index.html pre-mount theme script is <300B, safe under restricted storage, and matches config.ts polarity", () => {
  const html = readFileSync(
    new URL("dashboard/index.html", CORE_ROOT),
    "utf8",
  );
  const match = html.match(/<head>[\s\S]*?<script>([\s\S]*?)<\/script>[\s\S]*?<\/head>/);
  assert.ok(match, "Pre-mount inline theme script missing from <head>");
  const scriptBody = match[1];
  assert.ok(
    Buffer.byteLength(scriptBody, "utf8") < 300,
    `Pre-mount script too large: ${Buffer.byteLength(scriptBody, "utf8")}B`,
  );

  const runScript = (storage, prefersDark) => {
    const style = {};
    const ctx = vm.createContext({
      localStorage: storage,
      matchMedia: () => ({ matches: prefersDark }),
      document: { documentElement: { style } },
    });
    vm.runInContext(scriptBody, ctx);
    return style;
  };

  assert.equal(runScript({ themeMode: "dark" }, false).colorScheme, "dark");
  assert.equal(runScript({ themeMode: "light" }, true).colorScheme, "light");
  assert.equal(runScript({ themeMode: "system", uiTheme: "PurpleTheme" }, true).colorScheme, "dark");
  assert.equal(runScript({ themeMode: "system", uiTheme: "PurpleThemeDark" }, false).colorScheme, "light");
  assert.equal(runScript({ uiTheme: "PurpleThemeDark" }, false).colorScheme, "dark");
  assert.equal(runScript({ uiTheme: "PurpleTheme" }, true).colorScheme, "light");
  assert.equal(runScript({}, true).colorScheme, "dark");
  assert.equal(runScript({}, false).colorScheme, "light");

  // Restricted localStorage throwing SecurityError must not throw.
  const restricted = {};
  Object.defineProperty(restricted, "themeMode", {
    get() {
      throw new Error("SecurityError");
    },
  });
  assert.doesNotThrow(() => runScript(restricted, true));
});

test("ConfirmDialog resolves false on Esc/backdrop close, uses valid grey color, and OutlinedActionListItem hides hover actions", async () => {
  const confirmSrc = readFileSync(
    new URL("dashboard/src/components/ConfirmDialog.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(!confirmSrc.includes('color="gray"'), 'Invalid color="gray" must be replaced with grey');
  assert.ok(confirmSrc.includes('color="grey"'));

  const { descriptor } = parse(confirmSrc);
  let refIdx = 0;
  const refs = [];
  let exposed = null;
  const setupCode =
    transpileTs(descriptor.scriptSetup.content, "ConfirmDialog.js").replace(
      /import .*?;\n/g,
      "",
    ) + "\nglobalThis.__handleModelUpdate = handleModelUpdate;\n";
  const context = vm.createContext({
    require: (id) => {
      if (id === "vue") {
        return {
          ref: (v) => {
            const r = { value: v };
            refs[refIdx++] = r;
            return r;
          },
          onBeforeUnmount: () => {},
        };
      }
      if (id === "@/i18n/composables") {
        return { useI18n: () => ({ t: (k) => k }) };
      }
      return {};
    },
    exports: {},
    defineExpose: (obj) => {
      exposed = obj;
    },
  });
  vm.runInContext(setupCode, context);
  const pending = exposed.open({ title: "T", message: "M" });
  context.__handleModelUpdate(false);
  assert.equal(await pending, false);

  const outlinedSrc = readFileSync(
    new URL("dashboard/src/components/shared/OutlinedActionListItem.vue", CORE_ROOT),
    "utf8",
  );
  const hoverBlock = outlinedSrc.split(".outlined-action-list-item__hover-actions {")[1].split("}")[0];
  assert.ok(hoverBlock.includes("opacity: 0"), "hover-actions must have opacity: 0 when pointer-events: none");
});

test("4-group sidebar preserves all 12 built-in routes and isSafeReturnUrl validates landing targets", () => {
  const sidebarMod = loadModuleFromTs(
    "dashboard/src/layouts/full/vertical-sidebar/sidebarItem.ts",
    {
      vue: { markRaw: (v) => v },
      "@lucide/vue": new Proxy({}, { get: () => ({}) }),
    },
  );
  const items = sidebarMod.default;
  const headers = items.filter((i) => i.header).map((i) => i.headerFallback);
  assert.deepEqual(headers, ["对话", "书房", "设置", "扩展与数据"]);

  const routes = items.filter((i) => i.to).map((i) => i.to);
  for (const required of [
    "/welcome",
    "/chat",
    "/platforms",
    "/session-management",
    "/persona",
    "/knowledge-base",
    "/providers",
    "/config",
    "/extension",
    "/cron",
    "/subagent",
    "/data",
  ]) {
    assert.ok(routes.includes(required), `Missing route in sidebar: ${required}`);
  }

  const authSrc = readFileSync(
    new URL("dashboard/src/stores/auth.ts", CORE_ROOT),
    "utf8",
  );
  const fnCode =
    extractTsFunction(authSrc, "isSafeReturnUrl") +
    "\n" +
    extractTsFunction(authSrc, "isDeepLinkReturnUrl");
  const ctx = vm.createContext({});
  vm.runInContext(transpileTs(fnCode), ctx);
  assert.equal(ctx.isSafeReturnUrl("/chat/abc-123"), true);
  assert.equal(ctx.isSafeReturnUrl("/plugin-view/cat/companion?view=mri"), true);
  assert.equal(ctx.isSafeReturnUrl("/data/conversations/legacy"), true);
  assert.equal(ctx.isSafeReturnUrl("//evil.example"), false);
  assert.equal(ctx.isSafeReturnUrl("/\\evil.example"), false);
  assert.equal(ctx.isSafeReturnUrl("https://evil.example"), false);
  assert.equal(ctx.isSafeReturnUrl("/auth/login"), false);
  assert.equal(ctx.isSafeReturnUrl("/auth/setup"), false);

  // Bare root paths must flow through default-home / onboarding priority instead of
  // acting as deep links that double-redirect via WelcomePage.
  assert.equal(ctx.isDeepLinkReturnUrl("/"), false);
  assert.equal(ctx.isDeepLinkReturnUrl("/welcome"), false);
  assert.equal(ctx.isDeepLinkReturnUrl("/welcome?stay=1"), true);
  assert.equal(ctx.isDeepLinkReturnUrl("/chat/abc-123"), true);
  assert.equal(ctx.isDeepLinkReturnUrl("/plugin-view/cat/companion"), true);
});

test("ChatMessageList rowContentSignature detects same-length edits, tool/actionrow/recall/refs/reply/record-download updates", () => {
  const src = readFileSync(
    new URL("dashboard/src/components/chat/ChatMessageList.vue", CORE_ROOT),
    "utf8",
  );
  const { descriptor } = parse(src);
  assert.ok(descriptor.template.content.includes("locale,"), "v-memo must track locale");
  // Regression guard for Vue 3.3.4 v-for + v-memo compiler precedence bug:
  // `:key="a || b"` compiles to `if (cached && cached.key === a || b && _isMemoSame(cached, memo))`
  // which throws `Cannot read properties of undefined (reading 'memo')` on first mount!
  const compiled = compileTemplate({
    source: descriptor.template.content,
    filename: "ChatMessageList.vue",
    id: "chat-message-list-test",
  });
  assert.doesNotMatch(
    compiled.code,
    /if\s*\(\s*\w+\s*&&\s*\w+\.key\s*===[^&]+\|\|/,
    "v-for + v-memo :key must not contain top-level || (Vue 3.3.4 operator precedence bug)",
  );
  const script = descriptor.scriptSetup.content;
  const fns = [
    "isUserMessage",
    "messageContent",
    "messageParts",
    "isAttachmentPart",
    "resolvedMediaUrl",
    "plainTextFromMessage",
    "replyPreview",
    "truncate",
    "parseJsonSafe",
    "safeRecallText",
    "recallFootnotes",
    "fnv1aHash",
    "cachedPartTextHash",
    "serializedPreviewHash",
    "rowContentSignature",
  ]
    .map((name) => extractTsFunction(script, name))
    .join("\n");

  const props = { messages: [] };
  const downloadingFiles = { value: new Set() };
  const ctx = vm.createContext({
    props,
    downloadingFiles,
    WeakMap,
    Set,
    Math,
    JSON,
    Array,
    String,
    tm: (k) => k,
    RECALL_TOOL_PATTERN: /(memory|recall|remember|dream|desk|diary|obsession|companion|mri|soul|life_fact)/i,
    partTextHashCache: new WeakMap(),
  });
  vm.runInContext(transpileTs(fns, "ChatMessageList.ts"), ctx);

  // 1. Same-length text edit must change signature.
  const msgText = { id: 1, content: { type: "bot", message: [{ type: "plain", text: "foo" }] } };
  const sigFoo = ctx.rowContentSignature(msgText, 0);
  msgText.content.message[0].text = "bar";
  assert.notEqual(ctx.rowContentSignature(msgText, 0), sigFoo);

  // 2. Nested tool_call result mutation (truthy -> different truthy) must change signature.
  const msgTool = {
    id: 2,
    content: {
      type: "bot",
      message: [{ type: "tool_call", tool_calls: [{ id: "t1", name: "search", args: { q: "a" }, result: "pending" }] }],
    },
  };
  const sigTool1 = ctx.rowContentSignature(msgTool, 0);
  msgTool.content.message[0].tool_calls[0].result = "done";
  assert.notEqual(ctx.rowContentSignature(msgTool, 0), sigTool1);

  // 3. actionrow button state update must change signature.
  const msgAction = {
    id: 3,
    content: { type: "bot", message: [{ type: "actionrow", buttons: [{ label: "Go", disabled: false }] }] },
  };
  const sigAction1 = ctx.rowContentSignature(msgAction, 0);
  msgAction.content.message[0].buttons[0].disabled = true;
  assert.notEqual(ctx.rowContentSignature(msgAction, 0), sigAction1);

  // 4. recallFootnotes change must change signature.
  const msgRecall = { id: 4, content: { type: "bot", message: [{ type: "plain", text: "hi" }], recall_refs: ["alpha"] } };
  const sigRecall1 = ctx.rowContentSignature(msgRecall, 0);
  msgRecall.content.recall_refs = ["alpha", "beta"];
  assert.notEqual(ctx.rowContentSignature(msgRecall, 0), sigRecall1);

  // 5. reply part resolving after older message prepended must change signature.
  const msgReply = { id: 5, content: { type: "user", message: [{ type: "reply", message_id: 99 }] } };
  props.messages = [msgReply];
  const sigReplyBefore = ctx.rowContentSignature(msgReply, 0);
  props.messages = [{ id: 99, content: { type: "bot", message: [{ type: "plain", text: "quoted original" }] } }, msgReply];
  assert.notEqual(ctx.rowContentSignature(msgReply, 1), sigReplyBefore);

  // 6. User record/video attachment download state must change signature.
  const msgAudio = { id: 6, content: { type: "user", message: [{ type: "record", attachment_id: "aud-1" }] } };
  const sigAudioIdle = ctx.rowContentSignature(msgAudio, 0);
  downloadingFiles.value = new Set(["aud-1"]);
  assert.notEqual(ctx.rowContentSignature(msgAudio, 0), sigAudioIdle);

  // 7. refs and agentStats mutations (truthy -> different truthy) must change signature.
  const msgMeta = {
    id: 7,
    content: { type: "bot", message: [{ type: "plain", text: "ok" }], refs: { used: [] }, agentStats: { duration: 1 } },
  };
  const sigMeta1 = ctx.rowContentSignature(msgMeta, 0);
  msgMeta.content.refs = { used: [{ url: "https://example.com" }] };
  const sigMeta2 = ctx.rowContentSignature(msgMeta, 0);
  assert.notEqual(sigMeta2, sigMeta1);
  msgMeta.content.agentStats = { duration: 2 };
  assert.notEqual(ctx.rowContentSignature(msgMeta, 0), sigMeta2);
});

test("Stage 2/3 hardening: SharedDesk double-revoke veil, ConsoleDisplayer evicted-row guard, main.ts theme sync, StatsSvgChart & ChatInput guards", () => {
  const deskSrc = readFileSync(
    new URL("companion-ui/src/console/views/SharedDeskView.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(
    deskSrc.includes("document.addEventListener('iris:auth-changed', clearRevokeGeometry, true)"),
    "SharedDesk auth-changed geometry clear must run in capture phase before App remount",
  );
  assert.ok(
    deskSrc.includes("const alreadyVeiled = revokingPlaceholderCount.value > 0"),
    "SharedDesk captureRevokeVeil must preserve geometry across consecutive revocations",
  );

  const consoleSrc = readFileSync(
    new URL("dashboard/src/components/shared/ConsoleDisplayer.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(
    consoleSrc.includes("if (row._cacheKey && !this.logKeys.has(row._cacheKey)) continue;"),
    "ConsoleDisplayer chunked prepend must skip rows evicted from the ring buffer",
  );

  const mainSrc = readFileSync(
    new URL("dashboard/src/main.ts", CORE_ROOT),
    "utf8",
  );
  assert.ok(
    mainSrc.includes("rootStyle.colorScheme = isDark ? 'dark' : 'light'"),
    "main.ts setupThemeSync must keep documentElement colorScheme/background synced on runtime theme switch",
  );

  const chartSrc = readFileSync(
    new URL("dashboard/src/views/stats/StatsSvgChart.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(chartSrc.includes("const scaleX = svgWidth.value / rect.width;"));
  assert.ok(chartSrc.includes("if (nextSeries.length > 0 && hiddenSeries.size >= nextSeries.length)"));

  const inputSrc = readFileSync(
    new URL("dashboard/src/components/chat/ChatInput.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(inputSrc.includes("nextNewlines < lastTextareaNewlines"));
});

test("F04: liveLogHub isolates synthetic identities A & B even when Console & Trace stay subscribed, and blocks visibility reconnect after 401/403", async () => {
  let activeUser = "alice";
  let activeToken = "tok-alice";
  let hidden = false;
  let visibilityCb = null;
  let sessionCb = null;
  const created = [];
  const scheduled = new Map();
  let nextTimerId = 1;

  class FakeEventSource {
    constructor(url, init) {
      this.url = url;
      this.init = init;
      this.closed = false;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      created.push(this);
    }
    close() {
      this.closed = true;
    }
  }

  const { createLiveLogHub } = loadModuleFromTs(
    "dashboard/src/utils/liveLogHub.ts",
    {
      "event-source-polyfill": { EventSourcePolyfill: class {} },
      "../api/http": { getToken: () => null, getStoredUsername: () => null },
      "./sessionBoundary.js": {
        observeSession: (cb) => {
          sessionCb = cb;
          return {
            check: () => true,
            dispose: () => {
              sessionCb = null;
            },
          };
        },
      },
    },
  );

  const hub = createLiveLogHub({
    EventSourceCtor: FakeEventSource,
    getToken: () => activeToken,
    getUser: () => activeUser,
    isHidden: () => hidden,
    addVisibilityListener: (cb) => {
      visibilityCb = cb;
      return () => {
        visibilityCb = null;
      };
    },
    observeSession: (cb) => {
      sessionCb = cb;
      return {
        check: () => true,
        dispose: () => {
          sessionCb = null;
        },
      };
    },
    scheduleTimer: (cb) => {
      const id = nextTimerId++;
      scheduled.set(id, cb);
      return id;
    },
    cancelTimer: (id) => {
      scheduled.delete(id);
    },
  });

  const consoleReceived = [];
  const traceReceived = [];

  // Both Console and Trace subscribe under identity A (WITHOUT unsubscribing A before switch!).
  const subConsoleA = hub.subscribe("/api/log/live", {
    onMessage: (e) => consoleReceived.push(e.data),
  });
  const subTraceA = hub.subscribe("/api/log/live", {
    onMessage: (e) => traceReceived.push(e.data),
  });
  assert.equal(created.length, 1);
  assert.equal(created[0].init.headers.Authorization, "Bearer tok-alice");

  created[0].onopen();
  created[0].onmessage({ data: "alice-log-1", lastEventId: "evt-alice-1" });
  assert.equal(subConsoleA.getLastEventId(), "evt-alice-1");
  assert.equal(subTraceA.getLastEventId(), "evt-alice-1");

  // Trigger transient error on A to schedule a reconnect timer.
  created[0].onerror({ status: 503 });
  assert.equal(scheduled.size, 1);

  // Switch identity A -> B WITHOUT closing subConsoleA or subTraceA first!
  activeUser = "bob";
  activeToken = "tok-bob";
  sessionCb(true);

  // Old channel must be closed, reconnect timer cancelled, lastEventId discarded!
  assert.equal(created[0].closed, true);
  assert.equal(scheduled.size, 0);
  assert.equal(subConsoleA.getLastEventId(), null);
  assert.equal(subTraceA.getLastEventId(), null);
  assert.equal(hub.getActiveChannelCount(), 0);

  // Late stale frame on A's old source must be ignored.
  const staleDeliveredBefore = consoleReceived.length + traceReceived.length;
  created[0].onmessage?.({ data: "stale-alice-leak", lastEventId: "evt-alice-2" });
  assert.equal(consoleReceived.length + traceReceived.length, staleDeliveredBefore);

  // Identity B subscribes -> must use tok-bob and NEVER carry alice's Last-Event-ID!
  const bobReceived = [];
  const subConsoleB = hub.subscribe("/api/log/live", {
    onMessage: (e) => bobReceived.push(e.data),
  });
  assert.equal(created.length, 2);
  assert.equal(created[1].init.headers.Authorization, "Bearer tok-bob");
  assert.equal(created[1].init.headers["Last-Event-ID"], undefined);
  created[1].onopen();
  created[1].onmessage({ data: "bob-log-1", lastEventId: "evt-bob-1" });
  assert.deepEqual(bobReceived, ["bob-log-1"]);

  // Explicit 401/403 rejection on B must block reconnects across hide/show visibility toggles!
  created[1].onerror({ status: 401 });
  assert.equal(created[1].closed, true);
  assert.equal(scheduled.size, 0);
  hidden = true;
  visibilityCb();
  hidden = false;
  visibilityCb();
  assert.equal(created.length, 2, "401-rejected channel must NOT reconnect on visibilitychange");

  // Also test 403 rejection blocking visibility reconnect after identity changes to C.
  activeUser = "carol";
  activeToken = "tok-carol";
  sessionCb(true);
  const subCarol = hub.subscribe("/api/log/live", {});
  assert.equal(created.length, 3);
  created[2].onerror({ status: 403 });
  hidden = true;
  visibilityCb();
  hidden = false;
  visibilityCb();
  assert.equal(created.length, 3, "403-rejected channel must NOT reconnect on visibilitychange");

  // Empty token (logged out) must NEVER open an EventSource.
  activeUser = "";
  activeToken = "";
  sessionCb(false);
  const subLoggedOut = hub.subscribe("/api/log/live", {});
  assert.equal(created.length, 3, "empty token must NOT open an EventSource");

  subConsoleA.close();
  subTraceA.close();
  subConsoleB.close();
  subCarol.close();
  subLoggedOut.close();
});

test("F04: TraceDisplayer hooks observeSession, aborts stale fetchTraceHistory after catch on logout, and auth/http cleanup clears home_redirected, pluginSidebarState, data_last_tab & sessionProvider", async () => {
  const traceSrc = readFileSync(
    new URL("dashboard/src/components/shared/TraceDisplayer.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(traceSrc.includes("observeSession("), "TraceDisplayer must hook observeSession");
  assert.ok(traceSrc.includes("resetTraceSessionState()"), "TraceDisplayer must reset history/detail/queues on identity change");

  // Execute TraceDisplayer's fetchTraceHistory + resetTraceSessionState in VM to verify
  // that a pluginApi.list() failure during logout does NOT fire activeUmos/history or corrupt metadataLoaded.
  const traceScript = parse(traceSrc).descriptor.scriptSetup.content;
  const traceCode =
    extractTsFunction(traceScript, "resetTraceSessionState") +
    "\n" +
    extractTsFunction(traceScript, "fetchTraceHistory");
  let activeUmosCalls = 0;
  let traceHistoryCalls = 0;
  const traceCtx = vm.createContext({
    isUnmounted: false,
    sessionEnded: false,
    streamEpoch: 0,
    historyRequest: 0,
    detailRequest: 0,
    metadataLoaded: false,
    queryTimer: null,
    durationTimer: { value: null },
    eventSource: { value: null },
    retryTimer: { value: null },
    traceEnterTimers: new Map(),
    pendingTraceEntryIds: new Set(),
    traceEntryFrame: null,
    traceListAnimation: null,
    traceListElement: { value: null },
    connected: { value: false },
    hasOpenedStream: false,
    retryAttempts: { value: 0 },
    lastEventId: { value: null },
    events: { value: [] },
    eventIndex: new Map(),
    selectedSpanId: { value: null },
    totalRecords: { value: 0 },
    historyPage: { value: 1 },
    pageSize: { value: 50 },
    searchText: { value: "" },
    selectedFilters: { value: [] },
    historyBusy: { value: false },
    detailBusy: { value: false },
    loading: { value: false },
    historyError: { value: "" },
    detailError: { value: "" },
    storageWarning: { value: false },
    umoNames: { value: {} },
    plugins: { value: {} },
    expandedGroups: new Set(),
    expandedAgents: new Set(),
    expandedDetails: new Set(),
    enteringTraceIds: new Set(),
    handlerDetails: {},
    normalizedSearch: { value: "" },
    Set,
    Map,
    Object,
    Array,
    clearTimeout,
    clearInterval,
    cancelAnimationFrame: () => {},
    console: { ...console, error: () => {} },
    tm: (k) => k,
    pluginApi: {
      list: async () => {
        // Simulate 401 triggering observeSession(false) -> resetTraceSessionState() + sessionEnded = true
        traceCtx.resetTraceSessionState();
        traceCtx.sessionEnded = true;
        throw new Error("401");
      },
    },
    sessionApi: {
      activeUmos: async () => {
        activeUmosCalls += 1;
        return { data: { data: { umo_infos: [] } } };
      },
    },
    traceApi: {
      history: async () => {
        traceHistoryCalls += 1;
        return { data: { status: "ok", data: { traces: [] } } };
      },
    },
  });
  vm.runInContext(traceCode, traceCtx);
  await traceCtx.fetchTraceHistory();
  assert.equal(activeUmosCalls, 0, "must not call sessionApi.activeUmos after logout/epoch change in catch");
  assert.equal(traceHistoryCalls, 0, "must not call traceApi.history after logout/epoch change in catch");
  assert.equal(traceCtx.metadataLoaded, false, "must not mark metadataLoaded=true after logout/epoch change");

  const httpSrc = readFileSync(new URL("dashboard/src/api/http.ts", CORE_ROOT), "utf8");
  const authSrc = readFileSync(new URL("dashboard/src/stores/auth.ts", CORE_ROOT), "utf8");
  const sidebarSrc = readFileSync(
    new URL("dashboard/src/composables/usePluginSidebarItems.ts", CORE_ROOT),
    "utf8",
  );
  assert.ok(httpSrc.includes("'data_last_tab'"));
  assert.ok(httpSrc.includes("chat.sessionProvider."));
  assert.ok(httpSrc.includes("sessionStorage.removeItem(HOME_REDIRECTED_KEY)"));
  assert.ok(httpSrc.includes("registerUnauthorizedCleanup"));
  assert.ok(authSrc.includes("resetPluginSidebarState()"));
  assert.ok(authSrc.includes("clearAuthSessionStorage()"));
  assert.ok(sidebarSrc.includes("export function resetPluginSidebarState()"));
});

test("F05: chatDraftStorage isolates accounts by non-credential scope, ignores legacy unscoped keys, handles disabled storage, and protects logout/second-tab switch", async () => {
  const draftMod = await import(
    new URL("dashboard/src/utils/chatDraftStorage.mjs", CORE_ROOT).href
  );

  function createMemoryStorage(initial = {}) {
    const map = new Map(Object.entries(initial));
    return {
      get length() {
        return map.size;
      },
      key(i) {
        return Array.from(map.keys())[i] ?? null;
      },
      getItem(k) {
        return map.has(k) ? map.get(k) : null;
      },
      setItem(k, v) {
        map.set(k, String(v));
      },
      removeItem(k) {
        map.delete(k);
      },
      keys() {
        return Array.from(map.keys());
      },
    };
  }

  // Legacy unscoped draft + unrelated browser storage key must NOT be leaked or wiped.
  const store = createMemoryStorage({
    "astrbot.chat.draft.shared-sess": "LEGACY_UNSCOPED_SECRET",
    "unrelated.app.pref": "KEEP_ME",
    user: "alice",
    token: "secret-jwt-alice-12345",
  });

  const scopeAlice = draftMod.resolveChatDraftScope({
    storage: store,
    origin: "http://127.0.0.1:6185",
  });
  assert.ok(scopeAlice && scopeAlice.includes("alice"));
  assert.ok(!scopeAlice.includes("secret-jwt-alice-12345"), "Scope must NEVER contain raw token");

  // Legacy unscoped draft is NOT read by Alice.
  assert.equal(draftMod.readChatDraft("shared-sess", { storage: store, origin: "http://127.0.0.1:6185" }), "");

  // Post-autosave write for Alice: key must not embed raw token.
  draftMod.writeChatDraft("shared-sess", "ALICE_DRAFT", { storage: store, origin: "http://127.0.0.1:6185" });
  const writtenKeys = store.keys().filter((k) => k.startsWith("astrbot.chat.draft.scope:"));
  assert.equal(writtenKeys.length, 1);
  assert.ok(!writtenKeys[0].includes("secret-jwt-alice-12345"));
  assert.equal(
    draftMod.readChatDraft("shared-sess", { storage: store, origin: "http://127.0.0.1:6185" }),
    "ALICE_DRAFT",
  );

  // Second-tab account switch to Bob: Bob cannot read Alice's draft (even on same /chatbox sessionId!).
  store.setItem("user", "bob");
  store.setItem("token", "secret-jwt-bob-67890");
  assert.equal(
    draftMod.readChatDraft("shared-sess", { storage: store, origin: "http://127.0.0.1:6185" }),
    "",
  );
  // Bob writes his own draft; clearing Alice's scope on logout leaves Bob's and unrelated keys intact!
  draftMod.writeChatDraft("shared-sess", "BOB_DRAFT", { storage: store, origin: "http://127.0.0.1:6185" });
  draftMod.clearChatDraftsForScope(scopeAlice, store);
  assert.equal(
    draftMod.readChatDraft("shared-sess", { storage: store, origin: "http://127.0.0.1:6185" }),
    "BOB_DRAFT",
  );
  assert.equal(store.getItem("unrelated.app.pref"), "KEEP_ME");
  assert.equal(store.getItem("astrbot.chat.draft.shared-sess"), "LEGACY_UNSCOPED_SECRET");

  // Immediate logout / unauthenticated -> falls back to in-memory-only, never writes to localStorage.
  store.removeItem("token");
  store.removeItem("user");
  const keysBeforeEphemeral = store.keys().length;
  draftMod.writeChatDraft("new", "EPHEMERAL_TEXT", { storage: store, origin: "http://127.0.0.1:6185" });
  assert.equal(store.keys().length, keysBeforeEphemeral);
  assert.equal(
    draftMod.readChatDraft("new", { storage: store, origin: "http://127.0.0.1:6185" }),
    "EPHEMERAL_TEXT",
  );
  draftMod.clearInMemoryChatDrafts();
  assert.equal(
    draftMod.readChatDraft("new", { storage: store, origin: "http://127.0.0.1:6185" }),
    "",
  );

  // Disabled storage (throws SecurityError on all methods) -> never throws, falls back to memory.
  const brokenStorage = {
    get length() {
      throw new Error("SecurityError");
    },
    key() {
      throw new Error("SecurityError");
    },
    getItem() {
      throw new Error("SecurityError");
    },
    setItem() {
      throw new Error("SecurityError");
    },
    removeItem() {
      throw new Error("SecurityError");
    },
  };
  assert.equal(draftMod.resolveChatDraftScope({ storage: brokenStorage }), null);
  assert.doesNotThrow(() => {
    draftMod.writeChatDraft("s-broken", "MEM_ONLY", { storage: brokenStorage });
  });
  assert.equal(
    draftMod.readChatDraft("s-broken", { storage: brokenStorage }),
    "MEM_ONLY",
  );
  draftMod.clearInMemoryChatDrafts();
});

test("F05 + Round-0 fixes: Chat.vue guards unmount flushDraft & Chatbox, AuthLogin preserves guard returnUrl, and config.ts survives disabled storage", () => {
  const chatSrc = readFileSync(
    new URL("dashboard/src/components/chat/Chat.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(chatSrc.includes("observeSession((authenticated) =>"));
  assert.ok(chatSrc.includes("if (resolveChatDraftScope() !== activeDraftScope) return;"));
  assert.ok(chatSrc.includes("replyTarget.value = null;"));
  assert.ok(chatSrc.includes("readInitialTransportMode()"));
  assert.ok(chatSrc.includes("if (draftSessionEnded) return;"));

  const standaloneSrc = readFileSync(
    new URL("dashboard/src/components/chat/StandaloneChat.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(standaloneSrc.includes("readInitialTransportMode()"));

  const routerSrc = readFileSync(
    new URL("dashboard/src/router/index.ts", CORE_ROOT),
    "utf8",
  );
  assert.ok(
    routerSrc.includes("await auth.resolvePostAuthLandingRoute()"),
    "router already-authenticated /auth/login guard must follow single-hop §2.8 landing",
  );

  const authLoginSrc = readFileSync(
    new URL("dashboard/src/views/authentication/authForms/AuthLogin.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(
    !authLoginSrc.includes("authStore.returnUrl = new URLSearchParams(window.location.search).get('redirect')"),
    "AuthLogin must not unconditionally overwrite guard-captured returnUrl with null",
  );
  assert.ok(authLoginSrc.includes("if (queryRedirect)"));

  const loginPageSrc = readFileSync(
    new URL("dashboard/src/views/authentication/auth/LoginPage.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(loginPageSrc.includes("authStore.resolvePostAuthLandingRoute()"));

  // Round-0 config.ts root cause: disabled localStorage and missing matchMedia must NOT throw!
  const configSrc = readFileSync(new URL("dashboard/src/config.ts", CORE_ROOT), "utf8");
  const configJs = transpileTs(configSrc, "dashboard/src/config.ts");
  const mod = { exports: {} };
  const sandbox = vm.createContext({
    module: mod,
    exports: mod.exports,
    window: {},
    localStorage: {
      getItem() {
        throw new Error("SecurityError: storage disabled");
      },
      setItem() {
        throw new Error("SecurityError: storage disabled");
      },
    },
  });
  assert.doesNotThrow(() => vm.runInContext(configJs, sandbox));
  assert.equal(mod.exports.default.themeMode, "system");
  assert.equal(mod.exports.default.uiTheme, "PurpleTheme");
});

test("F06: settingsOutcome classifies all 6 save outcomes uniformly and persists scoped drafts independently", () => {
  const labelsMod = loadModuleFromTs("companion-ui/src/shared/labels.ts");
  const outcomeMod = loadModuleFromTs("companion-ui/src/shared/settingsOutcome.ts", {
    "./labels": labelsMod,
  });

  // All 6 outcome classes
  assert.equal(outcomeMod.classifySettingsSaveResponse({ state: "saved" }).outcome, "saved");
  assert.equal(outcomeMod.classifySettingsSaveResponse({ state: "saved" }).clearDraft, true);
  assert.equal(outcomeMod.classifySettingsSaveResponse({ state: "saved" }).lockSubmit, false);

  assert.equal(outcomeMod.classifySettingsSaveResponse({ state: "available" }).outcome, "available");
  assert.equal(outcomeMod.classifySettingsSaveResponse({ state: "available" }).clearDraft, true);

  const conflict = outcomeMod.classifySettingsSaveResponse({ state: "conflict" }, "摘要模型");
  assert.equal(conflict.outcome, "conflict");
  assert.equal(conflict.clearDraft, false);
  assert.ok(conflict.notice.includes("草稿"));

  const saveFailed = outcomeMod.classifySettingsSaveResponse({ state: "save_failed" }, "摘要模型");
  assert.equal(saveFailed.outcome, "save_failed");
  assert.equal(saveFailed.toastTone, "err");
  assert.equal(saveFailed.clearDraft, false);

  const reloadFailed = outcomeMod.classifySettingsSaveResponse({ state: "saved_reload_failed" }, "摘要模型");
  assert.equal(reloadFailed.outcome, "saved_reload_failed");
  assert.equal(reloadFailed.lockSubmit, true);
  assert.equal(reloadFailed.clearDraft, false);

  const unknownMissing = outcomeMod.classifySettingsSaveResponse(undefined, "摘要模型");
  assert.equal(unknownMissing.outcome, "unknown");
  assert.equal(unknownMissing.lockSubmit, true);

  const unknownTimeout = outcomeMod.classifySettingsSaveError({ isTimeout: true, code: "timeout" }, "摘要模型");
  assert.equal(unknownTimeout.outcome, "timeout");
  assert.equal(unknownTimeout.lockSubmit, true);
  assert.ok(unknownTimeout.notice.includes("超时"));

  // Scoped draft persistence survives partial section failure and isolates scopes.
  outcomeMod.clearPersistedSettingsScope();
  outcomeMod.setPersistedFieldDraft("scope-a", "memory", "memory.retrieval.embed_model", "rev-1", "custom-embed", {
    outcome: "conflict",
    notice: "conflict-msg",
    submitLocked: false,
  });
  const hitA = outcomeMod.getPersistedFieldDraft("scope-a", "memory", "memory.retrieval.embed_model", "rev-1");
  assert.equal(hitA?.value, "custom-embed");
  assert.equal(hitA?.baseRevision, "rev-1");
  assert.equal(
    outcomeMod.getPersistedFieldDraft("scope-b", "memory", "memory.retrieval.embed_model", "rev-1"),
    undefined,
  );
  outcomeMod.clearPersistedSettingsScope("scope-a");
  assert.equal(
    outcomeMod.getPersistedFieldDraft("scope-a", "memory", "memory.retrieval.embed_model"),
    undefined,
  );
});
