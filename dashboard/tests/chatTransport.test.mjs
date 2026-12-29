import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";

const useMessagesSource = readFileSync(
  new URL("../src/composables/useMessages.ts", import.meta.url),
  "utf8",
);

function extractFunctions(source, names) {
  const ast = ts.createSourceFile(
    "useMessages.ts",
    source,
    ts.ScriptTarget.Latest,
    true,
  );
  const found = [];
  const visit = (node) => {
    if (ts.isFunctionDeclaration(node) && names.has(node.name?.text)) {
      found.push(node.getText(ast).replace(/^export\s+/, ""));
    }
    ts.forEachChild(node, visit);
  };
  visit(ast);
  assert.equal(
    found.length,
    names.size,
    `Expected ${names.size} functions, found ${found.length}`,
  );
  return found.join("\n");
}

function streamFromChunks(chunks) {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(
          chunk instanceof Uint8Array ? chunk : encoder.encode(chunk),
        );
      }
      controller.close();
    },
  });
}

test("readSseStream handles LF, CRLF, cross-chunk CRLF, split UTF-8, comments, multi-line data, and EOF flush", async () => {
  const code = extractFunctions(useMessagesSource, new Set(["readSseStream"]));
  const context = vm.createContext({
    JSON,
    TextDecoder,
    console: { error: () => {} },
  });
  vm.runInContext(ts.transpile(code), context);

  const encoder = new TextEncoder();
  const chineseBytes = encoder.encode('data: {"text":"你好世界🌍"}\r\n\r\n');
  // Split right inside multi-byte UTF-8 characters.
  const utf8Part1 = chineseBytes.slice(0, 18);
  const utf8Part2 = chineseBytes.slice(18);

  const chunks = [
    ': heartbeat comment\n\n',
    'data: {"step":1}\n\n',
    ': keepalive\r\ndata: {"step":2}\r',
    '\n\r\ndata: {"step":\ndata: 3}\r\n\r\n',
    utf8Part1,
    utf8Part2,
    // Trailing event without trailing blank line flushed at EOF.
    'data: {"step":"eof"}',
  ];

  const received = [];
  await context.readSseStream(streamFromChunks(chunks), (payload) => {
    received.push(payload);
  });

  assert.deepEqual(received, [
    { step: 1 },
    { step: 2 },
    { step: 3 },
    { text: "你好世界🌍" },
    { step: "eof" },
  ]);
});

test("handleWebSocketMessage rejects unknown or cross-session message_id and requires unique candidate when ID is omitted", () => {
  const code = extractFunctions(
    useMessagesSource,
    new Set(["handleWebSocketMessage"]),
  );

  const run1 = {
    sessionId: "sess-a",
    messageId: "msg-1",
    transport: "websocket",
    botRecord: { id: "bot-1" },
    userRecord: { id: "user-1" },
  };
  const run2 = {
    sessionId: "sess-a",
    messageId: "msg-2",
    transport: "websocket",
    botRecord: { id: "bot-2" },
    userRecord: { id: "user-2" },
  };
  const otherSessionRun = {
    sessionId: "sess-b",
    messageId: "msg-other",
    transport: "websocket",
    botRecord: { id: "bot-other" },
    userRecord: { id: "user-other" },
  };

  const activeConnections = {
    "msg-1": run1,
    "msg-other": otherSessionRun,
  };
  const processed = [];
  const finished = [];

  const context = vm.createContext({
    activeConnections,
    getWebSocketConnections: (sid) =>
      Object.values(activeConnections).filter(
        (c) => c.sessionId === sid && c.transport === "websocket",
      ),
    processStreamPayload: (botRecord, payload) => {
      processed.push({ botId: botRecord.id, data: payload.data });
    },
    finishWebSocketStream: (sid, mid) => {
      finished.push({ sid, mid });
    },
    options: { onStreamUpdate: () => {} },
    console: { error: () => {} },
  });
  vm.runInContext(ts.transpile(code), context);

  // 1. Exact message_id match routes cleanly.
  context.handleWebSocketMessage("sess-a", {
    data: JSON.stringify({ message_id: "msg-1", data: "hello" }),
  });
  // 2. Unknown message_id must NOT fall back to run1.
  context.handleWebSocketMessage("sess-a", {
    data: JSON.stringify({ message_id: "msg-unknown", data: "hijack" }),
  });
  // 3. Cross-session message_id must be ignored.
  context.handleWebSocketMessage("sess-a", {
    data: JSON.stringify({ message_id: "msg-other", data: "cross-session" }),
  });
  // 4. Missing message_id with uniquely 1 candidate routes to run1.
  context.handleWebSocketMessage("sess-a", {
    data: JSON.stringify({ data: "unique-legacy" }),
  });
  // 5. Missing message_id with 2 concurrent runs must NOT guess.
  activeConnections["msg-2"] = run2;
  context.handleWebSocketMessage("sess-a", {
    data: JSON.stringify({ data: "ambiguous" }),
  });
  // 6. Explicit message_id for run2 routes to run2 and finishes on end.
  context.handleWebSocketMessage("sess-a", {
    data: JSON.stringify({ message_id: "msg-2", type: "end", data: "done-2" }),
  });

  assert.deepEqual(processed, [
    { botId: "bot-1", data: "hello" },
    { botId: "bot-1", data: "unique-legacy" },
    { botId: "bot-2", data: "done-2" },
  ]);
  assert.deepEqual(finished, [{ sid: "sess-a", mid: "msg-2" }]);
});

test("loadSessionMessages commits text immediately before slow media resolves and blocks stale backfill on epoch change", async () => {
  const code = extractFunctions(
    useMessagesSource,
    new Set([
      "evictUnusedBlobCacheEntries",
      "resolvePartMedia",
      "resolveRecordMedia",
      "loadSessionMessages",
    ]),
  );

  const pendingMedia = [];
  const messagesBySession = {};
  const loadedSessions = {};
  const sessionDetails = {};
  const paginationBySession = {};
  const sessionLoadEpochs = {};
  const sessionProjects = {};
  const loadingMessagesState = { value: false };
  const loadingSessionId = { value: null };
  let blobSeq = 0;

  const context = vm.createContext({
    MAX_ATTACHMENT_BLOB_CACHE: 120,
    attachmentBlobCache: new Map(),
    attachmentBlobUrls: new Map(),
    messagesBySession,
    loadedSessions,
    sessionDetails,
    paginationBySession,
    sessionLoadEpochs,
    sessionProjects,
    loadingMessagesState,
    loadingSessionId,
    normalizeHistoryRecord: (r) => r,
    normalizeSessionProject: (p) => p || null,
    attachThreads: () => {},
    restoreNextActiveRun: async () => {},
    fileApi: {
      contentUrl: (id) => `/api/v1/files/${id}`,
      getByName: () => Promise.reject(new Error("unused")),
    },
    fetchWithAuth: (url) =>
      new Promise((resolve, reject) => {
        pendingMedia.push({ url, resolve, reject });
      }),
    URL: {
      createObjectURL: () => `blob:mock-${++blobSeq}`,
      revokeObjectURL: () => {},
    },
    chatApi: {
      getSession: async () => ({
        data: {
          status: "ok",
          data: {
            page: 1,
            page_size: 50,
            total: 1,
            has_more: false,
            history: [
              {
                id: "m1",
                content: {
                  type: "bot",
                  message: [
                    { type: "plain", text: "Hello text first!" },
                    { type: "image", attachment_id: "slow-img-1" },
                  ],
                },
              },
            ],
          },
        },
      }),
    },
    console: { error: () => {} },
  });
  vm.runInContext(ts.transpile(code), context);

  // loadSessionMessages MUST resolve while media fetch is still pending.
  await context.loadSessionMessages("s1", false, true, false);
  assert.equal(loadingMessagesState.value, false);
  assert.equal(messagesBySession.s1.length, 1);
  assert.equal(
    messagesBySession.s1[0].content.message[0].text,
    "Hello text first!",
  );
  assert.equal(
    messagesBySession.s1[0].content.message[1].embedded_url,
    undefined,
  );
  assert.equal(pendingMedia.length, 1);

  // Simulate switching/reloading session (epoch changes) before slow media resolves.
  const staleRecord = messagesBySession.s1[0];
  sessionLoadEpochs.s1 += 1;
  pendingMedia[0].resolve({
    ok: true,
    blob: async () => new Blob(["img"]),
  });
  await new Promise((r) => setTimeout(r, 10));

  // Late response MUST NOT backfill stale record.
  assert.equal(staleRecord.content.message[1].embedded_url, undefined);

  // Now test fresh load where media resolves in-epoch and fills embedded_url.
  await context.loadSessionMessages("s1", false, true, false);
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(
    messagesBySession.s1[0].content.message[1].embedded_url,
    "blob:mock-1",
  );
  assert.equal(messagesBySession.s1[0].content.message[1].media_failed, false);
});

test("resolvePartMedia enforces true LRU eviction without revoking active blobs and sets media_failed on error", async () => {
  const code = extractFunctions(
    useMessagesSource,
    new Set(["evictUnusedBlobCacheEntries", "resolvePartMedia"]),
  );

  const revoked = [];
  let blobSeq = 0;
  const messagesBySession = {
    s1: [{ id: "m-active", content: { type: "bot", message: [] } }],
  };

  const context = vm.createContext({
    MAX_ATTACHMENT_BLOB_CACHE: 2,
    attachmentBlobCache: new Map(),
    attachmentBlobUrls: new Map(),
    messagesBySession,
    fileApi: {
      contentUrl: (id) => `/api/v1/files/${id}`,
      getByName: () => Promise.reject(new Error("unused")),
    },
    fetchWithAuth: async (url) => {
      if (url.endsWith("fail-img")) {
        return { ok: false, status: 404, blob: async () => new Blob([]) };
      }
      return { ok: true, blob: async () => new Blob([url]) };
    },
    URL: {
      createObjectURL: () => `blob:lru-${++blobSeq}`,
      revokeObjectURL: (u) => revoked.push(u),
    },
    console: { error: () => {} },
  });
  vm.runInContext(ts.transpile(code), context);

  // Fill 2 entries: a1 (blob:lru-1) and a2 (blob:lru-2)
  const p1 = { type: "image", attachment_id: "a1" };
  const p2 = { type: "image", attachment_id: "a2" };
  await context.resolvePartMedia(p1);
  await context.resolvePartMedia(p2);
  assert.equal(p1.embedded_url, "blob:lru-1");
  assert.equal(p2.embedded_url, "blob:lru-2");

  // Access a1 again (cache hit -> refreshes LRU so a2 is now oldest!)
  const p1Hit = { type: "image", attachment_id: "a1" };
  await context.resolvePartMedia(p1Hit);
  assert.equal(p1Hit.embedded_url, "blob:lru-1");

  // Keep a2 NOT in active messages; resolve a3 -> a2 (LRU) must be evicted, NOT a1!
  const p3 = { type: "image", attachment_id: "a3" };
  messagesBySession.s1[0].content.message.push(p3);
  await context.resolvePartMedia(p3);
  assert.deepEqual(revoked, ["blob:lru-2"]);
  assert.equal(context.attachmentBlobCache.has("att:a1"), true);
  assert.equal(context.attachmentBlobCache.has("att:a2"), false);
  assert.equal(context.attachmentBlobCache.has("att:a3"), true);

  // Active message blob (p3 -> blob:lru-3) must never be revoked when a4 arrives.
  const p4 = { type: "image", attachment_id: "a4" };
  await context.resolvePartMedia(p4);
  assert.equal(revoked.includes("blob:lru-3"), false);
  assert.equal(revoked.includes("blob:lru-1"), true);

  // Failed media sets media_failed = true and does not cache the failure.
  const pFail = { type: "image", attachment_id: "fail-img" };
  await context.resolvePartMedia(pFail);
  assert.equal(pFail.embedded_url, undefined);
  assert.equal(pFail.media_failed, true);
  assert.equal(context.attachmentBlobCache.has("att:fail-img"), false);
});
