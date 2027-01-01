<script setup lang="ts">
defineProps<{ scope: 'provider' | 'mapping' | 'oauth' }>()
</script>
<template>
  <p>
    {{
      scope === 'mapping' ? '经过此映射' : scope === 'oauth' ? '使用 OAuth 上游' : '使用此 Provider'
    }}
    的请求会在发往上游前替换敏感信息。普通回复正文会恢复原值，工具参数与错误信息保留占位符。
  </p>
  <ul>
    <li>支持识别常见凭据、验证码、邮箱、电话、身份证、银行卡、IP 和部分带标签的中文姓名与地址。</li>
    <li>仅检查请求正文，请求头按原有规则转发。受保护的请求跳过正文调试与训练记录。</li>
    <li v-if="scope !== 'oauth'">Cookie、X-Api-Key 等请求头可能转发给上游，请确认上游可信。</li>
    <li>相同历史可复用稳定占位符。上游可能关联重复值，进程重启后占位符会变化。</li>
    <li>规则可能误判订单号或版本号，也可能漏掉自然语言中的隐私信息。图片内容不在识别范围内。</li>
    <li v-if="scope === 'mapping'">
      叠加规则：映射或目标 Provider / OAuth 任一处启用即生效，关闭此处不会关闭目标自身的脱敏。
    </li>
    <li v-else>叠加规则：模型映射开启脱敏时，即使此处关闭，经该映射的请求仍会脱敏。</li>
  </ul>
</template>
