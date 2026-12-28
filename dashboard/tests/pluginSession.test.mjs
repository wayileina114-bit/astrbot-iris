import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import { parse } from "vue/compiler-sfc";

test("plugin session rotation revokes old streams and responses without sharing identity", async () => {
  const window = Object.assign(new EventTarget(), { location: { origin: "https://host.test" } });
  const document = new EventTarget();
  const store = new Map([["user", "private-name"], ["token", "private-first"]]);
  const messages = [];
  let closed = 0, cleared = 0, unmount, resolveGet;
  const context = vm.createContext({
    localStorage: { getItem: key => store.get(key) ?? null },
    window, document, Event, URL,
    ref: value => ({ value }), computed: fn => ({ get value() { return fn(); } }),
    watch() {}, onMounted() {}, onBeforeUnmount(fn) { unmount = fn; },
    useRoute: () => ({ params: { pluginName: "p", pageName: "desk" }, query: {} }),
    useRouter() {}, useModuleI18n: () => ({tm: k => k}),
    usePluginI18n: () => ({locale: {value:"zh"}, pluginName: () => "p", pluginViewTitle: () => "desk"}),
    useCustomizerStore: () => ({}), useDelayedLoading() {}, toRaw: x => x,
    useShellBusStore: () => ({clearPluginHeader() {}, clearPresence() { cleared++; }}),
    pluginApi: {
      get: async () => ({ data: { data: { name: "p", activated: true } } }),
      page: async () => ({ data: { data: { name: "desk", content_path: "/desk" } } }),
    },
    axios: { get: () => new Promise(r => { resolveGet = r; }) },
    frame: { contentWindow: { postMessage: payload => messages.push(payload) } },
  });
  const boundary = readFileSync(new URL("../src/utils/sessionBoundary.js", import.meta.url), "utf8");
  vm.runInContext(boundary.replaceAll("export ", ""), context);
  const view = parse(readFileSync(new URL("../src/views/PluginViewPage.vue", import.meta.url),"utf8")).descriptor;
  assert.match(view.template.content, /:key="authGeneration"/);
  const run = code => vm.runInContext(code, context);
  run(view.scriptSetup.content.replace(/^import .*$/gm, ""));
  await run("loadPluginView()");
  run("iframeRef.value=frame;sendIframeContext()");
  assert.equal(messages[0].context.authGeneration, 0);
  context.close = () => {closed++;};
  run("sseConnections.set('s',{close})");
  const pending = run("handleBridgeRequest({requestId:'old',action:'api:get',endpoint:'page/status'})");
  store.set("token", "private-next");
  run("notifySessionChanged()");
  assert.equal(closed, 1);
  assert.equal(cleared, 1);
  assert.equal(run("iframeSrc.value"), "");
  resolveGet({ data: { data: "obsolete-content" } });
  await pending;
  await new Promise(resolve => setImmediate(resolve));
  run("sendIframeContext()");
  assert.equal(messages.filter(x => x.context).at(-1).context.authGeneration, 1);
  assert.doesNotMatch(JSON.stringify(messages), /private-|obsolete-content/);
  store.clear();
  window.dispatchEvent(Object.assign(new Event("storage"), {key:null}));
  assert.equal(run("iframeSrc.value"), "");
  assert.equal(run("authGeneration.value"), 2);
  unmount();
  store.set("token", "private-last");
  run("notifySessionChanged()");
  assert.equal(cleared, 2);
});
