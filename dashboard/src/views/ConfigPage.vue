<template>

  <div class="config-page-shell">
    <div
      v-if="selectedConfigID || isSystemConfig"
      class="config-panel"
    >

      <div class="config-toolbar-header">
        <div
          class="config-toolbar"
          :class="{ 'config-toolbar--searching': configSearchExpanded }"
        >
          <div class="config-toolbar-controls">
            <ConfigProfileMenu
              v-if="!isSystemConfig"
              :model-value="selectedConfigID || ''"
              :items="configInfoList"
              :disabled="initialConfigId !== null"
              @select="onConfigSelect"
              @manage="configManageDialog = true"
            />
            <span
              v-if="fetched && configDiffEntries.length > 0"
              class="config-dirty-chip"
            >
              <span class="config-dirty-chip__dot" aria-hidden="true" />
              {{ configDiffEntries.length }} 项未保存
            </span>
          </div>

          <div class="config-toolbar-actions">
            <div
              class="config-search-control"
              :class="{ 'config-search-control--expanded': configSearchExpanded }"
            >
              <v-text-field
                v-show="configSearchExpanded"
                ref="configSearchInput"
                class="config-search-input"
                :model-value="configSearchKeyword"
                @update:model-value="onConfigSearchInput"
                @keydown.esc.prevent="closeConfigSearch"
                prepend-inner-icon="mdi-magnify"
                append-inner-icon="mdi-close"
                :placeholder="tm('search.placeholder')"
                :aria-label="tm('search.placeholder')"
                hide-details
                density="compact"
                rounded="md"
                variant="outlined"
                @click:append-inner="closeConfigSearch"
              />
              <v-btn
                v-show="!configSearchExpanded"
                icon="mdi-magnify"
                size="small"
                variant="text"
                :aria-label="tm('search.placeholder')"
                :title="tm('search.placeholder')"
                @click="openConfigSearch"
              />
            </div>

            <template v-if="(selectedConfigID || isSystemConfig) && fetched">
              <button
                type="button"
                class="config-tool-pill"
                :title="tm('codeEditor.title')"
                @click="configToString(); codeEditorDialog = true"
              >
                <v-icon icon="mdi-code-json" size="15" />
                <span class="config-tool-pill__label">JSON</span>
              </button>

              <button
                v-if="!isSystemConfig"
                type="button"
                class="config-tool-pill"
                title="测试当前配置"
                @click="openTestChat"
              >
                <v-icon icon="mdi-chat-processing-outline" size="15" />
                <span class="config-tool-pill__label">测试</span>
              </button>

              <button
                type="button"
                class="config-tool-pill config-tool-pill--save"
                :class="{
                  'is-dirty': configDiffEntries.length > 0,
                  'is-saved': saveConfirmed,
                }"
                :disabled="savePending"
                :title="tm('actions.save')"
                @click="updateConfig"
              >
                <v-icon
                  :icon="saveConfirmed ? 'mdi-check' : 'mdi-content-save-outline'"
                  size="15"
                />
                <span class="config-tool-pill__label">
                  {{ savePending ? '保存中…' : saveConfirmed ? '已保存' : '保存' }}
                </span>
              </button>
            </template>
          </div>
        </div>
        <div class="config-toolbar-separator">
          <div
            v-if="showConfigProgress"
            class="iris-load-bar config-loading"
            role="progressbar"
            aria-busy="true"
          />
        </div>
      </div>

      <Transition name="motion-settle">
        <div v-if="!fetched" key="config-loading" />

        <div v-else-if="selectedConfigID || isSystemConfig" :key="configContentKey" class="config-content" style="width: 100%;">
          <!-- 可视化编辑 -->
          <AstrBotCoreConfigWrapper
            :metadata="metadata"
            :config_data="config_data"
            :search-keyword="configSearchKeyword"
          />
        </div>
      </Transition>

      <!-- 浮动差异预览与保存栏 -->
      <ConfigDiffBar
        v-if="(selectedConfigID || isSystemConfig) && fetched"
        :diffs="configDiffEntries"
        :saving="savePending"
        :saved="saveConfirmed"
        @save="updateConfig"
        @revert="revertConfigChanges"
      />

    </div>
  </div>


  <!-- Code Editor Dialog -->
  <v-dialog
    v-model="codeEditorDialog"
    max-width="1160px"
    content-class="config-editor-dialog-content"
    transition="dialog-bottom-transition"
    scrollable
  >
    <v-card class="config-editor-shell" elevation="0">
      <header class="config-editor-header">
        <div class="config-editor-header__left">
          <button
            type="button"
            class="config-editor-icon-btn"
            :aria-label="t('core.common.close')"
            @click="codeEditorDialog = false"
          >
            <v-icon size="18">mdi-close</v-icon>
          </button>
          <span class="config-editor-badge">JSON</span>
          <h2 class="config-editor-title">{{ tm('codeEditor.title') }}</h2>
          <span v-if="selectedConfigInfo && (selectedConfigInfo.id || isSystemConfig)" class="config-editor-profile">
            {{ isSystemConfig ? 'System' : configDisplayName(selectedConfigInfo) }}
          </span>
          <span
            class="config-editor-status"
            :class="codeEditorError ? 'is-error' : (config_data_has_changed ? 'is-dirty' : 'is-synced')"
          >
            <span class="config-editor-status__dot"></span>
            {{ codeEditorError ? '语法错误' : (config_data_has_changed ? '未应用修改' : '已同步') }}
          </span>
        </div>
        <div class="config-editor-header__actions">
          <button
            type="button"
            class="config-editor-btn"
            :disabled="!config_data_has_changed"
            :title="tm('editor.revertCode')"
            @click="configToString()"
          >
            <v-icon size="15">mdi-undo-variant</v-icon>
            <span>重置</span>
          </button>
          <button
            type="button"
            class="config-editor-btn config-editor-btn--primary"
            :disabled="!config_data_has_changed || Boolean(codeEditorError)"
            @click="applyStrConfig()"
          >
            <v-icon size="15">mdi-check</v-icon>
            <span>{{ tm('editor.applyConfig') }}</span>
          </button>
        </div>
      </header>

      <div class="config-editor-body">
        <VueMonacoEditor
          language="json"
          :theme="codeEditorTheme"
          :options="codeEditorOptions"
          style="width: 100%; height: 100%;"
          v-model:value="config_data_str"
          @mount="handleCodeEditorMount"
        />
      </div>

      <footer class="config-editor-footer">
        <span v-if="codeEditorError" class="config-editor-footer__error">
          {{ codeEditorError }}
        </span>
        <span v-else class="config-editor-footer__hint">
          {{ tm('editor.applyTip') }}
        </span>
        <span class="config-editor-footer__meta">
          <span>JSON · UTF-8</span>
          <kbd>Esc</kbd>
        </span>
      </footer>
    </v-card>
  </v-dialog>

  <!-- Config Management Dialog -->
  <v-dialog v-model="configManageDialog" max-width="800px">
    <v-card>
      <v-card-title class="text-h3 pa-4 pb-0 pl-6 d-flex align-center justify-space-between">
        <span>{{ tm('configManagement.title') }}</span>
        <v-btn icon="mdi-close" variant="text" @click="configManageDialog = false"></v-btn>
      </v-card-title>

      <v-card-text>
        <small>{{ tm('configManagement.description') }}</small>
        <div class="mt-6 mb-4">
          <v-btn prepend-icon="mdi-plus" @click="startCreateConfig" variant="tonal" color="primary">
            {{ tm('configManagement.newConfig') }}
          </v-btn>
        </div>

        <!-- Config List -->
        <v-list lines="two">
          <v-list-item
            v-for="config in configInfoList"
            :key="config.id"
            :title="configDisplayName(config)"
            :subtitle="config.id"
          >
            <template v-slot:append>
              <div class="d-flex align-center" style="gap: 8px;">
                <v-btn icon="mdi-content-copy" size="small" variant="text" color="primary"
                  @click="startCopyConfig(config)"></v-btn>
                <v-btn icon="mdi-pencil" size="small" variant="text" color="warning"
                  v-if="config.id !== 'default'"
                  @click="startEditConfig(config)"></v-btn>
                <v-btn icon="mdi-delete" size="small" variant="text" color="error"
                  v-if="config.id !== 'default'"
                  @click="confirmDeleteConfig(config)"></v-btn>
              </div>
            </template>
          </v-list-item>
        </v-list>

        <!-- Create/Edit Form -->
        <v-divider v-if="showConfigForm" class="my-6"></v-divider>

        <div v-if="showConfigForm">
          <h3 class="mb-4">{{ configFormTitle }}</h3>

          <h4>{{ tm('configManagement.configName') }}</h4>

          <v-text-field v-model="configFormData.name" :label="tm('configManagement.fillConfigName')" variant="outlined" class="mt-4 mb-4"
            hide-details></v-text-field>

          <div class="d-flex justify-end mt-4" style="gap: 8px;">
            <v-btn variant="text" @click="cancelConfigForm">{{ tm('buttons.cancel') }}</v-btn>
            <v-btn color="primary" variant="tonal" @click="saveConfigForm"
              :disabled="isConfigFormSaveDisabled">
              {{ isEditingConfig ? tm('buttons.update') : tm('buttons.create') }}
            </v-btn>
          </div>
        </div>
      </v-card-text>
    </v-card>
  </v-dialog>

  <v-snackbar :timeout="3000" elevation="6" :color="save_message_success" v-model="save_message_snack">
    {{ save_message }}
  </v-snackbar>

  <DashboardTwoFactorDialog
    v-model="configSave2faDialogVisible"
    :error-message="configSave2faError"
    :saving="configSave2faSaving"
    :rotation-hint="configSave2faRotationHint"
    @confirm="handleConfigSave2faConfirm"
    @cancel="handleConfigSave2faCancel"
  />

  <!-- 测试聊天抽屉 -->
  <v-overlay
    v-model="testChatDrawer"
    class="test-chat-overlay"
    location="right"
    transition="slide-x-reverse-transition"
    :scrim="true"
    @click:outside="closeTestChat"
  >
    <v-card class="test-chat-card" elevation="12">
      <div class="test-chat-header">
        <div>
          <span class="text-h6">测试配置</span>
          <div v-if="selectedConfigInfo.name" class="text-caption text-grey">
            {{ configDisplayName(selectedConfigInfo) }} ({{ testConfigId }})
          </div>
        </div>
        <v-btn icon variant="text" @click="closeTestChat">
          <v-icon>mdi-close</v-icon>
        </v-btn>
      </div>
      <v-divider></v-divider>
      <div class="test-chat-content">
        <StandaloneChat v-if="testChatDrawer" :configId="testConfigId" />
      </div>
    </v-card>
  </v-overlay>

  <!-- 未保存更改确认弹窗 -->
  <UnsavedChangesConfirmDialog ref="unsavedChangesDialog" />

</template>


<script>
import { defineAsyncComponent } from 'vue';
import { configProfileApi, systemConfigApi } from '@/api/v1';
import AstrBotCoreConfigWrapper from '@/components/config/AstrBotCoreConfigWrapper.vue';
import ConfigDiffBar from '@/components/config/ConfigDiffBar.vue';
import ConfigProfileMenu from '@/components/config/ConfigProfileMenu.vue';
import { LazyMonacoEditor as VueMonacoEditor } from '@/components/shared/LazyMonacoEditor';

const StandaloneChat = defineAsyncComponent(
  () => import('@/components/chat/StandaloneChat.vue'),
);
import { useI18n, useModuleI18n } from '@/i18n/composables';
import { useCustomizerStore } from '@/stores/customizer';
import {
  askForConfirmation as askForConfirmationDialog,
  useConfirmDialog
} from '@/utils/confirmDialog';
import UnsavedChangesConfirmDialog from '@/components/config/UnsavedChangesConfirmDialog.vue';
import DashboardTwoFactorDialog from '@/components/shared/DashboardTwoFactorDialog.vue';
import { normalizeTextInput } from '@/utils/inputValue';

const SENSITIVE_KEY_RE = /(api[_-]?key|apikey|token|secret|password|passwd|pwd|authorization|cookie|credential|private[_-]?key|recovery_code)/i;
const MAX_DIFF_ENTRIES = 80;
const MAX_DIFF_DEPTH = 12;

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function isSensitivePath(path) {
  return String(path || '')
    .split('.')
    .some((segment) => SENSITIVE_KEY_RE.test(segment));
}

function formatDiffValue(value, sensitive) {
  if (sensitive) {
    if (value === undefined || value === null || value === '') {
      return '（空）';
    }
    return '••••••';
  }
  if (value === undefined) return '—';
  if (value === null) return 'null';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (typeof value === 'number') return String(value);
  if (typeof value === 'string') {
    if (!value) return '（空字符串）';
    return value.length > 64 ? `${value.slice(0, 64)}…` : value;
  }
  try {
    const encoded = JSON.stringify(value);
    if (!encoded) return String(value);
    return encoded.length > 64 ? `${encoded.slice(0, 64)}…` : encoded;
  } catch (_) {
    return Array.isArray(value) ? `[${value.length} 项]` : '[对象]';
  }
}

function computeConfigDiffs(base, current, prefix = '', out = [], depth = 0) {
  if (out.length >= MAX_DIFF_ENTRIES || depth > MAX_DIFF_DEPTH) {
    return out;
  }
  const baseObj = isPlainObject(base) ? base : {};
  const currObj = isPlainObject(current) ? current : {};
  const keys = Array.from(new Set([...Object.keys(baseObj), ...Object.keys(currObj)]));

  for (const key of keys) {
    if (out.length >= MAX_DIFF_ENTRIES) break;
    const path = prefix ? `${prefix}.${key}` : key;
    const hasBase = Object.prototype.hasOwnProperty.call(baseObj, key);
    const hasCurr = Object.prototype.hasOwnProperty.call(currObj, key);
    const bVal = baseObj[key];
    const cVal = currObj[key];

    if (hasBase && !hasCurr) {
      const sensitive = isSensitivePath(path);
      out.push({
        path,
        kind: 'removed',
        before: formatDiffValue(bVal, sensitive),
        after: '—',
        sensitive,
      });
      continue;
    }

    if (!hasBase && hasCurr) {
      const sensitive = isSensitivePath(path);
      out.push({
        path,
        kind: 'added',
        before: '—',
        after: formatDiffValue(cVal, sensitive),
        sensitive,
      });
      continue;
    }

    if (isPlainObject(bVal) && isPlainObject(cVal)) {
      computeConfigDiffs(bVal, cVal, path, out, depth + 1);
      continue;
    }

    let equal = bVal === cVal;
    if (!equal) {
      try {
        equal = JSON.stringify(bVal) === JSON.stringify(cVal);
      } catch (_) {
        equal = false;
      }
    }

    if (!equal) {
      const sensitive = isSensitivePath(path);
      out.push({
        path,
        kind: 'changed',
        before: formatDiffValue(bVal, sensitive),
        after: formatDiffValue(cVal, sensitive),
        sensitive,
      });
    }
  }
  return out;
}

export default {
  name: 'ConfigPage',
  components: {
    AstrBotCoreConfigWrapper,
    ConfigDiffBar,
    ConfigProfileMenu,
    VueMonacoEditor,
    StandaloneChat,
    UnsavedChangesConfirmDialog,
    DashboardTwoFactorDialog
  },
  props: {
    initialConfigId: {
      type: String,
      default: null
    }
  },
  setup() {
    const { t } = useI18n();
    const { tm } = useModuleI18n('features/config');
    const { tm: tmMeta } = useModuleI18n('features/config-metadata');
    const confirmDialog = useConfirmDialog();
    const customizer = useCustomizerStore();

    return {
      t,
      tm,
      tmMeta,
      confirmDialog,
      customizer
    };
  },

// 检查未保存的更改
  async beforeRouteLeave(to, from, next) {
    if (this.hasUnsavedChanges) {
      const confirmed = await this.$refs.unsavedChangesDialog?.open({
        title: this.tm('unsavedChangesWarning.dialogTitle'),
        message: this.tm('unsavedChangesWarning.leavePage'),
        confirmHint: `${this.tm('unsavedChangesWarning.options.saveAndSwitch')}:${this.tm('unsavedChangesWarning.options.confirm')}`,
        cancelHint: `${this.tm('unsavedChangesWarning.options.discardAndSwitch')}:${this.tm('unsavedChangesWarning.options.cancel')}`,
        closeHint: `${this.tm('unsavedChangesWarning.options.closeCard')}:"x"`
      });
      // 关闭弹窗不跳转
      if (confirmed === 'close') {
        next(false);
      } else if (confirmed) {
        const result = await this.updateConfig();
        if (this.isSystemConfig) {
          next(false);
        } else {
          if (result?.success) {
            await new Promise(resolve => setTimeout(resolve, 800));
            next();
          } else {
            next(false);
          }
        }
      } else {
        this.hasUnsavedChanges = false;
        next();
      }
    } else {
      next();
    }
  },

  computed: {
    messages() {
      return {
        loadError: this.tm('messages.loadError'),
        saveSuccess: this.tm('messages.saveSuccess'),
        saveError: this.tm('messages.saveError'),
        configApplied: this.tm('messages.configApplied'),
        configApplyError: this.tm('messages.configApplyError')
      };
    },
    // 检查配置是否变化
    configHasChanges() {
      if (!this.originalConfigData || !this.config_data) return false;
      return JSON.stringify(this.originalConfigData) !== JSON.stringify(this.config_data);
    },
    configInfoNameList() {
      return this.configInfoList.map(info => info.name);
    },
    selectedConfigInfo() {
      return this.configInfoList.find(info => info.id === this.selectedConfigID) || {};
    },
    configFormTitle() {
      if (this.isEditingConfig) {
        return this.tm('configManagement.editConfig');
      }
      if (this.isCopyingConfig) {
        return this.tm('configManagement.copyConfig');
      }
      return this.tm('configManagement.newConfig');
    },
    isConfigFormSaveDisabled() {
      const isNameEmpty = !this.normalizeConfigName(this.configFormData.name);
      return isNameEmpty || (this.isCopyingConfig && !this.copySourceConfigId);
    },
    hasUnsavedChanges() {
      if (!this.fetched) {
        return false;
      }
      return this.getConfigSnapshot(this.config_data) !== this.lastSavedConfigSnapshot;
    },
    configDiffEntries() {
      if (!this.fetched || !this.lastSavedConfigSnapshot) {
        return [];
      }
      try {
        const baseline = JSON.parse(this.lastSavedConfigSnapshot);
        return computeConfigDiffs(baseline, this.config_data);
      } catch (_) {
        return [];
      }
    },
    isDarkTheme() {
      return Boolean(this.customizer?.isDark);
    },
    codeEditorTheme() {
      if (this.monacoThemesReady) {
        return this.isDarkTheme ? 'astrbot-obsidian' : 'astrbot-titanium';
      }
      return this.isDarkTheme ? 'vs-dark' : 'vs';
    },
    codeEditorError() {
      if (!this.codeEditorDialog) {
        return '';
      }
      try {
        JSON.parse(this.config_data_str || '{}');
        return '';
      } catch (err) {
        return err?.message ? `JSON 语法错误：${err.message}` : 'JSON 语法错误';
      }
    },
    codeEditorOptions() {
      return {
        automaticLayout: true,
        fontSize: 13,
        lineHeight: 21,
        fontFamily: "'JetBrains Mono', 'Cascadia Code', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
        minimap: { enabled: false },
        scrollBeyondLastLine: false,
        renderLineHighlight: 'line',
        bracketPairColorization: { enabled: true },
        padding: { top: 14, bottom: 16 },
        smoothScrolling: true,
        tabSize: 2,
        wordWrap: 'on',
        guides: { indentation: true }
      };
    }
  },
  watch: {
    fetched: {
      immediate: true,
      handler(val) {
        clearTimeout(this.configProgressTimer);
        this.configProgressTimer = 0;
        if (val) {
          this.showConfigProgress = false;
        } else {
          this.configProgressTimer = setTimeout(() => {
            this.configProgressTimer = 0;
            if (!this.fetched) this.showConfigProgress = true;
          }, 200);
        }
      }
    },
    config_data_str(val) {
      this.config_data_has_changed = val !== this.codeEditorBaseline;
    },
    config_data: {
      deep: true,
      handler() {
        if (this.fetched) {
          this.hasUnsavedChanges = this.configHasChanges;
        }
      }
    },
    async '$route.fullPath'(newVal) {
      if (this.extractConfigTypeFromHash(newVal) === 'system') {
        this.$router.replace('/settings#system-config');
        return;
      }
      await this.syncConfigTypeFromHash(newVal);
    },
    initialConfigId(newVal) {
      if (!newVal) {
        return;
      }
      if (this.selectedConfigID !== newVal) {
        this.getConfigInfoList(newVal);
      }
    }
  },
  data() {
    return {
      codeEditorDialog: false,
      configManageDialog: false,
      showConfigForm: false,
      isEditingConfig: false,
      isCopyingConfig: false,
      config_data_has_changed: false,
      codeEditorBaseline: "",
      monacoThemesReady: false,
      config_data_str: "",
      config_data: {
        config: {}
      },
      fetched: false,
      showConfigProgress: false,
      configProgressTimer: 0,
      metadata: {},
      save_message_snack: false,
      save_message: "",
      save_message_success: "",
      configContentKey: 0,
      lastSavedConfigSnapshot: '',
      configSave2faDialogVisible: false,
      configSave2faError: '',
      savePending: false, saveConfirmed: false, receiptTimer: 0,
      configSave2faSaving: false,
      configSave2faRotationHint: '',
      configSavePendingPostData: null,

      // 配置类型切换
      configType: 'normal', // 'normal' 或 'system'
      configSearchKeyword: '',
      configSearchExpanded: false,

      // 系统配置开关
      isSystemConfig: false,

      // 多配置文件管理
      selectedConfigID: null, // 用于存储当前选中的配置项信息
      currentConfigId: null, // 跟踪当前正在编辑的配置id
      configInfoList: [],
      configFormData: {
        name: '',
      },
      editingConfigId: null,
      copySourceConfigId: '',

      // 测试聊天
      testChatDrawer: false,
      testConfigId: null,

      // 未保存的更改状态
      hasUnsavedChanges: false,
      // 存储原始配置
      originalConfigData: null,
    }
  },
  mounted() {
    const hashConfigType = this.extractConfigTypeFromHash(
      this.$route?.fullPath || ''
    );
    if (hashConfigType === 'system') {
      this.$router.replace('/settings#system-config');
      return;
    }
    this.configType = hashConfigType || 'normal';
    this.isSystemConfig = this.configType === 'system';

    const targetConfigId = this.initialConfigId || 'default';
    this.getConfigInfoList(targetConfigId);
    // 初始化配置类型状态
    this.configType = this.isSystemConfig ? 'system' : 'normal';
    
    // 监听语言切换事件，重新加载配置以获取插件的 i18n 数据
    window.addEventListener('astrbot-locale-changed', this.handleLocaleChange);

    // 保存初始配置
    this.$watch('config_data', (newVal) => {
      if (!this.originalConfigData && newVal) {
        this.originalConfigData = JSON.parse(JSON.stringify(newVal));
      }
    }, { immediate: false, deep: true });
  },

  beforeUnmount() {
    clearTimeout(this.receiptTimer);
    clearTimeout(this.configProgressTimer);
    // 移除语言切换事件监听器
    window.removeEventListener('astrbot-locale-changed', this.handleLocaleChange);
  },
  methods: {
    // 处理语言切换事件，重新加载配置以获取插件的 i18n 数据
    handleLocaleChange() {
      // 重新加载当前配置
      if (this.isSystemConfig) {
        this.getConfig();
      } else if (this.selectedConfigID) {
        this.getConfig(this.selectedConfigID);
      }
    },
    onConfigSearchInput(value) {
      this.configSearchKeyword = normalizeTextInput(value);
    },
    openConfigSearch() {
      this.configSearchExpanded = true;
      this.$nextTick(() => {
        this.$refs.configSearchInput?.focus?.();
      });
    },
    closeConfigSearch() {
      this.configSearchKeyword = '';
      this.configSearchExpanded = false;
    },
    extractConfigTypeFromHash(hash) {
      const rawHash = String(hash || '');
      const lastHashIndex = rawHash.lastIndexOf('#');
      if (lastHashIndex === -1) {
        return null;
      }
      const cleanHash = rawHash.slice(lastHashIndex + 1);
      return cleanHash === 'system' || cleanHash === 'normal' ? cleanHash : null;
    },
    async syncConfigTypeFromHash(hash) {
      const configType = this.extractConfigTypeFromHash(hash);
      if (!configType || configType === this.configType) {
        return false;
      }

      this.configType = configType;
      await this.onConfigTypeToggle();
      return true;
    },
    getConfigInfoList(abconf_id) {
      // 获取配置列表
      configProfileApi.list().then((res) => {
        this.configInfoList = res.data.data.info_list;

        if (abconf_id) {
          let matched = false;
          for (let i = 0; i < this.configInfoList.length; i++) {
            if (this.configInfoList[i].id === abconf_id) {
              this.selectedConfigID = this.configInfoList[i].id;
              this.currentConfigId = this.configInfoList[i].id;
              this.getConfig(abconf_id);
              matched = true;
              break;
            }
          }

          if (!matched && this.configInfoList.length) {
            // 当找不到目标配置时，默认展示列表中的第一个配置
            this.selectedConfigID = this.configInfoList[0].id;
            this.currentConfigId = this.configInfoList[0].id;
            this.getConfig(this.selectedConfigID);
          }
        }
      }).catch((err) => {
        this.save_message = this.messages.loadError;
        this.save_message_snack = true;
        this.save_message_success = "error";
      });
    },
    getConfig(abconf_id) {
      this.fetched = false
      const request = this.isSystemConfig
        ? systemConfigApi.get()
        : configProfileApi.get(abconf_id || this.selectedConfigID);

      request.then((res) => {
        this.config_data = res.data.data.config;
        this.lastSavedConfigSnapshot = this.getConfigSnapshot(this.config_data);
        this.fetched = true
        this.metadata = res.data.data.metadata;
        this.configContentKey += 1;
        // 获取配置后更新
          this.$nextTick(() => {
            this.originalConfigData = JSON.parse(JSON.stringify(this.config_data));
            this.hasUnsavedChanges = false;
            if (!this.isSystemConfig) {
              this.currentConfigId = abconf_id || this.selectedConfigID;
            }
          });
      }).catch((err) => {
        this.save_message = this.messages.loadError;
        this.save_message_snack = true;
        this.save_message_success = "error";
      });
    },
    async updateConfig() {
      if (!this.fetched) return;

      const postData = {
        config: JSON.parse(JSON.stringify(this.config_data)),
      };

      if (this.isSystemConfig) {
        postData.conf_id = 'default';
      } else {
        postData.conf_id = this.selectedConfigID;
      }

      return this.saveAstrbotConfig(postData);
    },
    async saveAstrbotConfig(postData, headers = {}, allow2faPrompt = true) {
      if (this.savePending) return { success: false };
      this.savePending = true;
      this.saveConfirmed = false;
      clearTimeout(this.receiptTimer);
      try {
        const confId = postData.conf_id || 'default';
        const requestConfig = {
          headers,
          validateStatus: (status) => (status >= 200 && status < 300) || status === 401,
        };
        const res = this.isSystemConfig
          ? await systemConfigApi.update(postData.config, requestConfig)
          : await configProfileApi.update(confId, postData.config, requestConfig);

        if (res.status === 401 && res.data?.data?.totp_required) {
          if (allow2faPrompt && !headers['X-2FA-Code']) {
            this.configSavePendingPostData = JSON.parse(JSON.stringify(postData));
            this.configSave2faError = '';
            this.configSave2faRotationHint = this._getConfigSaveRotationHint(postData);
            this.configSave2faDialogVisible = true;
            return { success: false, requires2fa: true };
          }
          this.configSave2faError = this.tmMeta('system_group.system.dashboard.totp.configSaveError');
          this.configSave2faDialogVisible = true;
          return { success: false, requires2fa: true };
        }

        if (res.data.status === "ok") {
          this.configSavePendingPostData = null;
          this.configSave2faDialogVisible = false;
          this.configSave2faError = '';
          this.lastSavedConfigSnapshot = this.getConfigSnapshot(this.config_data);
          this.save_message = res.data.message || this.messages.saveSuccess;
          this.save_message_snack = true;
          this.save_message_success = "success";
          this.onConfigSaved();
          this.saveConfirmed = true;
          this.receiptTimer = window.setTimeout(() => { this.saveConfirmed = false; }, 1200);

          return { success: true };
        }

        this.save_message = res.data.message || this.messages.saveError;
        this.save_message_snack = true;
        this.save_message_success = "error";
        return { success: false };
      } catch (err) {
        this.save_message = this.messages.saveError;
        this.save_message_snack = true;
        this.save_message_success = "error";
        return { success: false };
      } finally { this.savePending = false; }
    },
    async handleConfigSave2faConfirm(payload) {
      if (!this.configSavePendingPostData || this.configSave2faSaving) {
        return;
      }
      this.configSave2faSaving = true;
      this.configSave2faError = '';
      const headers = {
        'X-2FA-Code': payload,
      };
      try {
        await this.saveAstrbotConfig(
          JSON.parse(JSON.stringify(this.configSavePendingPostData)),
          headers,
          false,
        );
      } finally {
        this.configSave2faSaving = false;
      }
    },
    handleConfigSave2faCancel() {
      if (this.lastSavedConfigSnapshot && this.config_data?.dashboard?.totp) {
        try {
          const savedConfig = JSON.parse(this.lastSavedConfigSnapshot);
          const savedTotp = savedConfig?.dashboard?.totp;
          if (savedTotp) {
            this.config_data.dashboard.totp.enable = savedTotp.enable;
            this.config_data.dashboard.totp.secret = savedTotp.secret;
            this.config_data.dashboard.totp.recovery_code_hash = savedTotp.recovery_code_hash;
          }
        } catch (_) {
          // ignore parse errors
        }
      }
      this.configSavePendingPostData = null;
      this.configSave2faError = '';
      this.configSave2faDialogVisible = false;
    },
    _getConfigSaveRotationHint(postData) {
      const postedSecret = postData?.config?.dashboard?.totp?.secret;
      if (postedSecret && typeof postedSecret === 'string' && postedSecret.trim()) {
        return this.tmMeta('system_group.system.dashboard.totp.configSaveRotationHint');
      }
      return '';
    },
    // 重置未保存状态
    onConfigSaved() {
      this.hasUnsavedChanges = false;
      this.originalConfigData = JSON.parse(JSON.stringify(this.config_data));
    },

    configToString() {
      const formatted = JSON.stringify(this.config_data, null, 2);
      this.codeEditorBaseline = formatted;
      this.config_data_str = formatted;
      this.config_data_has_changed = false;
    },
    handleCodeEditorMount(_editor, monaco) {
      if (!monaco?.editor?.defineTheme) {
        return;
      }
      try {
        monaco.editor.defineTheme('astrbot-obsidian', {
          base: 'vs-dark',
          inherit: true,
          rules: [
            { token: 'string.key.json', foreground: '9BA8FF' },
            { token: 'string.value.json', foreground: '7FE3B2' },
            { token: 'number', foreground: 'F0BD6E' },
            { token: 'keyword.json', foreground: 'FF9D82' }
          ],
          colors: {
            'editor.background': '#0D1018',
            'editor.foreground': '#E2E6F2',
            'editor.lineHighlightBackground': '#161B29',
            'editorLineNumber.foreground': '#4C5570',
            'editorLineNumber.activeForeground': '#A5B1D6',
            'editor.selectionBackground': '#3F4BD848',
            'editorIndentGuide.background': '#1E2436',
            'editorIndentGuide.activeBackground': '#3A4464',
            'editorWidget.background': '#151826',
            'editorWidget.border': '#28304A'
          }
        });
        monaco.editor.defineTheme('astrbot-titanium', {
          base: 'vs',
          inherit: true,
          rules: [
            { token: 'string.key.json', foreground: '3F4BD8' },
            { token: 'string.value.json', foreground: '0F7A3E' },
            { token: 'number', foreground: '9A5B14' },
            { token: 'keyword.json', foreground: 'B53B24' }
          ],
          colors: {
            'editor.background': '#FAF9F7',
            'editor.foreground': '#181B24',
            'editor.lineHighlightBackground': '#F0EEEA',
            'editorLineNumber.foreground': '#9AA0AE',
            'editorLineNumber.activeForeground': '#3B4254',
            'editor.selectionBackground': '#3F4BD822',
            'editorIndentGuide.background': '#E6E3DC',
            'editorIndentGuide.activeBackground': '#C9C4BA',
            'editorWidget.background': '#FFFFFF',
            'editorWidget.border': '#DDD9D0'
          }
        });
        this.monacoThemesReady = true;
        monaco.editor.setTheme(this.isDarkTheme ? 'astrbot-obsidian' : 'astrbot-titanium');
      } catch (_) {
        this.monacoThemesReady = false;
      }
    },
    applyStrConfig() {
      try {
        this.config_data = JSON.parse(this.config_data_str);
        this.codeEditorBaseline = this.config_data_str;
        this.config_data_has_changed = false;
        this.save_message_success = "success";
        this.save_message = this.messages.configApplied;
        this.save_message_snack = true;
      } catch (e) {
        this.save_message_success = "error";
        this.save_message = this.messages.configApplyError;
        this.save_message_snack = true;
      }
    },
    createNewConfig(configName) {
      configProfileApi.create({
        name: configName
      }).then((res) => {
        if (res.data.status === "ok") {
          this.save_message = res.data.message;
          this.save_message_snack = true;
          this.save_message_success = "success";
          this.getConfigInfoList(res.data.data.conf_id);
          this.cancelConfigForm();
        } else {
          this.save_message = res.data.message;
          this.save_message_snack = true;
          this.save_message_success = "error";
        }
      }).catch((err) => {
        console.error(err);
        this.save_message = this.tm('configManagement.createFailed');
        this.save_message_snack = true;
        this.save_message_success = "error";
      });
    },
    normalizeConfigName(name) {
      return typeof name === 'string' ? name.trim() : '';
    },
    configDisplayName(config) {
      if (config?.id === 'default') {
        return this.tm('configSelection.defaultConfig');
      }
      return config?.name || config?.id || '';
    },
    hasDuplicateConfigName(name, excludeId = null) {
      const normalizedName = this.normalizeConfigName(name);
      if (!normalizedName) {
        return false;
      }
      return this.configInfoList.some((config) => {
        if (!config || !config.name) {
          return false;
        }
        if (excludeId && config.id === excludeId) {
          return false;
        }
        return this.normalizeConfigName(config.name) === normalizedName;
      });
    },
    async onConfigSelect(value) {
      if (value === '_%manage%_') {
        this.configManageDialog = true;
        return;
      } else {
        // 检查是否有未保存的更改
        if (this.hasUnsavedChanges) {
          // 获取之前正在编辑的配置id
          const prevConfigId = this.isSystemConfig ? 'default' : (this.currentConfigId || this.selectedConfigID || 'default');
          const message = this.tm('unsavedChangesWarning.switchConfig');
          const saveAndSwitch = await this.$refs.unsavedChangesDialog?.open({
            title: this.tm('unsavedChangesWarning.dialogTitle'),
            message: message,
            confirmHint: `${this.tm('unsavedChangesWarning.options.saveAndSwitch')}:${this.tm('unsavedChangesWarning.options.confirm')}`,
            cancelHint: `${this.tm('unsavedChangesWarning.options.discardAndSwitch')}:${this.tm('unsavedChangesWarning.options.cancel')}`,
            closeHint: `${this.tm('unsavedChangesWarning.options.closeCard')}:"x"`
          });
          // 关闭弹窗不切换
          if (saveAndSwitch === 'close') {
            return;
          }
          if (saveAndSwitch) {
            // 设置临时变量保存切换后的id
            const currentSelectedId = this.selectedConfigID;
            // 把id设置回切换前的用于保存上一次的配置，保存完后恢复id为切换后的
            this.selectedConfigID = prevConfigId;
            const result = await this.updateConfig();
            this.selectedConfigID = currentSelectedId;
            if (result?.success) {
              this.selectedConfigID = value;
              this.getConfig(value);
            }
            return;
          } else {
            // 取消保存并切换配置
            this.selectedConfigID = value;
            this.getConfig(value);
          }
        } else {
          // 无未保存更改直接切换
          this.selectedConfigID = value;
          this.getConfig(value);
        }
      }
    },
    setConfigFormState({ mode = 'create', config = null, visible = true } = {}) {
      this.showConfigForm = visible;
      this.isEditingConfig = mode === 'edit';
      this.isCopyingConfig = mode === 'copy';
      this.editingConfigId = this.isEditingConfig && config ? config.id : null;
      this.copySourceConfigId = this.isCopyingConfig && config ? config.id : '';

      let name = '';
      if (this.isEditingConfig && config) {
        name = config.name || '';
      } else if (this.isCopyingConfig && config) {
        name = `${config.name || ''}-copy`;
      }
      this.configFormData = { name };
    },
    startCreateConfig() {
      this.setConfigFormState({ mode: 'create' });
    },
    startEditConfig(config) {
      this.setConfigFormState({ mode: 'edit', config });
    },
    startCopyConfig(config) {
      this.setConfigFormState({ mode: 'copy', config });
    },
    cancelConfigForm() {
      this.setConfigFormState({ visible: false });
    },
    saveConfigForm() {
      const normalizedName = this.normalizeConfigName(this.configFormData.name);
      if (!normalizedName) {
        this.save_message = this.tm('configManagement.pleaseEnterName');
        this.save_message_snack = true;
        this.save_message_success = "error";
        return;
      }
      const excludeId = this.isEditingConfig ? this.editingConfigId : null;
      if (this.hasDuplicateConfigName(normalizedName, excludeId)) {
        this.save_message = this.tm('configManagement.nameExists');
        this.save_message_snack = true;
        this.save_message_success = "error";
        return;
      }
      this.configFormData.name = normalizedName;
      if (this.isEditingConfig) {
        this.updateConfigInfo(normalizedName);
      } else if (this.isCopyingConfig) {
        this.copyConfig(normalizedName);
      } else {
        this.createNewConfig(normalizedName);
      }
    },
    copyConfig(configName) {
      configProfileApi.get(this.copySourceConfigId).then((res) => {
        const sourceConfig = res.data?.data?.config;
        if (!sourceConfig) {
          this.save_message = this.tm('configManagement.copyFailed');
          this.save_message_snack = true;
          this.save_message_success = "error";
          return;
        }
        return configProfileApi.create({
          name: configName,
          config: sourceConfig
        });
      }).then((res) => {
        if (!res) return;
        if (res.data.status === "ok") {
          this.save_message = res.data.message;
          this.save_message_snack = true;
          this.save_message_success = "success";
          this.getConfigInfoList(res.data.data.conf_id);
          this.cancelConfigForm();
        } else {
          this.save_message = res.data.message;
          this.save_message_snack = true;
          this.save_message_success = "error";
        }
      }).catch((err) => {
        console.error(err);
        this.save_message = err?.response?.data?.message || this.tm('configManagement.copyFailed');
        this.save_message_snack = true;
        this.save_message_success = "error";
      });
    },
    async confirmDeleteConfig(config) {
      const message = this.tm('configManagement.confirmDelete').replace('{name}', config.name);
      if (await askForConfirmationDialog(message, this.confirmDialog)) {
        this.deleteConfig(config.id);
      }
    },
    deleteConfig(configId) {
      configProfileApi.delete(configId).then((res) => {
        if (res.data.status === "ok") {
          this.save_message = res.data.message;
          this.save_message_snack = true;
          this.save_message_success = "success";
          this.cancelConfigForm();
          // 删除成功后，更新配置列表
          this.getConfigInfoList("default");
        } else {
          this.save_message = res.data.message;
          this.save_message_snack = true;
          this.save_message_success = "error";
        }
      }).catch((err) => {
        console.error(err);
        this.save_message = this.tm('configManagement.deleteFailed');
        this.save_message_snack = true;
        this.save_message_success = "error";
      });
    },
    updateConfigInfo(configName) {
      configProfileApi.rename(this.editingConfigId, configName).then((res) => {
        if (res.data.status === "ok") {
          this.save_message = res.data.message;
          this.save_message_snack = true;
          this.save_message_success = "success";
          this.getConfigInfoList(this.editingConfigId);
          this.cancelConfigForm();
        } else {
          this.save_message = res.data.message;
          this.save_message_snack = true;
          this.save_message_success = "error";
        }
      }).catch((err) => {
        console.error(err);
        this.save_message = this.tm('configManagement.updateFailed');
        this.save_message_snack = true;
        this.save_message_success = "error";
      });
    },
    async onConfigTypeToggle() {
      // 检查是否有未保存的更改
      if (this.hasUnsavedChanges) {
        const message = this.tm('unsavedChangesWarning.leavePage');
        const saveAndSwitch = await this.$refs.unsavedChangesDialog?.open({
          title: this.tm('unsavedChangesWarning.dialogTitle'),
          message: message,
          confirmHint: `${this.tm('unsavedChangesWarning.options.saveAndSwitch')}:${this.tm('unsavedChangesWarning.options.confirm')}`,
          cancelHint: `${this.tm('unsavedChangesWarning.options.discardAndSwitch')}:${this.tm('unsavedChangesWarning.options.cancel')}`,
          closeHint: `${this.tm('unsavedChangesWarning.options.closeCard')}:"x"`
        });
        // 关闭弹窗
        if (saveAndSwitch === 'close') {
          // 恢复路由
          const originalHash = this.isSystemConfig ? '#system' : '#normal';
          this.$router.replace('/config' + originalHash);
          this.configType = this.isSystemConfig ? 'system' : 'normal';
          return;
        }
        if (saveAndSwitch) {
          await this.updateConfig();
          // 系统配置保存后不跳转
          if (this.isSystemConfig) {
            this.$router.replace('/settings#system-config');
            return;
          }
        }
      }
      this.isSystemConfig = this.configType === 'system';
      this.fetched = false; // 重置加载状态

      if (this.isSystemConfig) {
        // 切换到系统配置
        this.getConfig();
      } else {
        // 切换回普通配置，如果有选中的配置文件则加载，否则加载default
        if (this.selectedConfigID) {
          this.getConfig(this.selectedConfigID);
        } else {
          this.getConfigInfoList("default");
        }
      }
    },
    onSystemConfigToggle() {
      // 保持向后兼容性，更新 configType
      this.configType = this.isSystemConfig ? 'system' : 'normal';

      this.onConfigTypeToggle();
    },
    openTestChat() {
      if (!this.selectedConfigID) {
        this.save_message = "请先选择一个配置文件";
        this.save_message_snack = true;
        this.save_message_success = "warning";
        return;
      }
      this.testConfigId = this.selectedConfigID;
      this.testChatDrawer = true;
    },
    closeTestChat() {
      this.testChatDrawer = false;
      this.testConfigId = null;
    },
    revertConfigChanges() {
      if (!this.lastSavedConfigSnapshot) return;
      try {
        this.config_data = JSON.parse(this.lastSavedConfigSnapshot);
        this.originalConfigData = JSON.parse(this.lastSavedConfigSnapshot);
        this.config_data_has_changed = false;
        this.configContentKey += 1;
        this.save_message = '已撤销未保存的修改';
        this.save_message_success = 'info';
        this.save_message_snack = true;
      } catch (_) {
        this.save_message = this.messages.loadError;
        this.save_message_success = 'error';
        this.save_message_snack = true;
      }
    },
    getConfigSnapshot(config) {
      return JSON.stringify(config ?? {});
    }
  },
}

</script>

<style>
.config-page-shell {
  display: flex;
  flex-direction: column;
  align-items: center;
  width: 100%;
  height: 100%;
  margin-top: -8px;
}

.config-panel {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  width: min(100%, 1280px);
  height: 100%;
  min-height: 0;
  padding: 0 20px 0;
}

.config-toolbar-header {
  flex: 0 0 auto;
  margin-bottom: 16px;
}

/* Pin the toolbar and navigation while the right configuration form scrolls. */
.config-content {
  position: relative;
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.config-panel .config-content::before {
  content: '配置分区';
  position: absolute;
  top: 10px;
  left: 18px;
  z-index: 2;
  color: var(--obs-muted, rgba(var(--v-theme-on-surface), 0.54));
  font-size: 11px;
  font-weight: 650;
  letter-spacing: 0.04em;
  line-height: 1;
  pointer-events: none;
}

.config-panel .config-content .config-workspace {
  height: 100%;
  grid-template-columns: 196px minmax(0, 1fr);
  grid-template-rows: minmax(0, 1fr);
  gap: 24px;
  align-items: stretch;
}

.config-panel .config-content .config-workspace__nav {
  position: sticky;
  top: 0;
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: stretch;
  overflow-y: auto;
  padding: 32px 8px 16px;
  border-radius: 12px;
  border: 1px solid var(--obs-edge, rgba(20, 22, 28, 0.095));
  background: var(--obs-surface, rgba(var(--v-theme-surface), 0.92));
  scrollbar-width: thin;
}

.config-panel .config-content .config-workspace__nav-item {
  width: 100%;
  height: auto;
  min-height: 36px;
  flex: 0 0 auto;
}

.config-panel .config-content .config-workspace__nav-item--active {
  background: var(--obs-indigo-soft, rgba(63, 75, 216, 0.1));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
}

.config-panel .config-content .config-workspace__nav-item--active::before {
  background: var(--obs-indigo, #3F4BD8);
}

.config-panel .config-content .config-workspace__main {
  height: 100%;
  max-width: 820px;
  padding-right: 6px;
  padding-bottom: 96px;
  overflow-y: auto;
  scrollbar-width: thin;
}

.config-panel .config-content .config-standard-section__groups .v-card,
.config-panel .config-content .config-product-groups .v-card {
  border-color: var(--obs-edge, rgba(20, 22, 28, 0.1)) !important;
  border-radius: 12px !important;
  background: var(--obs-surface, rgb(var(--v-theme-surface))) !important;
}

@media (max-width: 720px) {
  .config-panel .config-content::before {
    display: none;
  }

  /* Beat iris.css's !important two-column rule so narrow viewports stack cleanly. */
  html body .v-application:is(.v-theme--PurpleTheme, .v-theme--PurpleThemeDark) .config-panel .config-content .config-workspace {
    grid-template-columns: 1fr !important;
    grid-template-rows: auto minmax(0, 1fr) !important;
    gap: 14px !important;
  }

  .config-panel .config-content .config-workspace__nav {
    position: static;
    height: auto;
    flex-direction: row;
    flex-wrap: nowrap;
    gap: 6px;
    padding: 6px;
    overflow-x: auto;
    overflow-y: hidden;
    border-radius: 10px;
    scrollbar-width: none;
  }

  .config-panel .config-content .config-workspace__nav::-webkit-scrollbar {
    display: none;
  }

  .config-panel .config-content .config-workspace__nav-item {
    width: auto;
    min-height: 32px;
    flex: 0 0 auto;
    white-space: nowrap;
    padding: 6px 12px;
  }

  .config-panel .config-content .config-workspace__nav-item--active::before {
    display: none;
  }

  .config-panel .config-content .config-workspace__main {
    max-width: none;
    padding-right: 0;
  }
}

.config-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  padding: 6px 0 8px;
}

.config-toolbar-controls {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.config-dirty-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 24px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--obs-warn, #9A5B14) 26%, transparent);
  background: var(--obs-warn-soft, rgba(154, 91, 20, 0.11));
  color: var(--obs-warn, #9A5B14);
  font-size: 11.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.config-dirty-chip__dot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: var(--obs-warn, #9A5B14);
}

.config-toolbar-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  margin-left: auto;
}

.config-tool-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 32px;
  padding: 0 11px;
  border: 1px solid var(--obs-edge, rgba(20, 22, 28, 0.11));
  border-radius: 8px;
  background: var(--obs-surface, rgba(var(--v-theme-surface), 0.9));
  color: var(--obs-ink-2, rgba(var(--v-theme-on-surface), 0.78));
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}

.config-tool-pill:hover:not(:disabled) {
  background: var(--obs-hover, rgba(20, 22, 28, 0.055));
  border-color: var(--obs-edge-strong, rgba(20, 22, 28, 0.2));
  color: var(--obs-ink, rgb(var(--v-theme-on-surface)));
}

.config-tool-pill:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.config-tool-pill--save.is-dirty {
  background: var(--obs-indigo, #3F4BD8);
  border-color: transparent;
  color: #FFFFFF;
}

.v-theme--PurpleThemeDark .config-tool-pill--save.is-dirty {
  color: #0B0D14;
}

.config-tool-pill--save.is-saved {
  border-color: color-mix(in srgb, var(--obs-ok, #0F8241) 36%, transparent);
  color: var(--obs-ok, #0F8241);
  background: color-mix(in srgb, var(--obs-ok, #0F8241) 10%, transparent);
}

.config-search-input {
  width: 100%;
  min-width: 0;
}

.config-search-control {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  width: 36px;
  min-width: 36px;
  overflow: hidden;
  transition: width 180ms cubic-bezier(0.2, 0, 0, 1);
}

.config-search-control--expanded {
  width: min(320px, 42vw);
}

.config-toolbar :is(.v-field) {
  border-radius: 10px;
}

.config-toolbar-separator {
  position: relative;
  width: 100%;
  height: 1px;
  margin-left: 0;
  background: var(--obs-edge, rgba(var(--v-theme-on-surface), 0.1));
}

.config-toolbar-separator :is(.v-divider) {
  border-color: rgba(var(--v-theme-on-surface), 0.1);
  opacity: 1;
}

.config-loading {
  position: absolute;
  top: 0;
  right: 0;
  left: 0;
}

/* 按钮切换样式优化 */
.v-btn-toggle .v-btn {
  transition: all 0.3s ease !important;
}

.v-btn-toggle .v-btn:not(.v-btn--active) {
  opacity: 0.7;
}

.v-btn-toggle .v-btn.v-btn--active {
  opacity: 1;
  font-weight: 600;
}

/* 冲突消息样式 */
.text-warning code {
  background-color: rgba(255, 193, 7, 0.1);
  color: #e65100;
  padding: 2px 4px;
  border-radius: 4px;
  font-size: 0.8rem;
  font-weight: 500;
}

.text-warning strong {
  color: #f57c00;
}

.text-warning small {
  color: #6c757d;
  font-style: italic;
}

@media (max-width: 767px) {
  .v-container {
    padding: 4px;
  }

  .config-panel {
    width: 100%;
    padding: 0 14px 8px;
  }

  .config-toolbar {
    flex-wrap: nowrap;
    padding: 4px 0;
    padding-right: 0 !important;
  }

  .config-toolbar-controls {
    flex: 1;
    width: auto;
  }

  .config-toolbar--searching .config-toolbar-controls {
    display: none;
  }

  .config-toolbar--searching .config-toolbar-actions,
  .config-toolbar--searching .config-search-control,
  .config-toolbar--searching .config-search-input {
    width: 100%;
  }

  .config-search-input {
    min-width: 0 !important;
  }

  .config-tool-pill__label {
    display: none;
  }

  .config-tool-pill {
    padding: 0 8px;
  }

  .config-dirty-chip {
    display: none;
  }
}

/* 测试聊天抽屉样式 */
.test-chat-overlay {
  align-items: stretch;
  justify-content: flex-end;
}

.test-chat-card {
  width: clamp(320px, 50vw, 720px);
  height: calc(100dvh - 32px);
  display: flex;
  flex-direction: column;
  margin: 16px;
}

.test-chat-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 20px 12px 20px;
}

.test-chat-content {
  flex: 1;
  overflow: hidden;
  padding: 0;
  border-radius: 0 0 16px 16px;
}

/* JSON 代码编辑器弹窗（Obsidian / Titanium 统一风格） */
.config-editor-dialog-content {
  margin: 20px;
  height: calc(100dvh - 40px) !important;
  max-height: calc(100dvh - 40px) !important;
}

.config-editor-shell {
  display: flex;
  flex-direction: column;
  height: 100%;
  border-radius: 16px !important;
  overflow: hidden;
  background: var(--obs-surface, #FAF9F7) !important;
  border: 1px solid var(--obs-edge-strong, rgba(21, 23, 28, 0.14));
  box-shadow: var(--obs-float, 0 24px 64px -18px rgba(10, 12, 20, 0.32));
}

.config-editor-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 52px;
  padding: 8px 14px;
  background: var(--obs-surface, #FAF9F7);
  border-bottom: 1px solid var(--obs-edge, rgba(21, 23, 28, 0.1));
  flex-shrink: 0;
}

.config-editor-header__left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.config-editor-icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--obs-muted, #5F6472);
  cursor: pointer;
  flex-shrink: 0;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}

.config-editor-icon-btn:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
  border-color: var(--obs-edge, rgba(21, 23, 28, 0.1));
  color: var(--obs-ink, #15171C);
}

.config-editor-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 6px;
  border-radius: 5px;
  font-family: var(--obs-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.06em;
  color: var(--obs-indigo, #3F4BD8);
  background: color-mix(in srgb, var(--obs-indigo, #3F4BD8) 12%, transparent);
  border: 1px solid color-mix(in srgb, var(--obs-indigo, #3F4BD8) 24%, transparent);
  flex-shrink: 0;
}

.config-editor-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--obs-ink, #15171C);
  white-space: nowrap;
}

.config-editor-profile {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  color: var(--obs-muted, #5F6472);
  background: var(--obs-well, #E5E3DE);
  max-width: 180px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.config-editor-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  white-space: nowrap;
  flex-shrink: 0;
}

.config-editor-status__dot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: currentColor;
}

.config-editor-status.is-synced {
  color: var(--obs-ok, #0F8241);
  background: color-mix(in srgb, var(--obs-ok, #0F8241) 10%, transparent);
}

.config-editor-status.is-dirty {
  color: var(--obs-warn, #9A5B14);
  background: color-mix(in srgb, var(--obs-warn, #9A5B14) 12%, transparent);
}

.config-editor-status.is-error {
  color: var(--obs-err, #C03A20);
  background: color-mix(in srgb, var(--obs-err, #C03A20) 12%, transparent);
}

.config-editor-header__actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.config-editor-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 30px;
  padding: 0 11px;
  border-radius: 8px;
  border: 1px solid var(--obs-edge, rgba(21, 23, 28, 0.12));
  background: transparent;
  color: var(--obs-ink, #15171C);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease, opacity 140ms ease;
}

.config-editor-btn:hover:not(:disabled) {
  background: rgba(var(--v-theme-on-surface), 0.06);
  border-color: var(--obs-edge-strong, rgba(21, 23, 28, 0.2));
}

.config-editor-btn:disabled {
  opacity: 0.42;
  cursor: not-allowed;
}

.config-editor-btn--primary {
  background: var(--obs-indigo, #3F4BD8);
  border-color: transparent;
  color: #FFFFFF;
}

.v-theme--PurpleThemeDark .config-editor-btn--primary {
  color: #0B0D14;
}

.config-editor-btn--primary:hover:not(:disabled) {
  filter: brightness(1.06);
  background: var(--obs-indigo, #3F4BD8);
}

.config-editor-body {
  flex: 1 1 auto;
  min-height: 0;
  background: var(--obs-raised, #FAF9F7);
}

.v-theme--PurpleThemeDark .config-editor-body {
  background: #0D1018;
}

.config-editor-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 32px;
  padding: 6px 14px;
  background: var(--obs-surface, #FAF9F7);
  border-top: 1px solid var(--obs-edge, rgba(21, 23, 28, 0.1));
  font-size: 11.5px;
  color: var(--obs-muted, #5F6472);
  flex-shrink: 0;
}

.config-editor-footer__hint {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.config-editor-footer__error {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--obs-err, #C03A20);
  font-family: var(--obs-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
}

.config-editor-footer__meta {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
  font-family: var(--obs-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 10.5px;
  opacity: 0.78;
}

.config-editor-footer__meta kbd {
  padding: 1px 5px;
  border-radius: 4px;
  border: 1px solid var(--obs-edge, rgba(21, 23, 28, 0.14));
  background: var(--obs-well, #E5E3DE);
  font-size: 10px;
}

@media (max-width: 720px) {
  .config-editor-dialog-content {
    margin: 0;
    width: 100vw !important;
    max-width: 100vw !important;
    height: 100vh !important;
    max-height: 100vh !important;
  }

  .config-editor-shell {
    border-radius: 0 !important;
    border: none;
  }

  .config-editor-profile,
  .config-editor-footer__meta {
    display: none;
  }
}
</style>
