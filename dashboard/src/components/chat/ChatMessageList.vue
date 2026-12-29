<template>
  <div
    ref="listRoot"
    class="chat-message-list"
    :class="[`variant-${variant}`, { 'is-dark': isDark }]"
  >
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

    <div ref="messagesListRef" class="messages-list" role="log">
      <div
        v-for="(msg, localIndex) in visibleMessages"
        :key="(msg.id ? msg.id : `${visibleStartIndex + localIndex}-${msg.created_at ? msg.created_at : ''}`)"
        v-memo="[
          msg,
          msg.id,
          isDark,
          locale,
          tm('refs.sources'),
          variant,
          enableCopy,
          enableThreadSelection,
          isHistoricalRow(msg, visibleStartIndex + localIndex),
          isMessageStreaming(msg, visibleStartIndex + localIndex),
          isEditingMessage(msg),
          isEditingMessage(msg) ? editDraft : '',
          isEditingMessage(msg) ? savingEdit : false,
          canEditMessage(msg, visibleStartIndex + localIndex),
          canRegenerateMessage(msg, visibleStartIndex + localIndex),
          rowContentSignature(msg, visibleStartIndex + localIndex),
          hasMediaPart(msg),
        ]"
        class="message-row"
        :class="[
          isUserMessage(msg) ? 'from-user' : 'from-bot',
          {
            'is-historical': isHistoricalRow(msg, visibleStartIndex + localIndex),
            'message-row--has-media': hasMediaPart(msg),
          },
        ]"
        :data-message-id="msg.id == null ? undefined : String(msg.id)"
      >
        <v-avatar
          v-if="!isUserMessage(msg)"
          class="bot-avatar"
          :size="avatarSize"
        >
          <img
            :src="botAvatarImg"
            alt=""
            class="bot-avatar-img"
            draggable="false"
          />
        </v-avatar>

        <div class="message-stack">
          <div
            v-if="isUserMessage(msg) && userAttachmentParts(msg).length"
            class="sent-attachments"
            :class="{
              'images-only': hasImageOnlyAttachments(msg),
              'has-media': userAttachmentParts(msg).some(
                (part) => part.type === 'record' || part.type === 'video',
              ),
            }"
          >
            <template
              v-for="(part, attachmentIndex) in userAttachmentParts(msg)"
              :key="`${visibleStartIndex + localIndex}-attachment-${attachmentIndex}-${part.type}`"
            >
              <button
                v-if="part.type === 'image' && resolvedMediaUrl(part)"
                class="sent-attachment-card sent-image-card"
                type="button"
                @click="openImage(resolvedMediaUrl(part), $event)"
              >
                <img
                  :src="resolvedMediaUrl(part)"
                  :alt="part.filename || 'image'"
                />
              </button>

              <div
                v-else-if="part.type === 'image'"
                class="sent-attachment-card sent-image-card media-placeholder media-placeholder--image"
                :class="{ 'is-failed': Boolean(part.media_failed) }"
                role="status"
                :aria-busy="!part.media_failed ? 'true' : undefined"
              >
                <v-icon size="20">
                  {{ part.media_failed ? "mdi-image-broken-variant" : "mdi-image-outline" }}
                </v-icon>
                <span class="media-placeholder__label">
                  {{ part.filename || "image" }}
                </span>
              </div>

              <div
                v-else
                class="sent-attachment-card sent-file-card"
                :class="{
                  'sent-media-card': part.type === 'record' || part.type === 'video',
                }"
              >
                <div
                  class="sent-attachment-icon"
                  :style="{
                    '--attachment-color': attachmentPresentation(part).color,
                  }"
                >
                  <v-icon
                    class="sent-attachment-icon-symbol"
                    :icon="attachmentPresentation(part).icon"
                    size="24"
                  />
                  <span class="sent-attachment-ext">
                    {{ attachmentPresentation(part).label }}
                  </span>
                </div>
                <span class="sent-attachment-name">
                  {{ attachmentName(part) }}
                </span>
                <v-btn
                  icon="mdi-download"
                  size="x-small"
                  variant="text"
                  :aria-label="tm('workspaceFiles.download')"
                  :loading="
                    downloadingFiles.has(
                      part.attachment_id ||
                        part.stored_filename ||
                        part.filename ||
                        '',
                    )
                  "
                  @click="downloadPart(part)"
                />
                <audio
                  v-if="part.type === 'record' && resolvedMediaUrl(part)"
                  class="audio-part"
                  controls
                  preload="metadata"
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
                    {{ part.media_failed ? "mdi-alert-circle-outline" : "mdi-waveform" }}
                  </v-icon>
                  <span class="media-placeholder__label">
                    {{ attachmentName(part) }}
                  </span>
                </div>
                <video
                  v-else-if="part.type === 'video' && resolvedMediaUrl(part)"
                  class="video-part"
                  controls
                  preload="metadata"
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
                    {{ part.media_failed ? "mdi-video-off-outline" : "mdi-video-outline" }}
                  </v-icon>
                  <span class="media-placeholder__label">
                    {{ attachmentName(part) }}
                  </span>
                </div>
              </div>
            </template>
          </div>

          <div
            v-if="shouldShowMessageBubble(msg)"
            class="message-bubble"
            :class="{ user: isUserMessage(msg), bot: !isUserMessage(msg) }"
            @mouseup="handleMouseUp($event, msg)"
          >
            <MessageContentTransition :loading="messageContent(msg).isLoading">
              <template v-if="isEditingMessage(msg)">
                <div class="inline-message-editor">
                  <textarea
                    :value="editDraft"
                    class="inline-message-editor-input"
                    rows="2"
                    autofocus
                    @input="
                      emit(
                        'update:editDraft',
                        ($event.target as HTMLTextAreaElement).value,
                      )
                    "
                    @keydown.esc="emit('cancelEdit')"
                  ></textarea>
                  <div class="inline-message-editor-actions">
                    <v-btn
                      class="inline-message-editor-action"
                      size="small"
                      variant="text"
                      @click="emit('cancelEdit')"
                    >
                      {{ t("core.common.cancel") }}
                    </v-btn>
                    <v-btn
                      class="inline-message-editor-action"
                      size="small"
                      color="primary"
                      variant="tonal"
                      :loading="savingEdit"
                      @click="emit('saveEdit')"
                    >
                      {{ t("core.common.save") }}
                    </v-btn>
                  </div>
                </div>
              </template>

              <template v-else>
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
                    :open-in-sidebar="variant === 'main'"
                    @open="emit('openReasoning', { message: msg, blockIndex })"
                  />

                  <template v-else>
                    <template
                      v-for="(part, partIndex) in block.parts"
                      :key="`${visibleStartIndex + localIndex}-${blockIndex}-${partIndex}-${part.type}`"
                    >
                      <button
                        v-if="part.type === 'reply'"
                        class="reply-quote"
                        type="button"
                        @click="scrollToMessage(part.message_id)"
                      >
                        <v-icon size="15">mdi-reply</v-icon>
                        <span>{{
                          replyPreview(part.message_id, part.selected_text)
                        }}</span>
                      </button>

                      <div
                        v-else-if="part.type === 'plain' && isUserMessage(msg)"
                        class="plain-content"
                      >
                        {{ part.text || "" }}
                      </div>

                      <div
                        v-else-if="
                          part.type === 'plain' && messageThreads(msg).length
                        "
                        class="threaded-message-content"
                      >
                        <ThreadedMarkdownMessagePart
                          :text="part.text || ''"
                          :threads="messageThreads(msg)"
                          :refs="resolvedMessageRefs(msg)"
                          :is-dark="isDark"
                          :custom-html-tags="customMarkdownTags"
                          :is-streaming="isMessageStreaming(msg, visibleStartIndex + localIndex)"
                          @open-thread="emit('openThread', $event)"
                        />
                      </div>

                      <MarkdownMessagePart
                        v-else-if="part.type === 'plain'"
                        :content="part.text || ''"
                        :refs="resolvedMessageRefs(msg)"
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
                        @click="openImage(resolvedMediaUrl(part), $event)"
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

                      <ButtonActionRow
                        v-else-if="part.type === 'actionrow'"
                        :part="part"
                        @callback="
                          emit('buttonClick', {
                            message: msg,
                            callbackData: $event,
                          })
                        "
                      />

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
                        <v-btn
                          class="file-part-action"
                          icon="mdi-download"
                          size="x-small"
                          variant="text"
                          :loading="
                            downloadingFiles.has(
                              part.attachment_id ||
                                part.stored_filename ||
                                part.filename ||
                                '',
                            )
                          "
                          @click="downloadPart(part)"
                        />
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

                      <div v-else class="unknown-part">
                        {{ formatJson(part) }}
                      </div>
                    </template>
                  </template>
                </template>
              </template>
            </MessageContentTransition>
          </div>

          <div
            v-if="!isUserMessage(msg) && recallFootnotes(msg).length"
            class="recall-footnotes"
          >
            <button
              v-for="note in recallFootnotes(msg)"
              :key="note.key"
              type="button"
              class="recall-footnote-pill"
              :title="`前往伴生空间查看：${note.label}`"
              @click="openRecallFootnote(note)"
            >
              <span class="recall-footnote-glyph" aria-hidden="true">✦</span>
              <span class="recall-footnote-label">{{ note.label }}</span>
            </button>
          </div>

          <div v-if="showMessageMeta(msg, visibleStartIndex + localIndex)" class="message-meta">
            <span v-if="isUserMessage(msg) && msg.created_at">{{
              formatTime(msg.created_at)
            }}</span>
            <v-btn
              v-if="canEditMessage(msg, visibleStartIndex + localIndex)"
              icon
              size="x-small"
              variant="text"
              @click="emit('openEdit', msg)"
            >
              <SquarePen :size="14" :stroke-width="2" />
            </v-btn>
            <RegenerateMenu
              v-if="canRegenerateMessage(msg, visibleStartIndex + localIndex)"
              @retry="emit('regenerate', msg)"
              @retry-with-model="emit('regenerateWithModel', msg, $event)"
            />
            <v-btn
              v-if="enableCopy && !isUserMessage(msg)"
              icon
              size="x-small"
              variant="text"
              @click="copyMessage(msg)"
            >
              <Copy :size="14" :stroke-width="2" />
            </v-btn>
            <v-menu
              v-if="messageContent(msg).agentStats"
              location="bottom"
              transition="none"
            >
              <template #activator="{ props: statsProps }">
                <v-btn v-bind="statsProps" icon size="x-small" variant="text">
                  <Info :size="14" :stroke-width="2" />
                </v-btn>
              </template>
              <v-card class="stats-card" elevation="4">
                <div
                  v-if="cachedInputTokens(messageContent(msg).agentStats) > 0"
                  class="stats-row"
                >
                  <span>{{ tm("stats.cachedTokens") }}</span>
                  <strong>{{
                    cachedInputTokens(messageContent(msg).agentStats)
                  }}</strong>
                </div>
                <div class="stats-row">
                  <span>{{ tm("stats.inputTokens") }}</span>
                  <strong>{{
                    inputTokens(messageContent(msg).agentStats)
                  }}</strong>
                </div>
                <div class="stats-row">
                  <span>{{ tm("stats.outputTokens") }}</span>
                  <strong>{{
                    outputTokens(messageContent(msg).agentStats)
                  }}</strong>
                </div>
                <div
                  v-if="agentTtft(messageContent(msg).agentStats)"
                  class="stats-row"
                >
                  <span>{{ tm("stats.ttft") }}</span>
                  <strong>{{
                    agentTtft(messageContent(msg).agentStats)
                  }}</strong>
                </div>
                <div class="stats-row">
                  <span>{{ tm("stats.duration") }}</span>
                  <strong>{{
                    agentDuration(messageContent(msg).agentStats)
                  }}</strong>
                </div>
              </v-card>
            </v-menu>
            <StyledMenu
              v-if="messageThreads(msg).length"
              location="bottom"
              transition="none"
              no-border
            >
              <template #activator="{ props: threadMenuProps }">
                <button
                  v-bind="threadMenuProps"
                  class="message-thread-meta"
                  type="button"
                >
                  <v-icon size="14">mdi-source-branch</v-icon>
                  <span>{{
                    threadCountLabel(messageThreads(msg).length)
                  }}</span>
                </button>
              </template>
              <v-list-item
                v-for="thread in messageThreads(msg)"
                :key="thread.thread_id"
                class="styled-menu-item thread-menu-item"
                rounded="md"
                @click="emit('openThread', thread)"
              >
                <template #prepend>
                  <v-icon size="16">mdi-source-branch</v-icon>
                </template>
                <v-list-item-title class="thread-menu-title">
                  {{ threadPreview(thread) }}
                </v-list-item-title>
              </v-list-item>
            </StyledMenu>
            <div v-if="messageRefs(msg).length" class="message-meta-refs">
              <ActionRef
                :refs="resolvedMessageRefs(msg)"
                @open-refs="handleOpenRefs"
              />
            </div>
            <span
              v-if="!isUserMessage(msg) && msg.created_at"
              class="message-time"
              >{{ formatTime(msg.created_at) }}</span
            >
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

    <RefsSidebar
      v-if="manageRefsSidebar"
      v-model="refsSidebarOpen"
      :refs="selectedRefs"
    />

    <v-overlay
      v-model="imagePreview.visible"
      class="image-preview-overlay"
      scrim="rgba(0, 0, 0, 0.86)"
      @click="closeImage"
    >
      <div
        ref="lightboxDialogRef"
        class="image-lightbox-dialog"
        role="dialog"
        aria-modal="true"
        :aria-label="tm('lightbox.previewLabel')"
        tabindex="-1"
        @click="closeImage"
        @wheel.prevent="handleLightboxWheel"
      >
        <div class="image-lightbox-toolbar" @click.stop>
          <div v-if="lightboxImages.length > 1" class="image-lightbox-nav-group">
            <button
              type="button"
              class="image-lightbox-btn"
              :aria-label="tm('lightbox.prev')"
              :title="tm('lightbox.prev')"
              @click="stepLightboxImage(-1)"
            >
              <v-icon size="18">mdi-chevron-left</v-icon>
            </button>
            <span class="image-lightbox-counter">
              {{ imagePreview.index + 1 }} / {{ lightboxImages.length }}
            </span>
            <button
              type="button"
              class="image-lightbox-btn"
              :aria-label="tm('lightbox.next')"
              :title="tm('lightbox.next')"
              @click="stepLightboxImage(1)"
            >
              <v-icon size="18">mdi-chevron-right</v-icon>
            </button>
          </div>
          <div class="image-lightbox-zoom-group">
            <button
              type="button"
              class="image-lightbox-btn"
              :disabled="imagePreview.zoom <= 1"
              :aria-label="tm('lightbox.zoomOut')"
              :title="tm('lightbox.zoomOut')"
              @click="adjustLightboxZoom(-0.25)"
            >
              <v-icon size="18">mdi-magnify-minus-outline</v-icon>
            </button>
            <button
              type="button"
              class="image-lightbox-zoom-readout"
              :aria-label="tm('lightbox.resetZoom')"
              :title="tm('lightbox.resetZoom')"
              @click="resetLightboxZoom"
            >
              {{ Math.round(imagePreview.zoom * 100) }}%
            </button>
            <button
              type="button"
              class="image-lightbox-btn"
              :disabled="imagePreview.zoom >= 3"
              :aria-label="tm('lightbox.zoomIn')"
              :title="tm('lightbox.zoomIn')"
              @click="adjustLightboxZoom(0.25)"
            >
              <v-icon size="18">mdi-magnify-plus-outline</v-icon>
            </button>
            <button
              type="button"
              class="image-lightbox-btn"
              :aria-label="tm('lightbox.close')"
              :title="tm('lightbox.close')"
              @click="closeImage"
            >
              <v-icon size="18">mdi-close</v-icon>
            </button>
          </div>
        </div>
        <div class="image-lightbox-stage">
          <img
            :src="imagePreview.url"
            class="preview-image"
            :class="{ 'is-zoomed': imagePreview.zoom > 1 }"
            :style="{ transform: `scale(${imagePreview.zoom})` }"
            :alt="activeLightboxAlt"
            @click.stop
            @dblclick.stop="toggleLightboxDoubleClickZoom"
          />
        </div>
      </div>
    </v-overlay>
  </div>
</template>

<script setup lang="ts">
import MessageContentTransition from "@/components/chat/MessageContentTransition.vue";
import botAvatarImg from "@/assets/images/bot-avatar.webp";
import {
  computed,
  defineAsyncComponent,
  getCurrentInstance,
  nextTick,
  onBeforeUnmount,
  onBeforeUpdate,
  onMounted,
  onUpdated,
  reactive,
  ref,
  watch,
} from "vue";
import { useRouter } from "vue-router";
import { Copy, Info, SquarePen } from "@lucide/vue";
import axios from "axios";
import { fileApi } from "@/api/v1";
import RegenerateMenu, {
  type RegenerateModelSelection,
} from "@/components/chat/RegenerateMenu.vue";
import ThreadedMarkdownMessagePart from "@/components/chat/ThreadedMarkdownMessagePart.vue";
import ReasoningBlock from "@/components/chat/message_list_comps/ReasoningBlock.vue";
import ToolCallCard from "@/components/chat/message_list_comps/ToolCallCard.vue";
import ToolCallItem from "@/components/chat/message_list_comps/ToolCallItem.vue";
const IPythonToolBlock = defineAsyncComponent(
  () => import("@/components/chat/message_list_comps/IPythonToolBlock.vue"),
);
import RefsSidebar from "@/components/chat/message_list_comps/RefsSidebar.vue";
import ActionRef from "@/components/chat/message_list_comps/ActionRef.vue";
import ButtonActionRow from "@/components/chat/ButtonActionRow.vue";
import MarkdownMessagePart from "@/components/chat/message_list_comps/MarkdownMessagePart.vue";
import StyledMenu from "@/components/shared/StyledMenu.vue";
import {
  CHAT_MARKDOWN_CUSTOM_TAGS,
  registerChatMarkdownComponents,
} from "@/components/chat/chatMarkdownComponents";
import {
  attachmentName,
  attachmentPresentation,
} from "@/components/chat/attachmentPresentation";
import {
  displayParts as displayMessageParts,
  messageBlocks as buildMessageBlocks,
  type MessageDisplayBlock,
} from "@/composables/useMessages";
import type {
  ChatContent,
  ChatRecord,
  ChatThread,
  MessagePart,
} from "@/composables/useMessages";
import { useI18n, useModuleI18n } from "@/i18n/composables";
import { copyToClipboard } from "@/utils/clipboard";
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
  findNearestScrollContainer,
  isSelfCompensatedScroll,
  pickAnchorRow,
  reconcileVisibleWindow,
  resolveTargetMessageIndex,
  type AnchorRowLike,
  type AnchorSnapshot,
  type ReadingPositionAnchor,
} from "@/components/chat/chatScrollWindow";

const props = withDefaults(
  defineProps<{
    messages: ChatRecord[];
    isDark?: boolean;
    isStreaming?: boolean;
    variant?: "main" | "thread";
    enableEdit?: boolean;
    enableRegenerate?: boolean;
    enableThreadSelection?: boolean;
    enableCopy?: boolean;
    manageRefsSidebar?: boolean;
    editingMessageId?: string | number | null;
    editDraft?: string;
    savingEdit?: boolean;
    sessionKey?: string | null;
    scrollContainer?: HTMLElement | null;
    pinnedToBottom?: boolean;
    suspendAnchorCompensation?: boolean;
  }>(),
  {
    isDark: false,
    isStreaming: false,
    variant: "main",
    enableEdit: false,
    enableRegenerate: false,
    enableThreadSelection: false,
    enableCopy: true,
    manageRefsSidebar: true,
    editingMessageId: null,
    editDraft: "",
    savingEdit: false,
    sessionKey: null,
    scrollContainer: null,
    pinnedToBottom: false,
    suspendAnchorCompensation: false,
  },
);

const emit = defineEmits<{
  "update:editDraft": [value: string];
  openEdit: [message: ChatRecord];
  cancelEdit: [];
  saveEdit: [];
  regenerate: [message: ChatRecord];
  regenerateWithModel: [
    message: ChatRecord,
    selection: RegenerateModelSelection,
  ];
  selectBotText: [event: MouseEvent, message: ChatRecord];
  openThread: [thread: ChatThread];
  openReasoning: [payload: { message: ChatRecord; blockIndex: number }];
  openRefs: [refs: unknown];
  buttonClick: [payload: { message: ChatRecord; callbackData: string }];
  scrollToMessage: [messageId: string | number];
}>();

const currentInstance = getCurrentInstance();

registerChatMarkdownComponents();

const router = useRouter();
const { t, locale } = useI18n();
const { tm } = useModuleI18n("features/chat");
const customMarkdownTags = CHAT_MARKDOWN_CUSTOM_TAGS;
const downloadingFiles = ref(new Set<string>());
const imagePreview = reactive<{
  visible: boolean;
  url: string;
  index: number;
  zoom: number;
}>({
  visible: false,
  url: "",
  index: 0,
  zoom: 1,
});
const lightboxDialogRef = ref<HTMLElement | null>(null);
let lightboxTriggerEl: HTMLElement | null = null;
const refsSidebarOpen = ref(false);
const selectedRefs = ref<Record<string, unknown> | null>(null);
const listRoot = ref<HTMLElement | null>(null);
const messagesListRef = ref<HTMLElement | null>(null);
const avatarSize = computed(() => (props.variant === "thread" ? 24 : 32));

const initialWindow = computeInitialVisibleWindow(props.messages.length);
const visibleStartIndex = ref(initialWindow.start);
const visibleEndIndex = ref(initialWindow.end);
const hiddenNewerCount = computed(() =>
  Math.max(0, props.messages.length - visibleEndIndex.value),
);
const visibleMessages = computed(() =>
  visibleStartIndex.value > 0 || visibleEndIndex.value < props.messages.length
    ? props.messages.slice(visibleStartIndex.value, visibleEndIndex.value)
    : props.messages,
);

const conversationImages = computed<Array<{ url: string; alt: string }>>(() => {
  const list: Array<{ url: string; alt: string }> = [];
  for (const msg of props.messages) {
    const parts = messageParts(msg);
    for (const part of parts) {
      if (part.type !== "image") continue;
      const url = resolvedMediaUrl(part);
      if (url) {
        list.push({ url, alt: part.filename || "image" });
      }
    }
  }
  return list;
});

const lightboxImages = computed(() => {
  if (conversationImages.value.length > 0) return conversationImages.value;
  return imagePreview.url ? [{ url: imagePreview.url, alt: "preview" }] : [];
});

const activeLightboxAlt = computed(
  () => lightboxImages.value[imagePreview.index]?.alt || "preview",
);

let prevSessionKey = props.sessionKey ?? null;
let prevListLength = props.messages.length;
let prevFirstRef: unknown = props.messages[0] ?? null;
let prevFirstId: string | null =
  props.messages[0]?.id == null ? null : String(props.messages[0].id);
let isExpandingWindow = false;
let activeScrollEl: HTMLElement | null = null;
let listResizeObserver: ResizeObserver | null = null;
let anchorSnapshot: AnchorSnapshot<AnchorRowLike & { domEl: HTMLElement }> | null =
  null;

function resolveScrollElement(): HTMLElement | null {
  return props.scrollContainer || findNearestScrollContainer(listRoot.value);
}

function collectAnchorRows(): Array<AnchorRowLike & { domEl: HTMLElement }> {
  const container = messagesListRef.value;
  if (!container) return [];
  const rows = container.querySelectorAll<HTMLElement>(".message-row");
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
  if (props.suspendAnchorCompensation) {
    anchorSnapshot = null;
    return;
  }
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
  if (isExpandingWindow || props.suspendAnchorCompensation) return;
  const scrollEl = activeScrollEl || resolveScrollElement();
  if (!scrollEl) return;
  const atRealBottom =
    hiddenNewerCount.value === 0 && props.pinnedToBottom;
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
  const total = props.messages.length;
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
  const scrollEl = activeScrollEl || resolveScrollElement();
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
        // Keep the pre-expansion row locked across subsequent frames so
        // content-visibility: auto settling on newly mounted rows is
        // compensated to <=1px drift.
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
    props.messages.length,
    BIDIRECTIONAL_EXPAND_STEP,
    MAX_RENDERED_WINDOW,
  );
  return applyWindowRange(next.start, next.end);
}

function expandNewerStep() {
  const next = expandWindowDownward(
    visibleStartIndex.value,
    visibleEndIndex.value,
    props.messages.length,
    BIDIRECTIONAL_EXPAND_STEP,
    MAX_RENDERED_WINDOW,
  );
  return applyWindowRange(next.start, next.end);
}

function expandAllMessages() {
  return applyWindowRange(0, props.messages.length);
}

async function jumpToLatestWindow() {
  const tail = computeInitialVisibleWindow(props.messages.length);
  isExpandingWindow = true;
  anchorSnapshot = null;
  visibleStartIndex.value = tail.start;
  visibleEndIndex.value = tail.end;
  try {
    await nextTick();
    const scrollEl = activeScrollEl || resolveScrollElement();
    if (scrollEl) {
      scrollEl.scrollTop = scrollEl.scrollHeight;
    }
  } finally {
    isExpandingWindow = false;
  }
}

async function setVisibleWindow(start: number, end: number) {
  const total = props.messages.length;
  const clampedStart = Math.max(0, Math.min(start, total));
  const clampedEnd = Math.max(clampedStart, Math.min(end, total));
  if (
    clampedStart === visibleStartIndex.value &&
    clampedEnd === visibleEndIndex.value
  ) {
    return;
  }
  isExpandingWindow = true;
  anchorSnapshot = null;
  visibleStartIndex.value = clampedStart;
  visibleEndIndex.value = clampedEnd;
  try {
    await nextTick();
  } finally {
    isExpandingWindow = false;
  }
}

function getCurrentReadingAnchor(): ReadingPositionAnchor | null {
  const scrollEl = activeScrollEl || resolveScrollElement();
  if (!scrollEl || props.messages.length === 0) return null;
  const picked = pickAnchorRow(
    collectAnchorRows(),
    scrollEl.getBoundingClientRect(),
  );
  const domEl = picked?.el.domEl ?? null;
  const messageId = domEl?.getAttribute("data-message-id") ?? null;
  let index = -1;
  if (messageId != null && messageId !== "") {
    index = resolveTargetMessageIndex(props.messages, messageId);
  }
  if (index < 0 && domEl && messagesListRef.value) {
    const rows = Array.from(
      messagesListRef.value.querySelectorAll<HTMLElement>(".message-row"),
    );
    const localIdx = rows.indexOf(domEl);
    if (localIdx >= 0) {
      index = visibleStartIndex.value + localIdx;
    }
  }
  if (index < 0) {
    index = Math.max(
      0,
      Math.min(visibleEndIndex.value - 1, props.messages.length - 1),
    );
  }
  const resolvedId =
    messageId ||
    (props.messages[index]?.id != null ? String(props.messages[index].id) : null);
  return {
    messageId: resolvedId,
    index,
    windowStart: visibleStartIndex.value,
    windowEnd: visibleEndIndex.value,
    scrollTop: scrollEl.scrollTop,
  };
}

async function ensureMessageRendered(
  messageIdOrIndex: string | number,
): Promise<boolean> {
  const targetIndex = resolveTargetMessageIndex(
    props.messages,
    messageIdOrIndex,
  );
  if (targetIndex < 0) return false;
  const next = computeBoundedWindowForTarget(
    visibleStartIndex.value,
    visibleEndIndex.value,
    targetIndex,
    props.messages.length,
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

function handleContainerScroll() {
  const scrollEl = activeScrollEl;
  if (!scrollEl || isExpandingWindow) return;
  if (isSelfCompensatedScroll(anchorSnapshot, scrollEl.scrollTop, Date.now())) {
    return;
  }
  const distBottom = distanceFromBottom(scrollEl);
  if (
    hiddenNewerCount.value === 0 &&
    distBottom <= ANCHOR_PINNED_BOTTOM_THRESHOLD
  ) {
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
  if (listRoot.value && !listRoot.value.contains(target)) return;
  const tag = target.tagName;
  if (tag !== "IMG" && tag !== "VIDEO" && tag !== "AUDIO") return;
  compensateAnchor();
}

function handleFindKeydown(event: KeyboardEvent) {
  if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
  if (event.key !== "f" && event.key !== "F") return;
  if (visibleStartIndex.value <= 0 && hiddenNewerCount.value <= 0) return;
  if (props.messages.length > CTRL_F_MAX_EXPAND) return;
  if (listRoot.value && listRoot.value.offsetParent === null) return;
  void expandAllMessages();
}

function detachScrollListeners() {
  if (!activeScrollEl) return;
  activeScrollEl.removeEventListener("scroll", handleContainerScroll);
  activeScrollEl.removeEventListener("load", handleMediaLayoutEvent, true);
  activeScrollEl.removeEventListener(
    "loadedmetadata",
    handleMediaLayoutEvent,
    true,
  );
  activeScrollEl.removeEventListener("error", handleMediaLayoutEvent, true);
  activeScrollEl = null;
}

function attachScrollListeners() {
  const nextEl = resolveScrollElement();
  if (nextEl === activeScrollEl) return;
  detachScrollListeners();
  if (!nextEl) return;
  activeScrollEl = nextEl;
  activeScrollEl.addEventListener("scroll", handleContainerScroll, {
    passive: true,
  });
  activeScrollEl.addEventListener("load", handleMediaLayoutEvent, true);
  activeScrollEl.addEventListener(
    "loadedmetadata",
    handleMediaLayoutEvent,
    true,
  );
  activeScrollEl.addEventListener("error", handleMediaLayoutEvent, true);
}

watch(
  [
    () => props.sessionKey,
    () => props.messages,
    () => props.messages.length,
    () => props.messages[0],
  ],
  () => {
    const nextSessionKey = props.sessionKey ?? null;
    const sessionChanged = nextSessionKey !== prevSessionKey;
    const nextLength = props.messages.length;
    const nextFirst = props.messages[0] ?? null;
    const nextFirstId = nextFirst?.id == null ? null : String(nextFirst.id);
    let shiftedFrontMatchesPrev = false;
    if (nextLength > prevListLength && prevListLength > 0) {
      const delta = nextLength - prevListLength;
      const shifted = props.messages[delta];
      const shiftedId = shifted?.id == null ? null : String(shifted.id);
      shiftedFrontMatchesPrev =
        (prevFirstRef != null && shifted === prevFirstRef) ||
        (prevFirstId != null && prevFirstId !== "" && shiftedId === prevFirstId);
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
    if (sessionChanged) {
      anchorSnapshot = null;
    }
    visibleStartIndex.value = nextWindow.start;
    visibleEndIndex.value = nextWindow.end;
    prevSessionKey = nextSessionKey;
    prevListLength = nextLength;
    prevFirstRef = nextFirst;
    prevFirstId = nextFirstId;
  },
);

watch(
  () => props.scrollContainer,
  () => {
    attachScrollListeners();
  },
);

watch(
  () => props.pinnedToBottom,
  (pinned) => {
    if (pinned) {
      anchorSnapshot = null;
    }
  },
);

watch(
  () => props.suspendAnchorCompensation,
  (suspended) => {
    if (suspended) {
      anchorSnapshot = null;
      return;
    }
    void nextTick(() => {
      const scrollEl = activeScrollEl || resolveScrollElement();
      if (
        scrollEl &&
        !props.pinnedToBottom &&
        distanceFromBottom(scrollEl) > ANCHOR_PINNED_BOTTOM_THRESHOLD
      ) {
        captureAnchor(scrollEl);
      }
    });
  },
);

onMounted(() => {
  attachScrollListeners();
  if (typeof window !== "undefined") {
    window.addEventListener("keydown", handleFindKeydown);
  }
  if (typeof ResizeObserver !== "undefined" && messagesListRef.value) {
    listResizeObserver = new ResizeObserver(() => {
      compensateAnchor();
    });
    listResizeObserver.observe(messagesListRef.value);
  }
});

onBeforeUpdate(() => {
  if (isExpandingWindow || props.suspendAnchorCompensation) return;
  const scrollEl = activeScrollEl || resolveScrollElement();
  if (!scrollEl) return;
  if (
    hiddenNewerCount.value === 0 &&
    props.pinnedToBottom &&
    distanceFromBottom(scrollEl) <= ANCHOR_PINNED_BOTTOM_THRESHOLD
  ) {
    anchorSnapshot = null;
    return;
  }
  if (
    hiddenNewerCount.value > 0 ||
    distanceFromBottom(scrollEl) > ANCHOR_PINNED_BOTTOM_THRESHOLD
  ) {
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
  if (!activeScrollEl) {
    attachScrollListeners();
  }
  compensateAnchor();
});

onBeforeUnmount(() => {
  detachScrollListeners();
  detachLightboxKeydown();
  listResizeObserver?.disconnect();
  listResizeObserver = null;
  anchorSnapshot = null;
  if (typeof window !== "undefined") {
    window.removeEventListener("keydown", handleFindKeydown);
  }
});

defineExpose({
  ensureMessageRendered,
  expandEarlierStep,
  expandNewerStep,
  expandAllMessages,
  jumpToLatestWindow,
  setVisibleWindow,
  getCurrentReadingAnchor,
  hasHiddenEarlier: () => visibleStartIndex.value > 0,
  hasHiddenNewer: () => hiddenNewerCount.value > 0,
  getVisibleStartIndex: () => visibleStartIndex.value,
  getVisibleEndIndex: () => visibleEndIndex.value,
});

function isUserMessage(message: ChatRecord) {
  return messageContent(message).type === "user";
}

function messageContent(message: ChatRecord): ChatContent {
  return message.content || { type: "bot", message: [] };
}

function messageParts(message: ChatRecord): MessagePart[] {
  const parts = messageContent(message).message;
  if (Array.isArray(parts)) return parts;
  if (typeof parts === "string") return [{ type: "plain", text: parts }];
  return [];
}

function isAttachmentPart(part: MessagePart) {
  return ["image", "record", "video", "file"].includes(part.type);
}

const INLINE_MEDIA_MARKUP_RE = /(!\[[^\]]*\]\([^)]+\)|<(?:img|video|audio)\b)/i;

function hasMediaPart(message: ChatRecord) {
  return messageParts(message).some(
    (part) =>
      part.type === "image" ||
      part.type === "record" ||
      part.type === "video" ||
      (part.type === "plain" &&
        typeof part.text === "string" &&
        INLINE_MEDIA_MARKUP_RE.test(part.text)),
  );
}

function userAttachmentParts(message: ChatRecord) {
  if (!isUserMessage(message)) return [];
  return messageParts(message).filter(isAttachmentPart);
}

function hasImageOnlyAttachments(message: ChatRecord) {
  const attachments = userAttachmentParts(message);
  return (
    attachments.length > 0 && attachments.every((part) => part.type === "image")
  );
}

function bubbleParts(message: ChatRecord) {
  if (!isUserMessage(message))
    return displayMessageParts(messageContent(message));
  return messageParts(message).filter((part) => !isAttachmentPart(part));
}

function shouldShowMessageBubble(message: ChatRecord) {
  return (
    !isUserMessage(message) ||
    isEditingMessage(message) ||
    messageContent(message).isLoading ||
    bubbleParts(message).length > 0
  );
}

function isMessageStreaming(message: ChatRecord, messageIndex: number) {
  return (
    props.isStreaming &&
    !isUserMessage(message) &&
    messageIndex === props.messages.length - 1
  );
}

function isEditingMessage(message: ChatRecord) {
  return (
    props.editingMessageId != null &&
    message.id != null &&
    String(props.editingMessageId) === String(message.id)
  );
}

const HISTORICAL_TAIL_WINDOW = 12;

const latestEditableUserIndex = computed(() => {
  for (let index = props.messages.length - 1; index >= 0; index -= 1) {
    const message = props.messages[index];
    if (
      isUserMessage(message) &&
      message.id != null &&
      !String(message.id).startsWith("local-")
    ) {
      return index;
    }
  }
  return -1;
});

function isHistoricalRow(message: ChatRecord, messageIndex: number) {
  return (
    messageIndex < props.messages.length - HISTORICAL_TAIL_WINDOW &&
    !isEditingMessage(message) &&
    !isMessageStreaming(message, messageIndex)
  );
}

function fnv1aHash(input: string): number {
  let hash = 2166136261;
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

const partTextHashCache = new WeakMap<
  MessagePart,
  { text?: string; think?: string; hash: number }
>();

function cachedPartTextHash(part: MessagePart): number {
  const prev = partTextHashCache.get(part);
  if (prev && prev.text === part.text && prev.think === part.think) {
    return prev.hash;
  }
  const raw =
    part.type === "plain"
      ? part.text || ""
      : part.type === "think"
      ? part.think || ""
      : "";
  const hash = fnv1aHash(raw);
  partTextHashCache.set(part, { text: part.text, think: part.think, hash });
  return hash;
}

interface PreviewHashCacheEntry {
  isArray: boolean;
  keys: string[];
  values: unknown[];
  childHashes: number[];
  hash: number;
}

const previewHashCache = new WeakMap<object, PreviewHashCacheEntry>();

function serializedPreviewHash(
  value: unknown,
  seen?: Set<object>,
): number {
  if (value == null) return 0;
  const t = typeof value;
  if (t === "string") return fnv1aHash(value as string);
  if (t === "number" || t === "boolean" || t === "bigint" || t === "symbol") {
    return fnv1aHash(String(value));
  }
  if (t !== "object") {
    return fnv1aHash(String(value));
  }

  const obj = value as object;
  const activeSeen = seen ?? new Set<object>();
  if (activeSeen.has(obj)) return 0x9e3779b9;
  activeSeen.add(obj);

  const cache =
    typeof previewHashCache !== "undefined" ? previewHashCache : null;

  try {
    const tag = Object.prototype.toString.call(obj);
    if (tag === "[object Date]") {
      return fnv1aHash(`Date:${(obj as Date).getTime()}`);
    }
    if (tag === "[object RegExp]") {
      const rx = obj as RegExp;
      return fnv1aHash(`RegExp:${rx.source}/${rx.flags}`);
    }
    if (Array.isArray(obj)) {
      const cached = cache?.get(obj);
      if (cached && cached.isArray && cached.values.length === obj.length) {
        let unchanged = true;
        for (let i = 0; i < obj.length; i += 1) {
          const elem = obj[i];
          if (!Object.is(elem, cached.values[i])) {
            unchanged = false;
            break;
          }
          if (elem !== null && typeof elem === "object") {
            const childHash = serializedPreviewHash(elem, activeSeen);
            if (childHash !== cached.childHashes[i]) {
              unchanged = false;
              break;
            }
          }
        }
        if (unchanged) return cached.hash;
      }

      let hash = Math.imul(2166136261 ^ obj.length, 16777619) >>> 0;
      const values = new Array<unknown>(obj.length);
      const childHashes = new Array<number>(obj.length);
      for (let i = 0; i < obj.length; i += 1) {
        const elem = obj[i];
        values[i] = elem;
        const h = serializedPreviewHash(elem, activeSeen);
        childHashes[i] = h;
        hash = Math.imul(hash ^ h, 16777619) >>> 0;
      }
      cache?.set(obj, {
        isArray: true,
        keys: [],
        values,
        childHashes,
        hash,
      });
      return hash;
    }

    const record = obj as Record<string, unknown>;
    const keys = Object.keys(record);
    const cached = cache?.get(obj);
    if (cached && !cached.isArray && cached.keys.length === keys.length) {
      let unchanged = true;
      for (let i = 0; i < keys.length; i += 1) {
        const k = keys[i];
        if (k !== cached.keys[i]) {
          unchanged = false;
          break;
        }
        const v = record[k];
        if (!Object.is(v, cached.values[i])) {
          unchanged = false;
          break;
        }
        if (v !== null && typeof v === "object") {
          const childHash = serializedPreviewHash(v, activeSeen);
          if (childHash !== cached.childHashes[i]) {
            unchanged = false;
            break;
          }
        }
      }
      if (unchanged) return cached.hash;
    }

    let hash = Math.imul(2166136261 ^ keys.length, 16777619) >>> 0;
    const values = new Array<unknown>(keys.length);
    const childHashes = new Array<number>(keys.length);
    for (let i = 0; i < keys.length; i += 1) {
      const k = keys[i];
      const v = record[k];
      values[i] = v;
      const kHash = fnv1aHash(k);
      const vHash = serializedPreviewHash(v, activeSeen);
      childHashes[i] = vHash;
      hash = Math.imul(hash ^ kHash ^ vHash, 16777619) >>> 0;
    }
    cache?.set(obj, {
      isArray: false,
      keys,
      values,
      childHashes,
      hash,
    });
    return hash;
  } catch {
    try {
      return fnv1aHash(JSON.stringify(value));
    } catch {
      return fnv1aHash(String(value));
    }
  } finally {
    activeSeen.delete(obj);
  }
}

function rowContentSignature(message: ChatRecord, messageIndex: number) {
  const content = messageContent(message);
  const parts = messageParts(message);
  let textHash = 2166136261;
  let mediaSig = 2166136261;
  let toolSig = 2166136261;
  let extraSig = 2166136261;
  let downloadMask = 0;
  let downloadBit = 0;
  for (let i = 0; i < parts.length; i += 1) {
    const part = parts[i];
    if (part.type === "plain" || part.type === "think") {
      textHash = Math.imul(textHash ^ cachedPartTextHash(part), 16777619) >>> 0;
    } else if (part.type === "tool_call" && Array.isArray(part.tool_calls)) {
      for (const tool of part.tool_calls) {
        const tHash =
          fnv1aHash(`${String(tool.id ?? "")}\0${String(tool.name ?? "")}`) ^
          serializedPreviewHash(tool.args ?? tool.arguments) ^
          serializedPreviewHash(tool.result) ^
          fnv1aHash(`${String(tool.ts ?? "")}\0${String(tool.finished_ts ?? "")}`);
        toolSig = Math.imul(toolSig ^ tHash, 16777619) >>> 0;
      }
    } else if (part.type === "reply") {
      const preview = replyPreview(part.message_id, part.selected_text);
      extraSig = Math.imul(extraSig ^ fnv1aHash(preview), 16777619) >>> 0;
    } else if (part.type === "actionrow") {
      extraSig =
        Math.imul(extraSig ^ serializedPreviewHash(part), 16777619) >>> 0;
    } else if (isAttachmentPart(part)) {
      const key =
        part.attachment_id || part.stored_filename || part.filename || "";
      if (key && downloadingFiles.value.has(key)) {
        downloadMask |= 1 << (downloadBit % 30);
      }
      downloadBit += 1;
      const mHash =
        fnv1aHash(resolvedMediaUrl(part)) ^
        (part.media_failed ? 0x517cc1b7 : 0) ^
        fnv1aHash(part.filename || "");
      mediaSig = Math.imul(mediaSig ^ mHash, 16777619) >>> 0;
    } else {
      extraSig =
        Math.imul(extraSig ^ serializedPreviewHash(part), 16777619) >>> 0;
    }
  }
  const reasoningSig = content.reasoning ? fnv1aHash(content.reasoning) : 0;
  const threadSig = message.threads
    ? message.threads
        .map(
          (th) =>
            `${th.thread_id}:${fnv1aHash(String(th.selected_text || ""))}`,
        )
        .join(",")
    : "";
  const refsSig = content.refs ? serializedPreviewHash(content.refs) : 0;
  const statsSig = content.agentStats
    ? serializedPreviewHash(content.agentStats)
    : 0;
  const recallSig = !isUserMessage(message)
    ? recallFootnotes(message)
        .map((n) => n.key)
        .join(",")
    : "";
  const loadingSig = content.isLoading ? 1 : 0;
  return `${parts.length}|${textHash}|${reasoningSig}|${mediaSig}|${toolSig}|${extraSig}|${threadSig}|${refsSig}|${statsSig}|${recallSig}|${loadingSig}|${downloadMask}|${message.created_at || ""}`;
}

function canEditMessage(message: ChatRecord, messageIndex: number) {
  return (
    props.enableEdit &&
    isUserMessage(message) &&
    messageIndex === latestEditableUserIndex.value &&
    message.id != null &&
    !String(message.id).startsWith("local-")
  );
}

function canRegenerateMessage(message: ChatRecord, messageIndex: number) {
  return (
    props.enableRegenerate &&
    !isUserMessage(message) &&
    messageIndex === props.messages.length - 1 &&
    !isMessageStreaming(message, messageIndex) &&
    Boolean(message.llm_checkpoint_id)
  );
}

function showMessageMeta(message: ChatRecord, messageIndex: number) {
  return (
    !messageContent(message).isLoading &&
    !isMessageStreaming(message, messageIndex)
  );
}

function hasNonReasoningContent(message: ChatRecord) {
  return renderBlocks(message).some((block) => block.kind === "content");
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

function handleMouseUp(event: MouseEvent, message: ChatRecord) {
  if (props.enableThreadSelection && !isUserMessage(message)) {
    emit("selectBotText", event, message);
  }
}

function messageThreads(message: ChatRecord) {
  return message.threads || [];
}

function threadCountLabel(count: number) {
  return tm("thread.count", { count });
}

function threadPreview(thread: ChatThread) {
  return truncate(thread.selected_text || tm("thread.title"), 48);
}

function resolvedMediaUrl(part: MessagePart) {
  if (part.embedded_url) return part.embedded_url;
  if (part.embedded_file?.url) return part.embedded_file.url;
  return "";
}

function partUrl(part: MessagePart) {
  const ready = resolvedMediaUrl(part);
  if (ready) return ready;
  if (part.attachment_id) {
    return fileApi.contentUrl(part.attachment_id);
  }
  const lookupFilename = part.stored_filename || part.filename;
  if (lookupFilename) {
    return fileApi.byNameUrl(lookupFilename);
  }
  return "";
}

function plainTextFromMessage(message: ChatRecord) {
  return messageParts(message)
    .filter((part) => part.type === "plain" && part.text)
    .map((part) => part.text)
    .join("\n");
}

function replyPreview(messageId?: string | number, fallback?: string) {
  if (fallback) return truncate(fallback, 80);
  const found = props.messages.find(
    (message) => String(message.id) === String(messageId),
  );
  const text = found ? plainTextFromMessage(found) : "";
  return text ? truncate(text, 80) : tm("reply.replyTo");
}

function truncate(value: string, max: number) {
  return value.length > max ? `${value.slice(0, max)}...` : value;
}

async function scrollToMessage(messageId?: string | number) {
  if (messageId == null || messageId === "") return;
  if (currentInstance?.vnode.props?.onScrollToMessage) {
    emit("scrollToMessage", messageId);
    return;
  }
  const targetId = String(messageId);
  const index = props.messages.findIndex(
    (message) => String(message.id) === targetId,
  );
  if (index < 0) return;
  const prevStart = visibleStartIndex.value;
  await ensureMessageRendered(targetId);
  const expanded = visibleStartIndex.value < prevStart;
  await nextTick();
  const escapedId =
    typeof CSS !== "undefined" && typeof CSS.escape === "function"
      ? CSS.escape(targetId)
      : targetId.replace(/["\\]/g, "\\$&");
  const byId = listRoot.value?.querySelector<HTMLElement>(
    `[data-message-id="${escapedId}"]`,
  );
  const renderedIndex = Math.max(0, index - visibleStartIndex.value);
  const targetEl =
    byId ||
    (listRoot.value?.querySelectorAll(".message-row")[renderedIndex] as
      | HTMLElement
      | undefined) ||
    null;
  if (!targetEl) return;

  const scrollEl = activeScrollEl || resolveScrollElement();
  let useInstantJump = expanded;
  if (!useInstantJump && scrollEl) {
    const cRect = scrollEl.getBoundingClientRect();
    const tRect = targetEl.getBoundingClientRect();
    const viewH = Math.max(scrollEl.clientHeight || cRect.height || 600, 300);
    if (Math.abs(tRect.top - cRect.top) > viewH * 3) {
      useInstantJump = true;
    }
  }

  anchorSnapshot = null;
  targetEl.scrollIntoView({
    behavior: useInstantJump ? "auto" : "smooth",
    block: "center",
  });
  if (
    useInstantJump &&
    scrollEl &&
    typeof window !== "undefined" &&
    typeof window.requestAnimationFrame === "function"
  ) {
    for (let pass = 0; pass < 2; pass += 1) {
      await new Promise<void>((resolve) =>
        window.requestAnimationFrame(() => resolve()),
      );
      if (!targetEl.isConnected) return;
      const cRect = scrollEl.getBoundingClientRect();
      const tRect = targetEl.getBoundingClientRect();
      const targetCenter = (tRect.top + tRect.bottom) / 2;
      const viewCenter = (cRect.top + cRect.bottom) / 2;
      if (Math.abs(targetCenter - viewCenter) > 8) {
        targetEl.scrollIntoView({ behavior: "auto", block: "center" });
      } else {
        break;
      }
    }
    captureAnchor(scrollEl, Date.now());
  }
}

function formatJson(value: unknown) {
  if (typeof value === "string") {
    const parsed = parseJsonSafe(value);
    if (parsed !== value) return JSON.stringify(parsed, null, 2);
    return value;
  }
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

function messageRefs(message: ChatRecord) {
  return resolvedMessageRefs(message).used;
}

function resolvedMessageRefs(message: ChatRecord) {
  return normalizeRefs(messageContent(message).refs);
}

function normalizeRefs(refs: unknown) {
  if (!refs) return { used: [] as Array<Record<string, unknown>> };
  const used = Array.isArray((refs as any)?.used)
    ? (refs as any).used
    : Array.isArray(refs)
    ? refs
    : [];
  return { used: normalizeRefItems(used) };
}

function normalizeRefItems(items: unknown[]) {
  return items
    .map((item: any) => ({
      index: item?.index,
      title: item?.title || item?.url || tm("refs.title"),
      url: item?.url,
      snippet: item?.snippet,
      favicon: item?.favicon,
    }))
    .filter((item) => item.url);
}

function handleOpenRefs(refs: unknown) {
  if (!props.manageRefsSidebar) {
    emit("openRefs", refs);
    return;
  }
  selectedRefs.value =
    refs && typeof refs === "object" ? (refs as Record<string, unknown>) : null;
  refsSidebarOpen.value = true;
}

interface RecallFootnote {
  key: string;
  label: string;
  query: Record<string, string>;
}

const RECALL_TOOL_PATTERN =
  /(memory|recall|remember|dream|desk|diary|obsession|companion|mri|soul|life_fact)/i;

function safeRecallText(value: unknown, maxLen = 36): string {
  if (typeof value !== "string") return "";
  return value.trim().slice(0, maxLen);
}

function recallFootnotes(message: ChatRecord): RecallFootnote[] {
  if (isUserMessage(message)) return [];
  const content = messageContent(message) as unknown as Record<string, unknown>;
  const results: RecallFootnote[] = [];
  const seen = new Set<string>();

  const push = (label: string, query: Record<string, string>) => {
    const clean = safeRecallText(label, 36);
    if (!clean || seen.has(clean) || results.length >= 3) return;
    seen.add(clean);
    results.push({
      key: `${query.view || "mri"}-${clean}`,
      label: clean,
      query,
    });
  };

  for (const field of [
    "recall_refs",
    "memory_refs",
    "companion_recalls",
    "recalls",
  ]) {
    const raw = content[field];
    if (!Array.isArray(raw)) continue;
    for (const item of raw) {
      if (typeof item === "string") {
        push(item, { view: "mri" });
      } else if (item && typeof item === "object") {
        const obj = item as Record<string, unknown>;
        const title = safeRecallText(obj.title ?? obj.label ?? obj.topic, 36);
        const id = safeRecallText(obj.id ?? obj.node_id, 64);
        const view = safeRecallText(obj.screen ?? obj.view, 16) || "mri";
        if (title) {
          push(title, { view, ...(id ? { node: id } : {}) });
        }
      }
    }
  }

  const parts = Array.isArray(content.message) ? content.message : [];
  for (const part of parts) {
    if (!part || typeof part !== "object" || (part as any).type !== "tool_call") {
      continue;
    }
    const calls = Array.isArray((part as any).tool_calls)
      ? (part as any).tool_calls
      : [];
    for (const tool of calls) {
      if (!tool || typeof tool !== "object") continue;
      const toolName = safeRecallText((tool as any).name, 64);
      if (!RECALL_TOOL_PATTERN.test(toolName)) continue;
      const argsRaw = parseJsonSafe((tool as any).args ?? (tool as any).arguments);
      const args =
        argsRaw && typeof argsRaw === "object"
          ? (argsRaw as Record<string, unknown>)
          : null;
      const label =
        (args &&
          safeRecallText(
            args.query ?? args.topic ?? args.title ?? args.keyword ?? args.text,
            32,
          )) ||
        "";
      if (!label) continue;
      const view = /desk|note|dream/i.test(toolName) ? "desk" : "mri";
      push(label, { view });
    }
  }

  return results;
}

function openRecallFootnote(note: RecallFootnote) {
  void router.push({
    path: "/plugin-view/astrbot_plugin_cat_companion/companion",
    query: note.query,
  });
}

function normalizeToolCall(tool: Record<string, unknown>) {
  const normalized = { ...tool };
  normalized.args = normalized.args ?? normalized.arguments ?? {};
  normalized.ts = normalized.ts ?? Date.now() / 1000;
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

async function copyMessage(message: ChatRecord) {
  const text = plainTextFromMessage(message);
  if (!text) return;
  await copyToClipboard(text);
}

async function downloadPart(part: MessagePart) {
  const key = part.attachment_id || part.stored_filename || part.filename || "";
  if (!key) return;
  downloadingFiles.value = new Set(downloadingFiles.value).add(key);
  try {
    const response = await axios.get(partUrl(part), { responseType: "blob" });
    const url = URL.createObjectURL(response.data);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = part.filename || "file";
    anchor.click();
    URL.revokeObjectURL(url);
  } finally {
    const next = new Set(downloadingFiles.value);
    next.delete(key);
    downloadingFiles.value = next;
  }
}

function clampLightboxZoom(value: number) {
  return Math.max(1, Math.min(3, Math.round(value * 100) / 100));
}

function adjustLightboxZoom(delta: number) {
  imagePreview.zoom = clampLightboxZoom(imagePreview.zoom + delta);
}

function resetLightboxZoom() {
  imagePreview.zoom = 1;
}

function toggleLightboxDoubleClickZoom() {
  imagePreview.zoom = imagePreview.zoom > 1 ? 1 : 2;
}

function handleLightboxWheel(event: WheelEvent) {
  if (!imagePreview.visible) return;
  const step = event.deltaY < 0 ? 0.2 : -0.2;
  adjustLightboxZoom(step);
}

function stepLightboxImage(delta: number) {
  const images = lightboxImages.value;
  if (images.length <= 1) return;
  const nextIndex = (imagePreview.index + delta + images.length) % images.length;
  imagePreview.index = nextIndex;
  imagePreview.url = images[nextIndex].url;
  imagePreview.zoom = 1;
}

function handleLightboxKeydown(event: KeyboardEvent) {
  if (!imagePreview.visible) return;
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    closeImage();
    return;
  }
  if (event.key === "ArrowLeft") {
    event.preventDefault();
    stepLightboxImage(-1);
    return;
  }
  if (event.key === "ArrowRight") {
    event.preventDefault();
    stepLightboxImage(1);
    return;
  }
  if (event.key === "+" || event.key === "=") {
    event.preventDefault();
    adjustLightboxZoom(0.25);
    return;
  }
  if (event.key === "-" || event.key === "_") {
    event.preventDefault();
    adjustLightboxZoom(-0.25);
    return;
  }
  if (event.key === "0") {
    event.preventDefault();
    resetLightboxZoom();
  }
}

function attachLightboxKeydown() {
  if (typeof window !== "undefined") {
    window.addEventListener("keydown", handleLightboxKeydown, true);
  }
}

function detachLightboxKeydown() {
  if (typeof window !== "undefined") {
    window.removeEventListener("keydown", handleLightboxKeydown, true);
  }
}

function openImage(url: string, event?: MouseEvent) {
  if (!url) return;
  const currentTarget = event?.currentTarget;
  lightboxTriggerEl =
    currentTarget instanceof HTMLElement
      ? currentTarget
      : document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
  const foundIdx = conversationImages.value.findIndex((item) => item.url === url);
  imagePreview.index = foundIdx >= 0 ? foundIdx : 0;
  imagePreview.url = url;
  imagePreview.zoom = 1;
  imagePreview.visible = true;
  attachLightboxKeydown();
  void nextTick(() => {
    lightboxDialogRef.value?.focus?.();
  });
}

function restoreLightboxFocus() {
  const target = lightboxTriggerEl;
  lightboxTriggerEl = null;
  if (target && target.isConnected) {
    void nextTick(() => {
      target.focus?.();
    });
  }
}

function closeImage() {
  const wasVisible = imagePreview.visible;
  imagePreview.visible = false;
  imagePreview.url = "";
  imagePreview.zoom = 1;
  detachLightboxKeydown();
  if (wasVisible) {
    restoreLightboxFocus();
  } else {
    lightboxTriggerEl = null;
  }
}

watch(
  () => imagePreview.visible,
  (visible, wasVisible) => {
    if (!visible) {
      detachLightboxKeydown();
      imagePreview.zoom = 1;
      if (wasVisible && lightboxTriggerEl) {
        restoreLightboxFocus();
      }
    }
  },
);

function formatTime(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function inputTokens(stats: any) {
  const usage = stats?.token_usage || {};
  return usage.input_other || 0;
}

function outputTokens(stats: any) {
  return stats?.token_usage?.output || 0;
}

function cachedInputTokens(stats: any) {
  return stats?.token_usage?.input_cached || 0;
}

function agentDuration(stats: any) {
  const directDuration = readPositiveNumber(stats, [
    "duration",
    "total_duration",
  ]);
  if (directDuration !== null) return formatDuration(directDuration);

  const startTime = readPositiveNumber(stats, ["start_time"]);
  const endTime = readPositiveNumber(stats, ["end_time"]);
  if (startTime === null || endTime === null || endTime < startTime) return "-";
  return formatDuration(endTime - startTime);
}

function agentTtft(stats: any) {
  const ttft = readPositiveNumber(stats, [
    "time_to_first_token",
    "ttft",
    "first_token_latency",
  ]);
  if (ttft === null) return "";
  return formatDuration(ttft);
}

function readPositiveNumber(source: any, keys: string[]) {
  for (const key of keys) {
    const value = Number(source?.[key]);
    if (Number.isFinite(value) && value > 0) return value;
  }
  return null;
}

function formatDuration(seconds: number) {
  if (seconds < 1) return `${Math.round(seconds * 1000)}ms`;
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const minutes = Math.floor(seconds / 60);
  const restSeconds = Math.round(seconds % 60);
  return `${minutes}m ${restSeconds}s`;
}
</script>

<style scoped>
.chat-message-list {
  container: chat-messages / inline-size;
  --chat-border: rgba(var(--v-border-color), 0.16);
  --chat-muted: rgba(var(--v-theme-on-surface), 0.62);
  width: 100%;
  color: rgb(var(--v-theme-on-surface));
}

.chat-message-list.is-dark {
  --chat-border: rgba(255, 255, 255, 0.1);
}

.earlier-messages-bar,
.newer-messages-bar {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  margin: 0 auto 16px;
  padding: 6px 10px;
}

.newer-messages-bar {
  margin: 16px auto 0;
}

.earlier-messages-btn,
.earlier-messages-all-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 12px;
  border: 1px solid var(--chat-border);
  border-radius: 999px;
  background: rgba(var(--v-theme-surface), 0.72);
  color: var(--chat-muted);
  font-size: 12px;
  line-height: 1.4;
  cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}

.earlier-messages-btn:hover,
.earlier-messages-all-btn:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgb(var(--v-theme-on-surface));
  border-color: rgba(var(--v-theme-on-surface), 0.24);
}

.earlier-messages-action {
  color: rgb(var(--v-theme-primary));
  font-weight: 500;
}

.earlier-messages-sep {
  opacity: 0.55;
}

.messages-list {
  display: flex;
  flex-direction: column;
  gap: 22px;
  overflow-anchor: none;
}

.message-row {
  display: flex;
  gap: 10px;
  max-width: 100%;
}

.message-row.is-historical {
  content-visibility: auto;
  contain-intrinsic-size: auto 104px;
}

.message-row.is-historical.message-row--has-media,
.message-row.message-row--has-media {
  content-visibility: visible;
  contain-intrinsic-size: none;
}

.message-row.from-user {
  justify-content: flex-end;
}

.message-stack {
  display: flex;
  flex-direction: column;
  max-width: min(760px, 82%);
}

.from-bot .message-stack {
  flex: 1 1 0;
  min-width: 0;
  max-width: 760px;
}

.from-user .message-stack {
  align-items: flex-end;
  max-width: 60%;
}

.sent-attachments {
  display: flex;
  max-width: 100%;
  gap: 10px;
  margin-bottom: 8px;
  padding: 2px 2px 4px;
  overflow-x: auto;
  overflow-y: hidden;
  scrollbar-width: thin;
}

.sent-attachments.has-media {
  flex-wrap: wrap;
  justify-content: flex-end;
}

.sent-attachment-card {
  --attachment-color: #607d8b;
  position: relative;
  display: inline-flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: flex-start;
  gap: 8px;
  height: 60px;
  overflow: hidden;
  border: 0;
  border-radius: 8px;
  background: rgba(var(--v-theme-on-surface), 0.055);
  color: rgb(var(--v-theme-on-surface));
}

.sent-image-card {
  width: 64px;
  padding: 0;
  border: 0;
  cursor: zoom-in;
}

.sent-image-card img {
  width: 100%;
  height: 100%;
  border-radius: 8px;
  object-fit: cover;
}

.sent-attachments.images-only {
  max-width: min(420px, 100%);
}

.sent-attachments.images-only .sent-image-card {
  width: 180px;
  height: 180px;
}

.sent-attachments.images-only .sent-image-card img {
  object-fit: cover;
  background: rgba(var(--v-theme-on-surface), 0.04);
}

.sent-file-card {
  width: 236px;
  padding: 8px 10px;
  background: rgba(var(--v-theme-on-surface), 0.055);
  background: linear-gradient(
    90deg,
    color-mix(in srgb, var(--attachment-color) 14%, transparent),
    rgba(var(--v-theme-on-surface), 0.055) 62%
  );
}

.sent-attachment-icon {
  display: inline-flex;
  flex-shrink: 0;
  min-width: 36px;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 1px;
  color: var(--attachment-color);
}

.sent-file-card.sent-media-card {
  display: grid;
  align-self: flex-start;
  grid-template-columns: auto minmax(0, 1fr) auto;
  width: 320px;
  max-width: 100%;
  height: auto;
}

.sent-media-card .audio-part,
.sent-media-card .video-part {
  grid-column: 1 / -1;
  width: 100%;
  margin-top: 0;
}

.sent-attachment-icon-symbol {
  color: var(--attachment-color);
}

.sent-attachment-ext {
  max-width: 58px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 10px;
  font-weight: 700;
  line-height: 12px;
  color: var(--attachment-color);
}

.sent-attachment-name {
  min-width: 0;
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
  line-height: 18px;
}

.bot-avatar {
  align-self: flex-start;
  flex-shrink: 0;
  margin-top: 2px;
  overflow: hidden;
  color: rgb(var(--v-theme-primary));
  user-select: none;
}

.bot-avatar-img {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
  object-position: center 20%;
  pointer-events: none;
  user-select: none;
}

.message-bubble {
  border-radius: 8px;
  padding: 10px 14px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}

.message-bubble.user {
  color: rgb(var(--v-theme-primaryText));
  padding: 12px 18px;
  font-size: 15px;
  max-width: 100%;
  border-radius: 16px;
  background: rgba(var(--v-theme-primary), 0.16);
}

.message-bubble.bot {
  background: transparent;
  padding-left: 0;
}

.plain-content {
  white-space: pre-wrap;
}

.inline-message-editor {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: min(420px, 72vw);
}

.inline-message-editor-input {
  width: 100%;
  min-height: 0;
  max-height: 220px;
  padding: 0;
  border: 0;
  outline: 0;
  resize: vertical;
  background: transparent;
  color: inherit;
  font: inherit;
  line-height: 1.65;
  white-space: pre-wrap;
}

.inline-message-editor-actions {
  display: flex;
  justify-content: flex-end;
  gap: 6px;
  margin-top: 2px;
}

.inline-message-editor-action {
  min-height: 34px;
  padding: 0 14px;
  border-radius: 14px;
}

.chat-message-list :deep(.markdown-content p) {
  margin: 0.25rem 0;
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

.reply-quote {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 6px;
  border: 0;
  border-left: 3px solid rgb(var(--v-theme-primary));
  border-radius: 6px;
  padding: 7px 9px;
  margin-bottom: 8px;
  background: rgba(var(--v-theme-primary), 0.08);
  color: inherit;
  cursor: pointer;
  text-align: left;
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
  max-width: min(420px, 100%);
  max-height: 360px;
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
  max-height: 360px;
  border-radius: 8px;
}

.file-part {
  --attachment-color: #607d8b;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  width: min(420px, 100%);
  margin-top: 8px;
  padding: 9px 8px 9px 10px;
  border: 0;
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

.file-part-action {
  color: rgb(var(--v-theme-on-surface));
  opacity: 0.72;
}

.file-part:hover .file-part-action {
  opacity: 1;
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

.tool-call-inline-status {
  color: var(--chat-muted);
  font-size: 12px;
}

.message-meta {
  display: flex;
  align-items: center;
  gap: 2px;
  min-height: 24px;
  color: var(--chat-muted);
  font-size: 12px;
}

.message-meta-refs {
  display: flex;
  align-items: center;
}

.from-bot .message-meta :deep(> .v-btn:first-child) {
  margin-inline-start: -6px;
}

.from-bot .message-time:not(:first-child) {
  margin-inline-start: 6px;
}

.message-thread-meta {
  min-height: 24px;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 0;
  border-radius: 8px;
  padding: 0 6px;
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: 12px;
  line-height: 24px;
  cursor: pointer;
}

.message-thread-meta:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.thread-menu-item {
  max-width: min(320px, 72vw);
}

.thread-menu-title {
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
}

.from-user .message-meta {
  justify-content: flex-end;
}

@media (hover: hover) and (pointer: fine) {
  .from-user .message-meta {
    opacity: 0;
    pointer-events: none;
  }

  .from-user:hover .message-meta,
  .from-user:focus-within .message-meta {
    opacity: 1;
    pointer-events: auto;
  }
}

.stats-card {
  min-width: 150px;
  padding: 8px 10px;
}

.stats-row {
  display: flex;
  justify-content: space-between;
  margin-bottom: 4px;
  padding: 2px 0;
  font-size: 13px;
  line-height: 1.35;
}

.stats-row span {
  color: var(--chat-muted);
}

.stats-row strong {
  font-size: 12px;
  font-weight: 600;
}

.threaded-message-content {
  color: inherit;
}

.image-preview-overlay {
  display: flex;
  align-items: center;
  justify-content: center;
}

.preview-image {
  max-width: min(92vw, 1200px);
  max-height: 90vh;
  object-fit: contain;
  cursor: zoom-out;
}

.variant-thread .messages-list {
  gap: 14px;
}

.variant-thread .message-stack {
  max-width: min(300px, 86%);
}

.variant-thread .from-user .message-stack {
  max-width: 78%;
}

.variant-thread .bot-avatar-symbol {
  font-size: 14px;
}

.variant-thread .from-bot .bot-avatar {
  display: none;
}

.variant-thread .from-bot .message-stack {
  max-width: 100%;
}

.variant-thread .message-bubble {
  padding: 9px 12px;
  border-radius: 18px;
  font-size: 14px;
}

.variant-thread .message-bubble.user {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  background: rgb(var(--v-theme-on-surface));
  color: rgb(var(--v-theme-surface));
}

.variant-thread .message-bubble.bot {
  border: 0;
  background: transparent;
  padding-left: 12px;
}

@container chat-messages (max-width: 600px) {
  .message-row.from-bot .bot-avatar {
    display: none;
  }

  .message-bubble.bot {
    padding-inline: 0;
  }
}

@media (max-width: 760px) {
  .messages-list {
    gap: 18px;
  }

  .message-row.from-bot {
    flex-direction: column;
    gap: 2px;
  }

  .message-row.from-bot .bot-avatar {
    display: none;
  }

  .message-row.from-bot .message-stack {
    max-width: 100%;
  }

  .message-stack {
    max-width: 88%;
  }

  .from-user .message-stack {
    max-width: 82%;
  }

  .sent-file-card {
    width: min(220px, calc(100vw - 28px));
    height: 58px;
  }

  .sent-image-card {
    width: 58px;
    height: 58px;
  }

  .sent-attachments.images-only .sent-image-card {
    width: min(180px, calc(100vw - 52px));
    height: min(180px, calc(100vw - 52px));
  }

  .message-bubble {
    padding: 9px 12px;
  }

  .message-bubble.user {
    padding: 10px 14px;
  }

  .inline-message-editor {
    min-width: min(100%, calc(100vw - 36px));
  }

  .image-part img {
    max-width: min(100%, calc(100vw - 36px));
    max-height: 300px;
  }

  .video-part {
    max-height: 300px;
  }

  .variant-thread .messages-list {
    gap: 12px;
  }

  .variant-thread .message-stack,
  .variant-thread .from-bot .message-stack {
    max-width: 100%;
  }

  .variant-thread .from-user .message-stack {
    max-width: 82%;
  }

  .variant-thread .message-bubble.bot {
    padding-left: 0;
  }
}

.recall-footnotes {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 6px;
  padding-left: 2px;
}

.recall-footnote-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 100%;
  padding: 2px 9px;
  border-radius: 999px;
  border: 1px solid var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.03));
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.62));
  font-size: 11.5px;
  line-height: 1.45;
  cursor: pointer;
  transition:
    border-color 140ms ease,
    color 140ms ease,
    background-color 140ms ease;
}

.recall-footnote-pill:hover {
  border-color: var(--obs-indigo, rgba(99, 102, 241, 0.45));
  background: var(--obs-indigo-soft, rgba(99, 102, 241, 0.08));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
}

.recall-footnote-glyph {
  color: var(--obs-indigo, #8b96ff);
  font-size: 10px;
  flex-shrink: 0;
}

.recall-footnote-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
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

.image-lightbox-dialog {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  width: 100vw;
  height: 100vh;
  padding: 20px;
  outline: none;
}

.image-lightbox-toolbar {
  position: fixed;
  top: 16px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 4;
  display: inline-flex;
  align-items: center;
  gap: 12px;
  padding: 6px 10px;
  border-radius: 999px;
  background: rgba(16, 19, 28, 0.84);
  border: 1px solid rgba(255, 255, 255, 0.16);
  color: #f3f5fa;
  backdrop-filter: blur(10px);
}

.image-lightbox-nav-group,
.image-lightbox-zoom-group {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.image-lightbox-counter {
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  padding: 0 6px;
  color: rgba(243, 245, 250, 0.88);
}

.image-lightbox-btn,
.image-lightbox-zoom-readout {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 28px;
  height: 28px;
  padding: 0 6px;
  border: 0;
  border-radius: 999px;
  background: transparent;
  color: #f3f5fa;
  font-size: 12px;
  cursor: pointer;
  transition: background-color 140ms ease;
}

.image-lightbox-btn:hover:not(:disabled),
.image-lightbox-zoom-readout:hover {
  background: rgba(255, 255, 255, 0.14);
}

.image-lightbox-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.image-lightbox-stage {
  display: flex;
  align-items: center;
  justify-content: center;
  max-width: 92vw;
  max-height: 84vh;
  overflow: auto;
}

.image-lightbox-stage .preview-image {
  max-width: 90vw;
  max-height: 82vh;
  object-fit: contain;
  transform-origin: center center;
  transition: transform 140ms ease;
  cursor: zoom-in;
}

.image-lightbox-stage .preview-image.is-zoomed {
  cursor: zoom-out;
}

@media (prefers-reduced-motion: reduce) {
  .image-lightbox-stage .preview-image,
  .image-lightbox-btn,
  .image-lightbox-zoom-readout {
    transition: none;
  }
}
</style>
