/* global URL, console, window, Event */
/** 实际 React 面板 + 内存请求调度；离线浏览器，不启动后端或访问网络。 */
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { launchBrowser, withResources } from './regression-resources.mjs'
import { build } from 'esbuild'

const stubs = {
  backend: `
    const h = () => window.adminHarness;
    export const updateProfile = async body => ({
      id:'self', account:'fake-admin', role:'admin', identity:'管理员',
      display_name:body.name, email_verified:false, password_change_recommended:true,
    });
    export const mapAuthUser = (user, token) => ({
      userId:user.id, username:user.account, role:user.role, identity:user.identity, token,
      displayName:user.display_name, emailVerified:user.email_verified,
      passwordChangeRecommended:user.password_change_recommended,
    });
    export const listAdminAccounts = (query) => h().list(query);
    export const request = (path, init) => h().accounts(path, init);
    export const fetchPlatformOverview = () => h().overview();
    export const createAdminAccount = body => h().create(body);
    export const resetAdminPassword = (id, password) => h().reset(id, password);
    export const setAdminAccountStatus = (id, status) => h().status(id, status);
    export const updateAdminAccount = async (id, name) => { h().edit = {id, name} };
  `,
  auth: `
    export const validateNewPassword = value => Array.from(value).length < 8 ||
      Array.from(value).length > 64 || new TextEncoder().encode(value).length > 72 ? 'invalid' : undefined;
    export const changePasswordCurrent = (...args) => window.adminHarness.change(...args);
    export const bindEmail = async () => {};
    export const changeEmail = async () => {};
    export const changeUserNo = async () => {};
    export const startEmailChange = async () => {};
    export const unbindEmail = async () => {};
    export const sendEmailCode = async () => {};
    export const getAuthConfig = async () => ({site_key: '', available: false});
    export class ApiError extends Error {}
  `,
  session: `
    export const sessionFetch = async () => { throw new Error('unexpected sessionFetch') };
    export const assertCurrentSession = value => {
      if (value !== window.adminHarness.generation) throw new Error('stale session');
    };
    export const getSessionGeneration = () => window.adminHarness.generation;
    export const onSessionCleared = listener => {
      window.adminHarness.listeners.add(listener);
      return () => window.adminHarness.listeners.delete(listener);
    };
    export const clearSession = () => {
      const h = window.adminHarness; h.cleared++; h.generation++;
      for (const listener of h.listeners) listener();
    };
    export class ApiError extends Error { constructor(message, code, status) { super(message); this.code = code; this.status = status; } }
    export const request = (path, init = {}) => {
      const h = window.adminHarness;
      if (path.startsWith('/api/admin/usage/overview')) {
        return Promise.resolve({calls:0, success_calls:0, failed_calls:0, unknown_token_calls:0,
          input_tokens:null, output_tokens:null, cached_tokens:null, total_tokens:null,
          unpriced_calls:0, cost_cny:null});
      }
      if (path.startsWith('/api/admin/ops/overview')) {
        return Promise.resolve({schema_version:'v2', generated_at:'2026-12-17T00:00:00Z',
          window:{from:'2026-12-16T00:00:00Z', to:'2026-12-17T00:00:00Z', time_basis:'accepted_at'},
          total_runs:0, recent_runs:[],
          status_counts:{accepted:0, running:0, completed:0, failed:0, canceled:0, unknown:0}});
      }
      if (path === '/api/admin/rag-settings') {
        if (init.method !== 'PUT' && h.ragFailure) {
          return Promise.reject(h.ragFailure === 'network' ? new TypeError('Failed to fetch')
            : new ApiError('Not Found', 'SYNTHETIC_ERROR', h.ragFailure));
        }
        return init.method === 'PUT' ? h.saveRag(JSON.parse(init.body)) : Promise.resolve(h.rag);
      }
      throw new Error('unexpected API: ' + path);
    };
  `,
  AuthContext: `export const useAuth = () => ({user: {userId:'self', displayName:'管理员',
    username:'fake-admin', role:'admin', emailVerified:false,
    passwordChangeRecommended:true}, signIn:user => { window.adminHarness.profile = user },
    setAuthNotice:() => {}, logout:async () => {}});`,
}
const bundle = await build({
  stdin: { contents: `import React from 'react'; import {createRoot} from 'react-dom/client';
    import AdminPanel from './src/components/admin/AdminPanel';
    import {ToastProvider} from './src/store/ToastContext';
    import Toast from './src/components/ui/Toast';
    createRoot(document.getElementById('root')).render(<ToastProvider><AdminPanel/><Toast/></ToastProvider>);`,
  resolveDir: fileURLToPath(new URL('.', import.meta.url)), loader: 'jsx' },
  bundle: true, write: false, format: 'iife', jsx: 'automatic',
  define: { 'import.meta.env.DEV': 'false', 'process.env.NODE_ENV': '"production"' },
  plugins: [{ name: 'isolated-admin-dependencies', setup(builder) {
    builder.onResolve({ filter: /\/(backend|auth|session|AuthContext)$/ }, args => {
      if (args.importer.includes('node_modules')) return
      return { path: args.path.split('/').at(-1), namespace: 'admin-fakes' }
    })
    builder.onLoad({ filter: /.*/, namespace: 'admin-fakes' }, args => ({ contents: stubs[args.path] }))
  } }],
})
await withResources(async use => {
const browser = use(await launchBrowser())
const errors = []
function navigation(page) {
  return page.getByRole('navigation', {name:'管理员后台导航'})
}
async function navigate(page, label, group) {
  const nav = navigation(page)
  const target = nav.getByText(label, {exact:true})
  if (group && !await target.isVisible()) await nav.getByText(group, {exact:true}).click()
  await target.click()
}
async function mount(admins = false) {
  const page = await browser.newPage({viewport:{width:1440, height:960}})
  await page.route('**/*', route => route.abort())
  page.on('pageerror', error => errors.push(error.message))
  // 离线 esbuild 入口不经过 Vite 的 Tailwind 插件，补齐桌面导航与顶栏布局。
  await page.setContent(`<style>
    body {margin:0}
    .flex {display:flex} .items-center {align-items:center} .ml-auto {margin-left:auto}
    [class~="md:hidden"] {display:none}
    aside:has(nav[aria-label="管理员后台导航"]) {width:216px;flex-shrink:0}
    nav[aria-label="管理员后台导航"] {padding-top:86px}
  </style><div id="root"></div>`)
  page.setDefaultTimeout(8000)
  await page.evaluate(() => {
    const account = (name, role = 'teacher') => ({
      id:name, account:name, display_name:'姓名-' + name, role, identity:role,
      status:'active', created_at:'2026-12-17T00:00:00Z', password_change_recommended:false,
    })
    window.adminHarness = {
      pending: {}, rejectCreate: false, failLoad: false, lists: 0, cleared: 0, resets: 0, changes: [],
      generation: 0, listeners: new Set(),
      rag: {
        active: {embedding_model:'fake-embedding', embedding_base_url:'https://embedding.example.test/v1',
          embedding_key_configured:true, embedding_key_masked:null, rerank_model:'fake-rerank',
          rerank_base_url:'https://rerank.example.test/v1', rerank_key_configured:true, rerank_key_masked:null},
        pending:null, vector_store:{backend:'chroma', path:'synthetic-vectors', available:true, message:''},
        rebuild:{status:'idle', progress:0, stage:'', error:null}, revision:1,
      },
      saveRag(body) {
        this.ragWrites = (this.ragWrites ?? 0) + 1;
        return new Promise((resolve, reject) => { this.ragSave = {body, resolve, reject} })
      },
      list(query) {
        this.lists++
        if (this.failLoad) return Promise.reject(new Error('synthetic refresh failure'))
        if (query) return new Promise((resolve, reject) => { this.pending[query] = {resolve, reject} })
        return Promise.resolve([account('self', 'admin'), account('teacher1'), account('student1', 'student')])
      },
      async accounts(path, init) {
        const url = new URL(path, 'https://admin.example.test')
        if (url.pathname === '/api/admin/accounts/page' && url.searchParams.get('role') === 'admin') {
          this.lists++
          return {items:[account('self', 'admin')], total:1, page:1, page_size:20}
        }
        if (url.pathname === '/api/admin/accounts/batch-status' && init.method === 'POST') {
          this.batch = JSON.parse(init.body)
          return []
        }
        throw new Error('unexpected account request')
      },
      overview: async () => ({accounts:{admin_active:1}, resources:{}, admin_contact:'',
        task_status_counts:{done:51}, tasks:[], task_total:51, recent_task_limit:50}),
      create() { return this.rejectCreate ? Promise.reject(new Error('synthetic create failure')) : Promise.resolve({}) },
      reset() { this.resets++; return Promise.resolve() },
      status(id, action) { this.statusChange = {id, action}; return Promise.resolve() },
      change(...args) { this.changes.push(args); return Promise.resolve() },
      finish(query, name) { this.pending[query].resolve([account(name)]) },
    }
  })
  await page.addScriptTag({ content: bundle.outputFiles[0].text })
  await navigate(page, admins ? '管理员列表' : '用户列表', '用户管理')
  await page.getByText(admins ? 'self' : 'teacher1', {exact:true}).waitFor()
  assert.equal(await page.getByText(admins ? 'teacher1' : 'self', {exact:true}).count(), 0)
  return page
}
{
  const page = await mount()
  await page.getByLabel('搜索账号').fill('old')
  await page.getByLabel('搜索账号').press('Enter')
  await page.waitForFunction(() => window.adminHarness.pending.old)
  await page.getByLabel('搜索账号').fill('new')
  await page.getByLabel('搜索账号').press('Enter')
  await page.waitForFunction(() => window.adminHarness.pending.new)
  await page.evaluate(() => window.adminHarness.finish('new', 'new-result'))
  await page.getByText('new-result', {exact:true}).waitFor()
  await page.evaluate(() => window.adminHarness.finish('old', 'stale-result'))
  await page.evaluate(() => new Promise(resolve => window.requestAnimationFrame(resolve)))
  assert.equal(await page.getByText('stale-result', {exact:true}).count(), 0)
  assert.equal(await page.getByText('new-result', {exact:true}).count(), 1)
  await navigate(page, '工作台')
  await page.getByText('已持久化批次', {exact:true}).click()
  await page.getByText('全部已保存批次 51', {exact:true}).waitFor()
  assert.ok((await page.locator('body').innerText()).includes('全部已保存批次 51'))
  await page.close()

  const create = await mount()
  await create.getByText('新建账号', {exact:true}).click()
  await create.evaluate(() => { window.adminHarness.rejectCreate = true })
  await create.getByLabel('登录账号', {exact:true}).fill('new-account')
  await create.getByLabel('姓名', {exact:true}).fill('新账号')
  await create.getByLabel('初始密码', {exact:true}).fill('fake-password')
  await create.getByRole('button', {name:'创建账号', exact:true}).click()
  await create.getByText('synthetic create failure', {exact:true}).waitFor()
  assert.equal(await create.getByLabel('登录账号', {exact:true}).inputValue(), 'new-account')
  await create.evaluate(() => { window.adminHarness.rejectCreate = false; window.adminHarness.failLoad = true })
  await create.getByRole('button', {name:'创建账号', exact:true}).click()
  await create.getByText('账号已创建，请提醒用户登录后修改初始密码、按需绑定邮箱', {exact:true}).waitFor()
  await create.getByText('数据刷新失败：synthetic refresh failure', {exact:true}).waitFor()
  await create.getByText('新建账号', {exact:true}).click()
  assert.equal(await create.getByLabel('初始密码', {exact:true}).inputValue(), '')
  await create.close()

  const users = await mount()
  await users.getByRole('row').filter({hasText:'teacher1'}).getByRole('button', {name:/编\s*辑/}).click()
  await users.getByLabel('姓名', {exact:true}).fill('新姓名')
  await users.getByRole('button', {name:'保存修改'}).click()
  await users.waitForFunction(() => window.adminHarness.edit)
  assert.deepEqual(await users.evaluate(() => window.adminHarness.edit), {id:'teacher1', name:'新姓名'})
  for (const [verb, status] of [['禁用', 'disabled'], ['启用', 'active']]) {
    await users.getByRole('checkbox', {name:'选择账号 teacher1'}).check()
    await users.getByRole('checkbox', {name:'选择账号 student1'}).check()
    await users.getByRole('button', {name:'批量' + verb}).click()
    await users.getByRole('button', {name:'确认' + verb}).click()
    await users.waitForFunction(value => window.adminHarness.batch?.status === value, status)
    assert.deepEqual(await users.evaluate(() => window.adminHarness.batch), {
      user_ids:['teacher1', 'student1'], status,
    })
    await users.getByText('清空选择', {exact:true}).waitFor({state:'hidden'})
  }
  await users.close()

  for (const action of ['重置密码', '禁用']) {
    const self = await mount(true)
    const before = await self.evaluate(() => window.adminHarness.lists)
    await self.getByRole('row').filter({hasText:'self'}).getByRole('button',
      {name:action === '禁用' ? /禁\s*用/ : '重置密码'}).click()
    if (action === '重置密码') {
      await self.getByLabel('新密码', {exact:true}).fill('fake-password')
      await self.getByRole('button', {name:'确认重置'}).click()
    } else {
      await self.getByRole('button', {name:'确认禁用'}).click()
    }
    await self.getByRole('heading', {name:'操作已完成'}).waitFor()
    assert.equal(await self.evaluate(() => window.adminHarness.lists), before)
    if (action === '重置密码') assert.equal(await self.evaluate(() => window.adminHarness.resets), 1)
    else assert.deepEqual(await self.evaluate(() => window.adminHarness.statusChange), {id:'self', action:'disable'})
    await self.getByRole('button', {name:'返回登录'}).click()
    assert.equal(await self.evaluate(() => window.adminHarness.cleared), 1)
    await self.close()
  }

  const own = await mount()
  await navigate(own, '个人中心')
  await own.getByText('你正在使用初始或管理员重置的密码，建议修改。此提醒不影响其他功能。', {exact:true}).waitFor()
  await own.getByLabel('我的当前密码', {exact:true}).fill('fake-old-password')
  await own.getByLabel('我的新密码', {exact:true}).fill('fake-new-password')
  await own.getByLabel('确认我的新密码', {exact:true}).fill('fake-new-password')
  await own.getByRole('button', {name:'验证当前密码并修改'}).click()
  await own.waitForFunction(() => window.adminHarness.changes.length === 1)
  assert.deepEqual(await own.evaluate(() => window.adminHarness.changes[0]), [
    'fake-old-password', 'fake-new-password', 'fake-new-password',
  ])
  assert.equal(await own.evaluate(() => window.adminHarness.resets), 0)
  await own.close()

  const rag = await mount()
  const nav = rag.getByRole('navigation', {name:'管理员后台导航'})
  await navigate(rag, '嵌入模型', '模型管理')
  await rag.locator('#embedding-model').fill('draft-embedding')
  const leave = nav.getByRole('menuitem', {name:'工作台', exact:true})
  let dialog = rag.waitForEvent('dialog')
  let click = leave.click()
  await (await dialog).dismiss()
  await click
  assert.equal(await rag.locator('#embedding-model').inputValue(), 'draft-embedding')
  assert.equal(await rag.evaluate(() => !window.dispatchEvent(new Event('beforeunload', {cancelable:true}))), true)
  dialog = rag.waitForEvent('dialog')
  click = leave.click()
  await (await dialog).accept()
  await click
  await navigate(rag, '嵌入模型', '模型管理')
  await rag.locator('#embedding-model').waitFor()
  assert.equal(await rag.locator('#embedding-model').inputValue(), 'fake-embedding')
  await navigate(rag, '重排模型', '模型管理')
  await rag.locator('#rerank-model').fill('updated-rerank')
  await rag.getByRole('button', {name:'保存配置', exact:true}).click()
  await rag.waitForFunction(() => Boolean(window.adminHarness.ragSave))
  assert.equal(await leave.isDisabled(), true)
  await rag.getByRole('button', {name:'管理员菜单'}).click()
  const logout = rag.getByRole('menuitem', {name:'退出登录', exact:true})
  await logout.waitFor()
  assert.equal(await logout.isDisabled(), true)
  await rag.keyboard.press('Escape')
  assert.equal(await rag.evaluate(() => !window.dispatchEvent(new Event('beforeunload', {cancelable:true}))), true)
  await rag.evaluate(() => {
    const h = window.adminHarness;
    h.rag = {...h.rag, active:{...h.rag.active, rerank_model:h.ragSave.body.rerank_model}, revision:2};
    h.ragSave.resolve(h.rag);
  })
  await rag.getByRole('status').filter({hasText:'配置已保存，将用于后续请求'}).waitFor()
  assert.equal(await leave.isEnabled(), true)
  assert.equal(await rag.evaluate(() => !window.dispatchEvent(new Event('beforeunload', {cancelable:true}))), false)
  await leave.click()
  await rag.close()
  for (const [failure, message] of [
    [404, '当前后端未提供模型与检索接口'],
    [503, '后端或数据服务暂不可用'],
    ['network', '无法连接后端'],
  ]) {
    const failed = await mount()
    await failed.evaluate(value => { window.adminHarness.ragFailure = value }, failure)
    await navigate(failed, '嵌入模型', '模型管理')
    await failed.getByRole('alert').filter({hasText:message}).waitFor()
    await failed.evaluate(() => { window.adminHarness.ragFailure = null })
    await failed.getByRole('button', {name:'刷新状态', exact:true}).click()
    await failed.locator('#embedding-model').waitFor()
    assert.equal(await failed.locator('#embedding-model').inputValue(), 'fake-embedding')
    await failed.close()
  }
  console.log('PASS: admin RAG distinguishes old-backend 404, service failure and network loss; refresh recovers')
  assert.deepEqual(errors, [])
  console.log('PASS: latest search, persistent totals, real Toast feedback, self revocation, own-password reminder, dirty navigation and saving guards')
}

})
