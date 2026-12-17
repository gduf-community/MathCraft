import { useState } from 'react'
import { Alert, Button, Card, Col, Flex, Modal, Row, Statistic, Table, Tag, Tooltip, Typography } from 'antd'
import { fetchPlatformOverview, type PlatformOverview } from '../../api/backend'
import { useOpsQuery } from './ops/useOpsQuery'
import { cardStyle } from './usageFormat'

type Batch = PlatformOverview['tasks'][number]

export function LegacyOverview() {
  const [open, setOpen] = useState(false)
  const { data, loading, refresh, error } = useOpsQuery(fetchPlatformOverview, 0)
  const accounts = data?.accounts
  const students = accounts?.student_active ?? 0
  const teachers = accounts?.teacher_active ?? 0
  const admins = accounts?.admin_active ?? 0
  const disabled = ['teacher', 'student', 'admin'].reduce((n, role) => n + (accounts?.[role + '_disabled'] ?? 0), 0)
  const metrics = [
    { title: '启用账号', value: students + teachers + admins,
      detail: <Tooltip title={`管理员 ${admins} · 停用账号 ${disabled} · 账号总数 ${students + teachers + admins + disabled}`}>
        <span>学生 {students.toLocaleString()} · 教师 {teachers.toLocaleString()}</span>
      </Tooltip> },
    { title: '题库', value: data?.resources.banks, detail: `文档 ${data?.resources.documents?.toLocaleString() ?? '—'} 份` },
    { title: '试卷', value: data?.resources.papers, detail: '平台累计' },
    { title: '出题批次', value: data?.task_total, detail:
      <Button type="link" size="small" style={{ padding: 0, height: 'auto', fontSize: 12, color: 'inherit' }}
        onClick={() => setOpen(true)}>已持久化批次</Button> },
  ]

  return <Flex vertical gap={16}>
    {error && <Alert type="error" showIcon title="平台统计刷新失败"
      action={<Button size="small" onClick={refresh}>重试</Button>} />}
    <Row gutter={[16, 16]}>
      {metrics.map(({ title, value, detail }) => (
        <Col key={title} xs={24} sm={12} xl={6}>
          <Card style={cardStyle} styles={{ body: { padding: '16px 20px' } }}>
            <Statistic title={title} loading={loading && !data} value={data ? value ?? '—' : '—'}
              styles={{ content: { fontSize: 28, fontWeight: 600, lineHeight: '36px' } }} />
            <Flex align="end" justify="space-between" gap={4} style={{ marginTop: 8 }}>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>{data ? detail : '—'}</Typography.Text>
              <Flex aria-hidden align="end" gap={4} style={{ height: 26 }}>
                {[7, 13, 19, 25, 10, 17, 22, 7].map((height, index) =>
                  <span key={height + '-' + index} style={{ width: 5, borderRadius: 1, height,
                    background: index === 7 ? '#1677ff' : '#bad9ff' }} />)}
              </Flex>
            </Flex>
          </Card>
        </Col>
      ))}
    </Row>
    {data && <Modal open={open} title="最近 50 条生成批次" footer={null} onCancel={() => setOpen(false)}>
      <BatchHistory overview={data} />
    </Modal>}
  </Flex>
}

function BatchHistory({ overview }: { overview: PlatformOverview }) {
  return <Flex vertical gap={16}>
    <Typography.Text type="secondary">联系管理员：{overview.admin_contact || '未配置'}</Typography.Text>
    <Flex wrap gap={8}>
      <strong>全部已保存批次 {overview.task_total}</strong>
      {Object.entries(overview.task_status_counts).map(([status, count]) =>
        <Tag key={status}>{status} {count}</Tag>)}
    </Flex>
    <Table<Batch> size="small" rowKey="id" dataSource={overview.tasks} scroll={{ x: 420 }}
      pagination={{ pageSize: 10, hideOnSinglePage: true }} locale={{ emptyText: '暂无已保存批次' }}
      columns={[
        { title: '任务类型', dataIndex: 'type' },
        { title: '状态', dataIndex: 'status' },
        { title: '创建时间', dataIndex: 'created_at', render: (date: string) => new Date(date).toLocaleString('zh-CN') },
      ]} />
  </Flex>
}
