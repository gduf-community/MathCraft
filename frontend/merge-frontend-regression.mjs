/* global URL, console, process, window, document, File, Response, AbortSignal, DataTransfer, DragEvent, ClipboardEvent */
/** 主线整合风险回归：真实 React/题库适配层，内存假服务，浏览器所有网络均阻断。 */
import assert from 'node:assert/strict'
import { runChatHistoryCases } from './merge-session-cases.mjs'
import { runDataAgentCases } from './merge-data-cases.mjs'
import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { launchBrowser, withResources } from './regression-resources.mjs'
import { build } from 'esbuild'

const backend = await readFile(new URL('./src/api/backend.ts', import.meta.url), 'utf8')
const exports = [...backend.matchAll(/export (async )?function (\w+)/g)]
const stubs = {
  backend: `export {ApiError, request, setApiToken} from './session';\n` + exports.map(([, asyncKeyword, name]) => `export const ${name} = ${asyncKeyword ?? ''}(...args) => window.mergeHarness.backend.${name}(...args);`).join('\n'),
  session: `
    export class ApiError extends Error {
      constructor(message, code = 'REQUEST_FAILED', status = 0) { super(message); this.code = code; this.status = status; }
    }
    export const request = (...args) => window.mergeHarness.backend.request(...args);
    export const authenticatedOperation = action => action('synthetic-access');
    export const setApiToken = token => { window.mergeHarness.token = token; };
    export const sessionFetch = (...args) => window.mergeHarness.sessionFetch(...args);
    export const getSessionGeneration = () => window.mergeHarness.generation;
    export const onSessionCleared = listener => {
      window.mergeHarness.listeners.add(listener);
      return () => window.mergeHarness.listeners.delete(listener);
    };
    export const assertCurrentSession = started => {
      if (started !== getSessionGeneration()) throw new ApiError('synthetic session ended', 'SESSION_ENDED', 401);
    };
  `,
  AuthContext: `export const useAuth = () => ({user: window.mergeHarness.user, logout: async () => {}});`,
}
const bundle = await build({
  stdin: { contents: `
    import React, {useEffect} from 'react';
    import {createRoot} from 'react-dom/client';
    import {AppProvider, useApp} from './src/store/AppContext';
    import {ApiError} from './src/api/backend';
    import {ToastProvider} from './src/store/ToastContext';
    import Toast from './src/components/ui/Toast';
    import {ApiConfigCard} from './src/components/tabs/ProfileTab/ApiConfigCard';
    import BankCreateModal from './src/components/tabs/BankTab/BankCreateModal';
    import BankEditModal from './src/components/tabs/BankTab/BankEditModal';
    import BankViewModal from './src/components/tabs/BankTab/BankViewModal';
    import TopBar from './src/components/layout/TopBar';
    import ChatInput from './src/components/tabs/GenerateTab/ChatInput';
    import GenerateTab from './src/components/tabs/GenerateTab';
    import {confirmChat, downloadChatAttachment, readChatConfirmation, sendChatMessage} from './src/api/backend.ts';
    window.mergeChatTransport = {confirmChat, downloadChatAttachment, readChatConfirmation, sendChatMessage};
    import TabBar from './src/components/layout/TabBar';
    import HistorySidebar from './src/components/layout/HistorySidebar';
    import RecordsTab from './src/components/tabs/RecordsTab';
    import PreviewTab from './src/components/tabs/PreviewTab';
    function Harness() {
      const app = useApp(), h = window.mergeHarness;
      useEffect(() => { window.mergeApp = app; }, [app]);
      const callbacks = {onClose: () => h.closed++, onChanged: deletedId => {
        h.changed++;
        h.changedDocumentIds.push(deletedId ?? null);
        // 与 BankTab 的实际父回调保持顺序：先精确失效，再异步刷新。
        if (deletedId) app.invalidateDocument(h.bank.id, deletedId);
        void app.refreshKbs().then(() => { h.changeRefreshesFinished++; });
      }};
      return <>
        <TopBar/>
        <TabBar/>
        {h.mode === 'history' && <HistorySidebar/>}
        {h.mode === 'settings' && <ApiConfigCard/>}
        {h.mode === 'create' && <BankCreateModal {...callbacks}/>}
        {h.mode === 'edit' && <BankEditModal bank={h.bank} {...callbacks}/>}
        {h.mode === 'view' && <BankViewModal bank={h.bank} {...callbacks}/>}
        {h.mode === 'records' && <RecordsTab/>}
        {h.mode === 'preview-delete' && <PreviewTab/>}
        {h.mode === 'revision' || h.mode === 'attachments' ? <GenerateTab/> : <ChatInput/>}
        <output data-testid="kbs">{JSON.stringify(app.kbs)}</output>
        <output data-testid="selection">{JSON.stringify({bank:app.selectedKbId, document:app.selectedDocId})}</output>
        <output data-testid="docs">{JSON.stringify(app.docs)}</output>
        <output data-testid="messages">{JSON.stringify(app.messages)}</output>
      </>;
    }
    const root = createRoot(document.getElementById('root'));
    window.mergeApiError = ApiError;
    window.unmountMerge = () => root.unmount();
    window.remountMerge = () => root.render(<ToastProvider key={window.mergeHarness.generation}><AppProvider><Harness/></AppProvider><Toast/></ToastProvider>);
    window.remountMerge();
  `, resolveDir: fileURLToPath(new URL('.', import.meta.url)), loader: 'jsx' },
  bundle: true, write: false, format: 'iife', jsx: 'automatic', define: {'import.meta.env': '{}'},
  plugins: [{ name: 'synthetic-merge-boundaries', setup(builder) {
    builder.onResolve({ filter: /\/(backend|session|AuthContext)$/ }, args => ({
      path: args.path.split('/').at(-1), namespace: 'merge-fakes',
    }))
    builder.onLoad({ filter: /.*/, namespace: 'merge-fakes' }, args => ({ contents: stubs[args.path] }))
  } }],
})
await withResources(async use => {
const browser = use(await launchBrowser())
const errors = []
const failures = []
let passed = 0
function pass(message) { passed++; console.log('PASS:', message) }
async function mount(mode, role = 'teacher', memberRole = 'creator', format = 'TXT', documentStatus = 'parsing') {
  const page = await browser.newPage()
  page.setDefaultTimeout(15000)
  await page.route('**/*', route => route.abort())
  page.on('pageerror', error => { errors.push(error.message); console.error('BROWSER:', error.message) })
  await page.route('http://localhost/', route => route.fulfill({
    contentType:'text/html', body:'<div id="root"></div><script src="/harness.js"></script>',
  }))
  await page.route('http://localhost/harness.js', route => route.fulfill({
    contentType:'text/javascript; charset=utf-8', body:bundle.outputFiles[0].text,
  }))
  await page.addInitScript(({ mode, role, memberRole, format, documentStatus }) => {
    const h = window.mergeHarness = { mode, generation: 0, closed: 0, changed: 0,
      changedDocumentIds: [], changeRefreshesFinished: 0,
      calls: [], timers: new Map(), timerId: 0, listeners:new Set(),
      user: {userId:'A', username:'fake-A', displayName:'合成用户', role, emailVerified:false},
      notifications: [], held: {}, pending: {}, documents: {}, preview: '# 远端文档预览\n\n**原样文本** $x$',
    }
    window.setInterval = (action, delay) => { const id = ++h.timerId; h.timers.set(id, {action, delay}); return id }
    window.clearInterval = id => h.timers.delete(id)
    h.tick = delay => { for (const timer of [...h.timers.values()]) if (timer.delay === delay) timer.action() }
    h.doc = id => ({id:'doc-' + id, bank_id:id, name:id + '.txt', format:'TXT', size_bytes:12,
      status:'ready', progress:100, is_scanned:false, chunk_count:1, created_at:'2026-11-10',
      original_status:'ready', simplified_status:'ready'})
    h.sessionFetch = async (path, init) => {
      h.calls.push({name:'sessionFetch', args:[path, init]})
      init?.signal?.throwIfAborted()
      return new Response(h.pdfBody ?? '%PDF-1.4\n%%EOF', {status:h.pdfStatus ?? 200,
        headers:{'Content-Type':h.pdfType ?? 'application/pdf'}})
    }
    h.invalidate = () => { h.generation++; for (const listener of [...h.listeners]) listener() }
    h.chatReply = (patch = {}) => ({
      reply:'当前对话结果', questions:[], done:false, batch_id:null, slot_state:{},
      kind:'reply', mode:'generate', mode_changed:false, suggested_template:null, confirm:null,
      ...patch,
    })
    h.favoriteRows = mode === 'records' ? [{id:'fav-old', stem:'旧收藏'}] : []
    h.paperRows = mode === 'records' ? [{id:'paper-old', name:'旧试卷', createdAt:'2026-11-11',
      questionCount:0, totalScore:0, spaces:[], published:false, questions:[], modulesOrder:[],
      savedToRecords:true, answered:false}] : []
    h.apiBank = {id:'bank-A', status:'active', stage:null, error_message:null,
      name:'合成题库', code:'fake-code', creator:{id:'A', display_name:'合成用户'},
      member_count:1, capacity:100, source:'owned', quitted:false, my_role:memberRole,
      can_upload_document:memberRole !== 'readonly', can_download_document:true,
      can_delete_document:memberRole !== 'readonly', can_manage_members:memberRole === 'creator',
      can_edit_bank:memberRole === 'creator', can_transfer_bank:false, can_delete_bank:memberRole === 'creator'}
    h.bank = {id:'bank-A', status:'active', stage:null, errorMessage:null,
      name:'合成题库', code:'fake-code', creator:'合成用户',
      memberCount:1, capacity:100, source:'owned', myRole:memberRole,
      canUpload:memberRole !== 'readonly', canDownload:true, canDeleteDoc:memberRole !== 'readonly',
      canManageMembers:memberRole === 'creator', canEdit:memberRole === 'creator', canDelete:memberRole === 'creator',
      docs:[{id:'doc-bank-A', name:'bank-A.' + format.toLowerCase(), format, size:'12 B', status:documentStatus, stage:'正在解析', progress:25}],
      members:[{id:'member-A', userId:'A', name:'合成用户', role:memberRole, isMe:true, isCreator:memberRole === 'creator'}]}
    const defaults = {
      listChatSessions: () => h.sessions ?? [],
      getChatSession: id => ({session_id:id, mode:'generate', messages:[]}), listQuestions: () => ({items:[], total:0}),
      listBanks: () => h.banks ?? [h.apiBank], latestBatch: () => ({batch_id:null, questions:[]}),
      getModelSettings: () => ({deepseek_model:'fake-deepseek', deepseek_key_configured:true,
        deepseek_base_url:'https://previous.example.test/v1',
        deepseek_key_masked:'sk-****kOJl', mineru_token_configured:false, mineru_token_masked:null,
        mineru_limits:{max_file_mb:100, max_pages:200}, embedding_model:'fake-embedding', rerank_model:'fake-rerank'}),
      saveModelSettings: () => {},
      testDeepSeek: () => {}, testMinerU: () => {},
      listFavoriteGroups: () => [], listFavorites: () => h.favoriteRows,
      listPapers: () => h.paperRows, listSpaces: () => [],
      getPaperApi: id => h.paperRows.find(paper => paper.id === id), mapPaper: paper => paper,
      listNotifications: () => ({items:h.notifications, unread_count:h.notifications.length}),
      listDocuments: id => h.documents[id] ?? [h.doc(id)], listBankMembers: () => [],
      getDocument: (bankId, docId) => h.documents[bankId]?.find(doc => doc.id === docId)
        ?? {...h.doc(bankId), id:docId, name:h.uploadName ?? 'same.txt'},
      deleteDocument: (bankId, docId) => {
        h.documents[bankId] = (h.documents[bankId] ?? [h.doc(bankId)]).filter(doc => doc.id !== docId)
      },
      mapBankToKnowledgeBase: bank => ({id:bank.id, name:bank.name}),
      mapDocument: doc => ({id:doc.id, kbId:doc.bank_id, name:doc.name,
        status:doc.status, stage:doc.stage, progress:doc.progress, api:doc,
        sourceAvailability:{original:doc.original_status === 'ready', simplified:doc.simplified_status === 'ready',
          originalError:doc.original_error, simplifiedError:doc.simplified_error}}),
      mapQuestion: question => question, formatFileSize: bytes => bytes + ' B',
      mapQuestionRevision: revision => ({version:revision.version, hasDraft:revision.has_draft, question:revision.question}),
      fetchDocumentText: () => { if (h.previewError) throw new Error(h.previewError); return h.preview },
      downloadDocument: () => {}, openPdfDocument: () => {}, viewDocument: () => {},
      createBankWithDocument: () => ({bank:h.apiBank, document:{name:'synthetic.txt', eta_minutes:1}}),
      uploadDocument: () => ({document_id:'doc-new', status:'uploaded', stage:'queued', progress:0}),
      getBank: () => h.apiBank, createBank: () => h.apiBank,
      createChatSession: body => ({session_id:'session-A', mode:body.mode ?? 'generate',
        bank_id:body.bank_id ?? null, document_id:body.document_id ?? null}),
      sendChatMessage: (...args) => h.chatReply({mode:args[5]}),
      confirmChat: () => ({reply:'操作已确认', done:true}),
      deleteChatSession: () => {}, batchDeleteQuestions: () => {},
      getChatProgress: () => ({active:true, percent:20, stage:'合成进度'}),
      cancelChat: () => ({status:'canceled', execution_finished:true, batch_id:null, result:null}),
      clearUrgeBadge: () => {}, markNotificationsRead: () => {},
    }
    h.backend = new Proxy({}, {get: (target, name) => (...args) => {
      h.calls.push({name, args})
      if (h.held[name]) return new Promise((resolve, reject) => {
        ;(h.pending[name] ??= []).push({args, resolve, reject})
      })
      if (name in target) return target[name](...args)
      if (!(name in defaults)) throw new Error('unexpected API: ' + String(name))
      return defaults[name](...args)
    }})
    h.finish = (name, value, bankId) => {
      const index = bankId === undefined ? 0 : h.pending[name].findIndex(item => item.args[0] === bankId)
      if (index < 0) throw new Error('No pending ' + name + ' for ' + bankId)
      h.pending[name].splice(index, 1)[0].resolve(value)
    }
  }, {mode, role, memberRole, format, documentStatus})
  await page.goto('http://localhost/')
  await page.waitForFunction(() => window.mergeApp && window.mergeHarness.calls.some(call => call.name === 'listSpaces'))
  return page
}
async function attachFiles(page) {
  await page.locator('input[type=file]:not([aria-label="选择对话附件"])').setInputFiles({name:'one.txt', mimeType:'text/plain', buffer:Buffer.from('synthetic document')})
  // 原组件一次选择一个文件，使用两次选择验证后台队列。
  await page.locator('input[type=file]:not([aria-label="选择对话附件"])').setInputFiles({name:'two.txt', mimeType:'text/plain', buffer:Buffer.from('synthetic document')})
}
const caseFilter = process.argv.find(arg => arg.startsWith('--case='))?.slice('--case='.length)
async function providerCase(name, run, mode = 'context') {
  if (caseFilter && !name.includes(caseFilter)) return
  const page = await mount(mode)
  try { await run(page); pass(name) }
  catch (error) { failures.push({name, message:error.message}); console.error('FAIL:', name, '\n ', error.message) }
  finally { await page.close() }
}
async function selectBank(page, id = 'bank-A') {
  await page.evaluate(id => window.mergeApp.selectKb(id), id)
  await page.waitForFunction(id => window.mergeApp.selectedKbId === id && window.mergeApp.docs[0]?.kbId === id, id)
}
async function settleRender(page) {
  // 等 React 提交已完成请求的状态，避免在旧状态尚未提交时误判隔离成功。
  await page.evaluate(() => new Promise(resolve => window.requestAnimationFrame(() => window.requestAnimationFrame(resolve))))
}
async function prepareConfirmation(page, entity, action = 'delete') {
  await selectBank(page)
  await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
  await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
  await page.evaluate(async ({entity, action}) => {
    const h = window.mergeHarness
    h.backend.sendChatMessage = () => h.chatReply({mode:'data', confirm:{
      id:'cache-confirm', action, entity, entity_label:entity === 'papers' ? '试卷' : '收藏',
      affected:1, samples:['合成记录'], explanation:'合成确认',
    }})
    await window.mergeApp.sendChat('管理个人记录', [], {mode:'data'})
  }, {entity, action})
  await page.waitForFunction(() => window.mergeApp.pendingConfirm?.id === 'cache-confirm')
}
{
  for (const mode of ['generate', 'creative', 'qa']) {
    await providerCase('attachment source standalone ' + mode, async page => {
      if (mode === 'creative') await selectBank(page)
      await page.evaluate(async mode => {
        const h = window.mergeHarness
        window.mergeApp.setMode(mode)
        await window.mergeApp.sendChat('没有来源')
        h.backend.sendChatMessage = (id, text, context, signal, files) => h.chatReply({mode,
          user_message:{id:files.length ? 'file' : 'follow', role:'user', text,
            attachments:files.map(file => ({id:'a', filename:file.name, kind:'document'}))},
          ...(mode !== 'qa' && files.length ? {batch_id:'own', questions:[{id:'own-q'}]} : {}),
        })
      }, mode)
      await page.getByLabel('选择对话附件').setInputFiles({name:'source.md', mimeType:'text/markdown', buffer:Buffer.from('x')})
      await page.getByRole('button', {name:'发送', exact:true}).click()
      await page.waitForFunction(() => window.mergeApp.messages.some(m => m.id === 'file') && !window.mergeApp.botThinking)
      await page.evaluate(() => window.mergeApp.sendChat('继续使用上一份附件'))
      const calls = await page.evaluate(() => window.mergeHarness.calls.flatMap(({name,args}) => {
        if (name === 'createChatSession') return [args[0]]
        if (name === 'sendChatMessage') return [[args[0],args[1],args[2].map(q => q.id),args[4].length]]
        return []
      }))
      assert.deepEqual(calls, [{mode,source:'attachment'}, ['session-A','',[],1],
        ['session-A','继续使用上一份附件',mode === 'qa' ? [] : ['own-q'],0]])
    }, 'attachments')
  }

  await providerCase('mixed file selection, drop and paste share a draft and send original multipart files in order', async page => {
    const input = page.getByLabel('选择对话附件')
    await input.setInputFiles({name:'notes.md', mimeType:'text/markdown', buffer:Buffer.from('# Synthetic notes')})
    await page.evaluate(() => {
      const drop = new DataTransfer()
      drop.items.add(new File(['word'], 'example.docx'))
      const textbox = document.querySelector('textarea')
      textbox.dispatchEvent(new DragEvent('drop', {bubbles:true, cancelable:true, dataTransfer:drop}))
      const paste = new DataTransfer()
      paste.items.add(new File(['png'], 'paste.png', {type:'image/png'}))
      textbox.dispatchEvent(new ClipboardEvent('paste', {bubbles:true, cancelable:true, clipboardData:paste}))
    })
    await input.setInputFiles([
      {name:'scan.pdf', mimeType:'application/pdf', buffer:Buffer.from('pdf')},
      {name:'extra.md', mimeType:'text/markdown', buffer:Buffer.from('overflow')},
    ])
    const drafts = page.getByRole('list', {name:'待发送附件'})
    assert.deepEqual(await drafts.getByRole('listitem').allTextContents(), ['notes.md', 'example.docx', 'paste.png', 'scan.pdf'])
    await page.getByRole('alert').filter({hasText:'「extra.md」每条消息最多添加 4 个附件'}).waitFor()
    await drafts.getByRole('button', {name:'移除附件 example.docx'}).click()
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.backend.sendChatMessage = window.mergeChatTransport.sendChatMessage
      h.backend.request = async (path, options) => {
        const form = options.body
        h.sent = {path, headers:options.headers, payload:JSON.parse(form.get('payload')),
          files:await Promise.all(form.getAll('files').map(async file => [file.name, await file.text()]))}
        h.saved = {id:'committed', role:'user', text:h.sent.payload.message, attachments:form.getAll('files').map((file, index) => ({
          id:String(index), filename:file.name, kind:file.type.startsWith('image/') ? 'image' : 'document',
          mime_type:file.type, size_bytes:file.size, truncated:index === 0,
          download_url:'/api/chat/sessions/session-A/attachments/' + index,
        }))}
        return h.chatReply({user_message:h.saved})
      }
      h.backend.getChatSession = () => ({mode:'generate', messages:[h.saved]})
      h.backend.downloadChatAttachment = window.mergeChatTransport.downloadChatAttachment
      h.pdfBody = '# Synthetic notes'
    })
    await page.getByRole('button', {name:'发送', exact:true}).click()
    await page.getByRole('button', {name:'下载附件 notes.md，提取内容已截断'}).waitFor()
    assert.equal(await drafts.count(), 0)
    const sent = await page.evaluate(() => window.mergeHarness.sent)
    assert.equal(sent.path, '/api/chat/sessions/session-A/messages')
    assert.equal(sent.headers, undefined)
    assert.match(sent.payload.request_id, /^[0-9a-f-]{36}$/)
    assert.equal(sent.payload.message, '')
    assert.equal(Object.hasOwn(sent.payload, 'source_mode'), false)
    assert.deepEqual(sent.files, [['notes.md', '# Synthetic notes'], ['paste.png', 'png'], ['scan.pdf', 'pdf']])
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.some(call => call.name === 'uploadDocument')), false)
    await page.evaluate(() => window.mergeApp.openSession({
      id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'合成历史',
    }))
    const download = page.waitForEvent('download')
    await page.getByRole('button', {name:'下载附件 notes.md，提取内容已截断'}).click()
    const downloaded = await download
    assert.equal(downloaded.suggestedFilename(), 'notes.md')
    assert.equal(await readFile(await downloaded.path(), 'utf8'), '# Synthetic notes')
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.find(call => call.name === 'sessionFetch').args[0]),
      '/api/chat/sessions/session-A/attachments/0')
  }, 'attachments')

  await providerCase('natural language generation preserves constraints without source overrides and keeps three modes', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.documents['bank-A'] = [{...h.doc('bank-A'), simplified_status:'unavailable'}]
      h.backend.sendChatMessage = window.mergeChatTransport.sendChatMessage
      h.payloads = []
      h.backend.request = (_path, options) => {
        const payload = JSON.parse(options.body)
        h.payloads.push(payload)
        return h.chatReply({reply:`已收到 ${payload.message}`})
      }
    })
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    const modes = page.getByRole('group', {name:'对话模式'})
    assert.deepEqual(await modes.getByRole('button').allTextContents(), ['出题模式', '知识答疑', '数据管理'])
    await modes.getByRole('button', {name:'出题模式'}).click()
    assert.equal(await page.getByLabel('出题意图').count(), 0)
    for (const text of [
      '你好', '第一章，两道原题', '调整例一的数据',
      '换成测量场景', '两道中等单选和一道高难计算', '再来一道变式',
    ]) {
      await page.getByRole('textbox', {name:'出题消息'}).fill(text)
      await page.getByRole('button', {name:'发送', exact:true}).click()
      await page.getByText(`已收到 ${text}`, {exact:true}).waitFor()
      const payload = await page.evaluate(() => window.mergeHarness.payloads.at(-1))
      assert.equal(payload.mode, 'generate')
      assert.equal(payload.message, text)
      assert.equal(Object.hasOwn(payload, 'source_mode'), false)
      assert.equal(Object.hasOwn(payload, 'source_clarification_id'), false)
    }
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'createChatSession').length), 1)
  }, 'attachments')

  await providerCase('legacy source clarification keeps history readable and resumes with natural language', async page => {
    const pending = { id: '28d51f25-9d98-4ff0-9bf5-13b5a3c1c4f7', choices: ['original', 'variant_context'] }
    await page.evaluate(pendingSource => {
      const h = window.mergeHarness
      const history = [
        {id:'conflict-user', role:'user', text:'两道中等导数计算题，换背景'},
        {id:'conflict-reply', role:'assistant', text:'取材要求有冲突，请选择。'},
      ]
      h.getSession = {mode:'generate', bank_id:'bank-A', document_id:'doc-bank-A',
        messages:history, pending_source_clarification:pendingSource}
      h.backend.getChatSession = () => h.getSession
      h.backend.sendChatMessage = window.mergeChatTransport.sendChatMessage
      h.backend.request = (_url, init) => {
        const payload = JSON.parse(init.body)
        h.choice = payload
        const answer = {id:'choice-user', role:'user', text:payload.message}
        return h.chatReply({reply:'已确认取材方式', user_message:answer, pending_source_clarification:null})
      }
    }, pending)
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.openSession({id:'session-A', title:'历史', bankId:'bank-A', docId:'doc-bank-A'}))
    await page.getByText('取材要求有冲突，请选择。', {exact:true}).waitFor()
    const send = page.getByRole('button', {name:'发送', exact:true})
    assert.equal(await page.getByRole('button', {name:'重新生成'}).count(), 1)
    assert.equal(await page.getByLabel('出题意图').count(), 0)
    assert.equal(await send.isEnabled(), false)
    await page.getByRole('textbox', {name:'出题消息'}).fill('第二章，两道中等计算题，只取教材原题')
    assert.equal(await send.isEnabled(), true)
    await send.click()
    await page.getByText('已确认取材方式', {exact:true}).waitFor()
    const payload = await page.evaluate(() => window.mergeHarness.choice)
    assert.equal(Object.hasOwn(payload, 'source_clarification_id'), false)
    assert.equal(Object.hasOwn(payload, 'source_mode'), false)
    assert.equal(payload.message, '第二章，两道中等计算题，只取教材原题')
    assert.match(payload.request_id, /^[0-9a-f-]{36}$/)
    await page.getByText('第二章，两道中等计算题，只取教材原题', {exact:true}).waitFor()
  }, 'attachments')

  await providerCase('natural language original request works during reparse and shortage actions follow the server message', async page => {
    const shortage = {scope:'第一章', groups:[], choices:['original_only', 'fill_with_variants']}
    await page.evaluate(shortage => {
      const h = window.mergeHarness
      h.documents['bank-A'] = [{...h.doc('bank-A'), status:'parsing', simplified_status:'unavailable',
        simplified_error:'合成简化稿不可用原因'}]
      h.backend.sendChatMessage = (_session, message) => message === '申请原题'
        ? h.chatReply({reply:'合成实时缺额', assistant_message_id:'live-shortage', original_shortage:shortage})
        : h.chatReply({reply:'合成交付完成', assistant_message_id:'confirmed'})
    }, shortage)
    await selectBank(page)
    await page.getByRole('button', {name:'题库选择'}).click()
    await page.getByRole('button', {name:/bank-A[.]txt/}).click()
    const send = page.getByRole('button', {name:'发送', exact:true})
    await page.getByRole('textbox', {name:'出题消息'}).fill('申请原题')
    assert.equal(await send.isEnabled(), true)
    await send.click()
    const confirm = page.getByRole('button', {name:'仅使用可用原题'})
    await confirm.waitFor()
    assert.equal(await page.evaluate(() => window.mergeApp.pendingOriginalShortageMessageId), 'live-shortage')
    assert.equal(await page.evaluate(() => Object.hasOwn(window.mergeHarness.calls.find(call => call.name === 'sendChatMessage').args[8], 'sourceMode')), false)
    await page.evaluate(async shortage => {
      const h = window.mergeHarness
      h.backend.getChatSession = () => ({
        mode:'generate', bank_id:'bank-A', document_id:'doc-bank-A',
        pending_original_shortage_message_id:'pending-shortage',
        messages:[
          {id:'old-shortage', role:'assistant', text:'合成旧缺额', original_shortage:{...shortage, scope:'旧范围'}},
          {id:'pending-shortage', role:'assistant', text:'合成待确认缺额', original_shortage:shortage},
          {id:'later-reply', role:'assistant', text:'合成稍后回复'},
        ],
      })
      await window.mergeApp.openSession({id:'session-A', title:'历史', bankId:'bank-A', docId:'doc-bank-A'})
    }, shortage)
    await page.getByText('范围：旧范围').waitFor()
    await page.getByText('合成稍后回复', {exact:true}).waitFor()
    assert.equal(await confirm.count(), 1)
    await page.evaluate(shortage => {
      const h = window.mergeHarness
      const detail = h.backend.getChatSession()
      h.backend.getChatSession = () => ({...detail, pending_original_shortage_message_id:'latest-shortage',
        messages:[...detail.messages, {id:'latest-shortage', role:'assistant', text:'另一标签页的新卡片', original_shortage:shortage}]})
      h.backend.sendChatMessage = window.mergeChatTransport.sendChatMessage
      h.payloads = []
      h.backend.request = (_path, options) => {
        const payload = JSON.parse(options.body)
        h.payloads.push(payload)
        if (h.payloads.length === 1) throw new window.mergeApiError('缺额卡片已更新', 'CHAT_ORIGINAL_SHORTAGE_STALE', 409)
        return h.chatReply({reply:'合成交付完成', assistant_message_id:'confirmed',
          user_message:{id:'confirmation-user', role:'user', text:'只交付可用原题'}})
      }
    }, shortage)
    await confirm.click()
    await page.getByText('另一标签页的新卡片', {exact:true}).waitFor()
    assert.equal(await confirm.count(), 1)
    await confirm.click()
    await page.getByText('合成交付完成', {exact:true}).waitFor()
    assert.equal(await confirm.count(), 0)
    const payloads = await page.evaluate(() => window.mergeHarness.payloads)
    assert.deepEqual(payloads.map(payload => payload.original_shortage_confirmation), [
      {message_id:'pending-shortage', choice:'original_only'},
      {message_id:'latest-shortage', choice:'original_only'},
    ])
    assert.ok(payloads.every(payload => payload.message === '' && !Object.hasOwn(payload, 'source_mode')))
    assert.notEqual(payloads[0].request_id, payloads[1].request_id)
  }, 'attachments')

  await providerCase('draft isolation while history loads protects document and session inputs', async page => {
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    const textbox = page.getByRole('textbox', {name:'出题消息'})
    const file = page.getByLabel('选择对话附件')
    const session = {id:'history-B', bankId:'bank-A', docId:'doc-bank-A', title:'B'}
    await textbox.fill('文档原草稿')
    await file.setInputFiles({name:'document.md', mimeType:'text/markdown', buffer:Buffer.from('doc')})
    await page.evaluate(target => window.mergeApp.openSession(target), session)
    await textbox.fill('会话原草稿')
    await file.setInputFiles({name:'session.md', mimeType:'text/markdown', buffer:Buffer.from('session')})
    await page.getByRole('button', {name:'新建对话'}).click()
    await page.evaluate(target => {
      window.mergeHarness.held.getChatSession = true
      void window.mergeApp.openSession(target)
    }, session)
    await page.waitForFunction(() => window.mergeHarness.pending.getChatSession?.length === 1)
    await textbox.fill('加载中输入')
    await page.getByRole('button', {name:'移除附件 session.md'}).click()
    await page.evaluate(() => window.mergeHarness.finish('getChatSession', {
      mode:'generate', messages:[], bank_id:'bank-A', document_id:'doc-bank-A',
    }))
    await page.waitForFunction(() => !window.mergeApp.sessionLoading)
    assert.equal(await textbox.inputValue(), '会话原草稿')
    assert.equal(await page.getByRole('button', {name:'移除附件 session.md'}).count(), 1)
    await page.getByRole('button', {name:'新建对话'}).click()
    assert.equal(await textbox.inputValue(), '文档原草稿')
    assert.equal(await page.getByRole('button', {name:'移除附件 document.md'}).count(), 1)
  }, 'attachments')

  await providerCase('draft isolation during history edit sends only the edited text then restores the original files', async page => {
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.backend.getChatSession = () => ({mode:'generate', messages:[
        {id:'prior', role:'user', text:'历史纯文本', attachments:[]},
        {id:'reply', role:'assistant', text:'历史回答'},
      ]})
      h.backend.sendChatMessage = window.mergeChatTransport.sendChatMessage
      h.sent = []
      h.backend.request = async (path, {body}) => {
        const form = typeof body !== 'string'
        const {message} = JSON.parse(form ? body.get('payload') : body)
        const files = form ? await Promise.all(body.getAll('files').map(async f => [f.name, await f.text()])) : []
        h.sent.push({path, message, files, form})
        return h.chatReply({user_message:{id:'sent-' + h.sent.length, role:'user', text:message}})
      }
      await window.mergeApp.openSession({id:'history-B', bankId:'bank-A', docId:'doc-bank-A', title:'B'})
    })
    const textbox = page.getByRole('textbox', {name:'出题消息'})
    const send = page.getByRole('button', {name:'发送', exact:true})
    const attachment = page.getByRole('button', {name:'移除附件 unrelated.md'})
    await textbox.fill('尚未发送的正文')
    await page.getByLabel('选择对话附件').setInputFiles({
      name:'unrelated.md', mimeType:'text/markdown', buffer:Buffer.from('draft-only'),
    })
    await attachment.waitFor()
    await page.getByRole('button', {name:'编辑后重发'}).click()
    assert.equal(await textbox.inputValue(), '历史纯文本')
    assert.equal(await attachment.count(), 0)
    await textbox.fill('')
    await textbox.fill('编辑后的纯文本')
    await send.click()
    await page.waitForFunction(() => window.mergeHarness.sent.length === 1 && !window.mergeApp.botThinking)
    const path = '/api/chat/sessions/history-B/messages'
    assert.deepEqual(await page.evaluate(() => window.mergeHarness.sent), [
      {path, message:'编辑后的纯文本', files:[], form:false},
    ])
    assert.equal(await textbox.inputValue(), '尚未发送的正文')
    await attachment.waitFor()
    await send.click()
    await page.waitForFunction(() => window.mergeHarness.sent.length === 2 && !window.mergeApp.botThinking)
    assert.deepEqual(await page.evaluate(() => window.mergeHarness.sent[1]), {
      path, message:'尚未发送的正文', files:[['unrelated.md','draft-only']], form:true,
    })
    assert.equal(await textbox.inputValue(), '')
    assert.equal(await attachment.count(), 0)
  }, 'attachments')

  await providerCase('draft isolation restores an empty draft after consecutive edits of A and B', async page => {
    const session = {id:'history-AB', bankId:'bank-A', docId:'doc-bank-A', title:'AB'}
    await page.evaluate(async target => {
      const h = window.mergeHarness
      h.history = [{id:'A', role:'user', text:'历史 A', attachments:[{
        id:'file-A', filename:'A.md', mime_type:'text/markdown', kind:'document', size_bytes:1,
      }]}]
      h.backend.getChatSession = () => ({mode:'generate', messages:h.history})
      h.backend.readChatAttachment = () => new File(['A'], 'A.md', {type:'text/markdown'})
      h.backend.sendChatMessage = window.mergeChatTransport.sendChatMessage
      h.backend.request = (path, {body}) => {
        h.sent = {path, body}
        return h.chatReply({user_message:{id:'saved', role:'user', text:'编辑后的 B'}})
      }
      await window.mergeApp.openSession(target)
    }, session)
    const textbox = page.getByRole('textbox', {name:'出题消息'})
    const edit = page.getByRole('button', {name:'编辑后重发'})
    const drafts = page.getByRole('list', {name:'待发送附件'})
    assert.equal(await textbox.inputValue(), '')
    await edit.click()
    await drafts.getByRole('button', {name:'移除附件 A.md'}).waitFor()
    await page.evaluate(async target => {
      window.mergeHarness.history.push({id:'B', role:'user', text:'历史 B', attachments:[]})
      await window.mergeApp.openSession(target)
    }, session)
    assert.equal(await textbox.inputValue(), '历史 A')
    await edit.click()
    assert.equal(await textbox.inputValue(), '历史 B')
    assert.equal(await drafts.count(), 0)
    await textbox.fill('编辑后的 B')
    await page.getByRole('button', {name:'发送', exact:true}).click()
    await page.waitForFunction(() => window.mergeHarness.sent && !window.mergeApp.botThinking)
    const sent = await page.evaluate(() => window.mergeHarness.sent)
    assert.equal(sent.path, '/api/chat/sessions/history-AB/messages')
    assert.equal(JSON.parse(sent.body).message, '编辑后的 B')
    assert.equal(await textbox.inputValue(), '')
    assert.equal(await drafts.count(), 0)
  }, 'attachments')

  await providerCase('late send only clears the committed snapshot in its bound session', async page => {
    await selectBank(page)
    await page.evaluate(() => {
      window.mergeApp.selectDoc('doc-bank-A')
      window.mergeApp.addChatAttachments([new File(['old'], 'upload.md')])
    })
    const textbox = page.getByRole('textbox', {name:'出题消息'})
    await textbox.fill('发送时的正文')
    await page.evaluate(() => { window.mergeHarness.held.createChatSession = true; window.mergeHarness.held.sendChatMessage = true })
    await page.getByRole('button', {name:'发送', exact:true}).click()
    await page.waitForFunction(() => window.mergeHarness.pending.createChatSession?.length === 1)
    await textbox.fill('发送期间的新草稿')
    await page.evaluate(() => {
      window.mergeApp.addChatAttachments([new File(['new'], 'keep.md')])
      window.mergeHarness.finish('createChatSession', {session_id:'session-A'})
    })
    await page.waitForFunction(() => window.mergeHarness.pending.sendChatMessage?.length === 1)
    await page.evaluate(() => window.mergeApp.openSession({id:'session-B', bankId:'bank-A', docId:'doc-bank-A', title:'B'}))
    await textbox.fill('会话 B 草稿')
    await page.evaluate(() => {
      const h = window.mergeHarness
      const saved = {id:'saved-a', role:'user', text:'发送时的正文', attachments:[]}
      h.backend.getChatSession = id => ({mode:'generate', messages:id === 'session-A' ? [saved] : []})
      h.finish('sendChatMessage', h.chatReply({user_message:saved, reply:'只属于 A 的回复'}))
    })
    await settleRender(page)
    assert.equal(await textbox.inputValue(), '会话 B 草稿')
    assert.equal(await page.evaluate(() => window.mergeApp.messages.length), 0)
    await page.evaluate(() => window.mergeApp.openSession({id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'A'}))
    assert.equal(await textbox.inputValue(), '发送期间的新草稿')
    assert.deepEqual(await page.getByRole('list', {name:'待发送附件'}).getByRole('listitem').allTextContents(), ['keep.md'])
  })

  await providerCase('lost send response recovers committed failure and retries the original request without files', async page => {
    await selectBank(page)
    await page.evaluate(() => {
      window.mergeApp.selectDoc('doc-bank-A')
      window.mergeApp.addChatAttachments([new File(['notes'], 'notes.md')])
      const h = window.mergeHarness
      h.backend.sendChatMessage = window.mergeChatTransport.sendChatMessage
      h.backend.request = (path, options) => {
        const { body } = options
        if (typeof body !== 'string') {
          h.originalId = JSON.parse(body.get('payload')).request_id
          throw new TypeError('synthetic connection loss')
        }
        h.retryPayload = JSON.parse(body)
        return new Promise(resolve => {
          h.finishRetry = () => resolve(h.chatReply({user_message:h.saved, reply:'重试成功'}))
        })
      }
      h.saved = {id:'saved-user', role:'user', text:'', attachments:[{
        id:'notes', filename:'notes.md', kind:'document', mime_type:'text/markdown', size_bytes:5,
        truncated:false, download_url:'/api/chat/sessions/session-A/attachments/notes',
      }]}
      h.backend.getChatTurn = (sessionId, requestId) => {
        if (sessionId !== 'session-A' || requestId !== h.originalId) throw new Error('wrong turn')
        return {status:'failed', execution_finished:true, batch_id:null, result:null,
          user_message:h.saved, error:{code:'MODEL_FAILED', message:'模型执行失败'}}
      }
    })
    await page.getByRole('button', {name:'发送', exact:true}).click()
    await page.getByRole('alert').filter({hasText:'模型执行失败'}).waitFor()
    await page.getByRole('button', {name:'重试本轮'}).click()
    await page.waitForFunction(() => Boolean(window.mergeHarness.finishRetry))
    const oldError = page.getByRole('alert').filter({hasText:'模型执行失败'})
    assert.equal(await oldError.count(), 0)
    assert.equal(await page.getByRole('button', {name:'重试本轮'}).count(), 0)
    await page.evaluate(() => window.mergeHarness.finishRetry())
    await page.getByText('重试成功', {exact:true}).first().waitFor()
    assert.equal(await oldError.count(), 0)
    const { originalId, retryPayload, userMessageCount } = await page.evaluate(() => ({
      originalId:window.mergeHarness.originalId, retryPayload:window.mergeHarness.retryPayload,
      userMessageCount:window.mergeApp.messages.filter(message => message.role === 'user').length,
    }))
    assert.deepEqual(retryPayload, {request_id:retryPayload.request_id, retry_of:originalId, message:''})
    assert.notEqual(retryPayload.request_id, originalId)
    assert.equal(userMessageCount, 1)
    assert.equal(await page.getByRole('list', {name:'待发送附件'}).count(), 0)
  }, 'attachments')

  await providerCase('session detail restores retry after remount and clears stale retry entries when refreshed', async page => {
    const restored = {id:'session-reopened', bankId:'bank-A', docId:'doc-bank-A', title:'恢复的会话'}
    await page.evaluate(async session => {
      const h = window.mergeHarness
      const saved = {id:'saved-history', role:'user', text:'', attachments:[{
        id:'notes', filename:'notes.md', kind:'document', mime_type:'text/markdown', size_bytes:5,
        truncated:false, download_url:'/api/chat/sessions/session-reopened/attachments/notes',
      }]}
      h.retryable = [{user_message_id:saved.id, request_id:'failed-from-server', message:'服务重启后可重试'}]
      h.backend.getChatSession = id => ({
        mode:'generate', messages:[saved], retryable_requests:id === session.id ? h.retryable : [],
      })
      h.backend.sendChatMessage = () => h.chatReply({user_message:saved, reply:'恢复后重试成功'})
      await window.mergeApp.openSession(session)
    }, restored)
    await page.getByRole('alert').filter({hasText:'服务重启后可重试'}).waitFor()
    await page.evaluate(() => {
      window.mergeHarness.generation++
      window.remountMerge()
    })
    await page.waitForFunction(() => window.mergeApp?.activeSessionId === null)
    await page.evaluate(session => window.mergeApp.openSession(session), restored)
    await page.getByRole('button', {name:'重试本轮'}).click()
    await page.getByText('恢复后重试成功', {exact:true}).first().waitFor()
    const sent = await page.evaluate(() => window.mergeHarness.calls.find(call => call.name === 'sendChatMessage').args)
    assert.equal(sent[0], restored.id)
    assert.deepEqual(sent[4], [])
    assert.equal(sent[8]?.retryOf, 'failed-from-server')
    await page.evaluate(session => window.mergeApp.openSession(session), restored)
    await page.getByRole('button', {name:'重试本轮'}).waitFor()
    await page.evaluate(async session => {
      const h = window.mergeHarness
      h.retryable = undefined
      await window.mergeApp.openSession(session)
    }, restored)
    assert.equal(await page.getByRole('button', {name:'重试本轮'}).count(), 1)
    await page.evaluate(async session => {
      window.mergeHarness.retryable = []
      await window.mergeApp.openSession(session)
    }, restored)
    assert.equal(await page.getByRole('button', {name:'重试本轮'}).count(), 0)
  }, 'attachments')

  await providerCase('status lookup failure after receipt keeps the original request available to check without resending', async page => {
    await selectBank(page)
    await page.evaluate(() => {
      window.mergeApp.selectDoc('doc-bank-A')
      window.mergeApp.addChatAttachments([new File(['notes'], 'notes.md')])
      const h = window.mergeHarness
      h.saved = {id:'confirmed-user', role:'user', text:'', attachments:[]}
      h.backend.sendChatMessage = () => { throw new TypeError('synthetic connection loss') }
      h.backend.getChatTurn = () => {
        h.statusReads = (h.statusReads ?? 0) + 1
        if (h.statusReads === 1) {
          return {status:'running', execution_finished:false, result:null, user_message:h.saved}
        }
        if (h.statusReads < 4) throw new TypeError('synthetic status unavailable')
        return {status:'failed', execution_finished:true, result:null,
          error:{code:'MODEL_FAILED', message:'原请求执行失败'}}
      }
    })
    const send = page.getByRole('button', {name:'发送', exact:true})
    await send.click()
    const check = page.getByRole('button', {name:'查看发送状态'})
    await check.waitFor()
    assert.equal(await page.getByRole('list', {name:'待发送附件'}).count(), 0)
    await page.getByRole('textbox', {name:'出题消息'}).fill('下一轮草稿')
    assert.equal(await send.isDisabled(), true)
    await page.evaluate(() => window.mergeApp.sendChat('不能绕过发送保护'))
    await check.click()
    await page.getByRole('alert').filter({hasText:'synthetic status unavailable'}).waitFor()
    await check.click()
    await page.getByRole('alert').filter({hasText:'原请求执行失败'}).waitFor()
    await page.getByRole('button', {name:'重试本轮'}).waitFor()
    assert.equal(await check.count(), 0)
    assert.equal(await send.isEnabled(), true)
    const { sent, queried } = await page.evaluate(() => ({
      sent:window.mergeHarness.calls.filter(call => call.name === 'sendChatMessage').map(call => call.args[7]),
      queried:window.mergeHarness.calls.filter(call => call.name === 'getChatTurn').map(call => call.args[1]),
    }))
    assert.equal(sent.length, 1)
    assert.deepEqual(queried, Array(4).fill(sent[0]))
  }, 'attachments')

  await providerCase('missing status and lost cancellation keep one request ID until the late upload is acknowledged', async page => {
    await selectBank(page)
    await page.evaluate(() => {
      window.mergeApp.selectDoc('doc-bank-A')
      window.mergeApp.addChatAttachments([new File(['notes'], 'late.md')])
      const h = window.mergeHarness
      h.backend.sendChatMessage = () => { throw new TypeError('upload response lost') }
      h.backend.cancelChat = () => { throw new TypeError('cancellation response lost') }
      h.backend.getChatTurn = () => {
        if (!h.lateAck) throw new window.mergeApiError('missing', 'CHAT_REQUEST_NOT_FOUND', 404)
        return {status:'done', execution_finished:true, result:h.chatReply({
          user_message:{id:'late-user', role:'user', text:'原请求正文'},
          reply:'已恢复原请求的回复',
        })}
      }
      h.backend.getChatSession = () => ({mode:'generate', messages:[
        {id:'late-user', role:'user', text:'原请求正文'},
        {id:'late-reply', role:'assistant', text:'已恢复原请求的回复'},
      ]})
    })
    const textbox = page.getByRole('textbox', {name:'出题消息'})
    await textbox.fill('原请求正文')
    const send = page.getByRole('button', {name:'发送', exact:true})
    await send.click()
    const check = page.getByRole('button', {name:'查看发送状态'})
    await check.waitFor()
    assert.equal(await send.isDisabled(), true)
    assert.equal(await page.getByRole('button', {name:'移除附件 late.md'}).count(), 1)
    await page.evaluate(() => window.mergeApp.sendChat('快速重发会使用不同的 ID'))
    await check.click()
    await page.getByRole('alert').filter({hasText:'cancellation response lost'}).waitFor()
    assert.equal(await send.isDisabled(), true)
    await textbox.fill('之后输入的草稿')
    await page.evaluate(() => { window.mergeHarness.lateAck = true })
    await check.click()
    await page.getByText('已恢复原请求的回复', {exact:true}).first().waitFor()
    const { sent, queried, canceled, messages } = await page.evaluate(() => ({
      sent:window.mergeHarness.calls.filter(call => call.name === 'sendChatMessage').map(call => call.args[7]),
      queried:window.mergeHarness.calls.filter(call => call.name === 'getChatTurn').map(call => call.args[1]),
      canceled:window.mergeHarness.calls.filter(call => call.name === 'cancelChat').map(call => call.args[1]),
      messages:window.mergeApp.messages.filter(message => message.role === 'user').map(message => message.id),
    }))
    assert.equal(sent.length, 1)
    assert.deepEqual(queried, Array(3).fill(sent[0]))
    assert.deepEqual(canceled, Array(2).fill(sent[0]))
    assert.deepEqual(messages, ['late-user'])
    assert.equal(await textbox.inputValue(), '之后输入的草稿')
    assert.equal(await page.getByRole('list', {name:'待发送附件'}).count(), 0)
  }, 'attachments')

  await providerCase('refresh keeps the unresolved request locked until its durable cancellation finishes', async page => {
    await selectBank(page)
    await page.evaluate(() => {
      const app = window.mergeApp, h = window.mergeHarness
      app.selectDoc('doc-bank-A')
      app.addChatAttachments([new File(['notes'], 'before-refresh.md')])
      h.backend.sendChatMessage = () => { throw new TypeError('upload response lost') }
      h.backend.getChatTurn = () => { throw new window.mergeApiError('missing', 'CHAT_REQUEST_NOT_FOUND', 404) }
      h.backend.cancelChat = () => { throw new TypeError('cancellation response lost') }
    })
    const send = page.getByRole('button', {name:'发送', exact:true})
    await send.click()
    const check = page.getByRole('button', {name:'查看发送状态'})
    await check.waitFor()
    await page.evaluate(() => {
      window.mergeHarness.generation++
      window.remountMerge()
    })
    await page.waitForFunction(() => window.mergeApp?.activeSessionId === null)
    await page.evaluate(() => window.mergeApp.openSession({
      id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'刷新前的会话',
    }))
    await check.waitFor()
    await page.getByRole('textbox', {name:'出题消息'}).fill('刷新后的草稿')
    assert.equal(await send.isDisabled(), true)
    const modes = page.getByRole('group', {name:'对话模式'})
    assert.equal(await modes.locator('button:disabled').count(), 3)
    await page.evaluate(() => {
      window.mergeHarness.backend.cancelChat = () => ({status:'canceled', execution_finished:false, result:null})
    })
    await check.click()
    await page.getByText('本轮仍在处理，请稍后查看状态', {exact:true}).first().waitFor()
    assert.equal(await send.isDisabled(), true)
    assert.equal(await modes.locator('button:disabled').count(), 3)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.backend.getChatTurn = () => ({status:'canceled', execution_finished:true, result:null})
      h.backend.sendChatMessage = () => h.chatReply({reply:'新请求已发送'})
    })
    await check.click()
    await check.waitFor({state:'hidden'})
    assert.equal(await modes.locator('button:enabled').count(), 3)
    await send.click()
    await page.getByText('新请求已发送', {exact:true}).first().waitFor()
    const { sent, canceled } = await page.evaluate(() => ({
      sent:window.mergeHarness.calls.filter(call => call.name === 'sendChatMessage').map(call => call.args[7]),
      canceled:window.mergeHarness.calls.filter(call => call.name === 'cancelChat').map(call => call.args[1]),
    }))
    assert.equal(sent.length, 2)
    assert.notEqual(sent[0], sent[1])
    assert.deepEqual(canceled, [sent[0], sent[0]])
  }, 'attachments')

  await providerCase('a detached result restores only its session approval and consumption clears its original identity', async page => {
    const sessionA = {id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'会话 A'}
    const sessionB = {...sessionA, id:'session-B', title:'会话 B'}
    await page.evaluate(session => window.mergeApp.openSession(session), sessionA)
    await page.waitForFunction(() => window.mergeApp.activeSessionId === 'session-A'
      && window.mergeApp.selectedDocId === 'doc-bank-A' && !window.mergeApp.sessionLoading)
    await page.evaluate(() => {
      window.mergeHarness.held.sendChatMessage = true
      void window.mergeApp.sendChat('删除收藏', [], {mode:'data'})
    })
    await page.waitForFunction(() => window.mergeHarness.pending.sendChatMessage?.length === 1)
    await page.evaluate(async session => {
      await window.mergeApp.openSession(session)
      const h = window.mergeHarness
      h.finish('sendChatMessage', h.chatReply({mode:'data', kind:'mode_confirm', confirm:{
        id:'approval-a', action:'delete', entity:'favorites', entity_label:'收藏', affected:1,
        samples:['待删除的收藏'], explanation:'仅在 A 会话审批',
      }}))
    }, sessionB)
    await settleRender(page)
    assert.equal(await page.getByRole('alertdialog', {name:'高危操作确认'}).count(), 0)
    await page.evaluate(session => window.mergeApp.openSession(session), sessionA)
    const approval = page.getByRole('alertdialog', {name:'高危操作确认'})
    await approval.getByText('待删除的收藏', {exact:true}).waitFor()
    await approval.getByRole('button', {name:'同意执行'}).click()
    await approval.waitFor({state:'hidden'})
    const calls = await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'confirmChat')
      .map(call => call.args.slice(0, 3)))
    assert.deepEqual(calls, [[sessionA.id, 'approval-a', true]])
    await page.evaluate(async ({ sessionA, sessionB }) => {
      await window.mergeApp.openSession(sessionB)
      await window.mergeApp.openSession(sessionA)
    }, {sessionA, sessionB})
    assert.equal(await approval.count(), 0)
  }, 'attachments')

  await providerCase('full reload restores the server approval and an explicit null clears the cached preview', async page => {
    const session = {id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'会话 A'}
    let pendingConfirmation = {
      id:'approval-from-server', action:'update', entity:'papers', entity_label:'试卷', affected:1,
      samples:['待更名的试卷'], new_name:'期末 B', explanation:'重新打开会话可继续确认',
    }
    await page.exposeFunction('readMockPendingConfirmation', () => pendingConfirmation)
    const reopen = () => page.evaluate(session => {
      window.mergeHarness.backend.getChatSession = async id => {
        const pending = await window.readMockPendingConfirmation()
        return {
          session_id:id, mode:'data', messages:[],
          ...(pending === undefined ? {} : {pending_confirmation:pending}),
        }
      }
      return window.mergeApp.openSession(session)
    }, session)
    const approval = page.getByRole('alertdialog', {name:'高危操作确认'})
    const preview = approval.getByText('新名称：期末 B', {exact:true})
    const modes = page.getByRole('group', {name:'对话模式'})
    await reopen()
    await preview.waitFor()
    await page.reload()
    await page.waitForFunction(() => window.mergeApp?.activeSessionId === null)
    assert.equal(await approval.count(), 0)
    await reopen()
    await preview.waitFor()
    assert.equal(await page.evaluate(() => window.mergeApp.pendingConfirm.id), pendingConfirmation.id)
    assert.equal(await modes.locator('button:disabled').count(), 3)

    await page.evaluate(() => window.mergeApp.startNewChat())
    pendingConfirmation = null
    await reopen()
    await settleRender(page)
    assert.equal(await approval.count(), 0)
    assert.equal(await modes.locator('button:enabled').count(), 3)
    pendingConfirmation = undefined
    await reopen()
    await settleRender(page)
    assert.equal(await approval.count(), 0)
  }, 'attachments')

  for (const source of ['send response', 'manual status recovery']) {
    await providerCase('reopened attachment mode switch retries the failed continuation from ' + source, async page => {
      const session = {id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'会话 A'}
      await page.evaluate(({session, source}) => {
        const h = window.mergeHarness
        const saved = {id:'original-user', role:'user', text:'请解释附件内容', attachments:[{
          id:'attachment-A', filename:'notes.md', kind:'document', mime_type:'text/markdown',
          size_bytes:5, truncated:false, download_url:'/api/chat/sessions/session-A/attachments/attachment-A',
        }]}
        h.history = [saved, {id:'mode-mismatch', role:'assistant', text:'请切换到知识答疑'}]
        h.backend.getChatSession = () => ({mode:'generate', messages:h.history, pending_mode_switch:'qa'})
        const failure = {user_message:saved, error:{code:'MODEL_FAILED', message:'续跑处理失败'}}
        h.backend.sendChatMessage = (sessionId, text, existing, signal, files, mode, switchOnly) => {
          if (switchOnly) {
            if (source === 'manual status recovery') throw new TypeError('续跑响应丢失')
            return h.chatReply({mode:'qa', ...failure})
          }
          return h.chatReply({mode:'qa', user_message:saved, reply:'续跑重试成功'})
        }
        h.backend.getChatTurn = () => {
          if (!h.statusReady) throw new TypeError('续跑状态暂不可用')
          return {status:'failed', execution_finished:true, result:null, ...failure}
        }
        return window.mergeApp.openSession(session)
      }, {session, source})
      const modes = page.getByRole('group', {name:'对话模式'})
      await modes.waitFor()
      await page.waitForFunction(() => window.mergeApp.modeSuggested === 'qa')
      assert.equal(await modes.getByRole('button', {name:'出题模式'}).getAttribute('aria-pressed'), 'true')
      await modes.getByRole('button', {name:'知识答疑'}).click()
      if (source === 'manual status recovery') {
        const check = page.getByRole('button', {name:'查看发送状态'})
        await check.waitFor()
        await page.evaluate(() => { window.mergeHarness.statusReady = true })
        await check.click()
      }
      await page.getByRole('alert').filter({hasText:'续跑处理失败'}).waitFor()
      await page.getByRole('button', {name:'重试本轮'}).click()
      await page.getByText('续跑重试成功', {exact:true}).first().waitFor()
      const {sent, queried, userIds} = await page.evaluate(() => ({
        sent:window.mergeHarness.calls.filter(call => call.name === 'sendChatMessage').map(call => call.args),
        queried:window.mergeHarness.calls.filter(call => call.name === 'getChatTurn').map(call => call.args[1]),
        userIds:window.mergeApp.messages.filter(message => message.role === 'user').map(message => message.id),
      }))
      assert.equal(sent.length, 2)
      assert.deepEqual(sent[0].slice(4, 7), [[], 'qa', true])
      assert.deepEqual(sent[1].slice(0, 2), [session.id, ''])
      assert.deepEqual(sent[1][4], [])
      assert.equal(sent[1][8]?.retryOf, sent[0][7])
      assert.notEqual(sent[1][7], sent[0][7])
      assert.deepEqual(userIds, ['original-user'])
      assert.deepEqual(queried, source === 'manual status recovery' ? [sent[0][7], sent[0][7]] : [])
      await page.evaluate(session => {
        const h = window.mergeHarness
        h.backend.getChatSession = () => ({mode:'qa', messages:h.history, pending_mode_switch:null})
        return window.mergeApp.openSession(session)
      }, session)
      await settleRender(page)
      assert.equal(await modes.getByRole('button', {pressed:true}).textContent(), '知识答疑')
      assert.equal(await page.evaluate(() => window.mergeApp.modeSuggested), null)
    }, 'attachments')
  }

  for (const recovery of ['automatic', 'manual']) {
    await providerCase(recovery + ' chat recovery preserves a newer approval and loads only the latest batch', async page => {
      const session = {id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'会话 A'}
      await selectBank(page)
      await page.evaluate(async ({ session, recovery }) => {
        const h = window.mergeHarness
        const clarification = {id:'28d51f25-9d98-4ff0-9bf5-13b5a3c1c4f7', choices:['variant_context']}
        const history = [{id:'question-about-source', role:'assistant', text:'请选择取材方式'}]
        const saved = {id:'source-choice', role:'user', text:'换背景'}
        const oldReply = {id:'old-reply', role:'assistant', text:'上一轮出题完成', batch_id:'old-batch'}
        const newReply = {id:'new-reply', role:'assistant', text:'另一标签页已生成新批次', batch_id:'new-batch'}
        const confirm = {id:'new-approval', action:'delete', entity:'favorites', entity_label:'收藏',
          affected:1, samples:['另一标签页选中的收藏'], explanation:'另一标签页发起审批'}
        h.backend.getChatSession = () => h.latestPublished ? {
          ...session, mode:'data', pending_confirmation:confirm, pending_source_clarification:null,
          messages:[...history, saved, oldReply, newReply, {id:'approval', role:'assistant', text:'请确认操作'}],
        } : { ...session, mode:'generate', pending_source_clarification:clarification, messages:history }
        h.backend.sendChatMessage = () => { throw new TypeError('发送响应丢失') }
        h.backend.getChatTurn = () => {
          if (recovery === 'manual' && !h.allowStatusRead) throw new TypeError('状态暂不可用')
          h.latestPublished = true
          return {status:'done', execution_finished:true, user_message:saved, result:h.chatReply({
            reply:oldReply.text, assistant_message_id:oldReply.id, batch_id:oldReply.batch_id,
            questions:[{id:'old-question', stem:'旧回执中的题'}],
          })}
        }
        h.backend.listQuestions = ({batch_id}) => {
          const items = batch_id === newReply.batch_id ? [{id:'new-question', stem:'最后一批的题'}] : []
          return {items, total:items.length}
        }
        await window.mergeApp.openSession(session)
      }, {session, recovery})
      await page.getByRole('textbox', {name:'出题消息'}).fill('换背景')
      await page.getByRole('button', {name:'发送', exact:true}).click()
      if (recovery === 'manual') {
        const check = page.getByRole('button', {name:'查看发送状态'})
        await check.waitFor()
        await page.evaluate(() => { window.mergeHarness.allowStatusRead = true })
        await check.click()
        await check.waitFor({state:'hidden'})
      }
      await page.getByText('另一标签页已生成新批次', {exact:true}).waitFor()
      await page.waitForFunction(() => !window.mergeApp.botThinking && !window.mergeApp.checkingChatStatus)
      assert.deepEqual(await page.evaluate(() => {
        const { calls } = window.mergeHarness
        const app = window.mergeApp
        return {
          confirmation:app.pendingConfirm?.id ?? null, mode:app.sessionMode,
          questions:app.questions.map(question => question.id),
          queriedBatches:calls.filter(call => call.name === 'listQuestions' && call.args[0].batch_id)
            .map(call => call.args[0].batch_id),
          sends:calls.filter(call => call.name === 'sendChatMessage').length,
        }
      }), {confirmation:'new-approval', mode:'data', questions:['new-question'],
        queriedBatches:['new-batch'], sends:1})
      await page.getByRole('alertdialog', {name:'高危操作确认'}).getByText('另一标签页选中的收藏').waitFor()
    }, 'attachments')
  }

  await providerCase('manual status recovery uses refreshed approval after the original preview was consumed', async page => {
    const session = {id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'会话 A'}
    await selectBank(page)
    await page.evaluate(() => {
      const h = window.mergeHarness
      window.mergeApp.selectDoc('doc-bank-A')
      h.saved = {id:'approval-user', role:'user', text:'删除收藏'}
      h.confirm = {id:'consumed-preview', action:'delete', entity:'favorites', entity_label:'收藏',
        affected:1, samples:['即将删除的收藏'], explanation:'原始预览'}
      h.history = [h.saved, {id:'approval-response', role:'assistant', text:'请确认删除'}]
      h.backend.sendChatMessage = () => { throw new TypeError('原始响应丢失') }
      h.backend.getChatTurn = () => {
        if (!h.consumed) throw new TypeError('状态暂不可用')
        return {status:'done', execution_finished:true, result:h.chatReply({
          mode:'data', kind:'mode_confirm', confirm:h.confirm, user_message:h.saved,
        })}
      }
      h.backend.getChatSession = () => ({
        mode:'data', messages:h.history, pending_confirmation:h.consumed ? null : h.confirm,
      })
      h.backend.confirmChat = () => {
        h.consumed = true
        h.history.push({id:'approved-assistant', role:'assistant', text:'已删除收藏'})
        return {reply:'已删除收藏', done:true}
      }
    })
    await page.getByRole('textbox', {name:'出题消息'}).fill('删除收藏')
    await page.getByRole('button', {name:'发送', exact:true}).click()
    const check = page.getByRole('button', {name:'查看发送状态'})
    await check.waitFor()
    await page.evaluate(session => window.mergeApp.openSession(session), session)
    const approval = page.getByRole('alertdialog', {name:'高危操作确认'})
    await approval.getByRole('button', {name:'同意执行'}).click()
    await approval.waitFor({state:'hidden'})
    await check.click()
    await check.waitFor({state:'hidden'})
    await settleRender(page)
    assert.equal(await approval.count(), 0)
    assert.deepEqual(await page.evaluate(() => ({
      confirm:window.mergeApp.pendingConfirm,
      details:window.mergeHarness.calls.filter(call => call.name === 'getChatSession').length,
      approvals:window.mergeHarness.calls.filter(call => call.name === 'confirmChat').map(call => call.args.slice(0, 3)),
      messages:window.mergeApp.messages.map(message => message.id),
    })), {confirm:null, details:2, approvals:[[session.id, 'consumed-preview', true]],
      messages:['approval-user', 'approval-response', 'approved-assistant']})
  }, 'attachments')

  await providerCase('same-page status recovery keeps a preview consumed in another tab cleared', async page => {
    await selectBank(page)
    await page.evaluate(() => {
      const app = window.mergeApp, h = window.mergeHarness
      app.selectDoc('doc-bank-A')
      h.saved = {id:'approval-user', role:'user', text:'删除收藏'}
      h.backend.sendChatMessage = () => { throw new TypeError('原始响应丢失') }
      h.backend.getChatTurn = () => {
        if (!h.consumedInOtherTab) throw new TypeError('状态暂不可用')
        return {status:'done', execution_finished:true, result:h.chatReply({
          mode:'data', kind:'mode_confirm', user_message:h.saved, confirm:{
            id:'consumed-preview', action:'delete', entity:'favorites', entity_label:'收藏',
            affected:1, samples:['即将删除的收藏'], explanation:'原始预览',
          },
        })}
      }
      h.backend.getChatSession = () => ({
        mode:'data', pending_confirmation:null, pending_mode_switch:null,
        messages:[h.saved, {id:'approval-preview-reply', role:'assistant', text:'请确认删除'},
          {id:'approval-result', role:'assistant', text:'另一标签页已确认删除'}],
      })
    })
    const textbox = page.getByRole('textbox', {name:'出题消息'})
    await textbox.fill('删除收藏')
    await page.getByRole('button', {name:'发送', exact:true}).click()
    const check = page.getByRole('button', {name:'查看发送状态'})
    await check.waitFor()
    await textbox.fill('继续编辑中的草稿')
    await page.evaluate(() => { window.mergeHarness.consumedInOtherTab = true })
    await check.click()
    await page.getByText('另一标签页已确认删除', {exact:true}).waitFor()
    await check.waitFor({state:'hidden'})
    assert.equal(await page.getByRole('alertdialog', {name:'高危操作确认'}).count(), 0)
    assert.equal(await textbox.inputValue(), '继续编辑中的草稿')
    assert.deepEqual(await page.evaluate(() => ({
      mode:window.mergeApp.mode, sessionMode:window.mergeApp.sessionMode,
      detailReads:window.mergeHarness.calls.filter(call => call.name === 'getChatSession').length,
      history:window.mergeApp.messages.map(message => message.id),
    })), {mode:'data', sessionMode:'data', detailReads:1,
      history:['approval-user', 'approval-preview-reply', 'approval-result']})
  }, 'attachments')

  await providerCase('reopened status recovery keeps the later successful mode switch and current retry notifications', async page => {
    const session = {id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'会话 A'}
    await selectBank(page)
    await page.evaluate(() => {
      const app = window.mergeApp, h = window.mergeHarness
      app.selectDoc('doc-bank-A')
      app.addChatAttachments([new File(['notes'], 'notes.md')])
      h.saved = {id:'mismatch-user', role:'user', text:'请解释附件', attachments:[{
        id:'notes', filename:'notes.md', kind:'document', mime_type:'text/markdown', size_bytes:5,
        truncated:false, download_url:'/api/chat/sessions/session-A/attachments/notes',
      }]}
      h.history = [h.saved, {id:'mismatch-reply', role:'assistant', text:'原请求建议切换到知识答疑'}]
      h.backend.sendChatMessage = () => { throw new TypeError('原始响应丢失') }
      h.backend.getChatTurn = () => {
        if (!h.switched) throw new TypeError('状态暂不可用')
        return {status:'done', execution_finished:true, result:h.chatReply({
          mode:'generate', kind:'mode_mismatch', suggested_template:'qa', user_message:h.saved,
          reply:'原请求建议切换到知识答疑',
        })}
      }
      h.backend.getChatSession = () => ({
        mode:h.switched ? 'qa' : 'generate',
        pending_mode_switch:h.switched ? null : 'qa',
        messages:h.history,
        retryable_requests:h.switched
          ? [{user_message_id:'later-user', request_id:'later-failed-request', message:'后续请求失败，可重试'}] : [],
      })
    })
    await page.getByRole('textbox', {name:'出题消息'}).fill('请解释附件')
    await page.getByRole('button', {name:'发送', exact:true}).click()
    const check = page.getByRole('button', {name:'查看发送状态'})
    await check.waitFor()
    await page.evaluate(session => window.mergeApp.openSession(session), session)
    const modes = page.getByRole('group', {name:'对话模式'})
    await modes.waitFor()
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.switched = true
      h.history.push({id:'switch-reply', role:'assistant', text:'已切换到知识答疑并解释附件'},
        {id:'later-user', role:'user', text:'后续问题'})
    })
    await check.click()
    await check.waitFor({state:'hidden'})
    await page.getByText('已切换到知识答疑并解释附件', {exact:true}).waitFor()
    await page.getByRole('alert').filter({hasText:'后续请求失败，可重试'}).waitFor()
    assert.equal(await modes.getByRole('button', {pressed:true}).textContent(), '知识答疑')
    assert.deepEqual(await page.evaluate(() => ({
      mode:window.mergeApp.mode, sessionMode:window.mergeApp.sessionMode, suggested:window.mergeApp.modeSuggested,
      history:window.mergeApp.messages.map(message => message.id),
    })), {mode:'qa', sessionMode:'qa', suggested:null,
      history:['mismatch-user', 'mismatch-reply', 'switch-reply', 'later-user']})
  }, 'attachments')

  if (process.argv.includes('--attachments-only')) {
    assert.deepEqual(failures, [])
    assert.deepEqual(errors, [])
    return
  }

  if (!(process.argv.includes('--chat-only') || process.argv.includes('--generation-only'))) {
  const settings = await mount('settings')
  const key = settings.getByLabel('请输入您的校内 DeepSeek Key', {exact:true})
  await settings.getByText('校内 DeepSeek Key', {exact:true}).waitFor()
  // DeepSeek 已配置：browse 态展示服务端掩码；MinerU 未配置时测试与保存不可用
  assert.equal(await key.inputValue(), 'sk-****kOJl')
  assert.equal(await settings.getByRole('button', {name:'测试', exact:true}).last().isDisabled(), true)
  assert.equal(await settings.getByRole('button', {name:'保存', exact:true}).last().isDisabled(), true)
  // 本机没有保存过完整 Key 时，眼睛提示需要重新输入
  await settings.getByRole('button', {name:'显示完整 Key', exact:true}).first().click()
  await settings.getByText('完整 Key 仅保存在配置它的这台电脑上').first().waitFor()
  const address = settings.getByLabel('DeepSeek Base URL')
  await settings.waitForFunction(() =>
    window.document.querySelector('#deepseek-base-url').value === 'https://previous.example.test/v1')
  await address.fill('')
  await key.click()
  await key.fill('synthetic-draft-key')
  const testButton = settings.getByRole('button', {name:'测试', exact:true}).first()
  assert.equal(await testButton.isDisabled(), false)
  await settings.evaluate(() => { window.mergeHarness.held.testDeepSeek = true })
  await testButton.click()
  await settings.waitForFunction(() => window.mergeHarness.pending.testDeepSeek?.length === 1)
  assert.deepEqual(await settings.evaluate(() => window.mergeHarness.pending.testDeepSeek[0].args),
    ['synthetic-draft-key', ''])
  assert.equal(await settings.evaluate(() => window.mergeHarness.calls.some(call => call.name === 'saveModelSettings')), false)
  await settings.evaluate(() => window.mergeHarness.finish('testDeepSeek'))
  await settings.getByText('校内 DeepSeek 连接成功').first().waitFor()
  // 保存携带草稿值并读回新掩码
  await settings.evaluate(() => { window.mergeHarness.held.saveModelSettings = true })
  await settings.getByRole('button', {name:'保存', exact:true}).first().click()
  await settings.waitForFunction(() => window.mergeHarness.pending.saveModelSettings?.length === 1)
  assert.deepEqual(await settings.evaluate(() => window.mergeHarness.pending.saveModelSettings[0].args[0]),
    {deepseek_api_key:'synthetic-draft-key', deepseek_base_url:''})
  await settings.evaluate(() => {
    const h = window.mergeHarness
    h.held.getModelSettings = true
    h.finish('saveModelSettings')
  })
  await settings.waitForFunction(() => window.mergeHarness.pending.getModelSettings?.length === 1)
  await settings.evaluate(() => {
    const h = window.mergeHarness
    h.held.getModelSettings = false
    h.finish('getModelSettings', {deepseek_model:'fake-deepseek', deepseek_key_configured:true,
      deepseek_key_masked:'sk-****yZ8w', mineru_token_configured:false, mineru_token_masked:null,
      mineru_limits:{max_file_mb:100, max_pages:200}, embedding_model:'fake-embedding', rerank_model:'fake-rerank'})
  })
  await settings.getByText('校内 DeepSeek Key 已保存').first().waitFor()
  await settings.waitForFunction(() =>
    window.document.querySelector('input[aria-label="请输入您的校内 DeepSeek Key"]').value === 'sk-****yZ8w')
  // 完整 Key 只写入本机浏览器，供眼睛图标回显
  assert.deepEqual(await settings.evaluate(() => JSON.parse(window.localStorage.getItem('mathcraft-personal-keys'))),
    {A:{deepseek:'synthetic-draft-key'}})
  await settings.getByRole('button', {name:'显示完整 Key', exact:true}).first().click()
  await settings.waitForFunction(() =>
    window.document.querySelector('input[aria-label="请输入您的校内 DeepSeek Key"]').value === 'synthetic-draft-key')
  await settings.getByRole('button', {name:'显示掩码', exact:true}).first().click()
  await settings.waitForFunction(() =>
    window.document.querySelector('input[aria-label="请输入您的校内 DeepSeek Key"]').value === 'sk-****yZ8w')
  // 清空草稿后保持编辑态，不回填掩码
  await key.click()
  await key.fill('new-draft')
  await settings.getByRole('button', {name:'清空校内 DeepSeek Key输入', exact:true}).click()
  assert.equal(await key.inputValue(), '')
  await settings.close()
  pass('api config card tests unsaved key without persisting, saves and reads back masked value, eye reveals local full key, clear keeps edit mode')

  const student = await mount('create', 'student')
  assert.equal(await student.getByRole('heading', {name:'新建题库', exact:true}).count(), 0)
  await student.close()

  for (const fail of [false, true]) {
    const create = await mount('create')
    await attachFiles(create)
    await create.getByLabel('题库名称', {exact:true}).fill('保留的题库草稿')
    if (fail) await create.evaluate(() => {
      window.mergeHarness.backend.createBankWithDocument = () => { throw new Error('synthetic creation failure') }
    })
    await create.getByRole('button', {name:'创建', exact:true}).click()
    if (fail) {
      await create.getByRole('alert').filter({hasText:'synthetic creation failure'}).first().waitFor()
      assert.equal(await create.evaluate(() => window.mergeHarness.closed), 0, '首个文件失败必须保留弹窗草稿')
      assert.equal(await create.getByLabel('题库名称', {exact:true}).inputValue(), '保留的题库草稿')
      assert.equal(await create.getByRole('button', {name:'移除one.txt', exact:true}).count(), 1)
      assert.equal(await create.getByRole('button', {name:'移除two.txt', exact:true}).count(), 1)
      await create.evaluate(() => {
        const h = window.mergeHarness
        h.backend.createBankWithDocument = () => ({bank:h.apiBank, document:{name:'one.txt', eta_minutes:1}})
      })
      await create.getByRole('button', {name:'创建', exact:true}).click()
    }
    await create.waitForFunction(() => window.mergeHarness.closed === 1)
    const uploads = await create.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'uploadDocument'))
    assert.equal(uploads.length, 1)
    assert.equal(uploads[0].args[0], 'bank-A')
    await create.close()
  }
  const staleCreate = await mount('create')
  await attachFiles(staleCreate)
  await staleCreate.evaluate(() => { window.mergeHarness.held.createBankWithDocument = true })
  await staleCreate.getByRole('button', {name:'创建', exact:true}).click()
  await staleCreate.waitForFunction(() => window.mergeHarness.pending.createBankWithDocument?.length === 1)
  await staleCreate.evaluate(() => {
    const h = window.mergeHarness; h.generation++
    h.finish('createBankWithDocument', {bank:h.apiBank, document:{name:'synthetic.txt', eta_minutes:1}})
  })
  await staleCreate.waitForFunction(() => window.mergeHarness.pending.createBankWithDocument.length === 0)
  assert.equal(await staleCreate.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'uploadDocument').length), 0)
  await staleCreate.close()
  pass('teacher-only creation, failed creation retains name/files for retry, queue resumes, changed session stops follow-up writes')

  for (const memberRole of ['creator', 'editor', 'readonly']) {
    const view = await mount(memberRole === 'creator' ? 'edit' : 'view', 'teacher', memberRole)
    assert.equal(await view.getByLabel('成员登录账号').count(), memberRole === 'creator' ? 1 : 0)
    assert.equal(await view.getByTitle('删除文档').count(), memberRole === 'readonly' ? 0 : 1)
    assert.equal(await view.locator('input[type=file]:not([aria-label="选择对话附件"])').count(), memberRole === 'readonly' ? 0 : 1)
    await view.getByText('正在解析 25%', {exact:true}).waitFor()
    await view.getByTitle('查看文档').click()
    await view.getByText('# 远端文档预览', {exact:false}).waitFor()
    assert.equal(await view.getByRole('heading', {name:'远端文档预览', exact:true}).count(), 0, 'TXT 不应解析为 Markdown 标题')
    assert.equal(await view.locator('.katex').count(), 0, 'TXT 不应渲染公式')
    const textCall = await view.evaluate(() => window.mergeHarness.calls.find(call => call.name === 'fetchDocumentText'))
    assert.equal(textCall.args[3], 'TXT', '入口应传递实际文档格式')
    assert.equal(await view.evaluate(() => window.mergeHarness.calls.find(call => call.name === 'fetchDocumentText').args[2] instanceof AbortSignal), true)
    await view.getByLabel('关闭文档预览').click()
    assert.equal(await view.evaluate(() => window.mergeHarness.closed), 0, '关闭预览不得关闭父弹窗')
    await view.evaluate(() => { window.mergeHarness.preview = '' })
    await view.getByTitle('查看文档').click()
    await view.getByText('文档暂无可预览内容', {exact:true}).waitFor()
    await view.getByRole('dialog', {name:'文档预览：bank-A.txt', exact:true}).dispatchEvent('click')
    assert.equal(await view.evaluate(() => window.mergeHarness.closed), 0)
    await view.evaluate(() => { window.mergeHarness.previewError = 'synthetic preview failure' })
    await view.getByTitle('查看文档').click()
    await view.getByRole('alert').filter({hasText:'synthetic preview failure'}).waitFor()
    await view.close()
  }
  pass('creator/editor/readonly capabilities, TXT remains plain text with signal/format, preview success/empty/error and independent close')

  for (const mode of ['edit', 'view']) {
    for (const format of ['MD', 'PDF', 'DOCX', 'XLSX']) {
      const view = await mount(mode, 'teacher', mode === 'edit' ? 'creator' : 'editor', format)
      if (format === 'PDF') {
        const opened = view.waitForEvent('popup')
        await view.getByTitle('查看文档').click()
        const popup = await opened
        await popup.getByRole('status').filter({hasText:'PDF 已载入'}).waitFor()
        assert.equal(await popup.locator('iframe').getAttribute('src').then(src => src.startsWith('blob:')), true)
        assert.equal(await view.evaluate(() => window.mergeHarness.calls.some(call => call.name === 'fetchDocumentText')), false)
        assert.equal(await view.evaluate(() => window.mergeHarness.calls.find(call => call.name === 'sessionFetch').args[1].signal instanceof AbortSignal), true)
        await popup.close()
        await view.evaluate(() => window.mergeHarness.tick(250))
      } else if (format === 'MD') {
        await view.getByTitle('查看文档').click()
        await view.getByRole('heading', {name:'远端文档预览', exact:true}).waitFor()
        assert.equal(await view.locator('.katex').count(), 1)
        await view.getByLabel('关闭文档预览').click()
      } else {
        await view.getByTitle('查看文档').click()
        await view.getByRole('status').filter({hasText:`${format} 暂不支持内联预览，请使用下载按钮`}).waitFor()
        assert.equal(await view.getByRole('dialog', {name:/文档预览/}).count(), 0)
        assert.equal(await view.evaluate(() => window.mergeHarness.calls.some(call => ['fetchDocumentText', 'sessionFetch'].includes(call.name))), false)
      }
      assert.equal(await view.evaluate(() => window.mergeHarness.closed), 0)
      await view.close()
    }
  }
  pass('edit/view dispatch MD to rich preview, PDF to authenticated Blob helper, DOCX/XLSX to download guidance')

  for (const mode of ['edit', 'view']) {
    const modal = await mount(mode, 'teacher', mode === 'edit' ? 'creator' : 'editor', 'TXT', 'parsing')
    try {
      await modal.getByText('正在解析 25%', {exact:true}).waitFor()
      await modal.evaluate(() => {
        const h = window.mergeHarness
        const processing = {...h.bank.docs[0], id:'doc-bank-A', status:'parsing', progress:25}
        const deletable = {...h.bank.docs[0], id:'doc-delete', name:'delete.txt', status:'ready', progress:100}
        h.bank = {...h.bank, docs:[processing, deletable]}
        h.generation++
        h.documents['bank-A'] = [
          {...h.doc('bank-A'), id:'doc-bank-A', status:'ready'},
          {...h.doc('bank-A'), id:'doc-delete', name:'delete.txt'},
        ]
        window.remountMerge()
      })
      await modal.getByLabel('删除文档 delete.txt').waitFor()
      await selectBank(modal)
      await modal.evaluate(() => {
        const h = window.mergeHarness
        h.held.getBank = h.held.listDocuments = h.held.listBanks = h.held.deleteDocument = true
        h.tick(3000)
      })
      await modal.waitForFunction(() => window.mergeHarness.pending.getBank?.length === 1)
      await modal.getByLabel('删除文档 delete.txt').click()
      await modal.waitForFunction(() => window.mergeHarness.pending.deleteDocument?.length === 1)
      await modal.evaluate(() => {
        const h = window.mergeHarness
        h.staleDocuments = h.documents['bank-A'].map(doc => ({...doc}))
        h.documents['bank-A'] = []
        h.finish('deleteDocument')
      })
      await modal.waitForFunction(() => window.mergeHarness.changed === 1)
      await modal.evaluate(() => window.mergeHarness.finish('getBank', window.mergeHarness.apiBank))
      await modal.waitForFunction(() => window.mergeHarness.pending.listDocuments?.length === 1)
      await modal.evaluate(() => {
        const h = window.mergeHarness
        h.finish('listDocuments', h.staleDocuments)
      })
      await settleRender(modal)
      assert.equal(await modal.getByLabel('删除文档 delete.txt').count(), 0, '删除后的旧轮询响应不能恢复文档')
      assert.deepEqual(await modal.evaluate(() => window.mergeApp.docs.map(doc => doc.id)), ['doc-bank-A'],
        '删除后的旧轮询响应不能恢复上下文文档')
      await modal.evaluate(() => {
        const h = window.mergeHarness
        h.held.getBank = h.held.listDocuments = h.held.listBanks = false
        h.finish('listBanks', [h.apiBank])
      })
      pass(`${mode} modal ignores a pre-delete polling response after deletion`)
    } catch (error) {
      failures.push({name:`${mode} modal stale polling after deletion`, message:error.message})
      console.error('FAIL:', mode, 'modal stale polling after deletion\n ', error.message)
    } finally { await modal.close() }
  }

  await providerCase('invalidateDocument clears selection/cache while listBanks is held and keeps deleted rows absent after refresh', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.documents['bank-A'] = [h.doc('bank-A'), {...h.doc('bank-A'), id:'keep-id', name:'keep.txt'}]
    })
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.held.listBanks = true
      h.refreshDone = false
      void window.mergeApp.refreshKbs().then(() => { h.refreshDone = true })
    })
    await page.waitForFunction(() => window.mergeHarness.pending.listBanks?.length === 1)
    const documentLoadsBefore = await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'listDocuments').length)
    await page.evaluate(() => window.mergeApp.invalidateDocument('bank-A', 'doc-bank-A'))
    await settleRender(page)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.docs.map(doc => doc.id)), ['keep-id'], '只移除已删除文档，保留其余缓存')
    assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), '', '不能等待题库刷新后才清空选择')
    assert.equal(await page.evaluate(() => window.mergeApp.selectedKbId), 'bank-A')
    assert.equal(await page.evaluate(() => window.mergeHarness.pending.listBanks.length), 1, '验证清理时 listBanks 仍未返回')
    assert.equal(await page.evaluate(() => window.mergeHarness.refreshDone), false)
    assert.deepEqual(JSON.parse(await page.getByTestId('selection').textContent()), {bank:'bank-A', document:''})
    await page.evaluate(() => {
      const h = window.mergeHarness
      // 删除已在服务端完成；banks 返回后启动的是新的文档请求。
      h.documents['bank-A'] = h.documents['bank-A'].filter(doc => doc.id !== 'doc-bank-A')
      h.finish('listBanks', [h.apiBank])
    })
    await page.waitForFunction(() => window.mergeHarness.refreshDone)
    await settleRender(page)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.docs.map(doc => doc.id)), ['keep-id'])
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'listDocuments').length), documentLoadsBefore + 1,
      '题库列表有效返回后，应以新版本请求当前库文档；即时清理不依赖该请求')
    await page.evaluate(() => window.mergeApp.selectDoc('keep-id'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'keep-id')
    await page.evaluate(() => window.mergeApp.invalidateDocument('bank-B', 'keep-id'))
    await settleRender(page)
    assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), 'keep-id', '其他题库的删除不能影响当前选择')
    assert.deepEqual(await page.evaluate(() => window.mergeApp.docs.map(doc => doc.id)), ['keep-id'])
  })

  await providerCase('invalidateDocument alone prevents an already in-flight listDocuments from restoring a deleted item', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.documents['bank-A'] = [h.doc('bank-A'), {...h.doc('bank-A'), id:'keep-id', name:'keep.txt'}]
    })
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.held.listDocuments = true
      h.refreshDone = false
      void window.mergeApp.refreshKbs().then(() => { h.refreshDone = true })
    })
    await page.waitForFunction(() => window.mergeHarness.pending.listDocuments?.length === 1)
    // 不再调用 refreshKbs/selectKb，单独验证精确失效本身能阻止旧响应写回。
    await page.evaluate(() => window.mergeApp.invalidateDocument('bank-A', 'doc-bank-A'))
    await settleRender(page)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.docs.map(doc => doc.id)), ['keep-id'])
    assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), '')
    await page.evaluate(() => { const h = window.mergeHarness; h.finish('listDocuments', h.documents['bank-A']) })
    await page.waitForFunction(() => window.mergeHarness.refreshDone)
    await settleRender(page)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.docs.map(doc => doc.id)), ['keep-id'], '旧列表不能复活已删除的文档')
    assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), '')
  })

  for (const mode of ['edit', 'view']) {
    const deletion = await mount(mode, 'teacher', mode === 'edit' ? 'creator' : 'editor', 'TXT', 'ready')
    try {
      await deletion.evaluate(() => window.mergeHarness.tick(3000))
      await deletion.waitForFunction(() =>
        !window.document.querySelector('button[title="删除文档"]').disabled)
      await selectBank(deletion)
      await deletion.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
      await deletion.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
      await deletion.evaluate(() => {
        const h = window.mergeHarness
        h.held.listDocuments = true
        void window.mergeApp.refreshKbs()
      })
      await deletion.waitForFunction(() => window.mergeHarness.pending.listDocuments?.length === 1)
      await deletion.evaluate(() => {
        const h = window.mergeHarness
        h.held.listBanks = h.held.deleteDocument = true
      })
      await deletion.getByTitle('删除文档').click()
      await deletion.waitForFunction(() => window.mergeHarness.pending.deleteDocument?.length === 1)
      assert.equal(await deletion.evaluate(() => window.mergeApp.selectedDocId), 'doc-bank-A', '删除尚未完成时不能提前清空')
      assert.equal(await deletion.evaluate(() => window.mergeHarness.changed), 0, '仅在删除完成后通知父组件')
      assert.deepEqual(await deletion.evaluate(() => window.mergeHarness.pending.deleteDocument[0].args), ['bank-A', 'doc-bank-A'])
      await deletion.evaluate(() => {
        const h = window.mergeHarness
        h.documents['bank-A'] = []
        h.finish('deleteDocument')
      })
      await deletion.waitForFunction(() => window.mergeHarness.pending.listBanks?.length === 1 && window.mergeHarness.changed === 1)
      await settleRender(deletion)
      assert.deepEqual(await deletion.evaluate(() => window.mergeHarness.changedDocumentIds), ['doc-bank-A'], '弹窗必须传出实际删除的 ID')
      assert.deepEqual(await deletion.evaluate(() => window.mergeApp.docs), [])
      assert.equal(await deletion.evaluate(() => window.mergeApp.selectedDocId), '')
      assert.equal(await deletion.getByTitle('删除文档').count(), 0, '弹窗本地列表也应立即移除文档')
      assert.equal(await deletion.evaluate(() => window.mergeHarness.changeRefreshesFinished), 0, '清理不能依赖刷新完成')
      await deletion.evaluate(() => {
        const h = window.mergeHarness
        h.finish('listDocuments', [h.doc('bank-A')])
      })
      await settleRender(deletion)
      assert.deepEqual(await deletion.evaluate(() => window.mergeApp.docs), [], '删除前的旧列表不能写回已删除项')
      assert.equal(await deletion.evaluate(() => window.mergeApp.selectedDocId), '')
      assert.equal(await deletion.evaluate(() => window.mergeHarness.pending.listBanks.length), 1)
      await deletion.evaluate(() => {
        const h = window.mergeHarness
        h.held.listDocuments = false
        h.finish('listBanks', [h.apiBank])
      })
      await deletion.waitForFunction(() => window.mergeHarness.changeRefreshesFinished === 1)
      await settleRender(deletion)
      assert.deepEqual(await deletion.evaluate(() => window.mergeApp.docs), [])
      assert.equal(await deletion.evaluate(() => window.mergeApp.selectedDocId), '')
      pass(`${mode} modal passes deleted ID and clears AppProvider immediately before its held refresh; stale rows stay invalid`)
    } catch (error) {
      failures.push({name:`${mode} modal immediate deletion invalidation`, message:error.message})
      console.error('FAIL:', mode, 'modal immediate deletion invalidation\n ', error.message)
    } finally { await deletion.close() }
  }

  await providerCase('refreshKbs clears deleted document cache and selection without waiting for polling', async page => {
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
    await page.evaluate(() => window.mergeApp.refreshKbs())
    assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), 'doc-bank-A', '仍存在的文档应保持选择')
    await page.evaluate(() => {
      window.mergeHarness.documents['bank-A'] = []
      return window.mergeApp.refreshKbs()
    })
    await page.waitForFunction(() => window.mergeApp.docs.length === 0 && window.mergeApp.selectedDocId === '')
    assert.equal(await page.evaluate(() => window.mergeApp.selectedKbId), 'bank-A')
    assert.deepEqual(JSON.parse(await page.getByTestId('docs').textContent()), [])
    await page.evaluate(() => window.mergeApp.selectKb('bank-A'))
    await page.waitForFunction(() => window.mergeApp.docs.length === 0 && window.mergeApp.selectedDocId === '')
  })

  await providerCase('refreshKbs clears selected bank, docs and selection when the bank is deleted', async page => {
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
    const before = await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'listDocuments').length)
    await page.evaluate(() => {
      window.mergeHarness.banks = []
      return window.mergeApp.refreshKbs()
    })
    await page.waitForFunction(() => window.mergeApp.kbs.length === 0 && window.mergeApp.docs.length === 0
      && window.mergeApp.selectedKbId === '' && window.mergeApp.selectedDocId === '')
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'listDocuments').length), before,
      '题库已删除时不能再请求它的文档')
  })

  await providerCase('uploadAndWait selects returned document ID when names collide', async page => {
    await selectBank(page)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.uploadName = 'same.txt'
      h.documents['bank-A'] = [{...h.doc('bank-A'), id:'old-id', name:'same.txt'},
        {...h.doc('bank-A'), id:'doc-new', name:'same.txt'}]
      return window.mergeApp.uploadDocument(new File(['synthetic'], 'same.txt', {type:'text/plain'}))
    })
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-new')
    assert.deepEqual(await page.evaluate(() => window.mergeApp.docs.map(doc => doc.id)), ['old-id', 'doc-new'])
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.find(call => call.name === 'getDocument').args[1]), 'doc-new')
  })

  await providerCase('notification refresh preserves the uploaded ID selection after superseding its document request', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.documents['bank-A'] = [{...h.doc('bank-A'), id:'old-id', name:'same.txt'}]
    })
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('old-id'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'old-id')
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.held.listDocuments = true
      h.uploadDone = false
      void window.mergeApp.uploadDocument(new File(['synthetic'], 'same.txt', {type:'text/plain'}))
        .then(() => { h.uploadDone = true })
    })
    await page.waitForFunction(() => window.mergeHarness.pending.listDocuments?.length === 1)
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.find(call => call.name === 'getDocument').args[1]), 'doc-new')
    await page.getByRole('status').filter({hasText:'「same.txt」已上传并入库'}).waitFor()
    assert.equal(await page.evaluate(() => window.mergeHarness.uploadDone), false, '入库成功提示不应等待列表响应')
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.notifications = [{id:'uploaded-ready', bank_id:'bank-A'}]
      h.tick(10000)
    })
    await page.waitForFunction(() => window.mergeHarness.pending.listDocuments.length === 2)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.documents['bank-A'] = [{...h.doc('bank-A'), id:'old-id', name:'same.txt'},
        {...h.doc('bank-A'), id:'doc-new', name:'same.txt'}]
      // 后发通知刷新先返回；原上传请求仍挂起，选择意图必须由有效刷新消费。
      h.pending.listDocuments.splice(1, 1)[0].resolve(h.documents['bank-A'])
    })
    await page.waitForFunction(() => window.mergeApp.docs.some(doc => doc.id === 'doc-new'))
    assert.equal(await page.evaluate(() => window.mergeHarness.uploadDone), false)
    await page.evaluate(() => { const h = window.mergeHarness; h.finish('listDocuments', h.documents['bank-A']) })
    await page.waitForFunction(() => window.mergeHarness.uploadDone)
    await settleRender(page)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.docs.map(doc => doc.id)), ['old-id', 'doc-new'])
    assert.equal(await page.evaluate(() => window.mergeApp.selectedKbId), 'bank-A')
    assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), 'doc-new',
      '通知刷新覆盖上传的文档请求后，仍必须按上传返回 ID 选择新文档')
  })

  await providerCase('bank list refresh survives a bank switch while its stale document work cannot replace B', async page => {
    await selectBank(page)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.held.listBanks = true
      h.refreshDone = false
      void window.mergeApp.refreshKbs().then(() => { h.refreshDone = true })
    })
    await page.waitForFunction(() => window.mergeHarness.pending.listBanks?.length === 1)
    await selectBank(page, 'bank-B')
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-B'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-B')
    const documentLoadsBefore = await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'listDocuments').length)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.finish('listBanks', ['bank-A', 'bank-B', 'bank-C'].map(id => ({...h.apiBank, id})))
    })
    await page.waitForFunction(() => window.mergeHarness.refreshDone)
    await settleRender(page)
    assert.equal(await page.evaluate(() => window.mergeApp.selectedKbId), 'bank-B')
    assert.deepEqual(await page.evaluate(() => window.mergeApp.docs.map(doc => doc.kbId)), ['bank-B'])
    assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), 'doc-bank-B')
    assert.deepEqual(await page.evaluate(before => window.mergeHarness.calls.filter(call => call.name === 'listDocuments')
      .slice(before).map(call => call.args[0]), documentLoadsBefore), ['bank-B'],
      '题库返回后只刷新当时的当前库 B，不能重新请求 A 的文档')
    assert.deepEqual(await page.evaluate(() => window.mergeApp.kbs.map(bank => bank.id)), ['bank-A', 'bank-B', 'bank-C'],
      '切库只能使旧文档请求失效，不能丢弃仍有效的全局题库列表与新增 C 库')
  })

  await providerCase('late selectKb document response cannot replace the newer bank', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.held.listDocuments = true
      window.mergeApp.selectKb('bank-A')
    })
    await page.waitForFunction(() => window.mergeHarness.pending.listDocuments?.length === 1)
    await page.evaluate(() => window.mergeApp.selectKb('bank-B'))
    await page.waitForFunction(() => window.mergeHarness.pending.listDocuments.length === 2)
    await page.evaluate(() => { const h = window.mergeHarness; h.finish('listDocuments', [h.doc('bank-B')], 'bank-B') })
    await page.waitForFunction(() => window.mergeApp.docs[0]?.kbId === 'bank-B')
    await page.evaluate(() => { const h = window.mergeHarness; h.finish('listDocuments', [h.doc('bank-A')], 'bank-A') })
    await settleRender(page)
    assert.equal(await page.evaluate(() => window.mergeApp.docs[0]?.kbId), 'bank-B')
    assert.equal(await page.evaluate(() => window.mergeApp.selectedKbId), 'bank-B')
  })

  for (const phase of ['listBanks', 'listDocuments']) {
    await providerCase(`late refreshKbs ${phase} response cannot replace a bank selected afterwards`, async page => {
      await selectBank(page)
      await page.evaluate(phase => {
        const h = window.mergeHarness
        h.held[phase] = true
        h.refreshDone = false
        void window.mergeApp.refreshKbs().then(() => { h.refreshDone = true })
      }, phase)
      await page.waitForFunction(phase => window.mergeHarness.pending[phase]?.length === 1, phase)
      await page.evaluate(phase => { window.mergeHarness.held[phase] = false }, phase)
      await selectBank(page, 'bank-B')
      const before = await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'listDocuments').length)
      await page.evaluate(phase => {
        const h = window.mergeHarness
        h.finish(phase, phase === 'listBanks' ? [h.apiBank, {...h.apiBank, id:'bank-B'}] : [h.doc('bank-A')])
      }, phase)
      await page.waitForFunction(() => window.mergeHarness.refreshDone)
      await settleRender(page)
      assert.equal(await page.evaluate(() => window.mergeApp.docs[0]?.kbId), 'bank-B')
      assert.equal(await page.evaluate(() => window.mergeApp.selectedKbId), 'bank-B')
      assert.deepEqual(await page.evaluate(before => window.mergeHarness.calls.filter(call => call.name === 'listDocuments')
        .slice(before).map(call => call.args[0]), before), phase === 'listBanks' ? ['bank-B'] : [],
        '旧文档响应不能写回；题库返回后允许刷新当时当前库 B')
    })
  }

  for (const phase of ['getDocument', 'listDocuments']) {
    await providerCase(`late upload ${phase} response cannot overwrite a switched bank`, async page => {
      await selectBank(page)
      await page.evaluate(phase => {
        const h = window.mergeHarness
        h.held[phase] = true
        h.uploadDone = false
        void window.mergeApp.uploadDocument(new File(['synthetic'], 'same.txt', {type:'text/plain'}))
          .then(() => { h.uploadDone = true })
      }, phase)
      await page.waitForFunction(phase => window.mergeHarness.pending[phase]?.length === 1, phase)
      await page.evaluate(phase => { window.mergeHarness.held[phase] = false }, phase)
      await selectBank(page, 'bank-B')
      await page.evaluate(phase => {
        const h = window.mergeHarness
        h.finish(phase, phase === 'getDocument' ? {...h.doc('bank-A'), id:'doc-new'} : [{...h.doc('bank-A'), id:'doc-new'}])
      }, phase)
      await page.waitForFunction(() => window.mergeHarness.uploadDone)
      await settleRender(page)
      assert.equal(await page.evaluate(() => window.mergeApp.docs[0]?.kbId), 'bank-B')
      assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), '')
    })
  }

  await providerCase('late completed upload must not invalidate an in-flight document load for the new bank', async page => {
    await selectBank(page)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.held.getDocument = true
      h.uploadDone = false
      void window.mergeApp.uploadDocument(new File(['synthetic'], 'same.txt', {type:'text/plain'}))
        .then(() => { h.uploadDone = true })
    })
    await page.waitForFunction(() => window.mergeHarness.pending.getDocument?.length === 1)
    await page.evaluate(() => {
      window.mergeHarness.held.listDocuments = true
      window.mergeApp.selectKb('bank-B')
    })
    await page.waitForFunction(() => window.mergeHarness.pending.listDocuments?.some(item => item.args[0] === 'bank-B'))
    const oldBankRefreshesBefore = await page.evaluate(() => window.mergeHarness.calls
      .filter(call => call.name === 'listDocuments' && call.args[0] === 'bank-A').length)
    await page.evaluate(() => { const h = window.mergeHarness; h.finish('getDocument', {...h.doc('bank-A'), id:'doc-new'}) })
    // B 的请求先发出、最后完成，A 的上传恰好在两者之间结束。
    await page.waitForFunction(() => window.mergeHarness.uploadDone
      || window.mergeHarness.pending.listDocuments.some(item => item.args[0] === 'bank-A'))
    const beforeBankBResponse = await page.evaluate(() => ({
      uploadDone: window.mergeHarness.uploadDone,
      pendingBanks: window.mergeHarness.pending.listDocuments.map(item => item.args[0]),
      oldBankRefreshes: window.mergeHarness.calls
        .filter(call => call.name === 'listDocuments' && call.args[0] === 'bank-A').length,
    }))
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.finish('listDocuments', [h.doc('bank-B')], 'bank-B')
      if (h.pending.listDocuments.some(item => item.args[0] === 'bank-A')) {
        h.finish('listDocuments', [{...h.doc('bank-A'), id:'doc-new'}], 'bank-A')
      }
    })
    await page.waitForFunction(() => window.mergeHarness.uploadDone)
    await settleRender(page)
    assert.equal(await page.evaluate(() => window.mergeApp.selectedKbId), 'bank-B')
    assert.deepEqual(await page.evaluate(() => window.mergeApp.docs.map(doc => doc.kbId)), ['bank-B'],
      '旧上传完成不能推进请求版本，导致新题库已发出的文档请求被丢弃')
    assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), '', '不能选中 A 库刚上传的文档')
    assert.deepEqual(beforeBankBResponse, {
      uploadDone:true, pendingBanks:['bank-B'], oldBankRefreshes:oldBankRefreshesBefore,
    }, 'B 响应尚未返回时，A 的上传应已结束，且不能再刷新 A 库文档')
  })

  for (const action of ['selectKb', 'refreshKbs', 'uploadDocument']) {
    await providerCase(`late ${action} response from an ended session cannot populate a new AppProvider`, async page => {
      await selectBank(page)
      await page.evaluate(action => {
        const h = window.mergeHarness
        h.held[action === 'uploadDocument' ? 'getDocument' : 'listDocuments'] = true
        if (action === 'selectKb') window.mergeApp.selectKb('old-bank')
        if (action === 'refreshKbs') void window.mergeApp.refreshKbs()
        if (action === 'uploadDocument') void window.mergeApp.uploadDocument(new File(['synthetic'], 'same.txt'))
      }, action)
      const pending = action === 'uploadDocument' ? 'getDocument' : 'listDocuments'
      await page.waitForFunction(name => window.mergeHarness.pending[name]?.length === 1, pending)
      await page.evaluate(() => {
        const h = window.mergeHarness
        h.invalidate()
        h.held.listDocuments = h.held.getDocument = false
        h.user = {...h.user, userId:'B', username:'fake-B', displayName:'新会话用户'}
        h.banks = [{...h.apiBank, id:'new-bank'}]
        window.remountMerge()
      })
      await page.waitForFunction(() => window.mergeApp.kbs[0]?.id === 'new-bank')
      await selectBank(page, 'new-bank')
      await page.evaluate(name => {
        const h = window.mergeHarness
        h.finish(name, name === 'getDocument' ? {...h.doc('bank-A'), id:'doc-new'} : [h.doc('old-bank')])
      }, pending)
      await page.waitForFunction(name => window.mergeHarness.pending[name].length === 0, pending)
      await settleRender(page)
      assert.equal(await page.evaluate(() => window.mergeApp.selectedKbId), 'new-bank')
      assert.deepEqual(await page.evaluate(() => window.mergeApp.docs.map(doc => doc.kbId)), ['new-bank'])
      assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), '')
    })
  }

  const notifications = await mount('context')
  await notifications.getByRole('button', {name:'通知', exact:true}).click()
  await notifications.getByRole('button', {name:'清除红点', exact:true}).click()
  await notifications.waitForFunction(() => window.mergeHarness.calls.some(call => call.name === 'markNotificationsRead'))
  assert.equal(await notifications.evaluate(() => window.mergeHarness.calls.some(call => call.name === 'clearUrgeBadge')), false,
    '教师清除题库通知时不能调用仅学生可用的催交接口')
  await notifications.evaluate(() => window.mergeApp.selectKb('bank-A'))
  await notifications.waitForFunction(() => window.mergeApp.docs[0]?.kbId === 'bank-A')
  await notifications.evaluate(() => {
    const h = window.mergeHarness
    h.notifications = [{id:'foreign', bank_id:'bank-B'}]; h.tick(10000)
  })
  await notifications.waitForFunction(() => window.mergeApp.bankNotifItems[0]?.id === 'foreign')
  assert.equal(await notifications.evaluate(() => window.mergeApp.docs[0]?.kbId), 'bank-A')
  assert.equal(await notifications.evaluate(() => window.mergeHarness.calls.some(call => call.name === 'listDocuments' && call.args[0] === 'bank-B')), false)
  await notifications.evaluate(() => {
    const h = window.mergeHarness; h.held.listDocuments = true
    h.notifications = [{id:'current', bank_id:'bank-A'}]; h.tick(10000)
  })
  await notifications.waitForFunction(() => window.mergeHarness.pending.listDocuments?.length === 1)
  await notifications.evaluate(() => {
    const h = window.mergeHarness; h.held.listDocuments = false
    window.mergeApp.selectKb('bank-B')
  })
  await notifications.waitForFunction(() => window.mergeApp.docs[0]?.kbId === 'bank-B')
  await notifications.evaluate(() => {
    const h = window.mergeHarness; h.finish('listDocuments', [h.doc('bank-A')])
  })
  await notifications.waitForFunction(() => window.mergeHarness.pending.listDocuments.length === 0)
  await settleRender(notifications)
  assert.equal(await notifications.evaluate(() => window.mergeApp.docs[0]?.kbId), 'bank-B')
  const before = await notifications.evaluate(() => window.mergeHarness.calls.length)
  await notifications.evaluate(() => { const h = window.mergeHarness; h.generation++; h.tick(10000) })
  assert.equal(await notifications.evaluate(() => window.mergeHarness.calls.length), before)
  await notifications.close()
  pass('notifications preserve selected bank, reject late document refresh and stop polling after identity change')

  for (const phase of ['getDocument', 'listDocuments']) {
    for (const action of ['selectDoc', 'startNewChat']) {
      await providerCase(`upload auto-selection expires after ${action} while ${phase} is held, preserving the new chat`, async page => {
        await page.evaluate(() => {
          const h = window.mergeHarness
          h.documents['bank-A'] = [h.doc('bank-A'), {...h.doc('bank-A'), id:'doc-other'}]
        })
        await selectBank(page)
        await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
        await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
        await page.evaluate(phase => {
          const h = window.mergeHarness
          h.held[phase] = true
          h.uploadDone = false
          void window.mergeApp.uploadDocument(new File(['synthetic'], 'late.txt', {type:'text/plain'}))
            .then(() => { h.uploadDone = true })
        }, phase)
        await page.waitForFunction(phase => window.mergeHarness.pending[phase]?.length === 1, phase)
        await page.evaluate(action => {
          if (action === 'selectDoc') window.mergeApp.selectDoc('doc-other')
          else window.mergeApp.startNewChat()
        }, action)
        await settleRender(page)
        await page.evaluate(() => {
          window.mergeHarness.held.sendChatMessage = true
          void window.mergeApp.sendChat('上传期间的新对话')
        })
        await page.waitForFunction(() => window.mergeHarness.pending.sendChatMessage?.length === 1)
        await page.evaluate(phase => {
          const h = window.mergeHarness
          h.documents['bank-A'].push({...h.doc('bank-A'), id:'doc-new', name:'late.txt'})
          h.finish(phase, phase === 'getDocument'
            ? {...h.doc('bank-A'), id:'doc-new', name:'late.txt'} : h.documents['bank-A'])
        }, phase)
        await page.waitForFunction(() => window.mergeHarness.uploadDone)
        await settleRender(page)
        assert.equal(await page.evaluate(() => window.mergeApp.selectedDocId), action === 'selectDoc' ? 'doc-other' : 'doc-bank-A')
        assert.equal(await page.evaluate(() => window.mergeApp.docs.some(doc => doc.id === 'doc-new')), true,
          '过期的自动选择意图仍允许刷新文档列表')
        assert.equal(await page.evaluate(() => window.mergeApp.botThinking), true)
        assert.deepEqual(await page.evaluate(() => window.mergeApp.messages.map(message => message.text)), ['上传期间的新对话'])
        await page.evaluate(() => {
          const h = window.mergeHarness
          h.finish('sendChatMessage', h.chatReply({reply:'新会话仍然有效'}))
        })
        await page.waitForFunction(() => !window.mergeApp.botThinking)
        assert.equal(await page.evaluate(() => window.mergeApp.messages.at(-1).text), '新会话仍然有效')
      })
    }
  }

  await providerCase('accepted favorites deletion refreshes only favorite caches', async page => {
    await page.waitForFunction(() => window.mergeApp.favorites.length === 1 && window.mergeApp.records.length === 1)
    await prepareConfirmation(page, 'favorites')
    const papersBefore = await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'listPapers').length)
    await page.evaluate(async () => {
      window.mergeHarness.favoriteRows = []
      await window.mergeApp.confirmOperation(true)
    })
    await page.waitForFunction(() => !window.mergeApp.confirmBusy && window.mergeApp.pendingConfirm === null)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.favorites), [])
    assert.equal(await page.evaluate(() => window.mergeApp.records.length), 1)
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'listPapers').length), papersBefore)
  }, 'records')

  for (const action of ['delete', 'update']) {
    await providerCase(`accepted papers ${action} refreshes records and synchronizes the open paper tab`, async page => {
      await page.waitForFunction(() => window.mergeApp.records.length === 1)
      await page.getByRole('button', {name:'查看', exact:true}).click()
      await page.getByRole('button', {name:'旧试卷', exact:true}).waitFor()
      await prepareConfirmation(page, 'papers', action)
      await page.evaluate(async action => {
        const h = window.mergeHarness
        h.paperRows = action === 'delete' ? [] : [{...h.paperRows[0], name:'确认后的新名称'}]
        await window.mergeApp.confirmOperation(true)
      }, action)
      await page.waitForFunction(() => !window.mergeApp.confirmBusy && window.mergeApp.pendingConfirm === null)
      assert.equal(await page.getByRole('button', {name:'旧试卷', exact:true}).count(), 0)
      if (action === 'delete') {
        assert.deepEqual(await page.evaluate(() => window.mergeApp.records), [])
        await page.getByText('暂无组卷记录，去「Agent出题」生成题目并组卷发布吧', {exact:true}).waitFor()
      } else {
        assert.equal(await page.evaluate(() => window.mergeApp.records[0].name), '确认后的新名称')
        await page.getByRole('button', {name:'确认后的新名称', exact:true}).waitFor()
      }
    }, 'records')
  }

  await providerCase('papers deletion clears a pending request to open the deleted paper', async page => {
    await prepareConfirmation(page, 'papers')
    await page.evaluate(() => window.mergeApp.requestOpenPaper('paper-deleted'))
    await page.waitForFunction(() => window.mergeApp.openPaperId === 'paper-deleted')
    await page.evaluate(() => window.mergeApp.confirmOperation(true))
    await page.waitForFunction(() => !window.mergeApp.confirmBusy)
    assert.equal(await page.evaluate(() => window.mergeApp.openPaperId), null)
  })

  await providerCase('a replay refreshes the paper list when a second tab rejects an accepted rename', async page => {
    await page.waitForFunction(() => window.mergeApp.records.length === 1)
    await prepareConfirmation(page, 'papers', 'update')
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.backend.confirmChat = () => ({reply:'已改名', done:true, accepted:true})
      h.paperRows = [{...h.paperRows[0], name:'先前已提交的新名'}]
      await window.mergeApp.confirmOperation(false)
    })
    await page.waitForFunction(() => window.mergeApp.records[0]?.name === '先前已提交的新名')
  }, 'records')

  await providerCase('rejecting confirmation consumes the card without refreshing unchanged resources', async page => {
    await page.waitForFunction(() => window.mergeApp.records.length === 1)
    await prepareConfirmation(page, 'papers')
    const before = await page.evaluate(() => window.mergeHarness.calls.filter(call => ['listPapers', 'listFavorites'].includes(call.name)).length)
    await page.evaluate(() => window.mergeApp.confirmOperation(false))
    await page.waitForFunction(() => window.mergeApp.pendingConfirm === null && !window.mergeApp.confirmBusy)
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => ['listPapers', 'listFavorites'].includes(call.name)).length), before)
    assert.equal(await page.evaluate(() => window.mergeApp.records.length), 1)
  }, 'records')

  for (const entity of ['favorites', 'papers']) {
    await providerCase(`${entity} refresh failure after successful consumption cannot offer a second confirmation`, async page => {
      await prepareConfirmation(page, entity)
      await page.evaluate(entity => {
        const h = window.mergeHarness
        h.held[entity === 'favorites' ? 'listFavorites' : 'listPapers'] = true
        void window.mergeApp.confirmOperation(true)
      }, entity)
      const phase = entity === 'favorites' ? 'listFavorites' : 'listPapers'
      await page.waitForFunction(phase => window.mergeHarness.pending[phase]?.length === 1, phase)
      assert.equal(await page.evaluate(() => window.mergeApp.pendingConfirm), null)
      assert.equal(await page.evaluate(() => window.mergeApp.confirmBusy), true)
      await page.evaluate(phase => {
        void window.mergeApp.confirmOperation(true)
        window.mergeHarness.pending[phase].shift().reject(new Error('synthetic refresh failure'))
      }, phase)
      await page.waitForFunction(() => !window.mergeApp.confirmBusy)
      await page.getByRole('alert').filter({hasText:'操作已完成，但最新列表加载失败'}).waitFor()
      await page.evaluate(() => { void window.mergeApp.confirmOperation(true) })
      assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'confirmChat').length), 1)
      assert.equal(await page.evaluate(() => window.mergeApp.pendingConfirm), null)
    }, 'records')
  }

  for (const phase of ['listFavorites', 'listPapers', 'getPaperApi']) {
    for (const action of ['startNewChat', 'selectDoc', 'endSession']) {
      await providerCase(`confirmation cache refresh ${phase} completed after ${action} cannot overwrite current resources`, async page => {
        await page.waitForFunction(() => window.mergeApp.records.length === 1 && window.mergeApp.favorites.length === 1)
        await prepareConfirmation(page, phase === 'listFavorites' ? 'favorites' : 'papers')
        await page.evaluate(phase => {
          const h = window.mergeHarness
          h.held[phase] = true
          h.favoriteRows = []
          h.paperRows = [{...h.paperRows[0], name:'过期的新试卷名称'}]
          void window.mergeApp.confirmOperation(true)
        }, phase)
        await page.waitForFunction(phase => window.mergeHarness.pending[phase]?.length === 1, phase)
        assert.equal(await page.evaluate(() => window.mergeApp.pendingConfirm), null)
        await page.evaluate(action => {
          if (action === 'startNewChat') window.mergeApp.startNewChat()
          if (action === 'selectDoc') window.mergeApp.selectDoc('doc-other')
          if (action === 'endSession') window.mergeHarness.invalidate()
        }, action)
        await settleRender(page)
        const before = await page.evaluate(() => ({favorites:window.mergeApp.favorites,
          records:window.mergeApp.records, busy:window.mergeApp.confirmBusy}))
        await page.evaluate(phase => {
          const h = window.mergeHarness
          h.finish(phase, phase === 'listFavorites' ? [] : phase === 'listPapers' ? h.paperRows : h.paperRows[0])
        }, phase)
        await settleRender(page)
        assert.deepEqual(await page.evaluate(() => ({favorites:window.mergeApp.favorites,
          records:window.mergeApp.records, busy:window.mergeApp.confirmBusy})), before)
      }, 'records')
    }
  }

  await providerCase('an older records read cannot restore a paper removed by the confirmation refresh', async page => {
    await page.waitForFunction(() => window.mergeApp.records.length === 1)
    await page.evaluate(() => {
      window.mergeHarness.held.listPapers = true
      window.mergeApp.setActiveTab('records')
    })
    await page.waitForFunction(() => window.mergeHarness.pending.listPapers?.length === 1)
    await prepareConfirmation(page, 'papers')
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.oldPaper = h.paperRows[0]
      h.held.listPapers = false
      h.paperRows = []
      await window.mergeApp.confirmOperation(true)
    })
    await page.waitForFunction(() => window.mergeApp.records.length === 0 && !window.mergeApp.confirmBusy)
    await page.evaluate(() => window.mergeHarness.finish('listPapers', [window.mergeHarness.oldPaper]))
    await settleRender(page)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.records), [])
  }, 'records')

  for (const action of ['startNewChat', 'selectDoc', 'selectKb', 'endSession']) {
    await providerCase(`late confirmation after ${action} cannot restore messages or change a newer confirmation`, async page => {
      await selectBank(page)
      await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
      await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
      await page.evaluate(async () => {
        const h = window.mergeHarness
        h.backend.sendChatMessage = () => h.chatReply({mode:'data', confirm:{
          id:'confirm-old', action:'delete', entity:'favorites', entity_label:'收藏',
          affected:1, samples:['合成题目'], explanation:'合成确认',
        }})
        await window.mergeApp.sendChat('删除题目', [], {mode:'data'})
      })
      await page.waitForFunction(() => window.mergeApp.pendingConfirm?.id === 'confirm-old')
      await page.evaluate(() => {
        const h = window.mergeHarness
        h.held.confirmChat = true
        void window.mergeApp.confirmOperation(true)
        // 同一渲染周期内连点，不能依靠 React 下一次提交才阻止重复请求。
        void window.mergeApp.confirmOperation(true)
        void window.mergeApp.confirmOperation(false)
      })
      await page.waitForFunction(() =>
        window.mergeHarness.pending.confirmChat?.length === 1 && window.mergeApp.confirmBusy)
      assert.equal(await page.evaluate(() => window.mergeApp.confirmBusy), true)
      assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'confirmChat').length), 1)
      assert.equal(await page.getByRole('button', {name:'发送', exact:true}).isDisabled(), true)
      await page.evaluate(action => {
        const app = window.mergeApp, h = window.mergeHarness
        if (action === 'startNewChat') app.startNewChat()
        if (action === 'selectDoc') app.selectDoc('doc-other')
        if (action === 'selectKb') app.selectKb('bank-B')
        if (action === 'endSession') h.invalidate()
      }, action)
      await settleRender(page)
      const before = await page.evaluate(() => ({messages:window.mergeApp.messages,
        pending:window.mergeApp.pendingConfirm, busy:window.mergeApp.confirmBusy,
        mode:window.mergeApp.mode, sessionMode:window.mergeApp.sessionMode}))
      if (action !== 'endSession') {
        assert.deepEqual(before.messages, [])
        assert.equal(before.pending, null)
        assert.equal(before.busy, false)
        assert.equal(before.mode, 'generate')
      }
      await page.evaluate(() => window.mergeHarness.finish('confirmChat', {reply:'过期删除结果', done:true}))
      await settleRender(page)
      assert.deepEqual(await page.evaluate(() => ({messages:window.mergeApp.messages,
        pending:window.mergeApp.pendingConfirm, busy:window.mergeApp.confirmBusy,
        mode:window.mergeApp.mode, sessionMode:window.mergeApp.sessionMode})), before)
    })
  }

  await providerCase('successful confirmation is consumed once and an older finally cannot unlock a newer confirmation', async page => {
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.nextConfirm = 'first'
      h.backend.sendChatMessage = () => h.chatReply({mode:'data', confirm:{
        id:h.nextConfirm, action:'delete', entity:'favorites', entity_label:'收藏',
        affected:1, samples:[], explanation:'',
      }})
      await window.mergeApp.sendChat('删除', [], {mode:'data'})
    })
    await page.waitForFunction(() => window.mergeApp.pendingConfirm?.id === 'first')
    await page.evaluate(() => {
      window.mergeHarness.held.confirmChat = true
      void window.mergeApp.confirmOperation(true)
    })
    await page.waitForFunction(() => window.mergeApp.confirmBusy)
    await page.evaluate(() => window.mergeApp.startNewChat())
    await settleRender(page)
    await page.evaluate(async () => {
      window.mergeHarness.nextConfirm = 'second'
      await window.mergeApp.sendChat('新的删除', [], {mode:'data'})
    })
    await page.waitForFunction(() => window.mergeApp.pendingConfirm?.id === 'second')
    await page.evaluate(() => { void window.mergeApp.confirmOperation(true) })
    await page.waitForFunction(() => window.mergeHarness.pending.confirmChat.length === 2)
    await page.evaluate(() => window.mergeHarness.finish('confirmChat', {reply:'旧删除已完成', done:true}))
    await settleRender(page)
    assert.equal(await page.evaluate(() => window.mergeApp.confirmBusy), true)
    assert.equal(await page.evaluate(() => window.mergeApp.pendingConfirm.id), 'second')
    await page.evaluate(() => window.mergeHarness.finish('confirmChat', {reply:'新删除已完成', done:true}))
    await page.waitForFunction(() => !window.mergeApp.confirmBusy && window.mergeApp.pendingConfirm === null)
    await page.evaluate(() => { void window.mergeApp.confirmOperation(true) })
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'confirmChat').length), 2)
    assert.equal(await page.evaluate(() => window.mergeApp.messages.some(message => message.text === '旧删除已完成')), false)
    assert.equal(await page.evaluate(() => window.mergeApp.messages.filter(message => message.text === '新删除已完成').length), 1)
  })

  for (const action of ['startNewChat', 'selectDoc', 'selectKb']) {
    await providerCase(`chat response after ${action} cannot restore mode, confirmation, questions or polling state`, async page => {
      await selectBank(page)
      await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
      await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
      await page.evaluate(() => {
        window.mergeHarness.held.sendChatMessage = true
        void window.mergeApp.sendChat('旧请求')
      })
      await page.waitForFunction(() => window.mergeHarness.pending.sendChatMessage?.length === 1)
      await page.evaluate(action => {
        const app = window.mergeApp
        if (action === 'startNewChat') app.startNewChat()
        if (action === 'selectDoc') app.selectDoc('doc-other')
        if (action === 'selectKb') app.selectKb('bank-B')
      }, action)
      await settleRender(page)
      await page.evaluate(() => {
        const h = window.mergeHarness
        h.finish('sendChatMessage', h.chatReply({reply:'过期回复', mode:'data', kind:'mode_confirm',
          questions:[{id:'stale-question'}], confirm:{id:'stale-confirm'}}))
      })
      await settleRender(page)
      assert.deepEqual(await page.evaluate(() => ({messages:window.mergeApp.messages,
        questions:window.mergeApp.questions, mode:window.mergeApp.mode,
        sessionMode:window.mergeApp.sessionMode, pending:window.mergeApp.pendingConfirm,
        thinking:window.mergeApp.botThinking, progress:window.mergeApp.chatProgress})),
      {messages:[], questions:[], mode:'generate', sessionMode:'generate', pending:null, thinking:false, progress:null})
      assert.equal(await page.evaluate(() => [...window.mergeHarness.timers.values()].filter(timer => timer.delay === 1500).length), 0)
    })
  }


  }
  await runChatHistoryCases({providerCase, selectBank, settleRender})
  await runDataAgentCases({providerCase, selectBank, settleRender})

  if (!(process.argv.includes('--chat-only') || process.argv.includes('--generation-only'))) {
  const chat = await mount('context')
  await chat.evaluate(() => { window.mergeApp.selectKb('bank-A'); window.mergeApp.selectDoc('doc-bank-A') })
  await chat.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
  await chat.evaluate(() => { window.mergeHarness.held.sendChatMessage = true; void window.mergeApp.sendChat('第一次') })
  await chat.waitForFunction(() => window.mergeHarness.pending.sendChatMessage?.length === 1)
  await chat.evaluate(() => window.mergeApp.pauseChat())
  await chat.waitForFunction(() => !window.mergeApp.botThinking)
  await chat.evaluate(() => { void window.mergeApp.sendChat('第二次') })
  await chat.waitForFunction(() => window.mergeHarness.pending.sendChatMessage.length === 2)
  await chat.evaluate(() => window.mergeHarness.finish('sendChatMessage', window.mergeHarness.chatReply({reply:'旧结果', mode:'data'})))
  await chat.waitForFunction(() => window.mergeHarness.pending.sendChatMessage.length === 1)
  await settleRender(chat)
  assert.equal(await chat.evaluate(() => window.mergeApp.botThinking), true)
  assert.equal(await chat.evaluate(() => window.mergeApp.messages.some(message => message.text === '旧结果')), false)
  assert.equal(await chat.evaluate(() => window.mergeApp.sessionMode), 'generate')
  assert.equal(await chat.evaluate(() => [...window.mergeHarness.timers.values()].filter(timer => timer.delay === 1500).length), 1)
  await chat.evaluate(() => window.mergeHarness.finish('sendChatMessage', window.mergeHarness.chatReply({reply:'新结果'})))
  await chat.waitForFunction(() => !window.mergeApp.botThinking && window.mergeApp.messages.some(message => message.text === '新结果'))
  await chat.evaluate(() => window.unmountMerge())
  assert.equal(await chat.evaluate(() => window.mergeHarness.timers.size), 0)
  await chat.close()
  assert.deepEqual(errors, [])
  pass('paused chat keeps newer results/ownership and unmount removes all polling')
  }
  assert.deepEqual(errors, [])
  if (caseFilter) assert.ok(passed || failures.length, '没有匹配的回归用例')
  console.log(`主线整合回归：${passed} 组通过，${failures.length} 组失败`)
  assert.deepEqual(failures, [], '整合回归发现产品行为与约定不符；保留失败断言，不修改产品代码')
}

})
