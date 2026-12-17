import { useCallback, useRef, useState } from 'react'
import { opsEntrypoints } from '../../../types/ops'
import type { OpsClient, OpsFilters as Filters, OpsRun, OpsWindow } from '../../../types/ops'
import {
  OpsBadge, OpsCard, OpsFeedback, OpsFilters, OpsMetaNotice, OpsWindowNotice,
  opsLabel, opsNumber, opsTime,
} from './OpsShared'
import { useOpsQuery } from './useOpsQuery'

import { ProTable } from '@ant-design/pro-components'
import { Button, Card, Flex, Progress, Select, Statistic, Typography } from 'antd'

function RunTable({ runs, onOpenRun }: { runs: OpsRun[]; onOpenRun: (id: string) => void }) {
  return <ProTable<OpsRun> rowKey="run_id" dataSource={runs} search={false} options={false}
    toolBarRender={false} cardBordered={false} cardProps={false} pagination={false} size="middle"
    scroll={{ x: 760 }} locale={{ emptyText: '当前筛选下没有匹配记录' }}
    columns={[
      { title: '运行编号', dataIndex: 'run_id', ellipsis: true },
      { title: '入口', render: (_, run) => opsLabel(run.entrypoint) },
      { title: '发起人', dataIndex: 'owner_user_id', ellipsis: true },
      { title: '交付 / 请求', render: (_, run) => opsNumber(run.delivered_count) + ' / ' + opsNumber(run.requested_count) },
      { title: '状态', render: (_, run) => <OpsBadge value={run.status} /> },
      { title: '操作', render: (_, run) => <Button type="link" size="small" aria-label={'查看运行 ' + run.run_id}
        onClick={() => onOpenRun(run.run_id)}>查看详情</Button> },
    ]} />
}

function trendBins(runs: OpsRun[], window: OpsWindow) {
  const start = Date.parse(window.from)
  const span = (Date.parse(window.to) - start) / 7
  const bins = Array.from({ length: 7 }, (_, i) => ({ time: start + i * span, count: 0 }))
  for (const run of runs) {
    const bin = bins[Math.floor((Date.parse(run.accepted_at) - start) / span)]
    if (bin) bin.count++
  }
  return { bins, span, max: Math.max(1, ...bins.map(bin => bin.count)) }
}

function RecentCharts({ runs, window }: { runs: OpsRun[]; window: OpsWindow }) {
  const { bins, span, max } = trendBins(runs, window)
  const sample = '最近 ' + runs.length + ' 条'
  return <div className="grid min-w-0 gap-4 lg:grid-cols-[minmax(0,1.85fr)_minmax(0,1fr)]">
    <OpsCard title="出题运行趋势" action={<Typography.Text type="secondary">{sample}</Typography.Text>}>
      <div className="flex h-48 items-end justify-around border-b border-slate-200 bg-[repeating-linear-gradient(0deg,transparent,transparent_47px,#edf1f7_47px,#edf1f7_48px)]">
        {bins.map(({ time, count }, i) => <div key={time} className="flex w-1/7 flex-col items-center text-xs text-slate-500"
          title={opsTime(new Date(time).toISOString()) + ' 起 · ' + count + ' 条'}>
          {count}
          <div className="mt-1 w-2/3 max-w-10 rounded-t" style={{ height: 132 * count / max,
            background: i === 6 ? '#1677ff' : '#85baff' }} />
          <span className="mt-2 whitespace-nowrap text-[10px] sm:text-xs">
            {new Date(time).toLocaleString('zh-CN', span >= 86400000
              ? { month: '2-digit', day: '2-digit' } : { hour: '2-digit', minute: '2-digit', hour12: false })}
          </span>
        </div>)}
      </div>
    </OpsCard>
    <OpsCard title="运行入口分布" action={<Typography.Text type="secondary">{sample}</Typography.Text>}>
      {opsEntrypoints.map((entry, index) => {
        const count = runs.filter(run => run.entrypoint === entry).length
        const percent = Math.round(count * 100 / runs.length)
        return <div key={entry} className="mb-5">
          <Flex justify="space-between">{opsLabel(entry)}<span>{percent}%</span></Flex>
          <Progress percent={percent} showInfo={false} size="small" strokeColor={index ? '#4cbdb9' : '#1677ff'} />
        </div>
      })}
    </OpsCard>
  </div>
}

export function OpsOverviewPanel({ client, onOpenRuns, onOpenRun }: {
  client: OpsClient; onOpenRuns: (query?: Filters) => void; onOpenRun: (id: string) => void
}) {
  const [query, setQuery] = useState<Filters>({})
  const load = useCallback((signal: AbortSignal) => client.getOverview(query, signal), [client, query])
  const result = useOpsQuery(load)
  const data = result.data
  const cohort: Filters = data ? { ...query, from: data.window.from, to: data.window.to } : query
  const counts = data?.status_counts
  return <section className="flex min-w-0 flex-col gap-4" aria-label="出题运行概览">
    <OpsFeedback {...result} hasData={!!data} onRetry={result.refresh} />
    {data && counts && <>
      <div className="grid grid-cols-2 gap-4 xl:grid-cols-4">
        {([['运行总数', undefined, '按受理时间统计'], ['已完成', 'completed', data.total_runs
          ? '完成率 ' + (100 * counts.completed / data.total_runs).toFixed(2) + '%' : '暂无运行'],
          ['运行中', 'running', '查看运行记录'], ['失败', 'failed', '查看运行记录']] as const)
          .map(([title, status, note]) => {
            const { bins, max } = trendBins(data.recent_runs.filter(run => !status || run.status === status), data.window)
            return <button key={title} type="button" className="min-w-0 text-left"
            aria-label={title + ' ' + (status ? counts[status] : data.total_runs)}
            onClick={() => onOpenRuns(status ? { ...cohort, status } : cohort)}>
            <Card hoverable style={{ borderRadius: 8 }} styles={{ body: { padding: 18 } }}>
              <Statistic title={title} value={status ? counts[status] : data.total_runs}
                styles={{ content: { fontSize: 28, fontWeight: 600, overflowWrap: 'anywhere' } }} />
              <Flex wrap align="end" justify="space-between" gap={4}>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>{note}</Typography.Text>
                <div className="flex h-6 items-end gap-1" title="最近运行样本分布">
                  {bins.map(({ time, count }, i) => <span key={time} style={{ width: 5, borderRadius: 2,
                    background: i === 6 ? '#1677ff' : '#b3d4ff', height: count * 24 / max }} />)}
                </div>
              </Flex>
            </Card>
          </button>
          })}
      </div>
      {!!data.recent_runs.length && <RecentCharts runs={data.recent_runs} window={data.window} />}
    </>}
    <OpsCard title="最近运行" action={<Flex wrap gap={8}>
      <Button loading={result.loading} onClick={result.refresh}>刷新概览</Button>
      <Button type="link" onClick={() => onOpenRuns(cohort)}>查看全部 →</Button>
    </Flex>}>
      {data && <RunTable runs={data.recent_runs} onOpenRun={onOpenRun} />}
      {counts && <Flex wrap gap={8} style={{ marginTop: 12 }}>
        {(['accepted', 'canceled', 'unknown'] as const).map(status =>
          <Button key={status} size="small" onClick={() => onOpenRuns({ ...cohort, status })}>
            {opsLabel(status)} {counts[status]}
          </Button>)}
      </Flex>}
    </OpsCard>
    <OpsFilters key={JSON.stringify(query)} query={query} onApply={setQuery} />
    {data && <OpsWindowNotice window={data.window} />}
    <OpsMetaNotice meta={data} lastSuccess={result.lastSuccess} />
    <p className="text-xs text-slate-500">已完成仅表示批次已保存。每 15 秒刷新，页面隐藏时暂停。</p>
  </section>
}
interface RunsProps { client: OpsClient; initialQuery?: Filters; onOpenRun: (id: string) => void }
export function RunsPanel({ client, initialQuery, onOpenRun }: RunsProps) {
  const [query, setQuery] = useState<Filters>(initialQuery ?? {})
  const [limit, setLimit] = useState(20), [offset, setOffset] = useState(0)
  const [paging, setPaging] = useState(false)
  const anchor = useRef<OpsWindow | null>(null)
  const load = useCallback(async (signal: AbortSignal) => {
    const window = paging ? anchor.current : null
    const result = await client.listRuns({ ...query,
      ...(window ? { from: window.from, to: window.to } : {}), limit, offset }, signal)
    if (!signal.aborted) anchor.current = result.window
    return result
  }, [client, query, limit, offset, paging])
  const result = useOpsQuery(load, paging ? 0 : 15000)
  const data = result.data
  const apply = (next: Filters) => { anchor.current = null; setPaging(false); setOffset(0); setQuery(next) }
  const refresh = () => { if (paging) { setPaging(false); setOffset(0) } else result.refresh() }
  return <section className="flex min-w-0 flex-col gap-4" aria-label="出题运行列表">
    <OpsFilters key={JSON.stringify(query)} query={query} onApply={apply} />
    <OpsFeedback {...result} hasData={!!data} onRetry={result.refresh} />
    <OpsCard title="出题运行记录" action={<Button disabled={result.loading} onClick={refresh}>刷新第一页</Button>}>
      {data && <RunTable runs={data.items} onOpenRun={onOpenRun} />}
      <Flex wrap align="center" justify="space-between" gap={12} style={{ marginTop: 24 }}>
        <Typography.Text type="secondary">第 {Math.floor(offset / limit) + 1} 页{data && ' · 本页 ' + data.items.length + ' 条'}</Typography.Text>
        <Flex wrap gap={8}>
          <Select aria-label="每页数量" value={limit} options={[20, 50, 100].map(value => ({ value, label: value + ' 条/页' }))}
            onChange={value => { setPaging(false); setOffset(0); setLimit(value) }} />
          <Button disabled={result.loading || offset === 0}
            onClick={() => { setPaging(true); setOffset(value => Math.max(0, value - limit)) }}>上一页</Button>
          <Button type="primary" disabled={result.loading || !data?.page.has_more || offset > 2_147_483_647 - limit}
            onClick={() => { setPaging(true); setOffset(value => value + limit) }}>下一页</Button>
        </Flex>
      </Flex>
    </OpsCard>
    <Flex vertical gap={4}>
      {data && <OpsWindowNotice window={data.window} />}
      <OpsMetaNotice meta={data} lastSuccess={result.lastSuccess} />
      <p className="text-xs text-slate-500">{paging ? '翻页后固定时间窗口并暂停轮询，刷新返回第一页。' : '首页每 15 秒刷新，页面隐藏时暂停。'}</p>
    </Flex>
  </section>
}
