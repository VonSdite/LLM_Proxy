<script setup lang="ts">
import type { ModelTestResult } from '@/api/providers'
import { UiBadge, UiHelpPopover } from '@/components/ui'
import FailureBadge from '@/features/shared/FailureBadge.vue'
import { modelTestErrorPreview, modelTpsHelp, modelTtftHelp } from './modelTestHelp'
defineProps<{ result?: ModelTestResult; loading?: boolean; compact?: boolean }>()
</script>
<template>
  <UiBadge v-if="loading">测试中</UiBadge>
  <span v-else-if="!result" class="muted">—</span>
  <FailureBadge
    v-else-if="!result.available"
    label="模型测试失败原因"
    :preview="modelTestErrorPreview(result.error)"
    :summary="result.response_model ? `响应模型：${result.response_model}` : undefined"
    :message="result.error?.trim() || '上游未返回详细错误，请检查地址、认证与代理后重试。'"
  />
  <span v-else class="actions">
    <UiBadge variant="success">可用</UiBadge>
    <template v-if="!compact">
      <small class="muted number">
        {{ result.first_token_latency_ms == null ? '—' : `${result.first_token_latency_ms} ms` }} ·
        {{ result.tps == null ? '—' : `${result.tps} tok/s` }}
      </small>
      <UiHelpPopover label="模型测试详情">
        <ul>
          <li v-for="text in [...modelTtftHelp, ...modelTpsHelp]" :key="text">{{ text }}</li>
          <li v-if="result.response_model">响应模型：{{ result.response_model }}</li>
          <li v-if="result.error">错误信息：{{ result.error }}</li>
        </ul>
      </UiHelpPopover>
    </template>
  </span>
</template>
