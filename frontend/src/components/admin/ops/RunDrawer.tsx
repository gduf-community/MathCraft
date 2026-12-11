import { useCallback, useEffect, useId, useRef } from 'react'
import { createPortal } from 'react-dom'
import type { OpsClient, OpsModelDiagnostic, OpsRunDetail } from '../../../types/ops'
import {
  OpsBadge, OpsCard, OpsFacts, OpsFeedback, OpsMetaNotice,
  opsButtonClass, opsLabel, opsNumber, opsTime, trapOpsDialogFocus,
} from './OpsShared'
import { useOpsQuery } from './useOpsQuery'

interface RunDrawerProps { client: OpsClient; runId: string; onClose: () => void }

const reasons = {
  model_error: '模型调用失败', http: '模型服务返回 HTTP 错误', timeout: '模型请求超时',
  connection: '模型服务连接失败', invalid_json: '模型输出不符合 JSON 格式',
  context_limit: '超过模型上下文长度限制', missing_key: '缺少模型密钥',
  image_unsupported: '模型不支持图片输入', invalid_termination: '模型未按预期结束',
  turn_budget_exceeded: '达到模型调用轮数上限',
  candidate_schema: '候选题格式校验失败', no_candidates: '未生成候选题',
} satisfies Record<OpsModelDiagnostic['kind'], string>
const stageLabels = {
  planning: '需求规划', candidate: '候选题生成', refill: '补题', question_turn: '对话出题',
  chat: '对话', execution: '任务执行',
}
const sourceLabels = { personal: '个人配置', platform: '平台配置', deployment: '部署配置' }
const finishLabels = {
  stop: '正常停止', length: '达到输出长度上限', tool_calls: '调用工具',
  content_filter: '内容过滤', function_call: '调用函数',
}
const formatLabels = {
  truncated: '输出已截断', invalid_syntax: 'JSON 语法错误', top_level_non_object: '顶层值应为对象',
  schema_mismatch: '字段结构不符合要求', empty_candidates: '候选题列表为空',
}
const providerLabels = {
  invalid_api_key: '密钥无效', insufficient_quota: '配额不足', insufficient_balance: '余额不足',
  rate_limit_exceeded: '请求超过限流阈值', context_length_exceeded: '超过上下文长度限制',
  invalid_request_error: '请求无效', authentication_error: '身份验证失败',
  rate_limit_error: '请求被限流', server_error: '服务端错误', invalid_value: '参数值无效',
  unsupported_parameter: '参数不受支持', model_not_found: '找不到模型', messages: '消息',
  model: '模型', max_tokens: '最大输出长度', response_format: '响应格式', tools: '工具', other: '其他',
} satisfies Record<NonNullable<OpsModelDiagnostic['provider_code']>, string>

function providerLabel(value: OpsModelDiagnostic['provider_code']) {
  return value && `${providerLabels[value]}（${value}）`
}

function DiagnosticFacts({ diagnostic }: { diagnostic: OpsModelDiagnostic }) {
  const { kind, stage, source, finish_reason, response_shape } = diagnostic
  const shape = Object.entries(response_shape).map(([field, type]) => `${field}: ${type}`).join('、')
  const facts: [string, string | null][] = [
    ['错误原因', reasons[kind]], ['供应商错误码', providerLabel(diagnostic.provider_code)],
    ['调用阶段', stage && stageLabels[stage]], ['客户端', diagnostic.client?.toUpperCase() ?? null],
    ['配置来源', source && sourceLabels[source]], ['使用回退配置', diagnostic.fallback ? '是' : '否'],
    ['HTTP 状态码', diagnostic.http_status?.toString() ?? null],
    ['供应商错误类型', providerLabel(diagnostic.provider_type)],
    ['相关参数', providerLabel(diagnostic.provider_param)],
    ['结束原因', finish_reason && finishLabels[finish_reason]],
    ['格式错误', diagnostic.format_error && formatLabels[diagnostic.format_error]],
    ['JSON 错误字符偏移', diagnostic.json_error_position?.toString() ?? null],
    ['脱敏结构片段', diagnostic.response_fragment],
    ['模型指纹', diagnostic.model_ref], ['请求指纹', diagnostic.request_ref], ['响应结构', shape || null],
  ]
  return <OpsFacts items={facts.filter(([, value]) => value !== null)} />
}

function DiagnosticCard({ detail }: { detail: OpsRunDetail }) {
  const { model_diagnostic: terminal, model_observations: observations = [], diagnostics_truncated } = detail
  if (!terminal && !observations.length && !diagnostics_truncated) return null
  return <OpsCard title="模型诊断">
    {terminal && <div className="mb-3">
      <h4 className="mb-2 text-sm font-semibold">终止原因</h4>
      <DiagnosticFacts diagnostic={terminal} />
    </div>}
    {observations.length > 0 && <>
      <h4 className="text-sm font-semibold">运行中观测到的错误</h4>
      {observations.map(observation => <details key={JSON.stringify(observation)} className="mt-2">
        <summary tabIndex={0} className="cursor-pointer text-sm">
          {observation.stage && `${stageLabels[observation.stage]} · `}{reasons[observation.kind]}
        </summary>
        <div className="mt-2"><DiagnosticFacts diagnostic={observation} /></div>
      </details>)}
    </>}
    {diagnostics_truncated && <p className="mt-2 text-sm text-ink-2">观测记录已截断，仅展示已保留的错误。</p>}
  </OpsCard>
}

/** 原生模态框隔离背景；关闭后恢复原页面焦点与滚动。 */
export function RunDrawer({ client, runId, onClose }: RunDrawerProps) {
  const dialog = useRef<HTMLDialogElement>(null), closeButton = useRef<HTMLButtonElement>(null)
  const titleId = useId(), descriptionId = useId()
  const load = useCallback((signal: AbortSignal) => client.getRun(runId, signal), [client, runId])
  const result = useOpsQuery(load)
  const run = result.data?.run
  useEffect(() => {
    const element = dialog.current
    if (!element) return
    const previousFocus = document.activeElement, previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    element.showModal(); closeButton.current?.focus({ preventScroll: true })
    return () => {
      element.close(); document.body.style.overflow = previousOverflow
      if (previousFocus instanceof HTMLElement && previousFocus.isConnected) previousFocus.focus({ preventScroll: true })
    }
  }, [])
  return createPortal(<dialog ref={dialog} aria-labelledby={titleId} aria-describedby={descriptionId}
    aria-modal="true" tabIndex={-1} onKeyDown={trapOpsDialogFocus}
    onCancel={event => { event.preventDefault(); onClose() }}
    className="fixed inset-y-0 right-0 left-auto m-0 h-dvh max-h-none w-full max-w-2xl border-l border-line bg-page p-0 text-ink shadow-xl backdrop:bg-ink/40">
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex shrink-0 items-start justify-between gap-3 border-b border-line bg-white p-4 sm:p-5">
        <div className="min-w-0"><h2 id={titleId} className="text-lg font-semibold">运行详情</h2>
          <p className="mt-1 break-all text-sm text-ink-2">{runId}</p>
          <p id={descriptionId} className="mt-1 text-xs text-ink-2">只读运行摘要，按 Escape 关闭。</p>
        </div>
        <button ref={closeButton} type="button" onClick={onClose} className={opsButtonClass} aria-label="关闭运行详情">关闭</button>
      </header>
      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto overscroll-contain p-4 sm:p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-xs text-ink-2">每 15 秒刷新；页面隐藏时暂停。</p>
          <button type="button" className={opsButtonClass} onClick={result.refresh} disabled={result.loading}>刷新详情</button>
        </div>
        <OpsFeedback {...result} hasData={!!result.data} onRetry={result.refresh} />
        <OpsMetaNotice meta={result.data} lastSuccess={result.lastSuccess} />
        {run && <>
          <OpsCard title="运行结果" action={<OpsBadge value={run.status} />}>
            <OpsFacts items={[
              ['请求数量', opsNumber(run.requested_count)], ['已保存数量', opsNumber(run.delivered_count)],
              ['错误分类', run.error_code ? `${opsLabel(run.error_code)}（${run.error_code}）` : '无错误分类'],
            ]} />
            <p className="mt-3 text-xs text-ink-2">批次已保存只表示保存事实，不表示题量达标或数学质量通过。未知数量保留未知。</p>
          </OpsCard>
          {result.data && <DiagnosticCard detail={result.data} />}
          <OpsCard title="业务关联"><OpsFacts items={[
            ['归属账号', run.owner_user_id], ['入口', opsLabel(run.entrypoint)],
            ['会话 ID', run.session_id ?? '未知／不适用'], ['任务 ID', run.task_id ?? '未知／不适用'],
            ['题库 ID', run.bank_id ?? '未知'], ['文档 ID', run.document_id ?? '未知'],
            ['批次 ID', run.batch_id ?? '尚未确认'],
          ]} /></OpsCard>
          <OpsCard title="运行时间"><OpsFacts items={[
            ['受理时间', opsTime(run.accepted_at)], ['开始时间', opsTime(run.started_at)],
            ['结束时间', opsTime(run.finished_at)], ['最后观测时间', opsTime(run.last_observed_at)],
          ]} /><p className="mt-3 text-xs text-ink-2">最后观测时间不表示心跳；时间缺失不据此推断失败。</p></OpsCard>
        </>}
      </div>
    </div>
  </dialog>, document.body)
}
