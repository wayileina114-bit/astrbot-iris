import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";
import { computed, isRef, reactive, ref, shallowRef, watch } from "vue";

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

function loadModuleFromTs(relativePath, mocks = {}, extraGlobals = {}) {
  const source = readFileSync(new URL(relativePath, CORE_ROOT), "utf8");
  const js = transpileTs(source, relativePath);
  const exportsObj = {};
  const mod = { exports: exportsObj };
  const requireFn = (id) => {
    if (id in mocks) return mocks[id];
    throw new Error(`Unexpected require: ${id} (from ${relativePath})`);
  };
  const argNames = ["require", "module", "exports", "console", ...Object.keys(extraGlobals)];
  const argValues = [requireFn, mod, exportsObj, console, ...Object.values(extraGlobals)];
  const fn = new Function(...argNames, js);
  fn(...argValues);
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

function createDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

// =========================================================================
// R01: Media Upload Session/Account Isolation & Delayed newSession Guard
// =========================================================================

test("R01: session A upload completes after switching to B without leaking into B; account switch discards late upload and revokes blob URL", async () => {
  let authGen = 1;
  const activeSession = ref("session-A");
  const createdUrls = [];
  const revokedUrls = [];
  let urlSeq = 0;

  const deferredA = createDeferred();
  const deferredAuthRace = createDeferred();
  let uploadCall = 0;

  const mediaMod = loadModuleFromTs(
    "dashboard/src/composables/useMediaHandling.ts",
    {
      vue: { ref, reactive, shallowRef, computed, isRef },
      "@/api/v1": {
        fileApi: {
          upload: () => {
            uploadCall += 1;
            return uploadCall === 1 ? deferredA.promise : deferredAuthRace.promise;
          },
          getByName: async () => ({ data: new Blob(["x"]) }),
          initUpload: async () => ({}),
          uploadChunk: async () => ({}),
          completeUpload: async () => ({}),
          abortUpload: async () => ({}),
          statusUpload: async () => ({}),
        },
      },
      "@/composables/useChunkedUpload": {
        useChunkedUpload: () => ({
          percent: ref(0),
          status: ref("idle"),
          errorMessage: ref(""),
          start: async () => null,
          resume: async () => null,
          cancel: async () => {},
        }),
      },
      "@/utils/sessionBoundary": {
        getAuthGeneration: () => authGen,
        isCurrentAuthGeneration: (g) => g === authGen,
      },
    },
    {
      URL: {
        createObjectURL: () => {
          const u = `blob:upload-${++urlSeq}`;
          createdUrls.push(u);
          return u;
        },
        revokeObjectURL: (u) => revokedUrls.push(u),
      },
      FormData: class {
        append() {}
      },
      crypto: undefined,
    },
  );

  const media = mediaMod.useMediaHandling({
    sessionKey: () => activeSession.value,
    getAuthGeneration: () => authGen,
    isCurrentAuthGeneration: (g) => g === authGen,
  });

  // 1. Start upload while on session-A, then switch to session-B before upload finishes
  const fileA = { name: "a.png", size: 128, type: "image/png", lastModified: 1 };
  const uploadTaskA = media.processAndUploadImage(fileA);
  activeSession.value = "session-B";

  deferredA.resolve({
    data: { data: { attachment_id: "att-A", filename: "a.png", type: "image" } },
  });
  const stagedA = await uploadTaskA;
  assert.ok(stagedA, "same-account upload for session A must complete into session A bucket");
  assert.equal(media.stagedFiles.value.length, 0, "session B must NOT see session A's late upload");
  assert.equal(media.getStagedFilesForSession("session-A").length, 1);
  assert.equal(media.getStagedFilesForSession("session-A")[0].attachment_id, "att-A");

  // Switching back to session-A exposes its staged file cleanly
  activeSession.value = "session-A";
  assert.equal(media.stagedFiles.value.length, 1);

  // 2. Start upload under authGen=1, then switch accounts (authGen=2 + clearAllStagedForAuthChange)
  const fileLate = { name: "secret.png", size: 256, type: "image/png", lastModified: 2 };
  const lateTask = media.processAndUploadImage(fileLate);
  authGen = 2;
  media.clearAllStagedForAuthChange();
  assert.deepEqual(revokedUrls, ["blob:upload-1"], "previous account preview URL must be revoked");

  deferredAuthRace.resolve({
    data: { data: { attachment_id: "att-stale", filename: "secret.png", type: "image" } },
  });
  const lateResult = await lateTask;
  assert.equal(lateResult, undefined, "late upload after account switch must be discarded");
  assert.equal(media.stagedFiles.value.length, 0);
  assert.equal(media.getStagedFilesForSession("session-A").length, 0);
  assert.equal(revokedUrls.length, createdUrls.length, "zero orphan preview URLs");
});

test("R01: delayed newSession during session/account switch does not hijack route, bind config, or clear wrong draft", async () => {
  let authGen = 1;
  const pushedRoutes = [];
  const upsertCalls = [];
  const createDeferred1 = createDeferred();
  const createDeferred2 = createDeferred();
  let createCalls = 0;

  const sessionsMod = loadModuleFromTs(
    "dashboard/src/composables/useSessions.ts",
    {
      vue: { ref, computed, reactive },
      "vue-router": {
        useRouter: () => ({ push: (p) => pushedRoutes.push(p) }),
      },
      "@/api/v1": {
        chatApi: {
          createSession: () => {
            createCalls += 1;
            return createCalls === 1
              ? createDeferred1.promise
              : createDeferred2.promise;
          },
          listSessions: async () => ({
            data: { status: "ok", data: { sessions: [], page: 1, page_size: 30, total: 0 } },
          }),
          deleteSession: async () => ({ data: { status: "ok" } }),
          batchDeleteSessions: async () => ({
            data: { status: "ok", data: { deleted_count: 0, failed_count: 0, failed_items: [] } },
          }),
          updateSession: async () => ({ data: { status: "ok" } }),
        },
        configRouteApi: {
          upsert: async (umo, body) => {
            upsertCalls.push({ umo, body });
          },
        },
      },
      "@/utils/chatConfigBinding": {
        getStoredSelectedChatConfigId: () => "custom-cfg",
        buildWebchatUmoDetails: (id) => ({ umo: `webchat:${id}` }),
      },
      "@/utils/sessionBoundary": {
        getAuthGeneration: () => authGen,
        isCurrentAuthGeneration: (g) => g === authGen,
      },
    },
  );

  const sess = sessionsMod.useSessions(false);

  // Case 1: Account switches while createSession is pending -> must NOT bind config or push route!
  const task1 = sess.newSession({ authGeneration: 1 });
  authGen = 2;
  createDeferred1.resolve({
    data: { status: "ok", data: { session_id: "new-old-acct", platform_id: "webchat" } },
  });
  const res1 = await task1;
  assert.equal(res1.cancelled, true);
  assert.equal(res1.sessionId, null);
  assert.equal(sess.currSessionId.value, "");
  assert.equal(pushedRoutes.length, 0);
  assert.equal(upsertCalls.length, 0);

  // Case 2: Same account, but user navigated to another session (isStillValid -> false)
  let stillOnDraft = true;
  const task2 = sess.newSession({
    authGeneration: 2,
    isStillValid: () => stillOnDraft,
  });
  stillOnDraft = false;
  sess.currSessionId.value = "existing-B";
  createDeferred2.resolve({
    data: { status: "ok", data: { session_id: "new-stale-nav", platform_id: "webchat" } },
  });
  const res2 = await task2;
  assert.equal(res2.cancelled, true);
  assert.equal(sess.currSessionId.value, "existing-B");
  assert.equal(pushedRoutes.length, 0);

  // Draft migration respects context matching & refuses mismatched authGeneration/text
  const draftMod = await import("../src/utils/chatDraftStorage.mjs");
  const memMap = new Map([
    ["token", "tok-a"],
    ["user", "alice"],
  ]);
  const fakeStorage = {
    get length() {
      return memMap.size;
    },
    key: (i) => Array.from(memMap.keys())[i] ?? null,
    getItem: (k) => memMap.get(k) ?? null,
    setItem: (k, v) => memMap.set(k, String(v)),
    removeItem: (k) => memMap.delete(k),
  };
  const scope = draftMod.resolveChatDraftScope({ storage: fakeStorage, origin: "https://app.test" });
  draftMod.writeChatDraft("", "hello new chat", { storage: fakeStorage, scope, authGeneration: 2 });

  const rejectedAuth = draftMod.migrateChatDraft("", "sid-9", {
    storage: fakeStorage,
    origin: "https://app.test",
    scope,
    expectedScope: scope,
    expectedText: "hello new chat",
    authGeneration: 1,
    isCurrentAuthGeneration: (g) => g === 2,
  });
  assert.equal(rejectedAuth.migrated, false);
  assert.equal(
    draftMod.readChatDraft("", { storage: fakeStorage, scope, authGeneration: 2 }),
    "hello new chat",
  );

  const okMigrate = draftMod.migrateChatDraft("", "sid-9", {
    storage: fakeStorage,
    origin: "https://app.test",
    scope,
    expectedScope: scope,
    expectedText: "hello new chat",
    authGeneration: 2,
    isCurrentAuthGeneration: (g) => g === 2,
  });
  assert.equal(okMigrate.migrated, true);
  assert.equal(draftMod.readChatDraft("", { storage: fakeStorage, scope }), "");
  assert.equal(draftMod.readChatDraft("sid-9", { storage: fakeStorage, scope }), "hello new chat");

  // Also works in storage-disabled mode (scope === null) scoped by authGeneration
  draftMod.writeChatDraft("", "mem-only draft", { storage: null, scope: null, authGeneration: 7 });
  const memMigrate = draftMod.migrateChatDraft("", "sid-mem", {
    storage: null,
    scope: null,
    expectedScope: null,
    expectedText: "mem-only draft",
    authGeneration: 7,
    isCurrentAuthGeneration: (g) => g === 7,
  });
  assert.equal(memMigrate.migrated, true);
  assert.equal(draftMod.readChatDraft("sid-mem", { storage: null, scope: null, authGeneration: 7 }), "mem-only draft");
  assert.equal(draftMod.readChatDraft("sid-mem", { storage: null, scope: null, authGeneration: 8 }), "");
});

// =========================================================================
// R04 + R10: Unified Physical Blob URL Ledger & Incremental Eviction
// =========================================================================

test("R04 + R10: unified physical blob URL ledger reconciles active, stale, local transferred URLs, history overwrite, release, unmount, and avoids rescan when active session exceeds budget", async () => {
  const currentSessionId = ref("s1");
  const createdUrls = new Set();
  const revokedUrls = new Set();
  let urlSeq = 0;
  let unmountHook = null;

  const pendingDownloads = new Map();

  const messagesMod = loadModuleFromTs(
    "dashboard/src/composables/useMessages.ts",
    {
      vue: {
        computed,
        reactive,
        ref,
        onBeforeUnmount: (fn) => {
          unmountHook = fn;
        },
      },
      "@/i18n/composables": {
        useI18n: () => ({ locale: ref("zh-CN") }),
      },
      "@/api/v1": {
        chatApi: {
          getSession: async (sid) => ({
            data: {
              status: "ok",
              data: {
                history: [
                  {
                    id: "srv-1",
                    content: { type: "user", message: [{ type: "plain", text: `history-${sid}` }] },
                  },
                ],
                page: 1,
                page_size: 50,
                total: 1,
                has_more: false,
              },
            },
          }),
        },
        fileApi: {
          contentUrl: (id) => `/api/v1/files/${id}`,
          getByName: async () => ({ data: { size: 4096 } }),
        },
      },
      "@/api/http": {
        fetchWithAuth: async (url) => {
          if (pendingDownloads.has(url)) {
            return pendingDownloads.get(url);
          }
          const sizeMatch = url.match(/size-(\d+)/);
          const size = sizeMatch ? Number(sizeMatch[1]) : 1024;
          return { ok: true, blob: async () => ({ size }) };
        },
      },
    },
    {
      URL: {
        createObjectURL: () => {
          const u = `blob:ledger-${++urlSeq}`;
          createdUrls.add(u);
          return u;
        },
        revokeObjectURL: (u) => {
          assert.equal(revokedUrls.has(u), false, `URL must never be double-revoked: ${u}`);
          revokedUrls.add(u);
        },
      },
      Blob: globalThis.Blob,
      AbortController: globalThis.AbortController,
      document: undefined,
      window: { setTimeout, clearTimeout },
    },
  );

  const mgr = messagesMod.useMessages({ currentSessionId });

  const assertLedgerExact = (step) => {
    const snap = mgr.getBlobLedgerSnapshot();
    assert.equal(
      snap.trackedBytes,
      snap.exactSumBytes,
      `[${step}] trackedBytes (${snap.trackedBytes}) !== exactSumBytes (${snap.exactSumBytes})`,
    );
    const liveCount = createdUrls.size - revokedUrls.size;
    // Every locally registered URL is also added to createdUrls below
    assert.equal(
      snap.uniqueUrlCount,
      liveCount,
      `[${step}] ledger uniqueUrlCount (${snap.uniqueUrlCount}) !== live physical URLs (${liveCount})`,
    );
  };

  // Step 1: Register locally transferred embedded_url on s1 (simulating Chat.vue send)
  const localUrl1 = "blob:local-sent-1";
  createdUrls.add(localUrl1);
  mgr.messagesBySession.s1 = [
    {
      id: "local-1",
      content: {
        type: "user",
        message: [{ type: "image", attachment_id: "loc-1", embedded_url: localUrl1 }],
      },
    },
  ];
  mgr.registerLocalBlobUrl("s1", localUrl1, 2048);
  assertLedgerExact("after-local-register");
  assert.equal(mgr.getBlobLedgerSnapshot().trackedBytes, 2048);

  // Step 2: Load history overwrite on s1 (server history replaces local message -> localUrl1 must be revoked!)
  await mgr.loadSessionMessages("s1", false, false, false);
  assert.equal(revokedUrls.has(localUrl1), true, "history overwrite must revoke orphaned local blob URL");
  assertLedgerExact("after-history-overwrite");
  assert.equal(mgr.getBlobLedgerSnapshot().trackedBytes, 0);

  // Step 2b: preserveLoadedPages refresh (page > 1) overwriting local record MUST also revoke orphaned local blob URL!
  const localUrlPreserve = "blob:local-preserve-1";
  createdUrls.add(localUrlPreserve);
  mgr.messagesBySession.s1 = [
    {
      id: "srv-1",
      content: {
        type: "user",
        message: [{ type: "image", attachment_id: "loc-p1", embedded_url: localUrlPreserve }],
      },
    },
  ];
  mgr.paginationBySession.s1 = { page: 2, page_size: 50, total: 100, has_more: true, loading: false };
  mgr.registerLocalBlobUrl("s1", localUrlPreserve, 1024);
  assertLedgerExact("before-preserve-loaded-pages");
  await mgr.loadSessionMessages("s1", false, false, true);
  assert.equal(
    revokedUrls.has(localUrlPreserve),
    true,
    "preserveLoadedPages refresh replacing local record must revoke orphaned local blob URL",
  );
  assertLedgerExact("after-preserve-loaded-pages");
  assert.equal(mgr.getBlobLedgerSnapshot().trackedBytes, 0);

  // Step 3: Download active media on s1 + stale response on alive s1
  const dlDeferred = createDeferred();
  pendingDownloads.set("/api/v1/files/stale-size-3000", dlDeferred.promise);
  mgr.messagesBySession.s1 = [
    {
      id: "m1",
      content: {
        type: "bot",
        message: [
          { type: "image", attachment_id: "live-size-1500" },
          { type: "image", attachment_id: "stale-size-3000" },
        ],
      },
    },
  ];
  mgr.ensureSessionMediaResolved("s1");
  await new Promise((r) => setTimeout(r, 15));
  // live-size-1500 is now resolved; remove stale part before stale-size-3000 resolves
  mgr.messagesBySession.s1 = [
    {
      id: "m1",
      content: {
        type: "bot",
        message: [mgr.messagesBySession.s1[0].content.message[0]],
      },
    },
  ];
  dlDeferred.resolve({ ok: true, blob: async () => ({ size: 3000 }) });
  await new Promise((r) => setTimeout(r, 15));
  assertLedgerExact("after-live-and-stale-download");
  assert.equal(mgr.getBlobLedgerSnapshot().trackedBytes, 4500);

  // Step 4: Transfer another local URL to s2, then verify R10 incremental eviction when active s1 > 64 MiB
  const localUrl2 = "blob:local-s2";
  createdUrls.add(localUrl2);
  mgr.messagesBySession.s2 = [
    { id: "m2", content: { type: "user", message: [{ type: "image", embedded_url: localUrl2 }] } },
  ];
  mgr.registerLocalBlobUrl("s2", localUrl2, 4096);
  assertLedgerExact("after-s2-local");

  // Release s1 -> revokes s1 live + stale cleanly, s2 stays intact
  mgr.releaseSession("s1");
  assertLedgerExact("after-release-s1");
  assert.equal(mgr.getBlobLedgerSnapshot().trackedBytes, 4096);

  // Step 5 (R10): Active session s2 alone holds > 64 MiB; registering another local blob on s2
  // must NOT revoke active session URLs and must bail out incrementally without touching s2
  currentSessionId.value = "s2";
  const hugeActiveUrl = "blob:huge-active-s2";
  createdUrls.add(hugeActiveUrl);
  mgr.messagesBySession.s2[0].content.message.push({ type: "image", embedded_url: hugeActiveUrl });
  mgr.registerLocalBlobUrl("s2", hugeActiveUrl, 70 * 1024 * 1024);
  assert.equal(revokedUrls.has(hugeActiveUrl), false, "active session blob must never be revoked");
  assert.equal(revokedUrls.has(localUrl2), false, "active session blob must never be revoked");
  assertLedgerExact("after-active-over-64MiB");

  // Step 6: Unmount cleans every physical URL -> 0 orphans, 0 bytes
  unmountHook();
  assert.equal(mgr.getBlobLedgerSnapshot().uniqueUrlCount, 0);
  assert.equal(mgr.getBlobLedgerSnapshot().trackedBytes, 0);
  assert.equal(revokedUrls.size, createdUrls.size, "zero orphan URLs after unmount");
});

// =========================================================================
// R05: Session Deletion, Missing Status, Count Mismatch & Switch Race
// =========================================================================

test("R05: delete A then switch to B during pending getSessions keeps B active; missing status fails; batchDeleteSessions count mismatch marks unaccounted IDs safely", async () => {
  const pushedRoutes = [];
  const refreshDeferred = createDeferred();

  const sessionsMod = loadModuleFromTs(
    "dashboard/src/composables/useSessions.ts",
    {
      vue: { ref, computed, reactive },
      "vue-router": {
        useRouter: () => ({ push: (p) => pushedRoutes.push(p) }),
      },
      "@/api/v1": {
        chatApi: {
          listSessions: () => refreshDeferred.promise,
          deleteSession: async (id) => {
            if (id === "NO_STATUS") {
              return { data: {} }; // Missing status MUST NOT be treated as ok!
            }
            return { data: { status: "ok" } };
          },
          batchDeleteSessions: async () => ({
            data: {
              status: "ok",
              data: {
                // Inconsistent: requested 3, deleted_count=1, failed_count=2, but failed_items only lists 1!
                deleted_count: 1,
                failed_count: 2,
                failed_items: [{ session_id: "X1", reason: "locked" }],
              },
            },
          }),
          createSession: async () => ({ data: { status: "ok", data: { session_id: "s" } } }),
          updateSession: async () => ({ data: { status: "ok" } }),
        },
        configRouteApi: { upsert: async () => ({}) },
      },
      "@/utils/chatConfigBinding": {
        getStoredSelectedChatConfigId: () => "default",
        buildWebchatUmoDetails: (id) => ({ umo: `webchat:${id}` }),
      },
      "@/utils/sessionBoundary": {
        getAuthGeneration: () => 1,
        isCurrentAuthGeneration: () => true,
      },
    },
  );

  const sess = sessionsMod.useSessions(false);
  sess.sessions.value = [
    { session_id: "A", display_name: "A" },
    { session_id: "B", display_name: "B" },
    { session_id: "NO_STATUS", display_name: "NS" },
  ];
  sess.currSessionId.value = "A";

  // 1. Delete A; while getSessions() is pending, user switches to B!
  const deletePromise = sess.deleteSession("A");
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(sess.currSessionId.value, "", "A cleared immediately upon confirmed delete");
  sess.currSessionId.value = "B"; // User clicks session B while list refresh is in-flight

  refreshDeferred.resolve({
    data: {
      status: "ok",
      data: {
        sessions: [
          { session_id: "B", display_name: "B" },
          { session_id: "NO_STATUS", display_name: "NS" },
        ],
        page: 1,
        page_size: 30,
        total: 2,
      },
    },
  });
  const delRes = await deletePromise;
  assert.deepEqual(delRes.deletedIds, ["A"]);
  assert.equal(delRes.selectionChangedDuringDelete, true);
  assert.equal(delRes.selectionStillOnDeleted, false);
  assert.equal(sess.currSessionId.value, "B", "B must stay active!");

  // 2. Missing status on deleteSession must be treated as failure
  sess.currSessionId.value = "NO_STATUS";
  const nsRes = await sess.deleteSession("NO_STATUS");
  assert.deepEqual(nsRes.deletedIds, []);
  assert.deepEqual(nsRes.failedIds, ["NO_STATUS"]);
  assert.equal(sess.currSessionId.value, "NO_STATUS");

  // 3. Batch delete count mismatch (failed_count > failed_items.length) treats unaccounted IDs safely
  sess.sessions.value = [
    { session_id: "X1", display_name: "X1" },
    { session_id: "X2", display_name: "X2" },
    { session_id: "X3", display_name: "X3" },
  ];
  sess.currSessionId.value = "X2";
  const batchRes = await sess.batchDeleteSessions(["X1", "X2", "X3"]);
  assert.deepEqual(batchRes.deletedIds, [], "unaccounted IDs must NEVER be confirmed deleted");
  assert.deepEqual(batchRes.unconfirmedIds, ["X2", "X3"]);
  assert.deepEqual(batchRes.failedIds, ["X1", "X2", "X3"]);
  assert.equal(sess.currSessionId.value, "X2", "unconfirmed active session must stay intact");

  // 4. Stale getSessions returns false, and 401 redirect respects chatboxMode=false (/chat)
  const slowList = createDeferred();
  const fastList = createDeferred();
  let listIdx = 0;
  const sessRedirectMod = loadModuleFromTs(
    "dashboard/src/composables/useSessions.ts",
    {
      vue: { ref, computed, reactive },
      "vue-router": { useRouter: () => ({ push: (p) => pushedRoutes.push(p) }) },
      "@/api/v1": {
        chatApi: {
          listSessions: () => {
            listIdx += 1;
            if (listIdx === 1) return slowList.promise;
            if (listIdx === 2) return fastList.promise;
            return Promise.reject({ response: { status: 401 } });
          },
        },
        configRouteApi: { upsert: async () => ({}) },
      },
      "@/utils/chatConfigBinding": {
        getStoredSelectedChatConfigId: () => "default",
        buildWebchatUmoDetails: (id) => ({ umo: `webchat:${id}` }),
      },
      "@/utils/sessionBoundary": {
        getAuthGeneration: () => 1,
        isCurrentAuthGeneration: () => true,
      },
    },
  );
  const sChat = sessRedirectMod.useSessions(false);
  const pSlow = sChat.getSessions();
  const pFast = sChat.getSessions();
  fastList.resolve({
    data: { status: "ok", data: { sessions: [], page: 1, page_size: 30, total: 0 } },
  });
  slowList.resolve({
    data: { status: "ok", data: { sessions: [], page: 1, page_size: 30, total: 0 } },
  });
  assert.equal(await pFast, true);
  assert.equal(await pSlow, false, "superseded getSessions must return false");

  await sChat.getSessions();
  assert.equal(pushedRoutes.at(-1), "/auth/login?redirect=%2Fchat");
});

// =========================================================================
// R06: Single-Deadline Quote Jump & Preserved shouldFollow Across Overlap
// =========================================================================

test("R06: permanent loading terminates within single deadline with 1 toast; overlapping jump preserves original shouldFollow intent", async () => {
  const chatSrc = readFileSync(
    new URL("dashboard/src/components/chat/Chat.vue", CORE_ROOT),
    "utf8",
  )
    .split('<script setup lang="ts">')[1]
    .split("</script>")[0];
  const waitFn = extractTsFunction(chatSrc, "waitForPaginationIdle");
  const scrollFn = extractTsFunction(chatSrc, "scrollToMessage");

  const toasts = [];
  const pagination = reactive({
    s1: { page: 1, page_size: 20, total: 100, has_more: true, loading: true, error: undefined },
  });
  const activeMessages = ref([{ id: "50", content: { message: [] } }]);
  const shouldStickToBottom = ref(true);

  const context = vm.createContext({
    watch,
    Date,
    Promise,
    nextTick: async () => {},
    window: { setTimeout, clearTimeout },
    globalThis: { __ASTRBOT_QUOTE_JUMP_TIMEOUT_MS__: 60 },
    CSS: { escape: (v) => v },
    currSessionId: ref("s1"),
    shouldStickToBottom,
    activeMessages,
    paginationBySession: pagination,
    quoteJumpSeq: 0,
    quoteJumpUserScrolled: false,
    quoteJumpSavedStick: null,
    activeQuoteJumpCancel: null,
    toast: {
      info: (m) => toasts.push({ level: "info", m }),
      error: (m) => toasts.push({ level: "error", m }),
    },
    tm: (k) => k,
    messagesContainer: ref({
      querySelector: () => null,
      querySelectorAll: () => [],
    }),
    loadEarlierMessages: async () => {
      pagination.s1.has_more = false;
    },
  });
  vm.runInContext(transpileTs(`${waitFn}\n${scrollFn}`), context);

  // 1. Permanent state.loading = true terminates cleanly within the single deadline!
  const start = Date.now();
  await context.scrollToMessage("missing-while-loading");
  const elapsed = Date.now() - start;
  assert.ok(elapsed < 500, `must terminate promptly on deadline, took ${elapsed}ms`);
  assert.equal(toasts.length, 1, "must show at most ONE failure toast");
  assert.equal(toasts[0].m, "reply.jumpTimeout");
  assert.equal(shouldStickToBottom.value, true, "must restore initial shouldStickToBottom");

  // 2. Overlapping jumps preserve ORIGINAL shouldStickToBottom=true intent even when jump 1 flipped it to false!
  toasts.length = 0;
  pagination.s1.loading = false;
  pagination.s1.has_more = true;
  shouldStickToBottom.value = true;
  const pageDeferred = createDeferred();
  context.loadEarlierMessages = () => pageDeferred.promise;

  const jump1 = context.scrollToMessage("missing-1");
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(shouldStickToBottom.value, false, "jump 1 temporarily paused bottom-following");

  // Start overlapping jump 2 while jump 1 is still pending, then let pagination exhaust with not-found
  context.loadEarlierMessages = async () => {
    pagination.s1.has_more = false;
  };
  const jump2 = context.scrollToMessage("missing-2");
  await jump2;
  pageDeferred.resolve();
  await jump1;

  assert.equal(
    shouldStickToBottom.value,
    true,
    "overlapping jump 2 must preserve and restore the original shouldStickToBottom=true intent",
  );
  assert.equal(toasts.length, 1, "superseded jump 1 must not emit a duplicate toast");
  assert.equal(toasts[0].m, "reply.notFound");
});

// =========================================================================
// R07: ConsoleDisplayer SSE-First Buffering & Hub-Level 401/403 Auth Guard
// =========================================================================

test("R07: ConsoleDisplayer opens SSE FIRST and buffers live events (10,11,12) during delayed history + plugin-names fetch without loss or duplication", async () => {
  const sfc = readFileSync(
    new URL("dashboard/src/components/shared/ConsoleDisplayer.vue", CORE_ROOT),
    "utf8",
  );
  const optionsScript = sfc.split("<script>")[1].split("</script>")[0];
  const cleaned = optionsScript
    .replace(/import[^\n]+\n/g, "")
    .replace(
      /const \{ tm: translateConsole \}[^\n]+\n/,
      "const translateConsole = (k) => k;\n",
    )
    .replace("export default ", "module.exports = ");

  const historyDeferred = createDeferred();
  const pluginsDeferred = createDeferred();
  let sseCallbacks = null;
  let historyCalls = 0;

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
        historyCalls += 1;
        return historyDeferred.promise;
      },
    },
    { list: () => pluginsDeferred.promise },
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
    workspaceMode: true,
    $refs: { term: null },
  };
  for (const [k, v] of Object.entries(comp.methods)) {
    instance[k] = v.bind(instance);
  }

  const syncTask = instance.syncStream();
  // SSE MUST open immediately BEFORE history or plugin names finish!
  assert.ok(sseCallbacks, "SSE must open first before history completes");
  assert.equal(instance.initialHistoryInFlight, true);
  assert.equal(historyCalls, 1);

  // Live events 10 (overlap with history), 11, 12 arrive while history & plugins are still pending
  sseCallbacks.onMessage({
    lastEventId: "10",
    data: JSON.stringify({ seq: 10, time: 1000, level: "INFO", data: "event-10" }),
  });
  sseCallbacks.onMessage({
    lastEventId: "11",
    data: JSON.stringify({ seq: 11, time: 1001, level: "INFO", data: "event-11" }),
  });
  sseCallbacks.onMessage({
    lastEventId: "12",
    data: JSON.stringify({ seq: 12, time: 1002, level: "INFO", data: "event-12" }),
  });

  // Resolve history BEFORE pluginsDeferred resolves — slow plugin names must NOT block syncStream or logs!
  historyDeferred.resolve({
    data: {
      data: {
        logs: [
          { seq: 9, time: 999, level: "INFO", data: "event-9" },
          { seq: 10, time: 1000, level: "INFO", data: "event-10" },
        ],
      },
    },
  });
  await syncTask;

  assert.deepEqual(
    instance.localLogCache.map((r) => r.data),
    ["event-9", "event-10", "event-11", "event-12"],
    "events 9, 10, 11, 12 must appear in exact order with 0 drop and 0 dupe even while pluginsDeferred is still pending",
  );

  // Resolve slow plugin names afterward without breaking logs
  pluginsDeferred.resolve({
    data: { data: [{ name: "my_plug", display_name: "My Plugin" }] },
  });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(instance.pluginDisplayNames.my_plug, "My Plugin");
});

test("R07: liveLogHub retains 401/403 rejection across unmount/remount under same authGeneration and allows reconnect after authGeneration advances", () => {
  let authGen = 1;
  let token = "tok-1";
  const created = [];

  class FakeES {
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
      "event-source-polyfill": { EventSourcePolyfill: FakeES },
      "../api/http": { getToken: () => token, getStoredUsername: () => "alice" },
      "./sessionBoundary.js": {
        getAuthGeneration: () => authGen,
        observeSession: () => ({ check: () => true, dispose: () => {} }),
      },
    },
  );

  const hub = createLiveLogHub({
    EventSourceCtor: FakeES,
    getToken: () => token,
    getUser: () => "alice",
    getAuthGeneration: () => authGen,
    isHidden: () => false,
    addVisibilityListener: () => () => {},
  });

  // Subscribe -> backend responds 401 -> subscriber unmounts & closes
  const sub1 = hub.subscribe("/api/live-log", {});
  assert.equal(created.length, 1);
  created[0].onerror({ status: 401 });
  sub1.close();
  assert.equal(hub.getActiveChannelCount(), 0);

  // Remount under SAME authGeneration -> must NOT reconnect!
  const sub2 = hub.subscribe("/api/live-log", {});
  assert.equal(
    created.length,
    1,
    "remount under same authGeneration after 401 must NOT reconnect",
  );
  sub2.close();

  // Advance authGeneration (e.g. fresh login) -> fresh connect IS permitted!
  authGen = 2;
  const sub3 = hub.subscribe("/api/live-log", {});
  assert.equal(created.length, 2, "advancing authGeneration must permit fresh SSE connect");
  sub3.close();
});

// =========================================================================
// R08: i18n Async Race Cancellation & Hardcoded Chinese Check
// =========================================================================

test("R08: i18n async race zh -> en(slow) -> ja(fast) ends in ja-JP; zh -> en(slow) -> zh cancels en; failed load preserves active locale", async () => {
  const enDeferred1 = createDeferred();
  const jaDeferred = createDeferred();
  const enDeferred2 = createDeferred();
  let enCalls = 0;

  const dispatchedEvents = [];
  const docStub = { documentElement: { lang: "zh-CN" } };
  const winStub = {
    dispatchEvent: (ev) => {
      dispatchedEvents.push(ev);
      return true;
    },
  };
  const storageMap = new Map();
  const storageStub = {
    getItem: (k) => storageMap.get(k) ?? null,
    setItem: (k, v) => storageMap.set(k, String(v)),
  };

  const i18nMod = loadModuleFromTs(
    "dashboard/src/i18n/composables.ts",
    {
      vue: { ref, computed },
      "./translations": { localeLoaders: {} },
    },
    {
      document: docStub,
      window: winStub,
      localStorage: storageStub,
      CustomEvent: class {
        constructor(type, init) {
          this.type = type;
          this.detail = init?.detail;
        }
      },
    },
  );

  const ctrl = i18nMod.createI18nController({
    "zh-CN": async () => ({ hello: "你好" }),
    "en-US": () => {
      enCalls += 1;
      if (enCalls === 1) return enDeferred1.promise;
      if (enCalls === 2) return enDeferred2.promise;
      return Promise.reject(new Error("network down"));
    },
    "ja-JP": () => jaDeferred.promise,
    "ru-RU": async () => ({ hello: "Привет" }),
  });

  // Init zh-CN
  assert.equal(await ctrl.initI18n("zh-CN"), true);
  assert.equal(ctrl.currentLocale.value, "zh-CN");
  assert.equal(ctrl.translations.value.hello, "你好");

  // 1. zh -> en(slow) -> ja(fast)
  const pEn1 = ctrl.setLocale("en-US");
  const pJa = ctrl.setLocale("ja-JP");
  jaDeferred.resolve({ hello: "こんにちは" });
  assert.equal(await pJa, true);
  assert.equal(ctrl.currentLocale.value, "ja-JP");
  assert.equal(ctrl.translations.value.hello, "こんにちは");

  // Slow en resolves AFTER ja -> MUST NOT clobber translations or locale!
  enDeferred1.resolve({ hello: "Hello" });
  assert.equal(await pEn1, false);
  assert.equal(ctrl.currentLocale.value, "ja-JP");
  assert.equal(ctrl.translations.value.hello, "こんにちは");
  assert.equal(docStub.documentElement.lang, "ja-JP");

  // 2. Switch back to zh-CN, then zh -> en(slow) -> zh cancels slow en!
  assert.equal(await ctrl.setLocale("zh-CN"), true);
  const pEn2 = ctrl.setLocale("en-US");
  const pBackZh = ctrl.setLocale("zh-CN");
  assert.equal(await pBackZh, true);
  enDeferred2.resolve({ hello: "Hello-late" });
  assert.equal(await pEn2, false);
  assert.equal(ctrl.currentLocale.value, "zh-CN");
  assert.equal(ctrl.translations.value.hello, "你好");

  // 3. Failed load preserves active locale & translations cleanly and reports error
  const failed = await ctrl.setLocale("en-US");
  assert.equal(failed, false);
  assert.equal(ctrl.currentLocale.value, "zh-CN");
  assert.equal(ctrl.translations.value.hello, "你好");
  assert.match(ctrl.localeLoadError.value || "", /network down/);
});

// =========================================================================
// R09: Storage-Disabled Full Login Flow & Safe Chunk Reload Guard
// =========================================================================

test("R09: storage-disabled (SecurityError on get & set) full login -> Bearer attached -> stale 401 ignored -> logout clears memory token", async () => {
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const originalStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  const nativeFetch = globalThis.fetch;

  const throwingStorage = {
    get length() {
      throw new DOMException("Blocked", "SecurityError");
    },
    key() {
      throw new DOMException("Blocked", "SecurityError");
    },
    getItem() {
      throw new DOMException("Blocked", "SecurityError");
    },
    setItem() {
      throw new DOMException("Blocked", "SecurityError");
    },
    removeItem() {
      throw new DOMException("Blocked", "SecurityError");
    },
  };

  const fetchCalls = [];
  const win = Object.assign(new EventTarget(), {
    location: {
      href: "http://localhost:6185/#/auth/login",
      origin: "http://localhost:6185",
      hash: "#/auth/login",
    },
    fetch: async (input, init) => {
      const headers = new Headers(init?.headers);
      fetchCalls.push({ input, headers });
      return new Response("{}", { status: 200 });
    },
  });

  try {
    Object.defineProperty(globalThis, "window", {
      configurable: true,
      writable: true,
      value: win,
    });
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      writable: true,
      value: throwingStorage,
    });

    const boundary = await import("../src/utils/sessionBoundary.js");
    const http = await import("../src/api/http.ts");
    http.setupHttpClient();

    const observed = [];
    const obs = boundary.observeSession((authed, meta) => {
      observed.push({ authed, meta });
    });

    // 1. Login in storage-disabled browser -> falls back cleanly to tab-scoped memory!
    const { storageUnavailable } = http.setAuthSession("mem-tok-1", "alice");
    assert.equal(storageUnavailable, true);
    assert.equal(http.isAuthStorageUnavailable(), true);
    assert.equal(http.getToken(), "mem-tok-1");
    assert.equal(http.getStoredUsername(), "alice");
    const loginGen = boundary.advanceAuthSession(true, "login");
    assert.equal(observed.at(-1)?.authed, true);
    assert.equal(observed.at(-1)?.meta?.generation, loginGen);

    // 2. Protected fetch & Axios requests attach Bearer token from memory!
    await http.fetchWithAuth("/api/v1/protected");
    assert.equal(
      fetchCalls.at(-1)?.headers.get("Authorization"),
      "Bearer mem-tok-1",
    );

    let capturedHeader = "";
    let capturedConfig = null;
    await http.apiV1Client.get("/protected", {
      adapter: async (config) => {
        capturedHeader =
          typeof config.headers.get === "function"
            ? config.headers.get("Authorization")
            : config.headers.Authorization;
        capturedConfig = config;
        return { status: 200, statusText: "OK", headers: {}, data: {}, config };
      },
    });
    assert.equal(capturedHeader, "Bearer mem-tok-1");

    // 3. Logout clears memory token & advances authGeneration -> zero redirect loop!
    http.clearAuthSessionStorage();
    const logoutGen = boundary.advanceAuthSession(false, "logout");
    assert.equal(http.getToken(), null);
    assert.equal(observed.at(-1)?.authed, false);
    assert.equal(observed.at(-1)?.meta?.generation, logoutGen);

    // 4. A late 401 from the pre-logout request (when current === null!) MUST NOT re-trigger cleanup!
    let cleanupRuns = 0;
    const unregister = http.registerUnauthorizedCleanup(() => {
      cleanupRuns += 1;
    });
    await assert.rejects(
      http.apiV1Client.get("/protected", {
        adapter: async () => {
          throw Object.assign(new Error("late 401"), {
            config: capturedConfig,
            response: { status: 401, data: {} },
          });
        },
      }),
      /late 401/,
    );
    assert.equal(cleanupRuns, 0, "stale 401 from previous authGeneration must be ignored when current===null");
    unregister();
    obs.dispose();
  } finally {
    globalThis.fetch = nativeFetch;
    if (originalWindow) Object.defineProperty(globalThis, "window", originalWindow);
    else delete globalThis.window;
    if (originalStorage) Object.defineProperty(globalThis, "localStorage", originalStorage);
    else delete globalThis.localStorage;
  }
});

test("R09: chunkReloadGuard throttles via window.name when sessionStorage throws and never reloads when both fail", () => {
  const guardMod = loadModuleFromTs("dashboard/src/utils/chunkReloadGuard.ts", {});
  const chunkErr = new TypeError("Failed to fetch dynamically imported module: /assets/Foo.js");

  const brokenSessionStorage = {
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

  // Case 1: sessionStorage disabled, window.name works -> reloads ONCE, 2nd call within 15s does NOT reload!
  let reloads = 0;
  const events = [];
  const win1 = {
    name: "",
    location: {
      hash: "#/chat",
      reload: () => {
        reloads += 1;
      },
    },
    dispatchEvent: (ev) => {
      events.push(ev);
      return true;
    },
  };
  let nowTs = 100_000;
  const first = guardMod.handleDynamicChunkLoadError(chunkErr, "/chat", {
    sessionStorage: brokenSessionStorage,
    windowObj: win1,
    documentObj: null,
    now: () => nowTs,
  });
  assert.equal(first.reloaded, true);
  assert.equal(first.mechanism, "windowName");
  assert.equal(reloads, 1);

  nowTs += 2_000; // 2s later -> persistent 404 MUST NOT reload!
  const second = guardMod.handleDynamicChunkLoadError(chunkErr, "/chat", {
    sessionStorage: brokenSessionStorage,
    windowObj: win1,
    documentObj: null,
    now: () => nowTs,
  });
  assert.equal(second.reloaded, false);
  assert.equal(reloads, 1, "must NOT infinite-reload on persistent 404");
  assert.equal(events.length, 1);

  // Case 2: BOTH sessionStorage AND window.name unavailable -> NEVER reloads!
  let reloads2 = 0;
  const win2 = {
    get name() {
      return "foreign-app-window-name";
    },
    location: {
      hash: "#/stats",
      reload: () => {
        reloads2 += 1;
      },
    },
    dispatchEvent: () => true,
  };
  const third = guardMod.handleDynamicChunkLoadError(chunkErr, "/stats", {
    sessionStorage: brokenSessionStorage,
    windowObj: win2,
    documentObj: null,
    now: () => nowTs,
  });
  assert.equal(third.reloaded, false);
  assert.equal(third.mechanism, "none");
  assert.equal(reloads2, 0, "must never reload when no throttle persistence is available");
});

// =========================================================================
// R10: serializedPreviewHash WeakMap Cache & IPythonToolBlock Lazy Shiki
// =========================================================================

test("R10: serializedPreviewHash skips JSON.stringify on unchanged objects while staying reactive to in-place mutations", () => {
  const sfc = readFileSync(
    new URL("dashboard/src/components/chat/ChatMessageList.vue", CORE_ROOT),
    "utf8",
  );
  const script = sfc.split('<script setup lang="ts">')[1].split("</script>")[0];
  const extracted = [
    "fnv1aHash",
    "serializedPreviewHash",
  ]
    .map((n) => extractTsFunction(script, n))
    .join("\n");

  let stringifyCalls = 0;
  const spyJSON = {
    stringify: (...args) => {
      stringifyCalls += 1;
      return JSON.stringify(...args);
    },
  };
  const cache = new WeakMap();
  const context = vm.createContext({
    WeakMap,
    Set,
    Array,
    Object,
    Math,
    String,
    JSON: spyJSON,
    previewHashCache: cache,
  });
  vm.runInContext(transpileTs(extracted), context);

  const refs = { used: [{ title: "Doc A", url: "https://a.test", snippet: "x".repeat(4096) }] };
  const h1 = context.serializedPreviewHash(refs);
  const h2 = context.serializedPreviewHash(refs);
  assert.equal(h1, h2);
  assert.equal(stringifyCalls, 0, "structured WeakMap hash must never call JSON.stringify on plain objects");
  assert.equal(cache.has(refs), true);

  // In-place array push mutation MUST immediately change hash
  refs.used.push({ title: "Doc B", url: "https://b.test", snippet: "y" });
  const h3 = context.serializedPreviewHash(refs);
  assert.notEqual(h3, h1);

  // In-place nested property mutation MUST immediately change hash
  refs.used[0].title = "Doc A-edited";
  const h4 = context.serializedPreviewHash(refs);
  assert.notEqual(h4, h3);

  // Circular reference safety
  const cyclic = { a: 1 };
  cyclic.self = cyclic;
  assert.equal(typeof context.serializedPreviewHash(cyclic), "number");

  // Date & RegExp distinct values must not collide with {} or each other, and NaN stays cache-stable
  const d1 = { at: new Date(1000) };
  const d2 = { at: new Date(2000) };
  assert.notEqual(context.serializedPreviewHash(d1), context.serializedPreviewHash(d2));
  assert.notEqual(context.serializedPreviewHash({ rx: /foo/i }), context.serializedPreviewHash({ rx: /bar/g }));
  const withNan = { score: Number.NaN };
  assert.equal(context.serializedPreviewHash(withNan), context.serializedPreviewHash(withNan));
});

test("R09: read-only localStorage with stale token cannot shadow in-memory login or cause logout redirect loop; liveLogHub uses in-memory auth fallback", async () => {
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const originalStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");

  const readOnlyStorage = {
    length: 2,
    key: (i) => (i === 0 ? "token" : i === 1 ? "user" : null),
    getItem: (k) => (k === "token" ? "stale-undeletable-tok" : k === "user" ? "stale-user" : null),
    setItem() {
      throw new DOMException("ReadOnly", "SecurityError");
    },
    removeItem() {
      throw new DOMException("ReadOnly", "SecurityError");
    },
  };

  const win = Object.assign(new EventTarget(), {
    location: {
      href: "http://localhost:6185/#/auth/login",
      origin: "http://localhost:6185",
      hash: "#/auth/login",
    },
    fetch: async () => new Response("{}", { status: 200 }),
  });

  try {
    Object.defineProperty(globalThis, "window", {
      configurable: true,
      writable: true,
      value: win,
    });
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      writable: true,
      value: readOnlyStorage,
    });

    const boundary = await import("../src/utils/sessionBoundary.js");
    const http = await import("../src/api/http.ts");

    // 1. Login in read-only storage -> ephemeral token overrides stale localStorage token!
    const { storageUnavailable } = http.setAuthSession("fresh-mem-tok", "bob");
    assert.equal(storageUnavailable, true);
    assert.equal(http.getToken(), "fresh-mem-tok");
    assert.equal(http.getStoredUsername(), "bob");
    boundary.advanceAuthSession(true, "login");

    // 2. Default liveLogHub (without custom getToken/getUser) authenticates via http.ts memory fallback!
    const opened = [];
    class FakeES {
      constructor(url, init) {
        this.url = url;
        this.init = init;
        opened.push(this);
      }
      close() {}
    }
    const { createLiveLogHub } = loadModuleFromTs(
      "dashboard/src/utils/liveLogHub.ts",
      {
        "event-source-polyfill": { EventSourcePolyfill: FakeES },
        "../api/http": {
          getToken: http.getToken,
          getStoredUsername: http.getStoredUsername,
        },
        "./sessionBoundary.js": {
          getAuthGeneration: boundary.getAuthGeneration,
          observeSession: boundary.observeSession,
        },
      },
    );
    const hub = createLiveLogHub({
      EventSourceCtor: FakeES,
      isHidden: () => false,
      addVisibilityListener: () => () => {},
    });
    const sub = hub.subscribe("/api/live-log", {});
    assert.equal(opened.length, 1);
    assert.equal(opened[0].init.headers.Authorization, "Bearer fresh-mem-tok");
    sub.close();

    // 3. Logout in read-only storage -> getToken() MUST be null (never resurrect stale token!)
    const observed = [];
    const obs = boundary.observeSession((authed) => observed.push(authed));
    http.clearAuthSessionStorage();
    boundary.advanceAuthSession(false, "logout");
    assert.equal(http.getToken(), null, "logout must not resurrect undeletable localStorage token");
    assert.equal(http.getStoredUsername(), null);
    assert.equal(http.isAuthStorageUnavailable(), true);
    assert.equal(observed.at(-1), false);

    // Observer created before manual check() also observes authenticated=false despite stale localStorage!
    const observedManual = [];
    const obs2 = boundary.observeSession((authed) => observedManual.push(authed));
    boundary.advanceAuthSession(false, "logout-manual");
    // Simulate a direct check() without CustomEvent detail
    assert.equal(observedManual.at(-1), false);
    obs.dispose();
    obs2.dispose();
  } finally {
    if (originalWindow) Object.defineProperty(globalThis, "window", originalWindow);
    else delete globalThis.window;
    if (originalStorage) Object.defineProperty(globalThis, "localStorage", originalStorage);
    else delete globalThis.localStorage;
  }
});

test("R10: IPythonToolBlock defers Shiki dynamic import until expanded with code", () => {
  const src = readFileSync(
    new URL("dashboard/src/components/chat/message_list_comps/IPythonToolBlock.vue", CORE_ROOT),
    "utf8",
  );
  assert.ok(!src.includes("onMounted("), "IPythonToolBlock must not unconditionally load Shiki in onMounted");
  assert.match(src, /watch\(\s*\[\s*displayExpanded\s*,\s*code\s*\]/);
  assert.match(src, /import\(['"]@\/utils\/shiki['"]\)/);
});
