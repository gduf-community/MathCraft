import { ReloadOutlined } from '@ant-design/icons'
import { Button, Card, DatePicker, Flex, Form, Input, Select, Segmented, Skeleton, Typography } from 'antd'
import dayjs, { type Dayjs } from 'dayjs'
import { useCallback, useState } from 'react'
import { loadUsage, type UsageFilters } from '../../api/adminUsage'
import { useOpsQuery } from './ops/useOpsQuery'
import { UsageOverview } from './UsageOverview'
import { RecentRecords, UsageRecords } from './UsageRecords'
import { Failure } from './UsageShared'
import { cardStyle, sources } from './usageFormat'

export { PricesPage } from './UsagePrices'

type Fields = Omit<UsageFilters, 'from' | 'to' | 'success'> & {
  range?: [Dayjs, Dayjs]
  success?: 'success' | 'failed'
}

function defaults(): Fields {
  const today = dayjs(new Date().toISOString().slice(0, 10))
  return { range: [today.subtract(6, 'day'), today] }
}

function toFilters({ range, model, scene, user_id, source, success }: Fields): UsageFilters {
  return {
    from: range ? range[0].format('YYYY-MM-DD') + 'T00:00:00Z' : undefined,
    to: range ? range[1].add(1, 'day').format('YYYY-MM-DD') + 'T00:00:00Z' : undefined,
    model: model?.trim(), scene: scene?.trim(), user_id: user_id?.trim(), source,
    success: success ? success === 'success' : undefined,
  }
}

export function UsagePage() {
  const [form] = Form.useForm<Fields>()
  const [initial] = useState(defaults)
  const [filters, setFilters] = useState(() => toFilters(initial))
  const [details, setDetails] = useState<UsageFilters | null>(null)
  const [ranking, setRanking] = useState(false)
  const [advanced, setAdvanced] = useState(false)
  const query = useCallback((signal: AbortSignal) => loadUsage(filters, signal), [filters])
  const { data, error, loading, refresh, lastSuccess } = useOpsQuery(query, 0)

  function reset() {
    form.resetFields()
    const values = defaults()
    form.setFieldsValue(values)
    if (details) setDetails(toFilters(values))
    else setFilters(toFilters(values))
  }

  function drill(extra: UsageFilters) {
    const values = { ...filters, ...extra }
    form.setFieldsValue({ model: values.model, user_id: values.user_id, scene: values.scene })
    setDetails(values)
    setAdvanced(Boolean(values.user_id || values.scene))
  }

  function back() {
    form.setFieldsValue({
      model: filters.model, scene: filters.scene, user_id: filters.user_id, source: filters.source,
      success: filters.success === undefined ? undefined : filters.success ? 'success' : 'failed',
      range: filters.from && filters.to
        ? [dayjs(filters.from.slice(0, 10)), dayjs(filters.to.slice(0, 10)).subtract(1, 'day')] : undefined,
    })
    setDetails(null)
    setAdvanced(Boolean(filters.model || filters.scene || filters.user_id || filters.success !== undefined))
  }

  return <Flex vertical gap={16} style={{ minWidth: 0 }}>
    <Form<Fields> form={form} layout="vertical" initialValues={initial}
      onValuesChange={(changed, values) => {
        if (!details && ('source' in changed || 'range' in changed)) setFilters(toFilters(values))
      }}
      onFinish={values => details ? setDetails(toFilters(values)) : setFilters(toFilters(values))}>
      <Flex wrap gap={12} align="end" style={details ? { ...cardStyle, padding: 24 } : {}}>
        {!details && <Segmented options={['用量概览', '排行']} value={ranking ? '排行' : '用量概览'}
          onChange={value => setRanking(value === '排行')} />}
        <Form.Item label={details ? '模型名称' : undefined} hidden={!details && !advanced}
          name="model" style={{ margin: 0, flex: '1 1 210px' }}>
          <Input allowClear placeholder="全部模型" maxLength={160} />
        </Form.Item>
        <Form.Item name="source" label={details ? '凭据来源' : undefined}
          style={{ marginBottom: 0, marginInlineStart: details ? 0 : 'auto', width: details ? 180 : 132 }}>
          <Select allowClear placeholder={details ? '全部' : '全部来源'} aria-label="凭据来源"
            options={Object.entries(sources).map(([value, label]) => ({ value, label }))} />
        </Form.Item>
        <Form.Item label={details ? '状态' : undefined} name="success" hidden={!details && !advanced}
          style={{ margin: 0, width: 150 }}>
          <Select allowClear placeholder={details ? '全部' : '全部状态'} aria-label="状态" options={[
            { value: 'success', label: '成功' }, { value: 'failed', label: '失败' },
          ]} />
        </Form.Item>
        <Form.Item name="range" hidden={!!details && !advanced} style={{ margin: 0 }}>
          <DatePicker.RangePicker separator="至" format="YYYY-MM-DD" style={{ maxWidth: 268, width: '100%' }} />
        </Form.Item>
        <Form.Item name="user_id" hidden={!advanced} style={{ margin: 0 }}>
          <Input allowClear placeholder="用户 ID" maxLength={40} />
        </Form.Item>
        <Form.Item name="scene" hidden={!advanced} style={{ margin: 0 }}>
          <Input allowClear placeholder="场景标识" maxLength={80} />
        </Form.Item>
        <Button type="link" onClick={() => setAdvanced(!advanced)}>{advanced ? '收起' : '更多筛选'}</Button>
        {(details || advanced) && <>
          <Button onClick={reset}>重置</Button>
          <Button type="primary" htmlType="submit">查询</Button>
        </>}
        {!details && <>
          <Button aria-label="刷新" icon={<ReloadOutlined />} onClick={refresh} loading={loading} />
          <Button onClick={() => drill({})}>调用明细</Button>
        </>}
      </Flex>
    </Form>
    {details ? <UsageRecords key={JSON.stringify(details)} filters={details} back={back} /> : <>
      {error && <Failure retry={refresh} />}
      {loading && !data && <Card style={cardStyle}><Skeleton active /></Card>}
      {data && (data.overview.calls === 0 ? <Card title="用量趋势" style={cardStyle}>
        <Flex vertical align="center" justify="center" gap={16} style={{ minHeight: '50vh' }}>
          <Typography.Text strong>当前筛选下暂无调用</Typography.Text>
          <Typography.Text type="secondary">更换时间范围，或清空模型和用户筛选。</Typography.Text>
          <Button type="primary" onClick={reset}>重置筛选</Button>
        </Flex>
      </Card> : <>
        <UsageOverview data={data} ranking={ranking} drill={drill} />
        {!ranking && <RecentRecords key={lastSuccess} filters={filters} more={() => drill({})} />}
      </>)}
    </>}
  </Flex>
}
