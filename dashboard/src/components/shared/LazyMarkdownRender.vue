<script setup lang="ts">
import { MarkdownRender } from "markstream-vue";
import "markstream-vue/index.css";

withDefaults(
  defineProps<{
    content: string;
    isDark?: boolean;
    typewriter?: boolean;
  }>(),
  {
    isDark: false,
    typewriter: false,
  },
);
</script>

<template>
  <MarkdownRender
    :content="content"
    :is-dark="isDark"
    :typewriter="typewriter"
    class="markdown-content"
  />
</template>
