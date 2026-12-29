import { defineStore } from "pinia";

export interface PluginHeaderTab {
  id: string;
  label: string;
  badge?: string | number;
}

export interface PluginHeaderAction {
  id: string;
  label: string;
  icon?: string;
}

export interface PluginHeaderState {
  active: boolean;
  title: string;
  tabs: PluginHeaderTab[];
  activeTab: string;
  actions: PluginHeaderAction[];
}

export interface PluginHeaderPayload {
  active?: boolean;
  title?: string;
  tabs?: PluginHeaderTab[];
  activeTab?: string;
  actions?: PluginHeaderAction[];
}

export type HeaderCommandKind = "tab" | "action";
export type HeaderCommandDispatcher = (
  kind: HeaderCommandKind,
  id: string,
) => void;

export type PresenceTone = "ok" | "warn" | "idle";

export interface ShellPresenceState {
  active: boolean;
  text: string;
  tone: PresenceTone;
  route: string;
}

export interface ShellPresencePayload {
  active?: boolean;
  text?: string;
  tone?: PresenceTone;
  route?: string;
}

export interface ShellPulseState {
  ok: boolean | null;
  label: string;
  latencyMs: number | null;
  cacheHitPct: number | null;
  warnCount: number;
}

const MAX_HEADER_TABS = 12;
const MAX_HEADER_ACTIONS = 6;
const MAX_TEXT_LENGTH = 96;

let headerDispatcher: HeaderCommandDispatcher | null = null;

function sanitizeText(value: unknown, maxLen = MAX_TEXT_LENGTH): string {
  if (typeof value !== "string") {
    return "";
  }
  return value.trim().slice(0, maxLen);
}

function sanitizeSafeRoute(value: unknown, fallback = "/companion"): string {
  if (
    typeof value === "string" &&
    value.startsWith("/") &&
    !value.startsWith("//") &&
    !value.includes("\\")
  ) {
    return value.slice(0, 256);
  }
  return fallback;
}

function sanitizeTabs(raw: unknown): PluginHeaderTab[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const result: PluginHeaderTab[] = [];
  for (const item of raw.slice(0, MAX_HEADER_TABS)) {
    if (!item || typeof item !== "object") {
      continue;
    }
    const candidate = item as Record<string, unknown>;
    const id = sanitizeText(candidate.id, 64);
    const label = sanitizeText(candidate.label, 40);
    if (!id || !label) {
      continue;
    }
    const tab: PluginHeaderTab = { id, label };
    if (typeof candidate.badge === "string") {
      const badge = candidate.badge.trim().slice(0, 16);
      if (badge) {
        tab.badge = badge;
      }
    } else if (
      typeof candidate.badge === "number" &&
      Number.isFinite(candidate.badge)
    ) {
      tab.badge = candidate.badge;
    }
    result.push(tab);
  }
  return result;
}

function sanitizeActions(raw: unknown): PluginHeaderAction[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const result: PluginHeaderAction[] = [];
  for (const item of raw.slice(0, MAX_HEADER_ACTIONS)) {
    if (!item || typeof item !== "object") {
      continue;
    }
    const candidate = item as Record<string, unknown>;
    const id = sanitizeText(candidate.id, 64);
    const label = sanitizeText(candidate.label, 40);
    if (!id || !label) {
      continue;
    }
    const action: PluginHeaderAction = { id, label };
    const icon = sanitizeText(candidate.icon, 48);
    if (icon) {
      action.icon = icon;
    }
    result.push(action);
  }
  return result;
}

function createEmptyPluginHeader(): PluginHeaderState {
  return {
    active: false,
    title: "",
    tabs: [],
    activeTab: "",
    actions: [],
  };
}

function createEmptyPresence(): ShellPresenceState {
  return {
    active: false,
    text: "",
    tone: "idle",
    route: "/companion",
  };
}

export const useShellBusStore = defineStore("shellBus", {
  state: () => ({
    pluginHeader: createEmptyPluginHeader() as PluginHeaderState,
    presence: createEmptyPresence() as ShellPresenceState,
    consoleDrawerOpen: false,
    commandPaletteOpen: false,
    companionDrawerOpen: false,
    routeReinvokeSeq: 0,
    pulse: {
      ok: null,
      label: "待检测",
      latencyMs: null,
      cacheHitPct: null,
      warnCount: 0,
    } as ShellPulseState,
  }),

  actions: {
    setPluginHeader(
      payload: PluginHeaderPayload,
      dispatcher?: HeaderCommandDispatcher | null,
    ) {
      if (!payload || typeof payload !== "object" || payload.active === false) {
        this.clearPluginHeader();
        return;
      }

      const tabs = sanitizeTabs(payload.tabs);
      const actions = sanitizeActions(payload.actions);
      const title = sanitizeText(payload.title, 48);
      const requestedTab = sanitizeText(payload.activeTab, 64);
      const activeTab =
        requestedTab && tabs.some((tab) => tab.id === requestedTab)
          ? requestedTab
          : tabs[0]?.id || "";

      if (dispatcher !== undefined) {
        headerDispatcher = typeof dispatcher === "function" ? dispatcher : null;
      }

      const hasContent =
        Boolean(title) || tabs.length > 0 || actions.length > 0;
      this.pluginHeader = {
        active: payload.active ?? hasContent,
        title,
        tabs,
        activeTab,
        actions,
      };
    },

    clearPluginHeader() {
      headerDispatcher = null;
      this.pluginHeader = createEmptyPluginHeader();
    },

    dispatchHeaderCommand(kind: HeaderCommandKind, id: string) {
      const commandId = sanitizeText(id, 64);
      if (!commandId) {
        return;
      }
      if (
        kind === "tab" &&
        this.pluginHeader.tabs.some((tab) => tab.id === commandId)
      ) {
        this.pluginHeader.activeTab = commandId;
      }
      if (headerDispatcher) {
        headerDispatcher(kind, commandId);
      }
    },

    setPresence(payload: ShellPresencePayload) {
      if (!payload || typeof payload !== "object" || payload.active === false) {
        this.clearPresence();
        return;
      }
      const text = sanitizeText(payload.text, MAX_TEXT_LENGTH);
      if (!text) {
        this.clearPresence();
        return;
      }
      const tone: PresenceTone =
        payload.tone === "ok" ||
        payload.tone === "warn" ||
        payload.tone === "idle"
          ? payload.tone
          : "idle";
      this.presence = {
        active: true,
        text,
        tone,
        route: sanitizeSafeRoute(payload.route, "/companion"),
      };
    },

    clearPresence() {
      this.presence = createEmptyPresence();
    },

    toggleConsoleDrawer(force?: boolean) {
      this.consoleDrawerOpen =
        typeof force === "boolean" ? force : !this.consoleDrawerOpen;
    },

    toggleCommandPalette(force?: boolean) {
      this.commandPaletteOpen =
        typeof force === "boolean" ? force : !this.commandPaletteOpen;
    },

    toggleCompanionDrawer(force?: boolean) {
      this.companionDrawerOpen =
        typeof force === "boolean" ? force : !this.companionDrawerOpen;
    },

    bumpRouteReinvoke() {
      this.routeReinvokeSeq += 1;
    },

    updatePulse(partial: Partial<ShellPulseState>) {
      if (!partial || typeof partial !== "object") {
        return;
      }
      this.pulse = {
        ok: partial.ok === null || typeof partial.ok === "boolean" ? partial.ok : this.pulse.ok,
        label:
          typeof partial.label === "string"
            ? sanitizeText(partial.label, 64)
            : this.pulse.label,
        latencyMs:
          partial.latencyMs === null ||
          (typeof partial.latencyMs === "number" &&
            Number.isFinite(partial.latencyMs))
            ? partial.latencyMs
            : this.pulse.latencyMs,
        cacheHitPct:
          partial.cacheHitPct === null ||
          (typeof partial.cacheHitPct === "number" &&
            Number.isFinite(partial.cacheHitPct))
            ? partial.cacheHitPct
            : this.pulse.cacheHitPct,
        warnCount:
          typeof partial.warnCount === "number" &&
          Number.isFinite(partial.warnCount) &&
          partial.warnCount >= 0
            ? Math.floor(partial.warnCount)
            : this.pulse.warnCount,
      };
    },
  },
});
