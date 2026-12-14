/* global window */
import assert from 'node:assert/strict'

export async function runDataAgentCases({ providerCase, selectBank }) {
  const session = {id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'原数据任务'}
  const preview = {
    id:'frozen-preview', action:'update', entity:'papers', entity_label:'试卷', affected:2,
    samples:['旧名称 A', '旧名称 B'], explanation:'按附件名单逐项更名',
    task_id:'original-task', session_id:'session-A', expires_at:'2026-12-08T23:59:00Z',
    targets:[
      {id:'paper-A', expected_name:'旧名称 A', new_name:'新名称 A', version:'version-A'},
      {id:'paper-B', expected_name:'旧名称 B', new_name:'新名称 B', version:'version-B'},
    ],
  }
  await providerCase('data reply keeps server formatting and literal names across a history reload', async page => {
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
    const reply = '共 2 条记录，仅展示当前页。\n1. ID：paper-A；试卷：$A$ <b>原名</b>；路径：C:\\new\\notes\n2. ID：paper-B；试卷：**完整名称**\n结果已截断，请继续查询。'
    await page.evaluate(async reply => {
      const h = window.mergeHarness
      h.backend.sendChatMessage = () => h.chatReply({mode:'data', reply, assistant_message_id:'data-answer'})
      await window.mergeApp.sendChat('查询我的试卷', [], {mode:'data'})
    }, reply)
    const answer = page.locator('.chat-answer').filter({hasText:'共 2 条记录'})
    await answer.waitFor()
    assert.equal(await answer.textContent(), reply)
    assert.equal(await answer.locator('.katex, b, strong').count(), 0)

    await page.evaluate(reply => {
      window.mergeHarness.backend.getChatSession = () => ({mode:'qa', messages:[
        {id:'data-answer', role:'assistant', mode:'data', text:reply},
        {id:'qa-answer', role:'assistant', mode:'qa', text:'公式 $x^2$'},
      ], pending_confirmation:null})
      return window.mergeApp.openSession({id:'session-A', bankId:'bank-A', docId:'doc-bank-A', title:'原数据任务'})
    }, reply)
    assert.equal(await answer.textContent(), reply)
    assert.equal(await answer.locator('.katex, b, strong').count(), 0)
    assert.equal(await page.locator('.chat-answer').filter({hasText:'公式'}).locator('.katex').count(), 1)
  }, 'attachments')

  await providerCase('data confirmation retains the server conflict and frozen preview without submitting twice', async page => {
    await selectBank(page)
    await page.evaluate(() => window.mergeApp.selectDoc('doc-bank-A'))
    await page.waitForFunction(() => window.mergeApp.selectedDocId === 'doc-bank-A')
    await page.evaluate(async () => {
      const h = window.mergeHarness
      h.backend.sendChatMessage = () => h.chatReply({mode:'data', confirm:{
        id:'frozen-preview', action:'update', entity:'papers', entity_label:'试卷', affected:1,
        samples:['原试卷'], new_name:'新试卷', explanation:'仅操作冻结目标',
      }})
      h.backend.confirmChat = () => { throw new window.mergeApiError('试卷版本已变化，请重新预览', 'CONFIRM_VERSION_CONFLICT', 409) }
      await window.mergeApp.sendChat('更名', [], {mode:'data'})
      await window.mergeApp.confirmOperation(true)
    })
    const dialog = page.getByRole('alertdialog', {name:'高危操作确认'})
    const failure = dialog.getByRole('alert')
    await failure.waitFor()
    assert.match(await failure.textContent(), /CONFIRM_VERSION_CONFLICT/)
    assert.match(await failure.textContent(), /试卷版本已变化，请重新预览/)
    assert.equal(await dialog.getByText('新名称：新试卷', {exact:true}).count(), 1)
    assert.equal(await page.evaluate(() => window.mergeApp.pendingConfirm.id), 'frozen-preview')
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'confirmChat').length), 1)
    assert.equal(await page.evaluate(() => window.mergeApp.messages.some(message => message.text === '操作已确认')), false)
  }, 'attachments')

  await providerCase('data frozen preview restores every ID name change and version from the server', async page => {
    await page.evaluate(({session, preview}) => {
      window.mergeHarness.backend.getChatSession = () => ({mode:'data', messages:[], pending_confirmation:preview})
      return window.mergeApp.openSession(session)
    }, {session, preview})
    const dialog = page.getByRole('alertdialog', {name:'高危操作确认'})
    const table = dialog.getByRole('table', {name:'冻结目标及变更'})
    await table.waitFor()
    assert.equal(await table.getByRole('row').count(), 3)
    for (const target of preview.targets) {
      const row = table.getByRole('row').filter({hasText:target.id})
      for (const value of [target.id, target.expected_name, target.new_name, target.version]) {
        assert.equal(await row.getByText(value, {exact:true}).count(), 1)
      }
    }
    assert.equal(await dialog.getByText('原任务：original-task', {exact:true}).count(), 1)
    assert.equal(await dialog.locator('time').getAttribute('datetime'), preview.expires_at)
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'confirmChat').length), 0)
  }, 'attachments')

  await providerCase('data operations distinguish record removal paper deletion and unfavorite in previews and receipts', async page => {
    for (const [operation, label, explanation] of [
      ['remove_record', '移除组卷记录', '仅移除当前组卷记录，保留试卷。'],
      ['delete_paper', '整卷删除', '删除整份试卷及关联记录。'],
      ['remove_favorite', '取消收藏', '仅取消当前账号收藏。'],
    ]) {
      const target = {id:'target-A', expected_name:'冻结原名', version:'version-A'}
      const frozen = {...preview, action:'delete', affected:1, targets:[target], operation, explanation}
      const receipt = {confirm_id:preview.id, task_id:preview.task_id, session_id:session.id,
        targets:[target], reply:'操作已完成', done:true, accepted:true, operation, explanation}
      await page.evaluate(({session, frozen, receipt}) => {
        const h = window.mergeHarness
        h.backend.getChatSession = () => ({mode:'data', messages:[], pending_confirmation:frozen})
        h.backend.confirmChat = () => receipt
        return window.mergeApp.openSession(session)
      }, {session, frozen, receipt})
      const dialog = page.getByRole('alertdialog', {name:'高危操作确认'})
      assert.equal(await dialog.getByRole('cell', {name:label, exact:true}).count(), 1)
      assert.equal(await dialog.getByText(explanation, {exact:true}).count(), 1)
      await dialog.getByRole('button', {name:'同意执行', exact:true}).click()
      const card = page.getByRole('region', {name:'数据操作回执'})
      await card.waitFor()
      assert.equal(await card.getByRole('cell', {name:label, exact:true}).count(), 1)
      assert.equal(await card.getByText(explanation, {exact:true}).count(), 1)
    }
  }, 'attachments')

  await providerCase('data receipt recovers a lost confirmation without another write and stays on its original task', async page => {
    const receipt = {confirm_id:preview.id, task_id:preview.task_id, session_id:session.id,
      targets:preview.targets, done:true, accepted:true, status:'accepted', expires_at:preview.expires_at,
      reply:'两份试卷已改名，名称 $A$ 保持原样。'}
    await page.evaluate(async ({session, preview, receipt}) => {
      const h = window.mergeHarness
      h.backend.getChatSession = () => ({mode:'qa', messages:[], pending_confirmation:preview})
      h.backend.confirmChat = () => { throw new TypeError('提交成功但连接中断') }
      h.backend.readChatConfirmation = () => ({...receipt, task_id:undefined})
      await window.mergeApp.openSession(session)
      await window.mergeApp.confirmOperation(true)
    }, {session, preview, receipt})
    const dialog = page.getByRole('alertdialog', {name:'高危操作确认'})
    assert.equal(await dialog.getByRole('button', {name:'同意执行', exact:true}).isDisabled(), true)
    await dialog.getByRole('button', {name:'查看操作回执'}).click()
    await page.waitForFunction(() => !window.mergeApp.confirmBusy)
    assert.equal(await dialog.count(), 1)
    assert.equal(await dialog.getByRole('alert').filter({hasText:'INVALID_CONFIRM_RESPONSE'}).count(), 1)
    await page.evaluate(receipt => { window.mergeHarness.backend.readChatConfirmation = () => receipt }, receipt)
    await dialog.getByRole('button', {name:'查看操作回执'}).click()
    await page.waitForFunction(() => window.mergeApp.pendingConfirm === null && !window.mergeApp.confirmBusy)
    const card = page.getByRole('region', {name:'数据操作回执'})
    await card.waitFor()
    assert.equal(await card.getByText('原任务：original-task', {exact:true}).count(), 1)
    assert.equal(await card.getByText('会话：session-A', {exact:true}).count(), 1)
    assert.equal(await card.getByText('操作回执 · 已执行', {exact:true}).count(), 1)
    assert.equal(await page.evaluate(() => window.mergeApp.sessionMode), 'qa')
    assert.deepEqual(await page.evaluate(() => window.mergeHarness.calls
      .filter(call => ['confirmChat','readChatConfirmation'].includes(call.name))
      .map(call => [call.name, ...call.args.slice(0, call.name === 'confirmChat' ? 3 : 2)])), [
      ['confirmChat', session.id, preview.id, true], ['readChatConfirmation', session.id, preview.id],
      ['readChatConfirmation', session.id, preview.id],
    ])
    await page.evaluate(({session, receipt}) => {
      window.mergeHarness.backend.getChatSession = () => ({mode:'qa', pending_confirmation:null, messages:[
        {id:'saved-receipt', role:'assistant', text:receipt.reply, data_receipt:receipt},
      ]})
      return window.mergeApp.openSession(session)
    }, {session, receipt})
    assert.equal(await card.count(), 1)
    assert.equal(await card.getByText('原任务：original-task', {exact:true}).count(), 1)
    assert.equal(await page.locator('.chat-answer').textContent(), receipt.reply)
  }, 'attachments')

  await providerCase('data pending receipt keeps the frozen preview and re-enables the user decision', async page => {
    await page.evaluate(async ({session, preview}) => {
      const h = window.mergeHarness
      h.backend.getChatSession = () => ({mode:'data', messages:[], pending_confirmation:preview})
      h.backend.confirmChat = () => { throw new TypeError('连接中断') }
      h.backend.readChatConfirmation = () => ({confirm_id:preview.id, task_id:preview.task_id,
        session_id:session.id, targets:preview.targets, done:false, accepted:null, status:'pending',
        expires_at:preview.expires_at, reply:'审批仍待用户决定'})
      await window.mergeApp.openSession(session)
      await window.mergeApp.confirmOperation(true)
    }, {session, preview})
    const dialog = page.getByRole('alertdialog', {name:'高危操作确认'})
    await dialog.getByRole('button', {name:'查看操作回执'}).click()
    await page.waitForFunction(() => !window.mergeApp.confirmBusy && !window.mergeApp.confirmReceiptUnconfirmed)
    assert.equal(await dialog.getByRole('button', {name:'同意执行', exact:true}).isEnabled(), true)
    assert.equal(await dialog.getByRole('alert').filter({hasText:'审批仍待用户决定'}).count(), 1)
    assert.equal(await page.getByRole('region', {name:'数据操作回执'}).count(), 0)
    assert.equal(await page.evaluate(() => window.mergeHarness.calls.filter(call => call.name === 'confirmChat').length), 1)
  }, 'attachments')

  await providerCase('data receipt API reads the original approval and rejects foreign receipts without hiding server errors', async page => {
    const actual = await page.evaluate(async ({session, preview}) => {
      const h = window.mergeHarness
      const receipt = {confirm_id:preview.id, task_id:preview.task_id, session_id:session.id,
        targets:preview.targets, reply:'原任务回执', done:true, accepted:true, status:'accepted', expires_at:preview.expires_at,
        operation:'remove_record', explanation:'仅移除组卷记录，保留试卷。'}
      h.backend.request = () => receipt
      const result = await window.mergeChatTransport.readChatConfirmation(session.id, preview.id)
      const request = h.calls.filter(call => call.name === 'request').at(-1)
      const failures = []
      for (const patch of [{confirm_id:'another-approval'}, {session_id:'another-session'}]) {
        h.backend.request = () => ({...receipt, ...patch})
        try { await window.mergeChatTransport.readChatConfirmation(session.id, preview.id) }
        catch (error) { failures.push(error.code) }
      }
      h.backend.request = () => ({...receipt, accepted:null})
      try { await window.mergeChatTransport.confirmChat(session.id, preview.id, true) }
      catch (error) { failures.push(error.code) }
      h.backend.request = () => { throw new window.mergeApiError('服务端版本冲突', 'CONFIRM_VERSION_CONFLICT', 409) }
      try { await window.mergeChatTransport.confirmChat(session.id, preview.id, true) }
      catch (error) { failures.push([error.code, error.message, error.status]) }
      return {result, path:request.args[0], method:request.args[1]?.method ?? 'GET', failures}
    }, {session, preview})
    assert.equal(actual.path, '/api/chat/sessions/session-A/confirm/frozen-preview')
    assert.equal(actual.method, 'GET')
    assert.equal(actual.result.task_id, preview.task_id)
    assert.equal(actual.result.operation, 'remove_record')
    assert.equal(actual.result.explanation, '仅移除组卷记录，保留试卷。')
    assert.deepEqual(actual.failures, ['INVALID_CONFIRM_RESPONSE', 'INVALID_CONFIRM_RESPONSE', 'INVALID_CONFIRM_RESPONSE',
      ['CONFIRM_VERSION_CONFLICT', '服务端版本冲突', 409]])
  }, 'attachments')
}
