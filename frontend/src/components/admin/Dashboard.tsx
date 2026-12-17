import { useCallback, useState } from 'react'
import { AppstoreOutlined, ArrowRightOutlined } from '@ant-design/icons'
import {
  Alert, Badge, Button, Card, DatePicker, Empty, Flex, Popover, Progress, Skeleton, Table, Tag, Typography,
} from 'antd'
import dayjs from 'dayjs'
import { loadCore, loadDashboardUsage, loadExternal, loadLive, type HealthCheck } from '../../api/adminDashboard'
import { realOpsClient } from '../../api/adminOps'
import { loadUsage, type DailyUsage, type ModelSummary } from '../../api/adminUsage'
import type { OpsRun } from '../../types/ops'
import { cardStyle, money, tokens } from './usageFormat'
import { useAdminLayout } from './useAdminLayout'
import { LegacyOverview } from './LegacyOverview'
import { OpsBadge, OpsCard, opsLabel, opsTime } from './ops/OpsShared'
import { useOpsQuery } from './ops/useOpsQuery'

const shortcuts = [
  ['accounts', '账号管理'], ['import', '批量导入'], ['runs', '运行记录'],
  ['usage', '模型用量'], ['health', '服务健康'], ['index', '索引管理'],
] as const

type Navigate = (key: typeof shortcuts[number][0]) => void
const loadRuns = (signal: AbortSignal) => realOpsClient.getOverview({}, signal)
const colors = ['#1677ff', '#54b9b4', '#ffb45e', '#9681f5']

function Retry({ refresh }: { refresh: () => void }) {
  return <Alert type="warning" showIcon title="更新失败，当前数据可能已过期"
    action={<Button size="small" onClick={refresh}>重试</Button>} />
}

function Shortcuts({ onNavigate }: { onNavigate: Navigate }) {
  const usage = useOpsQuery(loadDashboardUsage, 60000)
  const core = useOpsQuery(loadCore, 30000)
  return <Flex vertical gap={12} style={{ width: 260 }}>
    <div className="grid grid-cols-2 gap-2">
      {shortcuts.map(([key, label]) => <Button key={key} onClick={() => onNavigate(key)}>{label}</Button>)}
    </div>
    <strong>近 24 小时模型用量</strong>
    {usage.error && <Retry refresh={usage.refresh} />}
    <Skeleton loading={usage.loading && !usage.data} paragraph={{ rows: 1 }}>
      <span>调用 {usage.data?.calls ?? '—'} 次 · {tokens(usage.data?.total_tokens ?? null)} Token</span>
      <span>已计价费用 {money(usage.data?.cost_cny ?? null)} · {usage.data?.unpriced_calls ?? '—'} 次未计价</span>
    </Skeleton>
    <strong>核心服务</strong>
    {core.error && <Retry refresh={core.refresh} />}
    <Flex gap={12} wrap>{core.data?.map(item =>
      <Badge key={item.name} text={item.name} status={item.result === 'ok' ? 'success'
        : item.result === 'fail' ? 'error' : 'default'} />)}</Flex>
  </Flex>
}

function CallChart({ days, trends }: { days: string[]; trends: DailyUsage[] }) {
  const calls = new Map(trends.map(item => [item.day, item.calls]))
  const values = days.map(day => calls.get(day) ?? 0)
  const max = Math.max(1, ...values)
  return <div style={{ margin: '36px 0 10px' }}>
    <Flex style={{ height: 162, background: 'repeating-linear-gradient(0deg,#edf1f7,#edf1f7 1px,transparent 1px,transparent 54px)' }}>
      {days.map((day, i) => <Flex key={day} vertical justify="end" align="center" flex={1}
        style={{ minWidth: 0, position: 'relative', color: '#637593', fontSize: 12 }}>
        <span style={{ marginBottom: 6 }} title={String(values[i])}>{values[i]}</span>
        <div style={{ flexShrink: 0, height: values[i] / max * 154, width: '46%', maxWidth: 40,
          borderRadius: 4, background: i === days.length - 1 ? '#1677ff' : '#87bbff' }} />
        <span style={{ position: 'absolute', top: '100%', marginTop: 6 }}>{day.slice(5).replace('-', '/')}</span>
      </Flex>)}
    </Flex>
  </div>
}

function Shares({ models }: { models: ModelSummary[] }) {
  const total = models.reduce((sum, item) => sum + item.calls, 0)
  if (!total) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无模型调用" />
  return <Flex vertical gap={12} style={{ maxHeight: 210, overflowY: 'auto', paddingRight: 4 }}>
    {[...models].sort((a, b) => b.calls - a.calls).map(({ model, calls }, i) => {
      const percent = Math.round(calls * 1000 / total) / 10
      return <Flex vertical key={model} gap={6}>
        <Flex justify="space-between" gap={8}>
          <Typography.Text ellipsis={{ tooltip: model }}>{model}</Typography.Text>
          <Typography.Text type="secondary">{percent}%</Typography.Text>
        </Flex>
        <Progress percent={percent} showInfo={false} strokeColor={colors[i % colors.length]} size="small" />
      </Flex>
    })}
  </Flex>
}

export function Dashboard({ onNavigate, onOpenRun }: {
  onNavigate: Navigate
  onOpenRun: (id: string) => void
}) {
  const today = dayjs(new Date().toISOString().slice(0, 10))
  const [end, setEnd] = useState(today)
  const start = end.subtract(6, 'day')
  const days = Array.from({ length: 7 }, (_, i) => start.add(i, 'day').format('YYYY-MM-DD'))
  const from = days[0] + 'T00:00:00Z'
  const to = end.add(1, 'day').format('YYYY-MM-DD') + 'T00:00:00Z'
  const query = useCallback((signal: AbortSignal) => loadUsage({ from, to }, signal), [from, to])
  const { spacious } = useAdminLayout()
  const usage = useOpsQuery(query, 60000)
  const runs = useOpsQuery(loadRuns)
  const loading = usage.loading && !usage.data
  return <Flex vertical gap={16}>
    <div className={`flex flex-wrap justify-end gap-2 ${spacious ? 'md:-mt-14 md:mb-2' : 'md:-mt-[42px]'}`}>
      <Popover trigger="click" placement="bottomRight" title="快捷入口" destroyOnHidden
        content={<Shortcuts onNavigate={onNavigate} />}>
        <Button aria-label="快捷入口" icon={<AppstoreOutlined />} />
      </Popover>
      <DatePicker allowClear={false} inputReadOnly value={end} onChange={date => { if (date) setEnd(date) }}
        aria-label="模型调用统计截止日期（UTC，含前六天）" disabledDate={date => date.isAfter(today, 'day')}
        format={date => date.subtract(6, 'day').format('MM-DD') + '　至　' + date.format('MM-DD')}
        style={{ width: 200 }} />
    </div>
    <LegacyOverview />
    {usage.error && <Retry refresh={usage.refresh} />}
    <div className="grid min-w-0 gap-4 lg:grid-cols-[minmax(0,1.85fr)_minmax(0,1fr)]">
      <OpsCard title="近 7 天模型调用" action={<Badge color="#1677ff" text={end.isSame(today, 'day') ? '近 7 天' : '所选 7 天'} />}>
        <Skeleton loading={loading} active paragraph={{ rows: 5 }}>
          {usage.data ? <CallChart days={days} trends={usage.data.trends} /> : <Empty description="调用数据不可用" />}
        </Skeleton>
      </OpsCard>
      <OpsCard title="模型调用占比">
        <Skeleton loading={loading} active paragraph={{ rows: 5 }}>
          {usage.data ? <Shares models={usage.data.models} /> : <Empty description="占比数据不可用" />}
        </Skeleton>
      </OpsCard>
    </div>
    <OpsCard title="最近运行" action={<Button type="link" size="small" onClick={() => onNavigate('runs')}
      title={runs.data ? `${opsTime(runs.data.window.from)} 起共 ${runs.data.total_runs} 次，运行中 ${runs.data.status_counts.running} 次，失败 ${runs.data.status_counts.failed} 次` : undefined}>
      查看全部 <ArrowRightOutlined /></Button>}>
      {runs.error && <Retry refresh={runs.refresh} />}
      <Table<OpsRun> rowKey="run_id" size="middle" pagination={false} scroll={{ x: 720 }}
        loading={runs.loading && !runs.data} dataSource={runs.data?.recent_runs.slice(0, 3) ?? []}
        locale={{ emptyText: runs.error ? '运行记录不可用' : '暂无运行记录' }}
        columns={[
          { title: '运行编号', dataIndex: 'run_id', ellipsis: true },
          { title: '入口', dataIndex: 'entrypoint', render: opsLabel },
          { title: '发起人', dataIndex: 'owner_user_id', ellipsis: true },
          { title: '交付 / 请求', render: (_, run) => `${run.delivered_count ?? '—'} / ${run.requested_count ?? '—'}` },
          { title: '状态', render: (_, run) => <OpsBadge value={run.status} /> },
          { title: '操作', render: (_, run) => <Button type="link" size="small" style={{ padding: 0 }}
            aria-label={'查看运行 ' + run.run_id} onClick={() => onOpenRun(run.run_id)}>查看详情</Button> },
        ]} />
    </OpsCard>
  </Flex>
}

function CheckBadge({ name, result }: HealthCheck) {
  if (typeof result === 'boolean') return <Tag variant="filled" color={result ? 'success' : 'warning'}>
    {result ? '已配置' : '未配置'}</Tag>
  if (!result) return <Tag>未知</Tag>
  return result === 'fail' ? <Tag variant="filled" color="error">异常</Tag>
    : <Tag variant="filled" color="success">{name === '嵌入服务' || name === '重排服务' ? '可用' : '正常'}</Tag>
}

export function HealthPage() {
  const { spacious } = useAdminLayout()
  const live = useOpsQuery(loadLive, 30000)
  const core = useOpsQuery(loadCore, 30000)
  const external = useOpsQuery(loadExternal, 0)
  const ready = live.data?.result === 'ok' && core.data?.every(item => item.result === 'ok')
  const loading = live.loading || core.loading || external.loading
  const failed = live.error || core.error
  const status = failed ? '核心依赖检查失败，已有数据可能过期' : ready ? '核心依赖均已就绪'
    : live.loading || core.loading ? '正在检查核心依赖' : '核心依赖未就绪'
  const checks = [...(live.data ? [live.data] : []), ...(core.data ?? []), ...(external.data ?? [])]
  return <Flex vertical gap={spacious ? 20 : 12}>
    <div className={`flex justify-end ${spacious ? 'md:-mt-14 md:mb-1' : 'md:-mt-[42px]'}`}>
      <Button loading={loading} onClick={() => { live.refresh(); core.refresh(); external.refresh() }}>刷新状态</Button>
    </div>
    <Alert type={failed ? 'error' : ready ? 'success' : loading ? 'info' : 'warning'}
      style={{ border: 0, padding: spacious ? '13px 20px' : '8px 16px' }}
      title={<Badge status={failed ? 'error' : ready ? 'success' : 'warning'}
        text={status + (core.lastSuccess ? '。最近检查于 ' + dayjs(core.lastSuccess).format('HH:mm:ss') + '。' : '。')} />} />
    {live.error && <Alert type="error" showIcon title="API 服务存活检查失败" />}
    {core.error && <Alert type="error" showIcon title="数据库、Redis 和 Chroma 就绪检查失败" />}
    {external.error && <Alert type="warning" showIcon title="嵌入服务、重排服务和 MinerU 检查失败"
      action={<Button size="small" onClick={external.refresh}>重试</Button>} />}
    <Card style={{ ...cardStyle, minHeight: 'clamp(0px, 100dvh - 320px, 580px)' }}>
      <h3 style={{ fontSize: 16, fontWeight: 600, marginBottom: spacious ? 32 : 12 }}>运行环境</h3>
      <Table<HealthCheck> rowKey="name" pagination={false} dataSource={checks} scroll={{ x: 450 }}
        loading={!checks.length && loading} locale={{ emptyText: '暂无检查结果' }}
        columns={[
          { title: '检查项', dataIndex: 'name', width: '33%' },
          { title: '状态', width: '33%', render: (_, item) => <CheckBadge {...item} /> },
          { title: '检查内容', render: (_, item) => {
            if (!external.data?.includes(item)) return item.result === 'ok' ? item.detail : '检查未通过'
            if (item.name === 'MinerU') return item.detail
            return <Popover trigger="click" title={item.name} content={<Flex vertical gap={8}>
              <span>{item.detail} · 最近检查 {opsTime(external.lastSuccess)}</span>
              <Typography.Text type="secondary">两项模型检查结果缓存 60 秒，过期后将调用模型服务。</Typography.Text>
              <Button loading={external.loading} onClick={external.refresh}>重新检查</Button>
            </Flex>}>
              <Button type="link" size="small" style={{ padding: 0 }}>配置检测</Button>
            </Popover>
          } },
        ]} />
    </Card>
  </Flex>
}
