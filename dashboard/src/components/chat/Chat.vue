<template>
  <div
    v-if="props.active"
    class="chat-ui"
    :class="{ 'is-dark': isDark, 'sidebar-collapsed': isSidebarCollapsed }"
  >
    <v-navigation-drawer
      class="chat-sidebar"
      :class="{ collapsed: isSidebarCollapsed }"
      :model-value="isMobile ? mobileDrawer.open : true"
      @update:model-value="isMobile && mobileDrawer.SET($event)"
      :permanent="!isMobile"
      :temporary="isMobile"
      :mobile-breakpoint="0"
      :rail="isSidebarCollapsed"
      :width="245"
      :rail-width="56"
      location="left"
      floating
    >
      <div class="sidebar-top">
        <div
          class="chat-sidebar-brand"
          :class="{ collapsed: isSidebarCollapsed }"
          data-tauri-drag-region
        >
          <span v-if="!isSidebarCollapsed" class="chat-sidebar-drawer-title">
            {{ tm("conversation.title") }}
          </span>
          <button
            v-if="isSidebarCollapsed"
            class="chat-sidebar-brand-toggle chat-sidebar-rail-btn"
            type="button"
            aria-label="展开对话列表"
            title="展开对话列表"
            @click.stop="toggleChatSidebar"
          >
            <PanelLeft :size="19" class="sidebar-panel-toggle-icon" />
          </button>
          <div v-else class="chat-sidebar-header-actions">
            <v-btn
              class="chat-sidebar-brand-toggle"
              icon
              rounded="sm"
              variant="text"
              :ripple="false"
              :title="t('core.common.settings')"
              :aria-label="t('core.common.settings')"
              @click.stop="settingsOpen = true"
            >
              <SlidersHorizontal :size="16" class="sidebar-panel-toggle-icon" />
            </v-btn>
            <v-btn
              class="chat-sidebar-brand-toggle"
              icon
              rounded="sm"
              variant="text"
              :ripple="false"
              aria-label="收起对话列表"
              title="收起对话列表"
              @click.stop="toggleChatSidebar"
            >
              <PanelLeft :size="18" class="sidebar-panel-toggle-icon" />
            </v-btn>
          </div>
        </div>

        <button
          v-if="isSidebarCollapsed"
          class="new-chat-btn icon-only chat-sidebar-rail-btn"
          type="button"
          :title="tm('actions.newChat')"
          :aria-label="tm('actions.newChat')"
          @click="startNewChat"
        >
          <SquarePen :size="18" class="sidebar-action-icon" />
        </button>
        <v-btn v-else class="new-chat-btn" variant="text" @click="startNewChat">
          <SquarePen :size="18" class="sidebar-action-icon mr-2" />
          <span>{{ tm("actions.newChat") }}</span>
        </v-btn>

        <button
          v-if="isSidebarCollapsed"
          class="new-chat-btn icon-only chat-sidebar-rail-btn"
          type="button"
          :title="t('core.common.settings')"
          :aria-label="t('core.common.settings')"
          @click="settingsOpen = true"
        >
          <SlidersHorizontal :size="17" class="sidebar-action-icon" />
        </button>
      </div>

      <div
        v-if="isSidebarCollapsed && sidebarSessions.length > 0"
        class="chat-rail-sessions-wrap"
      >
        <div class="chat-rail-divider" role="separator" aria-hidden="true" />
        <nav
          class="chat-rail-sessions"
          :aria-label="tm('conversation.title')"
          @scroll.passive="loadMoreSessions"
        >
          <div
            v-for="(session, idx) in sidebarSessions"
            :key="session.session_id"
            class="chat-rail-session-slot"
            :class="{
              'is-active':
                !isProviderWorkspace && currSessionId === session.session_id,
            }"
          >
            <v-tooltip
              location="right"
              :text="sessionTitle(session)"
              :open-delay="140"
              content-class="sidebar-rail-tooltip"
            >
              <template #activator="{ props: tooltipProps }">
                <button
                  v-bind="tooltipProps"
                  type="button"
                  class="chat-rail-session-btn"
                  :class="{
                    'is-active':
                      !isProviderWorkspace &&
                      currSessionId === session.session_id,
                    'is-running': isSessionRunning(session.session_id),
                    'is-unnamed': !session.display_name?.trim(),
                  }"
                  :aria-label="sessionTitle(session)"
                  :aria-current="
                    !isProviderWorkspace && currSessionId === session.session_id
                      ? 'page'
                      : undefined
                  "
                  @click="selectSession(session.session_id)"
                >
                  <span class="chat-rail-session-glyph">{{
                    railSessionBadge(session, idx)
                  }}</span>
                  <span
                    v-if="isSessionRunning(session.session_id)"
                    class="chat-rail-session-dot"
                    aria-hidden="true"
                  />
                </button>
              </template>
            </v-tooltip>
          </div>
        </nav>
      </div>

      <div
        v-if="!isSidebarCollapsed"
        ref="sidebarContent"
        class="sidebar-content"
        @scroll.passive="loadMoreSessions"
      >
        <ProjectList
          ref="sidebarProjects"
          :projects="projects"
          :project-sessions="projectSessionsById"
          :loading-project-ids="loadingProjectSessionIds"
          :selected-project-id="selectedProjectId"
          :active-session-id="currSessionId"
          :is-session-running="isSessionRunning"
          @create-project="openCreateProjectDialog"
          @edit-project="openEditProjectDialog"
          @delete-project="handleDeleteProject"
          @toggle-project="handleProjectToggle"
          @select-project="selectProject"
          @select-session="selectProjectSession"
          @edit-session-title="editProjectSessionTitle"
          @delete-session="deleteProjectSession"
        />

        <section class="sidebar-section session-list">
          <div
            v-if="showSessionsProgress"
            class="iris-load-bar"
            role="progressbar"
            aria-busy="true"
            :aria-label="tm('conversation.loading')"
          />
          <div class="sidebar-section-header">
            <span>{{ tm("conversation.title") }}</span>
          </div>
          <div
            v-for="session in sidebarSessions"
            :key="session.session_id"
            class="session-item"
            :class="{
              active:
                !isProviderWorkspace && currSessionId === session.session_id,
              running: isSessionRunning(session.session_id),
            }"
            role="button"
            tabindex="0"
            @click="selectSession(session.session_id)"
            @keydown.enter="selectSession(session.session_id)"
            @keydown.space.prevent="selectSession(session.session_id)"
          >
            <span class="session-title">{{ sessionTitle(session) }}</span>
            <div class="session-actions" @click.stop>
              <v-btn
                icon
                size="x-small"
                variant="text"
                class="session-action-btn"
                :title="tm('conversation.editDisplayName')"
                @click="editSidebarSessionTitle(session)"
              >
                <Pencil :size="15" />
              </v-btn>
              <v-btn
                icon
                size="x-small"
                variant="text"
                class="session-action-btn"
                :title="tm('actions.deleteChat')"
                @click="deleteSidebarSession(session)"
              >
                <Trash2 :size="15" />
              </v-btn>
            </div>
            <v-progress-circular
              v-if="isSessionRunning(session.session_id)"
              class="session-progress"
              indeterminate
              size="16"
              width="2"
            />
          </div>
          <ChatLoadError
            v-if="sessionsPagination.error"
            :message="tm('conversation.loadFailed')"
            :loading="sessionsPagination.loading"
            @retry="getSessions(sessionsPagination.append)"
          />
        </section>
      </div>
    </v-navigation-drawer>

    <ChatSettingsDialog
      v-model="settingsOpen"
      v-model:enable-streaming="enableStreaming"
      v-model:enable-reasoning="enableReasoning"
      v-model:send-shortcut="sendShortcut"
      v-model:transport-mode="transportMode"
    />

    <main
      class="chat-main"
      :class="{
        'empty-chat': isEmptyChat,
        'has-side-panel':
          threadPanelOpen ||
          reasoningPanelOpen ||
          refsSidebarOpen ||
          chatHeader.workspaceFilesOpen ||
          shellBus.companionDrawerOpen,
      }"
      v-on="dragEvents"
    >
      <transition name="drop-fade">
        <div
          v-if="isDragging && !isProviderWorkspace"
          class="chat-drop-overlay"
        >
          <div class="chat-drop-overlay-content">
            <v-icon size="48" color="primary">mdi-cloud-upload</v-icon>
            <span class="chat-drop-text">{{ tm("input.dropToUpload") }}</span>
          </div>
        </div>
      </transition>
      <section v-if="isProviderWorkspace" class="provider-workspace-shell">
        <ProviderChatCompletionPanel
          class="provider-workspace-page"
          :show-border="false"
        />
      </section>

      <ProjectView
        v-else-if="selectedProject"
        :project="selectedProject"
        :sessions="projectSessions"
        @select-session="selectProjectSession"
        @edit-session-title="editProjectSessionTitle"
        @delete-session="deleteProjectSession"
      >
        <section class="project-composer-shell">
          <ChatInput
            ref="inputRef"
            v-model:prompt="draft"
            :staged-images-url="stagedImagesUrl"
            :staged-audio-url="stagedAudioUrl"
            :staged-files="stagedNonImageFiles"
            :disabled="sending"
            :is-recording="isRecording"
            :is-recording-requesting="isRecordingRequesting"
            :is-running="
              Boolean(currSessionId && isSessionRunning(currSessionId))
            "
            :token-usage="tokenUsageIndicator"
            :session-id="currSessionId || null"
            :current-session="currentSession"
            :reply-to="chatInputReplyTarget"
            :send-shortcut="sendShortcut"
            :show-provider-selector="false"
            :failed-uploads="failedUploadViews"
            :active-uploads="activeUploadViews"
            :placeholder="tm('input.projectPlaceholder')"
            @send="sendCurrentMessage"
            @stop="stopCurrentSession"
            @remove-image="removeImage"
            @remove-audio="removeAudio"
            @remove-file="removeFile"
            @retry-failed-upload="retryFailedUpload"
            @discard-failed-upload="discardFailedUpload"
            @cancel-active-upload="cancelActiveUpload"
            @start-recording="startRecording"
            @stop-recording="stopRecording"
            @cancel-recording="cancelRecording"
            @paste-image="handlePaste"
            @file-select="handleFilesSelected"
            @clear-reply="replyTarget = null"
          />
        </section>
      </ProjectView>

      <div
        v-else
        class="conversation-stack"
        :class="{ 'is-empty': isEmptyChat }"
      >
        <div
          v-if="showMessagesProgress"
          class="iris-load-bar"
          role="progressbar"
          aria-busy="true"
          :aria-label="tm('history.loading')"
        />
        <section
          ref="messagesContainer"
          class="messages-panel"
          :class="{ 'history-anchor-locked': suppressAutoScroll }"
          tabindex="0"
          @scroll="handleMessagesScroll"
          @wheel.passive="handleMessagesInteraction"
          @touchstart.passive="handleMessagesInteraction"
          @touchmove.passive="handleMessagesInteraction"
          @pointerdown="handleMessagesInteraction"
          @keydown="handleMessagesInteraction"
        >
          <div v-if="loadingMessages" class="center-state" />

          <div
            v-else-if="!activeMessages.length && activeSessionPagination?.error"
            class="welcome-state"
          >
            <ChatLoadError
              :message="tm('history.loadFailed')"
              :loading="loadingMessages"
              @retry="retryCurrentSessionLoad"
            />
          </div>

          <div v-else-if="!activeMessages.length" class="welcome-state">
            <div class="welcome-whisper">{{ welcomeWhisperText }}</div>
            <div class="welcome-title">{{ tm("welcome.title") }}</div>
            <button
              v-if="welcomeWarnCount > 0"
              type="button"
              class="welcome-warn-pill"
              @click="openConsoleFromWelcome"
            >
              <span class="welcome-warn-pill__dot" aria-hidden="true" />
              <span>有 {{ welcomeWarnCount }} 条告警 · 打开实时控制台</span>
            </button>
          </div>

          <div
            v-if="!loadingMessages && activeMessages.length"
            ref="messagesContent"
            class="messages-list-shell"
          >
            <ChatLoadError
              v-if="activeSessionPagination?.error"
              class="history-load-error"
              :message="tm('history.loadEarlierFailed')"
              :loading="activeSessionPagination.loading"
              @retry="retryCurrentSessionLoad"
            />
            <ChatMessageList
              ref="messageListRef"
              v-model:edit-draft="messageEditDraft"
              :messages="activeMessages"
              :session-key="currSessionId"
              :scroll-container="messagesContainer"
              :pinned-to-bottom="shouldStickToBottom && !autoScrollPaused"
              :suspend-anchor-compensation="suppressAutoScroll"
              :is-dark="isDark"
              :is-streaming="
                Boolean(currSessionId && isSessionRunning(currSessionId))
              "
              :enable-edit="
                !Boolean(currSessionId && isSessionRunning(currSessionId))
              "
              enable-regenerate
              enable-thread-selection
              :manage-refs-sidebar="false"
              :editing-message-id="editingMessage?.id || null"
              :saving-edit="savingMessageEdit"
              @open-edit="openMessageEdit"
              @cancel-edit="cancelMessageEdit"
              @save-edit="saveMessageEdit"
              @regenerate="handleRegenerateMessage"
              @regenerate-with-model="handleRegenerateMessage"
              @select-bot-text="handleBotTextSelection"
              @open-thread="openThreadPanel"
              @open-reasoning="openReasoningPanel"
              @open-refs="openRefsSidebar"
              @button-click="handleButtonClick"
              @scroll-to-message="scrollToMessage"
            />
          </div>
        </section>

        <section ref="composerShell" class="composer-shell">
          <div
            v-if="!isEmptyChat && activeMessages.length"
            class="chat-progressive-blur"
            aria-hidden="true"
          >
            <span class="blur-layer blur-layer--1" />
            <span class="blur-layer blur-layer--2" />
            <span class="blur-layer blur-layer--3" />
            <span class="blur-layer blur-layer--4" />
            <span class="blur-layer__tint" />
          </div>
          <div
            v-if="returnReadingAnchor"
            class="return-reading-pill"
            role="status"
            aria-live="polite"
          >
            <button
              type="button"
              class="return-reading-pill__action"
              @click="returnToReadingPosition"
            >
              <v-icon size="15" aria-hidden="true">mdi-arrow-u-left-top</v-icon>
              <span>{{ tm("history.returnToReadingPosition") }}</span>
            </button>
            <button
              type="button"
              class="return-reading-pill__dismiss"
              :aria-label="tm('history.dismissReturnPosition')"
              :title="tm('history.dismissReturnPosition')"
              @click="returnReadingAnchor = null"
            >
              <v-icon size="14" aria-hidden="true">mdi-close</v-icon>
            </button>
          </div>
          <div
            v-if="activeStreamLifecycle.phase !== 'idle'"
            class="stream-lifecycle-pill"
            :class="`is-${activeStreamLifecycle.phase}`"
            role="status"
            aria-live="polite"
          >
            <span
              class="stream-lifecycle-pill__dot"
              aria-hidden="true"
            />
            <span class="stream-lifecycle-pill__label">
              {{ streamLifecycleLabel }}
            </span>
            <button
              v-if="activeStreamLifecycle.phase === 'failed'"
              type="button"
              class="stream-lifecycle-pill__retry"
              @click="retryFailedStream"
            >
              {{ tm("actions.retry") }}
            </button>
            <button
              v-if="activeStreamLifecycle.phase === 'failed'"
              type="button"
              class="stream-lifecycle-pill__dismiss"
              :aria-label="tm('commandSuggestion.close')"
              @click="dismissStreamError"
            >
              <v-icon size="14" aria-hidden="true">mdi-close</v-icon>
            </button>
          </div>
          <button
            v-if="isAwayFromBottom && !shouldStickToBottom"
            class="scroll-to-bottom"
            type="button"
            :aria-label="tm('actions.scrollToBottom')"
            :title="tm('actions.scrollToBottom')"
            @click="scrollToBottom(true)"
          >
            <span
              v-if="currSessionId && isSessionRunning(currSessionId)"
              class="scroll-running-dots"
              aria-hidden="true"
            >
              <span v-for="dot in 3" :key="dot" />
            </span>
            <ArrowDown
              v-else
              :size="20"
              :stroke-width="1.75"
              aria-hidden="true"
            />
          </button>
          <ChatInput
            ref="inputRef"
            v-model:prompt="draft"
            :staged-images-url="stagedImagesUrl"
            :staged-audio-url="stagedAudioUrl"
            :staged-files="stagedNonImageFiles"
            :disabled="sending"
            :is-recording="isRecording"
            :is-recording-requesting="isRecordingRequesting"
            :is-running="
              Boolean(currSessionId && isSessionRunning(currSessionId))
            "
            :token-usage="tokenUsageIndicator"
            :session-id="currSessionId || null"
            :current-session="currentSession"
            :reply-to="chatInputReplyTarget"
            :send-shortcut="sendShortcut"
            :show-provider-selector="false"
            :failed-uploads="failedUploadViews"
            :active-uploads="activeUploadViews"
            :placeholder="
              activeProject ? tm('input.projectPlaceholder') : undefined
            "
            @send="sendCurrentMessage"
            @stop="stopCurrentSession"
            @remove-image="removeImage"
            @remove-audio="removeAudio"
            @remove-file="removeFile"
            @retry-failed-upload="retryFailedUpload"
            @discard-failed-upload="discardFailedUpload"
            @cancel-active-upload="cancelActiveUpload"
            @start-recording="startRecording"
            @stop-recording="stopRecording"
            @cancel-recording="cancelRecording"
            @paste-image="handlePaste"
            @file-select="handleFilesSelected"
            @clear-reply="replyTarget = null"
          />
        </section>
      </div>
    </main>

    <div
      v-if="threadSelection.visible"
      class="thread-selection-action"
      :style="{
        left: `${threadSelection.left}px`,
        top: `${threadSelection.top}px`,
      }"
    >
      <button
        class="thread-selection-button"
        type="button"
        @click="createThreadFromSelection"
      >
        {{ tm("thread.askInThread") }}
      </button>
    </div>

    <ProjectDialog
      v-model="projectDialogOpen"
      :project="editingProject"
      :error-message="projectDialogError"
      :saving="savingProject"
      @save="saveProject"
    />
    <v-dialog v-model="sessionTitleDialogOpen" max-width="420">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{ tm("conversation.editDisplayName") }}
        </v-card-title>
        <v-card-text>
          <v-text-field
            v-model="sessionTitleDraft"
            :label="tm('conversation.displayName')"
            variant="outlined"
            density="comfortable"
            hide-details
            autofocus
            @keydown.enter="saveSessionTitleDialog"
          />
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="sessionTitleDialogOpen = false">
            {{ t("core.common.cancel") }}
          </v-btn>
          <v-btn
            color="primary"
            variant="tonal"
            :loading="savingSessionTitle"
            @click="saveSessionTitleDialog"
          >
            {{ t("core.common.save") }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <ThreadPanel
      v-model="threadPanelOpen"
      :thread="activeThread"
      :is-dark="isDark"
      :deleting="deletingThread"
      :get-provider-selection="getSelectedProviderSelection"
      @delete="deleteThread"
    />
    <ReasoningSidebar
      v-model="reasoningPanelOpen"
      :parts="activeReasoningParts"
      :is-dark="isDark"
    />
    <RefsSidebar v-model="refsSidebarOpen" :refs="selectedRefs" />
    <WorkspaceFilesPanel
      :model-value="chatHeader.workspaceFilesOpen"
      :project-id="activeProject?.project_id || ''"
      :workspace-type="activeProject?.workspace_type || 'session'"
      :session-id="
        sessionProject?.project_id === activeProject?.project_id
          ? currSessionId || undefined
          : undefined
      "
      @update:model-value="chatHeader.SET_WORKSPACE_FILES_OPEN"
    />
    <ChatCompanionDrawer
      :model-value="shellBus.companionDrawerOpen"
      @update:model-value="shellBus.toggleCompanionDrawer"
      @quote-to-input="insertCompanionQuote"
    />
  </div>
</template>

<script setup lang="ts">
import {
  computed,
  defineAsyncComponent,
  markRaw,
  nextTick,
  onBeforeUnmount,
  onMounted,
  onUnmounted,
  provide,
  reactive,
  ref,
  watch,
} from "vue";
import { useRoute, useRouter } from "vue-router";
import { useDisplay } from "vuetify";
import { isAxiosError } from "axios";
import {
  ArrowDown,
  PanelLeft,
  Pencil,
  SlidersHorizontal,
  SquarePen,
  Trash2,
} from "@lucide/vue";
import { chatApi, providerApi } from "@/api/v1";
import ChatSettingsDialog from "@/components/chat/ChatSettingsDialog.vue";
import ChatToolbarContext from "@/components/chat/ChatToolbarContext.vue";
import ProjectDialog, {
  type ProjectFormData,
} from "@/components/chat/ProjectDialog.vue";
import ProjectList, { type Project } from "@/components/chat/ProjectList.vue";
import ProjectView from "@/components/chat/ProjectView.vue";
import ChatInput from "@/components/chat/ChatInput.vue";
import ChatMessageList from "@/components/chat/ChatMessageList.vue";
import type { RegenerateModelSelection } from "@/components/chat/RegenerateMenu.vue";
import ChatLoadError from "@/components/chat/ChatLoadError.vue";
import ReasoningSidebar from "@/components/chat/ReasoningSidebar.vue";
import ChatCompanionDrawer from "@/components/chat/ChatCompanionDrawer.vue";
import ThreadPanel from "@/components/chat/ThreadPanel.vue";
import WorkspaceFilesPanel from "@/components/chat/WorkspaceFilesPanel.vue";
import RefsSidebar from "@/components/chat/message_list_comps/RefsSidebar.vue";
import {
  useSessions,
  type Session,
  type SessionDeleteResult,
} from "@/composables/useSessions";
import {
  messageBlocks as buildMessageBlocks,
  useMessages,
  type ChatRecord,
  type ChatThread,
  type MessagePart,
  type TransportMode,
} from "@/composables/useMessages";
import { useMediaHandling, type StagedFileInfo } from "@/composables/useMediaHandling";
import { useRecording } from "@/composables/useRecording";
import { useProjects } from "@/composables/useProjects";
import { useDragUpload } from "@/composables/useDragUpload";
import { useDelayedLoading } from "@/utils/livingMotion";
import { useProviderModelSelection } from "@/composables/useProviderModelSelection";
import { useChatHeaderStore } from "@/stores/chatHeader";
import { useHeaderContextStore } from "@/stores/headerContext";
import { useShellBusStore } from "@/stores/shellBus";
import { useMobileDrawerStore } from "@/stores/mobileDrawer";
import { useCustomizerStore } from "@/stores/customizer";
const ProviderChatCompletionPanel = defineAsyncComponent(
  () => import("@/components/provider/ProviderChatCompletionPanel.vue"),
);
import { useI18n, useModuleI18n } from "@/i18n/composables";
import { askForConfirmation, useConfirmDialog } from "@/utils/confirmDialog";
import {
  contextLimit,
  formatTokenCount,
  type ProviderModelMetadata,
  type ProviderMetadataSource,
} from "@/utils/providerMetadata";
import { useToast } from "@/utils/toast";
import {
  clearChatDraftIfMatches,
  clearInMemoryChatDrafts,
  migrateChatDraft,
  readChatDraft,
  resolveChatDraftScope,
  writeChatDraft,
} from "@/utils/chatDraftStorage.mjs";
import {
  getAuthGeneration,
  isCurrentAuthGeneration,
  observeSession,
} from "@/utils/sessionBoundary";
import {
  shouldShowReturnToReadingPill,
  type ReadingPositionAnchor,
} from "@/components/chat/chatScrollWindow";

const props = withDefaults(
  defineProps<{ chatboxMode?: boolean; active?: boolean }>(),
  {
    chatboxMode: false,
    active: true,
  },
);

const route = useRoute();
const router = useRouter();
const chatHeader = useChatHeaderStore();
const headerContext = useHeaderContextStore();
const shellBus = useShellBusStore();
const mobileDrawer = useMobileDrawerStore();

/* Project the chat toolbar context (model selector + session title) into the
   top toolbar only while the chat page is actually visible. */
watch(
  () => props.active,
  (active) => {
    headerContext.SET_COMPONENT(active ? markRaw(ChatToolbarContext) : null);
    if (!active) {
      shellBus.toggleCompanionDrawer(false);
    }
  },
  { immediate: true },
);
onUnmounted(() => {
  headerContext.SET_COMPONENT(null);
  shellBus.toggleCompanionDrawer(false);
});
const customizer = useCustomizerStore();
const { t } = useI18n();
const { tm } = useModuleI18n("features/chat");
const confirmDialog = useConfirmDialog();
const toast = useToast();
const {
  sessions,
  sessionsPagination,
  currSessionId,
  getSessions,
  newSession,
  newChat,
  deleteSession,
  batchDeleteSessions,
  updateSessionTitle,
} = useSessions(props.chatboxMode);
const {
  projects,
  selectedProjectId,
  getProjects,
  createProject,
  updateProject,
  deleteProject: deleteProjectById,
  addSessionToProject,
  getProjectSessions,
} = useProjects();

const {
  stagedFiles,
  stagedImagesUrl,
  stagedAudioUrl,
  stagedNonImageFiles,
  failedUploadViews,
  activeUploadViews,
  processAndUploadImage,
  processAndUploadFile,
  handlePaste,
  removeImage,
  removeAudio,
  removeFile,
  retryFailedUpload,
  discardFailedUpload,
  cancelActiveUpload,
  clearStaged,
  consumeStagedFiles,
  clearAllStagedForAuthChange,
  cleanupMediaCache,
} = useMediaHandling({
  sessionKey: () => currSessionId.value || "__new__",
});

const { isDragging, dragEvents } = useDragUpload((files) => {
  if (isProviderWorkspace.value) return;
  handleFilesSelected(files);
});

type WorkspaceView = "chat" | "providers";

interface TokenProviderConfig extends ProviderMetadataSource {
  id: string;
  enable?: boolean;
}

const activeWorkspace = ref<WorkspaceView>("chat");
const projectDialogOpen = ref(false);
const editingProject = ref<Project | null>(null);
const projectDialogError = ref("");
const savingProject = ref(false);
const sessionTitleDialogOpen = ref(false);
const sessionTitleDraft = ref("");
const editingSessionTitleId = ref("");
const refreshProjectSessionsAfterTitleSave = ref(false);
const savingSessionTitle = ref(false);
const messageEditDraft = ref("");
const editingMessage = ref<ChatRecord | null>(null);
const savingMessageEdit = ref(false);
const projectSessions = ref<Session[]>([]);
const projectSessionsById = ref<Record<string, Session[]>>({});
const loadingProjectSessionIds = ref<string[]>([]);
const loadingSessions = ref(false);
let activeDraftScope: string | null = resolveChatDraftScope();
let draftSessionEnded = false;
const draft = ref(
  readChatDraft(currSessionId.value, { scope: activeDraftScope }),
);
const tokenProviderConfigs = ref<TokenProviderConfig[]>([]);
const tokenModelMetadata = ref<Record<string, ProviderModelMetadata>>({});
const selectedTokenProviderId = ref("");
const messagesContainer = ref<HTMLElement | null>(null);
const sidebarContent = ref<HTMLElement | null>(null);
const sidebarProjects = ref<InstanceType<typeof ProjectList> | null>(null);
const sidebarProjectElement = computed<HTMLElement | null>(
  () => sidebarProjects.value?.$el || null,
);
const messagesContent = ref<HTMLElement | null>(null);
const messageListRef = ref<InstanceType<typeof ChatMessageList> | null>(null);
const composerShell = ref<HTMLElement | null>(null);
const inputRef = ref<InstanceType<typeof ChatInput> | null>(null);
const shouldStickToBottom = ref(true);
const autoScrollPaused = ref(false);
const suppressAutoScroll = ref(false);
const LOAD_EARLIER_SCROLL_THRESHOLD = 120;
const isAwayFromBottom = ref(false);
let lastMessagesScrollTop = 0;
let lastMessagesScrollHeight = 0;
let lastMessagesClientHeight = 0;
let touchScrollY = 0;
let scrollIntent = 0;
let autoScrollFrame: number | null = null;
let quoteJumpSeq = 0;
let quoteJumpUserScrolled = false;
let quoteJumpSavedStick: boolean | null = null;
let activeQuoteJumpCancel: (() => void) | null = null;
let activeSendSeq = 0;
const replyTarget = ref<ChatRecord | null>(null);
const threadPanelOpen = ref(false);
const activeThread = ref<ChatThread | null>(null);
const reasoningPanelOpen = ref(false);
const activeReasoningTarget = ref<{
  message: ChatRecord;
  blockIndex: number;
} | null>(null);
const deletingThread = ref(false);
const refsSidebarOpen = ref(false);
const selectedRefs = ref<Record<string, unknown> | null>(null);
const threadSelection = reactive<{
  visible: boolean;
  left: number;
  top: number;
  message: ChatRecord | null;
  selectedText: string;
}>({
  visible: false,
  left: 0,
  top: 0,
  message: null,
  selectedText: "",
});
const settingsOpen = ref(false);
const enableStreaming = ref(true);
const enableReasoning = ref(true);
const sendShortcut = ref<"enter" | "shift_enter">("enter");
const DRAFT_SAVE_DELAY_MS = 300;
let activeDraftSessionId = currSessionId.value;
let draftSaveTimer: number | null = null;
let sessionObserver: { check: () => boolean; dispose: () => void } | null = null;
let chatResizeObserver: ResizeObserver | null = null;
const {
  isRecording,
  isRequesting: isRecordingRequesting,
  startRecording: startRecorder,
  stopRecording: stopRecorder,
  cancelRecording: cancelRecorder,
} = useRecording();
const { smAndDown: isMobile } = useDisplay();

const isSidebarCollapsed = computed(
  () => !isMobile.value && customizer.chatSidebarCollapsed,
);
const isProviderWorkspace = computed(
  () => activeWorkspace.value === "providers",
);

function toggleChatSidebar() {
  if (isMobile.value) {
    mobileDrawer.SET(false);
    return;
  }
  customizer.SET_CHAT_SIDEBAR_COLLAPSED(!customizer.chatSidebarCollapsed);
}

const activeReasoningParts = computed<MessagePart[]>(() => {
  if (!activeReasoningTarget.value) return [];
  const blocks = buildMessageBlocks(
    activeReasoningTarget.value.message.content || { type: "bot", message: [] },
  );
  const block = blocks[activeReasoningTarget.value.blockIndex];
  return block?.kind === "thinking" ? block.parts : [];
});

watch(reasoningPanelOpen, (open) => {
  if (!open) {
    activeReasoningTarget.value = null;
  }
});

const {
  loadingMessages,
  sending,
  loadedSessions,
  sessionDetails,
  sessionProjects,
  activeMessages,
  paginationBySession,
  isSessionRunning,
  getSessionStreamLifecycle,
  clearSessionStreamError,
  isUserMessage,
  messageParts,
  loadSessionMessages,
  loadEarlierMessages,
  ensureSessionMediaResolved,
  registerLocalBlobUrl,
  releaseSession,
  releaseAllSessions,
  createLocalExchange,
  sendMessageStream,
  sendButtonInteraction,
  editMessage,
  continueEditedMessage,
  regenerateMessage,
  stopSession,
} = useMessages({
  currentSessionId: currSessionId,
  onSessionsChanged: getSessions,
  onStreamUpdate: (sessionId) => {
    if (sessionId === currSessionId.value && shouldStickToBottom.value) {
      scrollToBottom();
    }
  },
});

const activeSessionPagination = computed(() =>
  currSessionId.value ? paginationBySession[currSessionId.value] : undefined,
);

const showMessagesProgress = useDelayedLoading(
  () => loadingMessages.value || Boolean(activeSessionPagination.value?.loading),
);
const showSessionsProgress = useDelayedLoading(() => sessionsPagination.loading);

function handleButtonClick(payload: {
  message: ChatRecord;
  callbackData: string;
}) {
  if (!currSessionId.value) return;
  sendButtonInteraction({
    sessionId: currSessionId.value,
    sourceMessageId: payload.message.id,
    callbackData: payload.callbackData,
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

watch(draft, (value) => {
  if (draftSaveTimer !== null) window.clearTimeout(draftSaveTimer);
  if (draftSessionEnded) {
    draftSaveTimer = null;
    return;
  }
  const sessionId = activeDraftSessionId;
  const capturedScope = activeDraftScope;
  const capturedGen = getAuthGeneration();
  draftSaveTimer = window.setTimeout(() => {
    draftSaveTimer = null;
    if (
      draftSessionEnded ||
      capturedScope !== activeDraftScope ||
      !isCurrentAuthGeneration(capturedGen)
    ) {
      return;
    }
    if (resolveChatDraftScope() !== capturedScope) {
      return;
    }
    writeChatDraft(sessionId, value, {
      scope: capturedScope,
      authGeneration: capturedGen,
    });
  }, DRAFT_SAVE_DELAY_MS);
});

const returnReadingAnchor = ref<ReadingPositionAnchor | null>(null);

const activeStreamLifecycle = computed(() =>
  currSessionId.value
    ? getSessionStreamLifecycle(currSessionId.value)
    : { phase: "idle" as const, error: null },
);

const streamLifecycleLabel = computed(() => {
  switch (activeStreamLifecycle.value.phase) {
    case "thinking":
      return tm("streamStatus.thinking");
    case "tool":
      return tm("streamStatus.waitingTool");
    case "generating":
      return tm("streamStatus.generating");
    case "reconnecting":
      return tm("streamStatus.reconnecting");
    case "failed":
      return tm("streamStatus.failed");
    default:
      return "";
  }
});

function dismissStreamError() {
  if (currSessionId.value) {
    clearSessionStreamError(currSessionId.value);
  }
}

async function retryFailedStream() {
  const sessionId = currSessionId.value;
  if (!sessionId) return;
  clearSessionStreamError(sessionId);
  const messages = activeMessages.value;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const candidate = messages[i];
    if (!isUserMessage(candidate)) {
      await handleRegenerateMessage(candidate);
      return;
    }
  }
  await loadSessionMessages(sessionId, true, true);
}

async function returnToReadingPosition() {
  const anchor = returnReadingAnchor.value;
  if (!anchor) return;
  returnReadingAnchor.value = null;
  let targetStart = anchor.windowStart;
  let targetEnd = anchor.windowEnd;
  if (anchor.messageId) {
    const resolvedIdx = activeMessages.value.findIndex(
      (msg) => msg.id != null && String(msg.id) === anchor.messageId,
    );
    if (resolvedIdx >= 0 && (resolvedIdx < targetStart || resolvedIdx >= targetEnd)) {
      const span = Math.max(1, targetEnd - targetStart);
      const offsetInWindow = Math.max(0, Math.min(span - 1, anchor.index - anchor.windowStart));
      targetStart = Math.max(0, resolvedIdx - offsetInWindow);
      targetEnd = Math.min(activeMessages.value.length, targetStart + span);
      if (resolvedIdx >= targetEnd) {
        targetEnd = Math.min(activeMessages.value.length, resolvedIdx + 1);
        targetStart = Math.max(0, targetEnd - span);
      }
    }
  }
  if (messageListRef.value?.setVisibleWindow) {
    await messageListRef.value.setVisibleWindow(targetStart, targetEnd);
  }
  await nextTick();
  const container = messagesContainer.value;
  if (anchor.messageId && container) {
    const escapedId =
      typeof CSS !== "undefined" && typeof CSS.escape === "function"
        ? CSS.escape(anchor.messageId)
        : anchor.messageId.replace(/["\\]/g, "\\$&");
    const targetEl = container.querySelector<HTMLElement>(
      `[data-message-id="${escapedId}"]`,
    );
    if (targetEl) {
      targetEl.scrollIntoView({ behavior: "auto", block: "center" });
      return;
    }
  }
  if (container && Number.isFinite(anchor.scrollTop)) {
    container.scrollTop = Math.max(0, anchor.scrollTop);
  }
}

watch(currSessionId, (sessionId) => {
  quoteJumpSeq += 1;
  activeQuoteJumpCancel?.();
  activeQuoteJumpCancel = null;
  quoteJumpSavedStick = null;
  returnReadingAnchor.value = null;
  cancelRecorder();
  if (activeDraftSessionId !== sessionId) {
    flushDraft();
  }
  activeDraftSessionId = sessionId;
  const liveScope = resolveChatDraftScope();
  if (liveScope !== activeDraftScope) {
    activeDraftScope = liveScope;
  }
  draft.value = readChatDraft(sessionId, {
    scope: activeDraftScope,
    authGeneration: getAuthGeneration(),
  });
});

const isDark = computed(() => customizer.uiTheme === "PurpleThemeDark");
const canSend = computed(
  () =>
    Boolean(draft.value.trim() || stagedFiles.value.length) && !sending.value,
);
const currentSession = computed(
  () =>
    sessions.value.find(
      (session) => session.session_id === currSessionId.value,
    ) ||
    projectSessions.value.find(
      (session) => session.session_id === currSessionId.value,
    ) ||
    Object.values(projectSessionsById.value)
      .flat()
      .find((session) => session.session_id === currSessionId.value) ||
    sessionDetails[currSessionId.value] ||
    null,
);
const sessionProject = computed(() =>
  currSessionId.value ? sessionProjects[currSessionId.value] : null,
);
const sidebarSessions = computed(() => {
  const current = currentSession.value;
  if (
    current &&
    !sessionProject.value &&
    !sessions.value.some((session) => session.session_id === current.session_id)
  ) {
    return [current, ...sessions.value];
  }
  return sessions.value;
});
const currentSessionTitle = computed(() =>
  currentSession.value ? sessionTitle(currentSession.value) : "",
);
const selectedProject = computed(
  () =>
    projects.value.find(
      (project) => project.project_id === selectedProjectId.value,
    ) || null,
);
const activeProject = computed(() => {
  if (isProviderWorkspace.value) return null;
  if (selectedProject.value) return selectedProject.value;
  const projectId = sessionProject.value?.project_id;
  return (
    projects.value.find((project) => project.project_id === projectId) || null
  );
});
const isEmptyChat = computed(
  () =>
    !isProviderWorkspace.value &&
    !selectedProject.value &&
    !loadingMessages.value &&
    !activeMessages.value.length,
);
const chatHeaderTitle = computed(
  () => currentSessionTitle.value || selectedProject.value?.title || "",
);
const chatHeaderSubtitle = computed(() =>
  currentSessionTitle.value
    ? sessionProject.value?.title || selectedProject.value?.title || ""
    : "",
);
const chatInputReplyTarget = computed(() =>
  replyTarget.value?.id == null
    ? null
    : {
        messageId: replyTarget.value.id,
        selectedText: replyPreview(replyTarget.value.id, ""),
      },
);
const currentTokenProvider = computed(() => {
  const selectedProvider = tokenProviderConfigs.value.find(
    (provider) => provider.id === selectedTokenProviderId.value,
  );
  return selectedProvider || tokenProviderConfigs.value[0] || null;
});
const currentTokenMetadata = computed(() => {
  const model = currentTokenProvider.value?.model;
  return model ? tokenModelMetadata.value[model] || null : null;
});
const latestContextTokens = computed(() => {
  for (let index = activeMessages.value.length - 1; index >= 0; index -= 1) {
    const message = activeMessages.value[index];
    if (isUserMessage(message)) continue;
    const stats = message.content?.agentStats;
    if (!stats) continue;
    if (stats.current_context_tokens != null) {
      return readTokenCount(stats.current_context_tokens);
    }
    const usage = stats.token_usage;
    if (!usage) continue;
    return (
      readTokenCount(usage.input_other) +
      readTokenCount(usage.input_cached) +
      readTokenCount(usage.output)
    );
  }
  return 0;
});
const tokenUsageIndicator = computed(() => {
  const used = latestContextTokens.value;
  const limit = contextLimit(
    currentTokenProvider.value,
    currentTokenMetadata.value,
  );
  if (used <= 0 || limit <= 0) return null;

  const percent = (used / limit) * 100;
  return {
    used,
    limit,
    percent: Math.min(100, Math.max(0, percent)),
    tooltip: tm("tokenUsage.tooltip", {
      used: formatTokenCount(used),
      limit: formatTokenCount(limit),
      percent: formatUsagePercent(percent),
    }),
  };
});

function getSelectedProviderSelection() {
  const inputSelection = inputRef.value?.getCurrentSelection();
  if (
    currentProviderId.value &&
    inputSelection?.providerId === currentProviderId.value
  ) {
    selectedTokenProviderId.value = inputSelection.providerId;
    return inputSelection;
  }
  selectedTokenProviderId.value = currentProviderId.value;
  return {
    providerId: currentProviderId.value,
    modelName: currentModelName.value,
  };
}

const {
  selectedProviderId: currentProviderId,
  selectedModelName: currentModelName,
  setSelection: setProviderSelection,
} = useProviderModelSelection();

const SESSION_PROVIDER_STORAGE_PREFIX = "chat.sessionProvider.";

function readSessionProviderSelection(sessionId: string) {
  try {
    const raw = localStorage.getItem(
      SESSION_PROVIDER_STORAGE_PREFIX + sessionId,
    );
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed.providerId === "string" && parsed.providerId) {
      return {
        providerId: parsed.providerId,
        modelName: typeof parsed.modelName === "string" ? parsed.modelName : "",
      };
    }
  } catch {
    // Ignore corrupted entries.
  }
  return null;
}

function writeSessionProviderSelection(
  sessionId: string,
  selection: { providerId?: string; modelName?: string } | null,
) {
  if (!sessionId) return;
  try {
    if (!selection?.providerId) {
      localStorage.removeItem(SESSION_PROVIDER_STORAGE_PREFIX + sessionId);
      return;
    }
    localStorage.setItem(
      SESSION_PROVIDER_STORAGE_PREFIX + sessionId,
      JSON.stringify({
        providerId: selection.providerId,
        modelName: selection.modelName || "",
      }),
    );
  } catch {
    // Session model persistence must not block chat flows.
  }
}

// Remember the model picked by the user for the active session.
watch([currentProviderId, currentModelName], ([providerId, modelName]) => {
  writeSessionProviderSelection(currSessionId.value, {
    providerId,
    modelName,
  });
});

provide("isDark", isDark);

watch(
  [chatHeaderTitle, chatHeaderSubtitle, activeProject],
  ([title, subtitle, project]) => {
    chatHeader.SET_CONTEXT({
      title,
      subtitle,
      projectId: project?.project_id,
    });
  },
  { immediate: true },
);

watch(
  () => chatHeader.workspaceFilesOpen,
  (open) => {
    if (!open) return;
    threadSelection.visible = false;
    threadPanelOpen.value = false;
    activeThread.value = null;
    reasoningPanelOpen.value = false;
    activeReasoningTarget.value = null;
    refsSidebarOpen.value = false;
    selectedRefs.value = null;
    shellBus.toggleCompanionDrawer(false);
  },
);

watch(
  () => shellBus.companionDrawerOpen,
  (open) => {
    if (!open) return;
    threadSelection.visible = false;
    threadPanelOpen.value = false;
    activeThread.value = null;
    reasoningPanelOpen.value = false;
    activeReasoningTarget.value = null;
    refsSidebarOpen.value = false;
    selectedRefs.value = null;
    chatHeader.SET_WORKSPACE_FILES_OPEN(false);
  },
);

const welcomeWhisperText = computed(() => {
  const hour = new Date().getHours();
  if (hour < 5) return "深夜栖息";
  if (hour < 11) return "晨光微醒";
  if (hour < 18) return "午后日暖";
  return "夜灯静读";
});

const welcomeWarnCount = computed(() =>
  shellBus.pulse.warnCount > 0 ? shellBus.pulse.warnCount : 0,
);

function openConsoleFromWelcome() {
  shellBus.toggleConsoleDrawer(true);
}

function insertCompanionQuote(snippet: string) {
  const clean = snippet.trim();
  if (!clean) return;
  draft.value = draft.value.trim()
    ? `${draft.value.trimEnd()}\n${clean} `
    : `${clean} `;
  void nextTick(() => {
    inputRef.value?.focusInput?.();
  });
}

onMounted(async () => {
  sessionObserver = observeSession((authenticated) => {
    if (draftSaveTimer !== null) {
      window.clearTimeout(draftSaveTimer);
      draftSaveTimer = null;
    }
    activeSendSeq += 1;
    quoteJumpSeq += 1;
    activeQuoteJumpCancel?.();
    activeQuoteJumpCancel = null;
    quoteJumpSavedStick = null;
    cancelRecorder();
    clearAllStagedForAuthChange();
    releaseAllSessions();
    closeSecondaryPanels();
    draftSessionEnded = !authenticated;
    activeDraftScope = null;
    clearInMemoryChatDrafts();
    draft.value = "";
    replyTarget.value = null;
    editingMessage.value = null;
    if (authenticated) {
      activeDraftScope = resolveChatDraftScope();
      draft.value = readChatDraft(activeDraftSessionId, {
        scope: activeDraftScope,
        authGeneration: getAuthGeneration(),
      });
    }
  });
  window.addEventListener("beforeunload", flushDraft);
  if (typeof ResizeObserver !== "undefined") {
    chatResizeObserver = new ResizeObserver((entries) => {
      if (
        entries.some(
          (entry) =>
            entry.target === sidebarContent.value ||
            entry.target === sidebarProjectElement.value,
        )
      ) {
        loadMoreSessions();
      }
      const container = messagesContainer.value;
      if (!container) return;
      let composerResized = false;
      let messagesResized = false;
      for (const entry of entries) {
        if (entry.target === composerShell.value) {
          composerResized = true;
          const height = Math.ceil(entry.target.getBoundingClientRect().height);
          container.style.setProperty("--chat-composer-height", `${height}px`);
        }
        if (entry.target === messagesContent.value) {
          messagesResized = true;
        }
      }
      if (!composerResized && !messagesResized) return;

      if (
        !suppressAutoScroll.value &&
        shouldStickToBottom.value &&
        !autoScrollPaused.value
      ) {
        scrollToBottom();
      } else {
        isAwayFromBottom.value =
          container.scrollHeight -
            container.scrollTop -
            container.clientHeight >
          2;
      }
    });
    if (composerShell.value) chatResizeObserver.observe(composerShell.value);
    if (sidebarContent.value) chatResizeObserver.observe(sidebarContent.value);
    if (sidebarProjectElement.value)
      chatResizeObserver.observe(sidebarProjectElement.value);
    if (messagesContent.value)
      chatResizeObserver.observe(messagesContent.value);
  }

  loadingSessions.value = true;
  try {
    await Promise.all([getSessions(), getProjects(), loadTokenProviders()]);
    const routeSessionId = getRouteSessionId();
    if (routeSessionId === "models") {
      activeWorkspace.value = "providers";
    } else if (routeSessionId) {
      await selectSession(routeSessionId, false);
    }
  } finally {
    loadingSessions.value = false;
  }
});

onBeforeUnmount(() => {
  quoteJumpSeq += 1;
  activeQuoteJumpCancel?.();
  activeQuoteJumpCancel = null;
  quoteJumpSavedStick = null;
  activeSendSeq += 1;
  flushDraft();
  sessionObserver?.dispose();
  sessionObserver = null;
  window.removeEventListener("beforeunload", flushDraft);
  chatResizeObserver?.disconnect();
  if (autoScrollFrame !== null) {
    window.cancelAnimationFrame(autoScrollFrame);
    autoScrollFrame = null;
  }
  chatHeader.CLEAR_CONTEXT();
  clearAllStagedForAuthChange();
  cleanupMediaCache();
});

watch(
  [composerShell, messagesContent, sidebarContent, sidebarProjectElement],
  (elements, previousElements) => {
    if (!chatResizeObserver) return;
    for (const element of previousElements) {
      if (element) chatResizeObserver.unobserve(element);
    }
    for (const element of elements) {
      if (element) chatResizeObserver.observe(element);
    }
  },
  { flush: "post" },
);

watch(
  [() => sessionsPagination.loading, () => mobileDrawer.open],
  () => loadMoreSessions(),
  { flush: "post" },
);

watch(
  () => route.params.conversationId,
  async () => {
    const routeSessionId = getRouteSessionId();
    if (routeSessionId === "models") {
      activeWorkspace.value = "providers";
      return;
    }
    if (routeSessionId && routeSessionId !== currSessionId.value) {
      showChatWorkspace();
      selectedProjectId.value = null;
      await selectSession(routeSessionId, false);
    } else if (!routeSessionId && currSessionId.value) {
      showChatWorkspace();
      currSessionId.value = "";
    }
  },
);

watch(activeMessages, () => {
  if (!suppressAutoScroll.value && shouldStickToBottom.value) {
    scrollToBottom();
  }
});

function getRouteSessionId() {
  const raw = route.params.conversationId;
  return Array.isArray(raw) ? raw[0] : raw || "";
}

function basePath() {
  return props.chatboxMode ? "/chatbox" : "/chat";
}

function closeSecondaryPanels() {
  threadSelection.visible = false;
  threadPanelOpen.value = false;
  activeThread.value = null;
  reasoningPanelOpen.value = false;
  activeReasoningTarget.value = null;
  refsSidebarOpen.value = false;
  selectedRefs.value = null;
  chatHeader.SET_WORKSPACE_FILES_OPEN(false);
}

function showChatWorkspace() {
  activeWorkspace.value = "chat";
}

function sessionTitle(session: Session) {
  return session.display_name?.trim() || tm("conversation.newConversation");
}

function railSessionBadge(session: Session, index: number) {
  const custom = session.display_name?.trim();
  if (!custom) return String(index + 1);
  const cleaned = custom.replace(/^[\s"'「『【\[(#*·•\-–—]+/, "") || custom;
  const first = Array.from(cleaned)[0] || String(index + 1);
  return /^[a-z]$/.test(first) ? first.toUpperCase() : first;
}

function syncSelectedTokenProvider() {
  if (typeof window === "undefined") return;
  try {
    selectedTokenProviderId.value =
      localStorage.getItem("selectedProvider") || "";
  } catch {
    selectedTokenProviderId.value = "";
  }
}

async function loadTokenProviders() {
  syncSelectedTokenProvider();
  try {
    const response = await providerApi.listByProviderType("chat_completion");
    if (response.data.status === "ok") {
      tokenModelMetadata.value = ((response.data as any).model_metadata ||
        {}) as Record<string, ProviderModelMetadata>;
      tokenProviderConfigs.value = (
        (response.data.data || []) as unknown as TokenProviderConfig[]
      ).filter((provider) => provider.enable !== false);
    }
  } catch (error) {
    console.error("Failed to load provider context metadata:", error);
  }
}

function readTokenCount(value: unknown) {
  const count = Number(value || 0);
  return Number.isFinite(count) && count > 0 ? count : 0;
}

function formatUsagePercent(value: number) {
  if (!Number.isFinite(value) || value <= 0) return "0";
  if (value >= 10) return String(Math.round(value));
  if (value >= 1) return String(Math.round(value * 10) / 10);
  return String(Math.round(value * 100) / 100);
}

async function startNewChat() {
  showChatWorkspace();
  selectedProjectId.value = null;
  replyTarget.value = null;
  newChat();
  await focusChatInput();
}

function openCreateProjectDialog() {
  editingProject.value = null;
  projectDialogError.value = "";
  projectDialogOpen.value = true;
}

function openEditProjectDialog(project: Project) {
  editingProject.value = project;
  projectDialogError.value = "";
  projectDialogOpen.value = true;
}

async function selectProject(projectId: string) {
  showChatWorkspace();
  selectedProjectId.value = projectId;
  currSessionId.value = "";
  replyTarget.value = null;
  await router.push(basePath());
  await loadProjectSessions(projectId);
  await focusChatInput();
}

async function loadProjectSessions(projectId = selectedProjectId.value) {
  if (!projectId) {
    projectSessions.value = [];
    return [];
  }
  const sessions = await getProjectSessions(projectId);
  projectSessionsById.value = {
    ...projectSessionsById.value,
    [projectId]: sessions,
  };
  if (projectId === selectedProjectId.value) {
    projectSessions.value = sessions;
  }
  return sessions;
}

async function handleProjectToggle(projectId: string, expanded: boolean) {
  if (!expanded || projectSessionsById.value[projectId]) return;
  if (loadingProjectSessionIds.value.includes(projectId)) return;
  loadingProjectSessionIds.value = [
    ...loadingProjectSessionIds.value,
    projectId,
  ];
  try {
    await loadProjectSessions(projectId);
  } finally {
    loadingProjectSessionIds.value = loadingProjectSessionIds.value.filter(
      (item) => item !== projectId,
    );
  }
}

async function handleDeleteProject(projectId: string) {
  await deleteProjectById(projectId);
  const nextSessionsById = { ...projectSessionsById.value };
  delete nextSessionsById[projectId];
  projectSessionsById.value = nextSessionsById;
  loadingProjectSessionIds.value = loadingProjectSessionIds.value.filter(
    (item) => item !== projectId,
  );
  if (selectedProjectId.value === projectId) {
    selectedProjectId.value = null;
    projectSessions.value = [];
  }
}

function openSessionTitleDialog(
  sessionId: string,
  title: string,
  refreshProjectSessions = false,
) {
  editingSessionTitleId.value = sessionId;
  sessionTitleDraft.value = title;
  refreshProjectSessionsAfterTitleSave.value = refreshProjectSessions;
  sessionTitleDialogOpen.value = true;
}

async function saveSessionTitleDialog() {
  if (!editingSessionTitleId.value) return;

  savingSessionTitle.value = true;
  try {
    const sessionId = editingSessionTitleId.value;
    const displayName = sessionTitleDraft.value.trim();
    await chatApi.updateSession(sessionId, {
      display_name: displayName,
    });
    updateSessionTitle(sessionId, displayName);
    if (sessionDetails[sessionId]) {
      sessionDetails[sessionId].display_name = displayName;
    }
    const projectSession = projectSessions.value.find(
      (session) => session.session_id === sessionId,
    );
    if (projectSession) {
      projectSession.display_name = displayName;
    }
    Object.values(projectSessionsById.value).forEach((projectSessionList) => {
      const cachedProjectSession = projectSessionList.find(
        (session) => session.session_id === sessionId,
      );
      if (cachedProjectSession) {
        cachedProjectSession.display_name = displayName;
      }
    });
    if (refreshProjectSessionsAfterTitleSave.value) {
      await loadProjectSessions();
    } else {
      await getSessions();
    }
    sessionTitleDialogOpen.value = false;
  } finally {
    savingSessionTitle.value = false;
  }
}

function editSidebarSessionTitle(session: Session) {
  openSessionTitleDialog(session.session_id, session.display_name || "");
}

async function applyDeletedSessionsCleanup(
  result: SessionDeleteResult,
  authGen = getAuthGeneration(),
) {
  if (!isCurrentAuthGeneration(authGen)) {
    return result;
  }
  if (result.failedIds.length > 0) {
    toast.error(result.error || tm("conversation.deleteFailed"));
  }
  if (result.refreshFailed) {
    toast.warning(tm("conversation.refreshFailed"));
  }
  for (const deletedId of result.deletedIds) {
    releaseSession(deletedId);
    writeChatDraft(deletedId, "", {
      scope: activeDraftScope,
      authGeneration: authGen,
    });
    writeSessionProviderSelection(deletedId, null);
    if (editingSessionTitleId.value === deletedId) {
      sessionTitleDialogOpen.value = false;
      editingSessionTitleId.value = "";
    }
    if (activeThread.value?.parent_session_id === deletedId) {
      threadPanelOpen.value = false;
      activeThread.value = null;
    }
  }
  if (
    result.selectionStillOnDeleted &&
    isCurrentAuthGeneration(authGen) &&
    (!currSessionId.value || result.deletedIds.includes(currSessionId.value))
  ) {
    selectedProjectId.value = null;
    replyTarget.value = null;
    editingMessage.value = null;
    await router.push(basePath());
  }
  return result;
}

async function deleteSidebarSession(session: Session) {
  const title = sessionTitle(session);
  const message = tm("conversation.confirmDelete", { name: title });
  if (!(await askForConfirmation(message, confirmDialog))) return;

  const authGen = getAuthGeneration();
  const result = await deleteSession(session.session_id);
  await applyDeletedSessionsCleanup(result, authGen);
}

async function selectProjectSession(sessionId: string) {
  selectedProjectId.value = null;
  await selectSession(sessionId);
}

async function editProjectSessionTitle(sessionId: string, title: string) {
  openSessionTitleDialog(sessionId, title, true);
}

async function deleteProjectSession(
  sessionId: string,
  projectId = selectedProjectId.value,
) {
  const authGen = getAuthGeneration();
  const result = await deleteSession(sessionId);
  await applyDeletedSessionsCleanup(result, authGen);
  if (result.deletedIds.length > 0 && isCurrentAuthGeneration(authGen)) {
    if (projectId) {
      await loadProjectSessions(projectId);
    } else {
      await loadProjectSessions();
    }
  }
}

async function handleBatchDeleteSessions(sessionIds: string[]) {
  const authGen = getAuthGeneration();
  const result = await batchDeleteSessions(sessionIds);
  return applyDeletedSessionsCleanup(result, authGen);
}

async function saveProject(formData: ProjectFormData, projectId?: string) {
  savingProject.value = true;
  projectDialogError.value = "";
  try {
    if (projectId) {
      await updateProject(
        projectId,
        formData.title,
        formData.emoji,
        formData.description,
        formData.workspace_type,
        formData.workspace_path,
      );
    } else {
      await createProject(
        formData.title,
        formData.emoji,
        formData.description,
        formData.workspace_type,
        formData.workspace_path,
      );
    }
    projectDialogOpen.value = false;
    editingProject.value = null;
  } catch (error) {
    projectDialogError.value =
      error instanceof Error ? error.message : "Failed to save project";
  } finally {
    savingProject.value = false;
  }
}

watch(projectDialogOpen, (open) => {
  if (!open) {
    projectDialogError.value = "";
    savingProject.value = false;
  }
});

function isKnownSession(sessionId: string) {
  if (sessions.value.some((item) => item.session_id === sessionId)) return true;
  if (projectSessions.value.some((item) => item.session_id === sessionId)) {
    return true;
  }
  return Object.values(projectSessionsById.value).some((list) =>
    list.some((item) => item.session_id === sessionId),
  );
}

async function selectSession(sessionId: string, pushRoute = true) {
  if (typeof activeSendSeq !== "undefined") activeSendSeq += 1;
  showChatWorkspace();
  selectedProjectId.value = null;
  currSessionId.value = sessionId;
  replyTarget.value = null;
  if (pushRoute && route.path !== `${basePath()}/${sessionId}`) {
    await router.push(`${basePath()}/${sessionId}`);
    if (currSessionId.value !== sessionId) return;
  }
  const needsVerification =
    !loadedSessions[sessionId] || !pushRoute || !isKnownSession(sessionId);
  if (needsVerification) {
    const loadResult = await loadSessionMessages(
      sessionId,
      true,
      !loadedSessions[sessionId],
    );
    if (currSessionId.value !== sessionId) return;
    if (loadResult?.notFound) {
      currSessionId.value = "";
      selectedProjectId.value = null;
      toast.info(tm("conversation.sessionNotFound"));
      await router.replace(basePath());
      return;
    }
  } else {
    ensureSessionMediaResolved(sessionId);
  }
  const storedSelection = readSessionProviderSelection(sessionId);
  setProviderSelection(
    storedSelection?.providerId || "",
    storedSelection?.modelName || "",
  );
  scrollToBottom(true);
  await focusChatInput();
}

async function sendCurrentMessage() {
  if (!canSend.value) return;

  const sendAuthGen = getAuthGeneration();
  const sourceSessionKey = currSessionId.value || "__new__";
  const sendSeq = ++activeSendSeq;
  const draftSessionId = activeDraftSessionId;
  const capturedScope = activeDraftScope;
  const draftText = draft.value;
  const text = draftText.trim();
  const stagedSnapshot = [...stagedFiles.value];
  const snapshotIds = stagedSnapshot.map((file) => file.attachment_id);
  const replySnapshot = replyTarget.value;
  const outgoingParts = buildOutgoingParts(text, stagedSnapshot, replySnapshot);

  const isBeforeCreateValid = () =>
    isCurrentAuthGeneration(sendAuthGen) &&
    sendSeq === activeSendSeq &&
    (sourceSessionKey === "__new__"
      ? !currSessionId.value
      : currSessionId.value === sourceSessionKey);

  const isTargetSessionValid = (targetSessionId: string) =>
    isCurrentAuthGeneration(sendAuthGen) &&
    sendSeq === activeSendSeq &&
    currSessionId.value === targetSessionId;

  let errorNotified = false;
  sending.value = true;
  try {
    let sessionId = currSessionId.value;
    const targetProjectId = selectedProjectId.value;
    const targetProject = selectedProject.value;
    if (!sessionId) {
      const created = await newSession({
        authGeneration: sendAuthGen,
        isStillValid: isBeforeCreateValid,
      });
      if (
        created.cancelled ||
        !created.sessionId ||
        !isTargetSessionValid(created.sessionId)
      ) {
        return;
      }
      sessionId = created.sessionId;
      if (draftSaveTimer !== null) {
        window.clearTimeout(draftSaveTimer);
        draftSaveTimer = null;
      }
      if (draft.value === draftText && resolveChatDraftScope() === capturedScope) {
        writeChatDraft(draftSessionId, draftText, {
          scope: capturedScope,
          authGeneration: sendAuthGen,
        });
      }
      const migrated = migrateChatDraft(draftSessionId, sessionId, {
        scope: capturedScope,
        expectedScope: capturedScope,
        expectedText: draftText,
        authGeneration: sendAuthGen,
        isCurrentAuthGeneration,
      });
      if (migrated.migrated) {
        activeDraftSessionId = sessionId;
      }
      await nextTick();
      if (!isTargetSessionValid(sessionId)) {
        return;
      }
      draft.value = draftText;
      if (targetProjectId) {
        try {
          await addSessionToProject(sessionId, targetProjectId);
        } catch (projectErr) {
          errorNotified = true;
          toast.error(
            projectErr instanceof Error && projectErr.message
              ? projectErr.message
              : tm("errors.sendMessageFailed"),
          );
          throw projectErr;
        }
        if (!isTargetSessionValid(sessionId)) {
          return;
        }
        sessionProjects[sessionId] = targetProject
          ? {
              project_id: targetProject.project_id,
              title: targetProject.title,
              emoji: targetProject.emoji,
            }
          : null;
        await loadProjectSessions(targetProjectId);
        if (!isTargetSessionValid(sessionId)) {
          return;
        }
        selectedProjectId.value = null;
      }
      // 关联项目后再刷新，否则新会话会短暂出现在"对话"列表
      await getSessions();
      if (!isTargetSessionValid(sessionId)) {
        return;
      }
    }

    if (!isTargetSessionValid(sessionId)) {
      return;
    }

    const messageId = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;
    const selection = getSelectedProviderSelection();
    writeSessionProviderSelection(sessionId, selection);
    const { userRecord, botRecord } = createLocalExchange({
      sessionId,
      messageId,
      parts: outgoingParts,
    });
    updateTitleFromText(sessionId, text);

    if (draftSaveTimer !== null) {
      window.clearTimeout(draftSaveTimer);
      draftSaveTimer = null;
    }
    const clearOpts = {
      scope: capturedScope,
      authGeneration: sendAuthGen,
      isCurrentAuthGeneration,
    };
    clearChatDraftIfMatches(draftSessionId, draftText, clearOpts);
    clearChatDraftIfMatches(sessionId, draftText, clearOpts);
    if (draft.value === draftText) {
      draft.value = "";
    }
    if (replyTarget.value === replySnapshot) {
      replyTarget.value = null;
    }
    const consumedFiles = consumeStagedFiles(sourceSessionKey, snapshotIds, {
      transferOwnership: true,
    });
    for (const file of consumedFiles) {
      if (file.url.startsWith("blob:")) {
        registerLocalBlobUrl(sessionId, file.url, file.bytes || 0);
      }
    }
    scrollToBottom(true);

    sendMessageStream({
      sessionId,
      messageId,
      parts: outgoingParts,
      transport: transportMode.value,
      enableStreaming: enableStreaming.value,
      enableReasoning: enableReasoning.value,
      selectedProvider: selection?.providerId || "",
      selectedModel: selection?.modelName || "",
      userRecord,
      botRecord,
    });
  } catch (error) {
    console.error("Failed to send message:", error);
    if (!errorNotified && isCurrentAuthGeneration(sendAuthGen)) {
      toast.error(
        error instanceof Error && error.message
          ? error.message
          : tm("errors.sendMessageFailed"),
      );
    }
  } finally {
    sending.value = false;
    if (isCurrentAuthGeneration(sendAuthGen) && sendSeq === activeSendSeq) {
      await focusChatInput();
    }
  }
}

function flushDraft() {
  if (draftSaveTimer !== null) {
    window.clearTimeout(draftSaveTimer);
    draftSaveTimer = null;
  }
  if (draftSessionEnded) return;
  if (resolveChatDraftScope() !== activeDraftScope) return;
  writeChatDraft(activeDraftSessionId, draft.value, {
    scope: activeDraftScope,
    authGeneration: getAuthGeneration(),
  });
}

function buildOutgoingParts(
  text: string,
  files: StagedFileInfo[] = stagedFiles.value,
  reply: ChatRecord | null = replyTarget.value,
): MessagePart[] {
  const parts: MessagePart[] = [];
  if (reply?.id != null) {
    parts.push({
      type: "reply",
      message_id: reply.id,
      selected_text: "",
    });
  }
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

function updateTitleFromText(sessionId: string, text: string) {
  const session = sessions.value.find((item) => item.session_id === sessionId);
  const projectSession = projectSessions.value.find(
    (item) => item.session_id === sessionId,
  );
  const cachedProjectSessions = Object.values(projectSessionsById.value)
    .flat()
    .filter((item) => item.session_id === sessionId);
  if (
    (!session && !projectSession && !cachedProjectSessions.length) ||
    session?.display_name ||
    projectSession?.display_name ||
    cachedProjectSessions.some((item) => item.display_name) ||
    !text
  ) {
    return;
  }
  updateSessionTitle(sessionId, text.slice(0, 40));
  if (projectSession) {
    projectSession.display_name = text.slice(0, 40);
  }
  cachedProjectSessions.forEach((item) => {
    item.display_name = text.slice(0, 40);
  });
}

function replyPreview(messageId?: string | number, fallback?: string) {
  if (fallback) return truncate(fallback, 80);
  const found = activeMessages.value.find(
    (message) => String(message.id) === String(messageId),
  );
  const text = found ? plainTextFromMessage(found) : "";
  return text ? truncate(text, 80) : tm("reply.replyTo");
}

function plainTextFromMessage(message: ChatRecord) {
  return messageParts(message)
    .filter((part) => part.type === "plain" && part.text)
    .map((part) => part.text)
    .join("\n");
}

function truncate(value: string, max: number) {
  return value.length > max ? `${value.slice(0, max)}...` : value;
}

function waitForPaginationIdle(
  sessionId: string,
  jumpSeq: number,
  deadlineMs = Date.now() + 10_000,
): Promise<"idle" | "cancelled" | "timeout"> {
  if (jumpSeq !== quoteJumpSeq || currSessionId.value !== sessionId) {
    return Promise.resolve("cancelled");
  }
  const state = paginationBySession[sessionId];
  if (!state?.loading) return Promise.resolve("idle");
  const remaining = deadlineMs - Date.now();
  if (remaining <= 0) return Promise.resolve("timeout");
  return new Promise<"idle" | "cancelled" | "timeout">((resolve) => {
    let settled = false;
    let timerId: number | null = null;
    const finish = (outcome: "idle" | "cancelled" | "timeout") => {
      if (settled) return;
      settled = true;
      if (timerId !== null) window.clearTimeout(timerId);
      if (
        typeof activeQuoteJumpCancel !== "undefined" &&
        activeQuoteJumpCancel === cancelFn
      ) {
        activeQuoteJumpCancel = null;
      }
      stopWatch();
      resolve(outcome);
    };
    const cancelFn = () => finish("cancelled");
    if (typeof activeQuoteJumpCancel !== "undefined") {
      activeQuoteJumpCancel?.();
      activeQuoteJumpCancel = cancelFn;
    }
    const stopWatch = watch(
      [
        () => paginationBySession[sessionId]?.loading,
        () => currSessionId.value,
      ],
      ([loading, activeSid]) => {
        if (activeSid !== sessionId || jumpSeq !== quoteJumpSeq) {
          finish("cancelled");
        } else if (!loading) {
          finish("idle");
        }
      },
      { immediate: true },
    );
    if (!settled) {
      timerId = window.setTimeout(() => finish("timeout"), remaining);
    }
  });
}

async function scrollToMessage(messageId?: string | number) {
  if (messageId == null || messageId === "") return;
  const targetId = String(messageId);
  const sessionId = currSessionId.value;
  const jumpSeq = ++quoteJumpSeq;
  if (typeof activeQuoteJumpCancel !== "undefined") {
    activeQuoteJumpCancel?.();
    activeQuoteJumpCancel = null;
  }
  const jumpAbortController =
    typeof AbortController !== "undefined" ? new AbortController() : null;
  const registerJumpCancel = () => {
    if (typeof activeQuoteJumpCancel !== "undefined" && jumpAbortController) {
      activeQuoteJumpCancel = () => {
        jumpAbortController.abort();
      };
    }
  };
  registerJumpCancel();

  const preJumpAnchor =
    typeof messageListRef !== "undefined"
      ? messageListRef.value?.getCurrentReadingAnchor?.() ?? null
      : null;

  let targetWasVisibleInViewport = false;
  if (messagesContainer.value) {
    const escapedPre =
      typeof CSS !== "undefined" && typeof CSS.escape === "function"
        ? CSS.escape(targetId)
        : targetId.replace(/["\\]/g, "\\$&");
    const preEl = messagesContainer.value.querySelector<HTMLElement>(
      `[data-message-id="${escapedPre}"]`,
    );
    if (
      preEl &&
      typeof preEl.getBoundingClientRect === "function" &&
      typeof messagesContainer.value.getBoundingClientRect === "function"
    ) {
      const cRect = messagesContainer.value.getBoundingClientRect();
      const tRect = preEl.getBoundingClientRect();
      targetWasVisibleInViewport =
        tRect.bottom > cRect.top && tRect.top < cRect.bottom;
    }
  }

  const hasSavedStick =
    typeof quoteJumpSavedStick !== "undefined" && quoteJumpSavedStick !== null;
  const initialShouldStick = hasSavedStick
    ? Boolean(quoteJumpSavedStick)
    : shouldStickToBottom.value;
  if (typeof quoteJumpSavedStick !== "undefined" && !hasSavedStick) {
    quoteJumpSavedStick = initialShouldStick;
  }
  quoteJumpUserScrolled = false;
  shouldStickToBottom.value = false;

  const isSuperseded = () =>
    jumpSeq !== quoteJumpSeq ||
    Boolean(jumpAbortController?.signal.aborted) ||
    (Boolean(sessionId) && currSessionId.value !== sessionId);

  const totalBudgetMs =
    typeof (globalThis as any).__ASTRBOT_QUOTE_JUMP_TIMEOUT_MS__ === "number"
      ? (globalThis as any).__ASTRBOT_QUOTE_JUMP_TIMEOUT_MS__
      : 10_000;
  const deadlineMs = Date.now() + totalBudgetMs;

  let index = activeMessages.value.findIndex(
    (message) => String(message.id) === targetId,
  );
  const MAX_LOAD_PAGES = 10;
  let loadedPages = 0;
  let hitPageCap = false;
  let hitLoadError = false;
  let hitTimeout = false;

  while (index < 0 && sessionId && !isSuperseded()) {
    if (Date.now() >= deadlineMs) {
      hitTimeout = true;
      break;
    }
    const state = paginationBySession[sessionId];
    if (!state) break;
    if (state.loading) {
      const waitOutcome = await waitForPaginationIdle(
        sessionId,
        jumpSeq,
        deadlineMs,
      );
      registerJumpCancel();
      if (waitOutcome === "cancelled" || isSuperseded()) return;
      if (waitOutcome === "timeout") {
        jumpAbortController?.abort();
        hitTimeout = true;
        break;
      }
      index = activeMessages.value.findIndex(
        (message) => String(message.id) === targetId,
      );
      if (index >= 0) break;
      continue;
    }
    if (state.error) {
      hitLoadError = true;
      break;
    }
    if (!state.has_more) break;
    if (loadedPages >= MAX_LOAD_PAGES) {
      hitPageCap = true;
      break;
    }
    const remaining = deadlineMs - Date.now();
    if (remaining <= 0) {
      hitTimeout = true;
      break;
    }
    const prevCount = activeMessages.value.length;
    let loadTimer: number | null = null;
    const loadPromise = jumpAbortController
      ? Promise.resolve(
          loadEarlierMessages(sessionId, { signal: jumpAbortController.signal }),
        )
      : Promise.resolve(loadEarlierMessages(sessionId));
    const loadOutcome = await Promise.race<"done" | "timeout">([
      loadPromise.then(() => "done" as const),
      new Promise<"timeout">((resolve) => {
        loadTimer = window.setTimeout(() => resolve("timeout"), remaining);
      }),
    ]);
    if (loadTimer !== null) {
      window.clearTimeout(loadTimer);
    }
    if (loadOutcome === "timeout") {
      jumpAbortController?.abort();
      if (jumpSeq !== quoteJumpSeq || (Boolean(sessionId) && currSessionId.value !== sessionId)) {
        return;
      }
      hitTimeout = true;
      break;
    }
    if (isSuperseded()) return;
    loadedPages += 1;
    index = activeMessages.value.findIndex(
      (message) => String(message.id) === targetId,
    );
    if (index >= 0) break;
    if (paginationBySession[sessionId]?.error) {
      hitLoadError = true;
      break;
    }
    if (activeMessages.value.length <= prevCount) break;
  }

  if (
    jumpSeq !== quoteJumpSeq ||
    (Boolean(sessionId) && currSessionId.value !== sessionId)
  ) {
    return;
  }
  if (typeof quoteJumpSavedStick !== "undefined") {
    quoteJumpSavedStick = null;
  }

  if (index < 0) {
    if (!quoteJumpUserScrolled && currSessionId.value === sessionId) {
      shouldStickToBottom.value = initialShouldStick;
    }
    if (hitTimeout) {
      toast.error(tm("reply.jumpTimeout"));
    } else if (hitLoadError) {
      toast.error(tm("history.loadEarlierFailed"));
    } else if (hitPageCap) {
      toast.info(tm("reply.targetTooOld"));
    } else {
      toast.info(tm("reply.notFound"));
    }
    return;
  }

  let expandedForJump = false;
  if (
    typeof messageListRef !== "undefined" &&
    messageListRef.value?.ensureMessageRendered
  ) {
    const prevStart = messageListRef.value.getVisibleStartIndex?.() ?? 0;
    const prevEnd = messageListRef.value.getVisibleEndIndex?.() ?? activeMessages.value.length;
    await messageListRef.value.ensureMessageRendered(targetId);
    if (isSuperseded()) return;
    const nextStart = messageListRef.value.getVisibleStartIndex?.() ?? 0;
    const nextEnd = messageListRef.value.getVisibleEndIndex?.() ?? activeMessages.value.length;
    expandedForJump = nextStart !== prevStart || nextEnd !== prevEnd;
  }

  if (
    preJumpAnchor &&
    typeof returnReadingAnchor !== "undefined" &&
    typeof shouldShowReturnToReadingPill === "function"
  ) {
    let reconciledAnchor = preJumpAnchor;
    if (preJumpAnchor.messageId) {
      const shiftedIdx = activeMessages.value.findIndex(
        (msg) => msg.id != null && String(msg.id) === preJumpAnchor.messageId,
      );
      if (shiftedIdx >= 0 && shiftedIdx !== preJumpAnchor.index) {
        const delta = shiftedIdx - preJumpAnchor.index;
        const nextWinStart = Math.max(0, preJumpAnchor.windowStart + delta);
        const nextWinEnd = Math.min(
          activeMessages.value.length,
          Math.max(nextWinStart + 1, preJumpAnchor.windowEnd + delta),
        );
        reconciledAnchor = {
          ...preJumpAnchor,
          index: shiftedIdx,
          windowStart: nextWinStart,
          windowEnd: nextWinEnd,
        };
      }
    }
    if (
      shouldShowReturnToReadingPill(
        reconciledAnchor.index,
        index,
        targetWasVisibleInViewport,
      )
    ) {
      returnReadingAnchor.value = reconciledAnchor;
    }
  }

  await nextTick();
  if (isSuperseded()) return;
  const escapedId =
    typeof CSS !== "undefined" && typeof CSS.escape === "function"
      ? CSS.escape(targetId)
      : targetId.replace(/["\\]/g, "\\$&");
  const byId = messagesContainer.value?.querySelector<HTMLElement>(
    `[data-message-id="${escapedId}"]`,
  );
  const targetEl =
    byId ||
    (() => {
      const rows = messagesContainer.value?.querySelectorAll(".message-row");
      const renderedOffset =
        typeof messageListRef !== "undefined"
          ? messageListRef.value?.getVisibleStartIndex?.() ?? 0
          : 0;
      const renderedIndex = index - renderedOffset;
      return (
        (rows?.[renderedIndex >= 0 ? renderedIndex : index] as
          | HTMLElement
          | undefined) || null
      );
    })();
  if (!targetEl) return;

  const container = messagesContainer.value;
  const canMeasure =
    typeof container?.getBoundingClientRect === "function" &&
    typeof targetEl.getBoundingClientRect === "function";
  let useInstantJump = expandedForJump;
  if (!useInstantJump && canMeasure) {
    const cRect = container!.getBoundingClientRect();
    const tRect = targetEl.getBoundingClientRect();
    const viewH = Math.max(container!.clientHeight || cRect.height || 600, 300);
    if (Math.abs(tRect.top - cRect.top) > viewH * 3) {
      useInstantJump = true;
    }
  }

  const suspendRef =
    typeof suppressAutoScroll !== "undefined" ? suppressAutoScroll : null;
  if (suspendRef) suspendRef.value = true;
  let releaseDeferred = false;
  try {
    targetEl.scrollIntoView({
      behavior: useInstantJump ? "auto" : "smooth",
      block: "center",
    });
    if (
      useInstantJump &&
      canMeasure &&
      typeof window !== "undefined" &&
      typeof window.requestAnimationFrame === "function"
    ) {
      // Allow content-visibility: auto rows around the target to materialize
      // real heights, then re-center cleanly so long cross-window jumps land
      // inside the viewport deterministically.
      for (let pass = 0; pass < 2; pass += 1) {
        await new Promise<void>((resolve) =>
          window.requestAnimationFrame(() => resolve()),
        );
        if (isSuperseded() || !targetEl.isConnected) return;
        const cRect = container!.getBoundingClientRect();
        const tRect = targetEl.getBoundingClientRect();
        const targetCenter = (tRect.top + tRect.bottom) / 2;
        const viewCenter = (cRect.top + cRect.bottom) / 2;
        if (Math.abs(targetCenter - viewCenter) > 8) {
          targetEl.scrollIntoView({ behavior: "auto", block: "center" });
        } else {
          break;
        }
      }
      if (container && typeof lastMessagesScrollTop !== "undefined") {
        lastMessagesScrollTop = Math.max(0, container.scrollTop);
        lastMessagesScrollHeight = container.scrollHeight;
        lastMessagesClientHeight = container.clientHeight;
      }
    } else if (
      suspendRef &&
      !useInstantJump &&
      typeof window !== "undefined" &&
      typeof window.setTimeout === "function"
    ) {
      releaseDeferred = true;
      window.setTimeout(() => {
        if (jumpSeq === quoteJumpSeq) {
          suspendRef.value = false;
        }
      }, 450);
    }
  } finally {
    if (suspendRef && !releaseDeferred) {
      suspendRef.value = false;
    }
  }
}

function openMessageEdit(message: ChatRecord) {
  messageEditDraft.value = plainTextFromMessage(message);
  editingMessage.value = message;
  nextTick(() => scrollToMessage(message.id));
}

function cancelMessageEdit() {
  editingMessage.value = null;
  messageEditDraft.value = "";
}

async function saveMessageEdit() {
  if (!currSessionId.value || !editingMessage.value) return;
  const sessionId = currSessionId.value;
  const target = editingMessage.value;
  savingMessageEdit.value = true;
  try {
    const result = await editMessage(sessionId, target, messageEditDraft.value);
    if (
      currSessionId.value !== sessionId ||
      !activeMessages.value.includes(target)
    ) {
      cancelMessageEdit();
      return;
    }
    cancelMessageEdit();

    if (result.needsRegenerate && result.truncatedAfterMessage) {
      const selection = getSelectedProviderSelection();
      continueEditedMessage({
        sessionId,
        sourceRecord: target,
        enableStreaming: enableStreaming.value,
        enableReasoning: enableReasoning.value,
        selectedProvider: selection?.providerId || "",
        selectedModel: selection?.modelName || "",
      });
      scrollToBottom(true);
    } else if (result.needsRegenerate) {
      const index = activeMessages.value.findIndex(
        (message) => String(message.id) === String(target.id),
      );
      const nextBot = activeMessages.value
        .slice(index + 1)
        .find((message) => !isUserMessage(message));
      if (nextBot) {
        await handleRegenerateMessage(nextBot);
      }
    }
  } catch (error) {
    console.error("Failed to edit message:", error);
  } finally {
    savingMessageEdit.value = false;
  }
}

async function handleRegenerateMessage(
  message: ChatRecord,
  selection?: RegenerateModelSelection,
) {
  if (!currSessionId.value || isUserMessage(message)) return;
  message.threads = [];
  const effectiveSelection = selection ?? getSelectedProviderSelection();
  writeSessionProviderSelection(currSessionId.value, effectiveSelection);
  await regenerateMessage(
    currSessionId.value,
    message,
    effectiveSelection?.providerId || "",
    effectiveSelection?.modelName || "",
    enableStreaming.value,
    enableReasoning.value,
  );
}

function handleBotTextSelection(event: MouseEvent, message: ChatRecord) {
  if (message.id == null || String(message.id).startsWith("local-")) return;
  const container = event.currentTarget as HTMLElement | null;
  window.setTimeout(() => {
    const selection = window.getSelection();
    const selectedText = selection?.toString().trim() || "";
    if (!selection || !selectedText) {
      threadSelection.visible = false;
      return;
    }
    if (
      !container ||
      !container.contains(selection.anchorNode) ||
      !container.contains(selection.focusNode)
    ) {
      threadSelection.visible = false;
      return;
    }
    const range = selection.getRangeAt(0);
    const rect = range.getBoundingClientRect();
    threadSelection.message = message;
    threadSelection.selectedText = selectedText;
    threadSelection.left = Math.min(
      window.innerWidth - 180,
      Math.max(12, rect.left + rect.width / 2 - 70),
    );
    threadSelection.top = Math.max(12, rect.top - 42);
    threadSelection.visible = true;
  }, 0);
}

async function createThreadFromSelection() {
  const message = threadSelection.message;
  if (!currSessionId.value || !message?.id || !threadSelection.selectedText)
    return;
  try {
    const response = await chatApi.createThread({
      session_id: currSessionId.value,
      parent_message_id: message.id,
      selected_text: threadSelection.selectedText,
    });
    if (response.data?.status !== "ok") {
      toast.error(response.data?.message || tm("thread.createFailed"));
      return;
    }
    const thread = response.data?.data as ChatThread | undefined;
    if (!thread) {
      toast.error(tm("thread.createFailed"));
      return;
    }
    message.threads = message.threads || [];
    if (!message.threads.some((item) => item.thread_id === thread.thread_id)) {
      message.threads.push(thread);
    }
    openThreadPanel(thread);
    window.getSelection()?.removeAllRanges();
  } catch (error) {
    toast.error(
      isAxiosError(error)
        ? error.response?.data?.message || error.message
        : tm("thread.createFailed"),
    );
    console.error("Failed to create thread:", error);
  } finally {
    threadSelection.visible = false;
  }
}

function openThreadPanel(thread: ChatThread) {
  chatHeader.SET_WORKSPACE_FILES_OPEN(false);
  reasoningPanelOpen.value = false;
  activeReasoningTarget.value = null;
  refsSidebarOpen.value = false;
  activeThread.value = thread;
  threadPanelOpen.value = true;
}

function openRefsSidebar(refs: unknown) {
  chatHeader.SET_WORKSPACE_FILES_OPEN(false);
  threadPanelOpen.value = false;
  activeThread.value = null;
  reasoningPanelOpen.value = false;
  activeReasoningTarget.value = null;
  selectedRefs.value =
    refs && typeof refs === "object" ? (refs as Record<string, unknown>) : null;
  refsSidebarOpen.value = true;
}

function openReasoningPanel(payload: {
  message: ChatRecord;
  blockIndex: number;
}) {
  chatHeader.SET_WORKSPACE_FILES_OPEN(false);
  threadPanelOpen.value = false;
  activeThread.value = null;
  refsSidebarOpen.value = false;
  selectedRefs.value = null;
  activeReasoningTarget.value = payload;
  reasoningPanelOpen.value = true;
}

async function loadEarlierWithAnchor() {
  const sessionId = currSessionId.value;
  if (!sessionId || activeSessionPagination.value?.loading) return;
  const container = messagesContainer.value;
  const firstMessage = activeMessages.value[0];
  const firstId = firstMessage?.id == null ? "" : String(firstMessage.id);
  const beforeScrollTop = Math.max(0, container?.scrollTop || 0);
  const beforeTop = firstId
    ? container
        ?.querySelector<HTMLElement>(
          `[data-message-id="${CSS.escape(firstId)}"]`,
        )
        ?.getBoundingClientRect().top
    : undefined;
  suppressAutoScroll.value = true;
  try {
    await loadEarlierMessages(sessionId);
    if (currSessionId.value !== sessionId) return;
    await nextTick();
    if (beforeTop == null || !container || !firstId) return;
    const row = container.querySelector<HTMLElement>(
      `[data-message-id="${CSS.escape(firstId)}"]`,
    );
    if (row) {
      const currentScrollTop = Math.max(0, container.scrollTop);
      const userScrollDelta = currentScrollTop - beforeScrollTop;
      container.scrollTop +=
        row.getBoundingClientRect().top - beforeTop + userScrollDelta;
      lastMessagesScrollTop = Math.max(0, container.scrollTop);
      lastMessagesScrollHeight = container.scrollHeight;
      lastMessagesClientHeight = container.clientHeight;
    }
  } finally {
    suppressAutoScroll.value = false;
  }
}

async function retryCurrentSessionLoad() {
  const sessionId = currSessionId.value;
  if (!sessionId || activeSessionPagination.value?.loading) return;
  if (activeMessages.value.length && activeSessionPagination.value?.has_more) {
    await loadEarlierWithAnchor();
    return;
  }
  await loadSessionMessages(sessionId, true, true);
}

async function deleteThread(thread: ChatThread) {
  if (deletingThread.value) return;
  if (!(await askForConfirmation(tm("thread.confirmDelete"), confirmDialog)))
    return;
  deletingThread.value = true;
  try {
    await chatApi.deleteThread(thread.thread_id);
    removeThreadFromMessages(thread.thread_id);
    if (activeThread.value?.thread_id === thread.thread_id) {
      threadPanelOpen.value = false;
      activeThread.value = null;
    }
  } catch (error) {
    console.error("Failed to delete thread:", error);
  } finally {
    deletingThread.value = false;
  }
}

function removeThreadFromMessages(threadId: string) {
  for (const message of activeMessages.value) {
    if (!message.threads?.length) continue;
    message.threads = message.threads.filter(
      (thread) => thread.thread_id !== threadId,
    );
  }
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

async function startRecording() {
  try {
    await startRecorder(undefined, {
      sessionKey: currSessionId.value || "__new__",
      authGeneration: getAuthGeneration(),
    });
  } catch (error) {
    console.error("Failed to start recording:", error);
    toast.error(tm("voice.error"));
  }
}

function cancelRecording() {
  cancelRecorder();
}

async function stopRecording() {
  const recAuthGen = getAuthGeneration();
  const recSessionKey = currSessionId.value || "__new__";
  try {
    const audioFile = await stopRecorder();
    if (!audioFile) {
      return;
    }
    if (
      !isCurrentAuthGeneration(recAuthGen) ||
      (currSessionId.value || "__new__") !== recSessionKey
    ) {
      return;
    }
    const uploaded = await processAndUploadFile(audioFile, recSessionKey);
    if (!uploaded && isCurrentAuthGeneration(recAuthGen)) {
      toast.error(tm("voice.error"));
    }
  } catch (error) {
    console.error("Failed to stop recording:", error);
    if (isCurrentAuthGeneration(recAuthGen)) {
      toast.error(tm("voice.error"));
    }
  }
}

function handleMessagesInteraction(
  event: WheelEvent | TouchEvent | PointerEvent | KeyboardEvent,
) {
  if (event instanceof WheelEvent) {
    if (event.ctrlKey || event.deltaY === 0) return;
    autoScrollPaused.value = true;
    quoteJumpUserScrolled = true;
    scrollIntent = Math.sign(event.deltaY);
  } else if (event.type === "touchstart" || event.type === "touchmove") {
    const touch = (event as TouchEvent).touches[0];
    if (!touch) return;
    if (event.type === "touchstart") {
      touchScrollY = touch.clientY;
      return;
    }
    autoScrollPaused.value = true;
    quoteJumpUserScrolled = true;
    scrollIntent = Math.sign(touchScrollY - touch.clientY);
    touchScrollY = touch.clientY;
  } else if (event instanceof KeyboardEvent) {
    const target = event.target as HTMLElement;
    if (
      target.closest("input, textarea, select, [contenteditable], button, a")
    ) {
      return;
    }
    if (
      ["ArrowUp", "PageUp", "Home"].includes(event.key) ||
      (event.key === " " && event.shiftKey)
    ) {
      scrollIntent = -1;
    } else if (["ArrowDown", "PageDown", "End", " "].includes(event.key)) {
      scrollIntent = 1;
    } else {
      return;
    }
    autoScrollPaused.value = true;
    quoteJumpUserScrolled = true;
  } else {
    autoScrollPaused.value = true;
    quoteJumpUserScrolled = true;
    scrollIntent = 0;
    shouldStickToBottom.value = false;
  }
  if (scrollIntent < 0) shouldStickToBottom.value = false;
}

function handleMessagesScroll() {
  threadSelection.visible = false;
  const container = messagesContainer.value;
  if (!container) return;
  const maxScrollTop = Math.max(
    0,
    container.scrollHeight - container.clientHeight,
  );
  const scrollTop = Math.max(0, container.scrollTop);
  const previousTop = Math.min(lastMessagesScrollTop, maxScrollTop);
  const contentGrew = container.scrollHeight > lastMessagesScrollHeight + 1;
  const hasHiddenNewer = Boolean(messageListRef.value?.hasHiddenNewer?.());
  const wasAtBottom =
    !hasHiddenNewer &&
    lastMessagesScrollHeight > 0 &&
    lastMessagesScrollHeight -
      lastMessagesScrollTop -
      lastMessagesClientHeight <=
      2;
  isAwayFromBottom.value = hasHiddenNewer || maxScrollTop - scrollTop > 2;

  // A growing message list can emit a scroll event before the browser has
  // adjusted scrollTop. Keep following when we were already at the bottom;
  // only explicit user interaction should pause auto-scroll.
  const causedByContentGrowth =
    !hasHiddenNewer &&
    contentGrew &&
    wasAtBottom &&
    !autoScrollPaused.value &&
    scrollIntent >= 0 &&
    scrollTop >= previousTop;

  if (causedByContentGrowth) {
    shouldStickToBottom.value = true;
    isAwayFromBottom.value = false;
    scrollToBottom();
  } else if (hasHiddenNewer || isAwayFromBottom.value || scrollTop < previousTop) {
    autoScrollPaused.value = true;
    shouldStickToBottom.value = false;
  } else if (
    scrollTop > previousTop &&
    !isAwayFromBottom.value &&
    scrollIntent >= 0
  ) {
    autoScrollPaused.value = false;
    shouldStickToBottom.value = true;
  }
  lastMessagesScrollTop = scrollTop;
  lastMessagesScrollHeight = container.scrollHeight;
  lastMessagesClientHeight = container.clientHeight;
  maybeLoadEarlierOnScroll(container);
}

function loadMoreSessions(event?: Event) {
  const container =
    (event?.currentTarget as HTMLElement | null) || sidebarContent.value;
  if (
    !container ||
    container.clientHeight === 0 ||
    (isMobile.value && !mobileDrawer.open) ||
    !sessionsPagination.hasMore ||
    sessionsPagination.loading ||
    sessionsPagination.error
  )
    return;
  if (
    container.scrollHeight - container.scrollTop - container.clientHeight > 120
  )
    return;
  void getSessions(true);
}

function maybeLoadEarlierOnScroll(container: HTMLElement) {
  if (
    typeof messageListRef !== "undefined" &&
    messageListRef.value?.hasHiddenEarlier?.()
  ) {
    return;
  }
  const sessionId = currSessionId.value;
  const pagination = activeSessionPagination.value;
  if (!sessionId || !pagination) return;
  if (!pagination.has_more || pagination.loading || pagination.error) return;
  if (container.scrollHeight <= container.clientHeight) return;
  if (container.scrollTop > LOAD_EARLIER_SCROLL_THRESHOLD) return;
  void loadEarlierWithAnchor();
}

function scrollToBottom(resumeFollowing = false) {
  if (resumeFollowing) {
    autoScrollPaused.value = false;
    shouldStickToBottom.value = true;
    scrollIntent = 0;
    if (messageListRef.value?.hasHiddenNewer?.()) {
      void messageListRef.value.jumpToLatestWindow?.();
      isAwayFromBottom.value = false;
      return;
    }
  }
  const applyScroll = () => {
    const container = messagesContainer.value;
    // Recheck after rendering so queued stream updates cannot override user intent.
    if (
      !container ||
      suppressAutoScroll.value ||
      autoScrollPaused.value ||
      !shouldStickToBottom.value
    )
      return;
    container.scrollTop = container.scrollHeight;
    lastMessagesScrollTop = Math.max(0, container.scrollTop);
    lastMessagesScrollHeight = container.scrollHeight;
    lastMessagesClientHeight = container.clientHeight;
    isAwayFromBottom.value = false;
  };
  // In background tabs rAF is throttled/paused; settle scroll directly so final state isn't stalled.
  if (typeof document !== "undefined" && document.hidden) {
    if (autoScrollFrame !== null) {
      window.cancelAnimationFrame(autoScrollFrame);
      autoScrollFrame = null;
    }
    applyScroll();
    return;
  }
  // Coalesce stream, mutation, and resize notifications into one scroll per frame.
  if (autoScrollFrame !== null) return;
  autoScrollFrame = window.requestAnimationFrame(() => {
    autoScrollFrame = null;
    applyScroll();
  });
}

async function focusChatInput() {
  await nextTick();
  window.requestAnimationFrame(() => {
    inputRef.value?.focusInput();
  });
}

async function stopCurrentSession() {
  if (!currSessionId.value) return;
  try {
    await stopSession(currSessionId.value);
  } catch (error) {
    console.error("Failed to stop session:", error);
  }
}
</script>

<style scoped>
.chat-ui {
  /* Side panels live inside .chat-main, which already starts below the 40px
     window toolbar. Keep them flush with the content area's top edge. */
  --chat-panel-top-offset: 0px;
  --chat-session-active-bg: #efefef;
  --chat-page-bg: #fdfcfc;
  --chat-border: #f2f2f2;
  --chat-muted: rgba(var(--v-theme-on-surface), 0.62);
  --chat-section-label: rgba(var(--v-theme-on-surface), 0.48);
  --chat-content-width: 76%;
  --chat-content-max-width: 760px;
  display: flex;
  height: 100%;
  min-height: 0;
  overflow: hidden;
  background: var(--chat-page-bg);
  color: rgb(var(--v-theme-on-surface));
  font-family:
    system-ui,
    -apple-system,
    BlinkMacSystemFont,
    "Segoe UI",
    Roboto,
    Oxygen,
    Ubuntu,
    Cantarell,
    "Open Sans",
    "Helvetica Neue",
    sans-serif;
}

.chat-ui.is-dark {
  --chat-session-active-bg: rgba(255, 255, 255, 0.08);
  --chat-page-bg: rgb(var(--v-theme-background));
  --chat-border: rgba(255, 255, 255, 0.1);
  --chat-section-label: rgba(255, 255, 255, 0.5);
}

.chat-ui.is-dark .chat-sidebar {
  border-right-color: rgba(255, 255, 255, 0.06);
}

/* Match the shell's dynamic viewport sizing while clearing the global pulse bar
   so the drawer's bottom (session list tail and Settings footer) is never clipped. */
.chat-sidebar {
  top: 0 !important;
  height: calc(100dvh - var(--astrbot-pulse-height, 0px)) !important;
  background: var(--astrbot-chrome-bg, rgb(var(--v-theme-surface)));
  border-right: 0;
  user-select: none;
}

.chat-sidebar.collapsed {
  background: var(--astrbot-chrome-bg, rgb(var(--v-theme-surface)));
  border-right: 0;
}

.chat-sidebar :deep(.v-navigation-drawer__content) {
  display: flex;
  flex-direction: column;
  height: 100%;
}

/* The header draws across the whole width, above the full-height chat sidebar. */
:global(.chat-sidebar .v-navigation-drawer__content) {
  /* Seat the brand's top edge at the content area's top edge, fully below the toolbar. */
  padding-top: calc(var(--astrbot-toolbar-height, 40px) - 10px);
  box-sizing: border-box;
}

/* Off macOS the chat sidebar owns the top-left corner, so the brand sits in the
   toolbar band itself instead of clearing it. */
:global(html:not([data-astrbot-desktop-platform='macos']) .chat-sidebar .v-navigation-drawer__content) {
  padding-top: 4px;
}

:global(html:not([data-astrbot-desktop-platform='macos']) .chat-sidebar .chat-sidebar-brand) {
  min-height: var(--astrbot-toolbar-height, 40px);
}

/* On macOS the chat sidebar stays transparent; the shared tint is painted behind it. */
:global(html[data-astrbot-desktop-platform='macos'] .chat-sidebar) {
  background: transparent !important;
}

/* A temporary (mobile) drawer floats above the page, so the vibrancy
   transparency would let content bleed through; keep it opaque instead. */
:global(html[data-astrbot-desktop-platform='macos'] .chat-sidebar.v-navigation-drawer--temporary) {
  background: var(--astrbot-chrome-bg, rgb(var(--v-theme-surface))) !important;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.16) !important;
  z-index: 1007 !important;
}

/* Off macOS the chat sidebar is opaque and owns the top-left corner: it must paint
   above the header's left zone so the brand stays visible in the toolbar band. */
:global(html:not([data-astrbot-desktop-platform='macos']) .chat-sidebar) {
  z-index: 1007 !important;
}

/* The dark chat sidebar uses its own palette; match the corner notch to it. */
:global(html:not([data-astrbot-desktop-platform='macos']) .v-application.v-theme--PurpleThemeDark .v-main.chat-main) {
  background-image: linear-gradient(
    to right,
    var(--astrbot-chrome-bg, #242424) 0 calc(var(--v-layout-left) + 12px),
    transparent calc(var(--v-layout-left) + 12px) 100%
  ) !important;
}

/* The chat header is in-flow, so the old absolute-header top offset is dead space;
   drop it so the sub-header sits directly under the toolbar band. */
:global(.chat-main) {
  padding-top: 0 !important;
}

.sidebar-top {
  padding: 0 16px 2px;
}

.chat-sidebar.collapsed .sidebar-top {
  width: 56px;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 0 0 2px;
}

.chat-sidebar-brand {
  min-height: 50px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 0 10px 2px;
}

/* Force the brand onto its own compositing layer: on the macOS vibrancy window
   the inline SVG logo can fail to paint after a webview reload. */
.chat-sidebar-brand .chat-sidebar-brand-logo {
  transform: translateZ(0);
}

.chat-sidebar-brand.collapsed {
  width: 36px;
  justify-content: center;
  padding: 0 0 2px;
}

.chat-sidebar-drawer-title {
  min-width: 0;
  font-size: 13px;
  font-weight: 650;
  letter-spacing: 0.01em;
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat-sidebar-header-actions {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
}

.chat-sidebar-brand-title {
  min-width: 0;
  display: flex;
  align-items: center;
  /* The ChatUI brand has a 2px logo optical correction below, so its layout
     gap is 6px to match the dashboard brand's resulting visual spacing. */
  gap: 6px;
  color: rgb(var(--v-theme-on-surface));
  line-height: 1.05;
}

.chat-sidebar-brand-logo {
  width: 22px;
  height: 22px;
  flex: 0 0 22px;
  display: block;
}

.chat-sidebar-brand-title .chat-sidebar-brand-logo {
  transform: translateX(-2px);
}

.chat-sidebar-brand-copy {
  min-width: 0;
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
}

.chat-sidebar-brand-name {
  font-size: 18px;
  font-weight: 800;
}

.chat-sidebar-brand-mode {
  color: var(--chat-muted);
  font-size: 18px;
  font-weight: 500;
}

.chat-sidebar-brand-toggle {
  width: 36px;
  height: 36px;
  min-width: 36px;
  background: transparent !important;
  box-shadow: none !important;
  color: var(--chat-muted);
}

.chat-sidebar-brand-toggle :deep(.v-btn__overlay) {
  opacity: 0 !important;
}

.chat-sidebar-rail-btn {
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
  display: grid;
  place-items: center;
  padding: 0;
}

.chat-rail-sessions-wrap {
  flex: 1 1 auto;
  min-height: 0;
  width: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  padding-bottom: 10px;
}

.chat-rail-divider {
  width: 22px;
  height: 1px;
  margin: 4px auto 8px;
  background: var(--obs-edge-strong, rgba(var(--v-theme-on-surface), 0.12));
  flex-shrink: 0;
}

.chat-rail-sessions {
  flex: 1 1 auto;
  min-height: 0;
  width: 100%;
  overflow-y: auto;
  overflow-x: hidden;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 2px 0 8px;
  scrollbar-width: none;
}

.chat-rail-sessions::-webkit-scrollbar {
  display: none;
}

.chat-rail-session-slot {
  position: relative;
  width: 100%;
  display: flex;
  justify-content: center;
  flex-shrink: 0;
}

.chat-rail-session-slot::before {
  content: "";
  position: absolute;
  left: 0;
  top: 50%;
  width: 3px;
  height: 16px;
  border-radius: 0 999px 999px 0;
  background: var(--obs-indigo, rgb(var(--v-theme-primary)));
  transform: translateY(-50%) scaleY(0);
  opacity: 0;
  transition:
    transform 200ms cubic-bezier(0.34, 1.38, 0.64, 1),
    opacity 140ms ease;
}

.chat-rail-session-slot.is-active::before {
  transform: translateY(-50%) scaleY(1);
  opacity: 1;
}

.chat-rail-session-btn {
  position: relative;
  width: 36px;
  height: 36px;
  border-radius: 10px;
  border: 1px solid transparent;
  background: rgba(var(--v-theme-on-surface), 0.045);
  color: rgba(var(--v-theme-on-surface), 0.72);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  padding: 0;
  font-size: 13px;
  font-weight: 600;
  line-height: 1;
  font-variant-numeric: tabular-nums;
  transition:
    background-color 160ms ease,
    border-color 160ms ease,
    color 160ms ease,
    box-shadow 180ms ease,
    transform 160ms cubic-bezier(0.22, 1, 0.36, 1);
}

.chat-rail-session-btn.is-unnamed {
  font-size: 12px;
  font-weight: 500;
  color: rgba(var(--v-theme-on-surface), 0.56);
}

.chat-rail-session-btn:hover {
  background: rgba(var(--v-theme-on-surface), 0.09);
  color: rgb(var(--v-theme-on-surface));
  transform: translateY(-1px);
}

.chat-rail-session-btn:active {
  transform: scale(0.94);
}

.chat-rail-session-btn.is-active {
  background: var(--obs-raised, rgb(var(--v-theme-surface)));
  border-color: var(--obs-edge-strong, rgba(var(--v-theme-on-surface), 0.14));
  color: var(--obs-indigo, rgb(var(--v-theme-primary)));
  box-shadow:
    0 1px 3px rgba(0, 0, 0, 0.08),
    inset 0 1px 0 rgba(255, 255, 255, 0.65);
}

.chat-ui.is-dark .chat-rail-session-btn.is-active {
  box-shadow:
    0 1px 4px rgba(0, 0, 0, 0.34),
    inset 0 1px 0 rgba(255, 255, 255, 0.08);
}

.chat-rail-session-glyph {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  user-select: none;
  pointer-events: none;
}

.chat-rail-session-dot {
  position: absolute;
  top: 4px;
  right: 4px;
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: var(--obs-ok, #22c55e);
  box-shadow: 0 0 0 1.5px var(--obs-raised, rgb(var(--v-theme-surface)));
  animation: chat-rail-dot-pulse 1.6s ease-in-out infinite;
}

@keyframes chat-rail-dot-pulse {
  0%, 100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.45;
    transform: scale(0.82);
  }
}

.chat-sidebar-brand-toggle:hover {
  background: transparent !important;
  color: rgba(var(--v-theme-on-surface), 0.9);
}

.chat-sidebar-rail-icon-stack {
  width: 24px;
  height: 24px;
  display: grid;
  place-items: center;
}

.chat-sidebar-rail-icon-stack > * {
  grid-area: 1 / 1;
}

.chat-sidebar-brand-logo--collapsed {
  width: 20px;
  height: 20px;
  transition:
    opacity 0.14s ease,
    visibility 0.14s ease;
  opacity: 1;
  visibility: visible;
}

.chat-sidebar-rail-icon-stack .sidebar-panel-toggle-icon {
  transition:
    opacity 0.14s ease,
    visibility 0.14s ease;
  opacity: 0;
  visibility: hidden;
}

.chat-sidebar-brand-toggle:hover .chat-sidebar-brand-logo--collapsed,
.chat-sidebar-brand-toggle:focus-visible .chat-sidebar-brand-logo--collapsed {
  opacity: 0;
  visibility: hidden;
}

.chat-sidebar-brand-toggle:hover .sidebar-panel-toggle-icon,
.chat-sidebar-brand-toggle:focus-visible .sidebar-panel-toggle-icon {
  opacity: 1;
  visibility: visible;
}

.sidebar-panel-toggle-icon {
  flex: 0 0 auto;
}

.new-chat-btn,
.settings-btn {
  color: rgb(var(--v-theme-on-surface));
  border-radius: 8px;
}

.sidebar-action-icon {
  color: currentcolor;
  flex: 0 0 auto;
  stroke-width: 2;
}

.new-chat-btn:not(.icon-only) .sidebar-action-icon {
  margin-right: 12px !important;
}

.new-chat-btn,
.settings-btn {
  width: 100%;
  min-height: 36px;
  height: 36px;
  justify-content: flex-start;
  border-radius: 8px;
  text-transform: none;
  letter-spacing: 0;
  font-size: 14px;
  font-weight: 500;
}

.sidebar-provider-btn {
  margin-bottom: 2px;
}

.new-chat-btn:not(.icon-only),
.settings-btn:not(.icon-only) {
  padding-inline: 10px;
}

.new-chat-btn.icon-only,
.settings-btn.icon-only {
  width: 36px !important;
  height: 36px !important;
  min-width: 36px !important;
  margin-inline: auto;
  padding: 0 !important;
  justify-content: center;
}

.chat-sidebar.collapsed .new-chat-btn.icon-only :deep(.v-btn__content),
.chat-sidebar.collapsed .settings-btn.icon-only :deep(.v-btn__content) {
  display: flex;
  align-items: center;
  justify-content: center;
}

.new-chat-btn :deep(.v-btn__content),
.settings-btn :deep(.v-btn__content) {
  min-width: 0;
  font-size: 14px;
  line-height: 20px;
}

.chat-sidebar.collapsed .sidebar-footer {
  display: flex;
  justify-content: center;
}

.new-chat-btn:hover,
.settings-btn:hover {
  background: var(--chat-session-active-bg);
}

.sidebar-workspace-btn--active {
  background: var(--chat-session-active-bg);
  color: rgb(var(--v-theme-on-surface));
}

.sidebar-content {
  flex: 1;
  overflow-y: auto;
  padding: 2px 16px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.sidebar-section {
  position: relative;
  flex: 0 0 auto;
}

.sidebar-section-header {
  min-height: 24px;
  display: flex;
  align-items: center;
  padding: 0 10px 4px;
  color: var(--chat-section-label);
  font-size: 12px;
  font-weight: 500;
}

.session-list {
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.session-item {
  width: 100%;
  min-height: 30px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: inherit;
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 4px 10px;
  position: relative;
  box-sizing: border-box;
  cursor: pointer;
  text-align: left;
}

.session-item:hover {
  background: var(--chat-session-active-bg);
}

/* Active session stays clearly highlighted (subtle in light mode otherwise). */
.session-item.active {
  background: rgba(var(--v-theme-primary), 0.22);
}

.session-item.running {
  padding-right: 27px;
}

.session-item:hover,
.session-item:focus-within {
  padding-right: 56px;
}

.session-title {
  min-width: 0;
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 14px;
  font-weight: 500;
}

.session-progress {
  position: absolute;
  right: 4px;
  top: 50%;
  transform: translateY(-50%);
  flex-shrink: 0;
  transition:
    opacity 0.14s ease,
    visibility 0.14s ease;
}

.session-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
  opacity: 0;
  pointer-events: none;
  position: absolute;
  right: 0;
  top: 50%;
  transform: translateY(-50%);
  visibility: hidden;
}

.session-item:hover .session-actions,
.session-item:focus-within .session-actions {
  opacity: 1;
  pointer-events: auto;
  visibility: visible;
}

.session-item:hover .session-progress,
.session-item:focus-within .session-progress {
  opacity: 0;
  visibility: hidden;
}

.session-action-btn {
  color: var(--chat-muted);
}

.session-action-btn:hover {
  color: rgb(var(--v-theme-on-surface));
}

.sidebar-footer {
  margin-top: auto;
  padding: 10px 16px 14px;
}

.chat-sidebar.collapsed .sidebar-footer {
  width: 56px;
  box-sizing: border-box;
  padding-inline: 10px;
}

.chat-main {
  flex: 1;
  min-width: 0;
  height: 100%;
  display: flex;
  flex-direction: column;
  position: relative;
  box-sizing: border-box;
  padding-top: 50px;
}

.provider-workspace-shell {
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.provider-workspace-page {
  height: 100%;
  min-height: 0;
}

.conversation-stack {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  position: relative;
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

.conversation-stack.is-empty {
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 28px;
}

.messages-panel {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior-y: contain;
  overflow-anchor: auto;
  padding: 24px 0 calc(var(--chat-composer-height, 82px) + 34px);
  scroll-padding-bottom: calc(var(--chat-composer-height, 82px) + 34px);
}

.messages-panel.history-anchor-locked {
  overflow-anchor: none;
}

.conversation-stack.is-empty .messages-panel {
  flex: none;
  min-height: auto;
  overflow: visible;
  padding: 0;
  scroll-padding-bottom: 0;
}

.messages-list-shell {
  width: var(--chat-content-width);
  max-width: var(--chat-content-max-width);
  margin: 0 auto;
}

.center-state,
.welcome-state {
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
}

.history-load-error {
  margin: 0 auto 12px;
}

.conversation-stack.is-empty .welcome-state {
  height: auto;
}

.welcome-title {
  font-family: var(--obs-serif, "Outfit", "Noto Sans", sans-serif);
  font-size: clamp(26px, 3vw, 38px);
  font-weight: 400;
  letter-spacing: -0.02em;
  line-height: 1.2;
}

.welcome-whisper {
  display: inline-flex;
  align-items: center;
  margin-bottom: 10px;
  font-family: var(--obs-mono, ui-monospace, monospace);
  font-size: 11px;
  letter-spacing: 0.16em;
  color: var(--obs-muted, var(--chat-muted));
}

.welcome-warn-pill {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  max-width: min(90%, 480px);
  margin-top: 18px;
  padding: 6px 14px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--obs-warn, #c4841d) 36%, var(--obs-edge));
  background: transparent;
  color: var(--obs-warn, #c4841d);
  font-size: 12.5px;
  line-height: 1.3;
  cursor: pointer;
  transition:
    border-color 160ms cubic-bezier(0.2, 0, 0, 1),
    background-color 160ms cubic-bezier(0.2, 0, 0, 1),
    color 160ms cubic-bezier(0.2, 0, 0, 1),
    transform 140ms cubic-bezier(0.2, 0, 0, 1);
}

.welcome-warn-pill:hover {
  border-color: color-mix(in srgb, var(--obs-warn, #c4841d) 58%, var(--obs-edge-strong));
  background: var(--obs-hover, rgba(128, 138, 160, 0.08));
}

.welcome-warn-pill:active {
  transform: scale(0.96);
}

.welcome-warn-pill:focus-visible {
  outline: 1.5px solid var(--obs-indigo, #3f4bd8);
  outline-offset: 2px;
}

.welcome-warn-pill__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--obs-warn, #c4841d);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--obs-warn, #c4841d) 18%, transparent);
}

.welcome-subtitle {
  margin-top: 8px;
  color: var(--chat-muted);
  font-size: 16px;
}

.thread-selection-action {
  position: fixed;
  z-index: 1200;
  pointer-events: auto;
}

.thread-selection-button {
  min-height: 34px;
  padding: 0 14px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.14);
  border-radius: 999px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  box-shadow: 0 10px 28px rgba(0, 0, 0, 0.14);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
}

.composer-shell {
  position: relative;
  z-index: 3;
  isolation: isolate;
  background: transparent;
  padding: 0 0 18px;
}

.scroll-to-bottom {
  position: absolute;
  top: -48px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 2;
  width: 36px;
  height: 36px;
  display: flex;
  align-items: center;
  justify-content: center;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 50%;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
  pointer-events: auto;
}

.scroll-to-bottom:hover {
  background: rgb(var(--v-theme-surface-variant));
}

.return-reading-pill {
  position: absolute;
  top: -48px;
  right: 24px;
  z-index: 3;
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 4px 6px 4px 10px;
  border-radius: 999px;
  border: 1px solid rgba(var(--v-theme-primary), 0.32);
  background: rgba(var(--v-theme-surface), 0.94);
  color: rgb(var(--v-theme-on-surface));
  font-size: 12px;
  box-shadow: 0 6px 18px -10px rgba(0, 0, 0, 0.28);
  backdrop-filter: blur(8px);
  pointer-events: auto;
}

@media (max-width: 640px) {
  .return-reading-pill {
    top: -88px;
    right: 12px;
    max-width: calc(100% - 24px);
  }
}

.return-reading-pill__action,
.return-reading-pill__dismiss {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
  padding: 2px 4px;
  border-radius: 999px;
  font-size: 12px;
}

.return-reading-pill__action:hover,
.return-reading-pill__dismiss:hover {
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.stream-lifecycle-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  align-self: center;
  margin: 0 auto 8px;
  padding: 4px 12px;
  border-radius: 999px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  background: rgba(var(--v-theme-surface), 0.9);
  color: rgba(var(--v-theme-on-surface), 0.82);
  font-size: 12px;
  line-height: 1.4;
  pointer-events: auto;
}

.stream-lifecycle-pill__dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: rgb(var(--v-theme-primary));
  animation: stream-pill-pulse 1.5s ease-in-out infinite;
}

.stream-lifecycle-pill.is-tool .stream-lifecycle-pill__dot {
  background: rgb(var(--v-theme-info));
}

.stream-lifecycle-pill.is-reconnecting .stream-lifecycle-pill__dot {
  background: rgb(var(--v-theme-warning));
}

.stream-lifecycle-pill.is-failed {
  border-color: rgba(var(--v-theme-error), 0.36);
  color: rgb(var(--v-theme-error));
}

.stream-lifecycle-pill.is-failed .stream-lifecycle-pill__dot {
  background: rgb(var(--v-theme-error));
  animation: none;
}

.stream-lifecycle-pill__retry,
.stream-lifecycle-pill__dismiss {
  display: inline-flex;
  align-items: center;
  border: 0;
  background: rgba(var(--v-theme-error), 0.12);
  color: inherit;
  border-radius: 999px;
  padding: 1px 8px;
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
}

.stream-lifecycle-pill__dismiss {
  background: transparent;
  padding: 2px;
}

@keyframes stream-pill-pulse {
  0%,
  100% {
    opacity: 0.45;
    transform: scale(0.92);
  }
  50% {
    opacity: 1;
    transform: scale(1.08);
  }
}

@media (prefers-reduced-motion: reduce) {
  .stream-lifecycle-pill__dot,
  .scroll-running-dots span {
    animation: none !important;
  }
}

.scroll-running-dots {
  display: flex;
  gap: 3px;
}

.scroll-running-dots span {
  width: 3px;
  height: 3px;
  border-radius: 50%;
  background: currentColor;
  animation: scroll-dot-pulse 1.2s ease-in-out infinite;
}

.scroll-running-dots span:nth-child(2) {
  animation-delay: 0.15s;
}

.scroll-running-dots span:nth-child(3) {
  animation-delay: 0.3s;
}

@keyframes scroll-dot-pulse {
  0%,
  80%,
  100% {
    opacity: 0.3;
  }
  40% {
    opacity: 1;
  }
}

@media (prefers-reduced-motion: reduce) {
  .scroll-running-dots span {
    animation: none;
  }
}

.conversation-stack:not(.is-empty) .composer-shell {
  position: absolute;
  right: 0;
  bottom: 0;
  left: 0;
  pointer-events: none;
}

.conversation-stack:not(.is-empty) .composer-shell::before {
  content: "";
  position: absolute;
  z-index: 0;
  top: 32px;
  right: 0;
  bottom: 0;
  left: 0;
  pointer-events: none;
  background: var(--chat-page-bg);
}

.chat-progressive-blur {
  position: absolute;
  inset: -24px 12px auto 0;
  height: 56px;
  z-index: 0;
  pointer-events: none;
}

.chat-progressive-blur > span {
  position: absolute;
  inset: 0;
  pointer-events: none;
}

.blur-layer--1 {
  backdrop-filter: blur(1px);
  -webkit-backdrop-filter: blur(1px);
  mask-image: linear-gradient(to bottom, transparent 0%, black 28%, black 100%);
  -webkit-mask-image: linear-gradient(to bottom, transparent 0%, black 28%, black 100%);
}

.blur-layer--2 {
  backdrop-filter: blur(2px);
  -webkit-backdrop-filter: blur(2px);
  mask-image: linear-gradient(to bottom, transparent 22%, black 52%, black 100%);
  -webkit-mask-image: linear-gradient(to bottom, transparent 22%, black 52%, black 100%);
}

.blur-layer--3 {
  backdrop-filter: blur(4px);
  -webkit-backdrop-filter: blur(4px);
  mask-image: linear-gradient(to bottom, transparent 46%, black 76%, black 100%);
  -webkit-mask-image: linear-gradient(to bottom, transparent 46%, black 76%, black 100%);
}

.blur-layer--4 {
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
  mask-image: linear-gradient(to bottom, transparent 68%, black 100%);
  -webkit-mask-image: linear-gradient(to bottom, transparent 68%, black 100%);
}

.blur-layer__tint {
  background: linear-gradient(
    to bottom,
    transparent 0%,
    color-mix(in srgb, var(--chat-page-bg) 52%, transparent) 62%,
    var(--chat-page-bg) 100%
  );
}

.composer-shell :deep(.input-area),
.project-composer-shell :deep(.input-area) {
  padding-top: 0;
  padding-inline: 0;
  border-top: 0;
}

.conversation-stack:not(.is-empty) .composer-shell :deep(.input-area) {
  position: relative;
  z-index: 1;
  pointer-events: none;
  background: transparent;
}

.conversation-stack:not(.is-empty) .composer-shell :deep(.input-container) {
  pointer-events: auto;
}

.conversation-stack.is-empty .composer-shell {
  padding-bottom: 0;
}

kbd {
  padding: 1px 5px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.08);
  font: inherit;
}

:deep(.paragraph-node) {
  margin: 0.5rem 0;
}

:deep(.list-node) {
  margin-top: 0.5rem;
  margin-bottom: 0.5rem;
}

@media (min-width: 761px) {
  .chat-main.has-side-panel {
    --chat-content-width: calc(100% - 40px);
  }

  .messages-list-shell,
  .composer-shell :deep(.input-container) {
    transition:
      width 320ms cubic-bezier(0.22, 1, 0.36, 1),
      max-width 320ms cubic-bezier(0.22, 1, 0.36, 1);
  }
}

@media (prefers-reduced-motion: reduce) {
  .messages-list-shell,
  .composer-shell :deep(.input-container) {
    transition: none;
  }
}

@media (max-width: 760px) {
  .messages-panel {
    padding: 18px 0 calc(var(--chat-composer-height, 72px) + 20px);
    scroll-padding-bottom: calc(var(--chat-composer-height, 72px) + 20px);
  }

  .conversation-stack.is-empty .messages-panel {
    padding: 0;
    scroll-padding-bottom: 0;
  }

  .messages-list-shell {
    width: calc(100% - 20px);
    max-width: 100%;
  }

  .composer-shell,
  .project-composer-shell {
    padding: 0;
  }
}
</style>
