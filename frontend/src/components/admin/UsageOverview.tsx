import { Alert, Button, Progress, Card, Col, Empty, Flex, Row, Segmented, Statistic, Table, Tooltip, Typography, theme } from 'antd'
import { useState } from 'react'
import type { UsageFilters, DailyUsage, ModelSummary, Summary, UserSummary, loadUsage } from '../../api/adminUsage'
import { UserCell } from './UsageShared'
import { cardStyle, money, tokens } from './usageFormat'

type Metric = 'calls' | 'total_tokens' | 'cost_cny'
const metrics: { value: Metric; label: string }[] = [
  { value: 'calls', label: '调用次数' },
  { value: 'total_tokens', label: 'Token 用量' },
  { value: 'cost_cny', label: '估算费用' },
]

function Trend({ days }: { days: DailyUsage[] }) {
  const [metric, setMetric] = useState<Metric>('total_tokens')
  const { token } = theme.useToken()
  const max = days.reduce((peak, day) => Math.max(peak, Number(day[metric])), 0)
  return <Card style={cardStyle}>
    <Flex wrap gap={12} justify="space-between" align="center">
      <Typography.Text strong>{metrics.find(item => item.value === metric)?.label}趋势</Typography.Text>
      <Segmented<Metric> value={metric} onChange={setMetric} options={metrics} />
    </Flex>
    {days.length === 0 ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} /> :
      <div style={{ overflowX: 'auto', paddingBlock: 16 }}>
        <Flex gap={8} style={{ minWidth: days.length * 52, position: 'relative' }}>
          {[0, 1, 2, 3, 4].map(i => <div key={i} style={{ position: 'absolute', insetInline: 0,
            top: 24 + i * 36, borderTop: '1px dashed ' + token.colorBorderSecondary }} />)}
          {days.map((day, index) => {
            const value = day[metric]
            const label = metric === 'cost_cny' ? money(day.cost_cny) : compact(day[metric])
            return <Tooltip key={day.day} title={<>
              {day.day}<br />调用次数 {tokens(day.calls)}<br />Token 用量 {tokens(day.total_tokens)}
              <br />估算费用 {money(day.cost_cny)}
            </>}>
              <Flex vertical align="center" justify="end" gap={4} tabIndex={0}
                aria-label={day.day + ' ' + label} style={{ flex: 1, minWidth: 0, height: 194, zIndex: 1 }}>
                <Typography.Text ellipsis style={{ fontSize: 12, maxWidth: '100%' }}>{label}</Typography.Text>
                <div style={{ width: '58%', maxWidth: 44, borderRadius: '4px 4px 0 0',
                  background: index === days.length - 1 ? token.colorPrimary : token.colorPrimaryHover, height: max && Number(value) ? Math.max(2, 144 * Number(value) / max) : 0 }} />
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>{day.day.slice(5).replace('-', '/')}</Typography.Text>
              </Flex>
            </Tooltip>
          })}
        </Flex>
      </div>}
    <Typography.Text type="secondary">仅展示有调用的日期，未计价费用与未知用量显示为「—」。</Typography.Text>
  </Card>
}

type Drill = (filter: UsageFilters) => void

function Ranking({ rows, title, drill }: { rows: ModelSummary[] | UserSummary[]; title: string; drill: Drill }) {
  const [metric, setMetric] = useState<Metric>('calls')
  const sorted: (ModelSummary | UserSummary)[] = [...rows]
  sorted.sort((a, b) => Number(b[metric] ?? -1) - Number(a[metric] ?? -1))
  return <Card style={cardStyle}>
    <Flex vertical gap={16}>
      <Flex align="center" wrap justify="space-between" gap={8}>
        <Typography.Text strong>{title}排行</Typography.Text>
        <Segmented<Metric> size="small" options={metrics} value={metric} onChange={setMetric} />
      </Flex>
      <Table<ModelSummary | UserSummary> key={metric} size="small" scroll={{ x: 760 }}
        rowKey={row => 'model' in row ? row.model : row.user_id ?? 'system'}
        dataSource={sorted} pagination={{ pageSize: 10, hideOnSinglePage: true, showSizeChanger: false }}
        columns={[
          { title, render: (_, row) => 'model' in row
            ? <Typography.Text style={{ overflowWrap: 'anywhere' }}>{row.model}</Typography.Text> : <UserCell row={row} /> },
          { title: '调用次数', width: 132, align: 'left', render: (_, row) => tokens(row.calls) },
          { title: '总 Token', width: 140, align: 'left', render: (_, row) => tokens(row.total_tokens) },
          { title: '已知费用 / 元', width: 150, render: (_, row) => money(row.cost_cny).replace('¥', '') },
          { title: '未计价次数', width: 140, render: (_, row) => tokens(row.unpriced_calls) },
          { title: '操作', width: 120, render: (_, row) => <Button type="link" size="small"
            disabled={'user_id' in row && !row.user_id}
            onClick={() => drill('model' in row ? { model: row.model } : { user_id: row.user_id ?? undefined })}>
            查看明细</Button> },
        ]} />
    </Flex>
  </Card>
}

function compact(value: number | null) {
  return value !== null && value >= 1000000 ? (value / 1000000).toFixed(2) + ' M' : tokens(value)
}

function Totals({ data, days }: { data: Summary; days: DailyUsage[] }) {
  const { token } = theme.useToken()
  const stats = [
    ['调用次数', tokens(data.calls), '成功 ' + tokens(data.success_calls) + ' 次', 'calls'],
    ['输入 Token', compact(data.input_tokens), '含缓存命中 ' + compact(data.cached_tokens), 'input_tokens'],
    ['输出 Token', compact(data.output_tokens), '总量未知 ' + tokens(data.unknown_token_calls) + ' 次', 'output_tokens'],
    ['估算费用', money(data.cost_cny), '平台与部署 · ' + tokens(data.unpriced_calls) + ' 次未计价', 'cost_cny'],
  ] as const
  return <Row gutter={[16, 16]}>
    {stats.map(([title, value, hint, metric]) => {
      const recent = days.slice(-8)
      const values = recent.map(day => Number(day[metric]))
      const maximum = Math.max(...values, 0)
      return <Col xs={24} sm={12} xl={6} key={title}>
        <Card style={{ ...cardStyle, height: '100%' }} styles={{ body: { padding: 18 } }}>
          <Statistic title={title} value={value} formatter={() => value}
            styles={{ content: { fontSize: 26, fontWeight: 600, overflowWrap: 'anywhere' } }} />
          <Flex wrap justify="space-between" gap={4} align="end" style={{ marginTop: 10 }}>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>{hint}</Typography.Text>
            <Flex align="end" gap={4} aria-hidden>
              {values.map((v, i) => <div key={recent[i].day} style={{ width: 5,
                background: i === values.length - 1 ? token.colorPrimary : token.colorPrimaryBorder,
                height: maximum ? Math.round(24 * v / maximum) : 0 }} />)}
            </Flex>
          </Flex>
        </Card>
      </Col>
    })}
  </Row>
}

type Dashboard = Awaited<ReturnType<typeof loadUsage>>

export function UsageOverview({ data, ranking, drill }: { data: Dashboard; ranking: boolean; drill: Drill }) {
  const { token } = theme.useToken()
  const colors = [token.colorPrimary, '#54b6b3', '#ffb459', '#9281ef']
  if (ranking) return <>
    <Alert type="info" showIcon title="默认按调用次数排序。费用以调用时的单价估算，个人凭据不计入平台支出。" />
    <Ranking title="用户" rows={data.users} drill={drill} />
    <Ranking title="模型" rows={data.models} drill={drill} />
  </>
  return <>
    <Totals data={data.overview} days={data.trends} />
    <Row gutter={[16, 16]}>
      <Col xs={24} lg={15}><Trend days={data.trends} /></Col>
      <Col xs={24} lg={9}>
        <Card style={{ ...cardStyle, height: '100%' }} title="模型调用占比">
          <Flex vertical gap={14} style={{ maxHeight: 228, overflowY: 'auto' }}>
            {data.models.map((model, i) => {
              const percent = 100 * model.calls / data.overview.calls
              return <div key={model.model}>
                <Flex justify="space-between" gap={12}>
                  <Typography.Text ellipsis={{ tooltip: model.model }}>{model.model}</Typography.Text>
                  <Typography.Text type="secondary">{Math.round(percent)}%</Typography.Text>
                </Flex>
                <Progress percent={percent} strokeColor={colors[i % colors.length]} showInfo={false} size="small" />
              </div>
            })}
          </Flex>
        </Card>
      </Col>
    </Row>
  </>
}
