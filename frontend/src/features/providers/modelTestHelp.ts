export const modelTtftHelp = [
  '首字延迟（TTFT）：从发起上游请求，到收到首个非空正文或思考片段。',
  '包含连接、网络与上游等待，不含本地请求准备和此前失败尝试；空角色、心跳和用量事件不计入首字。',
  '思考片段也算首字，不一定是首个正文；非流式响应显示 —。',
] as const

export const modelTpsHelp = [
  '平均输出速度（Token/s）＝上游报告的输出 Token ÷ 请求总耗时（秒）。',
  '从本次上游请求发起到完整响应接收结束，包含连接、首字等待、思考和末尾用量事件；不含本地请求准备及此前失败尝试。',
  '输出 Token 已包含的推理 Token 不重复相加；隐藏思考、单数据块和非流式响应均使用同一公式。',
  'TPS 表示全程平均速度。缺少有效输出用量或总耗时无效时显示 —，测试失败时显示错误摘要。',
] as const

/** 只压缩含义明确的常见报错，避免模型名或连接地址占满预览。 */
export function modelTestErrorPreview(error: string | null) {
  const line = error
    ?.trim()
    .split(/[\r\n]/, 1)[0]
    ?.trim()
  if (!line) return '未返回错误详情'
  if (/^Upstream returned success but no valid model output\b/i.test(line))
    return '上游未返回有效模型输出'
  const missing = line.match(
    /^(?:the )?(?:requested )?model (?:\S+ )?does not exist( or you do not have access to it)?(?:[.!]|$)/i,
  )
  if (missing) return missing[1] ? '模型不存在或无权访问' : '模型不存在'
  if (/^(?:incorrect|invalid) api key\b/i.test(line)) return 'API Key 无效'
  if (/^rate limit exceeded\b/i.test(line)) return '请求触发限流'
  if (/^HTTPS?ConnectionPool\(/i.test(line)) {
    if (/\bread timed out\b/i.test(line)) return '读取上游响应超时'
    if (/\bconnect(?:ion)? timed out\b/i.test(line)) return '连接上游超时'
    if (/\bconnection refused\b/i.test(line)) return '上游拒绝连接'
  }
  return line
}
