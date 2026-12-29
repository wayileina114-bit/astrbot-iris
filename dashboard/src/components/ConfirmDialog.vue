<template>
  <v-dialog v-model="isOpen" max-width="400" @update:model-value="handleModelUpdate">
    <v-card>
      <v-card-title class="text-h3 pa-4 pb-0 pl-6">{{ title }}</v-card-title>
      <v-card-text>{{ message }}</v-card-text>
      <v-card-actions>
        <v-spacer></v-spacer>
        <v-btn color="grey" variant="text" @click="handleCancel">{{ t('core.common.dialog.cancelButton') }}</v-btn>
        <v-btn color="red" variant="tonal" @click="handleConfirm">{{ t('core.common.dialog.confirmButton') }}</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup>
import { onBeforeUnmount, ref } from "vue";
import { useI18n } from '@/i18n/composables';

const { t } = useI18n();

const isOpen = ref(false);
const title = ref("");
const message = ref("");
let resolvePromise = null;

function settle(result) {
  const resolve = resolvePromise;
  resolvePromise = null;
  if (resolve) resolve(result);
}

const open = (options = {}) => {
  // Settle any previous unresolved request before opening a new one.
  settle(false);
  title.value = options.title || t('core.common.dialog.confirmTitle');
  message.value = options.message || t('core.common.dialog.confirmMessage');
  isOpen.value = true;

  return new Promise((resolve) => {
    resolvePromise = resolve;
  });
};

const handleConfirm = () => {
  isOpen.value = false;
  settle(true);
};

const handleCancel = () => {
  isOpen.value = false;
  settle(false);
};

const handleModelUpdate = (openState) => {
  if (!openState) settle(false);
};

onBeforeUnmount(() => {
  settle(false);
});

defineExpose({ open });
</script>
