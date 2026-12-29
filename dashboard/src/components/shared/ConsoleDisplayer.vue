<script setup>
import { logApi, pluginApi } from "@/api/v1";
import { useModuleI18n } from "@/i18n/composables";
import { normalizeTextInput } from "@/utils/inputValue";
import { subscribeLiveLogStream } from "@/utils/liveLogHub";
import { EventSourcePolyfill } from "event-source-polyfill";

const { tm } = useModuleI18n("features/console");
</script>

<template>
  <div
    ref="consoleRoot"
    :id="workspaceMode ? 'console-wrapper' : undefined"
    class="console-displayer-wrapper"
    :class="{ 'console-displayer-wrapper--workspace': workspaceMode, 'console-expanded': isFullscreen }"
  >
    <div class="filter-controls mb-2" v-if="showLevelBtns || showSearch">
      <v-chip-group
        v-if="showLevelBtns && !workspaceMode"
        v-model="selectedLevels"
        class="log-level-filters"
        column
        multiple
      >
        <v-chip
          v-for="level in logLevels"
          :key="level"
          :color="getLevelColor(level)"
          filter
          variant="flat"
          size="small"
          :text-color="
            level === 'DEBUG' || level === 'INFO' ? 'black' : 'white'
          "
          class="font-weight-medium log-level-chip"
        >
          {{ level }}
        </v-chip>
      </v-chip-group>
      <v-btn
        v-if="workspaceMode"
        class="filter-toggle-btn"
        size="small"
        :variant="filtersOpen || hasActiveFilters ? 'tonal' : 'text'"
        :aria-expanded="filtersOpen"
        @click="filtersOpen = !filtersOpen"
      >
        <v-icon icon="mdi-filter-variant" size="17" />
        <span>{{ tm("filters.button") }}</span>
        <span v-if="hasActiveFilters" class="filter-status-dot" />
      </v-btn>
      <v-text-field
        v-if="showSearch"
        :model-value="searchInput"
        @update:model-value="searchInput = normalizeTextInput($event)"
        class="log-search-field"
        density="compact"
        variant="solo-filled"
        flat
        hide-details
        single-line
        clearable
        prepend-inner-icon="mdi-magnify"
        :aria-label="tm('search.label')"
        :placeholder="tm('search.placeholder')"
      ></v-text-field>
      <v-spacer></v-spacer>
      <slot name="header-actions"></slot>
      <v-btn
        :icon="isFullscreen ? 'mdi-fullscreen-exit' : 'mdi-fullscreen'"
        variant="text"
        density="compact"
        class="me-4 fullscreen-btn"
        :aria-pressed="isFullscreen"
        :aria-label="tm(isFullscreen ? 'exitFullscreen' : 'enterFullscreen')"
        :title="tm(isFullscreen ? 'exitFullscreen' : 'enterFullscreen')"
        @click="toggleFullscreen"
      ></v-btn>
    </div>

    <div class="console-body">
      <Transition name="console-filter">
<aside v-if="workspaceMode && filtersOpen" class="console-filter-panel">
        <div class="console-filter-heading">
          <span>{{ tm("filters.title") }}</span>
          <v-btn
            v-if="hasActiveFilters"
            size="small"
            variant="text"
            :aria-label="tm('filters.reset')"
            @click="resetFilters"
          >
            {{ tm("filters.reset") }}
          </v-btn>
        </div>

        <div class="console-filter-block console-filter-block--first">
          <div class="console-filter-label">{{ tm("filters.level") }}</div>
          <label
            v-for="(level, index) in logLevels"
            :key="level"
            class="console-filter-option"
          >
            <v-checkbox-btn
              v-model="selectedLevels"
              :value="index"
              density="compact"
              hide-details
            />
            <span
              class="level-indicator"
              :style="{ backgroundColor: getLevelIndicatorColor(level) }"
            />
            <span>{{ level }}</span>
          </label>
        </div>

        <div class="console-filter-block">
          <div class="console-filter-label">{{ tm("filters.source") }}</div>
          <v-radio-group
            v-model="selectedSource"
            hide-details
            density="compact"
          >
            <v-radio :label="tm('filters.allSources')" value="all" />
            <v-radio :label="tm('filters.core')" value="core" />
            <v-radio :label="tm('filters.plugins')" value="plugin" />
          </v-radio-group>
        </div>

        <div class="console-filter-block">
          <div class="console-filter-label">{{ tm("filters.plugin") }}</div>
          <v-select
            :menu-props="{ attach: isFullscreen ? $refs.consoleRoot : undefined }"
            v-model="selectedPlugin"
            :items="pluginOptions"
            density="compact"
            variant="solo-filled"
            flat
            hide-details
            clearable
            item-title="title"
            item-value="value"
            :disabled="selectedSource === 'core' || pluginOptions.length === 0"
            :placeholder="tm('filters.pluginsInLogs')"
          >
            <template #item="{ props: itemProps, item }">
              <v-list-item v-bind="itemProps" :subtitle="item.raw.subtitle" />
            </template>
          </v-select>
          <div class="console-filter-hint">
            {{ tm("filters.pluginsInLogsHint") }}
          </div>
        </div>

        <div class="console-filter-block">
          <div class="console-filter-label">{{ tm("filters.platform") }}</div>
          <v-select
            :menu-props="{ attach: isFullscreen ? $refs.consoleRoot : undefined }"
            v-model="selectedPlatform"
            :items="platformOptions"
            density="compact"
            variant="solo-filled"
            flat
            hide-details
            clearable
            item-title="title"
            item-value="value"
            :placeholder="tm('filters.allPlatforms')"
          />
        </div>

        <div class="console-filter-block console-filter-block--last">
          <v-switch
            :model-value="hideUserChat"
            :label="tm('hideUserChat.label')"
            hide-details
            density="compact"
            inset
            color="primary"
            @update:model-value="$emit('update:hideUserChat', $event)"
          />
        </div>
      </aside>
</Transition>

      <div
        ref="term"
        tabindex="0"
        role="region"
        :aria-label="tm('title')"
        class="console-term"
        :style="{ '--console-log-font-size': `${fontSize}px` }"
      ></div>
    </div>
  </div>
</template>

<script>
import { markRaw } from "vue";
import { getToken as getAuthToken } from "@/api/http";
import { observeSession } from "@/utils/sessionBoundary";
import { useModuleI18n as useConsoleI18n } from "@/i18n/composables";

const { tm: translateConsole } = useConsoleI18n("features/console");

export default {
  name: "ConsoleDisplayer",
  emits: ["update:hideUserChat"],
  data() {
    return {
      isFullscreen: false,
      nativeActive: false,
      fullscreenAttempt: 0,
      filtersOpen: false,
      logColorAnsiMap: {
        "\u001b[1;34m": "color: #6cb6d9; font-weight: bold;",
        "\u001b[1;36m": "color: #72c4cc; font-weight: bold;",
        "\u001b[1;33m": "color: #d4b95e; font-weight: bold;",
        "\u001b[31m": "color: #d46a6a;",
        "\u001b[1;31m": "color: #e06060; font-weight: bold;",
        "\u001b[0m": "color: inherit; font-weight: normal;",
        "\u001b[32m": "color: #6cc070;",
        default: "color: #c8c8c8;",
      },
      logLevels: ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
      selectedLevels: [0, 1, 2, 3, 4],
      levelColors: {
        DEBUG: "grey",
        INFO: "blue-lighten-3",
        WARNING: "amber",
        ERROR: "red",
        CRITICAL: "purple",
      },
      localLogCache: [],
      logKeys: markRaw(new Map()),
      logBatch: markRaw({ rows: [], frame: 0, timer: 0 }),
      maxLogCacheLength: 1000,
      nextLogId: 1,
      pluginDisplayNames: {},
      selectedSource: "all",
      selectedPlugin: null,
      selectedPlatform: null,
      searchInput: "",
      // Trimmed keyword; an empty string disables filtering.
      searchKeyword: "",
      searchTimer: null,
      eventSource: null,
      isUnmounted: false,
      streamEpoch: 0,
      renderEpoch: 0,
      renderFrame: 0,
      sessionObserver: null,
      sessionEnded: false,
      retryTimer: null,
      retryAttempts: 0,
      maxRetryAttempts: 10,
      baseRetryDelay: 1000,
      lastEventId: null,
      serverLogEpoch: null,
      initialHistoryLoaded: false,
      initialHistoryInFlight: false,
      pendingLiveDuringHistory: markRaw([]),
    };
  },
  computed: {
    hasActiveFilters() {
      return (
        this.selectedLevels.length !== this.logLevels.length ||
        this.selectedSource !== "all" ||
        Boolean(this.selectedPlugin) ||
        Boolean(this.selectedPlatform) ||
        this.hideUserChat
      );
    },
    pluginOptions() {
      const pluginNames = Array.from(
        new Set(
          this.localLogCache
            .map((log) => log.plugin_name)
            .filter((name) => typeof name === "string" && name.length > 0),
        ),
      );
      return pluginNames
        .map((value) => ({
          title: this.pluginDisplayNames[value] || value,
          subtitle: value,
          value,
        }))
        .sort(
          (a, b) =>
            a.title.localeCompare(b.title) || a.value.localeCompare(b.value),
        );
    },
    platformOptions() {
      const platforms = new Map();
      let hasUnscopedLogs = false;
      this.localLogCache.forEach((log) => {
        if (!log.platform_id) {
          hasUnscopedLogs = true;
          return;
        }
        const type = log.platform_type ? ` (${log.platform_type})` : "";
        platforms.set(log.platform_id, {
          title: `${log.platform_id}${type}`,
          value: log.platform_id,
        });
      });
      const options = Array.from(platforms.values()).sort((a, b) =>
        a.title.localeCompare(b.title),
      );
      if (hasUnscopedLogs) {
        options.unshift({
          title: translateConsole("filters.unscopedPlatform"),
          value: "__unscoped__",
        });
      }
      return options;
    },
  },
  props: {
    active: { type: Boolean, default: true },
    historyNum: {
      type: String,
      default: "-1",
    },
    showLevelBtns: {
      type: Boolean,
      default: true,
    },
    hideUserChat: {
      type: Boolean,
      default: false,
    },
    showSearch: {
      type: Boolean,
      default: false,
    },
    fontSize: {
      type: Number,
      default: 12,
    },
    workspaceMode: {
      type: Boolean,
      default: false,
    },
  },
  watch: {
    active() {
      void this.syncStream();
    },
    selectedLevels: {
      handler() {
        this.refreshDisplay();
      },
      deep: true,
    },
    hideUserChat() {
      this.refreshDisplay();
    },
    selectedSource(value) {
      if (value === "core") {
        this.selectedPlugin = null;
      }
      this.refreshDisplay();
    },
    selectedPlugin() {
      this.refreshDisplay();
    },
    selectedPlatform() {
      this.refreshDisplay();
    },
    searchInput: {
      handler(value) {
        if (this.searchTimer) {
          clearTimeout(this.searchTimer);
        }
        this.searchTimer = setTimeout(() => {
          this.searchTimer = null;
          const keyword = (value || "").trim();
          if (keyword === this.searchKeyword) {
            return;
          }
          this.searchKeyword = keyword;
          this.refreshDisplay();
        }, 250);
      },
    },
  },
  async mounted() {
    document.addEventListener("fullscreenchange", this.handleFullscreenChange);
    window.addEventListener("keydown", this.handleConsoleEscape);
    document.addEventListener("visibilitychange", this.syncStream);
    this.sessionObserver = markRaw(observeSession((authenticated) => {
      this.selectedSource = "all";
      this.selectedPlugin = this.selectedPlatform = null;
      this.searchInput = this.searchKeyword = "";
      this.sessionEnded = !authenticated;
      void this.syncStream();
    }));
    await this.syncStream();
  },
  beforeUnmount() {
    // Pending initialization and reconnect requests may finish after teardown.
    this.isUnmounted = true;
    this.fullscreenAttempt++;
    window.removeEventListener("keydown", this.handleConsoleEscape);
    document.removeEventListener("visibilitychange", this.syncStream);
    this.sessionObserver?.dispose();
    this.stopStream();
    document.removeEventListener(
      "fullscreenchange",
      this.handleFullscreenChange,
    );
    if (this.searchTimer) {
      clearTimeout(this.searchTimer);
      this.searchTimer = null;
    }
    this.retryAttempts = 0;
  },
  methods: {
    stopStream() {
      this.streamEpoch++;
      this.renderEpoch++;
      if (this.renderFrame) {
        cancelAnimationFrame(this.renderFrame);
        this.renderFrame = 0;
      }
      const source = this.eventSource;
      this.eventSource = null;
      source?.close();
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
      this.retryAttempts = 0;
      cancelAnimationFrame(this.logBatch.frame);
      clearTimeout(this.logBatch.timer);
      this.logBatch.frame = this.logBatch.timer = 0;
      this.logBatch.rows.length = 0;
      this.lastEventId = null;
      this.serverLogEpoch = null;
      this.initialHistoryLoaded = false;
      this.initialHistoryInFlight = false;
      this.pendingLiveDuringHistory.length = 0;
      this.localLogCache = [];
      this.logKeys.clear();
      this.pluginDisplayNames = {};
      this.$refs.term?.replaceChildren();
    },
    async syncStream() {
      if (this.sessionObserver?.check() === false) return;
      this.stopStream();
      const epoch = this.streamEpoch;
      if (this.isUnmounted || this.sessionEnded || !this.active || document.hidden) return;
      // Connect SSE FIRST while buffering incoming live events during initial
      // history fetch so zero events between history snapshot and SSE open are lost.
      this.initialHistoryLoaded = false;
      this.initialHistoryInFlight = true;
      this.connectSSE();
      // Fetch plugin display names in parallel without delaying SSE open or history display.
      if (this.workspaceMode) {
        void this.fetchPluginDisplayNames();
      }
      const historyResult = await this.fetchLogHistory({ isInitial: true });
      if (epoch !== this.streamEpoch) return;
      this.initialHistoryLoaded = historyResult !== false;
    },
    connectSSE() {
      if (this.isUnmounted) return;
      if (this.eventSource) {
        this.eventSource.close();
        this.eventSource = null;
      }

      const extractEpoch = (payload, eventLastEventId) => {
        if (
          payload &&
          payload.epoch !== undefined &&
          payload.epoch !== null &&
          String(payload.epoch).trim() !== ""
        ) {
          return String(payload.epoch).trim();
        }
        if (typeof eventLastEventId === "string" && eventLastEventId.includes(":")) {
          const prefix = eventLastEventId.slice(0, eventLastEventId.indexOf(":")).trim();
          if (prefix) return prefix;
        }
        return null;
      };

      const epoch = this.streamEpoch;
      const handleIncomingEvent = (event) => {
        try {
          const payload = JSON.parse(event.data);
          if (this.isUnmounted) return;
          const incomingEpoch =
            event.serverEpoch ?? extractEpoch(payload, event.lastEventId);
          if (incomingEpoch !== null) {
            if (payload && (payload.epoch === undefined || payload.epoch === null)) {
              payload.epoch = incomingEpoch;
            }
            if (
              event.epochChanged ||
              (this.serverLogEpoch !== null &&
                this.serverLogEpoch !== incomingEpoch)
            ) {
              // Flush any queued rows from the previous epoch before resetting dedup
              // so mixed-epoch batches never flip serverLogEpoch backwards or wipe lastEventId.
              if (this.logBatch.rows.length > 0 && !this.initialHistoryInFlight) {
                cancelAnimationFrame(this.logBatch.frame);
                clearTimeout(this.logBatch.timer);
                this.logBatch.frame = this.logBatch.timer = 0;
                this.processNewLogs(this.logBatch.rows.splice(0));
              }
              this.resetDedupForEpoch(incomingEpoch, event.lastEventId || null);
            } else if (this.serverLogEpoch === null) {
              this.serverLogEpoch = incomingEpoch;
            }
          }
          if (event.lastEventId) {
            this.lastEventId = event.lastEventId;
          }

          if (this.initialHistoryInFlight) {
            this.pendingLiveDuringHistory.push(payload);
            return;
          }
          const batch = this.logBatch;
          batch.rows.push(payload);
          if (!batch.frame) {
            const flush = () => {
              if (epoch !== this.streamEpoch) return;
              cancelAnimationFrame(batch.frame);
              clearTimeout(batch.timer);
              batch.frame = batch.timer = 0;
              if (!this.isUnmounted) this.processNewLogs(batch.rows.splice(0));
            };
            batch.frame = requestAnimationFrame(flush);
            batch.timer = setTimeout(flush, 100);
          }
        } catch (e) {
          console.error("解析日志失败:", e);
        }
      };

      // Use the ref-counted shared live log SSE hub within the authenticated session.
      if (typeof subscribeLiveLogStream === "function") {
        let subscription = null;
        const isCurrent = () =>
          epoch === this.streamEpoch &&
          subscription !== null &&
          subscription === this.eventSource;
        subscription = markRaw(
          subscribeLiveLogStream(logApi.liveUrl(), {
            onOpen: (meta) => {
              if (!isCurrent()) return;
              this.retryAttempts = 0;
              if (meta?.lastEventId) {
                this.lastEventId = meta.lastEventId;
              }
              const shouldBackfill =
                Boolean(meta?.reconnected) ||
                (!this.initialHistoryLoaded &&
                  !this.initialHistoryInFlight &&
                  !this.lastEventId);
              if (shouldBackfill) {
                void this.fetchLogHistory();
              }
            },
            onMessage: (event) => {
              if (!isCurrent()) return;
              handleIncomingEvent(event);
            },
            onError: (err) => {
              if (!isCurrent()) return;
              if (err?.status === 401) {
                console.error("鉴权失败 (401)，可能是 Token 过期了。");
              } else {
                console.warn("日志流连接错误:", err);
              }
            },
          }),
        );
        this.eventSource = subscription;
        return;
      }

      console.log(`正在连接日志流... (尝试次数: ${this.retryAttempts})`);

      let token = null;
      try {
        token =
          typeof getAuthToken === "function"
            ? getAuthToken()
            : localStorage.getItem("token");
      } catch {
        token = null;
      }

      this.eventSource = markRaw(new EventSourcePolyfill(logApi.liveUrl(), {
        headers: {
          Authorization: token ? `Bearer ${token}` : "",
        },
        heartbeatTimeout: 300000,
        withCredentials: true,
      }));
      const source = this.eventSource;
      const current = () => epoch === this.streamEpoch && source === this.eventSource;

      this.eventSource.onopen = () => {
        if (!current()) return;
        console.log("日志流连接成功！");
        this.retryAttempts = 0;

        if (
          !this.initialHistoryLoaded &&
          !this.initialHistoryInFlight &&
          !this.lastEventId
        ) {
          void this.fetchLogHistory();
        }
      };

      this.eventSource.onmessage = (event) => {
        if (!current()) return;
        handleIncomingEvent(event);
      };

      this.eventSource.onerror = (err) => {
        if (!current()) return;
        if (err.status === 401) {
          console.error("鉴权失败 (401)，可能是 Token 过期了。");
        } else {
          console.warn("日志流连接错误:", err);
        }

        if (this.eventSource) {
          this.eventSource.close();
          this.eventSource = null;
        }

        if (this.retryAttempts >= this.maxRetryAttempts) {
          console.error("❌ 已达到最大重试次数，停止重连。请刷新页面重试。");
          return;
        }

        const delay = Math.min(
          this.baseRetryDelay * Math.pow(2, this.retryAttempts),
          30000,
        );

        console.log(
          `⏳ ${delay}ms 后尝试第 ${this.retryAttempts + 1} 次重连...`,
        );

        if (this.retryTimer) {
          clearTimeout(this.retryTimer);
          this.retryTimer = null;
        }

        this.retryTimer = setTimeout(async () => {
          if (epoch !== this.streamEpoch) return;
          this.retryAttempts++;

          if (!this.lastEventId) {
            await this.fetchLogHistory();
          }

          if (epoch === this.streamEpoch) this.connectSSE();
        }, delay);
      };
    },

    resetDedupForEpoch(nextEpoch, nextLastEventId = null) {
      this.serverLogEpoch = nextEpoch;
      this.lastEventId = nextLastEventId;
      this.logKeys.clear();
      // Archive retained pre-restart rows under non-colliding keys so post-restart
      // dedup never drops new logs while refreshDisplay() ring-buffer checks keep
      // pre-restart rows visible until actually evicted.
      for (const row of this.localLogCache) {
        if (!row) continue;
        const archivedKey = `archived:${row._renderId}`;
        row._cacheKey = archivedKey;
        this.logKeys.set(archivedKey, row);
      }
    },

    processNewLogs(newLogs) {
      if (this.isUnmounted || !newLogs?.length) return;
      const keys = this.logKeys;
      const previous = this.localLogCache;
      let epochResetThisBatch = false;
      const incoming = [];
      const batchTupleCounts = new Map();
      for (const log of newLogs) {
        const logEpoch =
          log &&
          log.epoch !== undefined &&
          log.epoch !== null &&
          String(log.epoch).trim() !== ""
            ? String(log.epoch).trim()
            : null;
        if (logEpoch !== null) {
          if (this.serverLogEpoch !== null && this.serverLogEpoch !== logEpoch) {
            const keepLastEventId =
              typeof this.lastEventId === "string" &&
              this.lastEventId.startsWith(`${logEpoch}:`)
                ? this.lastEventId
                : null;
            this.resetDedupForEpoch(logEpoch, keepLastEventId);
            batchTupleCounts.clear();
            epochResetThisBatch = true;
          } else if (this.serverLogEpoch === null) {
            this.serverLogEpoch = logEpoch;
          }
        }
        const prevOldestEpoch =
          previous.length > 0 &&
          previous[0].epoch !== undefined &&
          previous[0].epoch !== null &&
          String(previous[0].epoch).trim() !== ""
            ? String(previous[0].epoch).trim()
            : null;
        const cutoff =
          !epochResetThisBatch &&
          previous.length === this.maxLogCacheLength &&
          (logEpoch === null || prevOldestEpoch === null || prevOldestEpoch === logEpoch)
            ? previous[0].time
            : -Infinity;
        if (log.time < cutoff) continue;
        const explicitId = log.id ?? log.seq;
        let key;
        if (explicitId !== undefined && explicitId !== null && explicitId !== "") {
          key = logEpoch !== null ? `id:${logEpoch}:${explicitId}` : `id:${explicitId}`;
        } else {
          const baseTuple = `${logEpoch ?? ""}\u0000${log.time ?? ""}\u0000${log.level ?? ""}\u0000${log.data ?? ""}`;
          const occIndex = batchTupleCounts.get(baseTuple) || 0;
          batchTupleCounts.set(baseTuple, occIndex + 1);
          key = `t:${baseTuple}\u0000${occIndex}`;
        }
        if (keys.has(key)) continue;
        const row = markRaw({ ...log, _renderId: this.nextLogId++, _cacheKey: key });
        keys.set(key, row);
        incoming.push(row);
      }
      if (!incoming.length) return;
      const ordered = incoming.every((row, index) =>
        row.time >= (index ? incoming[index - 1].time : previous.at(-1)?.time ?? -Infinity)
      );
      const rows = previous.concat(incoming);
      if (!ordered) {
        rows.sort((a, b) => (a.time - b.time) || (a._renderId - b._renderId));
      }
      const removed = rows.splice(0, Math.max(0, rows.length - this.maxLogCacheLength));
      for (const row of removed) keys.delete(row._cacheKey);
      this.localLogCache = rows;
      const term = this.$refs.term;
      if (!term) return;
      if (!ordered) {
        this.refreshDisplay();
        return;
      }
      const follow = term.scrollHeight - term.scrollTop - term.clientHeight <= 24;
      if (removed.length) {
        const expired = new Set(removed.map(row => row._renderId));
        while (term.firstElementChild) {
          const block = term.firstElementChild;
          const first = block.firstElementChild?.matches("[data-log-id]") ? block.firstElementChild : block;
          if (!expired.has(Number(first.dataset.logId))) break;
          first.remove();
          if (block !== first && !block.childElementCount) block.remove();
        }
      }
      const fragment = document.createDocumentFragment();
      for (const row of incoming) {
        if (keys.has(row._cacheKey) && this.isLogVisible(row)) fragment.appendChild(this.buildLogElement(row));
      }
      if (fragment.childNodes.length) {
        this.appendLogBatch(term, fragment);
        if (follow) term.scrollTop = term.scrollHeight;
      }
    },

    async fetchLogHistory({ isInitial = false } = {}) {
      const epoch = this.streamEpoch;
      this.initialHistoryInFlight = true;
      try {
        const res = await logApi.history();
        if (epoch !== this.streamEpoch) return false;
        const logs = res.data?.data?.logs || [];
        if (logs.length > 0) {
          this.processNewLogs(logs);
        }
        if (isInitial) {
          this.initialHistoryLoaded = true;
        }
        return true;
      } catch (err) {
        console.error("Failed to fetch log history:", err);
        return false;
      } finally {
        if (epoch === this.streamEpoch) {
          this.initialHistoryInFlight = false;
          if (this.pendingLiveDuringHistory.length) {
            const buffered = this.pendingLiveDuringHistory.splice(0);
            this.processNewLogs(buffered);
          }
        }
      }
    },

    async fetchPluginDisplayNames() {
      const epoch = this.streamEpoch;
      try {
        const res = await pluginApi.list();
        if (epoch !== this.streamEpoch) return;
        const displayNames = {};
        for (const plugin of res.data?.data || []) {
          const name = String(plugin?.name || "").trim();
          const displayName = String(plugin?.display_name || "").trim();
          if (name && displayName) {
            displayNames[name] = displayName;
          }
        }
        this.pluginDisplayNames = displayNames;
      } catch (err) {
        console.warn("Failed to load plugin display names:", err);
      }
    },

    getLevelColor(level) {
      return this.levelColors[level] || "grey";
    },

    getLevelIndicatorColor(level) {
      const colors = {
        DEBUG: "#9aa0a6",
        INFO: "#67b7dc",
        WARNING: "#d4ad45",
        ERROR: "#df6262",
        CRITICAL: "#bb68d5",
      };
      return colors[level] || "#9aa0a6";
    },

    resetFilters() {
      this.selectedLevels = this.logLevels.map((_, index) => index);
      this.selectedSource = "all";
      this.selectedPlugin = null;
      this.selectedPlatform = null;
      this.$emit("update:hideUserChat", false);
    },

    isLevelSelected(level) {
      for (let i = 0; i < this.selectedLevels.length; ++i) {
        let level_ = this.logLevels[this.selectedLevels[i]];
        if (level_ === level) {
          return true;
        }
      }
      return false;
    },

    isHiddenByCategory(log) {
      return this.hideUserChat && log && log.category === "user_chat";
    },

    matchesSource(log) {
      if (this.selectedSource === "all") {
        return true;
      }
      return (log.source || "core") === this.selectedSource;
    },

    matchesPlugin(log) {
      return !this.selectedPlugin || log.plugin_name === this.selectedPlugin;
    },

    matchesPlatform(log) {
      if (!this.selectedPlatform) {
        return true;
      }
      if (this.selectedPlatform === "__unscoped__") {
        return !log.platform_id;
      }
      return log.platform_id === this.selectedPlatform;
    },

    isLogVisible(log) {
      return (
        this.isLevelSelected(log.level) &&
        !this.isHiddenByCategory(log) &&
        this.matchesSource(log) &&
        this.matchesPlugin(log) &&
        this.matchesPlatform(log) &&
        this.matchesKeyword(log)
      );
    },

    matchesKeyword(log) {
      if (!this.searchKeyword) {
        return true;
      }
      const text = (log.data || "")
        .replace(/\u001b\[[0-9;]*m/g, "")
        .toLowerCase();
      return text.includes(this.searchKeyword.toLowerCase());
    },

    // Appends `text` to `element`, wrapping keyword matches in a highlight span.
    appendHighlightedText(element, text) {
      const keyword = this.searchKeyword;
      if (!keyword || !text) {
        element.textContent = text || "";
        return;
      }

      // Strip ANSI escape sequences first so highlight offsets line up with
      // the same stripped text used by `matchesKeyword`, and so no control
      // codes are rendered.
      const cleanText = text.replace(/\u001b\[[0-9;]*m/g, "");
      const lowerText = cleanText.toLowerCase();
      const lowerKeyword = keyword.toLowerCase();
      let cursor = 0;
      let index = lowerText.indexOf(lowerKeyword);

      while (index !== -1) {
        if (index > cursor) {
          element.appendChild(
            document.createTextNode(cleanText.slice(cursor, index)),
          );
        }
        const highlight = document.createElement("span");
        highlight.className = "console-log-highlight";
        highlight.textContent = cleanText.slice(index, index + keyword.length);
        element.appendChild(highlight);
        cursor = index + keyword.length;
        index = lowerText.indexOf(lowerKeyword, cursor);
      }

      if (cursor < cleanText.length) {
        element.appendChild(document.createTextNode(cleanText.slice(cursor)));
      }
    },

    refreshDisplay() {
      const termElement = this.$refs.term;
      if (!termElement) return;

      const renderEpoch = ++this.renderEpoch;
      if (this.renderFrame) {
        cancelAnimationFrame(this.renderFrame);
        this.renderFrame = 0;
      }

      const shouldStickToBottom =
        termElement.scrollHeight -
          termElement.scrollTop -
          termElement.clientHeight <=
        24;
      const previousScrollTop = termElement.scrollTop;
      termElement.replaceChildren();
      if (!this.localLogCache || this.localLogCache.length === 0) return;

      const visibleRows = [];
      for (const logItem of this.localLogCache) {
        if (this.isLogVisible(logItem)) visibleRows.push(logItem);
      }
      if (!visibleRows.length) return;

      const WINDOW_SIZE = 260;
      const startIndex = Math.max(0, visibleRows.length - WINDOW_SIZE);
      const initialFragment = document.createDocumentFragment();
      for (let i = startIndex; i < visibleRows.length; i += 1) {
        initialFragment.appendChild(this.buildLogElement(visibleRows[i]));
      }
      this.appendLogBatch(termElement, initialFragment);
      if (shouldStickToBottom) {
        termElement.scrollTop = termElement.scrollHeight;
      } else {
        termElement.scrollTop = previousScrollTop;
      }

      // Stream any older matching rows above the initial window in bounded rAF slices
      // so filter/search changes never block the main thread with 1000 synchronous DOM nodes.
      if (startIndex > 0) {
        if (typeof requestAnimationFrame === "function") {
          let cursor = startIndex;
          const prependSlice = () => {
            this.renderFrame = 0;
            if (this.isUnmounted || renderEpoch !== this.renderEpoch || !termElement.isConnected) {
              return;
            }
            const sliceStart = Math.max(0, cursor - WINDOW_SIZE);
            const olderFragment = document.createDocumentFragment();
            for (let i = sliceStart; i < cursor; i += 1) {
              const row = visibleRows[i];
              // Skip rows evicted from the ring buffer while chunked prepending was in flight.
              if (row._cacheKey && !this.logKeys.has(row._cacheKey)) continue;
              olderFragment.appendChild(this.buildLogElement(row));
            }
            if (olderFragment.childNodes.length) {
              const beforeHeight = termElement.scrollHeight;
              const wasAtBottom =
                termElement.scrollHeight -
                  termElement.scrollTop -
                  termElement.clientHeight <=
                24;
              const wrapper = document.createElement("div");
              wrapper.appendChild(olderFragment);
              termElement.insertBefore(wrapper, termElement.firstChild);
              if (wasAtBottom) {
                termElement.scrollTop = termElement.scrollHeight;
              } else {
                termElement.scrollTop += termElement.scrollHeight - beforeHeight;
              }
            }
            cursor = sliceStart;
            if (cursor > 0) {
              this.renderFrame = requestAnimationFrame(prependSlice);
            }
          };
          this.renderFrame = requestAnimationFrame(prependSlice);
        } else {
          const olderFragment = document.createDocumentFragment();
          for (let i = 0; i < startIndex; i += 1) {
            const row = visibleRows[i];
            if (row._cacheKey && !this.logKeys.has(row._cacheKey)) continue;
            olderFragment.appendChild(this.buildLogElement(row));
          }
          if (olderFragment.childNodes.length) {
            const wrapper = document.createElement("div");
            wrapper.appendChild(olderFragment);
            termElement.insertBefore(wrapper, termElement.firstChild);
            if (shouldStickToBottom) {
              termElement.scrollTop = termElement.scrollHeight;
            }
          }
        }
      }
    },

    setExpanded(expanded) {
      if (this.isFullscreen === expanded) return;
      const term = this.$refs.term;
      const atEnd = term.scrollHeight - term.scrollTop - term.clientHeight <= 24;
      const bounds = term.getBoundingClientRect();
      const anchor = !atEnd && document.elementFromPoint(
        bounds.left + bounds.width / 2, bounds.top + 20,
      )?.closest(".console-log-line");
      const offset = anchor && term.contains(anchor)
        ? anchor.getBoundingClientRect().top - bounds.top : null;
      this.isFullscreen = expanded;
      this.$nextTick(() => {
        if (!term.isConnected || this.isFullscreen !== expanded) return;
        if (atEnd) term.scrollTop = term.scrollHeight;
        else if (offset !== null && term.contains(anchor)) {
          term.scrollTop += anchor.getBoundingClientRect().top -
            term.getBoundingClientRect().top - offset;
        }
      });
    },

    async toggleFullscreen() {
      const root = this.$refs.consoleRoot;
      const attempt = ++this.fullscreenAttempt;
      if (this.isFullscreen) {
        if (document.fullscreenElement === root) {
          try {
            await document.exitFullscreen();
          } catch {
            if (document.fullscreenElement === root) return;
          }
        }
        if (!this.isUnmounted && attempt === this.fullscreenAttempt) this.setExpanded(false);
        return;
      }
      // A WebView can accept the request without resizing the host window.
      this.setExpanded(true);
      if (!document.fullscreenEnabled || !root.requestFullscreen || document.fullscreenElement) return;
      try {
        await root.requestFullscreen();
      } catch {
        // The in-window layout remains usable when the host denies fullscreen.
      }
    },

    handleConsoleEscape(event) {
      if (!this.isFullscreen || event.key !== "Escape" || event.defaultPrevented ||
          event.isComposing || event.repeat || document.fullscreenElement ||
          document.querySelector(".v-overlay--active:not(.v-tooltip)")) return;
      this.toggleFullscreen();
    },

    handleFullscreenChange() {
      if (document.fullscreenElement === this.$refs.consoleRoot) {
        this.nativeActive = true;
        if (!this.isFullscreen) document.exitFullscreen().catch(() => {});
      } else if (this.nativeActive) {
        this.nativeActive = false;
        this.setExpanded(false);
      }
    },

    appendLogContent(element, log) {
      const levelMatch = log.match(
        /\[(DEBG|INFO|WARN|ERRO|CRIT|DEBUG|WARNING|ERROR|CRITICAL)\]/,
      );
      if (!levelMatch) {
        this.appendHighlightedText(element, log);
        return;
      }

      const levelStart = levelMatch.index;
      const levelEnd = levelStart + levelMatch[0].length;
      const prefix = log.slice(0, levelStart).trimEnd();
      const message = log.slice(levelEnd).trimStart();

      const prefixSpan = document.createElement("span");
      prefixSpan.className = "console-log-prefix";
      this.appendHighlightedText(prefixSpan, prefix);

      const levelSpan = document.createElement("span");
      levelSpan.className = "console-log-level";
      this.appendHighlightedText(levelSpan, levelMatch[0]);

      const messageSpan = document.createElement("span");
      messageSpan.className = "console-log-message";
      this.appendHighlightedText(messageSpan, message);

      element.classList.add("console-log-line--structured");
      element.appendChild(prefixSpan);
      element.appendChild(levelSpan);
      element.appendChild(messageSpan);
    },

    appendLogBatch(term, fragment) {
      // Rows inserted together share one opacity timeline and identical timing.
      if (fragment.childElementCount === 1) {
        fragment.firstElementChild.classList.add("fade-in");
        term.appendChild(fragment);
      } else if (fragment.childElementCount) {
        const batch = document.createElement("div");
        batch.className = "fade-in";
        batch.appendChild(fragment);
        term.appendChild(batch);
      }
    },

    buildLogElement(logItem) {
      const span = document.createElement("pre");
      span.dataset.logId = String(logItem._renderId);
      let log = logItem.data || "";
      let style = this.logColorAnsiMap["default"];
      for (const key in this.logColorAnsiMap) {
        if (log.startsWith(key)) {
          style = this.logColorAnsiMap[key];
          log = log.replace(key, "").replace("\u001b[0m", "");
          break;
        }
      }

      span.style = style;
      span.classList.add("console-log-line");
      this.appendLogContent(span, log);
      return span;
    },
  },
};
</script>

<style scoped>
.console-displayer-wrapper {
  height: 100%;
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.console-displayer-wrapper--workspace {
  background: var(--console-workspace-card, var(--obs-surface, #FAF9F7));
  border: 1px solid var(--obs-edge, rgba(20, 22, 28, 0.095));
  border-radius: 14px;
  overflow: hidden;
  padding: 12px;
}

.console-displayer-wrapper.console-expanded {
  position: fixed !important;
  inset: 0 !important;
  z-index: 2050;
  width: 100% !important;
  height: 100dvh !important;
  max-width: none !important;
  border-radius: 0;
  box-sizing: border-box;
  background: rgb(var(--v-theme-surface));
  padding: 12px;
}

.console-displayer-wrapper:fullscreen {
  --v-theme-on-surface: 255, 255, 255;
  background-color: #1e1e1e;
  color: #fff;
  padding: 20px;
}

.console-displayer-wrapper:fullscreen :deep(.v-switch__track) {
  --v-theme-surface-variant: 163, 163, 163;
}

.console-displayer-wrapper:fullscreen .log-search-field :deep(.v-field) {
  --v-theme-surface: 36, 36, 36;
  --v-theme-surface-variant: 36, 36, 36;
  --v-theme-on-surface: 255, 255, 255;
}

.filter-controls {
  display: flex;
  align-items: center;
  flex-wrap: nowrap;
  gap: 8px;
  margin-bottom: 8px;
}

.log-search-field {
  flex: 1 1 360px;
  max-width: 520px;
  min-width: 160px;
}

.filter-toggle-btn {
  flex: 0 0 auto;
}

.filter-toggle-btn :deep(.v-btn__content) {
  gap: 5px;
}

.filter-status-dot {
  background: rgb(var(--v-theme-primary));
  border-radius: 50%;
  height: 6px;
  width: 6px;
}

.console-body {
  display: flex;
  flex: 1 1 auto;
  gap: 10px;
  min-height: 0;
  min-width: 0;
  overflow: hidden;
  position: relative;
}

.console-term {
  background-color: #0A0C12;
  border-radius: 12px;
  flex: 1 1 auto;
  min-height: 0;
  min-width: 0;
  overflow-x: auto;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-gutter: stable;
  --astrbot-scrollbar-thumb: rgba(200, 210, 255, 0.28);
  --astrbot-scrollbar-thumb-hover: rgba(200, 210, 255, 0.48);
  padding: 16px;
}

.console-term::-webkit-scrollbar {
  width: 10px;
  height: 10px;
}
.console-term::-webkit-scrollbar-track {
  background: rgba(255, 255, 255, 0.03) !important;
  margin-block: 10px;
  border-radius: 999px;
}
.console-term::-webkit-scrollbar-thumb {
  min-height: 36px;
  background-color: var(--astrbot-scrollbar-thumb) !important;
}
.console-term::-webkit-scrollbar-thumb:hover {
  background-color: var(--astrbot-scrollbar-thumb-hover) !important;
}
.console-term::-webkit-scrollbar-thumb:active {
  background-color: rgba(200, 210, 255, 0.62) !important;
}
@supports not selector(::-webkit-scrollbar) {
  .console-term { scrollbar-color: rgba(200, 210, 255, 0.32) transparent; }
}

.console-displayer-wrapper--workspace .filter-controls {
  flex: 0 0 auto;
  gap: 8px;
  margin-bottom: 10px !important;
  min-height: 42px;
  overflow-x: auto;
  padding: 0 2px;
  flex-wrap: wrap;
  scrollbar-width: thin;
}

.console-displayer-wrapper--workspace .filter-controls :deep(.console-header-actions) {
  flex-wrap: wrap;
  max-width: 100%;
  justify-content: flex-end;
}

.console-displayer-wrapper--workspace .filter-controls .fullscreen-btn {
  margin-inline: 0 !important;
}

.console-filter-panel {
  background: rgba(var(--v-theme-surface), 0.96);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.09);
  border-radius: 12px;
  flex: 0 0 238px;
  overflow-y: auto;
  padding: 14px;
  width: 238px;
}

@media (max-width: 900px) {
  .console-filter-panel {
    position: absolute;
    top: 0;
    left: 0;
    bottom: 0;
    z-index: 20;
    width: min(260px, 84%);
    backdrop-filter: saturate(140%) blur(12px);
    -webkit-backdrop-filter: saturate(140%) blur(12px);
    box-shadow: var(--obs-float, 0 12px 32px rgba(0, 0, 0, 0.34));
  }
}

.console-filter-heading {
  align-items: center;
  display: flex;
  font-size: 0.95rem;
  font-weight: 650;
  justify-content: space-between;
  min-height: 32px;
}

.console-filter-heading .v-btn {
  margin-inline-end: -8px;
}

.console-filter-block {
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  margin-top: 12px;
  padding-top: 12px;
}

.console-filter-block--first {
  margin-top: 8px;
}

.console-filter-block--last {
  padding-top: 8px;
}

.console-filter-label {
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.72rem;
  font-weight: 650;
  letter-spacing: 0.02em;
  margin-bottom: 5px;
}

.console-filter-hint {
  color: rgba(var(--v-theme-on-surface), 0.52);
  font-size: 0.68rem;
  line-height: 1.45;
  margin-top: 6px;
}

.console-filter-option {
  align-items: center;
  cursor: pointer;
  display: flex;
  font-size: 0.78rem;
  min-height: 30px;
}

.console-filter-option :deep(.v-selection-control) {
  min-height: 30px;
}

.level-indicator {
  border-radius: 50%;
  flex: 0 0 auto;
  height: 7px;
  margin: 0 8px 0 2px;
  width: 7px;
}

.console-filter-panel :deep(.v-radio-group .v-selection-control) {
  min-height: 30px;
}

.console-filter-panel :deep(.v-label) {
  font-size: 0.78rem;
  opacity: 0.88;
}

.console-filter-panel :deep(.v-field) {
  border-radius: 9px;
  font-size: 0.78rem;
}

.console-filter-panel :deep(.v-switch .v-selection-control) {
  min-height: 34px;
}

.console-displayer-wrapper--workspace .console-term {
  background: #0A0C12;
  border-radius: 12px;
  flex: 1 1 auto;
  height: auto;
  min-height: 0;
  padding: 14px;
}

.console-displayer-wrapper--workspace .fullscreen-btn {
  margin-inline-end: 0 !important;
}

.console-displayer-wrapper--workspace :deep(.console-log-line) {
  border-radius: 4px;
  line-height: 1.55;
  margin: 0;
  padding: 2px 5px;
}

.console-displayer-wrapper--workspace :deep(.console-log-line:hover) {
  background: rgba(255, 255, 255, 0.04);
}

.console-displayer-wrapper--workspace :deep(.console-log-level) {
  font-weight: 700;
}

.fullscreen-btn {
  color: rgba(var(--v-theme-on-surface), 0.7) !important;
}

.console-displayer-wrapper:fullscreen .fullscreen-btn {
  color: rgba(255, 255, 255, 0.7) !important;
}

.console-displayer-wrapper:fullscreen .console-filter-panel {
  --v-theme-on-surface: 255, 255, 255;
  --v-theme-surface: 38, 38, 38;
  background: #262626;
  border-color: rgba(255, 255, 255, 0.12);
}

:deep(.console-log-line) {
  display: block;
  margin: 0 0 2px;
  font-family: var(--obs-mono, SFMono-Regular, Menlo, Monaco, Consolas, var(--astrbot-font-cjk-mono), monospace);
  font-size: var(--console-log-font-size, 12px);
  white-space: pre-wrap;
  content-visibility: auto;
  contain-intrinsic-size: auto 22px;
}

:deep(.console-log-line--structured) {
  display: grid;
  grid-template-columns: max-content max-content minmax(0, 1fr);
  column-gap: 8px;
  align-items: start;
  white-space: normal;
}

:deep(.console-log-prefix),
:deep(.console-log-level),
:deep(.console-log-message) {
  min-width: 0;
  white-space: pre-wrap;
}

:deep(.console-log-level) {
  font-variant-numeric: tabular-nums;
}

:deep(.console-log-message) {
  overflow-wrap: anywhere;
}

:deep(.console-log-highlight) {
  background: rgba(240, 189, 110, 0.28);
  color: #F5E6C8;
  border-radius: 3px;
}

@media (max-width: 768px) {
  .console-displayer-wrapper--workspace {
    border-radius: 14px;
    padding: 10px;
  }

  .console-displayer-wrapper--workspace .filter-controls {
    gap: 6px;
    padding: 0;
  }

  .console-displayer-wrapper--workspace .log-search-field {
    flex: 1 1 220px;
    min-width: 150px;
  }

  .console-filter-panel {
    bottom: 0;
    box-shadow: 8px 0 24px rgba(0, 0, 0, 0.18);
    left: 0;
    max-width: 82%;
    position: absolute;
    top: 0;
    z-index: 3;
  }

  .console-displayer-wrapper--workspace .console-term {
    padding: 10px;
  }

  :deep(.console-log-line--structured) {
    grid-template-columns: 1fr;
  }
  :deep(.console-log-prefix:empty),
  :deep(.console-log-level:empty) {
    display: none;
  }
}

:deep(.fade-in) {
  animation: fadeIn 0.3s;
}

@keyframes fadeIn {
  from {
    opacity: 0;
  }

  to {
    opacity: 1;
  }
}
</style>

<style scoped>
@media (max-width: 740px) {
  .console-displayer-wrapper--workspace .filter-controls .log-search-field {
    flex: 1 1 140px;
    max-width: none;
  }
  .console-displayer-wrapper--workspace .filter-controls .v-spacer { display: none; }
  .console-displayer-wrapper--workspace .filter-controls :deep(.console-header-actions) {
    order: 1;
    flex: 1 0 100%;
    justify-content: space-between;
    column-gap: 4px;
  }
}
@media (max-width: 390px) {
  .console-displayer-wrapper--workspace .filter-controls :deep(.console-header-actions .v-btn) {
    padding-inline: 6px;
    font-size: .7rem;
  }
}

.console-filter-enter-active,.console-filter-leave-active {transition:opacity 150ms,transform 220ms var(--spring-smooth)}
.console-filter-enter-from,.console-filter-leave-to {opacity:0;transform:translateX(-16px)}
@media(min-width:901px) {
.console-filter-enter-active,.console-filter-leave-active {transition:opacity 150ms,transform 220ms var(--spring-smooth),flex-basis 220ms var(--spring-smooth);overflow:hidden}
.console-filter-enter-from,.console-filter-leave-to {flex-basis:0}
}
</style>
