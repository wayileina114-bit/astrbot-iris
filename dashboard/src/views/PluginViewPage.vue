<script setup>
import axios from "axios";
import { computed, onBeforeUnmount, onMounted, ref, toRaw, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { pluginApi } from "@/api/v1";
import { fetchWithAuth } from "@/api/http";
import { useModuleI18n } from "@/i18n/composables";
import { usePluginI18n } from "@/utils/pluginI18n";
import { useCustomizerStore } from "@/stores/customizer";
import { useShellBusStore } from "@/stores/shellBus";
import { useDelayedLoading } from "@/utils/livingMotion";
import { observeSession } from "@/utils/sessionBoundary";

const BRIDGE_CHANNEL = "astrbot-plugin-page";

const route = useRoute();
const router = useRouter();
const { tm } = useModuleI18n("features/extension");
const {
  locale,
  pluginName: pluginDisplayName,
  pluginViewTitle,
} = usePluginI18n();
const customizer = useCustomizerStore();
const shellBus = useShellBusStore();

const loading = ref(true);
const showLoadProgress = useDelayedLoading(loading);
const errorMessage = ref("");
const plugin = ref(null);
const page = ref(null);
const iframeSrc = ref("");
const iframeRef = ref(null);
const sseConnections = new Map();
const BRIDGE_TARGET_ORIGIN = window.location.origin;
let iframeMessageOrigin = null;
let activeLoadSeq = 0;
let activeViewEpoch = 0;
let activeSubEpoch = 0;
let routeQuerySeq = 0;
let iframeReady = false;
const authGeneration = ref(0);
let session;

const pluginName = computed(() => String(route.params.pluginName || ""));
const pageName = computed(() => String(route.params.pageName || ""));
const localizedPageTitle = computed(() =>
  pluginViewTitle(
    plugin.value,
    page.value || pageName.value,
    page.value?.title || pageName.value || tm("buttons.openPages"),
  ),
);
const getIframeWindow = () => iframeRef.value?.contentWindow || null;
const themeParam = computed(() => customizer.isDark ? "dark" : "light");

const toPostMessageData = (value, fallback = null) => {
  try {
    return JSON.parse(JSON.stringify(toRaw(value)));
  } catch {
    return fallback;
  }
};

const cleanupSSEConnections = () => {
  for (const connection of sseConnections.values()) {
    connection.close();
  }
  sseConnections.clear();
};

const postToIframe = (payload, expectedViewEpoch = activeViewEpoch) => {
  if (expectedViewEpoch !== activeViewEpoch || session?.check() === false) {
    return;
  }
  const iframeWindow = getIframeWindow();
  if (!iframeWindow) {
    return;
  }
  const targetOrigin =
    typeof iframeMessageOrigin === "string" && iframeMessageOrigin !== "null"
      ? iframeMessageOrigin
      : "*";
  iframeWindow.postMessage(
    { channel: BRIDGE_CHANNEL, ...payload },
    targetOrigin,
  );
};

const parseContentDispositionFilename = (headerValue) => {
  if (typeof headerValue !== "string") {
    return "download.bin";
  }

  const utf8Match = headerValue.match(/filename\*=UTF-8''([^;]+)/i);
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1]);
    } catch {
      return utf8Match[1];
    }
  }

  const plainMatch = headerValue.match(/filename="?([^";]+)"?/i);
  if (plainMatch?.[1]) {
    return plainMatch[1];
  }
  return "download.bin";
};

const normalizePluginEndpoint = (endpoint) => {
  if (typeof endpoint !== "string") {
    throw new Error("Plugin bridge endpoint must be a string.");
  }

  const trimmed = endpoint.trim().replace(/^\/+/, "");
  if (!trimmed) {
    throw new Error("Plugin bridge endpoint cannot be empty.");
  }
  if (
    trimmed.includes("\\") ||
    trimmed.includes("://") ||
    trimmed.includes("?") ||
    trimmed.includes("#")
  ) {
    throw new Error("Plugin bridge endpoint is invalid.");
  }

  const segments = trimmed.split("/");
  if (
    segments.some((segment) => !segment || segment === "." || segment === "..")
  ) {
    throw new Error("Plugin bridge endpoint is invalid.");
  }
  return segments.map((segment) => encodeURIComponent(segment)).join("/");
};

const buildPluginApiPath = (endpoint, targetPluginName = pluginName.value) => {
  const normalized = normalizePluginEndpoint(endpoint);
  return `/api/v1/plugins/extensions/${encodeURIComponent(targetPluginName)}/${normalized}`;
};

const isBridgeUploadFile = (value) => {
  if (!value || typeof value !== "object") {
    return false;
  }
  if (value instanceof ArrayBuffer || ArrayBuffer.isView(value)) {
    return true;
  }
  if (typeof File !== "undefined" && value instanceof File) {
    return true;
  }
  if (typeof Blob !== "undefined" && value instanceof Blob) {
    return true;
  }
  const tag = Object.prototype.toString.call(value);
  if (tag === "[object File]" || tag === "[object Blob]") {
    return true;
  }
  return (
    typeof value.arrayBuffer === "function" && typeof value.size === "number"
  );
};

const createBridgeUploadBlob = (parts, fileName, fileType, lastModified) => {
  const normalizedType =
    typeof fileType === "string" && fileType
      ? fileType
      : "application/octet-stream";
  if (typeof File !== "undefined") {
    return new File(parts, fileName, {
      type: normalizedType,
      lastModified:
        typeof lastModified === "number" ? lastModified : Date.now(),
    });
  }
  return new Blob(parts, { type: normalizedType });
};

const coerceBridgeUploadFile = async (
  value,
  fileName,
  fileType,
  lastModified,
) => {
  if (!isBridgeUploadFile(value)) {
    throw new Error("Missing uploaded file payload.");
  }
  if (value instanceof ArrayBuffer) {
    return createBridgeUploadBlob([value], fileName, fileType, lastModified);
  }
  if (ArrayBuffer.isView(value)) {
    const viewBuffer = value.buffer.slice(
      value.byteOffset,
      value.byteOffset + value.byteLength,
    );
    return createBridgeUploadBlob(
      [viewBuffer],
      fileName,
      fileType,
      lastModified,
    );
  }
  if (typeof Blob !== "undefined" && value instanceof Blob) {
    return value;
  }

  const buffer = await value.arrayBuffer();
  const fallbackType =
    typeof value.type === "string" && value.type
      ? value.type
      : "application/octet-stream";
  const normalizedType =
    typeof fileType === "string" && fileType
      ? fileType
      : fallbackType;
  return createBridgeUploadBlob(
    [buffer],
    fileName,
    normalizedType,
    typeof lastModified === "number" ? lastModified : value.lastModified,
  );
};

const sendBridgeResponse = (
  requestId,
  ok,
  payload,
  expectedViewEpoch = activeViewEpoch,
  meta = null,
) => {
  postToIframe(
    {
      kind: "response",
      requestId,
      ok,
      ...(ok ? { data: payload } : { error: payload }),
      ...(!ok && meta && typeof meta === "object" ? meta : {}),
    },
    expectedViewEpoch,
  );
};

const getBridgeErrorMeta = (error) => {
  const status = typeof error?.response?.status === "number" ? error.response.status : undefined;
  const raw = error?.response?.data;
  const errorData =
    raw && typeof raw === "object"
      ? {
          ...(typeof raw.state === "string" ? { state: raw.state } : {}),
          ...(typeof raw.match_state === "string" ? { match_state: raw.match_state } : {}),
          ...(typeof raw.error === "string" ? { error: raw.error } : {}),
          ...(raw.revoked === true ? { revoked: true } : {}),
        }
      : undefined;
  return {
    ...(status !== undefined ? { status } : {}),
    ...(errorData && Object.keys(errorData).length > 0 ? { errorData } : {}),
  };
};

const getBridgeErrorMessage = (error, fallback) => {
  const responseData = error?.response?.data;
  if (responseData && typeof responseData === "object") {
    if (typeof responseData.message === "string" && responseData.message) {
      return responseData.message;
    }
    if (typeof responseData.error === "string" && responseData.error) {
      return responseData.error;
    }
  }
  return error?.message || fallback;
};

const closeSSEConnection = (subscriptionId) => {
  const connection = sseConnections.get(subscriptionId);
  if (connection) {
    connection.close();
    sseConnections.delete(subscriptionId);
  }
};

const getFetchErrorMessage = async (response, fallback) => {
  let text = "";
  try {
    text = await response.text();
  } catch {
    return fallback;
  }
  if (!text) {
    return fallback;
  }
  try {
    const parsed = JSON.parse(text);
    if (typeof parsed?.message === "string" && parsed.message) {
      return parsed.message;
    }
    if (typeof parsed?.error === "string" && parsed.error) {
      return parsed.error;
    }
  } catch {
    return text;
  }
  return text;
};

const parseSSEBlock = (block, previousLastEventId) => {
  let eventType = "message";
  let lastEventId = previousLastEventId;
  const dataLines = [];

  for (const rawLine of block.split("\n")) {
    if (!rawLine || rawLine.startsWith(":")) {
      continue;
    }

    const colonIndex = rawLine.indexOf(":");
    const field = colonIndex === -1 ? rawLine : rawLine.slice(0, colonIndex);
    let value = colonIndex === -1 ? "" : rawLine.slice(colonIndex + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }

    if (field === "event") {
      eventType = value || "message";
    } else if (field === "data") {
      dataLines.push(value);
    } else if (field === "id" && !value.includes("\0")) {
      lastEventId = value;
    }
  }

  return {
    eventType,
    lastEventId,
    data: dataLines.join("\n"),
    hasData: dataLines.length > 0,
  };
};

const readSSEStream = async (
  subscriptionId,
  response,
  abortController,
  subEpoch,
  boundViewEpoch,
) => {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let lastEventId = "";

  const isStreamCurrent = () =>
    boundViewEpoch === activeViewEpoch &&
    sseConnections.get(subscriptionId)?.subEpoch === subEpoch;

  const dispatchBufferedEvents = (flush = false) => {
    const normalized = buffer.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    const blocks = normalized.split("\n\n");
    const completeBlocks = flush ? blocks : blocks.slice(0, -1);
    buffer = flush ? "" : blocks[blocks.length - 1] || "";

    for (const block of completeBlocks) {
      if (!isStreamCurrent()) {
        return;
      }
      const event = parseSSEBlock(block, lastEventId);
      lastEventId = event.lastEventId;
      if (!event.hasData) {
        continue;
      }
      postToIframe(
        {
          kind: "sse_message",
          subscriptionId,
          data: event.data,
          eventType: event.eventType,
          lastEventId,
        },
        boundViewEpoch,
      );
    }
  };

  try {
    while (!abortController.signal.aborted && isStreamCurrent()) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      dispatchBufferedEvents();
    }

    buffer += decoder.decode();
    if (buffer.trim()) {
      dispatchBufferedEvents(true);
    }

    if (!abortController.signal.aborted && isStreamCurrent()) {
      postToIframe(
        { kind: "sse_state", subscriptionId, state: "closed" },
        boundViewEpoch,
      );
    }
  } catch {
    if (!abortController.signal.aborted && isStreamCurrent()) {
      postToIframe(
        { kind: "sse_state", subscriptionId, state: "error" },
        boundViewEpoch,
      );
    }
  } finally {
    if (sseConnections.get(subscriptionId)?.subEpoch === subEpoch) {
      sseConnections.delete(subscriptionId);
    }
  }
};

const sendHostCapabilities = (expectedViewEpoch = activeViewEpoch) => {
  postToIframe(
    {
      type: "astrbot:plugin:hostCapabilities",
      headerSlot: true,
      navigate: true,
      presence: true,
    },
    expectedViewEpoch,
  );
};

const RESERVED_IFRAME_QUERY_KEYS = new Set([
  "theme",
  "embed",
  "token",
  "asset_token",
]);

const sanitizeRouteQuery = (rawQuery) => {
  const safeQuery = {};
  if (!rawQuery || typeof rawQuery !== "object" || Array.isArray(rawQuery)) {
    return safeQuery;
  }
  for (const [key, rawVal] of Object.entries(rawQuery)) {
    if (
      typeof key !== "string" ||
      !key.length ||
      key.length > 64 ||
      RESERVED_IFRAME_QUERY_KEYS.has(key.toLowerCase())
    ) {
      continue;
    }
    const val = Array.isArray(rawVal) ? rawVal[0] : rawVal;
    if (
      typeof val === "string" ||
      typeof val === "number" ||
      typeof val === "boolean"
    ) {
      safeQuery[key] = String(val).slice(0, 256);
    }
  }
  return safeQuery;
};

const currentSafeRouteQuery = computed(() => sanitizeRouteQuery(route.query));
const currentRouteQueryKey = computed(() =>
  JSON.stringify(currentSafeRouteQuery.value),
);

const sendIframeContext = () => {
  if (!plugin.value || !page.value || loading.value || !iframeSrc.value) {
    return;
  }
  postToIframe(
    {
      kind: "context",
      context: {
        pluginName: plugin.value.name,
        displayName: pluginDisplayName(plugin.value),
        pageName: page.value.name,
        pageTitle: localizedPageTitle.value,
        locale: locale.value,
        i18n: toPostMessageData(plugin.value.i18n, {}),
        isDark: customizer.isDark,
        isEmbedded: true,
        hostHeaderSlot: true,
        authGeneration: authGeneration.value,
        routeQuery: toPostMessageData(currentSafeRouteQuery.value, {}),
        routeQuerySeq,
      },
    },
    activeViewEpoch,
  );
  sendHostCapabilities(activeViewEpoch);
};

const isSafeInternalPath = (value) =>
  typeof value === "string" &&
  value.startsWith("/") &&
  !value.startsWith("//") &&
  !value.includes("\\");

const isResolvableDashboardRoute = (candidate) => {
  if (!isSafeInternalPath(candidate)) {
    return false;
  }
  const pathOnly = candidate.split(/[?#]/)[0];
  if (pathOnly === "/companion") {
    return false;
  }
  try {
    const resolved = router.resolve(candidate);
    if (!resolved.matched.length) {
      return false;
    }
    if (resolved.matched.some((record) => record.path.includes("(.*)"))) {
      return false;
    }
    return true;
  } catch {
    return false;
  }
};

const resolveSafePresenceRoute = (rawRoute) => {
  const fallback = route.fullPath || "/welcome";
  if (!isResolvableDashboardRoute(rawRoute)) {
    return fallback;
  }
  try {
    return router.resolve(rawRoute).fullPath || rawRoute;
  } catch {
    return fallback;
  }
};

const sanitizeNavigateQuery = (rawQuery) => {
  const safeQuery = {};
  if (!rawQuery || typeof rawQuery !== "object" || Array.isArray(rawQuery)) {
    return safeQuery;
  }
  for (const [key, val] of Object.entries(rawQuery)) {
    if (
      typeof key === "string" &&
      key.length > 0 &&
      key.length <= 64 &&
      (typeof val === "string" ||
        typeof val === "number" ||
        typeof val === "boolean")
    ) {
      safeQuery[key] = String(val).slice(0, 256);
    }
  }
  return safeQuery;
};

const handleHostBridgeMessage = (message) => {
  if (message.type === "astrbot:host:headerSlot") {
    const viewEpoch = activeViewEpoch;
    shellBus.setPluginHeader(
      {
        active: message.active !== false,
        title: typeof message.title === "string" ? message.title : "",
        tabs: Array.isArray(message.tabs) ? message.tabs : [],
        activeTab:
          typeof message.activeTab === "string" ? message.activeTab : "",
        actions: Array.isArray(message.actions) ? message.actions : [],
      },
      (kind, id) => {
        postToIframe(
          {
            type: "astrbot:plugin:headerCommand",
            kind,
            id,
          },
          viewEpoch,
        );
      },
    );
    return true;
  }

  if (message.type === "astrbot:host:navigate") {
    if (isSafeInternalPath(message.path)) {
      void router.push({
        path: message.path,
        query: sanitizeNavigateQuery(message.query),
      });
    }
    return true;
  }

  if (message.type === "astrbot:host:presence") {
    const tone =
      message.tone === "ok" ||
      message.tone === "warn" ||
      message.tone === "idle"
        ? message.tone
        : "idle";
    shellBus.setPresence({
      active: message.active !== false,
      text: typeof message.text === "string" ? message.text : "",
      tone,
      route: resolveSafePresenceRoute(message.route),
    });
    return true;
  }

  if (message.type === "astrbot:host:setTheme") {
    if (message.theme === "dark" || message.theme === "light") {
      customizer.SET_THEME_MODE(message.theme);
    }
    return true;
  }

  if (message.type === "astrbot:host:commandPalette") {
    if (message.open === true) {
      shellBus.toggleCommandPalette(false);
    }
    return true;
  }

  if (message.type === "astrbot:host:shortcut") {
    if (message.shortcut === "commandPalette") {
      shellBus.toggleCommandPalette();
    } else if (message.shortcut === "consoleDrawer") {
      shellBus.toggleConsoleDrawer();
    }
    return true;
  }

  return false;
};

const handleBridgeRequest = async (message) => {
  const { requestId, action } = message;
  const requestViewEpoch = activeViewEpoch;
  const requestPluginName = pluginName.value;
  try {
    if (!requestId) {
      throw new Error("Missing plugin bridge request id.");
    }

    if (action === "api:get") {
      const response = await axios.get(
        buildPluginApiPath(message.endpoint, requestPluginName),
        { params: message.params || {} },
      );
      if (requestViewEpoch !== activeViewEpoch) {
        return;
      }
      if (response.data?.status === "error") {
        throw new Error(response.data.message || "Plugin GET request failed.");
      }
      sendBridgeResponse(
        requestId,
        true,
        response.data?.data ?? response.data,
        requestViewEpoch,
      );
      return;
    }

    if (action === "api:post") {
      const response = await axios.post(
        buildPluginApiPath(message.endpoint, requestPluginName),
        message.body || {},
      );
      if (requestViewEpoch !== activeViewEpoch) {
        return;
      }
      if (response.data?.status === "error") {
        throw new Error(response.data.message || "Plugin POST request failed.");
      }
      sendBridgeResponse(
        requestId,
        true,
        response.data?.data ?? response.data,
        requestViewEpoch,
      );
      return;
    }

    if (action === "files:upload") {
      const formData = new FormData();
      const fileName =
        typeof message.fileName === "string" && message.fileName
          ? message.fileName
          : "upload.bin";
      const uploadFile = await coerceBridgeUploadFile(
        message.fileBuffer || message.file,
        fileName,
        message.fileType,
        message.fileLastModified,
      );
      if (requestViewEpoch !== activeViewEpoch) {
        return;
      }
      formData.append("file", uploadFile, fileName);
      const response = await axios.post(
        buildPluginApiPath(message.endpoint, requestPluginName),
        formData,
        {
          timeout: 60000,
          maxContentLength: Infinity,
          maxBodyLength: Infinity,
        },
      );
      if (requestViewEpoch !== activeViewEpoch) {
        return;
      }
      if (response.data?.status === "error") {
        throw new Error(
          response.data.message || "Plugin upload request failed.",
        );
      }
      sendBridgeResponse(
        requestId,
        true,
        response.data?.data ?? response.data,
        requestViewEpoch,
      );
      return;
    }

    if (action === "files:download") {
      const response = await axios.get(
        buildPluginApiPath(message.endpoint, requestPluginName),
        {
          params: message.params || {},
          responseType: "blob",
        },
      );
      if (requestViewEpoch !== activeViewEpoch) {
        return;
      }
      const blobUrl = URL.createObjectURL(response.data);
      const anchor = document.createElement("a");
      anchor.href = blobUrl;
      anchor.download =
        (typeof message.filename === "string" && message.filename) ||
        parseContentDispositionFilename(
          response.headers["content-disposition"],
        );
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => {
        URL.revokeObjectURL(blobUrl);
      }, 10_000);
      sendBridgeResponse(
        requestId,
        true,
        { filename: anchor.download },
        requestViewEpoch,
      );
      return;
    }

    if (action === "sse:subscribe") {
      const subscriptionId = String(message.subscriptionId || "");
      if (!subscriptionId) {
        throw new Error("Missing SSE subscription id.");
      }
      const subEpoch = ++activeSubEpoch;
      closeSSEConnection(subscriptionId);
      const url = new URL(
        buildPluginApiPath(message.endpoint, requestPluginName),
        window.location.origin,
      );
      Object.entries(message.params || {}).forEach(([key, value]) => {
        url.searchParams.set(key, String(value));
      });
      const abortController = new AbortController();
      const connection = {
        abortController,
        subEpoch,
        viewEpoch: requestViewEpoch,
        close() {
          abortController.abort();
        },
      };
      sseConnections.set(subscriptionId, connection);

      const response = await fetchWithAuth(url.toString(), {
        headers: { Accept: "text/event-stream" },
        signal: abortController.signal,
      });
      if (
        requestViewEpoch !== activeViewEpoch ||
        sseConnections.get(subscriptionId)?.subEpoch !== subEpoch
      ) {
        abortController.abort();
        return;
      }
      if (!response.ok) {
        if (response.status === 401) {
          postToIframe({ kind: "auth_changed", reason: "http_401" }, requestViewEpoch);
        }
        const errorMessage = await getFetchErrorMessage(
          response,
          `Plugin SSE request failed with status ${response.status}.`,
        );
        if (sseConnections.get(subscriptionId)?.subEpoch === subEpoch) {
          closeSSEConnection(subscriptionId);
        }
        throw new Error(errorMessage);
      }
      if (!response.body) {
        if (sseConnections.get(subscriptionId)?.subEpoch === subEpoch) {
          closeSSEConnection(subscriptionId);
        }
        throw new Error("Plugin SSE response body is not readable.");
      }

      sendBridgeResponse(
        requestId,
        true,
        { subscriptionId },
        requestViewEpoch,
      );
      postToIframe(
        { kind: "sse_state", subscriptionId, state: "open" },
        requestViewEpoch,
      );
      void readSSEStream(
        subscriptionId,
        response,
        abortController,
        subEpoch,
        requestViewEpoch,
      );
      return;
    }

    if (action === "sse:unsubscribe") {
      closeSSEConnection(String(message.subscriptionId || ""));
      sendBridgeResponse(
        requestId,
        true,
        { subscriptionId: message.subscriptionId },
        requestViewEpoch,
      );
      return;
    }

    throw new Error(`Unsupported plugin bridge action: ${action}`);
  } catch (error) {
    if (requestViewEpoch !== activeViewEpoch) {
      return;
    }
    const errMeta = getBridgeErrorMeta(error);
    sendBridgeResponse(
      requestId,
      false,
      getBridgeErrorMessage(error, "Plugin bridge request failed."),
      requestViewEpoch,
      errMeta,
    );
    if (errMeta.status === 401) {
      postToIframe({ kind: "auth_changed", reason: "http_401" }, requestViewEpoch);
    }
  }
};

const handleWindowMessage = (event) => {
  if (loading.value || !iframeSrc.value || session?.check() === false) return;
  const iframeWindow = getIframeWindow();
  if (!iframeWindow || event.source !== iframeWindow) {
    return;
  }
  if (event.origin !== BRIDGE_TARGET_ORIGIN && event.origin !== "null") {
    return;
  }
  if (iframeMessageOrigin && event.origin !== iframeMessageOrigin) {
    return;
  }
  iframeMessageOrigin = event.origin;

  const message = event.data;
  if (!message || typeof message !== "object") {
    return;
  }

  if (handleHostBridgeMessage(message)) {
    return;
  }

  if (message.channel !== BRIDGE_CHANNEL) {
    return;
  }

  if (message.kind === "ready") {
    iframeReady = true;
    sendIframeContext();
    return;
  }

  if (message.kind === "request") {
    void handleBridgeRequest(message);
  }
};

const handleIframeLoad = () => {
  if (!loading.value && plugin.value && page.value && iframeSrc.value) {
    sendHostCapabilities(activeViewEpoch);
    if (iframeReady) {
      sendIframeContext();
    }
  }
};

const loadPluginView = async (signedOut = false) => {
  const loadSeq = ++activeLoadSeq;
  const targetPlugin = pluginName.value;
  const targetPage = pageName.value;
  activeViewEpoch += 1;
  iframeReady = false;
  loading.value = true;
  errorMessage.value = "";
  plugin.value = null;
  page.value = null;
  iframeSrc.value = "";
  iframeMessageOrigin = null;
  cleanupSSEConnections();
  shellBus.clearPluginHeader();
  if (signedOut) return;

  try {
    const detailResponse = await pluginApi.get(targetPlugin);
    if (loadSeq !== activeLoadSeq) {
      return;
    }
    if (detailResponse.data?.status === "error") {
      throw new Error(
        detailResponse.data.message || tm("messages.pluginViewLoadFailed"),
      );
    }

    const pluginData = detailResponse.data?.data || null;
    if (!pluginData) {
      errorMessage.value = tm("messages.pluginNotFound");
      return;
    }

    if (!pluginData.activated) {
      errorMessage.value = tm("messages.pluginDisabled");
      return;
    }

    const entryResponse = await pluginApi.page(targetPlugin, targetPage);
    if (loadSeq !== activeLoadSeq) {
      return;
    }
    if (entryResponse.data?.status === "error") {
      throw new Error(
        entryResponse.data.message || tm("messages.pluginViewLoadFailed"),
      );
    }

    const pageEntry = entryResponse.data?.data || null;
    if (
      !pageEntry ||
      typeof pageEntry.content_path !== "string" ||
      !pageEntry.content_path.length
    ) {
      errorMessage.value = tm("messages.pluginViewNotFound");
      return;
    }

    plugin.value = pluginData;
    page.value = pageEntry;
    routeQuerySeq = Object.keys(currentSafeRouteQuery.value).length > 0 ? 1 : 0;
    const contentUrl = new URL(pageEntry.content_path, window.location.origin);
    contentUrl.searchParams.set('theme', themeParam.value);
    contentUrl.searchParams.set('embed', 'host');
    for (const [key, val] of Object.entries(currentSafeRouteQuery.value)) {
      contentUrl.searchParams.set(key, val);
    }
    iframeSrc.value = contentUrl.pathname + contentUrl.search + contentUrl.hash;
  } catch (error) {
    if (loadSeq !== activeLoadSeq) {
      return;
    }
    errorMessage.value =
      error?.response?.data?.message ||
      error?.message ||
      tm("messages.pluginViewLoadFailed");
  } finally {
    if (loadSeq === activeLoadSeq) {
      loading.value = false;
    }
  }
};

session = observeSession((authenticated) => {
  // Invalidate pending requests and detach the old document before granting
  // another session access, even when the plugin route is unchanged.
  authGeneration.value++;
  shellBus.clearPresence();
  void loadPluginView(!authenticated);
});

onMounted(() => {
  window.addEventListener("message", handleWindowMessage);
});

onBeforeUnmount(() => {
  session.dispose();
  activeLoadSeq += 1;
  activeViewEpoch += 1;
  iframeReady = false;
  window.removeEventListener("message", handleWindowMessage);
  cleanupSSEConnections();
  shellBus.clearPluginHeader();
});

watch([pluginName, pageName], () => loadPluginView(), { immediate: true });
watch([currentRouteQueryKey, () => shellBus.routeReinvokeSeq], () => {
  routeQuerySeq += 1;
  if (!loading.value && iframeReady && plugin.value && page.value && iframeSrc.value) {
    sendIframeContext();
  }
});
watch([locale, () => customizer.uiTheme, () => customizer.isDark], () => {
  if (!loading.value && iframeReady && plugin.value && page.value && iframeSrc.value) {
    sendIframeContext();
  }
});
watch(
  () => shellBus.commandPaletteOpen,
  (open) => {
    if (open && !loading.value && iframeReady && iframeSrc.value) {
      postToIframe(
        {
          type: "astrbot:plugin:headerCommand",
          kind: "action",
          id: "close-palette",
        },
        activeViewEpoch,
      );
    }
  },
);
</script>

<template>
  <div class="plugin-view-page">
    <div v-if="showLoadProgress" class="iris-load-bar" role="progressbar" aria-busy="true" :aria-label="tm('status.loading')" />

    <div v-if="loading" class="plugin-view-state" />

    <div v-else-if="errorMessage" class="plugin-view-state">
      <v-alert type="error" variant="tonal" class="ma-6">
        {{ errorMessage }}
      </v-alert>
    </div>

    <iframe
      v-else
      ref="iframeRef"
      :key="authGeneration"
      :src="iframeSrc"
      :title="localizedPageTitle"
      class="plugin-view-frame"
      referrerpolicy="no-referrer"
      sandbox="allow-scripts allow-forms allow-downloads"
      @load="handleIframeLoad"
    ></iframe>
  </div>
</template>

<style scoped>
.plugin-view-page {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  display: flex;
  flex-direction: column;
}

.plugin-view-frame {
  width: 100%;
  flex: 1;
  border: 0;
  background: transparent;
}

.plugin-view-state {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
}
</style>
