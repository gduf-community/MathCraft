/* eslint-disable react-refresh/only-export-components -- 运行页面共用的格式化函数与展示组件。 */
import { Alert, Button, Card, Flex, Input, Select, Skeleton, Tag, Typography } from 'antd'
import { useId, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import { opsEntrypoints, opsStatuses } from '../../../types/ops'
import type { OpsFilters as Filters, OpsMeta, OpsWindow } from '../../../types/ops'

const labels: Record<string, string> = {
  accepted: '已受理', running: '运行中', completed: '已完成', failed: '失败',
  canceled: '已取消', unknown: '未知', parameterized: '快速出题', conversation: '对话出题',
  NEED_CONFIRM: '需要确认', MODEL_ERROR: '模型错误', RETRIEVAL_ERROR: '检索错误',
  GENERATION_ERROR: '生成错误', NO_PERSISTABLE_QUESTIONS: '没有可保存题目',
  PERSISTENCE_ERROR: '保存错误', TASK_SUBMISSION_ERROR: '任务提交错误',
  EXECUTION_ERROR: '执行错误', USER_CANCELED: '用户取消', EXECUTION_INTERRUPTED: '执行中断',
  OUTCOME_UNKNOWN: '结果不明', UNKNOWN: '错误分类未知',
}
export function opsLabel(value: string | null | undefined): string { return value ? labels[value] ?? '未知' : '未知' }
export function opsNumber(value: number | null | undefined): string {
  return value == null ? '未知' : value.toLocaleString('zh-CN')
}
export function opsTime(value: string | null | undefined): string {
  if (!value) return '未知'
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? date.toLocaleString('zh-CN', { hour12: false }) : '未知'
}
export function OpsBadge({ value }: { value: string | null }) {
  const colors: Record<string, string> = { completed: 'success', failed: 'error', running: 'processing', accepted: 'cyan' }
  return <Tag variant="filled" color={colors[value ?? '']}>{opsLabel(value)}</Tag>
}
export function OpsCard({ title, children, action }: { title: string; children: ReactNode; action?: ReactNode }) {
  return <Card style={{ minWidth: 0, borderRadius: 8 }} styles={{ body: { padding: '20px 24px' } }}>
    <Flex wrap align="center" justify="space-between" gap={8} style={{ marginBottom: 20 }}>
      <h3 style={{ fontSize: 16, fontWeight: 600 }}>{title}</h3>{action}
    </Flex>{children}
  </Card>
}
export function OpsFacts({ items }: { items: [string, ReactNode][] }) {
  return <dl className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
    {items.map(([label, value]) => <div key={label} className="min-w-0">
      <dt><Typography.Text type="secondary">{label}</Typography.Text></dt>
      <dd className="mt-1 rounded-md border border-slate-200 px-3 py-2 [overflow-wrap:anywhere]">{value}</dd>
    </div>)}
  </dl>
}
export function OpsFeedback({ loading, error, hasData, onRetry }: {
  loading: boolean; error: string; hasData: boolean; onRetry: () => void
}) {
  if (loading && !hasData) return <Skeleton active aria-label="正在加载运行数据" />
  if (!error) return null
  return <Alert showIcon type="error" title={(hasData ? '刷新失败，以下为上次成功加载的旧数据。' : '无法加载运行数据。') + error}
    action={<Button onClick={onRetry}>重试查询</Button>} />
}
export function OpsMetaNotice({ meta, lastSuccess }: { meta: OpsMeta | null; lastSuccess?: string | null }) {
  return meta && <Typography.Text type="secondary" style={{ fontSize: 12 }}>数据时间：{opsTime(meta.generated_at)}
    {lastSuccess && <> · 最近加载成功：{opsTime(lastSuccess)}</>} · 本地时间</Typography.Text>
}
export function OpsWindowNotice({ window }: { window: OpsWindow }) {
  return <Typography.Text type="secondary" style={{ fontSize: 12 }}>
    受理时间：{opsTime(window.from)} — {opsTime(window.to)}（不含结束时间）
  </Typography.Text>
}
function localInput(value: string | undefined): string {
  if (!value) return ''
  const date = new Date(value)
  if (!Number.isFinite(date.getTime())) return ''
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, -1)
}
const idFields = [
  ['owner_user_id', '归属账号 ID'], ['session_id', '会话 ID'], ['task_id', '任务 ID'], ['batch_id', '批次 ID'],
] as const

/** 草稿应用后才发查询；自定义时间转成带时区 ISO，不附加旧方案的时间上限。 */
export function OpsFilters({ query, onApply }: { query: Filters; onApply: (query: Filters) => void }) {
  const formId = useId()
  const [expanded, setExpanded] = useState(Boolean(query.owner_user_id || query.session_id || query.batch_id || query.from))
  const [draft, setDraft] = useState({
    owner_user_id: query.owner_user_id ?? '', session_id: query.session_id ?? '',
    task_id: query.task_id ?? '', batch_id: query.batch_id ?? '',
    status: query.status ?? '', entrypoint: query.entrypoint ?? '',
  })
  const [range, setRange] = useState(query.from || query.to ? 'custom' : '24h')
  const [from, setFrom] = useState(localInput(query.from)), [to, setTo] = useState(localInput(query.to))
  const [error, setError] = useState('')
  function apply(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const next: Filters = {}
    for (const [key] of idFields) {
      const value = draft[key].trim()
      if (value && !/^[A-Za-z0-9_.:-]{1,128}$/.test(value)) {
        setError('ID 须为 1–128 位英文字母、数字或 _ . : -。'); return
      }
      if (value) next[key] = value
    }
    next.status = opsStatuses.find(value => value === draft.status)
    next.entrypoint = opsEntrypoints.find(value => value === draft.entrypoint)
    if (range === 'custom') {
      const start = Date.parse(from), end = Date.parse(to)
      if (!Number.isFinite(start) || !Number.isFinite(end) || start >= end) {
        setError('请选择有效起止时间，开始须早于结束。'); return
      }
      next.from = new Date(start).toISOString(); next.to = new Date(end).toISOString()
    } else {
      const end = Date.now(), duration = range === '1h' ? 3_600_000 : range === '7d' ? 604_800_000 : 86_400_000
      next.from = new Date(end - duration).toISOString(); next.to = new Date(end).toISOString()
    }
    setError(''); onApply(next)
  }
  function idInput([key, label]: typeof idFields[number]) {
    return <div key={key} className="min-w-0">
      <label htmlFor={formId + key}>{key === 'task_id' ? '任务编号' : label}</label>
      <Input size="large" id={formId + key} aria-label={label} value={draft[key]} maxLength={128}
        autoComplete="off" placeholder={key === 'task_id' ? '输入任务编号' : '精确匹配'}
        onChange={event => setDraft({ ...draft, [key]: event.target.value })} />
    </div>
  }
  return <Card style={{ borderRadius: 8 }} styles={{ body: { padding: '20px 24px 24px' } }}>
    <form onSubmit={apply} aria-label="运行筛选" className="flex flex-col gap-4 text-slate-500 [&_label]:mb-1 [&_label]:block">
      <div className="grid items-end gap-4 sm:grid-cols-2 xl:grid-cols-[3fr_2fr_2fr_auto]">
        {idInput(idFields[2])}
        {([['entrypoint', '出题入口', opsEntrypoints], ['status', '运行状态', opsStatuses]] as const)
          .map(([key, label, values]) => <div key={key}>
            <label htmlFor={formId + key}>{label}</label>
            <Select size="large" id={formId + key} style={{ width: '100%' }} value={draft[key]}
              options={[{ value: '', label: '全部' }, ...values.map(value => ({ value, label: opsLabel(value) }))]}
              onChange={value => setDraft({ ...draft, [key]: value })} />
          </div>)}
        <Flex wrap gap={8} justify="end">
          <Button type="link" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
            {expanded ? '收起筛选' : '更多筛选'}
          </Button>
          <Button style={{ minWidth: 86 }} aria-label="重置查询" onClick={() => {
            setDraft({ owner_user_id: '', session_id: '', task_id: '', batch_id: '', status: '', entrypoint: '' })
            setRange('24h'); setFrom(''); setTo(''); setError(''); onApply({})
          }}>重置</Button>
          <Button style={{ minWidth: 86 }} aria-label="应用筛选" type="primary" htmlType="submit">查询</Button>
        </Flex>
      </div>
      {expanded && <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <div>
          <label htmlFor={formId + 'range'}>时间窗口</label>
          <Select id={formId + 'range'} style={{ width: '100%' }} value={range} onChange={setRange}
            options={[{ value: '1h', label: '近 1 小时' }, { value: '24h', label: '近 24 小时' },
              { value: '7d', label: '近 7 天' }, { value: 'custom', label: '自定义' }]} />
        </div>
        {idFields.filter(([key]) => key !== 'task_id').map(idInput)}
        {range === 'custom' && <>
          <label className="min-w-0 xl:col-span-2">开始时间（本地，包含）
            <Input type="datetime-local" step="0.001" required value={from} onChange={e => setFrom(e.target.value)} />
          </label>
          <label className="min-w-0 xl:col-span-2">结束时间（本地，不包含）
            <Input type="datetime-local" step="0.001" required value={to} onChange={e => setTo(e.target.value)} />
          </label>
        </>}
      </div>}
      {error && <Alert type="error" title={error} />}
    </form>
  </Card>
}
