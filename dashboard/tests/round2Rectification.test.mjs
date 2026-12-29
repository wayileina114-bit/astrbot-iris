import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";
import { computed, reactive, ref, watch } from "vue";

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
  return 0.2126 * r + 0.7152 * g + 0.7152 * 0 + 0.0722 * b;
}

function contrastRatio(hex1, hex2) {
  const l1 = hexLuminance(hex1);
  const l2 = hexLuminance(hex2);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

// =========================================================================
// F08: Unified Session Delete, Back-Nav Refresh & Ref-Counted Byte-Budgeted LRU
// =========================================================================

function createUseSessionsHarness(chatApiOverrides = {}) {
  const src = readFileSync(
    new URL("dashboard/src/composables/useSessions.ts", CORE_ROOT),
    "utf8",
  );
  const fnCode = extractTsFunction(src, "useSessions");
  const pushedRoutes = [];
  const context = vm.createContext({
    exports: {},
    ref,
    reactive,
    computed,
    Map,
    Set,
    Array,
    useRouter: () => ({ push: (p) => pushedRoutes.push(p) }),
    console: { error() {} },
    getStoredSelectedChatConfigId: () => "default",
    buildWebchatUmoDetails: (id) => ({ umo: `webchat:${id}` }),
    configRouteApi: { upsert: async () => ({}) },
    chatApi: {
      listSessions: async () => ({
        data: {
          status: "ok",
          data: { sessions: [], page: 1, page_size: 30, total: 0 },
        },
      }),
      deleteSession: async () => ({ data: { status: "ok" } }),
      batchDeleteSessions: async () => ({
        data: {
          status: "ok",
          data: { deleted_count: 0, failed_count: 0, failed_items: [] },
        },
      }),
      ...chatApiOverrides,
    },
  });
  vm.runInContext(
    transpileTs(`export ${fnCode}`, "useSessions.ts"),
    context,
  );
  return { state: context.exports.useSessions(), pushedRoutes };
}

test("F08: delete B while editing A keeps currSessionId=A; failed delete never swallows or clears currSessionId; partial batch delete returns structured result", async () => {
  let serverSessions = [
    { session_id: "A", display_name: "Alpha" },
    { session_id: "B", display_name: "Beta" },
    { session_id: "C", display_name: "Gamma" },
  ];
  const { state } = createUseSessionsHarness({
    listSessions: async () => ({
      data: {
        status: "ok",
        data: {
          sessions: [...serverSessions],
          page: 1,
          page_size: 30,
          total: serverSessions.length,
        },
      },
    }),
    deleteSession: async (id) => {
      if (id === "FAIL") {
        throw new Error("500 internal error");
      }
      serverSessions = serverSessions.filter((s) => s.session_id !== id);
      return { data: { status: "ok" } };
    },
    batchDeleteSessions: async ({ session_ids }) => {
      const failed = session_ids.filter((id) => id === "A");
      const deleted = session_ids.filter((id) => id !== "A");
      serverSessions = serverSessions.filter((s) => !deleted.includes(s.session_id));
      return {
        data: {
          status: "ok",
          data: {
            deleted_count: deleted.length,
            failed_count: failed.length,
            failed_items: failed.map((session_id) => ({
              session_id,
              reason: "locked",
            })),
          },
        },
      };
    },
  });

  await state.getSessions();
  state.currSessionId.value = "A";
  state.selectedSessions.value = ["A", "B"];

  // 1. Delete B while editing A -> A stays active!
  const resB = await state.deleteSession("B");
  assert.deepEqual([...resB.deletedIds], ["B"]);
  assert.deepEqual([...resB.failedIds], []);
  assert.equal(resB.refreshFailed, false);
  assert.equal(resB.currentSessionDeleted, false);
  assert.equal(state.currSessionId.value, "A");
  assert.deepEqual([...state.selectedSessions.value], ["A"]);

  // 2. Failed single delete on current session -> NEVER swallows or clears currSessionId!
  state.currSessionId.value = "FAIL";
  const resFail = await state.deleteSession("FAIL");
  assert.deepEqual([...resFail.deletedIds], []);
  assert.deepEqual([...resFail.failedIds], ["FAIL"]);
  assert.equal(resFail.currentSessionDeleted, false);
  assert.match(resFail.error, /500 internal error/);
  assert.equal(state.currSessionId.value, "FAIL");

  // 3. Partial batch delete of [A, C] where A fails and C succeeds -> A stays active, C deleted
  state.currSessionId.value = "A";
  const resBatch = await state.batchDeleteSessions(["A", "C"]);
  assert.deepEqual([...resBatch.deletedIds], ["C"]);
  assert.deepEqual([...resBatch.failedIds], ["A"]);
  assert.equal(resBatch.currentSessionDeleted, false);
  assert.equal(resBatch.refreshFailed, false);
  assert.equal(state.currSessionId.value, "A");
  assert.deepEqual(
    [...state.sessions.value.map((s) => s.session_id)],
    ["A"],
  );
});

test("F08: back-nav to deleted session re-verifies existence instead of skipping via stale loadedSessions", async () => {
  const chatSrc = readFileSync(
    new URL("dashboard/src/components/chat/Chat.vue", CORE_ROOT),
    "utf8",
  )
    .split('<script setup lang="ts">')[1]
    .split("</script>")[0];
  const selectFn = extractTsFunction(chatSrc, "selectSession");
  const isKnownFn = extractTsFunction(chatSrc, "isKnownSession");

  const replacedRoutes = [];
  const infoToasts = [];
  let loadCalls = 0;
  const context = vm.createContext({
    sessions: ref([{ session_id: "alive" }]),
    projectSessions: ref([]),
    projectSessionsById: ref({}),
    currSessionId: ref("alive"),
    selectedProjectId: ref(null),
    replyTarget: ref(null),
    loadedSessions: reactive({ deleted_sid: true }),
    route: reactive({ path: "/chat/deleted_sid" }),
    router: {
      push: async () => {},
      replace: async (p) => replacedRoutes.push(p),
    },
    showChatWorkspace: () => {},
    basePath: () => "/chat",
    loadSessionMessages: async (sid) => {
      loadCalls += 1;
      if (sid === "deleted_sid") return { ok: false, notFound: true };
      return { ok: true };
    },
    ensureSessionMediaResolved: () => {},
    readSessionProviderSelection: () => null,
    setProviderSelection: () => {},
    scrollToBottom: () => {},
    focusChatInput: async () => {},
    toast: { info: (m) => infoToasts.push(m) },
    tm: (k) => k,
  });
  vm.runInContext(transpileTs(`${isKnownFn}\n${selectFn}`), context);

  // Back-nav triggers selectSession(id, false) even when loadedSessions[id] was previously true
  await context.selectSession("deleted_sid", false);
  assert.equal(loadCalls, 1, "must re-verify deleted session with backend");
  assert.equal(context.currSessionId.value, "");
  assert.deepEqual(replacedRoutes, ["/chat"]);
  assert.deepEqual(infoToasts, ["conversation.sessionNotFound"]);
});

test("F08: 4 sessions x 50 media on real useMessages cache bounds Blob count & bytes, protects active session, tracks & evicts stale-epoch Blobs, and leaves 0 orphans after release/unmount", async () => {
  const src = readFileSync(
    new URL("dashboard/src/composables/useMessages.ts", CORE_ROOT),
    "utf8",
  );
  const fns = [
    "getPartMediaCacheKey",
    "revokeBlobCacheKey",
    "syncSessionBlobRefs",
    "evictUnusedBlobCacheEntries",
    "resolvePartMedia",
    "releaseSession",
  ]
    .map((n) => extractTsFunction(src, n))
    .join("\n");

  const currentSessionId = ref("s1");
  const messagesBySession = reactive({});
  const loadedSessions = reactive({});
  const paginationBySession = reactive({});
  const sessionDetails = reactive({});
  const sessionProjects = reactive({});
  const sessionLoadEpochs = reactive({});
  const activeConnections = reactive({});
  const loadingMessagesState = ref(false);
  const loadingSessionId = ref(null);
  const createdUrls = new Set();
  const revokedUrls = new Set();
  let urlSeq = 0;

  const pendingDeferred = new Map();

  const context = vm.createContext({
    Map,
    Set,
    Array,
    Object,
    Number,
    Math,
    Boolean,
    String,
    console: { error() {} },
    options: { currentSessionId },
    messagesBySession,
    loadedSessions,
    paginationBySession,
    sessionDetails,
    sessionProjects,
    sessionLoadEpochs,
    activeConnections,
    chatWebSockets: {},
    loadingMessagesState,
    loadingSessionId,
    deltaBatcher: { discard() {} },
    closeTrackedWebSocket() {},
    attachmentBlobCache: new Map(),
    attachmentBlobUrls: new Map(),
    attachmentBlobStaleUrls: new Map(),
    attachmentBlobBytes: new Map(),
    attachmentBlobSessions: new Map(),
    attachmentBlobWaiters: new Map(),
    MAX_ATTACHMENT_BLOB_CACHE: 80,
    MAX_ATTACHMENT_BLOB_BYTES: 80 * 1024,
    attachmentBlobTotalBytes: 0,
    mediaCacheDisposed: false,
    fileApi: {
      contentUrl: (id) => `/api/v1/files/${id}`,
      getByName: async () => ({ data: new Blob(["x".repeat(1024)]) }),
    },
    fetchWithAuth: async (url) => {
      if (pendingDeferred.has(url)) {
        return pendingDeferred.get(url);
      }
      return {
        ok: true,
        blob: async () => new Blob([new Uint8Array(1024)]),
      };
    },
    URL: {
      createObjectURL: () => {
        const u = `blob:real/${++urlSeq}`;
        createdUrls.add(u);
        return u;
      },
      revokeObjectURL: (u) => {
        revokedUrls.add(u);
      },
    },
  });
  vm.runInContext(transpileTs(fns, "useMessages-real-cache.ts"), context);

  // Load 4 sessions x 50 media = 200 items through REAL resolvePartMedia + evictUnusedBlobCacheEntries
  for (let s = 1; s <= 4; s += 1) {
    const sid = `s${s}`;
    currentSessionId.value = sid;
    const parts = [];
    messagesBySession[sid] = [{ id: `rec-${s}`, content: { type: "bot", message: parts } }];
    loadedSessions[sid] = true;
    for (let m = 1; m <= 50; m += 1) {
      const part = { type: "image", attachment_id: `${sid}-m${m}` };
      parts.push(part);
      await context.resolvePartMedia(part, () => false, sid);
      assert.ok(part.embedded_url, `expected resolved URL for ${sid}-m${m}`);
    }
    // Active session's 50 blobs must ALL stay alive and unrevoked
    for (const part of parts) {
      assert.ok(part.embedded_url, "active session media must not be cleared");
      assert.ok(!revokedUrls.has(part.embedded_url), "active session URL must not be revoked");
    }
    assert.ok(
      context.attachmentBlobUrls.size <= 80,
      `expected bounded URLs <= 80, got ${context.attachmentBlobUrls.size}`,
    );
    assert.ok(
      context.attachmentBlobTotalBytes <= 80 * 1024,
      `expected bounded bytes <= 80KiB, got ${context.attachmentBlobTotalBytes}`,
    );
  }
  // Inactive sessions s1 & s2 must have had their media evicted and cleared
  const s1Cleared = messagesBySession.s1[0].content.message.filter((p) => !p.embedded_url).length;
  assert.ok(s1Cleared === 50, `expected all 50 s1 inactive parts cleared, got ${s1Cleared}`);

  // Stale-epoch in-flight media on alive session s4 when cache is at capacity:
  // must NOT write to attachmentBlobUrls AND must be immediately evicted & revoked by LRU Pass 1!
  let resolveStaleEpoch;
  pendingDeferred.set(
    "/api/v1/files/stale-epoch-img",
    new Promise((r) => {
      resolveStaleEpoch = r;
    }),
  );
  let epochStale = false;
  const stalePart = { type: "image", attachment_id: "stale-epoch-img" };
  const staleTask = context.resolvePartMedia(stalePart, () => epochStale, "s4");
  epochStale = true;
  resolveStaleEpoch({ ok: true, blob: async () => new Blob([new Uint8Array(2048)]) });
  await staleTask;
  assert.equal(stalePart.embedded_url, undefined);
  assert.equal(context.attachmentBlobUrls.has("att:stale-epoch-img"), false);
  assert.equal(context.attachmentBlobCache.has("att:stale-epoch-img"), false);

  // Release s1..s3 first so cache is below capacity, then verify stale-epoch Blob on s4
  // is tracked in attachmentBlobStaleUrls and revoked cleanly on releaseSession("s4")!
  for (let s = 1; s <= 3; s += 1) {
    context.releaseSession(`s${s}`);
  }
  let resolveStaleUnderCap;
  pendingDeferred.set(
    "/api/v1/files/stale-under-cap",
    new Promise((r) => {
      resolveStaleUnderCap = r;
    }),
  );
  let underCapStale = false;
  const stalePart2 = { type: "image", attachment_id: "stale-under-cap" };
  const staleTask2 = context.resolvePartMedia(stalePart2, () => underCapStale, "s4");
  underCapStale = true;
  resolveStaleUnderCap({ ok: true, blob: async () => new Blob([new Uint8Array(512)]) });
  await staleTask2;
  assert.equal(stalePart2.embedded_url, undefined);
  assert.equal(context.attachmentBlobUrls.has("att:stale-under-cap"), false);
  assert.equal(context.attachmentBlobStaleUrls.has("att:stale-under-cap"), true);

  // Release s4 -> 0 orphan URLs!
  context.releaseSession("s4");
  assert.equal(context.attachmentBlobUrls.size, 0);
  assert.equal(context.attachmentBlobStaleUrls.size, 0);
  assert.equal(context.attachmentBlobTotalBytes, 0);
  assert.equal(
    revokedUrls.size,
    createdUrls.size,
    `expected 0 orphan URLs: created=${createdUrls.size}, revoked=${revokedUrls.size}`,
  );
});

// =========================================================================
// F09: Stream Error Separation, Quote Jump UX, & rowContentSignature
// =========================================================================

test("F09: readSseStream separates JSON.parse vs onPayload errors and never logs raw payload data", async () => {
  const src = readFileSync(
    new URL("dashboard/src/composables/useMessages.ts", CORE_ROOT),
    "utf8",
  );
  const fnCode = extractTsFunction(src, "readSseStream");
  const errorLogs = [];
  const context = vm.createContext({
    TextDecoder,
    console: {
      error: (...args) => errorLogs.push(args.join(" ")),
    },
  });
  vm.runInContext(transpileTs(fnCode), context);

  const secretRaw = "TOP_SECRET_USER_DATA_XYZ123";
  const sseText = [
    `data: {not-valid-json "${secretRaw}"\n\n`,
    `data: {"type":"plain","data":"TRIGGER_HANDLER_THROW_${secretRaw}"}\n\n`,
    `data: {"type":"plain","data":"ok-after-errors"}\n\n`,
  ].join("");

  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(sseText));
      controller.close();
    },
  });

  const received = [];
  await context.readSseStream(stream, (payload) => {
    if (String(payload.data || "").includes("TRIGGER_HANDLER_THROW")) {
      throw new TypeError("boom in handler");
    }
    received.push(payload);
  });

  assert.equal(received.length, 1);
  assert.equal(received[0].data, "ok-after-errors");
  assert.equal(errorLogs.length, 2);
  assert.match(errorLogs[0], /JSON parse error.*count=1/);
  assert.match(errorLogs[1], /payload handler error.*type=plain.*count=1/);
  for (const line of errorLogs) {
    assert.ok(!line.includes(secretRaw), `raw SSE data leaked in console.error: ${line}`);
  }
});

test("F09: scrollToMessage waits on active pagination, supersedes earlier jumps, notifies on missing/cap, and conditionally restores shouldStickToBottom", async () => {
  const chatSrc = readFileSync(
    new URL("dashboard/src/components/chat/Chat.vue", CORE_ROOT),
    "utf8",
  )
    .split('<script setup lang="ts">')[1]
    .split("</script>")[0];
  const waitFn = extractTsFunction(chatSrc, "waitForPaginationIdle");
  const scrollFn = extractTsFunction(chatSrc, "scrollToMessage");

  const scrolledIds = [];
  const toasts = [];
  const pagination = reactive({
    s1: { page: 1, page_size: 20, total: 100, has_more: true, loading: true, error: undefined },
  });
  const activeMessages = ref([{ id: "50", content: { message: [] } }]);
  const shouldStickToBottom = ref(true);

  const context = vm.createContext({
    watch,
    nextTick: async () => {},
    window: { setTimeout, clearTimeout },
    CSS: { escape: (v) => v },
    currSessionId: ref("s1"),
    shouldStickToBottom,
    activeMessages,
    paginationBySession: pagination,
    quoteJumpSeq: 0,
    quoteJumpUserScrolled: false,
    toast: {
      info: (m) => toasts.push({ level: "info", m }),
      error: (m) => toasts.push({ level: "error", m }),
    },
    tm: (k) => k,
    messagesContainer: ref({
      querySelector: (sel) => ({
        scrollIntoView: () => scrolledIds.push(sel),
      }),
      querySelectorAll: () => [],
    }),
    loadEarlierMessages: async () => {
      pagination.s1.has_more = false;
    },
  });
  vm.runInContext(transpileTs(`${waitFn}\n${scrollFn}`), context);

  // Start jump while pagination is actively loading; then pagination finishes revealing id=40
  const jump1 = context.scrollToMessage("40");
  await new Promise((r) => setTimeout(r, 10));
  activeMessages.value.unshift({ id: "40", content: { message: [] } });
  pagination.s1.loading = false;
  await jump1;
  assert.equal(scrolledIds.length, 1);
  assert.match(scrolledIds[0], /40/);

  // Missing target restores shouldStickToBottom when user didn't scroll, and emits toast
  shouldStickToBottom.value = true;
  await context.scrollToMessage("9999");
  assert.equal(shouldStickToBottom.value, true);
  assert.equal(toasts.at(-1)?.m, "reply.notFound");

  // Missing target does NOT restore shouldStickToBottom if user scrolled manually during search
  pagination.s1.has_more = true;
  shouldStickToBottom.value = true;
  context.loadEarlierMessages = async () => {
    context.quoteJumpUserScrolled = true;
    pagination.s1.has_more = false;
  };
  await context.scrollToMessage("8888");
  assert.equal(shouldStickToBottom.value, false);

  // Second quote click supersedes first jump
  scrolledIds.length = 0;
  let releaseFirstLoad;
  pagination.s1.has_more = true;
  context.loadEarlierMessages = () =>
    new Promise((resolve) => {
      releaseFirstLoad = () => {
        pagination.s1.has_more = false;
        resolve();
      };
    });
  const superseded = context.scrollToMessage("7777");
  await new Promise((r) => setTimeout(r, 5));
  const second = context.scrollToMessage("50");
  await second;
  releaseFirstLoad();
  await superseded;
  assert.equal(scrolledIds.length, 1);
  assert.match(scrolledIds[0], /50/);
});

test("F09: rowContentSignature changes on in-place mutation of thread.selected_text, tool.name, tool.result, reasoning, download state, and refs", () => {
  const sfc = readFileSync(
    new URL("dashboard/src/components/chat/ChatMessageList.vue", CORE_ROOT),
    "utf8",
  );
  const script = sfc.split('<script setup lang="ts">')[1].split("</script>")[0];
  const fnNames = [
    "fnv1aHash",
    "cachedPartTextHash",
    "serializedPreviewHash",
    "rowContentSignature",
  ];
  const extracted = fnNames.map((n) => extractTsFunction(script, n)).join("\n");
  const downloadingFiles = ref(new Set());
  const context = vm.createContext({
    WeakMap,
    Map,
    Set,
    Array,
    Math,
    String,
    JSON,
    partTextHashCache: new WeakMap(),
    downloadingFiles,
    messageContent: (m) => m.content || { type: "bot", message: [] },
    messageParts: (m) => m.content?.message || [],
    isAttachmentPart: (p) => ["image", "record", "video", "file"].includes(p.type),
    resolvedMediaUrl: (p) => p.embedded_url || "",
    replyPreview: (_id, sel) => sel || "reply",
    isUserMessage: (m) => m.content?.type === "user",
    recallFootnotes: () => [],
  });
  vm.runInContext(transpileTs(extracted), context);

  const msg = {
    id: "m1",
    created_at: "2026-01-01T00:00:00Z",
    threads: [{ thread_id: "t1", selected_text: "initial quote" }],
    content: {
      type: "bot",
      reasoning: "step 1",
      refs: { used: [{ title: "Doc A" }] },
      message: [
        { type: "plain", text: "hello" },
        {
          type: "tool_call",
          tool_calls: [{ id: "tc-1", name: "search_v1", args: { q: "a" }, result: "" }],
        },
        { type: "file", attachment_id: "file-1", filename: "a.txt" },
      ],
    },
  };

  const s0 = context.rowContentSignature(msg, 0);

  // 1. Mutate thread.selected_text in place
  msg.threads[0].selected_text = "updated quote";
  const s1 = context.rowContentSignature(msg, 0);
  assert.notEqual(s1, s0, "thread.selected_text in-place mutation must change signature");

  // 2. Mutate tool.name in place (with stable tool.id)
  msg.content.message[1].tool_calls[0].name = "search_v2";
  const s2 = context.rowContentSignature(msg, 0);
  assert.notEqual(s2, s1, "tool.name in-place mutation must change signature");

  // 3. Mutate tool.result in place
  msg.content.message[1].tool_calls[0].result = "found 3 items";
  const s3 = context.rowContentSignature(msg, 0);
  assert.notEqual(s3, s2, "tool.result in-place mutation must change signature");

  // 4. Mutate reasoning in place
  msg.content.reasoning = "step 1 -> step 2";
  const s4 = context.rowContentSignature(msg, 0);
  assert.notEqual(s4, s3, "reasoning in-place mutation must change signature");

  // 5. Mutate download state
  downloadingFiles.value = new Set(["file-1"]);
  const s5 = context.rowContentSignature(msg, 0);
  assert.notEqual(s5, s4, "download state mutation must change signature");

  // 6. Mutate refs in place
  msg.content.refs.used.push({ title: "Doc B" });
  const s6 = context.rowContentSignature(msg, 0);
  assert.notEqual(s6, s5, "refs in-place mutation must change signature");
});

// =========================================================================
// F10: Shiki Meta Separation & Zero Static Shiki Bundle in Chat First Paint
// =========================================================================

test("F10: shikiMeta has zero grammar imports and chat first-paint files never statically import shikiLimitedBundle", () => {
  const metaSrc = readFileSync(
    new URL("dashboard/src/utils/shikiMeta.ts", CORE_ROOT),
    "utf8",
  );
  assert.ok(!metaSrc.includes("shiki/langs/"), "shikiMeta must not import shiki grammars");
  assert.ok(!metaSrc.includes("shikiLimitedBundle"), "shikiMeta must not import shikiLimitedBundle");
  assert.ok(Buffer.byteLength(metaSrc, "utf8") < 2048, "shikiMeta must be <2 KB");

  const filesWithoutStaticBundle = [
    "dashboard/src/utils/shiki.js",
    "dashboard/src/components/shared/ThemeAwareMarkdownCodeBlock.vue",
    "dashboard/src/components/chat/chatMarkdownComponents.ts",
    "dashboard/src/components/chat/message_list_comps/IPythonToolBlock.vue",
    "dashboard/src/components/chat/ChatMessageList.vue",
    "dashboard/src/components/chat/StandaloneChat.vue",
    "dashboard/src/components/chat/message_list_comps/ReasoningTimeline.vue",
  ];
  for (const rel of filesWithoutStaticBundle) {
    const src = readFileSync(new URL(rel, CORE_ROOT), "utf8");
    assert.ok(
      !/^\s*import\s+[^;]*shikiLimitedBundle/m.test(src),
      `${rel} must not statically import shikiLimitedBundle`,
    );
  }
});

// =========================================================================
// F11: 4-Locale Navigation Keys & Safe WelcomePage Redirect
// =========================================================================

test("F11: all 4 locales provide native translations for core.navigation.groups.{chat,study,settings,extensionsData}", () => {
  const locales = ["zh-CN", "en-US", "ja-JP", "ru-RU"];
  const keys = ["chat", "study", "settings", "extensionsData"];
  const byLocale = {};
  for (const loc of locales) {
    const raw = readFileSync(
      new URL(`dashboard/src/i18n/locales/${loc}/core/navigation.json`, CORE_ROOT),
      "utf8",
    ).replace(/^\uFEFF/, "");
    byLocale[loc] = JSON.parse(raw).groups;
    for (const k of keys) {
      assert.ok(
        typeof byLocale[loc][k] === "string" && byLocale[loc][k].trim().length > 0,
        `${loc} missing groups.${k}`,
      );
    }
  }
  // Ensure ja-JP and ru-RU did not fall back to English strings
  for (const k of keys) {
    assert.notEqual(byLocale["ja-JP"][k], byLocale["en-US"][k], `ja-JP groups.${k} fell back to English`);
    assert.notEqual(byLocale["ru-RU"][k], byLocale["en-US"][k], `ru-RU groups.${k} fell back to English`);
  }
});

test("F11: WelcomePage maybeRedirectToCompanion preserves any explicit query or hash and tolerates disabled storage", () => {
  const src = readFileSync(
    new URL("dashboard/src/views/WelcomePage.vue", CORE_ROOT),
    "utf8",
  );
  const script = src.split('<script setup lang="ts">')[1].split("</script>")[0];
  const fnCode = extractTsFunction(script, "maybeRedirectToCompanion");

  const replaced = [];
  const route = reactive({ path: "/welcome", query: {}, hash: "" });
  const context = vm.createContext({
    window: {},
    Object,
    route,
    router: { replace: (p) => replaced.push(p) },
    defaultHomeIsCompanion: ref(true),
    companionRoute: ref("/plugin-view/astrbot_plugin_cat_companion/companion"),
    HOME_REDIRECTED_KEY: "astrbot:home_redirected",
    sessionStorage: {
      _m: new Map(),
      getItem(k) {
        return this._m.get(k) ?? null;
      },
      setItem(k, v) {
        this._m.set(k, v);
      },
    },
  });
  vm.runInContext(transpileTs(fnCode), context);

  // Explicit query param prevents redirect
  route.query = { tab: "guide" };
  context.maybeRedirectToCompanion();
  assert.equal(replaced.length, 0);

  // Explicit hash prevents redirect
  route.query = {};
  route.hash = "#onboarding";
  context.maybeRedirectToCompanion();
  assert.equal(replaced.length, 0);

  // Bare /welcome with no query/hash redirects once
  route.hash = "";
  context.maybeRedirectToCompanion();
  assert.deepEqual(replaced, ["/plugin-view/astrbot_plugin_cat_companion/companion"]);
});

// =========================================================================
// F12: StatsSvgChart Contrast/ARIA & ConsoleDisplayer Initial Fetch / Merge
// =========================================================================

test("F12: StatsPage/StatsSvgChart axis and empty-state colors achieve >= 4.5:1 contrast on light and dark surfaces", () => {
  // Light card backgrounds: #FFFFFF and #F5F6F7 vs #4B5563
  assert.ok(contrastRatio("#4B5563", "#FFFFFF") >= 4.5);
  assert.ok(contrastRatio("#4B5563", "#F5F6F7") >= 4.5);
  // Dark card backgrounds: #141720 and #1E2028 vs #B2BCD0 / #A6B0C6
  assert.ok(contrastRatio("#B2BCD0", "#141720") >= 4.5);
  assert.ok(contrastRatio("#B2BCD0", "#1E2028") >= 4.5);
  assert.ok(contrastRatio("#A6B0C6", "#1E2028") >= 4.5);

  const chartSrc = readFileSync(
    new URL("dashboard/src/views/stats/StatsSvgChart.vue", CORE_ROOT),
    "utf8",
  );
  assert.match(chartSrc, /role="list"[\s\S]*role="listitem"/);
  assert.ok(
    !/class="stats-svg-tooltip"[^>]*aria-live=/.test(chartSrc),
    "hover tooltip must not carry aria-live spam",
  );
  assert.match(chartSrc, /class="sr-only"\s+aria-live="polite"/);
});

test("F12: ConsoleDisplayer avoids duplicate initial fetch on first onOpen and merges buffered concurrent + same-timestamp logs without loss or duplication", async () => {
  const sfc = readFileSync(
    new URL("dashboard/src/components/shared/ConsoleDisplayer.vue", CORE_ROOT),
    "utf8",
  );
  const optionsScript = sfc.split("<script>")[1].split("</script>")[0];
  // Extract methods block cleanly by evaluating component definition with mocks
  const cleaned = optionsScript
    .replace(/import[^\n]+\n/g, "")
    .replace(/const \{ tm: translateConsole \}[^\n]+\n/, "const translateConsole = (k) => k;\n")
    .replace("export default ", "module.exports = ");

  let historyFetchCount = 0;
  let resolveHistory;
  let sseCallbacks = null;

  const mod = { exports: {} };
  const fn = new Function(
    "module",
    "markRaw",
    "observeSession",
    "logApi",
    "pluginApi",
    "subscribeLiveLogStream",
    "EventSourcePolyfill",
    "requestAnimationFrame",
    "cancelAnimationFrame",
    "document",
    "window",
    cleaned,
  );
  fn(
    mod,
    (x) => x,
    () => ({ check: () => true, dispose: () => {} }),
    {
      liveUrl: () => "/api/live-log",
      history: () => {
        historyFetchCount += 1;
        return new Promise((resolve) => {
          resolveHistory = resolve;
        });
      },
    },
    { list: async () => ({ data: { data: [] } }) },
    (_url, cbs) => {
      sseCallbacks = cbs;
      return { close() {} };
    },
    class {},
    (cb) => setTimeout(cb, 0),
    (id) => clearTimeout(id),
    { hidden: false, createDocumentFragment: () => ({ childNodes: [], appendChild() {} }) },
    {},
  );

  const comp = mod.exports;
  const instance = {
    ...comp.data(),
    active: true,
    workspaceMode: false,
    $refs: { term: null },
  };
  for (const [k, v] of Object.entries(comp.methods)) {
    instance[k] = v.bind(instance);
  }

  // Start syncStream (Round 3 R07): opens SSE FIRST while buffering during initial history fetch,
  // and avoids duplicate initial history fetch on first onOpen.
  const syncPromise = instance.syncStream();
  assert.equal(historyFetchCount, 1);
  assert.ok(sseCallbacks, "SSE subscription must open immediately while initial history is in-flight");
  assert.equal(instance.initialHistoryInFlight, true);

  // First onOpen fires while initial history is still in-flight -> must NOT duplicate initial history fetch!
  sseCallbacks.onOpen({ reconnected: false, lastEventId: null });
  assert.equal(historyFetchCount, 1, "first onOpen must not duplicate initial history fetch");

  // Resolve initial history snapshot
  resolveHistory({
    data: {
      data: {
        logs: [
          { time: 999, level: "INFO", data: "older-line" },
          { time: 1000, level: "INFO", data: "overlap-line" },
        ],
      },
    },
  });
  await syncPromise;

  // First onOpen after initial history completes also must NOT trigger a 2nd history fetch!
  sseCallbacks.onOpen({ reconnected: false, lastEventId: null });
  assert.equal(historyFetchCount, 1, "first onOpen must not duplicate initial history fetch");

  // Reconnect triggers backfill fetch; live events arriving DURING snapshot are buffered & merged cleanly!
  sseCallbacks.onOpen({ reconnected: true, lastEventId: "10" });
  assert.equal(historyFetchCount, 2);

  // Live events arrive while backfill history is in-flight (1 overlap + 2 same-timestamp distinct lines!)
  sseCallbacks.onMessage({
    lastEventId: "11",
    data: JSON.stringify({ time: 1000, level: "INFO", data: "overlap-line" }),
  });
  sseCallbacks.onMessage({
    lastEventId: "12",
    data: JSON.stringify({ time: 1000, level: "INFO", data: "concurrent-same-ts-a" }),
  });
  sseCallbacks.onMessage({
    lastEventId: "13",
    data: JSON.stringify({ time: 1000, level: "INFO", data: "concurrent-same-ts-b" }),
  });

  resolveHistory({
    data: {
      data: {
        logs: [
          { time: 999, level: "INFO", data: "older-line" },
          { time: 1000, level: "INFO", data: "overlap-line" },
          { time: 1000, level: "INFO", data: "history-same-ts-x" },
        ],
      },
    },
  });
  await new Promise((r) => setTimeout(r, 15));

  // Verify exact merged log integrity: 5 unique lines, 0 lost, 0 duplicated, deterministic order!
  assert.deepEqual(
    instance.localLogCache.map((r) => r.data),
    [
      "older-line",
      "overlap-line",
      "history-same-ts-x",
      "concurrent-same-ts-a",
      "concurrent-same-ts-b",
    ],
  );
});
