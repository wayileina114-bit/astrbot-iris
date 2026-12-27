(function attachAstrBotPluginPageBridge() {
  const CHANNEL = "astrbot-plugin-page";
  const SELF_ORIGIN = new URL(window.location.href).origin;
  const launcherOrigins = /*__LAUNCHER_ORIGINS__*/[];
  const allowedOrigins = new Set([SELF_ORIGIN, ...launcherOrigins]);
  const pendingRequests = new Map();
  const sseHandlers = new Map();
  const contextHandlers = new Set();
  const headerCommandHandlers = new Set();
  const hostCapabilitiesHandlers = new Set();
  const isEmbedHost = (() => {
    try {
      return new URLSearchParams(window.location.search).get("embed") === "host";
    } catch {
      return false;
    }
  })();
  (() => {
    try {
      const qTheme = (
        new URLSearchParams(window.location.search).get("theme") || ""
      )
        .trim()
        .toLowerCase();
      if (qTheme === "light" || qTheme === "dark") {
        document.documentElement.setAttribute("data-theme", qTheme);
      }
    } catch {
      // Ignore query parsing issues in restricted environments
    }
  })();
  const hostCapabilities = {
    isEmbedded: isEmbedHost,
    hostHeaderSlot: false,
    navigate: isEmbedHost,
    presence: isEmbedHost,
  };
  let requestCounter = 0;
  let subscriptionCounter = 0;
  let context = null;
  let parentOrigin = null;
  // A browser-provided ancestor is a hint only. An untrusted referrer must
  // never widen the server-provided origin policy.
  if (window.parent !== window && SELF_ORIGIN !== "null") {
    try {
      const ancestor = window.location.ancestorOrigins?.[0];
      const hint = ancestor || (document.referrer && new URL(document.referrer).origin);
      if (hint && allowedOrigins.has(hint)) parentOrigin = hint;
    } catch {
      // The host can also establish the binding during the handshake.
    }
  }
  let resolveReady;
  const readyPromise = new Promise((resolve) => {
    resolveReady = resolve;
  });

  function getTargetOrigin() {
    return parentOrigin || SELF_ORIGIN;
  }

  function isAllowedParentOrigin(origin) {
    return SELF_ORIGIN !== "null" && origin !== "null"
      && allowedOrigins.has(origin) && (!parentOrigin || origin === parentOrigin);
  }

  function send(kind, payload, transfer) {
    if (SELF_ORIGIN === "null" || !window.parent || window.parent === window) {
      return;
    }
    window.parent.postMessage(
      {
        channel: CHANNEL,
        kind,
        ...(payload || {}),
      },
      getTargetOrigin(),
      transfer || [],
    );
  }

  function sendHostEvent(type, payload) {
    if (SELF_ORIGIN === "null" || !window.parent || window.parent === window) {
      return;
    }
    window.parent.postMessage(
      {
        ...(payload && typeof payload === "object" ? payload : {}),
        channel: CHANNEL,
        type,
      },
      getTargetOrigin(),
    );
  }

  function isSafeHostPath(path) {
    return (
      typeof path === "string" &&
      path.startsWith("/") &&
      !path.startsWith("//") &&
      !path.includes("\\")
    );
  }

  function makeRequest(action, payload, transfer) {
    return new Promise((resolve, reject) => {
      requestCounter += 1;
      const requestId = `plugin_req_${requestCounter}`;
      pendingRequests.set(requestId, { resolve, reject });
      send(
        "request",
        {
          requestId,
          action,
          ...(payload || {}),
        },
        transfer,
      );
    });
  }

  function parseMaybeJson(value) {
    if (typeof value !== "string") {
      return value;
    }
    try {
      return JSON.parse(value);
    } catch {
      return value;
    }
  }

  function getByPath(source, key) {
    if (!source || typeof source !== "object" || !key) {
      return undefined;
    }

    return String(key)
      .split(".")
      .reduce((current, part) => {
        if (!current || typeof current !== "object" || !(part in current)) {
          return undefined;
        }
        return current[part];
      }, source);
  }

  function translate(key, fallback) {
    const locale = context?.locale;
    const messages = context?.i18n;
    const locales = [locale, "zh-CN", "en-US"].filter(Boolean);
    let value;
    for (const candidateLocale of locales) {
      value = getByPath(messages?.[candidateLocale], key);
      if (value !== undefined && value !== null) {
        break;
      }
    }
    if (value === undefined || value === null) {
      return fallback || "";
    }
    return typeof value === "string" ? value : String(value);
  }

  function notifyContextHandlers() {
    contextHandlers.forEach((handler) => {
      try {
        handler(context);
      } catch (error) {
        console.error("AstrBotPluginPage context handler failed:", error);
      }
    });
  }

  function emitIrisLifecycleEvent(eventName, detail) {
    try {
      document.dispatchEvent(new CustomEvent(eventName, { detail: detail || {} }));
    } catch {
      // Ignore event dispatch errors in restricted environments
    }
  }

  function applyContext(nextContext) {
    if (!nextContext || typeof nextContext !== "object") {
      return;
    }
    const prevIdentity = context
      ? `${context.username ?? context.user ?? ""}::${context.accountId ?? context.account ?? ""}::${context.authGeneration ?? ""}`
      : "";
    if (typeof nextContext.isEmbedded === "boolean") {
      hostCapabilities.isEmbedded = nextContext.isEmbedded;
    }
    if (typeof nextContext.hostHeaderSlot === "boolean") {
      hostCapabilities.hostHeaderSlot = nextContext.hostHeaderSlot;
    }
    context = {
      ...(context || {}),
      ...nextContext,
      isEmbedded: Boolean(
        nextContext.isEmbedded ?? hostCapabilities.isEmbedded,
      ),
      hostHeaderSlot: Boolean(
        nextContext.hostHeaderSlot ?? hostCapabilities.hostHeaderSlot,
      ),
    };
    const nextIdentity = `${context.username ?? context.user ?? ""}::${context.accountId ?? context.account ?? ""}::${context.authGeneration ?? ""}`;
    if (prevIdentity && nextIdentity !== prevIdentity) {
      emitIrisLifecycleEvent("iris:auth-changed", { reason: "context_identity_changed" });
    }
    if (typeof nextContext.isDark === "boolean") {
      document.documentElement.setAttribute(
        "data-theme",
        nextContext.isDark ? "dark" : "light",
      );
    }
    if (resolveReady) {
      resolveReady(context);
      resolveReady = null;
    }
    notifyContextHandlers();
  }

  window.addEventListener("message", (event) => {
    if (window.parent === window || event.source !== window.parent) {
      return;
    }
    if (!isAllowedParentOrigin(event.origin)) {
      return;
    }
    const message = event.data;
    if (!message || typeof message !== "object") {
      return;
    }
    if (!parentOrigin) {
      if (message.channel !== CHANNEL && message.type !== "astrbot:plugin:hostCapabilities") return;
      parentOrigin = event.origin;
    }

    if (message.type === "astrbot:plugin:hostCapabilities") {
      hostCapabilities.isEmbedded = true;
      if (typeof message.headerSlot === "boolean") {
        hostCapabilities.hostHeaderSlot = message.headerSlot;
      }
      if (typeof message.navigate === "boolean") {
        hostCapabilities.navigate = message.navigate;
      }
      if (typeof message.presence === "boolean") {
        hostCapabilities.presence = message.presence;
      }
      if (context) {
        context = {
          ...context,
          isEmbedded: hostCapabilities.isEmbedded,
          hostHeaderSlot: hostCapabilities.hostHeaderSlot,
        };
        notifyContextHandlers();
      }
      emitIrisLifecycleEvent("astrbot:host-capabilities", {
        ...hostCapabilities,
      });
      hostCapabilitiesHandlers.forEach((handler) => {
        try {
          handler({ ...hostCapabilities, headerSlot: hostCapabilities.hostHeaderSlot });
        } catch (error) {
          console.error(
            "AstrBotPluginPage hostCapabilities handler failed:",
            error,
          );
        }
      });
      return;
    }

    if (message.type === "astrbot:plugin:headerCommand") {
      const cmdKind =
        message.kind === "tab" || message.kind === "action"
          ? message.kind
          : "";
      const cmdId = typeof message.id === "string" ? message.id : "";
      if (cmdKind && cmdId) {
        headerCommandHandlers.forEach((handler) => {
          try {
            handler({ kind: cmdKind, id: cmdId });
          } catch (error) {
            console.error("AstrBotPluginPage headerCommand handler failed:", error);
          }
        });
      }
      return;
    }

    if (message.channel !== CHANNEL) {
      return;
    }

    if (message.kind === "context") {
      applyContext(message.context);
      return;
    }

    if (message.kind === "auth_changed" || message.kind === "session_reset") {
      emitIrisLifecycleEvent(
        message.kind === "session_reset" ? "iris:session-reset" : "iris:auth-changed",
        { reason: message.reason || message.kind },
      );
      return;
    }

    if (message.kind === "source_revoked") {
      emitIrisLifecycleEvent("iris:source-revoked", {
        reason: message.reason || "source_revoked",
        itemId: message.itemId || "",
        experienceKey: message.experienceKey || "",
      });
      return;
    }

    if (message.kind === "response") {
      const pending = pendingRequests.get(message.requestId);
      if (!pending) {
        return;
      }
      pendingRequests.delete(message.requestId);
      if (message.ok) {
        pending.resolve(message.data);
      } else {
        const err = new Error(message.error || "Plugin bridge request failed.");
        if (typeof message.status === "number") {
          err.status = message.status;
        }
        if (message.errorData && typeof message.errorData === "object") {
          err.data = message.errorData;
        }
        if (err.status === 401) {
          emitIrisLifecycleEvent("iris:auth-changed", { reason: "bridge_http_401" });
        }
        pending.reject(err);
      }
      return;
    }

    if (message.kind === "sse_message") {
      const handlers = sseHandlers.get(message.subscriptionId);
      if (handlers?.onMessage) {
        handlers.onMessage({
          raw: message.data,
          parsed: parseMaybeJson(message.data),
          eventType: message.eventType || "message",
          lastEventId: message.lastEventId,
        });
      }
      return;
    }

    if (message.kind === "sse_state") {
      const handlers = sseHandlers.get(message.subscriptionId);
      if (message.state === "open" && handlers?.onOpen) {
        handlers.onOpen();
      }
      if (message.state === "closed" && handlers?.onClose) {
        handlers.onClose();
      }
      if (message.state === "error" && handlers?.onError) {
        handlers.onError();
      }
    }
  });

  window.AstrBotPluginView = {
    ready() {
      return readyPromise;
    },
    getHostOrigin() {
      return getTargetOrigin();
    },
    getContext() {
      return context;
    },
    getLocale() {
      return context?.locale || "zh-CN";
    },
    getI18n() {
      return context?.i18n || {};
    },
    t(key, fallback) {
      return translate(key, fallback);
    },
    onContext(handler) {
      if (typeof handler !== "function") {
        return () => {};
      }
      contextHandlers.add(handler);
      if (context) {
        handler(context);
      }
      return () => {
        contextHandlers.delete(handler);
      };
    },
    __setInitialContext(nextContext) {
      applyContext(nextContext);
    },
    apiGet(endpoint, params) {
      return makeRequest("api:get", { endpoint, params });
    },
    apiPost(endpoint, body) {
      return makeRequest("api:post", { endpoint, body });
    },
    async upload(endpoint, file) {
      if (!file || typeof file.arrayBuffer !== "function") {
        throw new Error("Missing uploaded file payload.");
      }
      const fileBuffer = await file.arrayBuffer();
      return makeRequest(
        "files:upload",
        {
          endpoint,
          fileName: file?.name || "upload.bin",
          fileType: file?.type || "application/octet-stream",
          fileLastModified:
            typeof file?.lastModified === "number" ? file.lastModified : null,
          fileBuffer,
        },
        [fileBuffer],
      );
    },
    download(endpoint, params, filename) {
      return makeRequest("files:download", { endpoint, params, filename });
    },
    async subscribeSSE(endpoint, handlers, params) {
      subscriptionCounter += 1;
      const subscriptionId = `plugin_sse_${subscriptionCounter}`;
      sseHandlers.set(subscriptionId, handlers || {});
      try {
        await makeRequest("sse:subscribe", {
          endpoint,
          params,
          subscriptionId,
        });
        return subscriptionId;
      } catch (error) {
        sseHandlers.delete(subscriptionId);
        throw error;
      }
    },
    async unsubscribeSSE(subscriptionId) {
      sseHandlers.delete(subscriptionId);
      return makeRequest("sse:unsubscribe", { subscriptionId });
    },
    get isEmbedded() {
      return hostCapabilities.isEmbedded;
    },
    get hostHeaderSlot() {
      return hostCapabilities.hostHeaderSlot;
    },
    getCapabilities() {
      return { ...hostCapabilities };
    },
    setHeaderSlot(spec) {
      const payload = spec && typeof spec === "object" ? spec : {};
      sendHostEvent("astrbot:host:headerSlot", payload);
    },
    onHeaderCommand(cb) {
      if (typeof cb !== "function") {
        return () => {};
      }
      headerCommandHandlers.add(cb);
      return () => {
        headerCommandHandlers.delete(cb);
      };
    },
    navigateHost(path, query) {
      if (!isSafeHostPath(path)) {
        return;
      }
      const safeQuery =
        query && typeof query === "object" && !Array.isArray(query)
          ? query
          : undefined;
      sendHostEvent("astrbot:host:navigate", {
        path,
        ...(safeQuery ? { query: safeQuery } : {}),
      });
    },
    updatePresence(info) {
      const payload = info && typeof info === "object" ? info : {};
      sendHostEvent("astrbot:host:presence", payload);
    },
    setHostTheme(theme) {
      if (theme !== "dark" && theme !== "light") {
        return;
      }
      sendHostEvent("astrbot:host:setTheme", { theme });
    },
    notifyCommandPalette(open) {
      sendHostEvent("astrbot:host:commandPalette", { open: Boolean(open) });
    },
    forwardHostShortcut(shortcut) {
      if (shortcut !== "commandPalette" && shortcut !== "consoleDrawer") {
        return;
      }
      sendHostEvent("astrbot:host:shortcut", { shortcut });
    },
    onHostCapabilities(cb) {
      if (typeof cb !== "function") {
        return () => {};
      }
      hostCapabilitiesHandlers.add(cb);
      return () => {
        hostCapabilitiesHandlers.delete(cb);
      };
    },
  };

  // "Views" is the preferred naming; AstrBotPluginPage stays as an alias.
  window.AstrBotPluginPage = window.AstrBotPluginView;

  send("ready");
})();
