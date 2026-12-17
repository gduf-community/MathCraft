import { PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import { ProTable } from '@ant-design/pro-components'
import { Alert, App, Button, Card, Flex, Form, Input, Drawer, Typography } from 'antd'
import dayjs from 'dayjs'
import { useState } from 'react'
import { loadPrices, savePrice, type Price, type PriceInput } from '../../api/adminUsage'
import { useOpsQuery } from './ops/useOpsQuery'
import { Failure } from './UsageShared'
import { cardStyle, unitPrice } from './usageFormat'

const fields = [
  ['input_price', '普通输入'],
  ['cached_price', '缓存命中'],
  ['output_price', '输出'],
] as const

function formatPrice(value: string) {
  const [whole, fraction = ''] = unitPrice(value).split('.')
  return whole + '.' + fraction.padEnd(2, '0')
}

export function PricesPage() {
  const { message } = App.useApp()
  const { data, loading, error, refresh } = useOpsQuery(loadPrices, 0)
  const [editing, setEditing] = useState<Price | 'new' | null>(null)
  const [saving, setSaving] = useState(false)
  const [query, setQuery] = useState('')
  const [form] = Form.useForm<PriceInput>()

  function open(row: Price | 'new') {
    form.resetFields()
    if (row !== 'new') {
      form.setFieldsValue({
        model: row.model, input_price: formatPrice(row.input_price), output_price: formatPrice(row.output_price),
        cached_price: row.cached_price === null ? '' : formatPrice(row.cached_price),
      })
    }
    setEditing(row)
  }

  async function submit(values: PriceInput) {
    const model = values.model.trim()
    if (editing === 'new' && data?.some(row => row.model === model)) {
      form.setFields([{ name: 'model', errors: ['该模型已有价格，请从列表编辑'] }])
      return
    }
    setSaving(true)
    try {
      await savePrice({ ...values, model, cached_price: values.cached_price || null })
      setEditing(null)
      setQuery('')
      message.success('价格配置已保存')
      refresh()
    } catch {
      message.error('保存失败，请检查模型标识和单价后重试')
    } finally {
      setSaving(false)
    }
  }

  return <Flex vertical gap={16}>
    <Alert type="info" showIcon title="人民币 / 百万 Token。调价仅影响后续调用，历史费用保留原价。个人密钥只统计用量。" />
    {error && <Failure retry={refresh} />}
    <Card style={{ ...cardStyle, minHeight: 'clamp(0px, 100dvh - 320px, 580px)' }}>
      <Flex wrap gap={12} justify="space-between" align="center" style={{ marginBottom: 16 }}>
        <Typography.Text strong>模型单价</Typography.Text>
        <Flex wrap gap={8}>
          <Input.Search allowClear aria-label="搜索模型" placeholder="搜索模型标识" value={query}
          onChange={e => setQuery(e.target.value)} style={{ width: 180, maxWidth: '100%' }} />
          <Button aria-label="刷新" icon={<ReloadOutlined />} onClick={refresh} loading={loading} disabled={saving} />
          <Button type="primary" icon={<PlusOutlined />} disabled={!data || loading}
            onClick={() => open('new')}>新增单价</Button>
        </Flex>
      </Flex>
      <ProTable<Price> rowKey="model" search={false} toolBarRender={false} options={false}
        cardBordered={false} cardProps={false} loading={loading} scroll={{ x: 850 }}
        pagination={{ hideOnSinglePage: true, defaultPageSize: 10, showTotal: n => '共 ' + n + ' 条' }}
        dataSource={data?.filter(row => row.model.toLowerCase().includes(query.trim().toLowerCase())) ?? []}
        columns={[
          { title: '模型标识', dataIndex: 'model', ellipsis: true, copyable: true },
          ...fields.map(([key, title]) => ({
            title, dataIndex: key,
            renderText: (_: unknown, row: Price) => row[key] == null ? '按普通输入价' : '¥ ' + formatPrice(row[key]),
          })),
          { title: '更新时间', dataIndex: 'updated_at',
            renderText: (_, row) => dayjs(row.updated_at).format('MM-DD HH:mm') },
          { title: '操作', key: 'edit', fixed: 'right',
            render: (_, row) => <Button type="link" size="small" disabled={loading}
              onClick={() => open(row)}>编辑</Button> },
        ]} />
    </Card>
    <Drawer forceRender size="min(500px, 100vw)" closable={false} open={editing !== null} title={editing === 'new' ? '新增单价' : '编辑单价'}
      footer={<Flex gap={10} justify="end" style={{ paddingBlock: 12 }}>
        <Button disabled={saving} style={{ minWidth: 96 }} onClick={() => setEditing(null)}>取消</Button>
        <Button type="primary" style={{ minWidth: 96 }} loading={saving} onClick={() => form.submit()}>保存</Button>
      </Flex>}
      onClose={() => { if (!saving) setEditing(null) }}>
      <Form requiredMark={false} layout="vertical" form={form} onFinish={submit} disabled={saving}>
        <Form.Item label="模型标识" name="model" rules={[{ required: true, whitespace: true, message: '请输入模型标识' }]}>
          <Input readOnly={editing !== 'new'} maxLength={160} placeholder="与调用时使用的模型标识一致" />
        </Form.Item>
        {fields.map(([key, label]) => <Form.Item key={key} name={key} label={key === 'cached_price' ? '缓存命中（可选）' : label}
          style={{ marginBottom: 36 }}
          rules={[
            { required: key !== 'cached_price', message: '请输入单价' },
            { pattern: /^\d{1,10}(\.\d{1,8})?$/, message: '请输入非负数，整数最多 10 位，小数最多 8 位' },
          ]}>
          <Input inputMode="decimal" maxLength={19} placeholder="0.00" />
        </Form.Item>)}
        <Typography.Text type="secondary">缓存价留空时使用普通输入价。填写 0 表示免费。</Typography.Text>
      </Form>
    </Drawer>
  </Flex>
}
