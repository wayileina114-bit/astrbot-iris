import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const readSrc = (rel) =>
  readFileSync(new URL(`../src/${rel}`, import.meta.url), "utf8");

test("A1: FullLayout lazy-loads ReadmeDialog, gates mount, and passes initial first-notice content", () => {
  const layout = readSrc("layouts/full/FullLayout.vue");
  assert.doesNotMatch(
    layout,
    /import\s+ReadmeDialog\s+from\s+["']@\/components\/shared\/ReadmeDialog\.vue["']/,
    "FullLayout must not statically import ReadmeDialog",
  );
  assert.match(
    layout,
    /defineAsyncComponent\([\s\S]*import\(["']@\/components\/shared\/ReadmeDialog\.vue["']\)/,
  );
  assert.match(layout, /<ReadmeDialog[\s\S]*v-if="hasOpenedFirstNotice"/);
  assert.match(layout, /:initial-content="firstNoticeContent"/);
  assert.match(layout, /:initial-locale="firstNoticeLocale"/);
});

test("A1: ReadmeDialog has no static Shiki import, lazy-loads Shiki only for fences, and reuses initial first-notice content", () => {
  const dialog = readSrc("components/shared/ReadmeDialog.vue");
  assert.doesNotMatch(
    dialog,
    /import\s+[\s\S]*from\s+["']@\/utils\/shiki(?:LimitedBundle)?["']/,
    "ReadmeDialog must not statically import shiki",
  );
  assert.match(dialog, /if\s*\(fenceTokens\.length\s*>\s*0\)\s*\{[\s\S]*await\s+import\(["']@\/utils\/shiki["']\)/);
  assert.match(dialog, /function\s+canReuseInitialFirstNotice\(\)/);
  assert.match(dialog, /initialContent:\s*\{\s*type:\s*String/);
  assert.match(dialog, /initialLocale:\s*\{\s*type:\s*String/);
});

test("A2: WelcomePage -> AddNewPlatform -> ConfigProfileDrawer -> ConfigPage -> StandaloneChat chain is lazy-loaded", () => {
  const welcome = readSrc("views/WelcomePage.vue");
  assert.doesNotMatch(
    welcome,
    /import\s+AddNewPlatform\s+from\s+["']@\/components\/platform\/AddNewPlatform\.vue["']/,
  );
  assert.doesNotMatch(
    welcome,
    /import\s+ProviderConfigDialog\s+from\s+["']@\/components\/chat\/ProviderConfigDialog\.vue["']/,
  );
  assert.match(welcome, /<AddNewPlatform[\s\S]*v-if="hasOpenedPlatformDialog"/);
  assert.match(welcome, /<ProviderConfigDialog[\s\S]*v-if="hasOpenedProviderDialog"/);

  const addPlatform = readSrc("components/platform/AddNewPlatform.vue");
  assert.doesNotMatch(
    addPlatform,
    /import\s+ConfigProfileDrawer\s+from\s+["']@\/components\/config\/ConfigProfileDrawer\.vue["']/,
  );
  assert.match(addPlatform, /<ConfigProfileDrawer[\s\S]*v-if="hasOpenedConfigDrawer"/);

  const drawer = readSrc("components/config/ConfigProfileDrawer.vue");
  assert.doesNotMatch(
    drawer,
    /import\s+ConfigPage\s+from\s+["']@\/views\/ConfigPage\.vue["']/,
  );

  const configPage = readSrc("views/ConfigPage.vue");
  assert.doesNotMatch(
    configPage,
    /import\s+StandaloneChat\s+from\s+["']@\/components\/chat\/StandaloneChat\.vue["']/,
  );
});

test("B2: Chat and ChatMessageList locate rows by stable data-message-id before array index", () => {
  const chat = readSrc("components/chat/Chat.vue");
  const list = readSrc("components/chat/ChatMessageList.vue");
  const standalone = readSrc("components/chat/StandaloneChat.vue");
  const thread = readSrc("components/chat/ThreadPanel.vue");
  assert.match(chat, /\[data-message-id="\$\{escapedId\}"\]/);
  assert.match(chat, /@scroll-to-message="scrollToMessage"/);
  assert.match(list, /\[data-message-id="\$\{escapedId\}"\]/);
  // Media elements must render placeholders until resolvedMediaUrl(part) is ready
  // so slow attachments never trigger unauthenticated <img>/<audio>/<video> requests.
  assert.doesNotMatch(list, /:src="partUrl\(part\)"/);
  assert.match(list, /:src="resolvedMediaUrl\(part\)"/);
  assert.doesNotMatch(standalone, /:src="partUrl\(part\)"/);
  assert.match(standalone, /:src="resolvedMediaUrl\(part\)"/);
  // ThreadPanel must reuse shared readSseStream instead of maintaining a divergent copy.
  assert.match(thread, /readSseStream[\s\S]*from\s+["']@\/composables\/useMessages["']/);
  assert.doesNotMatch(thread, /async\s+function\s+readSseStream\s*\(/);
});

test("Stage 3: auth store preserves valid in-app returnUrl and rejects external/auth URLs", () => {
  const auth = readSrc("stores/auth.ts");
  assert.match(auth, /rawReturnUrl\.startsWith\('\/'\)/);
  assert.match(auth, /!rawReturnUrl\.startsWith\('\/\/'\)/);
  assert.match(auth, /!rawReturnUrl\.startsWith\('\/\\\\'\)/);
  assert.match(auth, /router\.resolve\(rawReturnUrl\)/);
  assert.match(auth, /logout\(\)\s*\{[\s\S]*this\.returnUrl\s*=\s*null;/);
});
