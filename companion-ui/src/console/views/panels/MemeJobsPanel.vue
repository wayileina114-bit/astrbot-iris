<script setup lang="ts">
import { onMounted, ref, watch } from 'vue';
import { Pause, Play, RefreshCw, RotateCcw, Layers } from '@lucide/vue';
import type { PluginBridge } from '@shared/bridge';
import { ERROR_CODE_LABELS, JOB_STATE_LABELS, mapLabel } from '@shared/labels';
import PanelCard from '@shared/components/PanelCard.vue';
import SquircleIcon from '@shared/components/SquircleIcon.vue';
import OdSelect from '@shared/components/OdSelect.vue';
import StatusLed from '@shared/components/StatusLed.vue';

const props = defineProps<{ bridge: PluginBridge | null; bridgeReady: boolean; refreshNonce?: number }>();
const emit = defineEmits<{ toast: [tone: 'ok' | 'warn' | 'err', text: string] }>();

const libs = ref<any[]>([]);
const packId = ref('');
const job = ref<any | null>(null);
const mode = ref('full');
const concurrency = ref(2);
const force = ref(false);
const busy = ref(false);
let generation = 0;
const requests = new Map<string, string>();
const reviewJob = ref('');

async function load() {
  if (!props.bridge || !props.bridgeReady) return;
  const epoch = ++generation;
  busy.value = true;
  try {
    job.value = null;
    reviewJob.value = '';
    const res = await props.bridge.apiGet<any>('page/memes/libraries');
    if (epoch !== generation) return;
    if (res?.state === 'available' && Array.isArray(res.items)) {
      libs.value = res.items;
      if (!packId.value && res.items[0]?.pack_id) packId.value = res.items[0].pack_id;
      const cur = libs.value.find((p) => p.pack_id === packId.value);
      if (cur?.job_id) {
        const jr = await props.bridge.apiGet<any>('page/memes/jobs', { id: cur.job_id });
        if (epoch === generation && jr?.job_id === cur.job_id && jr.pack_id === packId.value) job.value = jr;
      } else {
        job.value = null;
      }
    }
  } catch {
    emit('toast', 'warn', '无法读取图库作业');
  } finally {
    if (epoch === generation) busy.value = false;
  }
}

async function operate(op: 'start' | 'pause' | 'resume' | 'recover') {
  if (!props.bridge || !packId.value || busy.value) return;
  if (op !== 'start' && (!job.value || job.value.pack_id !== packId.value)) return;
  if (op === 'recover' && reviewJob.value !== job.value.job_id) {
    reviewJob.value = job.value.job_id;
    emit('toast', 'warn', '结果未决，请核对子任务记录后确认恢复');
    return;
  }
  const normalizedConcurrency = Number.isFinite(Number(concurrency.value))
    ? Math.max(1, Math.min(16, Math.round(Number(concurrency.value))))
    : 2;
  concurrency.value = normalizedConcurrency;
  reviewJob.value = '';
  const epoch = ++generation;
  busy.value = true;
  try {
    const body: Record<string, any> =
      op === 'start'
        ? { operation: op, pack_id: packId.value, mode: mode.value, force: force.value, concurrency: normalizedConcurrency }
        : { operation: op, job_id: job.value?.job_id };
    if (op === 'recover') body.expected_revision = job.value?.review_revision;
    if (op === 'resume') body.concurrency = normalizedConcurrency;
    const key = JSON.stringify(body);
    if (op !== 'pause') {
      const id = requests.get(key) ?? Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, '0')).join('');
      requests.set(key, id);
      body.request_id = id;
    }
    const res = await props.bridge.apiPost<any>('page/memes/jobs', body);
    if (epoch !== generation) return;
    if (res?.job_id) requests.delete(key);
    if (res?.job_id && (!res.pack_id || res.pack_id === packId.value)) {
      job.value = { ...res, pack_id: packId.value };
      emit('toast', 'ok', `作业状态：${mapLabel(JOB_STATE_LABELS, res.state, '已更新')}`);
    } else {
      emit('toast', 'warn', mapLabel(ERROR_CODE_LABELS, res?.reason, '作业未能启动'));
    }
  } catch {
    emit('toast', 'err', '作业操作未确认');
  } finally {
    if (epoch === generation) busy.value = false;
  }
}

watch(() => props.bridgeReady, (ready) => { if (ready) void load(); });
watch(() => props.refreshNonce, async () => {
  await load();
});

onMounted(() => { if (props.bridgeReady) void load(); });
</script>

<template>
  <PanelCard title="图库语义作业" subtitle="构建描述与向量索引（关闭网页不会中断已提交作业）">
    <template #icon><SquircleIcon tone="violet" size="xs"><Layers /></SquircleIcon></template>
    <template #actions>
      <button type="button" class="od-btn od-btn--sm od-btn--icon" @click="load">
        <RefreshCw :size="13" :class="{ 'is-spinning': busy }" />
      </button>
    </template>

    <div class="mj-controls">
      <OdSelect
        v-model="packId"
        :options="libs.map((p) => ({ label: p.name, value: p.pack_id }))"
        placeholder="选择图包"
        @change="load"
      />
      <OdSelect
        v-model="mode"
        :options="[
          { label: '完整构建 (描述+向量)', value: 'full' },
          { label: '仅识图描述', value: 'caption_only' },
          { label: '仅向量索引', value: 'index_only' },
          { label: '仅重试失败项', value: 'retry_failed' },
        ]"
      />
      <input v-model.number="concurrency" class="od-input mono" type="number" min="1" max="16" aria-label="并发数" />
    </div>

    <div class="mj-actions">
      <label class="mj-check"><input v-model="force" type="checkbox" /> <span>强制重跑</span></label>
      <button type="button" class="od-btn od-btn--primary od-btn--sm" :disabled="busy || !packId" @click="operate('start')">
        <Play :size="12" /><span>开始</span>
      </button>
      <button v-if="job?.state === 'running'" type="button" class="od-btn od-btn--sm" @click="operate('pause')">
        <Pause :size="12" /><span>暂停</span>
      </button>
      <button v-if="job?.state === 'paused'" type="button" class="od-btn od-btn--sm" @click="operate('resume')">
        <Play :size="12" /><span>恢复</span>
      </button>
      <button v-if="job?.state === 'unknown' && job.review_revision" type="button" class="od-btn od-btn--sm" @click="operate('recover')">
        <RotateCcw :size="12" /><span>{{ reviewJob === job.job_id ? '确认恢复' : '复核未决作业' }}</span>
      </button>
    </div>

    <div v-if="job" class="mj-status">
      <div class="mj-status-head">
        <StatusLed :state="job.state === 'running' ? 'live' : job.state === 'failed' ? 'err' : 'idle'" :size="7" />
        <strong>{{ mapLabel(JOB_STATE_LABELS, job.state, job.state) }}</strong>
        <span class="mono mj-id">{{ job.job_id }}</span>
      </div>
      <div class="mj-kv">
        <span>队列 {{ job.queue_count ?? '—' }}</span>
        <span>生成条目 {{ job.generation?.item_count ?? '—' }}</span>
        <span v-for="(count, status) in job.child_action_states" :key="status">{{ mapLabel(JOB_STATE_LABELS, String(status), String(status)) }} {{ count }}</span>
      </div>
    </div>
  </PanelCard>
</template>

<style scoped>
.mj-controls { display: grid; grid-template-columns: minmax(0, 1.3fr) minmax(0, 1fr) 84px; gap: 8px; margin-bottom: 10px; }
.mj-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.mj-check { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--text-secondary); margin-right: auto; }
.mj-status { margin-top: 12px; padding: 11px 12px; border-radius: var(--radius-sm); border: 1px solid var(--border-subtle); background: var(--bg-elevated); }
.mj-status-head { display: flex; align-items: center; gap: 7px; margin-bottom: 5px; }
.mj-id { font-size: 11px; color: var(--text-muted); margin-left: auto; }
.mj-kv { display: flex; gap: 14px; font-size: 12px; color: var(--text-secondary); }
.is-spinning { animation: mj-spin 0.8s linear infinite; }
@keyframes mj-spin { to { transform: rotate(360deg); } }
@media (max-width: 680px) { .mj-controls { grid-template-columns: 1fr; } }
</style>
