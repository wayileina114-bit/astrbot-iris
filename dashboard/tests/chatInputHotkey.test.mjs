import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";

const chatInputSource = readFileSync(
  new URL("../src/components/chat/ChatInput.vue", import.meta.url),
  "utf8",
)
  .split('<script setup lang="ts">')[1]
  .split("</script>")[0];

function extractFunctions(source, names) {
  const ast = ts.createSourceFile(
    "ChatInput.ts",
    source,
    ts.ScriptTarget.Latest,
    true,
  );
  const found = [];
  const visit = (node) => {
    if (ts.isFunctionDeclaration(node) && names.has(node.name?.text)) {
      found.push(node.getText(ast));
    }
    ts.forEachChild(node, visit);
  };
  visit(ast);
  assert.equal(found.length, names.size);
  return found.join("\n");
}

function createHarness() {
  const events = [];
  const props = { isRecording: false, sendShortcut: "enter" };
  let nextTimerId = 1;
  const timers = new Map();

  const context = vm.createContext({
    props,
    emit: (name) => {
      events.push(name);
      if (name === "startRecording") props.isRecording = true;
      if (name === "stopRecording") props.isRecording = false;
    },
    ctrlKeyDown: { value: false },
    hotkeyRecordingActive: { value: false },
    ctrlKeyTimer: { value: null },
    ctrlKeyLongPressThreshold: 300,
    showCommandSuggestion: { value: false },
    filteredCommands: { value: [] },
    selectedCommandIndex: { value: 0 },
    isComposing: { value: false },
    lastCompositionEndAt: { value: null },
    localPrompt: { value: "" },
    canSend: { value: true },
    isComposingEnter: () => false,
    clearCompositionState: () => {},
    handleCommandSelect: () => {},
    window: {
      setTimeout: (fn) => {
        const id = nextTimerId++;
        timers.set(id, fn);
        return id;
      },
    },
    setTimeout: (fn) => {
      const id = nextTimerId++;
      timers.set(id, fn);
      return id;
    },
    clearTimeout: (id) => {
      timers.delete(id);
    },
  });

  const code = extractFunctions(
    chatInputSource,
    new Set([
      "isRecordHotkeyB",
      "releaseHotkeyRecording",
      "handleKeyDown",
      "handleKeyUp",
      "handleRecordClick",
      "handleBlur",
    ]),
  );
  vm.runInContext(ts.transpile(code), context);

  return {
    context,
    props,
    events,
    flushTimers: () => {
      for (const [id, fn] of [...timers.entries()]) {
        timers.delete(id);
        fn();
      }
    },
    pendingTimerCount: () => timers.size,
  };
}

test("plain B keyup never stops mouse-initiated recording", () => {
  const h = createHarness();
  h.context.handleRecordClick();
  assert.deepEqual(h.events, ["startRecording"]);
  assert.equal(h.props.isRecording, true);

  // Typing/releasing plain 'b' must NOT stop mouse recording.
  h.context.handleKeyUp({ key: "b", code: "KeyB", keyCode: 66 });
  h.context.handleKeyUp({ key: "Control", code: "ControlLeft", keyCode: 17 });
  assert.deepEqual(h.events, ["startRecording"]);
  assert.equal(h.props.isRecording, true);

  // Blur also must NOT stop mouse recording.
  h.context.handleBlur();
  assert.deepEqual(h.events, ["startRecording"]);
  assert.equal(h.props.isRecording, true);

  // Clicking record button stops it cleanly.
  h.context.handleRecordClick();
  assert.deepEqual(h.events, ["startRecording", "stopRecording"]);
});

test("Ctrl+B long press starts recording and releasing B or Control stops it cleanly", () => {
  const h = createHarness();
  let prevented = false;
  h.context.handleKeyDown({
    key: "b",
    code: "KeyB",
    keyCode: 66,
    ctrlKey: true,
    altKey: false,
    metaKey: false,
    repeat: false,
    preventDefault: () => {
      prevented = true;
    },
  });
  assert.equal(prevented, true);
  assert.equal(h.pendingTimerCount(), 1);

  // Key repeat must not schedule duplicate timers.
  h.context.handleKeyDown({
    key: "b",
    code: "KeyB",
    keyCode: 66,
    ctrlKey: true,
    altKey: false,
    metaKey: false,
    repeat: true,
    preventDefault: () => {},
  });
  assert.equal(h.pendingTimerCount(), 1);

  // Long press fires -> recording starts.
  h.flushTimers();
  assert.deepEqual(h.events, ["startRecording"]);

  // Releasing B stops hotkey-initiated recording.
  h.context.handleKeyUp({ key: "b", code: "KeyB", keyCode: 66 });
  assert.deepEqual(h.events, ["startRecording", "stopRecording"]);

  // Releasing Control afterward does not emit duplicate stop.
  h.context.handleKeyUp({ key: "Control", code: "ControlLeft", keyCode: 17 });
  assert.deepEqual(h.events, ["startRecording", "stopRecording"]);
});

test("short Ctrl+B tap, IME composition, and blur while holding Ctrl+B behave safely", () => {
  const h = createHarness();

  // Short tap released before 300ms emits nothing.
  h.context.handleKeyDown({
    key: "b",
    code: "KeyB",
    keyCode: 66,
    ctrlKey: true,
    altKey: false,
    metaKey: false,
    repeat: false,
    preventDefault: () => {},
  });
  h.context.handleKeyUp({ key: "b", code: "KeyB", keyCode: 66 });
  h.flushTimers();
  assert.deepEqual(h.events, []);

  // IME composing suppresses Ctrl+B hotkey.
  h.context.isComposing.value = true;
  h.context.handleKeyDown({
    key: "b",
    code: "KeyB",
    keyCode: 66,
    ctrlKey: true,
    altKey: false,
    metaKey: false,
    repeat: false,
    preventDefault: () => {},
  });
  assert.equal(h.pendingTimerCount(), 0);
  h.context.isComposing.value = false;

  // Blur while holding Ctrl+B stops hotkey recording cleanly.
  h.context.handleKeyDown({
    key: "b",
    code: "KeyB",
    keyCode: 66,
    ctrlKey: true,
    altKey: false,
    metaKey: false,
    repeat: false,
    preventDefault: () => {},
  });
  h.flushTimers();
  assert.deepEqual(h.events, ["startRecording"]);
  h.context.releaseHotkeyRecording();
  assert.deepEqual(h.events, ["startRecording", "stopRecording"]);
});

// ---------------------------------------------------------------------------
// F01: Async microphone permission cancellation & track release tests
// ---------------------------------------------------------------------------

const useRecordingSource = readFileSync(
  new URL("../src/composables/useRecording.ts", import.meta.url),
  "utf8",
);

function loadUseRecording(envOverrides = {}) {
  const unmountCallbacks = [];
  const transpiled = ts.transpileModule(useRecordingSource, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
    },
  }).outputText;

  const mod = { exports: {} };
  const refImpl = (initial) => ({ value: initial });
  const computedImpl = (getter) => ({
    get value() {
      return getter();
    },
  });

  const requireShim = (specifier) => {
    if (specifier === "vue") {
      return {
        ref: refImpl,
        computed: computedImpl,
        getCurrentInstance: () => ({ uid: 1 }),
        onBeforeUnmount: (cb) => unmountCallbacks.push(cb),
      };
    }
    throw new Error(`Unexpected import: ${specifier}`);
  };

  const sandbox = vm.createContext({
    module: mod,
    exports: mod.exports,
    require: requireShim,
    console: { ...console, error: () => {} },
    crypto: globalThis.crypto,
    Blob: globalThis.Blob,
    File: globalThis.File,
    Date,
    Math,
    ...envOverrides,
  });

  vm.runInContext(transpiled, sandbox);
  return {
    useRecording: mod.exports.useRecording,
    triggerUnmount: () => {
      for (const cb of unmountCallbacks.splice(0)) cb();
    },
  };
}

function createFakeStream(id) {
  const tracks = [
    {
      id: `${id}-audio-0`,
      stopped: false,
      stop() {
        this.stopped = true;
      },
    },
  ];
  return {
    id,
    tracks,
    getTracks: () => tracks,
    activeCount: () => tracks.filter((t) => !t.stopped).length,
  };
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

function createAsyncIntegratedHarness({
  getUserMediaImpl,
  throwOnConstruct = false,
  throwOnStart = false,
} = {}) {
  const uploads = [];
  const createdRecorders = [];
  const startedRecorders = [];
  const errors = [];

  class FakeMediaRecorder {
    static isTypeSupported(t) {
      return t === "audio/webm";
    }
    constructor(stream, opts) {
      if (throwOnConstruct) {
        throw new Error("MediaRecorder construct failed");
      }
      this.stream = stream;
      this.mimeType = opts?.mimeType || "audio/webm";
      this.state = "inactive";
      this.ondataavailable = null;
      this.onstop = null;
      this.onerror = null;
      createdRecorders.push(this);
    }
    start() {
      if (throwOnStart) {
        throw new Error("MediaRecorder start failed");
      }
      this.state = "recording";
      startedRecorders.push(this);
    }
    stop() {
      this.state = "inactive";
      if (typeof this.ondataavailable === "function") {
        this.ondataavailable({
          data: new Blob(["voice-bytes"], { type: this.mimeType }),
        });
      }
      if (typeof this.onstop === "function") {
        this.onstop();
      }
    }
  }

  const loaded = loadUseRecording({
    navigator: {
      mediaDevices: {
        getUserMedia: getUserMediaImpl,
      },
    },
    MediaRecorder: FakeMediaRecorder,
  });

  const rec = loaded.useRecording();
  const events = [];
  let nextTimerId = 1;
  const timers = new Map();

  const props = {
    get isRecording() {
      return rec.isRecording.value;
    },
    get isRecordingRequesting() {
      return rec.isRequesting.value;
    },
    sendShortcut: "enter",
  };

  const pendingOps = [];

  const context = vm.createContext({
    props,
    emit: (name) => {
      events.push(name);
      if (name === "startRecording") {
        pendingOps.push(
          rec.startRecording().catch((err) => {
            errors.push(err);
          }),
        );
      } else if (name === "cancelRecording") {
        rec.cancelRecording();
      } else if (name === "stopRecording") {
        pendingOps.push(
          rec
            .stopRecording()
            .then((file) => {
              if (file) uploads.push(file);
            })
            .catch((err) => {
              errors.push(err);
            }),
        );
      }
    },
    ctrlKeyDown: { value: false },
    hotkeyRecordingActive: { value: false },
    ctrlKeyTimer: { value: null },
    ctrlKeyLongPressThreshold: 300,
    showCommandSuggestion: { value: false },
    filteredCommands: { value: [] },
    selectedCommandIndex: { value: 0 },
    isComposing: { value: false },
    lastCompositionEndAt: { value: null },
    localPrompt: { value: "" },
    canSend: { value: true },
    isComposingEnter: () => false,
    clearCompositionState: () => {},
    handleCommandSelect: () => {},
    window: {
      setTimeout: (fn) => {
        const id = nextTimerId++;
        timers.set(id, fn);
        return id;
      },
    },
    setTimeout: (fn) => {
      const id = nextTimerId++;
      timers.set(id, fn);
      return id;
    },
    clearTimeout: (id) => {
      timers.delete(id);
    },
  });

  const code = extractFunctions(
    chatInputSource,
    new Set([
      "isRecordHotkeyB",
      "releaseHotkeyRecording",
      "handleKeyDown",
      "handleKeyUp",
      "handleRecordClick",
      "handleBlur",
    ]),
  );
  vm.runInContext(ts.transpile(code), context);

  return {
    context,
    rec,
    events,
    uploads,
    errors,
    createdRecorders,
    startedRecorders,
    triggerUnmount: loaded.triggerUnmount,
    flushTimers: () => {
      for (const [id, fn] of [...timers.entries()]) {
        timers.delete(id);
        fn();
      }
    },
    settle: async () => {
      await Promise.allSettled(pendingOps.splice(0));
      await Promise.resolve();
    },
  };
}

test("F01: releasing Ctrl+B while getUserMedia is pending cancels cleanly with 0 tracks, 0 starts, 0 uploads", async () => {
  const perm = createDeferred();
  const stream = createFakeStream("s1");
  const h = createAsyncIntegratedHarness({
    getUserMediaImpl: () => perm.promise,
  });

  h.context.handleKeyDown({
    key: "b",
    code: "KeyB",
    keyCode: 66,
    ctrlKey: true,
    altKey: false,
    metaKey: false,
    repeat: false,
    preventDefault: () => {},
  });
  h.flushTimers();
  assert.equal(h.rec.recordingState.value, "requesting");
  assert.equal(h.rec.isRecording.value, false);

  // User releases hotkey BEFORE permission prompt resolves.
  h.context.handleKeyUp({ key: "b", code: "KeyB", keyCode: 66 });
  assert.deepEqual(h.events, ["startRecording", "cancelRecording"]);
  assert.equal(h.rec.recordingState.value, "idle");

  // Delayed getUserMedia resolves after release -> tracks must stop immediately!
  perm.resolve(stream);
  await h.settle();

  assert.equal(stream.activeCount(), 0);
  assert.equal(h.startedRecorders.length, 0);
  assert.equal(h.uploads.length, 0);
  assert.equal(h.rec.recordingState.value, "idle");
});

test("F01: blur and unmount while getUserMedia is pending stop stale tracks and never upload", async () => {
  // Case A: blur during pending permission
  const permBlur = createDeferred();
  const streamBlur = createFakeStream("blur-s");
  const hBlur = createAsyncIntegratedHarness({
    getUserMediaImpl: () => permBlur.promise,
  });
  hBlur.context.handleKeyDown({
    key: "b",
    code: "KeyB",
    keyCode: 66,
    ctrlKey: true,
    altKey: false,
    metaKey: false,
    repeat: false,
    preventDefault: () => {},
  });
  hBlur.flushTimers();
  hBlur.context.handleBlur();
  permBlur.resolve(streamBlur);
  await hBlur.settle();
  assert.equal(streamBlur.activeCount(), 0);
  assert.equal(hBlur.startedRecorders.length, 0);
  assert.equal(hBlur.uploads.length, 0);

  // Case B: unmount during pending mouse-initiated permission
  const permUnmount = createDeferred();
  const streamUnmount = createFakeStream("unmount-s");
  const hUnmount = createAsyncIntegratedHarness({
    getUserMediaImpl: () => permUnmount.promise,
  });
  hUnmount.context.handleRecordClick();
  assert.equal(hUnmount.rec.recordingState.value, "requesting");
  hUnmount.triggerUnmount();
  permUnmount.resolve(streamUnmount);
  await hUnmount.settle();
  assert.equal(streamUnmount.activeCount(), 0);
  assert.equal(hUnmount.startedRecorders.length, 0);
  assert.equal(hUnmount.uploads.length, 0);
  assert.equal(hUnmount.rec.recordingState.value, "idle");
});

test("F01: rejected permission and MediaRecorder throw leave 0 active tracks and idle state", async () => {
  const permReject = createDeferred();
  const hRej = createAsyncIntegratedHarness({
    getUserMediaImpl: () => permReject.promise,
  });
  hRej.context.handleRecordClick();
  assert.equal(hRej.rec.recordingState.value, "requesting");
  permReject.reject(new Error("NotAllowedError"));
  await hRej.settle();
  assert.equal(hRej.rec.recordingState.value, "idle");
  assert.equal(hRej.uploads.length, 0);
  assert.equal(hRej.errors.length, 1);

  const streamThrow = createFakeStream("throw-s");
  const hThrow = createAsyncIntegratedHarness({
    getUserMediaImpl: async () => streamThrow,
    throwOnStart: true,
  });
  hThrow.context.handleRecordClick();
  await hThrow.settle();
  assert.equal(streamThrow.activeCount(), 0);
  assert.equal(hThrow.rec.recordingState.value, "idle");
  assert.equal(hThrow.uploads.length, 0);
});

test("F01: out-of-order double requests stop stale stream immediately and valid long press uploads once", async () => {
  const req1 = createDeferred();
  const req2 = createDeferred();
  const s1 = createFakeStream("older-slow");
  const s2 = createFakeStream("newer-fast");
  let callIdx = 0;
  const h = createAsyncIntegratedHarness({
    getUserMediaImpl: () => (callIdx++ === 0 ? req1.promise : req2.promise),
  });

  // Start request 1 (slow), cancel, then start request 2 via Ctrl+B long press.
  const p1 = h.rec.startRecording();
  assert.equal(h.rec.recordingState.value, "requesting");
  h.rec.cancelRecording();

  h.context.handleKeyDown({
    key: "b",
    code: "KeyB",
    keyCode: 66,
    ctrlKey: true,
    altKey: false,
    metaKey: false,
    repeat: false,
    preventDefault: () => {},
  });
  h.flushTimers();
  assert.equal(h.rec.recordingState.value, "requesting");

  // Newer req2 resolves first -> starts recording.
  req2.resolve(s2);
  await h.settle();
  assert.equal(h.rec.recordingState.value, "recording");
  assert.equal(s2.activeCount(), 1);

  // Older req1 resolves out-of-order -> must immediately stop its tracks and not disrupt req2!
  req1.resolve(s1);
  await p1;
  assert.equal(s1.activeCount(), 0);
  assert.equal(s2.activeCount(), 1);
  assert.equal(h.startedRecorders.length, 1);

  // Valid release of Ctrl+B finishes recording and uploads exactly once.
  h.context.handleKeyUp({ key: "b", code: "KeyB", keyCode: 66 });
  await h.settle();
  assert.equal(h.uploads.length, 1);
  assert.equal(s2.activeCount(), 0);
  assert.equal(h.rec.recordingState.value, "idle");
});
