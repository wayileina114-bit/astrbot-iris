<template>
  <div class="kb-detail-page">
    <div v-if="showLoadProgress" class="iris-load-bar" role="progressbar" aria-busy="true" />
    <!-- 加载状态 -->
    <Transition name="motion-settle">
    <div v-if="loading" key="loading" />

    <div v-else-if="loadError" key="error" class="loading-container">
      <AlertCircle :size="36" class="text-error" aria-hidden="true" />
      <p class="mt-4 text-medium-emphasis">{{ t('states.loadError') }}</p>
      <v-btn class="mt-4" color="primary" variant="tonal" @click="loadKB">
        <RefreshCw :size="15" class="mr-1" aria-hidden="true" />
        {{ t('states.retry') }}
      </v-btn>
    </div>

    <!-- 主内容 -->
    <div v-else key="content" class="kb-content">
      <!-- 标签页 -->
      <v-tabs v-model="activeTab" class="mb-6" color="primary">
        <v-tab value="overview">
          <Info :size="15" class="mr-2" aria-hidden="true" />
          {{ t('tabs.overview') }}
        </v-tab>
        <v-tab value="documents">
          <Files :size="15" class="mr-2" aria-hidden="true" />
          {{ t('tabs.documents') }}
          <v-chip class="ml-2" size="small" variant="tonal">{{ kb.doc_count || 0 }}</v-chip>
        </v-tab>
        <v-tab value="retrieval">
          <Search :size="15" class="mr-2" aria-hidden="true" />
          {{ t('tabs.retrieval') }}
        </v-tab>
        <v-tab value="settings">
          <Settings :size="15" class="mr-2" aria-hidden="true" />
          {{ t('tabs.settings') }}
        </v-tab>
      </v-tabs>

      <!-- 标签页内容 -->
      <v-window v-model="activeTab" style="padding: 8px;">
        <!-- 概览 -->
        <v-window-item value="overview">
          <v-row>
            <v-col cols="12" md="6">
              <v-card variant="outlined">
                <v-card-title>{{ t('overview.title') }}</v-card-title>
                <v-card-text>
                  <v-list density="comfortable">
                    <v-list-item>
                      <template #prepend>
                        <Tag :size="16" class="mr-3 opacity-70" aria-hidden="true" />
                      </template>
                      <v-list-item-title>{{ t('overview.name') }}</v-list-item-title>
                      <v-list-item-subtitle>{{ kb.kb_name }}</v-list-item-subtitle>
                    </v-list-item>

                    <v-list-item v-if="kb.description">
                      <template #prepend>
                        <AlignLeft :size="16" class="mr-3 opacity-70" aria-hidden="true" />
                      </template>
                      <v-list-item-title>{{ t('overview.description') }}</v-list-item-title>
                      <v-list-item-subtitle>{{ kb.description }}</v-list-item-subtitle>
                    </v-list-item>

                    <v-list-item>
                      <template #prepend>
                        <Smile :size="16" class="mr-3 opacity-70" aria-hidden="true" />
                      </template>
                      <v-list-item-title>{{ t('overview.emoji') }}</v-list-item-title>
                      <v-list-item-subtitle>{{ kb.emoji || '📚' }}</v-list-item-subtitle>
                    </v-list-item>

                    <v-list-item>
                      <template #prepend>
                        <CalendarPlus :size="16" class="mr-3 opacity-70" aria-hidden="true" />
                      </template>
                      <v-list-item-title>{{ t('overview.createdAt') }}</v-list-item-title>
                      <v-list-item-subtitle>{{ formatDate(kb.created_at) }}</v-list-item-subtitle>
                    </v-list-item>

                    <v-list-item>
                      <template #prepend>
                        <CalendarClock :size="16" class="mr-3 opacity-70" aria-hidden="true" />
                      </template>
                      <v-list-item-title>{{ t('overview.updatedAt') }}</v-list-item-title>
                      <v-list-item-subtitle>{{ formatDate(kb.updated_at) }}</v-list-item-subtitle>
                    </v-list-item>
                  </v-list>
                </v-card-text>
              </v-card>
            </v-col>

            <v-col cols="12" md="6">
              <v-card variant="outlined" class="mb-4">
                <v-card-title>{{ t('overview.stats') }}</v-card-title>
                <v-card-text>
                  <v-row>
                    <v-col cols="6">
                      <div class="stat-box">
                        <FileText :size="28" class="text-primary" aria-hidden="true" />
                        <div class="stat-value">{{ kb.doc_count || 0 }}</div>
                        <div class="stat-label">{{ t('overview.docCount') }}</div>
                      </div>
                    </v-col>
                    <v-col cols="6">
                      <div class="stat-box">
                        <Layers :size="28" class="text-secondary" aria-hidden="true" />
                        <div class="stat-value">{{ kb.chunk_count || 0 }}</div>
                        <div class="stat-label">{{ t('overview.chunkCount') }}</div>
                      </div>
                    </v-col>
                  </v-row>
                </v-card-text>
              </v-card>

              <v-card variant="outlined">
                <v-card-title>{{ t('overview.embeddingModel') }}</v-card-title>
                <v-card-text>
                  <v-list density="comfortable">
                    <v-list-item>
                      <template #prepend>
                        <Cpu :size="16" class="mr-3 opacity-70" aria-hidden="true" />
                      </template>
                      <v-list-item-title>{{ t('overview.embeddingModel') }}</v-list-item-title>
                      <v-list-item-subtitle>{{ kb.embedding_provider_id || t('overview.notSet') }}</v-list-item-subtitle>
                    </v-list-item>

                    <v-list-item>
                      <template #prepend>
                        <ArrowUpDown :size="16" class="mr-3 opacity-70" aria-hidden="true" />
                      </template>
                      <v-list-item-title>{{ t('overview.rerankModel') }}</v-list-item-title>
                      <v-list-item-subtitle>{{ kb.rerank_provider_id || t('overview.notSet') }}</v-list-item-subtitle>
                    </v-list-item>
                  </v-list>
                </v-card-text>
              </v-card>
            </v-col>
          </v-row>
        </v-window-item>

        <!-- 文档管理 -->
        <v-window-item value="documents">
          <DocumentsTab :kb-id="kbId" :kb="kb" @refresh="loadKB" />
        </v-window-item>

        <!-- 知识库检索 -->
        <v-window-item value="retrieval">
          <RetrievalTab :kb-id="kbId" :kb-name="kb.kb_name"/>
        </v-window-item>

        <!-- 设置 -->
        <v-window-item value="settings">
          <SettingsTab :kb="kb" @updated="loadKB" />
        </v-window-item>
      </v-window>
    </div>
    </Transition>

    <!-- 消息提示 -->
    <v-snackbar v-model="snackbar.show" :color="snackbar.color">
      {{ snackbar.text }}
    </v-snackbar>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, watch } from 'vue'
import { useRoute } from 'vue-router'
import {
  AlertCircle,
  AlignLeft,
  ArrowUpDown,
  CalendarClock,
  CalendarPlus,
  Cpu,
  Files,
  FileText,
  Info,
  Layers,
  RefreshCw,
  Search,
  Settings,
  Smile,
  Tag,
} from '@lucide/vue'
import { knowledgeApi } from '@/api/v1'
import { useI18n, useModuleI18n } from '@/i18n/composables'
import DocumentsTab from './components/DocumentsTab.vue'
import RetrievalTab from './components/RetrievalTab.vue'
import SettingsTab from './components/SettingsTab.vue'
import { useDelayedLoading } from '@/utils/livingMotion'

const { tm: t } = useModuleI18n('features/knowledge-base/detail')
const { locale } = useI18n()
const route = useRoute()

const emit = defineEmits<{
  (event: 'title-change', title: string): void
}>()

const kbId = ref(route.params.kbId as string)
const loading = ref(true)
const showLoadProgress = useDelayedLoading(loading)
const loadError = ref(false)
const activeTab = ref('overview')
const kb = ref<any>({})

const snackbar = ref({
  show: false,
  text: '',
  color: 'success'
})

const showSnackbar = (text: string, color: string = 'success') => {
  snackbar.value.text = text
  snackbar.value.color = color
  snackbar.value.show = true
}

// 加载知识库详情
const loadKB = async () => {
  loading.value = true
  loadError.value = false
  try {
    const response = await knowledgeApi.get(kbId.value)
    if (response.data.status === 'ok') {
      kb.value = response.data.data
      loadError.value = false
      emit('title-change', kb.value.kb_name || '')
    } else {
      loadError.value = true
      showSnackbar(response.data.message || t('states.loadError'), 'error')
    }
  } catch (error) {
    console.error('Failed to load knowledge base:', error)
    loadError.value = true
    showSnackbar(t('states.loadError'), 'error')
  } finally {
    loading.value = false
  }
}

// 格式化日期
const formatDate = (dateStr: string) => {
  if (!dateStr) return '-'
  const date = new Date(dateStr)
  return date.toLocaleString(locale.value, {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit'
  })
}

onMounted(() => {
  loadKB()
})

watch(
  () => kb.value?.kb_name,
  (name) => {
    emit('title-change', name || '')
  },
)
</script>

<style scoped>
.kb-detail-page {
  position: relative;
  width: 100%;
}

.kb-detail-page :deep(.v-card--variant-outlined) {
  background: rgb(var(--v-theme-surface));
}

.loading-container {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 400px;
}

.stat-box {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 24px;
  text-align: center;
  border-radius: 12px;
  background: rgba(var(--v-theme-surface-variant), 0.1);
  transition: all 0.3s ease;
}

.stat-box:hover {
  background: rgba(var(--v-theme-surface-variant), 0.5);
}

.stat-value {
  font-size: 2rem;
  font-weight: 600;
  margin-top: 8px;
}

.stat-label {
  font-size: 0.875rem;
  margin-top: 4px;
}

/* 响应式设计 */
@media (max-width: 768px) {
  .kb-title {
    font-size: 1.25rem;
  }
}
</style>
