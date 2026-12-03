/** Drive the committed workbench with an ephemeral Chrome profile and loopback-only transport. */
import { appendFileSync } from 'node:fs'
import process from 'node:process'
import { pathToFileURL } from 'node:url'

const clock = () => Number(process.hrtime.bigint()) / 1e9

export async function observeChat(page, origin, quantity, now, record, browser) {
  const result = { human_waits: [], ids: [], browser, outcome: 'failed' }
  let phase = 'visibility'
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
      const submitted = now()
      if (!turn) result.submitted_s = submitted
      else result.human_waits.push([promptVisible, submitted])
      record(result)
      phase = 'response'
      const [response] = await Promise.all([
        page.waitForResponse(r => r.request().method() === 'POST' && /\/messages$/.test(r.url()), { timeout: 120000 }),
        button('发送').click(),
      ])
      phase = 'visibility'
      if (!response.ok()) {
        result.reason = `chat_http_${response.status()}`
        record(result)
        const type = response.headers()['content-type'] ?? ''
        const body = type.includes('application/json') ? await response.json() : null
        const detail = body?.detail
        const message = typeof detail === 'string' ? detail : detail?.message
        const prompt = message ?? `请求失败（HTTP ${response.status()}）`
        await page.getByText(prompt, { exact: true }).filter({ visible: true }).last().waitFor()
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
        await cards.filter({ hasText: marker }).waitFor({ state: 'visible' })
        result.ids.push(q.id)
        record(result)
      }
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
      if (await cards.count() !== result.ids.length) result.reason = 'render_count_mismatch'
      else result.outcome = state.error ? 'failed' : 'completed'
      break
    }
  } catch (error) {
    const timedOut = error.name === 'TimeoutError'
    if (result.submitted_s === undefined) {
      if (!timedOut) throw error
      record({ collection_error: 'browser_setup_timeout' })
      return
    }
    const reason = timedOut ? `browser_${phase}_timeout` : 'browser_observation_error'
    if (result.reason?.startsWith('chat_http_')) {
      result.observation_error = reason
    } else {
      result.outcome = timedOut ? 'timeout' : 'failed'
      result.reason = reason
    }
  }
  result.visible_s = now()
  record(result)
}

async function main() {
  const [origin, quantity, progressFile] = process.argv.slice(2)
  const headers = { 'x-timing-session': process.env.MATHCRAFT_TIMING_SESSION }
  const record = result => appendFileSync(progressFile, `${JSON.stringify(result)}\n`)
  const { chromium } = await import('playwright-core')
  let browser
  try {
    const started = clock()
    const response = await fetch(`${origin}/__timing_clock`, {
      headers, signal: AbortSignal.timeout(5000),
    })
    const reference = await response.json()
    const offset = reference - (started + clock()) / 2
    const now = () => clock() + offset
    browser = await chromium.launch({
      executablePath: process.env.MATHCRAFT_TIMING_CHROME,
      args: ['--disable-background-networking', '--disable-component-update', '--disable-sync',
        '--no-first-run', '--proxy-server=http://127.0.0.1:1', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
    })
    const context = await browser.newContext({ serviceWorkers: 'block', viewport: { width: 1440, height: 1100 } })
    await context.route('**/*', route => new URL(route.request().url()).origin === origin
      ? route.continue({ headers: { ...route.request().headers(), ...headers } })
      : route.abort())
    await context.routeWebSocket('**/*', socket => socket.close())
    const page = await context.newPage()
    page.setDefaultTimeout(15000)
    await observeChat(page, origin, quantity, now, record, browser.version())
  } catch (error) {
    if (error.name !== 'TimeoutError') throw error
    record({ collection_error: 'browser_setup_timeout' })
  } finally {
    await browser?.close()
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main()
