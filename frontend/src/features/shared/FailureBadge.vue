<script setup lang="ts">
import { UiBadge, UiHelpPopover } from '@/components/ui'

defineProps<{ label: string; message: string; summary?: string }>()
</script>
<template>
  <UiHelpPopover :label="label">
    <template #prefix><UiBadge variant="danger">失败</UiBadge></template>
    <p v-if="summary" class="muted">{{ summary }}</p>
    <p class="failure-message">{{ message }}</p>
  </UiHelpPopover>
</template>
<style scoped>
.failure-message {
  white-space: pre-wrap;
}
</style>
