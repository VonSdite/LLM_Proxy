import { expect, test } from '../browser-test'
import { mockAdmin } from '../browser-fixtures'

test('模型目录在剪贴板 API 缺失或拒绝写入时复制完整 ID 并恢复焦点', async ({ page, context }) => {
  await mockAdmin(page)
  await context.grantPermissions(['clipboard-read', 'clipboard-write'])
  await page.goto('/oauth')
  await page.getByRole('button', { name: '模型目录', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Codex 模型目录' })
  for (const model of ['gpt-5.4', 'gpt-image-1']) {
    await page.evaluate((missing) => {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: missing
          ? undefined
          : { writeText: () => Promise.reject(new DOMException('Denied')) },
      })
    }, model === 'gpt-5.4')
    const copy = dialog.getByRole('button', { name: `复制 ${model}`, exact: true })
    await copy.click()
    await page.evaluate(() => Reflect.deleteProperty(navigator, 'clipboard'))
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(model)
    await expect(copy).toBeFocused()
    await expect(dialog.locator('textarea')).toHaveCount(0)
  }
})
