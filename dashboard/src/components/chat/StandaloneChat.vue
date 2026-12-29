<template>
  <div class="standalone-chat" v-on="dragEvents">
    <transition name="drop-fade">
      <div v-if="isDragging" class="chat-drop-overlay">
        <div class="chat-drop-overlay-content">
          <v-icon size="48" color="primary">mdi-cloud-upload</v-icon>
          <span class="chat-drop-text">{{ tm("input.dropToUpload") }}</span>
        </div>
      </div>
    </transition>
    <section ref="messagesContainer" class="standalone-messages">
      <div v-if="initializing" class="standalone-state">
        <v-progress-circular indeterminate size="28" width="3" />
      </div>

      <div v-else-if="!activeMessages.length" class="standalone-state">
        <div class="welcome-title">{{ tm("welcome.title") }}</div>
      </div>

      <div v-else class="standalone-list-shell">
        <div
          v-if="visibleStartIndex > 0"
          class="earlier-messages-bar"
          role="region"
          :aria-label="tm('history.earlierHiddenCount', { count: visibleStartIndex })"
        >
          <button
            type="button"
            class="earlier-messages-btn"
            @click="expandEarlierStep"
          >
            <span>{{ tm("history.earlierHiddenCount", { count: visibleStartIndex }) }}</span>
            <span class="earlier-messages-sep" aria-hidden="true">·</span>
            <span class="earlier-messages-action">{{ tm("history.expandEarlier") }}</span>
          </button>
          <button
            type="button"
            class="earlier-messages-all-btn"
            @click="expandAllMessages"
          >
            {{ tm("history.expandAll") }}
          </button>
        </div>

        <div ref="messagesListRef" class="message-list" role="log">
        <div
          v-for="(msg, localIndex) in visibleMessages"
          :key="msg.id || `${visibleStartIndex + localIndex}-${msg.created_at || ''}`"
          class="message-row"
          :class="[
            isUserMessage(msg) ? 'from-user' : 'from-bot',
            { 'message-row--has-media': hasMediaPart(msg) },
          ]"
          :data-message-id="msg.id == null ? undefined : String(msg.id)"
        >
          <div class="message-stack">
            <div
              class="message-bubble"
              :class="{ user: isUserMessage(msg), bot: !isUserMessage(msg) }"
            >
              <MessageContentTransition
                :loading="messageContent(msg).isLoading"
              >
                <template
                  v-for="(block, blockIndex) in renderBlocks(msg)"
                  :key="`${visibleStartIndex + localIndex}-block-${blockIndex}-${block.kind}`"
                >
                  <ReasoningBlock
                    v-if="block.kind === 'thinking'"
                    :parts="block.parts"
                    :is-dark="isDark"
                    :initial-expanded="false"
                    :is-streaming="isMessageStreaming(msg, visibleStartIndex + localIndex)"
                    :has-non-reasoning-content="
                      hasFollowingContentBlock(msg, blockIndex)
                    "
                  />

                  <template v-else>
                    <template
                      v-for="(part, partIndex) in block.parts"
                      :key="`${visibleStartIndex + localIndex}-${blockIndex}-${partIndex}-${part.type}`"
                    >
                      <div
                        v-if="part.type === 'plain' && isUserMessage(msg)"
                        class="plain-content"
                      >
                        {{ part.text || "" }}
                      </div>

                      <MarkdownMessagePart
                        v-else-if="part.type === 'plain'"
                        :content="part.text || ''"
                        :refs="messageRefs(msg)"
                        :is-dark="isDark"
                        :custom-html-tags="customMarkdownTags"
                        :is-streaming="isMessageStreaming(msg, visibleStartIndex + localIndex)"
                      />

                      <button
                        v-else-if="
                          part.type === 'image' && resolvedMediaUrl(part)
                        "
                        class="image-part"
                        type="button"
                        @click="openImage(resolvedMediaUrl(part))"
                      >
                        <img
                          :src="resolvedMediaUrl(part)"
                          :alt="part.filename || 'image'"
                        />
                      </button>

                      <div
                        v-else-if="part.type === 'image'"
                        class="media-placeholder media-placeholder--image"
                        :class="{ 'is-failed': Boolean(part.media_failed) }"
                        role="status"
                        :aria-busy="!part.media_failed ? 'true' : undefined"
                      >
                        <v-icon size="20">
                          {{
                            part.media_failed
                              ? "mdi-image-broken-variant"
                              : "mdi-image-outline"
                          }}
                        </v-icon>
                        <span class="media-placeholder__label">
                          {{ part.filename || "image" }}
                        </span>
                      </div>

                      <audio
                        v-else-if="
                          part.type === 'record' && resolvedMediaUrl(part)
                        "
                        class="audio-part"
                        controls
                        :src="resolvedMediaUrl(part)"
                      />

                      <div
                        v-else-if="part.type === 'record'"
                        class="media-placeholder media-placeholder--media"
                        :class="{ 'is-failed': Boolean(part.media_failed) }"
                        role="status"
                        :aria-busy="!part.media_failed ? 'true' : undefined"
                      >
                        <v-icon size="16">
                          {{
                            part.media_failed
                              ? "mdi-alert-circle-outline"
                              : "mdi-waveform"
                          }}
                        </v-icon>
                        <span class="media-placeholder__label">
                          {{ attachmentName(part) }}
                        </span>
                      </div>

                      <video
                        v-else-if="
                          part.type === 'video' && resolvedMediaUrl(part)
                        "
                        class="video-part"
                        controls
                        :src="resolvedMediaUrl(part)"
                      />

                      <div
                        v-else-if="part.type === 'video'"
                        class="media-placeholder media-placeholder--media"
                        :class="{ 'is-failed': Boolean(part.media_failed) }"
                        role="status"
                        :aria-busy="!part.media_failed ? 'true' : undefined"
                      >
                        <v-icon size="16">
                          {{
                            part.media_failed
                              ? "mdi-video-off-outline"
                              : "mdi-video-outline"
                          }}
                        </v-icon>
                        <span class="media-placeholder__label">
                          {{ attachmentName(part) }}
                        </span>
                      </div>

                      <div
                        v-else-if="part.type === 'file'"
                        class="file-part"
                        :style="{
                          '--attachment-color':
                            attachmentPresentation(part).color,
                        }"
                      >
                        <v-icon
                          class="file-part-icon"
                          :icon="attachmentPresentation(part).icon"
                          size="24"
                        />
                        <div class="file-part-meta">
                          <span class="file-part-name">
                            {{ attachmentName(part) }}
                          </span>
                          <span class="file-part-kind">
                            {{ attachmentPresentation(part).label }}
                          </span>
                        </div>
                      </div>

                      <div
                        v-else-if="part.type === 'tool_call'"
                        class="tool-call-block"
                      >
                        <template
                          v-for="tool in part.tool_calls || []"
                          :key="tool.id || tool.name"
                        >
                          <ToolCallItem
                            v-if="isIPythonToolCall(tool)"
                            :is-dark="isDark"
                          >
                            <template #label>
                              <v-icon size="16">mdi-code-json</v-icon>
                              <span>{{ tool.name || "python" }}</span>
                              <span class="tool-call-inline-status">
                                {{ toolCallStatusText(tool) }}
                              </span>
                            </template>
                            <template #details>
                              <IPythonToolBlock
                                :tool-call="normalizeToolCall(tool)"
                                :is-dark="isDark"
                                :show-header="false"
                                :force-expanded="true"
                              />
                            </template>
                          </ToolCallItem>
                          <ToolCallCard
                            v-else
                            :tool-call="normalizeToolCall(tool)"
                            :is-dark="isDark"
                          />
                        </template>
                      </div>

                      <ButtonActionRow
                        v-else-if="part.type === 'actionrow'"
                        :part="part"
                        @callback="handleButtonClick(msg, $event)"
                      />

                      <pre v-else class="unknown-part">{{
                        formatJson(part)
                      }}</pre>
                    </template>
                  </template>
                </template>
              </MessageContentTransition>
            </div>
          </div>
        </div>
        </div>

        <div
          v-if="hiddenNewerCount > 0"
          class="newer-messages-bar"
          role="region"
          :aria-label="tm('history.newerHiddenCount', { count: hiddenNewerCount })"
        >
          <button
            type="button"
            class="earlier-messages-btn"
            @click="expandNewerStep"
          >
            <span>{{ tm("history.newerHiddenCount", { count: hiddenNewerCount }) }}</span>
            <span class="earlier-messages-sep" aria-hidden="true">·</span>
            <span class="earlier-messages-action">{{ tm("history.expandNewer") }}</span>
          </button>
          <button
            type="button"
            class="earlier-messages-all-btn"
            @click="jumpToLatestWindow"
          >
            {{ tm("history.returnLatest") }}
          </button>
        </div>
      </div>
    </section>

    <section class="standalone-composer">
      <ChatInput
        ref="inputRef"
        v-model:prompt="draft"
        :staged-images-url="stagedImagesUrl"
        :staged-audio-url="stagedAudioUrl"
        :staged-files="stagedNonImageFiles"
        :disabled="sending || initializing"
        show-settings
        :is-recording="false"
        :is-running="Boolean(currSessionId && isSessionRunning(currSessionId))"
        :session-id="currSessionId || null"
        :current-session="currentSession"
        :config-id="configId || 'default'"
        :send-shortcut="sendShortcut"
        @send="sendCurrentMessage"
        @stop="stopCurrentSession"
        @open-settings="settingsOpen = true"
        @remove-image="removeImage"
        @remove-audio="removeAudio"
        @remove-file="removeFile"
        @paste-image="handlePaste"
        @file-select="handleFilesSelected"
      />
    </section>

    <ChatSettingsDialog
      v-model="settingsOpen"
      v-model:enable-streaming="enableStreaming"
      v-model:enable-reasoning="enableReasoning"
      v-model:send-shortcut="sendShortcut"
      v-model:transport-mode="transportMode"
    />

    <v-overlay
      v-model="imagePreview.visible"
      class="image-preview-overlay"
      scrim="rgba(0, 0, 0, 0.86)"
      @click="closeImage"
    >
      <img class="preview-image" :src="imagePreview.url" alt="preview" />
    </v-overlay>
  </div>
</template>

<script setup lang="ts">
import MessageContentTransition from "@/components/chat/MessageContentTransition.vue";
import {
  computed,
  defineAsyncComponent,
  nextTick,
  onBeforeUnmount,
  onBeforeUpdate,
  onMounted,
  onUpdated,
  reactive,
  ref,
  watch,
} from "vue";
import { chatApi, configRouteApi, fileApi } from "@/api/v1";
import ChatSettingsDialog from "@/components/chat/ChatSettingsDialog.vue";
import ChatInput from "@/components/chat/ChatInput.vue";
import { useDragUpload } from "@/composables/useDragUpload";
import {
  CHAT_MARKDOWN_CUSTOM_TAGS,
  registerChatMarkdownComponents,
} from "@/components/chat/chatMarkdownComponents";
const IPythonToolBlock = defineAsyncComponent(
  () => import("@/components/chat/message_list_comps/IPythonToolBlock.vue"),
);
import MarkdownMessagePart from "@/components/chat/message_list_comps/MarkdownMessagePart.vue";
import ReasoningBlock from "@/components/chat/message_list_comps/ReasoningBlock.vue";
import ToolCallCard from "@/components/chat/message_list_comps/ToolCallCard.vue";
import ToolCallItem from "@/components/chat/message_list_comps/ToolCallItem.vue";
import ButtonActionRow from "@/components/chat/ButtonActionRow.vue";
import {
  attachmentName,
  attachmentPresentation,
} from "@/components/chat/attachmentPresentation";
import { useMediaHandling, type StagedFileInfo } from "@/composables/useMediaHandling";
import {
  displayParts as displayMessageParts,
  messageBlocks as buildMessageBlocks,
  type MessageDisplayBlock,
  useMessages,
  type ChatRecord,
  type MessagePart,
  type TransportMode,
} from "@/composables/useMessages";
import type { Session } from "@/composables/useSessions";
import { useModuleI18n } from "@/i18n/composables";
import { useCustomizerStore } from "@/stores/customizer";
import { buildWebchatUmoDetails } from "@/utils/chatConfigBinding";
import {
  getAuthGeneration,
  isCurrentAuthGeneration,
  observeSession,
} from "@/utils/sessionBoundary";
import {
  ANCHOR_PINNED_BOTTOM_THRESHOLD,
  ANCHOR_SCROLL_TOLERANCE,
  AUTO_EXPAND_BOTTOM_THRESHOLD,
  AUTO_EXPAND_TOP_THRESHOLD,
  BIDIRECTIONAL_EXPAND_STEP,
  CTRL_F_MAX_EXPAND,
  MAX_RENDERED_WINDOW,
  computeAnchorCompensation,
  computeBoundedWindowForTarget,
  computeInitialVisibleWindow,
  distanceFromBottom,
  expandWindowDownward,
  expandWindowUpward,
  isSelfCompensatedScroll,
  pickAnchorRow,
  reconcileVisibleWindow,
  resolveTargetMessageIndex,
  type AnchorRowLike,
  type AnchorSnapshot,
} from "@/components/chat/chatScrollWindow";

const props = withDefaults(defineProps<{ configId?: string | null }>(), {
  configId: "default",
});

registerChatMarkdownComponents();

const { tm } = useModuleI18n("features/chat");
const customizer = useCustomizerStore();
const currSessionId = ref("");
const currentSession = ref<Session | null>(null);
const draft = ref("");
const initializing = ref(false);
const settingsOpen = ref(false);
const sendShortcut = ref<"enter" | "shift_enter">("enter");
const enableStreaming = ref(true);
const enableReasoning = ref(true);
const shouldStickToBottom = ref(true);
const messagesContainer = ref<HTMLElement | null>(null);
const messagesListRef = ref<HTMLElement | null>(null);
const inputRef = ref<InstanceType<typeof ChatInput> | null>(null);
const imagePreview = reactive({ visible: false, url: "" });

const isDark = computed(() => customizer.uiTheme === "PurpleThemeDark");
const customMarkdownTags = CHAT_MARKDOWN_CUSTOM_TAGS;

let activeSendSeq = 0;
let sessionObserver: { check: () => boolean; dispose: () => void } | null = null;

const {
  stagedFiles,
  stagedImagesUrl,
  stagedAudioUrl,
  stagedNonImageFiles,
  processAndUploadImage,
  processAndUploadFile,
  handlePaste,
  removeImage,
  removeAudio,
  removeFile,
  clearStaged,
  consumeStagedFiles,
  clearAllStagedForAuthChange,
  cleanupMediaCache,
} = useMediaHandling({
  sessionKey: () => currSessionId.value || "__standalone__",
});

const { isDragging, dragEvents } = useDragUpload(handleFilesSelected);

const {
  sending,
  activeMessages,
  isSessionRunning,
  isMessageStreaming,
  isUserMessage,
  messageContent,
  registerLocalBlobUrl,
  releaseAllSessions,
  createLocalExchange,
  sendMessageStream,
  sendButtonInteraction,
  stopSession,
} = useMessages({
  currentSessionId: currSessionId,
  onStreamUpdate: () => {
    if (shouldStickToBottom.value) {
      scrollToBottom();
    }
  },
});

const initialWindow = computeInitialVisibleWindow(activeMessages.value.length);
const visibleStartIndex = ref(initialWindow.start);
const visibleEndIndex = ref(initialWindow.end);
const hiddenNewerCount = computed(() =>
  Math.max(0, activeMessages.value.length - visibleEndIndex.value),
);
const visibleMessages = computed(() =>
  visibleStartIndex.value > 0 || visibleEndIndex.value < activeMessages.value.length
    ? activeMessages.value.slice(visibleStartIndex.value, visibleEndIndex.value)
    : activeMessages.value,
);

let prevSessionKey = currSessionId.value;
let prevListLength = activeMessages.value.length;
let prevFirstRef: unknown = activeMessages.value[0] ?? null;
let prevFirstId: string | null =
  activeMessages.value[0]?.id == null ? null : String(activeMessages.value[0].id);
let isExpandingWindow = false;
let listResizeObserver: ResizeObserver | null = null;
let anchorSnapshot: AnchorSnapshot<AnchorRowLike & { domEl: HTMLElement }> | null =
  null;

const INLINE_MEDIA_MARKUP_RE = /(!\[[^\]]*\]\([^)]+\)|<(?:img|video|audio)\b)/i;

function hasMediaPart(message: ChatRecord) {
  const parts = messageContent(message).message;
  if (typeof parts === "string") {
    return INLINE_MEDIA_MARKUP_RE.test(parts);
  }
  if (!Array.isArray(parts)) return false;
  return parts.some(
    (part) =>
      part.type === "image" ||
      part.type === "record" ||
      part.type === "video" ||
      (part.type === "plain" &&
        typeof part.text === "string" &&
        INLINE_MEDIA_MARKUP_RE.test(part.text)),
  );
}

function collectAnchorRows(): Array<AnchorRowLike & { domEl: HTMLElement }> {
  const listEl = messagesListRef.value;
  if (!listEl) return [];
  const rows = listEl.querySelectorAll<HTMLElement>(".message-row");
  const result: Array<AnchorRowLike & { domEl: HTMLElement }> = [];
  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i];
    result.push({
      domEl: row,
      get isConnected() {
        return row.isConnected;
      },
      hasMedia: row.classList.contains("message-row--has-media"),
      hasPendingMedia: Boolean(
        row.querySelector(".media-placeholder:not(.is-failed)"),
      ),
      getBoundingClientRect: () => row.getBoundingClientRect(),
    });
  }
  return result;
}

function captureAnchor(scrollEl: HTMLElement, compensatedAt = 0) {
  if (
    hiddenNewerCount.value === 0 &&
    distanceFromBottom(scrollEl) <= ANCHOR_PINNED_BOTTOM_THRESHOLD
  ) {
    anchorSnapshot = null;
    return;
  }
  const picked = pickAnchorRow(
    collectAnchorRows(),
    scrollEl.getBoundingClientRect(),
  );
  if (!picked) {
    anchorSnapshot = null;
    return;
  }
  anchorSnapshot = {
    el: picked.el,
    savedRelTop: picked.relTop,
    expectedScrollTop: scrollEl.scrollTop,
    lastCompensatedAt: compensatedAt,
  };
}

function compensateAnchor() {
  if (isExpandingWindow) return;
  const scrollEl = messagesContainer.value;
  if (!scrollEl) return;
  const atRealBottom =
    hiddenNewerCount.value === 0 && shouldStickToBottom.value;
  if (!anchorSnapshot || anchorSnapshot.el.isConnected === false) {
    if (
      !atRealBottom &&
      (hiddenNewerCount.value > 0 ||
        distanceFromBottom(scrollEl) > ANCHOR_PINNED_BOTTOM_THRESHOLD)
    ) {
      captureAnchor(scrollEl);
    }
    return;
  }
  const result = computeAnchorCompensation({
    snapshot: anchorSnapshot,
    scrollEl,
    pinnedToBottom: atRealBottom,
    now: Date.now(),
  });
  if (result.reason === "user_scrolled") {
    captureAnchor(scrollEl);
  } else if (result.reason === "pinned_to_bottom") {
    anchorSnapshot = null;
  }
}

async function applyWindowRange(targetStart: number, targetEnd: number) {
  const total = activeMessages.value.length;
  const clampedStart = Math.max(0, Math.min(targetStart, total));
  const clampedEnd = Math.max(clampedStart, Math.min(targetEnd, total));
  if (
    (clampedStart === visibleStartIndex.value &&
      clampedEnd === visibleEndIndex.value) ||
    isExpandingWindow
  ) {
    return;
  }
  isExpandingWindow = true;
  const scrollEl = messagesContainer.value;
  const preAnchor = scrollEl
    ? pickAnchorRow(collectAnchorRows(), scrollEl.getBoundingClientRect())
    : null;
  const oldScrollHeight = scrollEl ? scrollEl.scrollHeight : 0;
  const oldScrollTop = scrollEl ? scrollEl.scrollTop : 0;
  const expandedTop = clampedStart < visibleStartIndex.value;
  visibleStartIndex.value = clampedStart;
  visibleEndIndex.value = clampedEnd;
  try {
    await nextTick();
    if (scrollEl) {
      if (preAnchor && preAnchor.el.isConnected !== false) {
        const containerTop = scrollEl.getBoundingClientRect().top;
        const newRelTop =
          preAnchor.el.getBoundingClientRect().top - containerTop;
        const delta = newRelTop - preAnchor.relTop;
        if (Number.isFinite(delta) && Math.abs(delta) > 0.25) {
          scrollEl.scrollTop = Math.max(0, scrollEl.scrollTop + delta);
        }
        anchorSnapshot = {
          el: preAnchor.el,
          savedRelTop: preAnchor.relTop,
          expectedScrollTop: scrollEl.scrollTop,
          lastCompensatedAt: Date.now(),
        };
      } else if (expandedTop) {
        const heightDelta = scrollEl.scrollHeight - oldScrollHeight;
        if (heightDelta !== 0) {
          scrollEl.scrollTop = Math.max(0, oldScrollTop + heightDelta);
        }
        captureAnchor(scrollEl, Date.now());
      } else {
        captureAnchor(scrollEl, Date.now());
      }
    }
  } finally {
    isExpandingWindow = false;
  }
}

function expandEarlierStep() {
  const next = expandWindowUpward(
    visibleStartIndex.value,
    visibleEndIndex.value,
    activeMessages.value.length,
    BIDIRECTIONAL_EXPAND_STEP,
    MAX_RENDERED_WINDOW,
  );
  return applyWindowRange(next.start, next.end);
}

function expandNewerStep() {
  const next = expandWindowDownward(
    visibleStartIndex.value,
    visibleEndIndex.value,
    activeMessages.value.length,
    BIDIRECTIONAL_EXPAND_STEP,
    MAX_RENDERED_WINDOW,
  );
  return applyWindowRange(next.start, next.end);
}

function expandAllMessages() {
  return applyWindowRange(0, activeMessages.value.length);
}

async function jumpToLatestWindow() {
  const tail = computeInitialVisibleWindow(activeMessages.value.length);
  isExpandingWindow = true;
  anchorSnapshot = null;
  visibleStartIndex.value = tail.start;
  visibleEndIndex.value = tail.end;
  try {
    await nextTick();
    scrollToBottom();
  } finally {
    isExpandingWindow = false;
  }
}

async function ensureMessageRendered(
  messageIdOrIndex: string | number,
): Promise<boolean> {
  const targetIndex = resolveTargetMessageIndex(
    activeMessages.value,
    messageIdOrIndex,
  );
  if (targetIndex < 0) return false;
  const next = computeBoundedWindowForTarget(
    visibleStartIndex.value,
    visibleEndIndex.value,
    targetIndex,
    activeMessages.value.length,
  );
  if (
    next.start !== visibleStartIndex.value ||
    next.end !== visibleEndIndex.value
  ) {
    isExpandingWindow = true;
    anchorSnapshot = null;
    visibleStartIndex.value = next.start;
    visibleEndIndex.value = next.end;
    try {
      await nextTick();
    } finally {
      isExpandingWindow = false;
    }
  }
  return true;
}

function handleStandaloneScroll() {
  const scrollEl = messagesContainer.value;
  if (!scrollEl || isExpandingWindow) return;
  if (isSelfCompensatedScroll(anchorSnapshot, scrollEl.scrollTop, Date.now())) {
    return;
  }
  const distBottom = distanceFromBottom(scrollEl);
  shouldStickToBottom.value =
    hiddenNewerCount.value === 0 && distBottom <= ANCHOR_PINNED_BOTTOM_THRESHOLD;
  if (shouldStickToBottom.value) {
    anchorSnapshot = null;
  } else {
    captureAnchor(scrollEl);
  }
  if (
    visibleStartIndex.value > 0 &&
    scrollEl.scrollHeight > scrollEl.clientHeight &&
    scrollEl.scrollTop < AUTO_EXPAND_TOP_THRESHOLD
  ) {
    void expandEarlierStep();
    return;
  }
  if (
    hiddenNewerCount.value > 0 &&
    scrollEl.scrollHeight > scrollEl.clientHeight &&
    distBottom < AUTO_EXPAND_BOTTOM_THRESHOLD
  ) {
    void expandNewerStep();
  }
}

function handleMediaLayoutEvent(event: Event) {
  const target = event.target;
  if (!(target instanceof HTMLElement)) return;
  const tag = target.tagName;
  if (tag !== "IMG" && tag !== "VIDEO" && tag !== "AUDIO") return;
  compensateAnchor();
}

function handleFindKeydown(event: KeyboardEvent) {
  if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
  if (event.key !== "f" && event.key !== "F") return;
  if (visibleStartIndex.value <= 0 && hiddenNewerCount.value <= 0) return;
  if (activeMessages.value.length > CTRL_F_MAX_EXPAND) return;
  if (messagesContainer.value && messagesContainer.value.offsetParent === null) {
    return;
  }
  void expandAllMessages();
}

watch(
  [
    currSessionId,
    activeMessages,
    () => activeMessages.value.length,
    () => activeMessages.value[0],
  ],
  () => {
    const nextSessionKey = currSessionId.value;
    const sessionChanged = nextSessionKey !== prevSessionKey;
    const list = activeMessages.value;
    const nextLength = list.length;
    const nextFirst = list[0] ?? null;
    const nextFirstId = nextFirst?.id == null ? null : String(nextFirst.id);
    let shiftedFrontMatchesPrev = false;
    if (nextLength > prevListLength && prevListLength > 0) {
      const delta = nextLength - prevListLength;
      const shifted = list[delta];
      const shiftedId = shifted?.id == null ? null : String(shifted.id);
      shiftedFrontMatchesPrev =
        (prevFirstRef != null && shifted === prevFirstRef) ||
        (prevFirstId != null && prevFirstId !== "" && shiftedId === prevFirstId);
    }
    if (sessionChanged) {
      anchorSnapshot = null;
    }
    const nextWindow = reconcileVisibleWindow(
      {
        length: prevListLength,
        firstRef: prevFirstRef,
        firstId: prevFirstId,
        windowStart: visibleStartIndex.value,
        windowEnd: visibleEndIndex.value,
      },
      {
        length: nextLength,
        firstRef: nextFirst,
        firstId: nextFirstId,
        shiftedFrontMatchesPrev,
        sessionChanged,
      },
    );
    visibleStartIndex.value = nextWindow.start;
    visibleEndIndex.value = nextWindow.end;
    prevSessionKey = nextSessionKey;
    prevListLength = nextLength;
    prevFirstRef = nextFirst;
    prevFirstId = nextFirstId;
  },
);

watch(
  messagesListRef,
  (el) => {
    listResizeObserver?.disconnect();
    listResizeObserver = null;
    if (el && typeof ResizeObserver !== "undefined") {
      listResizeObserver = new ResizeObserver(() => {
        compensateAnchor();
      });
      listResizeObserver.observe(el);
    }
  },
  { immediate: true },
);

defineExpose({
  ensureMessageRendered,
  expandEarlierStep,
  expandNewerStep,
  expandAllMessages,
  jumpToLatestWindow,
  hasHiddenEarlier: () => visibleStartIndex.value > 0,
  hasHiddenNewer: () => hiddenNewerCount.value > 0,
  getVisibleStartIndex: () => visibleStartIndex.value,
  getVisibleEndIndex: () => visibleEndIndex.value,
});

function handleButtonClick(message: ChatRecord, callbackData: string) {
  if (!currSessionId.value) return;
  sendButtonInteraction({
    sessionId: currSessionId.value,
    sourceMessageId: message.id,
    callbackData,
  });
}

function readInitialTransportMode(): TransportMode {
  try {
    return localStorage.getItem("chat.transportMode") === "websocket"
      ? "websocket"
      : "sse";
  } catch {
    return "sse";
  }
}

const transportMode = ref<TransportMode>(readInitialTransportMode());

watch(transportMode, (mode) => {
  try {
    localStorage.setItem("chat.transportMode", mode);
  } catch {
    // Ignore storage restrictions.
  }
});

onMounted(async () => {
  const scrollEl = messagesContainer.value;
  if (scrollEl) {
    scrollEl.addEventListener("scroll", handleStandaloneScroll, { passive: true });
    scrollEl.addEventListener("load", handleMediaLayoutEvent, true);
    scrollEl.addEventListener("loadedmetadata", handleMediaLayoutEvent, true);
    scrollEl.addEventListener("error", handleMediaLayoutEvent, true);
  }
  if (typeof window !== "undefined") {
    window.addEventListener("keydown", handleFindKeydown);
  }
  sessionObserver = observeSession((authenticated) => {
    activeSendSeq += 1;
    clearAllStagedForAuthChange();
    releaseAllSessions();
    currSessionId.value = "";
    currentSession.value = null;
    draft.value = "";
    if (authenticated) {
      void ensureSession(getAuthGeneration());
    }
  });
  await ensureSession(getAuthGeneration());
  inputRef.value?.focusInput();
});

onBeforeUpdate(() => {
  if (isExpandingWindow) return;
  const scrollEl = messagesContainer.value;
  if (!scrollEl) return;
  if (
    shouldStickToBottom.value &&
    distanceFromBottom(scrollEl) <= ANCHOR_PINNED_BOTTOM_THRESHOLD
  ) {
    anchorSnapshot = null;
    return;
  }
  if (distanceFromBottom(scrollEl) > ANCHOR_PINNED_BOTTOM_THRESHOLD) {
    if (
      !anchorSnapshot ||
      anchorSnapshot.el.isConnected === false ||
      Math.abs(scrollEl.scrollTop - anchorSnapshot.expectedScrollTop) >
        ANCHOR_SCROLL_TOLERANCE
    ) {
      captureAnchor(scrollEl);
    }
  }
});

onUpdated(() => {
  compensateAnchor();
});

onBeforeUnmount(() => {
  const scrollEl = messagesContainer.value;
  if (scrollEl) {
    scrollEl.removeEventListener("scroll", handleStandaloneScroll);
    scrollEl.removeEventListener("load", handleMediaLayoutEvent, true);
    scrollEl.removeEventListener("loadedmetadata", handleMediaLayoutEvent, true);
    scrollEl.removeEventListener("error", handleMediaLayoutEvent, true);
  }
  if (typeof window !== "undefined") {
    window.removeEventListener("keydown", handleFindKeydown);
  }
  listResizeObserver?.disconnect();
  listResizeObserver = null;
  anchorSnapshot = null;
  activeSendSeq += 1;
  sessionObserver?.dispose();
  sessionObserver = null;
  clearAllStagedForAuthChange();
  cleanupMediaCache();
});

async function ensureSession(expectedAuthGen = getAuthGeneration()): Promise<string | null> {
  if (currSessionId.value) return currSessionId.value;
  initializing.value = true;
  try {
    const response = await chatApi.createSession();
    if (!isCurrentAuthGeneration(expectedAuthGen)) {
      return null;
    }
    const session = response.data?.data as Session;
    if (!session?.session_id) return null;
    await bindConfigToSession(session.session_id);
    if (!isCurrentAuthGeneration(expectedAuthGen)) {
      return null;
    }
    currSessionId.value = session.session_id;
    currentSession.value = session;
    return session.session_id;
  } finally {
    initializing.value = false;
  }
}

async function bindConfigToSession(sessionId: string) {
  const confId = props.configId || "default";
  const umo = buildWebchatUmoDetails(sessionId, false).umo;
  await configRouteApi.upsert(umo, { config_id: confId });
}

async function sendCurrentMessage() {
  if (!draft.value.trim() && !stagedFiles.value.length) return;
  const sendAuthGen = getAuthGeneration();
  const sendSeq = ++activeSendSeq;
  const sourceSessionKey = currSessionId.value || "__standalone__";
  const draftText = draft.value;
  const text = draftText.trim();
  const stagedSnapshot = [...stagedFiles.value];
  const snapshotIds = stagedSnapshot.map((file) => file.attachment_id);
  const parts = buildOutgoingParts(text, stagedSnapshot);

  const sessionId = await ensureSession(sendAuthGen);
  if (
    !sessionId ||
    !isCurrentAuthGeneration(sendAuthGen) ||
    sendSeq !== activeSendSeq
  ) {
    return;
  }

  const messageId = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;
  const selection = inputRef.value?.getCurrentSelection();
  const { userRecord, botRecord } = createLocalExchange({
    sessionId,
    messageId,
    parts,
  });

  if (draft.value === draftText) {
    draft.value = "";
  }
  const consumed = consumeStagedFiles(sourceSessionKey, snapshotIds, {
    transferOwnership: true,
  });
  for (const file of consumed) {
    if (file.url.startsWith("blob:")) {
      registerLocalBlobUrl(sessionId, file.url, file.bytes || 0);
    }
  }
  scrollToBottom();
  await focusChatInput();

  sendMessageStream({
    sessionId,
    messageId,
    parts,
    transport: transportMode.value,
    enableStreaming: enableStreaming.value,
    enableReasoning: enableReasoning.value,
    selectedProvider: selection?.providerId || "",
    selectedModel: selection?.modelName || "",
    userRecord,
    botRecord,
  });
}

function buildOutgoingParts(
  text: string,
  files: StagedFileInfo[] = stagedFiles.value,
): MessagePart[] {
  const parts: MessagePart[] = [];
  if (text) {
    parts.push({ type: "plain", text });
  }
  files.forEach((file) => {
    parts.push({
      type: file.type,
      attachment_id: file.attachment_id,
      filename: file.filename,
      embedded_url: file.url,
    });
  });
  return parts;
}

function hasNonReasoningContent(message: ChatRecord) {
  return renderBlocks(message).some((block) => block.kind === "content");
}

function bubbleParts(message: ChatRecord) {
  return displayMessageParts(messageContent(message));
}

function renderBlocks(message: ChatRecord): MessageDisplayBlock[] {
  if (isUserMessage(message)) {
    const parts = bubbleParts(message);
    return parts.length ? [{ kind: "content", parts }] : [];
  }
  return buildMessageBlocks(messageContent(message));
}

function hasFollowingContentBlock(message: ChatRecord, blockIndex: number) {
  return renderBlocks(message)
    .slice(blockIndex + 1)
    .some((block) => block.kind === "content");
}

async function stopCurrentSession() {
  if (!currSessionId.value) return;
  await stopSession(currSessionId.value);
}

async function handleFilesSelected(files: FileList | File[]) {
  const selectedFiles = Array.from(files || []);
  for (const file of selectedFiles) {
    if (file.type.startsWith("image/")) {
      await processAndUploadImage(file);
    } else {
      await processAndUploadFile(file);
    }
  }
}

function scrollToBottom() {
  anchorSnapshot = null;
  nextTick(() => {
    const container = messagesContainer.value;
    if (!container) return;
    container.scrollTop = container.scrollHeight;
    shouldStickToBottom.value = true;
  });
}

async function focusChatInput() {
  await nextTick();
  window.requestAnimationFrame(() => {
    inputRef.value?.focusInput();
  });
}

function messageRefs(message: ChatRecord) {
  const refs = messageContent(message).refs;
  if (refs && typeof refs === "object" && Array.isArray(refs.used)) {
    return refs as { used?: Array<Record<string, unknown>> };
  }
  return null;
}

function resolvedMediaUrl(part: MessagePart) {
  if (part.embedded_url) return part.embedded_url;
  if (part.embedded_file?.url) return part.embedded_file.url;
  return "";
}

function partUrl(part: MessagePart) {
  const ready = resolvedMediaUrl(part);
  if (ready) return ready;
  if (part.attachment_id) return fileApi.contentUrl(part.attachment_id);
  const lookupFilename = part.stored_filename || part.filename;
  if (lookupFilename) return fileApi.byNameUrl(lookupFilename);
  return "";
}

function normalizeToolCall(tool: Record<string, unknown>) {
  const normalized = { ...tool };
  normalized.args = parseJsonSafe(normalized.args || normalized.arguments);
  normalized.result = parseJsonSafe(normalized.result);
  if (!normalized.ts) normalized.ts = Date.now() / 1000;
  if (normalized.result && typeof normalized.result === "object") {
    normalized.result = JSON.stringify(normalized.result, null, 2);
  }
  return normalized;
}

function isIPythonToolCall(tool: Record<string, unknown>) {
  const name = String(tool.name || "").toLowerCase();
  return name.includes("python") || name.includes("ipython");
}

function toolCallStatusText(tool: Record<string, unknown>) {
  if (tool.finished_ts) return tm("toolStatus.done");
  return tm("toolStatus.running");
}

function formatJson(value: unknown) {
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value ?? "");
  }
}

function parseJsonSafe(value: unknown) {
  if (typeof value !== "string") return value;
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
}

function openImage(url: string) {
  imagePreview.url = url;
  imagePreview.visible = true;
}

function closeImage() {
  imagePreview.visible = false;
  imagePreview.url = "";
}
</script>

<style scoped>
.standalone-chat {
  --standalone-muted: rgba(var(--v-theme-on-surface), 0.62);
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  position: relative;
  background: rgb(var(--v-theme-background));
}

/* 全区域拖拽上传遮罩 */
.chat-drop-overlay {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 100;
  pointer-events: none;
  display: flex;
  align-items: center;
  justify-content: center;
  background-color: rgba(var(--v-theme-primary), 0.12);
  border: 2px dashed rgba(var(--v-theme-primary), 0.45);
  border-radius: 16px;
}

.chat-drop-overlay-content {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
}

.chat-drop-text {
  font-size: 16px;
  font-weight: 500;
  color: rgb(var(--v-theme-primary));
}

.drop-fade-enter-active,
.drop-fade-leave-active {
  transition: opacity 0.2s ease;
}

.drop-fade-enter-from,
.drop-fade-leave-to {
  opacity: 0;
}

.standalone-messages {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 20px 22px 14px;
}

.standalone-state {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  text-align: center;
}

.welcome-title {
  font-family: "Outfit", "Noto Sans", sans-serif;
  font-size: 24px;
  font-weight: 700;
}

.earlier-messages-bar,
.newer-messages-bar {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  margin: 0 auto 8px;
}

.newer-messages-bar {
  margin: 8px auto 0;
}

.earlier-messages-btn,
.earlier-messages-all-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 12px;
  border: 1px solid rgba(var(--v-border-color), 0.16);
  border-radius: 999px;
  background: rgba(var(--v-theme-surface), 0.72);
  color: var(--standalone-muted);
  font-size: 12px;
  line-height: 1.4;
  cursor: pointer;
}

.earlier-messages-action {
  color: rgb(var(--v-theme-primary));
  font-weight: 500;
}

.message-list {
  display: flex;
  flex-direction: column;
  gap: 18px;
  font-weight: 410;
  overflow-anchor: none;
}

.message-row {
  display: flex;
}

.message-row.message-row--has-media {
  content-visibility: visible;
  contain-intrinsic-size: none;
}

.message-row.from-user {
  justify-content: flex-end;
}

.message-stack {
  max-width: 88%;
}

.from-bot .message-stack {
  flex: 1 1 0;
  min-width: 0;
  max-width: 760px;
}

.from-user .message-stack {
  max-width: 70%;
}

.message-bubble {
  border-radius: 8px;
  padding: 10px 14px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}

.message-bubble.user {
  padding: 12px 18px;
  border-radius: 16px;
  background: rgba(var(--v-theme-primary), 0.16);
}

.message-bubble.bot {
  padding-left: 0;
  background: transparent;
}

.plain-content {
  white-space: pre-wrap;
}

.tool-call-inline-status {
  color: var(--standalone-muted);
}

.image-part {
  display: block;
  width: fit-content;
  max-width: 100%;
  border: 0;
  padding: 0;
  margin-top: 8px;
  background: transparent;
  cursor: zoom-in;
  text-align: left;
}

.image-part img {
  max-width: min(360px, 100%);
  max-height: 320px;
  border-radius: 8px;
  object-fit: contain;
}

.audio-part,
.video-part {
  display: block;
  max-width: 100%;
  margin-top: 8px;
}

.video-part {
  max-height: 320px;
  border-radius: 8px;
}

.file-part {
  --attachment-color: #607d8b;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: center;
  gap: 10px;
  width: min(420px, 100%);
  margin-top: 8px;
  padding: 9px 10px;
  border-radius: 8px;
  background: rgba(var(--v-theme-on-surface), 0.055);
  background: linear-gradient(
    90deg,
    color-mix(in srgb, var(--attachment-color) 13%, transparent),
    rgba(var(--v-theme-on-surface), 0.055) 58%
  );
}

.file-part-icon {
  color: var(--attachment-color);
}

.file-part-meta {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.file-part-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 14px;
  font-weight: 500;
  line-height: 20px;
}

.file-part-kind {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--attachment-color);
  font-size: 11px;
  font-weight: 700;
  line-height: 14px;
}

.tool-call-block {
  margin: 8px 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.message-bubble.bot
  > .tool-call-block:first-child
  :deep(.tool-call-card:first-child) {
  margin-top: 0;
}

.unknown-part {
  max-width: 100%;
  overflow-x: auto;
  border-radius: 8px;
  padding: 10px;
  background: rgba(var(--v-theme-on-surface), 0.06);
  font-size: 13px;
  line-height: 1.5;
}

.standalone-composer {
  position: relative;
  z-index: 1;
  padding-bottom: 10px;
  background: rgb(var(--v-theme-background));
}

.standalone-composer :deep(.input-area) {
  border-top: 0;
}

.image-preview-overlay {
  display: flex;
  align-items: center;
  justify-content: center;
}

.preview-image {
  max-width: min(92vw, 1000px);
  max-height: 88vh;
  border-radius: 8px;
  object-fit: contain;
}

.media-placeholder {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  border-radius: 10px;
  border: 1px dashed rgba(var(--v-theme-on-surface), 0.16);
  background: rgba(var(--v-theme-on-surface), 0.04);
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  padding: 10px 14px;
}

.media-placeholder--image {
  min-width: 140px;
  min-height: 96px;
  flex-direction: column;
}

.media-placeholder--media {
  min-width: 160px;
  min-height: 36px;
}

.media-placeholder.is-failed {
  border-style: solid;
  border-color: rgba(var(--v-theme-error), 0.32);
  color: rgb(var(--v-theme-error));
}

.media-placeholder__label {
  max-width: 180px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
