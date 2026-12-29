import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";
import { parse } from "vue/compiler-sfc";

function setup(document = {}, globals = {}) {
  const source = readFileSync(new URL("../src/components/shared/ConsoleDisplayer.vue", import.meta.url), "utf8");
  const { descriptor } = parse(source);
  const ast = ts.createSourceFile("console.js", descriptor.script.content, ts.ScriptTarget.Latest, true);
  const definition = ast.statements.find(ts.isExportAssignment);
  const context = vm.createContext({
    document, translateConsole: (key) => key, markRaw: value => value,
    observeSession: () => ({ check: () => true, dispose() {} }),
    window: { addEventListener() {}, removeEventListener() {} },
    clearTimeout, cancelAnimationFrame() {}, ...globals,
  });
  const component = vm.runInContext(`(${definition.expression.getText(ast)})`, context);
  const state = Object.assign(component.data(), component.methods, {
    active: true, hideUserChat: false, $refs: {}, $emit() {},
  });
  return { component, state };
}

test("log filters intersect level, source, plugin, platform, category, and keyword", () => {
  const { state } = setup();
  const log = { level: "INFO", data: "\u001b[1;36mWeather updated\u001b[0m", source: "plugin", plugin_name: "weather", platform_id: "qq", category: "system" };
  state.selectedSource = "plugin";
  state.selectedPlugin = "weather";
  state.selectedPlatform = "qq";
  state.searchKeyword = "WEATHER";
  state.hideUserChat = true;
  assert.equal(state.isLogVisible(log), true);
  for (const changed of [
    { source: "core" }, { plugin_name: "other" }, { platform_id: "telegram" },
    { category: "user_chat" }, { data: "Unrelated message" }, { level: "TRACE" },
  ]) assert.equal(state.isLogVisible({ ...log, ...changed }), false);
  state.resetFilters();
  state.searchKeyword = "";
  state.hideUserChat = false;
  state.selectedPlatform = "__unscoped__";
  assert.equal(state.isLogVisible({ level: "INFO", data: "Legacy log" }), true);
  assert.equal(state.isLogVisible(log), false);
});

test("plugin options prefer display names and keep stable IDs as values and subtitles", () => {
  const { component, state } = setup();
  state.localLogCache = [
    { plugin_name: "weather" }, { plugin_name: "weather" }, { plugin_name: "unknown" },
  ];
  state.pluginDisplayNames = { weather: "Weather Forecast" };
  const options = component.computed.pluginOptions.call(state);
  assert.equal(options.length, 2);
  const weather = options.find((item) => item.value === "weather");
  assert.equal(weather.title, "Weather Forecast");
  assert.equal(weather.subtitle, "weather");
  assert.equal(options.find((item) => item.value === "unknown").title, "unknown");
});

test("plugin options come from the retained log cache, not the installed plugin list", () => {
  const { component, state } = setup();
  // Installed plugins known only by display name must not create options.
  state.pluginDisplayNames = { weather: "Weather Forecast" };
  assert.equal(component.computed.pluginOptions.call(state).length, 0);
  // A plugin that is no longer installed but still has cached logs remains selectable.
  state.localLogCache = [{ plugin_name: "uninstalled" }];
  const options = component.computed.pluginOptions.call(state);
  assert.equal(options.length, 1);
  assert.equal(options[0].value, "uninstalled");
  assert.equal(options[0].title, "uninstalled");
});

function createDocumentFragment() {
  return {
    childNodes: [],
    get childElementCount() { return this.childNodes.length; },
    get firstElementChild() { return this.childNodes[0]; },
    appendChild(node) { this.childNodes.push({ ...node, classList: { add() {} } }); },
  };
}

test("new logs follow the bottom without interrupting reading older entries", () => {
  const term = {
    scrollHeight: 1000, scrollTop: 900, clientHeight: 100, entries: [],
    appendChild(fragment) {
      this.entries.push(...fragment.childNodes);
      this.scrollHeight += fragment.childNodes.length * 100;
    },
  };
  const { state } = setup({
    getElementById: () => term,
    createDocumentFragment,
  });
  state.$refs.term = term;
  state.buildLogElement = (log) => log;
  state.processNewLogs([{ time: 1, level: "INFO", data: "First log" }]);
  assert.equal(term.scrollTop, term.scrollHeight);
  term.scrollTop = 200;
  state.processNewLogs([{ time: 2, level: "INFO", data: "Second log" }]);
  assert.equal(term.scrollTop, 200);
  state.processNewLogs([{ time: 2, level: "INFO", data: "Second log" }]);
  assert.equal(state.localLogCache.length, 2);
  assert.equal(term.entries.length, 2);
});

test("console instances render only into their own log containers", () => {
  const sharedTerm = { entries: [], appendChild(fragment) { this.entries.push(...fragment.childNodes); } };
  const document = {
    getElementById: () => sharedTerm,
    createDocumentFragment,
  };
  const first = setup(document).state;
  const second = setup(document).state;
  first.$refs.term = sharedTerm;
  second.$refs.term = { ...sharedTerm, entries: [] };
  const log = { time: 1, level: "INFO", data: "Message received" };
  for (const state of [first, second]) {
    state.buildLogElement = (item) => item;
    state.processNewLogs([{ ...log }]);
  }
  assert.equal(first.$refs.term.entries.length, 1);
  assert.equal(second.$refs.term.entries.length, 1);
});

for (const pendingMethod of ["fetchLogHistory", "fetchPluginDisplayNames"]) {
  test(`unmounting during ${pendingMethod} closes the log stream and does not leak connections`, async () => {
    let finishRequest;
    let requestStarted;
    const pendingRequest = new Promise((resolve) => { requestStarted = resolve; });
    let connections = 0;
    let closedConnections = 0;
    let listeners = 0;
    const { component, state } = setup({
      addEventListener() { listeners++; },
      removeEventListener() { listeners--; },
    });
    state.workspaceMode = true;
    state.fetchLogHistory = async () => {};
    state.fetchPluginDisplayNames = async () => {};
    state[pendingMethod] = () => new Promise((resolve) => {
      finishRequest = resolve;
      requestStarted();
    });
    state.connectSSE = () => {
      connections++;
      state.eventSource = { close() { closedConnections++; } };
    };
    const mounting = component.mounted.call(state);
    await pendingRequest;
    component.beforeUnmount.call(state);
    finishRequest();
    await mounting;
    assert.equal(connections, 1);
    assert.equal(closedConnections, 1);
    assert.equal(state.eventSource, null);
    assert.equal(listeners, 0);
  });
}

test("a pending reconnect cannot open a stream after unmount", async () => {
  let connections = 0;
  let retry;
  let finishRequest;
  const { component, state } = setup({ removeEventListener() {} }, {
    console: { log() {}, warn() {} },
    localStorage: { getItem: () => null },
    logApi: { liveUrl: () => "/logs" },
    setTimeout(callback) { retry = callback; return 1; },
    clearTimeout() {},
    EventSourcePolyfill: function () { connections++; this.close = () => {}; },
  });
  state.connectSSE();
  state.eventSource.onerror({});
  state.fetchLogHistory = () => new Promise((resolve) => { finishRequest = resolve; });
  const reconnecting = retry();
  component.beforeUnmount.call(state);
  finishRequest();
  await reconnecting;
  assert.equal(connections, 1);
  assert.equal(state.eventSource, null);
});

test("closing the drawer cancels stale history, events and retries but retains filters", async () => {
  const sources = [];
  const timers = [];
  const pending = [];
  const document = { hidden: false };
  const { state } = setup(document, {
    console: { log() {}, warn() {} },
    localStorage: { getItem: () => null },
    logApi: { liveUrl: () => "/logs", history: () => new Promise(resolve => pending.push(resolve)) },
    setTimeout(callback) { timers.push(callback); return timers.length; },
    EventSourcePolyfill: function () {
      sources.push(this);
      this.close = () => { this.closed = true; };
    },
  });
  const rendered = [];
  state.processNewLogs = logs => rendered.push(...logs);
  state.searchInput = "filter";
  const pendingOpen = state.syncStream();
  state.active = false;
  await state.syncStream();
  pending.shift()({ data: { data: { logs: ["old"] } } });
  await pendingOpen;
  assert.equal(sources.length, 1);
  assert.equal(sources[0].closed, true);
  assert.equal(state.eventSource, null);
  state.active = true;
  const reopen = state.syncStream();
  pending.shift()({ data: { data: { logs: ["fresh"] } } });
  await reopen;
  sources[1].onerror({});
  state.active = false;
  await state.syncStream();
  await timers.pop()();
  sources[1].onmessage({data: "{}", lastEventId: "obsolete"});
  assert.deepEqual(rendered, ["fresh"]);
  assert.equal(sources[1].closed, true);
  assert.equal(state.lastEventId, null);
  assert.equal(state.searchInput, "filter");
  assert.equal(sources.length, 2);
  document.hidden = true;
  state.active = true;
  await state.syncStream();
  assert.equal(pending.length, 0);
});
