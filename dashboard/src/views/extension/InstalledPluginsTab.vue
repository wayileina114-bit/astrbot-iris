<script setup>
import ExtensionCard from "@/components/shared/ExtensionCard.vue";
import {
  readPinnedExtensions,
  writePinnedExtensions,
} from "./extensionPreferenceStorage.mjs";
import { computed, ref, watch } from "vue";
import { Plus, RefreshCw } from "@lucide/vue";
import { useDelayedLoading } from "@/utils/livingMotion";

const props = defineProps({
  state: {
    type: Object,
    required: true,
  },
});

const {
  commonStore,
  t,
  tm,
  router,
  route,
  getSelectedGitHubProxy,
  conflictDialog,
  checkAndPromptConflicts,
  handleConflictConfirm,
  fileInput,
  activeTab,
  validTabs,
  isValidTab,
  getLocationHash,
  extractTabFromHash,
  syncTabFromHash,
  snack_message,
  snack_show,
  snack_success,
  configDialog,
  extension_config,
  pluginMarketData,
  loadingDialog,
  curr_namespace,
  updatingAll,
  readmeDialog,
  forceUpdateDialog,
  updateAllConfirmDialog,
  changelogDialog,
  pluginSearch,
  currentPage,
  dangerConfirmDialog,
  selectedDangerPlugin,
  selectedMarketInstallPlugin,
  installSupport,
  versionSupportDialog,
  showUninstallDialog,
  uninstallTarget,
  showSourceDialog,
  showSourceManagerDialog,
  sourceName,
  sourceUrl,
  customSources,
  selectedSource,
  showRemoveSourceDialog,
  sourceToRemove,
  editingSource,
  originalSourceUrl,
  sourceBindingDialog,
  selectedSourceBindingCandidate,
  extension_url,
  dialog,
  upload_file,
  uploadTab,
  showPluginFullName,
  marketSearch,
  debouncedMarketSearch,
  refreshingMarket,
  sortBy,
  sortOrder,
  randomPluginNames,
  normalizeStr,
  toPinyinText,
  toInitials,
  filteredExtensions,
  filteredPlugins,
  filteredMarketPlugins,
  sortedPlugins,
  RANDOM_PLUGINS_COUNT,
  randomPlugins,
  shufflePlugins,
  refreshRandomPlugins,
  displayItemsPerPage,
  totalPages,
  paginatedPlugins,
  updatableExtensions,
  toast,
  resetLoadingDialog,
  onLoadingDialogResult,
  failedPluginItems,
  getExtensions,
  reloadFailedPlugin,
  checkUpdate,
  uninstallExtension,
  requestUninstallFailedPlugin,
  handleUninstallConfirm,
  updateExtension,
  showUpdateAllConfirm,
  confirmUpdateAll,
  cancelUpdateAll,
  confirmForceUpdate,
  updateAllExtensions,
  pluginOn,
  pluginOff,
  openExtensionConfig,
  updateConfig,
  showPluginInfo,
  reloadPlugin,
  viewReadme,
  viewChangelog,
  openInstallDialog,
  handleInstallPlugin,
  confirmDangerInstall,
  cancelDangerInstall,
  loadCustomSources,
  saveCustomSources,
  addCustomSource,
  openSourceManagerDialog,
  selectPluginSource,
  editCustomSource,
  removeCustomSource,
  confirmRemoveSource,
  saveCustomSource,
  openPluginSourceBindingDialog,
  closePluginSourceBindingDialog,
  confirmPluginSourceBinding,
  trimExtensionName,
  checkAlreadyInstalled,
  showVersionSupportWarning,
  continueInstallIgnoringVersionWarning,
  cancelInstallOnVersionWarning,
  newExtension,
  normalizePlatformList,
  getPlatformDisplayList,
  resolveSelectedInstallPlugin,
  selectedInstallPlugin,
  checkInstallVersionSupport,
  refreshPluginMarket,
  handleLocaleChange,
  searchDebounceTimer,
} = props.state;

const openPluginDetail = (extension) => {
  if (!extension?.name) return;
  router.push({
    name: "ExtensionDetails",
    params: { pluginId: extension.name },
  });
};

const openPluginView = (extension, targetPage = null) => {
  const pages = extension?.pages;
  if (!Array.isArray(pages) || pages.length === 0 || !extension?.name) return;
  const pageName = targetPage && pages.includes(targetPage) ? targetPage : pages[0];
  router.push({
    name: "PluginView",
    params: {
      pluginName: extension.name,
      pageName,
    },
  });
};

const getCompanionShortcuts = (extension) => {
  if (extension?.name !== "astrbot_plugin_cat_companion" || !extension?.activated) {
    return [];
  }
  const pages = Array.isArray(extension.pages) ? extension.pages : [];
  const shortcuts = [];
  const obsPage = pages.find((p) => p === "companion" || String(p).toLowerCase().includes("companion"));
  if (obsPage) {
    shortcuts.push({ label: "观星台", page: obsPage });
  }
  const routePage = pages.find((p) => String(p).includes("模型分工") || String(p).toLowerCase().includes("routing") || String(p).toLowerCase().includes("model"));
  if (routePage && routePage !== obsPage) {
    shortcuts.push({ label: "配线架", page: routePage });
  }
  return shortcuts;
};

const pinnedExtensionNames = ref(readPinnedExtensions());

const pinnedExtensionOrder = computed(() => {
  const order = new Map();
  pinnedExtensionNames.value.forEach((name, index) => {
    order.set(name, index);
  });
  return order;
});

const sortedInstalledPlugins = computed(() => {
  const order = pinnedExtensionOrder.value;
  return [...filteredPlugins.value].sort((a, b) => {
    const aIndex = order.has(a?.name)
      ? order.get(a.name)
      : Number.POSITIVE_INFINITY;
    const bIndex = order.has(b?.name)
      ? order.get(b.name)
      : Number.POSITIVE_INFINITY;

    if (aIndex !== bIndex) {
      return aIndex - bIndex;
    }
    return 0;
  });
});

watch(
  pinnedExtensionNames,
  (names) => {
    writePinnedExtensions(names);
  },
  { deep: true },
);

const isPinnedExtension = (extension) => {
  const name = extension?.name;
  return !!name && pinnedExtensionOrder.value.has(name);
};

const togglePinnedExtension = (extension) => {
  const name = extension?.name;
  if (!name) return;

  const next = pinnedExtensionNames.value.filter((item) => item !== name);
  if (next.length === pinnedExtensionNames.value.length) {
    next.unshift(name);
  }
  pinnedExtensionNames.value = next;
};
const showInstalledProgress = useDelayedLoading(
  () => props.state.loading_.value && sortedInstalledPlugins.value.length === 0,
);
</script>

<template>
  <div class="plugin-list-pane" v-show="activeTab === 'installed'" style="position: relative;">
    <div v-if="showInstalledProgress" class="iris-load-bar" role="progressbar" aria-busy="true" aria-label="Loading plugins" />
    <div class="pt-4"></div>
    <v-card
      v-if="failedPluginItems.length > 0"
      class="mb-4 rounded-lg"
      variant="tonal"
      color="warning"
    >
      <v-card-title class="d-flex align-center">
        <v-icon color="warning" class="mr-2">mdi-alert-circle</v-icon>
        {{ tm("failedPlugins.title", { count: failedPluginItems.length }) }}
      </v-card-title>
      <v-card-text class="pt-0">
        <div class="text-body-2 mb-3">
          {{ tm("failedPlugins.hint") }}
        </div>
        <v-table density="compact">
          <thead>
            <tr>
              <th>{{ tm("failedPlugins.columns.plugin") }}</th>
              <th>{{ tm("failedPlugins.columns.error") }}</th>
              <th class="text-right">{{ tm("buttons.actions") }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="plugin in failedPluginItems" :key="plugin.dir_name">
              <td>
                <div class="font-weight-medium">
                  {{ plugin.display_name }}
                </div>
                <div class="text-caption text-medium-emphasis">
                  {{ plugin.dir_name }}
                </div>
              </td>
              <td style="max-width: 520px">
                <div
                  class="text-caption text-medium-emphasis"
                  style="
                    display: -webkit-box;
                    -webkit-line-clamp: 2;
                    line-clamp: 2;
                    -webkit-box-orient: vertical;
                    overflow: hidden;
                  "
                >
                  {{ plugin.error || tm("status.unknown") }}
                </div>
              </td>
              <td class="text-right">
                <v-btn
                  size="small"
                  variant="tonal"
                  color="primary"
                  class="mr-2"
                  prepend-icon="mdi-refresh"
                  @click="reloadFailedPlugin(plugin.dir_name)"
                >
                  {{ tm("buttons.reload") }}
                </v-btn>
                <v-btn
                  size="small"
                  variant="tonal"
                  color="error"
                  prepend-icon="mdi-delete"
                  :disabled="plugin.reserved"
                  @click="requestUninstallFailedPlugin(plugin.dir_name)"
                >
                  {{ tm("buttons.uninstall") }}
                </v-btn>
              </td>
            </tr>
          </tbody>
        </v-table>
      </v-card-text>
    </v-card>

    <Transition name="motion-settle">
      <div
        v-if="props.state.loading_.value && sortedInstalledPlugins.length === 0"
        key="loading"
      />

      <v-row v-else-if="sortedInstalledPlugins.length === 0" key="empty" class="text-center">
        <v-col cols="12" class="plugins-empty-state">
          <v-icon size="40" class="plugins-empty-state__icon mb-3"
            >mdi-puzzle-outline</v-icon
          >
          <div class="plugins-empty-state__title mb-1">{{ tm("empty.noPlugins") }}</div>
          <div class="plugins-empty-state__desc">
            {{ tm("empty.noPluginsDesc") }}
          </div>
        </v-col>
      </v-row>

      <v-row v-else key="list">
        <v-col
          cols="12"
          md="6"
          v-for="extension in sortedInstalledPlugins"
          :key="extension.name"
          class="pb-2"
        >
          <div class="extension-card-slot">
            <ExtensionCard
              :extension="extension"
              :is-pinned="isPinnedExtension(extension)"
              class="rounded-lg extension-card-slot__card"
              style="background-color: rgb(var(--v-theme-mcpCardBg))"
              @click="openPluginDetail(extension)"
              @toggle-pin="togglePinnedExtension(extension)"
              @configure="openExtensionConfig(extension.name)"
              @uninstall="
                (ext, options) => uninstallExtension(ext.name, options)
              "
              @update="updateExtension(extension.name)"
              @reload="reloadPlugin(extension.name)"
              @toggle-activation="
                extension.activated ? pluginOff(extension) : pluginOn(extension)
              "
              @view-handlers="showPluginInfo(extension)"
              @view-readme="viewReadme(extension)"
              @view-changelog="viewChangelog(extension)"
              @open-view="openPluginView(extension)"
              @change-source="openPluginSourceBindingDialog(extension)"
            >
            </ExtensionCard>
            <div
              v-if="getCompanionShortcuts(extension).length"
              class="companion-shortcuts"
              @click.stop
            >
              <button
                v-for="link in getCompanionShortcuts(extension)"
                :key="link.page"
                type="button"
                class="companion-shortcut-pill"
                @click.stop="openPluginView(extension, link.page)"
              >
                <span>{{ link.label }}</span>
                <span aria-hidden="true">↗</span>
              </button>
            </div>
          </div>
        </v-col>
      </v-row>
    </Transition>

    <v-dialog v-model="sourceBindingDialog.show" max-width="680">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6 d-flex align-center">
          {{
            sourceBindingDialog.pendingUpdate
              ? tm("dialogs.sourceBinding.selectTitle")
              : tm("dialogs.sourceBinding.title")
          }}
        </v-card-title>
        <v-card-text>
          <div
            v-if="sourceBindingDialog.extension"
            class="text-body-2 text-medium-emphasis mb-3"
          >
            {{
              sourceBindingDialog.extension.display_name ||
              sourceBindingDialog.extension.name
            }}
          </div>

          <v-progress-linear
            v-if="sourceBindingDialog.loading"
            color="primary"
            indeterminate
          />

          <v-alert
            v-else-if="sourceBindingDialog.candidates.length === 0"
            type="info"
            variant="tonal"
            density="comfortable"
          >
            {{ tm("dialogs.sourceBinding.noCandidates") }}
          </v-alert>

          <v-radio-group
            v-else
            v-model="sourceBindingDialog.selectedKey"
            hide-details
          >
            <v-radio
              v-for="candidate in sourceBindingDialog.candidates"
              :key="candidate.key"
              :value="candidate.key"
              color="primary"
            >
              <template #label>
                <div class="py-2">
                  <div class="font-weight-medium">
                    {{ candidate.registry_name }}
                  </div>
                </div>
              </template>
            </v-radio>
          </v-radio-group>
          <div
            v-if="selectedSourceBindingCandidate"
            class="text-caption text-medium-emphasis mt-2"
          >
            <div>
              {{ tm("dialogs.sourceBinding.installDestination") }}:
              {{
                selectedSourceBindingCandidate.download_url ||
                selectedSourceBindingCandidate.repo
              }}
            </div>
            <div class="d-flex align-center" style="gap: 4px">
              <span>{{ tm("table.headers.version") }}:</span>
              <span
                v-if="
                  selectedSourceBindingCandidate.validation_status === 'loading'
                "
                class="d-inline-flex align-center"
                style="height: 16px"
              >
                <v-progress-circular
                  indeterminate
                  size="14"
                  width="1"
                  color="primary"
                />
              </span>
              <span v-else>
                {{
                  selectedSourceBindingCandidate.version ||
                  tm("status.unknown")
                }}
              </span>
            </div>
          </div>
          <v-alert
            v-if="
              selectedSourceBindingCandidate?.validation_status === 'error'
            "
            type="error"
            variant="tonal"
            density="compact"
            class="mt-3"
          >
            {{ selectedSourceBindingCandidate.validation_message }}
          </v-alert>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="closePluginSourceBindingDialog">
            {{ tm("buttons.cancel") }}
          </v-btn>
          <v-btn
            color="primary"
            variant="tonal"
            :loading="sourceBindingDialog.saving"
            :disabled="
              sourceBindingDialog.loading ||
              sourceBindingDialog.candidates.length === 0 ||
              !sourceBindingDialog.selectedKey ||
              (selectedSourceBindingCandidate?.install_method === 'repository' &&
                selectedSourceBindingCandidate?.validation_status !== 'valid')
            "
            @click="confirmPluginSourceBinding"
          >
            {{
              sourceBindingDialog.pendingUpdate
                ? tm("dialogs.sourceBinding.confirmAndContinue")
                : tm("dialogs.sourceBinding.confirm")
            }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-tooltip :text="tm('market.installPlugin')" location="left">
      <template v-slot:activator="{ props }">
        <v-btn
          v-bind="props"
          color="primary"
          icon
          size="x-large"
          variant="elevated"
          class="fab-button"
          :aria-label="tm('market.installPlugin')"
          @click="openInstallDialog"
        >
          <Plus :size="22" aria-hidden="true" />
        </v-btn>
      </template>
    </v-tooltip>

    <v-tooltip :text="tm('buttons.updateAll')" location="left">
      <template v-slot:activator="{ props }">
        <v-btn
          v-bind="props"
          color="primary"
          icon
          size="x-large"
          variant="elevated"
          class="update-all-fab"
          :aria-label="tm('buttons.updateAll')"
          :loading="updatingAll"
          @click="showUpdateAllConfirm"
        >
          <RefreshCw :size="20" aria-hidden="true" />
        </v-btn>
      </template>
    </v-tooltip>
  </div>
</template>

<style scoped>
.fab-button {
  position: fixed;
  right: 18px;
  bottom: calc(var(--astrbot-pulse-height, 24px) + 16px);
  z-index: 1000;
  border-radius: 14px;
  transition: transform 200ms cubic-bezier(0.2, 0, 0, 1), box-shadow 220ms cubic-bezier(0.2, 0, 0, 1), border-color 180ms ease, background-color 180ms ease;
  box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
}

.fab-button:hover {
  transform: translateY(-2px) scale(1.04);
  box-shadow: 0 12px 20px rgba(var(--v-theme-primary), 0.32);
}

.fab-button:active {
  transform: scale(0.96);
}

.update-all-fab {
  position: fixed;
  right: 18px;
  bottom: calc(var(--astrbot-pulse-height, 24px) + 68px);
  z-index: 1000;
  border-radius: 14px;
  box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
  transition: transform 200ms cubic-bezier(0.2, 0, 0, 1), box-shadow 220ms cubic-bezier(0.2, 0, 0, 1), border-color 180ms ease, background-color 180ms ease;
}

.update-all-fab:hover {
  transform: translateY(-2px) scale(1.04);
  box-shadow: 0 12px 20px rgba(var(--v-theme-primary), 0.32);
}

.update-all-fab:active {
  transform: scale(0.96);
}

.plugins-empty-state {
  padding: 48px 16px;
}

.plugins-empty-state__icon {
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.45));
}

.plugins-empty-state__title {
  font-size: 16px;
  font-weight: 600;
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
}

.plugins-empty-state__desc {
  font-size: 13px;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.6));
}

.extension-card-slot {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-width: 0;
}

.extension-card-slot__card {
  flex: 1 1 auto;
  height: auto !important;
}

.companion-shortcuts {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  padding-inline: 2px;
  flex-shrink: 0;
}

.companion-shortcut-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 10px;
  border-radius: 8px;
  border: 1px solid var(--obs-edge, rgba(20, 22, 28, 0.12));
  background: var(--obs-well, rgba(var(--v-theme-on-surface), 0.06));
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.78));
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: transform 160ms cubic-bezier(0.2, 0, 0, 1), border-color 150ms ease, background-color 150ms ease, color 150ms ease;
}

.companion-shortcut-pill:hover {
  border-color: color-mix(in srgb, var(--obs-indigo, #3F4BD8) 40%, var(--obs-edge-strong, rgba(20, 22, 28, 0.2)));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
  background: var(--obs-raised, rgb(var(--v-theme-surface)));
}

.companion-shortcut-pill:active {
  transform: scale(0.96);
}
</style>
