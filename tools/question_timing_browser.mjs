/** Drive the committed workbench with an ephemeral Chrome profile and loopback-only transport. */
import { chromium } from 'playwright-core'
import process from 'node:process'

const [origin, quantity] = process.argv.slice(2)
const now = () => Number(process.hrtime.bigint()) / 1e9
const browser = await chromium.launch({
  executablePath: process.env.MATHCRAFT_TIMING_CHROME,
  args: ['--disable-background-networking', '--disable-component-update', '--disable-sync',
    '--no-first-run', '--proxy-server=http://127.0.0.1:1', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
})
const context = await browser.newContext({ serviceWorkers: 'block', viewport: { width: 1440, height: 1100 } })
await context.route('**/*', route => new URL(route.request().url()).origin === origin
  ? route.continue({ headers: { ...route.request().headers(), 'x-timing-session': process.env.MATHCRAFT_TIMING_SESSION } })
  : route.abort())
await context.routeWebSocket('**/*', socket => socket.close())
const page = await context.newPage()
page.setDefaultTimeout(15000)
const result = { human_waits: [], ids: [], browser: browser.version(), outcome: 'failed' }
try {
  await page.goto(origin)
  const button = name => page.getByRole('button', { name, exact: true })
  await button('题库选择').click()
  await button('测试题库').click()
  await page.getByRole('list', { name: '文档' }).getByRole('button', { name: /notes\.md/ }).click()
  await button('出题模式').click()
  await page.getByLabel('出题意图').selectOption('new')
  const input = page.getByRole('textbox', { name: '出题消息' })
  await input.fill(`按导数范围全新命题，出 ${quantity} 道中档填空题。`)
  let promptVisible
  for (let turn = 0; turn < 2; turn++) {
    const reply = page.waitForResponse(r => r.request().method() === 'POST' && /\/messages$/.test(r.url()), { timeout: 120000 })
    const submitted = now()
    if (!turn) result.submitted_s = submitted
    else result.human_waits.push([promptVisible, submitted])
    await button('发送').click()
    const response = await reply
    if (!response.ok()) {
      result.reason = `chat_http_${response.status()}`
      await page.getByText(/失败|重试/).first().waitFor()
      break
    }
    const state = await response.json()
    if (!state.batch_id && state.slot_state?.parent_confirmation_pending && turn === 0) {
      await page.getByText(state.reply, { exact: true }).last().waitFor()
      promptVisible = now()
      await input.fill('同意只按知识点创新')
      continue
    }
    if (!state.questions.length) {
      await page.getByText(state.reply, { exact: true }).last().waitFor()
      result.reason = 'no_visible_delivery'
      break
    }
    await page.getByText(/已生成 .* 道题目，已合并/).last().waitFor()
    await page.locator('.workspace-tabs').getByRole('button', { name: '题目预览', exact: true }).click()
    const cards = page.locator('article')
    for (const q of state.questions) {
      // Each fixture stem has unique prose outside its math expressions, even after KaTeX rendering.
      const marker = q.stem.split('$').filter((_, i) => i % 2 === 0).sort((a, b) => b.length - a.length)[0].trim()
      const card = cards.filter({ hasText: marker })
      await card.waitFor({ state: 'visible' })
      result.ids.push(q.id)
    }
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    if (await cards.count() !== result.ids.length) result.reason = 'render_count_mismatch'
    else result.outcome = state.error ? 'failed' : 'completed'
    break
  }
  result.visible_s = now()
} catch (error) {
  if (result.submitted_s === undefined) throw error
  console.error(String(error.message).split('\n')[0])
  result.visible_s = now()
  result.outcome = error.name === 'TimeoutError' ? 'timeout' : 'failed'
  result.reason = error.name === 'TimeoutError' ? 'browser_visibility_timeout' : 'browser_observation_error'
} finally {
  await browser.close()
}
console.log(JSON.stringify(result))
