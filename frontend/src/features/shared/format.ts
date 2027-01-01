export function number(value: number | null | undefined) {
  return value == null ? '—' : value.toLocaleString()
}
export function tokenK(value: number | null | undefined) {
  return value == null
    ? '—'
    : (value / 1000).toLocaleString(undefined, { maximumFractionDigits: 2 })
}
export function dateTime(value: string | null | undefined) {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN', { hour12: false })
}
export async function copyText(value: string) {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value)
      return
    } catch {
      // 浏览器拒绝异步写入时，继续尝试当前点击触发的选区复制。
    }
  }
  const focused = document.activeElement as HTMLElement | null
  // 弹窗会锁定焦点，临时选区需要留在当前弹窗内部。
  const container = focused?.closest('[role="dialog"]') ?? document.body
  const textarea = document.createElement('textarea')
  textarea.value = value
  textarea.readOnly = true
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  container.append(textarea)
  try {
    textarea.focus({ preventScroll: true })
    textarea.select()
    if (document.activeElement === textarea && document.execCommand?.('copy')) return
  } finally {
    textarea.remove()
    focused?.focus({ preventScroll: true })
  }
  throw new Error('复制失败，请手动选择内容复制')
}
