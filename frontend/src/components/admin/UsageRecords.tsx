import { ArrowLeftOutlined, ReloadOutlined } from '@ant-design/icons'
import { Button, Card, Descriptions, Flex, Table, Tag, Typography, type TableColumnsType } from 'antd'
import { useCallback, useState } from 'react'
import { loadRecords, type UsageFilters, type UsageRecord } from '../../api/adminUsage'
import { useOpsQuery } from './ops/useOpsQuery'
import { Failure, UserCell } from './UsageShared'
import { cardStyle, money, sources, tokens, unitPrice } from './usageFormat'

function Snapshot({ row }: { row: UsageRecord }) {
  return <Descriptions size="small" column={{ xs: 1, md: 2, xl: 3 }}
    title="调用时单价（元 / 百万 Token）" items={[
      { key: 'input', label: '输入', children: unitPrice(row.input_price) },
      { key: 'output', label: '输出', children: unitPrice(row.output_price) },
      { key: 'cached', label: '缓存命中', children: row.input_price !== null && row.cached_price === null
        ? '同输入价' : unitPrice(row.cached_price) },
      { key: 'in', label: '输入 Token', children: tokens(row.input_tokens) },
      { key: 'out', label: '输出 Token', children: tokens(row.output_tokens) },
      { key: 'hits', label: '缓存命中 Token', children: tokens(row.cached_tokens) },
      { key: 'scene', label: '场景', children: row.scene },
      { key: 'id', label: '记录 ID', children: row.id },
      { key: 'user', label: '用户 ID', children: row.user_id ?? '系统调用' },
    ]} />
}

const columns: TableColumnsType<UsageRecord> = [
  { title: '时间 · UTC', render: (_, row) => new Date(row.created_at).toISOString().slice(5, 16).replace('T', ' ') },
  { title: '模型', dataIndex: 'model', ellipsis: true },
  { title: '来源', render: (_, row) => sources[row.source] },
  { title: '用户', ellipsis: true, render: (_, row) => <UserCell row={row} /> },
  { title: 'Token', render: (_, row) => tokens(row.total_tokens) },
  { title: '费用 / 元', render: (_, row) => row.source === 'personal' ? '—' : money(row.cost_cny).replace('¥', '') },
  { title: '状态', render: (_, row) => !row.success ? <Tag color="error">失败</Tag>
    : row.source !== 'personal' && row.cost_cny === null ? <Tag color="warning">未计价</Tag>
    : <Tag color="success">成功</Tag> },
]

export function RecentRecords({ filters, more }: { filters: UsageFilters; more: () => void }) {
  const query = useCallback((signal: AbortSignal) => loadRecords(filters, 1, 3, signal), [filters])
  const { data, loading, refresh, error } = useOpsQuery(query, 0)
  return <Card style={cardStyle} title="近期明细" extra={<Button type="link" onClick={more}>查看全部 →</Button>}>
    {error && <Failure retry={refresh} />}
    <Table<UsageRecord> size="small" rowKey="id" scroll={{ x: 760 }} columns={columns}
      dataSource={data?.items} loading={loading} pagination={false} />
  </Card>
}

export function UsageRecords({ filters, back }: { filters: UsageFilters; back: () => void }) {
  const [page, setPage] = useState(1)
  const [limit, setLimit] = useState(20)
  const query = useCallback((signal: AbortSignal) => loadRecords(filters, page, limit, signal), [filters, page, limit])
  const { data, loading, refresh, error } = useOpsQuery(query, 0)
  return <Card style={{ ...cardStyle, minHeight: 'clamp(0px, 100dvh - 360px, 540px)' }}>
    <Flex vertical gap={16}>
      <Flex align="center" wrap gap={8} justify="space-between">
        <Typography.Text strong>调用明细</Typography.Text>
        <Typography.Text type="secondary">个人密钥不计费，缺失数据以「—」表示</Typography.Text>
        <Button icon={<ArrowLeftOutlined />} onClick={back}>返回用量与费用</Button>
        <Button icon={<ReloadOutlined />} loading={loading} onClick={refresh}>刷新</Button>
      </Flex>
      {error && <Failure retry={refresh} />}
      <Table<UsageRecord> rowKey="id" size="middle" scroll={{ x: 820 }} loading={loading}
        expandable={{ expandedRowRender: row => <Snapshot row={row} /> }}
        dataSource={data?.items ?? []}
        pagination={{ current: page, pageSize: limit, total: data?.total ?? 0,
          showSizeChanger: true, showTotal: n => '共 ' + n + ' 条',
          onChange: (next, size) => { setPage(size === limit ? next : 1); setLimit(size) } }}
        columns={columns} />
    </Flex>
  </Card>
}
