<script setup lang="ts">
import { UiBadge, UiHelpPopover } from '@/components/ui'

defineProps<{ label: string; message: string; summary?: string; preview?: string }>()
</script>
<template>
  <UiHelpPopover :label="label">
    <template #prefix><UiBadge variant="danger">失败</UiBadge></template>
    <template v-if="preview" #suffix>
      <span class="failure-preview text-caption truncate">{{ preview }}</span>
    </template>
    <p v-if="summary" class="muted">{{ summary }}</p>
    <p class="failure-message">{{ message }}</p>
  </UiHelpPopover>
</template>
<style scoped>
.failure-preview {
  margin-inline-start: var(--space-2);
}

.failure-message {
  white-space: pre-wrap;
}
</style>
