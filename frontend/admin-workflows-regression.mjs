/* global console, URL, document */
import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { fileURLToPath } from 'node:url'
import { preview } from 'vite'
import { launchBrowser, withResources } from './regression-resources.mjs'

// 生产包的管理员写入链路。所有 API 均在浏览器边界拦截。
await withResources(async use => {
  const server = await preview({
    configFile: fileURLToPath(new URL('./vite.auth-test.config.mjs', import.meta.url)),
    preview: { host: '127.0.0.1', port: 5189, strictPort: true },
  })
  use(server, () => new Promise(resolve => server.httpServer.close(resolve)))
  const browser = use(await launchBrowser())
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, reducedMotion: 'reduce' })
  page.setDefaultTimeout(10000)
  const user = { id: 'test-admin', account: 'fake-admin', role: 'admin', identity: '管理员',
    display_name: '管理员', email_verified: false, password_change_recommended: false }
  const sample = { account: '0001', display_name: '测试教师', role: 'teacher' }
  const usage = { calls: 1, success_calls: 1, failed_calls: 0, input_tokens: 100, cached_tokens: 0,
    output_tokens: 20, total_tokens: 120, unknown_token_calls: 0, unpriced_calls: 0, cost_cny: null }
  const now = new Date()
  const day = now.toISOString().slice(0, 10)
  const person = { account: sample.account, display_name: sample.display_name, user_id: 'test-teacher' }
  const fixtures = {
    '/api/auth/config': { site_key: '', csrf_token: 'fake-csrf', turnstile_enabled: false, available: true, methods: ['account_password'] },
    '/api/auth/refresh': { access_token: 'fake-test-access', token_type: 'bearer', expires_in: 900, user },
    '/api/auth/me': { user },
    '/api/admin/overview': { accounts: { admin_active: 1, student_active: 231, teacher_active: 18 },
      resources: { banks: 35, documents: 196, papers: 132 }, tasks: [], task_total: 217,
      admin_contact: '', task_status_counts: {}, recent_task_limit: 50 },
    '/api/admin/ops/overview': { schema_version: 'v2', generated_at: now.toISOString(), total_runs: 0,
      window: { from: new Date(+now - 86400000).toISOString(), to: now.toISOString(), time_basis: 'accepted_at' },
      status_counts: { accepted: 0, running: 0, completed: 0, failed: 0, canceled: 0, unknown: 0 }, recent_runs: [] },
    '/api/admin/usage/overview': usage,
    '/api/admin/usage/trends': [{ ...usage, day }],
    '/api/admin/usage/models': [{ ...usage, model: 'test-model' }],
    '/api/admin/usage/users': [{ ...usage, ...person }],
    '/api/admin/usage/prices': [],
    '/api/admin/usage/records': { total: 1, items: [{ ...usage, ...person, scene: 'chat', model: 'test-model',
      created_at: now.toISOString(), id: 'test-call', source: 'personal', success: true,
      input_price: null, output_price: null, cached_price: null }] },
    '/api/admin/accounts/import/preview': { total: 1, valid: 1, invalid: 0, items: [{ ...sample, row: 2, errors: [] }] },
    '/api/admin/accounts/batch-create': [{ ...sample, id: 'test-teacher', initial_password: 'fake-once-only' }],
  }
  const errors = [], creates = [], prices = []
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    if (url.origin !== 'http://127.0.0.1:5189') return route.abort()
    const path = url.pathname
    if (!path.startsWith('/api/')) return route.continue()
    if (!(path in fixtures)) {
      errors.push(path)
      return route.abort()
    }
    if (path.endsWith('/batch-create')) creates.push(req.postDataJSON())
    if (path.endsWith('/prices') && req.method() === 'PUT') {
      const price = req.postDataJSON()
      prices.push(price)
      const saved = { ...price, updated_at: now.toISOString() }
      fixtures[path] = [saved]
      return route.fulfill({ json: saved })
    }
    return route.fulfill({ json: fixtures[path] })
  })
  const button = name => page.getByRole('button', { name: new RegExp(name.split('').join('\\s*') + '$') })
  const nav = page.getByRole('navigation', { name: '管理员后台导航' })
  const open = async (group, label) => {
    const target = nav.getByText(label, { exact: true })
    if (!await target.isVisible()) await nav.getByText(group, { exact: true }).click()
    await target.click()
    await page.getByRole('heading', { level: 1, name: label, exact: true }).waitFor()
  }
  await page.goto('http://127.0.0.1:5189')
  try {
    await open('模型管理', '大语言模型')
    await page.getByText('功能暂未开放').waitFor()
    await button('返回工作台').click()
    await open('模型管理', '价格配置')
    await button('新增单价').click()
    await page.locator('#model').fill('test-model')
    await page.locator('#input_price').fill('2.50')
    await page.locator('#output_price').fill('8')
    await button('保存').click()
    await page.getByText('test-model', { exact: true }).first().waitFor()
    assert.deepEqual(prices, [{ model: 'test-model', input_price: '2.50', output_price: '8', cached_price: null }])
    await open('模型管理', '用量与费用')
    await button('调用明细').click()
    const personal = page.getByRole('row').filter({ hasText: '测试教师' })
    await personal.waitFor()
    await personal.getByText('—', { exact: true }).waitFor()
    await button('返回用量与费用').click()
    await open('用户管理', '批量导入')
    await page.locator('input[type=file]').first().setInputFiles({
      name: 'sample.csv', mimeType: 'text/csv', buffer: Buffer.from('账号,姓名,角色\n0001,测试教师,teacher'),
    })
    await button('开始预检').click()
    await button('确认创建 1 人').click()
    assert.equal(creates.length, 0)
    await page.getByRole('dialog').getByRole('button', { name: '确认创建' }).click()
    await page.getByText(/已创建 1 个/).waitFor()
    assert.deepEqual(creates, [{ items: [sample] }])
    assert.equal(await page.getByText('fake-once-only').count(), 0)
    page.once('dialog', dialog => dialog.accept())
    await nav.getByText('工作台', { exact: true }).click()
    await page.setViewportSize({ width: 375, height: 800 })
    await button('展开导航').click()
    await open('模型管理', '大语言模型')
    await button('返回工作台').waitFor()
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= 375))
    assert.deepEqual(errors, [])
    console.log('PASS 后台生产包占位页、单价写入、用量明细、批量开户确认与窄屏导航')
  } catch (error) {
    console.error(errors)
    throw error
  }
})
