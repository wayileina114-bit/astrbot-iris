<script setup>
import MarketPluginCard from "@/components/extension/MarketPluginCard.vue";
import PluginSortControl from "@/components/extension/PluginSortControl.vue";
import defaultPluginIcon from "/favicon.svg";
import { computed, onMounted, onBeforeUnmount, ref } from "vue";
import { Plus } from "@lucide/vue";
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
  extension_data,
  getInitialShowReserved,
  showReserved,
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
  getInitialListViewMode,
  isListView,
  pluginSearch,
  loading_,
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
  marketCategoryFilter,
  marketCategoryItems,
  getMarketPluginKey,
  normalizeStr,
  toPinyinText,
  toInitials,
  pluginHeaders,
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
  toggleShowReserved,
  toast,
  resetLoadingDialog,
  onLoadingDialogResult,
  failedPluginsDict,
  getExtensions,
  handleReloadAllFailed,
  checkUpdate,
  uninstallExtension,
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

// Paint navigation and the first rows before mounting below-fold content.
const visibleCount = ref(3);
const showRecommendations = ref(false);
let frame;
onMounted(() => {
  frame = requestAnimationFrame(() => {
    frame = requestAnimationFrame(() => {
      visibleCount.value = displayItemsPerPage;
      frame = requestAnimationFrame(() => { showRecommendations.value = true; });
    });
  });
});
onBeforeUnmount(() => cancelAnimationFrame(frame));

const marketSortItems = computed(() => [
  { title: tm("sort.default"), value: "default" },
  { title: tm("sort.stars"), value: "stars" },
  { title: tm("sort.downloads"), value: "downloads" },
  { title: tm("sort.author"), value: "author" },
  { title: tm("sort.updated"), value: "updated" },
]);

const marketCategorySelectItems = computed(() =>
  marketCategoryItems.value.map((item) => ({
    title: `${item.label || ""} (${item.count || 0})`,
    value: item.value,
  })),
);

// Navigate with the unique market plugin key instead of the metadata name —
// two market entries can share the same `name`.
const openMarketPluginDetail = (plugin) => {
  const pluginKey = getMarketPluginKey(plugin);
  if (!pluginKey) return;
  router.push({
    name: "ExtensionMarketDetails",
    params: { pluginId: pluginKey },
  });
};
const showMarketProgress = useDelayedLoading(
  () => (props.state.marketPending.value || loading_.value) && paginatedPlugins.value.length === 0,
);
</script>

<template>
  <div class="plugin-list-pane" v-show="activeTab === 'market'" style="position: relative;">
    <div v-if="showMarketProgress" class="iris-load-bar" role="progressbar" aria-busy="true" />
    <div class="mb-6 pb-4">
      <div
        class="d-flex align-center text-caption text-medium-emphasis mt-2"
        style="color: grey; line-height: 1.4"
      >
        <v-icon size="16" class="mr-1">mdi-alert-outline</v-icon>
        <span>{{ tm("market.sourceSafetyWarning") }}</span>
      </div>
    </div>

    <!-- <small style="color: var(--v-theme-secondaryText);">每个插件都是作者无偿提供的的劳动成果。如果您喜欢某个插件，请 Star！</small> -->

    <!-- FAB Button -->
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
          style="
            position: fixed;
            right: 18px;
            bottom: calc(var(--astrbot-pulse-height, 24px) + 16px);
            z-index: 1000;
            border-radius: 14px;
          "
          @click="openInstallDialog"
        >
          <Plus :size="22" aria-hidden="true" />
        </v-btn>
      </template>
    </v-tooltip>

    <div class="mt-4">
      <div
        class="d-flex align-center mb-2"
        style="justify-content: space-between; flex-wrap: wrap; gap: 8px"
      >
        <div class="d-flex align-center" style="gap: 6px">
          <h2>
            {{ tm("market.allPlugins") }}
          </h2>
          <v-btn
            icon
            variant="text"
            @click="refreshPluginMarket"
            :loading="loading_ || refreshingMarket || props.state.marketPending.value"
            :disabled="loading_ || refreshingMarket || props.state.marketPending.value"
          >
            <v-icon>mdi-refresh</v-icon>
          </v-btn>
        </div>

        <div class="market-filter-group d-flex align-center">
          <v-select
            v-if="marketCategoryItems.length > 0"
            v-model="marketCategoryFilter"
            :items="marketCategorySelectItems"
            item-title="title"
            item-value="value"
            :label="tm('market.category')"
            density="compact"
            variant="outlined"
            hide-details
            class="market-filter-control"
            :menu-props="{ openOnHover: true, closeOnContentClick: false }"
          ></v-select>

          <PluginSortControl
            class="market-sort-control"
            v-model="sortBy"
            :items="marketSortItems"
            :label="tm('sort.by')"
            :order="sortOrder"
            :ascending-label="tm('sort.ascending')"
            :descending-label="tm('sort.descending')"
            :show-order="sortBy !== 'default'"
            @update:order="sortOrder = $event"
          />
        </div>
      </div>

      <Transition name="motion-settle">
        <div
          v-if="(props.state.marketPending.value || loading_) && paginatedPlugins.length === 0"
          key="loading"
          style="min-height: 26rem"
        />

        <v-row v-else key="list" style="min-height: 26rem" dense>
          <v-col
            v-for="plugin in paginatedPlugins.slice(0, visibleCount)"
            :key="getMarketPluginKey(plugin)"
            cols="12"
            md="6"
            lg="4"
            class="pb-2"
          >
            <MarketPluginCard
              :plugin="plugin"
              :default-plugin-icon="defaultPluginIcon"
              :show-plugin-full-name="showPluginFullName"
              @install="handleInstallPlugin"
              @open="openMarketPluginDetail"
            />
          </v-col>
        </v-row>
      </Transition>

      <div class="d-flex justify-center mt-4" v-if="totalPages > 1">
        <v-pagination
          v-model="currentPage"
          :length="totalPages"
          :total-visible="7"
          size="small"
        ></v-pagination>
      </div>

      <v-expand-transition>
        <div v-if="showRecommendations && randomPlugins.length > 0">
          <div
            class="d-flex align-center mb-2 mt-4"
            style="justify-content: space-between; flex-wrap: wrap; gap: 8px"
          >
            <h2>
              {{ tm("market.randomPlugins") }}
            </h2>
            <v-btn
              color="primary"
              variant="tonal"
              prepend-icon="mdi-shuffle-variant"
              :disabled="pluginMarketData.length === 0"
              @click="refreshRandomPlugins"
            >
              {{ tm("buttons.reshuffle") }}
            </v-btn>
          </div>

          <v-row class="mb-6" dense>
            <v-col
              v-for="plugin in randomPlugins"
              :key="getMarketPluginKey(plugin)"
              cols="12"
              md="6"
              lg="4"
              class="pb-2"
            >
              <MarketPluginCard
                :plugin="plugin"
                :default-plugin-icon="defaultPluginIcon"
                :show-plugin-full-name="showPluginFullName"
                @install="handleInstallPlugin"
                @open="openMarketPluginDetail"
              />
            </v-col>
          </v-row>
        </div>
      </v-expand-transition>
    </div>
  </div>
</template>

<style scoped>
@media (prefers-reduced-motion: no-preference) {
  .plugin-list-pane .pb-2 {
    animation: market-rise 360ms cubic-bezier(.16, 1, .3, 1) backwards;
  }
  .plugin-list-pane .pb-2:nth-child(n+4) { animation-delay: 45ms; }
  .plugin-list-pane .pb-2:nth-child(n+7) { animation-delay: 90ms; }
}
@keyframes market-rise {
  from { opacity: 0; transform: translateY(9px); }
  to { opacity: 1; transform: none; }
}

.market-filter-group {
  gap: 12px;
}

.market-filter-group {
  flex-wrap: wrap;
}

.market-filter-control {
  min-width: 190px;
  max-width: 220px;
}

.market-filter-control :deep(.v-field__input),
.market-filter-control :deep(.v-field-label),
.market-filter-control :deep(.v-select__selection-text),
.market-filter-control :deep(.v-field__prepend-inner) {
  font-size: 0.875rem;
}

@media (max-width: 700px) {
  .market-filter-group {
    align-items: stretch !important;
    flex-direction: column;
    width: 100%;
  }

  .market-filter-control {
    max-width: none;
    min-width: 0;
    width: 100%;
  }

  .market-filter-group :deep(.plugin-sort-control) {
    flex-wrap: nowrap;
    width: 100%;
  }

  .market-filter-group :deep(.plugin-sort-control__select) {
    flex: 1;
    max-width: none;
    min-width: 0;
    width: auto;
  }

}
</style>
