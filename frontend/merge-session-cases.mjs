/* global window, sessionStorage, document, setTimeout */
import assert from 'node:assert/strict'

export async function runChatHistoryCases({ providerCase, selectBank, settleRender }) {
  async function prepare(page) {
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
  }
  async function seed(page) {
    await prepare(page)
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.backend.sendChatMessage = () => h.chatReply({questions:[{id:'preview-result', stem:'合成题'}], batch_id:'preview-batch'})
      await window.mergeApp.sendChat('保留的对话')
      window.mergeApp.selectAll(['preview-result'])
    })
    await page.waitForFunction(() => window.mergeApp.questions.length === 1 && window.mergeApp.selectedIds.length === 1)
  }
  const target = {id:'history-A', title:'历史 A', bankId:'bank-A', docId:'doc-bank-A'}

  await providerCase('cross-batch preview exports a continued task and isolates a fresh request', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      const first = '出题完成，共 4 道（请求 16 道，缺额 12 道）。'
      const notice = n => `\n模型响应超时，请稍后重试\n- 单选题（基础档） 请求 16 道，交付 ${n} 道，缺额 ${16 - n} 道`
      const continuation = '本轮新增 4 道，累计 8 道。\n出题完成，共 8 道（请求 16 道，缺额 8 道）。'
      const messages = [
        {batch_id:'legacy', text:'旧版交付'}, {batch_id:'old', text:first},
        {batch_id:'first', text:first + notice(4)}, {batch_id:'more', text:continuation},
      ].map(row => ({...row, role:'assistant', id:row.batch_id}))
      const rows = batch => Array.from({length:4}, (_, index) => ({
        id:batch + index, stem:batch + index, type:'single', options:[], difficulty:'基础', score:2,
        answer:'A', analysis:'合成解析',
      }))
      h.backend.getChatSession = () => ({mode:'generate', messages})
      h.backend.listQuestions = ({batch_id}) => ({items:rows(batch_id), total:4})
      h.backend.sendChatMessage = () => {
        if (messages.at(-1).batch_id === 'more') {
          const reply = '本轮新增 4 道，累计 12 道。\n出题完成，共 12 道（请求 16 道，缺额 4 道）。' + notice(12)
          messages.push({role:'assistant', id:'last', batch_id:'last', text:reply})
          return h.chatReply({batch_id:'last', questions:rows('last'), reply})
        }
        return h.chatReply({batch_id:'fresh', questions:rows('fresh'), reply:first})
      }
    })
    await page.evaluate(target => window.mergeApp.openSession(target), target)
    await settleRender(page)
    const stems = (...batches) => batches.flatMap(batch => [0,1,2,3].map(i => batch + i))
    async function exportPreview(expected) {
      assert.deepEqual(await page.evaluate(() => window.mergeApp.questions.map(q => q.id)), expected)
      await page.getByRole('checkbox', {name:'全选', exact:true}).check()
      await page.getByRole('button', {name:'导出', exact:true}).click()
      const request = page.waitForRequest('**/api/export/docx')
      await page.getByRole('button', {name:'导出', exact:true}).last().click()
      assert.deepEqual((await request).postDataJSON().questions.map(q => q.stem), expected)
      await page.getByRole('heading', {name:'导出 Word 文档'}).waitFor({state:'hidden'})
    }
    await page.route('**/api/export/docx', route => route.fulfill({status:200, body:'synthetic'}))
    await exportPreview(stems('first','more'))
    await page.evaluate(() => window.mergeApp.sendChat('继续补齐'))
    await page.waitForFunction(() => window.mergeApp.questions.length === 12)
    await exportPreview(stems('first','more','last'))
    await page.evaluate(() => window.mergeApp.sendChat('另外出十六题'))
    await page.waitForFunction(() => window.mergeApp.questions[0]?.id === 'fresh0')
    await exportPreview(stems('fresh'))
    await page.getByText('选择历史批次', {exact:true}).click()
    const form = page.locator('form').filter({has:page.getByRole('button', {name:'预览所选批次'})})
    await form.locator('[value="fresh"]').uncheck()
    await form.locator('[value="legacy"]').check()
    await form.locator('[value="old"]').check()
    await form.getByRole('button', {name:'预览所选批次'}).click()
    await page.waitForFunction(() => window.mergeApp.questions[0]?.id === 'legacy0')
    await exportPreview(stems('legacy','old'))
  }, 'preview-delete')

  await providerCase('revision protects the active original, retains history, and reconciles a lost save response', async page => {
    await seed(page)
    await page.evaluate(async () => {
      const h = window.mergeHarness
      const app = window.mergeApp
      const id = app.questions[0].id
      const question = {id, type:'single', difficulty:'基础', score:3, stem:'合成题',
        options:[{label:'A', text:'$x$'}], answer:'A', analysis:'原解析'}
      const original = {version:0, has_draft:false, question}
      const draft = {version:1, has_draft:true, question:{...question, analysis:'已审核解析 $x=1$'}}
      h.backend.addFavorite = () => {}
      app.addToFavorites(question, 'favorite-A')
      h.backend.createQuestionRevisionSession = () => ({
        session_id:'revision-A', bank_id:'bank-A', document_id:'doc-bank-A', welcome:'请输入修题要求',
      })
      h.backend.getChatSession = () => ({mode:'generate', messages:[], revision:original})
      h.backend.sendChatMessage = () => h.chatReply({revision:draft, questions:[{id:'unexpected-batch-question'}]})
      window.mergeApp.setActiveTab('preview')
      await app.openQuestionRevision(id)
      h.revisionDraft = draft
      h.backend.resolveQuestionRevision = () => {
        h.backend.getChatSession = () => ({mode:'generate', messages:[], revision:{...draft, version:2, has_draft:false}})
        throw new TypeError('保存响应丢失')
      }
    })
    const preview = page.getByRole('region', {name:'当前修题预览'})
    await preview.getByText('题库原题 · 第 0 版').waitFor()
    assert.equal(await page.getByRole('button', {name:'添加附件'}).count(), 0)
    await page.evaluate(() => window.mergeApp.setActiveTab('preview'))
    assert.equal(await page.getByRole('button', {name:'一键清空'}).isDisabled(), true)
    assert.match(await page.evaluate(async () => {
      try { await window.mergeApp.clearQuestions(window.mergeApp.previewClearTarget); return '' }
      catch (error) { return error.message }
    }), /包含当前修题的原题/)
    await page.evaluate(() => window.mergeApp.setActiveTab('generate'))
    await page.getByRole('textbox', {name:'修题要求'}).fill('补全解析')
    await page.getByRole('button', {name:'发送', exact:true}).click()
    await preview.getByText('待保存草稿 · 第 1 版').waitFor()
    assert.deepEqual(await page.evaluate(() => {
      const call = window.mergeHarness.calls.filter(call => call.name === 'sendChatMessage').at(-1)
      return {version:call.args[8]?.revisionVersion, questionContext:call.args[2], questions:window.mergeApp.questions.map(q => q.id),
        selection:window.mergeApp.selectedIds}
    }), {version:0, questionContext:[], questions:['preview-result'], selection:['preview-result']})
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.backend.getChatSession = () => ({mode:'generate', revision:h.revisionDraft, messages:[
        {id:'past-reply', role:'assistant', text:'已修改', revision:h.revisionDraft},
      ]})
      await window.mergeApp.openSession({id:'revision-A', bankId:'bank-A', docId:'doc-bank-A'})
    })
    await page.getByText('查看第 1 版修题结果').click()
    await preview.getByText('已审核解析', {exact:false}).waitFor()
    await page.locator('details[open]').getByText('已审核解析', {exact:false}).waitFor()
    await preview.getByRole('button', {name:'保存到原题'}).click()
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'resolveQuestionRevision').length), 0)
    await page.getByRole('button', {name:'确认保存到原题'}).click()
    await preview.getByText('题库原题 · 第 2 版').waitFor()
    assert.deepEqual(await page.evaluate(() => ({
      current:window.mergeApp.questions.map(q => [q.id, q.analysis]),
      favorites:window.mergeApp.favorites.map(q => [q.id, q.analysis, q.favGroupId]),
      saved:window.mergeHarness.calls.find(call => call.name === 'resolveQuestionRevision').args.slice(0, 3),
    })), {current:[['preview-result', '已审核解析 $x=1$']],
      favorites:[['preview-result', '已审核解析 $x=1$', 'favorite-A']], saved:['revision-A', 'save', 1]})
  }, 'revision')

  await providerCase('revision transport failure resolves the original request before another send', async page => {
    await page.evaluate(async () => {
      const h = window.mergeHarness
      const question = {id:'question-A', type:'single', difficulty:'基础', score:3,
        stem:'合成题', options:[], answer:'A', analysis:'原解析'}
      const original = {version:0, has_draft:false, question}
      const draft = {version:1, has_draft:true, question:{...question, analysis:'更新解析'}}
      h.backend.getChatSession = () => ({mode:'generate', bank_id:null, document_id:null, messages:[], revision:original})
      await window.mergeApp.openSession({id:'revision-A', bankId:'', docId:''})
      h.backend.sendChatMessage = () => { throw new TypeError('连接中断') }
      h.held.getChatTurn = true
      h.recoveredReply = h.chatReply({revision:draft})
      void window.mergeApp.sendChat('更新解析')
    })
    await page.waitForFunction(() => window.mergeHarness.pending.getChatTurn?.length === 1 || !window.mergeApp.botThinking)
    const readTurn = () => page.evaluate(() => {
      const calls = window.mergeHarness.calls
      return {
        requestId:calls.find(call => call.name === 'sendChatMessage')?.args[7],
        lookups:calls.filter(call => call.name === 'getChatTurn').map(call => call.args[1]),
        posts:calls.filter(call => call.name === 'sendChatMessage').length,
        stored:sessionStorage.getItem('mathcraft:question-revision:A:turn:revision-A'),
        busy:window.mergeApp.botThinking,
      }
    })
    const {requestId} = await readTurn()
    assert.deepEqual(await readTurn(), {requestId, lookups:[requestId], posts:1, stored:requestId, busy:true})
    await page.evaluate(() => window.mergeApp.sendChat('这条应等待前一轮'))
    await page.evaluate(() => window.mergeHarness.pending.getChatTurn.shift().reject(new TypeError('查询中断')))
    await page.waitForFunction(() => !window.mergeApp.botThinking)
    await page.evaluate(() => { void window.mergeApp.sendChat('再次尝试时先确认前一轮') })
    await page.waitForFunction(() => window.mergeHarness.pending.getChatTurn?.length === 1)
    assert.deepEqual(await readTurn(), {requestId, lookups:[requestId, requestId], posts:1, stored:requestId, busy:true})
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.backend.getChatSession = () => ({mode:'generate', revision:h.recoveredReply.revision, messages:[
        {id:'user-saved', role:'user', text:'更新解析'},
        {id:'assistant-saved', role:'assistant', text:'修改完成', revision:h.recoveredReply.revision},
      ]})
      h.finish('getChatTurn', {status:'done', execution_finished:true, result:h.recoveredReply})
    })
    await page.waitForFunction(() => !window.mergeApp.botThinking && window.mergeApp.questionRevision?.version === 1)
    assert.deepEqual(await readTurn(), {requestId, lookups:[requestId, requestId], posts:1, stored:null, busy:false})
    assert.equal(await page.getByText('查看第 1 版修题结果').count(), 1)

    await page.evaluate(() => {
      const h = window.mergeHarness
      const second = {...h.recoveredReply.revision, version:2}
      h.backend.getChatSession = () => ({mode:'generate', revision:second, messages:[
        {id:'user-saved', role:'user', text:'更新解析'},
        {id:'assistant-saved', role:'assistant', text:'修改完成', revision:h.recoveredReply.revision},
        {id:'user-second', role:'user', text:'再次修改'},
        {id:'assistant-second', role:'assistant', text:'再次修改完成', revision:second},
      ]})
      h.backend.cancelChat = () => ({status:'done', execution_finished:true, result:h.recoveredReply})
      void window.mergeApp.sendChat('再次修改')
    })
    await page.waitForFunction(() => window.mergeHarness.pending.getChatTurn?.length === 1)
    await page.getByRole('button', {name:'暂停', exact:true}).click()
    await page.waitForFunction(() => !window.mergeApp.botThinking && window.mergeApp.questionRevision?.version === 2)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.messages.map(message => message.id)),
      ['user-saved', 'assistant-saved', 'user-second', 'assistant-second'])
    assert.equal(await page.getByText('查看第 2 版修题结果').count(), 1)
  }, 'revision')

  await providerCase('switching histories and document selection restores the corresponding text draft', async page => {
    await prepare(page)
    const textbox = page.getByRole('textbox', {name:'出题消息'})
    await textbox.fill('尚未发送的新对话草稿')
    const open = id => page.evaluate(({target, id}) => {
      const h = window.mergeHarness
      h.backend.getChatSession = () => ({mode:'qa', messages:[]})
      return window.mergeApp.openSession({...target, id})
    }, {target, id})
    await open('history-A')
    await textbox.fill('会话 A 的草稿')
    await open('history-B')
    assert.equal(await textbox.inputValue(), '')
    await textbox.fill('会话 B 的草稿')
    await open('history-A')
    assert.equal(await textbox.inputValue(), '会话 A 的草稿')
    await prepare(page)
    assert.equal(await textbox.inputValue(), '尚未发送的新对话草稿')
    await open('history-B')
    assert.equal(await textbox.inputValue(), '会话 B 的草稿')
  })

  for (const mode of ['generate', 'creative', 'qa', 'data']) {
    await providerCase(`history restores server mode ${mode} and continuation/retry never requests an implicit switch`, async page => {
      await prepare(page)
      await page.evaluate(async ({mode, target}) => {
        const h = window.mergeHarness
        h.backend.getChatSession = () => ({mode, messages:[
          {id:'historic-user', role:'user', text:'已有上下文'},
          {id:'historic-answer', role:'assistant', text:'已有回复'},
        ]})
        h.backend.sendChatMessage = () => h.chatReply({mode})
        await window.mergeApp.openSession(target)
      }, {mode, target})
      await page.waitForFunction(mode => !window.mergeApp.sessionLoading && window.mergeApp.mode === mode
        && window.mergeApp.sessionMode === mode, mode)
      const modes = page.getByRole('group', {name:'对话模式'})
      const selectedLabel = {generate:'出题模式', creative:'出题模式', qa:'知识答疑', data:'数据管理'}[mode]
      assert.equal(await modes.getByRole('button', {pressed:true}).textContent(), selectedLabel)
      await page.getByRole('textbox', {name:'出题消息'}).fill('沿用历史上下文继续')
      await page.getByRole('button', {name:'发送', exact:true}).click()
      await page.waitForFunction(() => !window.mergeApp.botThinking && window.mergeHarness.calls.some(c => c.name === 'sendChatMessage'))
      assert.equal(await modes.getByRole('button', {name:selectedLabel}).isEnabled(), true)
      await page.evaluate(() => window.mergeApp.retryChat('historic-user'))
      await page.waitForFunction(() => !window.mergeApp.botThinking && window.mergeHarness.calls.filter(c => c.name === 'sendChatMessage').length === 2)
      const requests = await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'sendChatMessage').map(c => ({
        sessionId:c.args[0], mode:c.args[5], switchOnly:c.args[6], source:c.args[8]?.sourceMode ?? null,
      })))
      assert.deepEqual(requests, Array.from({length:2}, () => ({sessionId:target.id, mode, switchOnly:false, source:null})))
    })
  }

  await providerCase('generation history shares an icon and resumes a pending creative switch with the stored request', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.sessions = ['generate', 'creative'].map(mode => ({session_id:mode, mode, title:mode,
        bank_id:'bank-A', document_id:'doc-bank-A'}))
      h.backend.getChatSession = () => ({mode:'generate', pending_mode_switch:'creative',
        mode_suggestion_id:'creative-suggestion', messages:[
        {id:'old-user', role:'user', text:'请参考附件命题'}, {id:'ask', role:'assistant', text:'请切换模式'},
      ]})
      h.generation++
      window.remountMerge()
    })
    const history = page.getByRole('list', {name:'历史会话列表'})
    const quick = history.getByRole('button', {name:/generate/})
    const creative = history.getByRole('button', {name:/creative/})
    const icon = button => button.locator('svg').evaluate(svg => svg.innerHTML)
    assert.equal(await icon(quick), await icon(creative))
    assert.equal(await quick.getAttribute('aria-describedby') === await creative.getAttribute('aria-describedby'), false)
    await quick.click()
    await page.waitForFunction(() => window.mergeApp.modeSuggested === 'creative')
    const button = page.getByRole('button', {name:'出题模式', exact:true})
    assert.equal(await button.getAttribute('aria-pressed'), 'true')
    await button.click()
    await page.waitForFunction(() => window.mergeApp.sessionMode === 'creative')
    const request = await page.evaluate(() => window.mergeHarness.calls.find(c => c.name === 'sendChatMessage').args)
    assert.equal(request[0], 'generate')
    assert.deepEqual(request.slice(4, 7), [[], 'creative', true])
    assert.equal(request[8]?.sourceMode, undefined)
    assert.equal(request[8]?.modeSuggestionId, 'creative-suggestion')
  }, 'history')

  for (const sourceMode of ['generate', 'qa']) {
    await providerCase(`mode suggestion from ${sourceMode} resumes the original data request in place`, async page => {
      await page.evaluate(async ({target, sourceMode}) => {
        const h = window.mergeHarness
        h.backend.getChatSession = () => ({mode:sourceMode, bank_id:target.bankId,
          document_id:target.docId, pending_mode_switch:'data', mode_suggestion_id:'data-suggestion',
          messages:[{id:'original-user', role:'user', text:'请统计我的收藏'},
            {id:'suggestion', role:'assistant', text:'请切换到数据管理'}]})
        h.backend.sendChatMessage = (sessionId, text, existing, signal, files, mode, switchOnly, requestId, options) => {
          if (!switchOnly || options?.modeSuggestionId !== 'data-suggestion') {
            throw new Error('没有继续服务端保存的原请求')
          }
          return h.chatReply({mode:'data', reply:'接着处理你刚才的需求：共 2 条收藏。'})
        }
        await window.mergeApp.openSession(target)
      }, {target, sourceMode})
      await page.getByRole('group', {name:'对话模式'}).getByRole('button', {name:'数据管理'}).click()
      await page.waitForFunction(() => !window.mergeApp.botThinking && window.mergeApp.sessionMode === 'data')
      const state = await page.evaluate(() => ({
        session:window.mergeApp.activeSessionId,
        messages:window.mergeApp.messages.map(item => item.text),
        sends:window.mergeHarness.calls.filter(call => call.name === 'sendChatMessage').map(call => call.args),
        creates:window.mergeHarness.calls.filter(call => call.name === 'createChatSession').length,
      }))
      assert.equal(state.session, target.id)
      assert.equal(state.creates, 0)
      assert.equal(state.sends.length, 1)
      assert.equal(state.sends[0][0], target.id)
      assert.equal(state.sends[0][6], true)
      assert.equal(state.sends[0][8].modeSuggestionId, 'data-suggestion')
      assert.ok(state.messages.includes('请统计我的收藏'))
      assert.ok(state.messages.includes('接着处理你刚才的需求：共 2 条收藏。'))
    })
  }

  for (const suggestedMode of ['generate', 'qa']) {
    await providerCase(`unbound data mode suggestion to ${suggestedMode} keeps the original request and explains the document requirement`, async page => {
      await page.evaluate(async ({target, suggestedMode}) => {
        const h = window.mergeHarness
        h.backend.getChatSession = () => ({mode:'data', bank_id:null, document_id:null,
          pending_mode_switch:suggestedMode, mode_suggestion_id:'document-suggestion', messages:[
            {id:'original-user', role:'user', text:'请根据附件解释导数'},
            {id:'suggestion', role:'assistant', text:'请切换模式继续处理原请求'},
          ]})
        await window.mergeApp.openSession({...target, bankId:'', docId:''})
      }, {target, suggestedMode})
      const label = suggestedMode === 'qa' ? '知识答疑' : '出题模式'
      await page.getByRole('group', {name:'对话模式'}).getByRole('button', {name:label, exact:true}).click()
      await settleRender(page)
      const state = await page.evaluate(() => ({session:window.mergeApp.activeSessionId,
        mode:window.mergeApp.mode, suggested:window.mergeApp.modeSuggested,
        messages:window.mergeApp.messages.map(item => item.text),
        requests:window.mergeHarness.calls.filter(call => ['sendChatMessage', 'createChatSession'].includes(call.name)).length,
      }))
      assert.equal(state.session, target.id)
      assert.equal(state.mode, 'data')
      assert.equal(state.suggested, suggestedMode)
      assert.equal(state.requests, 0)
      assert.ok(state.messages.includes('请根据附件解释导数'))
      assert.match(await page.locator('body').textContent(), /无法自动继续.*原消息.*保留/)
    })
  }

  await providerCase('empty restored QA session switches mode in place and waits for the server response', async page => {
    await prepare(page)
    await page.evaluate(async target => {
      const h = window.mergeHarness
      h.backend.getChatSession = () => ({mode:'qa', messages:[]})
      h.held.sendChatMessage = true
      await window.mergeApp.openSession(target)
    }, target)
    await page.waitForFunction(() => !window.mergeApp.sessionLoading && window.mergeApp.mode === 'qa')
    const modes = page.getByRole('group', {name:'对话模式'})
    await modes.getByRole('button', {name:'数据管理'}).click()
    await page.waitForFunction(() => window.mergeHarness.pending.sendChatMessage?.length === 1)
    assert.equal(await modes.getByRole('button', {pressed:true}).textContent(), '知识答疑')
    assert.equal(await modes.locator('button:disabled').count(), 3)
    const request = await page.evaluate(() => window.mergeHarness.calls.find(c => c.name === 'sendChatMessage').args)
    assert.deepEqual(request.slice(0, 2), [target.id, '已切换到数据管理'])
    assert.deepEqual(request.slice(4, 7), [[], 'data', true])
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.finish('sendChatMessage', h.chatReply({mode:'data', reply:'已切换到「数据管理」模式。请继续。'}))
    })
    await page.waitForFunction(() => !window.mergeApp.botThinking && window.mergeApp.sessionMode === 'data')
    assert.equal(await modes.getByRole('button', {pressed:true}).textContent(), '数据管理')
    assert.equal(await modes.locator('button:enabled').count(), 3)
  })

  await providerCase('history loading guards synchronous context send/retry/edit and UI until questions finish', async page => {
    await prepare(page)
    await page.evaluate(() => window.mergeApp.sendChat('已有消息'))
    await page.waitForFunction(() => window.mergeApp.messages.length === 2)
    await page.evaluate(target => {
      const app = window.mergeApp, h = window.mergeHarness
      h.held.getChatSession = true
      h.held.listQuestions = true
      const messageId = app.messages[0].id
      void app.openSession(target)
      void app.sendChat('不得发送')
      app.retryChat(messageId)
      app.editChat(messageId)
    }, target)
    await page.waitForFunction(() => window.mergeApp.sessionLoading)
    await page.getByRole('textbox', {name:'出题消息'}).fill('加载中草稿')
    assert.equal(await page.getByRole('button', {name:'发送', exact:true}).isDisabled(), true)
    assert.equal(await page.getByRole('group', {name:'对话模式'}).locator('button:disabled').count(), 3)
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'sendChatMessage').length), 1)
    await page.evaluate(() => window.mergeHarness.finish('getChatSession', {mode:'generate', messages:[
      {id:'history-user', role:'user', text:'历史问题'},
      {id:'history-reply', role:'assistant', text:'历史回复', batch_id:'history-batch'},
    ]}))
    await page.waitForFunction(() => window.mergeHarness.pending.listQuestions?.length === 1)
    await page.evaluate(async () => {
      await window.mergeApp.sendChat('仍不得发送')
      window.mergeApp.retryChat('history-user')
    })
    assert.equal(await page.evaluate(() => window.mergeApp.messages.length), 2)
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'sendChatMessage').length), 1)
    await page.evaluate(() => window.mergeHarness.finish('listQuestions', {items:[{id:'history-question'}], total:1}))
    await page.waitForFunction(() => !window.mergeApp.sessionLoading)
    await page.evaluate(() => window.mergeApp.sendChat('继续历史会话'))
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'sendChatMessage').at(-1).args[0]), target.id)
  })

  for (const phase of ['getChatSession', 'listQuestions']) {
    for (const action of ['openSession', 'selectDoc', 'selectKb', 'startNewChat', 'logout']) {
      await providerCase(`late history ${phase} after ${action} cannot restore previous messages/preview or unlock newer loading`, async page => {
        await prepare(page)
        await page.evaluate(({target, phase}) => {
          const h = window.mergeHarness
          h.backend.getChatSession = () => ({mode:'qa', messages:[{role:'assistant', text:'old history', batch_id:'old-batch'}]})
          h.held[phase] = true
          void window.mergeApp.openSession(target)
        }, {target, phase})
        await page.waitForFunction(phase => window.mergeHarness.pending[phase]?.length === 1, phase)
        await page.evaluate(action => {
          const app = window.mergeApp, h = window.mergeHarness
          if (action === 'openSession') {
            h.held.getChatSession = true
            void app.openSession({id:'history-B', bankId:'bank-B', docId:'doc-bank-B', title:'B'})
          }
          if (action === 'selectDoc') app.selectDoc('doc-other')
          if (action === 'selectKb') app.selectKb('bank-B')
          if (action === 'startNewChat') app.startNewChat()
          if (action === 'logout') h.invalidate()
        }, action)
        await settleRender(page)
        const before = await page.evaluate(() => ({messages:window.mergeApp.messages, questions:window.mergeApp.questions,
          session:window.mergeApp.activeSessionId, loading:window.mergeApp.sessionLoading,
          mode:window.mergeApp.mode, sessionMode:window.mergeApp.sessionMode}))
        await page.evaluate(phase => window.mergeHarness.finish(phase,
          phase === 'getChatSession' ? {mode:'qa', messages:[{role:'assistant', text:'late result'}]} : {items:[{id:'late-question'}], total:1}), phase)
        await settleRender(page)
        assert.deepEqual(await page.evaluate(() => ({messages:window.mergeApp.messages, questions:window.mergeApp.questions,
          session:window.mergeApp.activeSessionId, loading:window.mergeApp.sessionLoading,
          mode:window.mergeApp.mode, sessionMode:window.mergeApp.sessionMode})), before)
      })
    }
  }

  await providerCase('switching documents invalidates an open clear confirmation and hides the previous batch while loading', async page => {
    await seed(page)
    await page.evaluate(() => window.mergeApp.setActiveTab('preview'))
    const clear = page.getByRole('button', {name:'一键清空', exact:true})
    const dialog = page.getByRole('dialog', {name:'一键清空'})
    await clear.click()
    const staleError = await page.evaluate(async () => {
      const app = window.mergeApp
      const target = app.previewClearTarget
      window.mergeHarness.held.latestBatch = true
      app.selectDoc('doc-other')
      try { await app.clearQuestions(target); return '' }
      catch (error) { return error.message }
    })
    assert.match(staleError, /题目预览已变化/)
    await page.waitForFunction(() => window.mergeHarness.pending.latestBatch?.length === 1)
    await settleRender(page)
    const duringLoad = await page.evaluate(() => window.mergeApp.questions.map(q => q.id))
    const disabledDuringLoad = await clear.isDisabled()
    await page.evaluate(() => window.mergeHarness.finish('latestBatch', {batch_id:'other-batch', questions:[{id:'other-question'}]}))
    await page.waitForFunction(() => window.mergeApp.questions[0]?.id === 'other-question')
    assert.equal(await dialog.count(), 0, 'the original confirmation must not act on the replacement batch')
    assert.deepEqual(duringLoad, [])
    assert.equal(disabledDuringLoad, true)
    assert.deepEqual(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'batchDeleteQuestions')), [])
    await clear.click()
    await dialog.getByRole('button', {name:'确认清空'}).click()
    await page.waitForFunction(() => window.mergeApp.questions.length === 0)
    assert.deepEqual(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'batchDeleteQuestions').map(c => c.args[0])), [['other-question']])
  })

  await providerCase('clear failure preserves preview, selection and chat; async dialog locks, reports failure and retries once', async page => {
    await seed(page)
    const messages = await page.evaluate(() => window.mergeApp.messages)
    await page.evaluate(() => { window.mergeApp.setActiveTab('preview'); window.mergeHarness.held.batchDeleteQuestions = true })
    await page.getByRole('button', {name:'一键清空', exact:true}).click()
    await page.getByRole('button', {name:'确认清空', exact:true}).click()
    await page.waitForFunction(() => window.mergeHarness.pending.batchDeleteQuestions?.length === 1)
    assert.equal(await page.getByRole('dialog').getAttribute('aria-busy'), 'true')
    assert.equal(await page.getByRole('button', {name:'取消', exact:true}).isDisabled(), true)
    await page.evaluate(() => { void window.mergeApp.clearQuestions(window.mergeApp.previewClearTarget).catch(() => {}) })
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'batchDeleteQuestions').length), 1)
    await page.evaluate(() => window.mergeHarness.pending.batchDeleteQuestions.shift().reject(new Error('合成清空失败')))
    await page.getByRole('alert').filter({hasText:'合成清空失败'}).waitFor()
    assert.equal(await page.evaluate(() => window.mergeApp.questions.length), 1)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.selectedIds), ['preview-result'])
    assert.deepEqual(await page.evaluate(() => window.mergeApp.messages), messages)
    await page.getByRole('button', {name:'确认清空', exact:true}).click()
    await page.waitForFunction(() => window.mergeHarness.pending.batchDeleteQuestions.length === 1)
    await page.evaluate(() => window.mergeHarness.finish('batchDeleteQuestions'))
    await page.waitForFunction(() => !document.querySelector('[role=dialog]'))
    assert.equal(await page.evaluate(() => window.mergeApp.questions.length), 0)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.messages), messages)
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.some(c => c.name === 'deleteChatSession')), false)
  })

  await providerCase('running chat blocks clear at button and context and keeps messages', async page => {
    await seed(page)
    await page.evaluate(() => {
      window.mergeHarness.held.sendChatMessage = true
      void window.mergeApp.sendChat('正在处理')
      window.mergeApp.setActiveTab('preview')
    })
    await page.waitForFunction(() => window.mergeApp.botThinking)
    assert.equal(await page.getByRole('button', {name:'一键清空', exact:true}).isDisabled(), true)
    const error = await page.evaluate(async () => {
      try { await window.mergeApp.clearQuestions(window.mergeApp.previewClearTarget) } catch (error) { return error.message }
    })
    assert.match(error, /正在处理中/)
    assert.equal(await page.evaluate(() => window.mergeApp.questions.length), 1)
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.some(c => c.name === 'batchDeleteQuestions')), false)
  })

  await providerCase('pause waits for server and restores a committed batch before clear', async page => {
    await seed(page)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.held.sendChatMessage = h.held.cancelChat = h.held.getChatTurn = true
      void window.mergeApp.sendChat('等待生成结果')
    })
    await page.waitForFunction(() => window.mergeHarness.pending.sendChatMessage?.length === 1)
    await page.getByRole('button', {name:'暂停', exact:true}).click()
    assert.equal(await page.getByRole('button', {name:'正在暂停', exact:true}).isDisabled(), true)
    assert.equal(await page.getByRole('button', {name:'正在暂停', exact:true}).locator('svg').count(), 1)
    await page.evaluate(() => window.mergeApp.setActiveTab('preview'))
    assert.equal(await page.getByRole('button', {name:'一键清空', exact:true}).isDisabled(), true)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.finish('cancelChat', {status:'done', execution_finished:false, batch_id:'late', result:null})
    })
    await page.waitForFunction(() => window.mergeHarness.pending.getChatTurn?.length === 1)
    assert.equal(await page.getByRole('button', {name:'一键清空', exact:true}).isDisabled(), true)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.finish('getChatTurn', {status:'done', execution_finished:true, batch_id:'late',
        result:h.chatReply({reply:'已完成该轮', batch_id:'late', questions:[{id:'late-question'}]})})
    })
    await page.waitForFunction(() => !window.mergeApp.botThinking
      && window.mergeApp.questions.some(question => question.id === 'late-question'))
    await page.getByRole('button', {name:'一键清空', exact:true}).click()
    await page.getByRole('button', {name:'确认清空', exact:true}).click()
    await page.waitForFunction(() => window.mergeApp.questions.length === 0)
    assert.equal(await page.evaluate(() => window.mergeApp.messages.some(m => m.text === '已完成该轮')), true)
    assert.equal(await page.evaluate(() => window.mergeHarness.calls
      .some(call => call.name === 'batchDeleteQuestions' && call.args[0].includes('late-question'))), true)
  })

  await providerCase('attachment source pause and history discard revoked document binding', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.backend.getChatSession = () => ({mode:'qa', bank_id:null, document_id:null, messages:[
        {role:'user', id:'file', text:'', attachments:[{id:'a', filename:'source.md', kind:'document'}]},
      ]})
      h.backend.latestBatch = () => ({batch_id:'other', questions:[{id:'unrelated'}]})
      h.calls = []
      sessionStorage.setItem('mathcraft:chat-pause:A', JSON.stringify({requestId:'r', sessionId:'mixed',
        bankId:'revoked', docId:'old'}))
      h.generation++
      window.remountMerge()
    })
    await page.waitForFunction(() => window.mergeApp.activeSessionId === 'mixed' && !window.mergeApp.botThinking)
    assert.deepEqual(await page.evaluate(() => [window.mergeApp.selectedKbId, window.mergeApp.selectedDocId,
      window.mergeApp.questions.length, window.mergeHarness.calls.filter(c => c.name === 'latestBatch').length]), ['', '', 0, 1])
    await page.evaluate(() => window.mergeApp.openSession({id:'mixed', bankId:'revoked', docId:'old'}))
    await page.evaluate(() => window.mergeApp.sendChat('继续答疑'))
    assert.deepEqual(await page.evaluate(() => window.mergeHarness.calls.filter(c =>
      ['listDocuments','createChatSession','sendChatMessage'].includes(c.name)).map(c => [c.name,c.args[0]])),
    [['sendChatMessage','mixed']])
  })

  await providerCase('failed pause stays locked and refresh continues the original request', async page => {
    await seed(page)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.held.sendChatMessage = h.held.cancelChat = true
      void window.mergeApp.sendChat('等待暂停确认')
    })
    await page.waitForFunction(() => window.mergeHarness.pending.sendChatMessage?.length === 1)
    await page.getByRole('button', {name:'暂停', exact:true}).click()
    await page.waitForFunction(() => window.mergeHarness.pending.cancelChat?.length === 1)
    await page.evaluate(() => window.mergeHarness.pending.cancelChat.shift().reject(new Error('断连')))
    await page.getByRole('button', {name:'重试暂停', exact:true}).waitFor()
    await page.evaluate(() => window.mergeApp.setActiveTab('preview'))
    assert.equal(await page.getByRole('button', {name:'一键清空', exact:true}).isDisabled(), true)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.backend.latestBatch = () => ({batch_id:'preview-batch', questions:[{id:'preview-result'}]})
      h.generation += 1
      window.remountMerge()
    })
    await page.waitForFunction(() => window.mergeHarness.pending.cancelChat?.length === 1)
    const requestIds = await page.evaluate(() => ({
      sent: window.mergeHarness.calls.filter(call => call.name === 'sendChatMessage').at(-1).args[7],
      paused: window.mergeHarness.calls.filter(call => call.name === 'cancelChat').map(call => call.args[1]),
    }))
    assert.deepEqual(requestIds.paused, [requestIds.sent, requestIds.sent])
    await page.evaluate(() => window.mergeHarness.finish('cancelChat', {
      status:'canceled', execution_finished:true, batch_id:null, result:null,
    }))
    await page.waitForFunction(() => !window.mergeApp.botThinking && window.mergeApp.chatPauseStatus === null)
    assert.equal(await page.evaluate(() => window.mergeApp.questions[0]?.id), 'preview-result')
    assert.equal(await page.evaluate(() => window.mergeApp.docs.some(doc => doc.id === 'doc-bank-A')), true)
  })

  await providerCase('partial clear reconciles each committed chunk and retries only the remaining IDs', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.favoriteRows = [{id:'preview-0'}, {id:'keep-favorite'}]
      h.generation++
      window.remountMerge()
    })
    await page.waitForFunction(() => window.mergeApp.favorites.length === 2)
    await prepare(page)
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.backend.sendChatMessage = () => h.chatReply({questions:Array.from({length:401}, (_, i) => ({id:`preview-${i}`}))})
      await window.mergeApp.sendChat('合成大批题目')
      window.mergeApp.setActiveTab('preview')
      h.held.batchDeleteQuestions = true
    })
    await page.waitForFunction(() => window.mergeApp.questions.length === 401)
    const clear = page.getByRole('button', {name:'一键清空', exact:true})
    const confirm = page.getByRole('button', {name:'确认清空', exact:true})
    await clear.click()
    await confirm.click()
    await page.waitForFunction(() => window.mergeHarness.pending.batchDeleteQuestions?.length === 1)
    await page.evaluate(() => window.mergeHarness.finish('batchDeleteQuestions'))
    await page.waitForFunction(() => window.mergeHarness.pending.batchDeleteQuestions[0]?.args[0][0] === 'preview-200')
    await settleRender(page)
    const remaining = await page.evaluate(() => window.mergeApp.questions.map(question => question.id))
    assert.equal(remaining.length, 201)
    assert.equal(remaining[0], 'preview-200')
    assert.deepEqual(await page.evaluate(() => window.mergeApp.favorites.map(q => q.id)), ['keep-favorite'])
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.held.batchDeleteQuestions = false
      h.pending.batchDeleteQuestions.shift().reject(new Error('synthetic batch failure'))
    })
    await new Promise(resolve => setTimeout(resolve, 100))
    await page.getByRole('alert').filter({hasText:'synthetic batch failure'}).waitFor()
    assert.deepEqual(await page.evaluate(() => window.mergeApp.questions.map(q => q.id)), remaining)
    await clear.click()
    await confirm.click()
    await page.waitForFunction(() => window.mergeApp.questions.length === 0)
    assert.deepEqual(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'batchDeleteQuestions')
      .map(c => [c.args[0][0], c.args[0].length])), [['preview-0', 200], ['preview-200', 200], ['preview-200', 200], ['preview-400', 1]])
  })

  await providerCase('selected deletion snapshots its IDs, locks the dialog, and applies only committed batches', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.mode = 'preview-delete'
      h.favoriteRows = [{id:'selected-0'}, {id:'selected-200'}, {id:'keep'}]
      h.generation++
      window.remountMerge()
    })
    await page.waitForFunction(() => window.mergeApp.favorites.length === 3)
    await prepare(page)
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.backend.sendChatMessage = () => h.chatReply({questions:[
        ...Array.from({length:202}, (_, i) => ({
          id:i === 201 ? 'keep' : 'selected-' + i, type:'blank', stem:'合成题干', options:[], difficulty:'低', score:1,
        })),
      ]})
      h.held.batchDeleteQuestions = true
      await window.mergeApp.sendChat('合成待删题目')
      window.mergeApp.setActiveTab('preview')
    })
    await page.waitForFunction(() => window.mergeApp.questions.length === 202)
    await page.evaluate(() => window.mergeApp.selectAll(window.mergeApp.questions.slice(0, 201).map(q => q.id)))
    const remove = page.getByRole('button', {name:'删除', exact:true}).first()
    const dialog = page.getByRole('dialog', {name:'删除题目', exact:true})
    const confirm = dialog.getByRole('button', {name:'确认删除', exact:true})
    await remove.click()
    await page.evaluate(() => window.mergeApp.toggleSelect('keep'))
    assert.match(await dialog.innerText(), /201 道原题/)
    await confirm.click()
    await page.waitForFunction(() => window.mergeHarness.pending.batchDeleteQuestions?.length === 1)
    await dialog.locator('[disabled]').first().waitFor()
    assert.equal(await dialog.getByRole('button', {name:'取消', exact:true}).isDisabled(), true)
    assert.equal(await dialog.getAttribute('aria-busy'), 'true')
    await dialog.press('Escape')
    assert.equal(await dialog.count(), 1)
    await page.evaluate(() => window.mergeHarness.finish('batchDeleteQuestions'))
    await page.waitForFunction(() => window.mergeHarness.pending.batchDeleteQuestions[0]?.args[0][0] === 'selected-200')
    await settleRender(page)
    assert.deepEqual(await page.evaluate(() => ({
      preview: window.mergeApp.questions.map(q => q.id),
      favorites: window.mergeApp.favorites.map(q => q.id),
      selected: window.mergeApp.selectedIds,
    })), {preview:['selected-200', 'keep'], favorites:['selected-200', 'keep'], selected:['selected-200', 'keep']})
    assert.match(await dialog.innerText(), /201 道原题/)
    await page.evaluate(() => window.mergeHarness.pending.batchDeleteQuestions.shift().reject(new Error('合成第二批失败')))
    await page.getByRole('alert').filter({hasText:'已删除 200 道题目'}).waitFor()
    await dialog.waitFor({state:'hidden'})
    assert.deepEqual(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'batchDeleteQuestions')
      .map(c => [c.args[0][0], c.args[0].length])), [['selected-0', 200], ['selected-200', 1]])
  })

  await providerCase('same-document preview refresh keeps the preview and selection on failure', async page => {
    await seed(page)
    const readPreview = () => page.evaluate(() => ({
      questions:window.mergeApp.questions.map(question => question.id),
      selected:window.mergeApp.selectedIds,
    }))
    const original = {questions:['preview-result'], selected:['preview-result']}
    await page.evaluate(() => {
      window.mergeHarness.held.latestBatch = true
      window.mergeApp.selectDoc('doc-bank-A')
    })
    await page.waitForFunction(() => window.mergeHarness.pending.latestBatch?.length === 1)
    await settleRender(page)
    const whileLoading = await readPreview()
    await page.evaluate(() => {
      window.mergeHarness.pending.latestBatch.shift().reject(new Error('最近批次暂不可用'))
    })
    await page.getByRole('alert').filter({hasText:'最近批次暂不可用'}).waitFor()
    assert.deepEqual(await readPreview(), original, 'a failed refresh must not discard the current preview or its selection')
    assert.deepEqual(whileLoading, original)
    assert.equal(await page.evaluate(() => window.mergeApp.previewClearTarget?.batchId), 'preview-batch')

    await page.evaluate(() => {
      window.mergeApp.selectDoc('doc-bank-A')
      window.mergeApp.selectDoc('doc-bank-A')
      window.mergeHarness.pending.latestBatch.shift().reject(new Error('过期的最近批次错误'))
    })
    await settleRender(page)
    assert.equal(await page.getByRole('alert').filter({hasText:'过期的最近批次错误'}).count(), 0)
    assert.deepEqual(await readPreview(), original)
    await page.evaluate(() => window.mergeHarness.finish('latestBatch', {
      batch_id:'refreshed-batch', questions:[{id:'refreshed-question'}],
    }))
    await page.waitForFunction(() => window.mergeApp.previewClearTarget?.batchId === 'refreshed-batch')
    assert.deepEqual(await readPreview(), {questions:['refreshed-question'], selected:[]})
  })

  await providerCase('empty scoped recovery discards late responses after switching away and back', async page => {
    await seed(page)
    await page.evaluate(async () => {
      const h = window.mergeHarness, app = window.mergeApp
      h.documents['bank-A'] = [h.doc('bank-A'), {...h.doc('bank-A'), id:'doc-other'}]
      await app.refreshKbs()
      h.held.latestBatch = true
      app.selectDoc('doc-bank-A')
      app.selectDoc('doc-other')
      app.selectDoc('doc-bank-A')
    })
    await page.waitForFunction(() => window.mergeHarness.pending.latestBatch?.length === 3)
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.finish('latestBatch', {batch_id:'stale-batch', questions:[{id:'stale-question'}]})
      h.finish('latestBatch', {batch_id:'other-batch', questions:[{id:'other-question'}]})
    })
    await settleRender(page)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.questions.map(q => q.id)), [])
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.finish('latestBatch', {batch_id:null, questions:[]})
      h.backend.sendChatMessage = () => h.chatReply({batch_id:null, questions:[]})
    })
    await settleRender(page)
    await page.evaluate(() => window.mergeApp.sendChat('请继续出题'))
    assert.deepEqual(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'sendChatMessage').at(-1).args[2]), [])
  })

  for (const deliversQuestions of [false, true]) {
    await providerCase(`same-document recovery ${deliversQuestions ? 'cannot replace a delivered batch' : 'survives a follow-up'}`, async page => {
      await selectBank(page)
      await page.evaluate(() => {
        window.mergeHarness.held.latestBatch = true
        window.mergeApp.selectDoc('doc-bank-A')
      })
      await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A'
        && window.mergeHarness.pending.latestBatch?.length === 1)
      await page.evaluate(async delivers => {
        const h = window.mergeHarness
        h.backend.sendChatMessage = () => h.chatReply(delivers
          ? {batch_id:'new-batch', questions:[{id:'new-question'}]}
          : {reply:'请选择题型'})
        await window.mergeApp.sendChat('请出一道题')
        h.finish('latestBatch', {batch_id:'saved-batch', questions:[{id:'saved-question'}]})
        h.backend.sendChatMessage = () => h.chatReply()
      }, deliversQuestions)
      await settleRender(page)
      const expected = deliversQuestions ? 'new-question' : 'saved-question'
      assert.deepEqual(await page.evaluate(() => window.mergeApp.questions.map(q => q.id)), [expected])
      await page.evaluate(() => window.mergeApp.sendChat('请出一道单选题'))
      assert.deepEqual(await page.evaluate(() => window.mergeHarness.calls
        .filter(call => call.name === 'sendChatMessage').at(-1).args[2].map(q => q.id)), [expected])
    })
  }

  await providerCase('switching banks while a clear chunk is in flight never sends the remaining IDs', async page => {
    await prepare(page)
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.backend.sendChatMessage = () => h.chatReply({batch_id:'large-batch', questions:
        Array.from({length:201}, (_, i) => ({id:`large-${i}`}))})
      await window.mergeApp.sendChat('合成大批题目')
    })
    await page.waitForFunction(() => window.mergeApp.questions.length === 201)
    await page.evaluate(() => {
      const h = window.mergeHarness, app = window.mergeApp
      h.held.batchDeleteQuestions = true
      h.clearing = app.clearQuestions(app.previewClearTarget)
    })
    await page.waitForFunction(() => window.mergeHarness.pending.batchDeleteQuestions?.length === 1)
    await selectBank(page, 'bank-B')
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.backend.latestBatch = () => ({batch_id:'bank-b-batch', questions:[{id:'bank-b-question'}]})
      window.mergeApp.selectDoc('doc-bank-B')
    })
    await page.waitForFunction(() => window.mergeApp.questions[0]?.id === 'bank-b-question')
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.held.batchDeleteQuestions = false
      h.finish('batchDeleteQuestions')
      await h.clearing
    })
    assert.deepEqual(await page.evaluate(() => window.mergeHarness.calls.filter(c => c.name === 'batchDeleteQuestions').map(c => c.args[0])),
      [Array.from({length:200}, (_, i) => `large-${i}`)])
    assert.deepEqual(await page.evaluate(() => window.mergeApp.questions.map(q => q.id)), ['bank-b-question'])
  })

  await providerCase('a late same-document batch cannot restore acknowledged deletions', async page => {
    await seed(page)
    await page.evaluate(() => {
      const h = window.mergeHarness, app = window.mergeApp
      h.held.batchDeleteQuestions = h.held.latestBatch = true
      h.clearing = app.clearQuestions(app.previewClearTarget)
    })
    await page.waitForFunction(() => window.mergeHarness.pending.batchDeleteQuestions?.length === 1)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    await page.waitForFunction(() => window.mergeHarness.pending.latestBatch?.length === 1)
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.finish('batchDeleteQuestions')
      await h.clearing
      h.finish('latestBatch', {batch_id:'saved-batch', questions:[{id:'preview-result'}, {id:'survivor'}]})
    })
    await settleRender(page)
    assert.deepEqual(await page.evaluate(() => window.mergeApp.questions.map(q => q.id)), ['survivor'])
  })

  for (const action of ['openSession', 'selectDoc', 'logout']) {
    await providerCase(`clear completion after ${action} cannot erase a newer preview or dialogue`, async page => {
      await seed(page)
      await page.evaluate(() => {
        window.mergeHarness.held.batchDeleteQuestions = true
        void window.mergeApp.clearQuestions(window.mergeApp.previewClearTarget)
      })
      await page.waitForFunction(() => window.mergeHarness.pending.batchDeleteQuestions?.length === 1)
      await page.evaluate(async ({action, target}) => {
        const app = window.mergeApp, h = window.mergeHarness
        if (action === 'openSession') {
          h.backend.getChatSession = () => ({mode:'qa', messages:[{role:'assistant', text:'new session', batch_id:'new-batch'}]})
          h.backend.listQuestions = () => ({items:[{id:'new-question', starred:false}], total:1})
          await app.openSession(target)
        }
        if (action === 'selectDoc') {
          h.backend.latestBatch = () => ({batch_id:'new-batch', questions:[{id:'new-question', starred:false}]})
          app.selectDoc('doc-other')
        }
        if (action === 'logout') h.invalidate()
      }, {action, target})
      await settleRender(page)
      const before = await page.evaluate(() => ({questions:window.mergeApp.questions, messages:window.mergeApp.messages}))
      await page.evaluate(() => window.mergeHarness.finish('batchDeleteQuestions'))
      await settleRender(page)
      assert.deepEqual(await page.evaluate(() => ({questions:window.mergeApp.questions, messages:window.mergeApp.messages})), before)
    })
  }

  await providerCase('history deletion awaits server; failure keeps list and dialog; older list cannot resurrect deletion', async page => {
    await page.evaluate(() => {
      const h = window.mergeHarness
      h.sessions = [{session_id:'history-A', title:'历史 A', bank_id:'bank-A', document_id:'doc-bank-A'}]
      h.generation++
      window.remountMerge()
    })
    await page.waitForFunction(() => window.mergeApp.sessions.length === 1)
    await prepare(page)
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.held.listChatSessions = true
      h.held.deleteChatSession = true
      await window.mergeApp.sendChat('刷新历史列表')
    })
    await page.getByTitle('历史 A（右键删除）').click({button:'right'})
    await page.getByRole('button', {name:'确认删除', exact:true}).click()
    await page.waitForFunction(() => window.mergeHarness.pending.deleteChatSession?.length === 1)
    assert.equal(await page.getByRole('dialog').getAttribute('aria-busy'), 'true')
    assert.equal(await page.evaluate(() => window.mergeApp.sessions.length), 1)
    await page.evaluate(() => window.mergeHarness.pending.deleteChatSession.shift().reject(new Error('合成删除失败')))
    await page.getByRole('alert').filter({hasText:'合成删除失败'}).waitFor()
    assert.equal(await page.evaluate(() => window.mergeApp.sessions.length), 1)
    await page.getByRole('button', {name:'确认删除', exact:true}).click()
    await page.waitForFunction(() => window.mergeHarness.pending.deleteChatSession.length === 1)
    await page.evaluate(() => window.mergeHarness.finish('deleteChatSession'))
    await page.waitForFunction(() => window.mergeApp.sessions.length === 0)
    await page.evaluate(() => {
      const h = window.mergeHarness
      while (h.pending.listChatSessions.length) h.finish('listChatSessions', h.sessions)
    })
    await settleRender(page)
    assert.equal(await page.evaluate(() => window.mergeApp.sessions.length), 0)
  }, 'history')
}
