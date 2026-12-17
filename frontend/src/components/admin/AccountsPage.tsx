import { PlusOutlined } from '@ant-design/icons'
import { ProCard } from '@ant-design/pro-components'
import { Alert, App, Button, Col, Flex, Form, Input, Modal, Row, Select, Table, Tag, theme } from 'antd'
import { useCallback, useRef, useState } from 'react'
import { getAccountPage, type AccountFilters } from '../../api/adminAccounts'
import type { AdminAccount } from '../../api/backend'
import { clearSession, getSessionGeneration } from '../../api/session'
import { useAuth } from '../../store/AuthContext'
import { AccountEditor, type AccountAction } from './AccountEditor'
import { useOpsQuery } from './ops/useOpsQuery'

interface Props {
  admins: boolean
  onImport: () => void
}

const labels = { teacher: '教师', student: '学生', admin: '管理员' }

export function AccountsPage({ admins, onImport }: Props) {
  return <AccountList key={admins ? 'admins' : 'users'} admins={admins} onImport={onImport} />
}

function AccountList({ admins, onImport }: Props) {
  const { user } = useAuth()
  const { message } = App.useApp()
  const { token } = theme.useToken()
  const [form] = Form.useForm<AccountFilters>()
  const [filters, setFilters] = useState<AccountFilters>({})
  const [page, setPage] = useState(1)
  const [size, setSize] = useState(10)
  const [ids, setIds] = useState<string[]>([])
  const [action, setAction] = useState<AccountAction>()
  const [busy, setBusy] = useState(false)
  const saving = useRef(false)
  const [error, setError] = useState('')
  const [revoked, setRevoked] = useState('')
  const role = admins ? 'admin' : filters.role
  const serverPage = role ? page : 1
  const serverSize = role ? size : 20
  const load = useCallback((signal: AbortSignal) => getAccountPage(
    { ...filters, role }, serverPage, serverSize, signal,
  ), [filters, role, serverPage, serverSize])
  const list = useOpsQuery(load, 0)
  function confirmBatch(status: AdminAccount['status']) {
    const names = list.data?.items.filter(row => ids.includes(row.id)).map(row => row.display_name) ?? []
    setAction({ kind: 'batch', ids, names, status })
  }

  function search(values: AccountFilters) {
    setFilters({ ...values, query: values.query?.trim() })
    setPage(1)
    setIds([])
  }

  function close() {
    if (saving.current) return
    setAction(undefined)
    setError('')
  }

  async function run(save: () => Promise<unknown>, success: string, revoke = false) {
    if (saving.current || revoked) return
    const generation = getSessionGeneration()
    saving.current = true
    setBusy(true)
    setError('')
    try {
      await save()
      if (generation !== getSessionGeneration()) return
      setAction(undefined)
      if (revoke) {
        setRevoked(success)
        return
      }
      void message.success(success)
      setIds([])
      if (action?.kind === 'create' || filters.status || filters.query) setPage(1)
      setFilters(previous => ({ ...previous }))
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '操作失败，请重试')
    } finally {
      saving.current = false
      setBusy(false)
    }
  }

  if (revoked) return <Modal open closable={false} keyboard={false}
    title={<h2>操作已完成</h2>}
    footer={<Button type="primary" onClick={() => clearSession(false)}>返回登录</Button>}>
    <p role="status">{revoked}。当前账号的全部会话已撤销，请重新登录。已禁用账号需由其他管理员恢复。</p>
  </Modal>

  return <Flex vertical gap={16} style={{ minWidth: 0 }}>
    <ProCard style={{ borderRadius: 8 }}>
      <Form layout="vertical" form={form} onFinish={search}>
        <Row gutter={[24, 16]} align="bottom">
          <Col xs={24} md={8} xl={7}>
            <Form.Item name="query" label="关键字" style={{ margin: 0 }}>
              <Input size="large" allowClear aria-label="搜索账号" placeholder="搜索账号或姓名" />
            </Form.Item>
          </Col>
          <Col xs={12} md={8} xl={5}>
            <Form.Item name="role" label="角色" style={{ margin: 0 }} initialValue={admins ? 'admin' : undefined}>
              <Select size="large" disabled={admins} allowClear placeholder="全部"
                options={admins ? [{ label: '管理员', value: 'admin' }] : [
                { label: '教师', value: 'teacher' }, { label: '学生', value: 'student' },
              ]} />
            </Form.Item>
          </Col>
          <Col xs={12} md={8} xl={5}>
            <Form.Item name="status" label="状态" style={{ margin: 0 }}>
              <Select size="large" allowClear placeholder="全部" options={[
                { label: '启用', value: 'active' }, { label: '已禁用', value: 'disabled' },
              ]} />
            </Form.Item>
          </Col>
          <Col flex="auto">
            <Flex justify="end" gap={12}>
              <Button style={{ minWidth: 88 }} onClick={() => { form.resetFields(); search({}) }}>重置</Button>
              <Button style={{ minWidth: 88 }} type="primary" htmlType="submit">查询</Button>
            </Flex>
          </Col>
        </Row>
      </Form>
    </ProCard>
    <ProCard style={{ borderRadius: 8, minWidth: 0, minHeight: 'max(0px, 100dvh - 385px)' }}>
      <Flex wrap gap={12} justify="space-between" align="center" style={{ marginBottom: 16 }}>
        <h2 style={{ margin: 0, fontSize: token.fontSizeLG, fontWeight: 600 }}>{admins ? '管理员列表' : '用户列表'}</h2>
        <Flex gap={12} wrap>
          {!admins && <Button onClick={onImport}>批量导入</Button>}
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setAction({ kind: 'create' })}>
            新建账号
          </Button>
        </Flex>
      </Flex>
      {list.error && <Alert showIcon type="error" title={<span role="alert">数据刷新失败：{list.error}</span>}
        action={<Button onClick={list.refresh}>重试</Button>} />}
      {ids.length > 0 && <Flex wrap align="center" gap={12} style={{
        background: token.colorPrimaryBg, color: token.colorPrimary, borderRadius: 6,
        padding: '6px 16px', marginBottom: 12,
      }}>
        已选 {ids.length} 项
        <Button type="link" size="small" onClick={() => confirmBatch('active')}>批量启用</Button>
        <Button type="link" size="small" onClick={() => confirmBatch('disabled')}>批量禁用</Button>
        <Button type="link" size="small" onClick={() => setIds([])}>清空选择</Button>
      </Flex>}
      <Table<AdminAccount> rowKey="id" size="middle" loading={list.loading}
        scroll={{ x: 810 }} dataSource={list.data?.items ?? []}
        locale={{ emptyText: list.error ? '暂无可用数据' : '没有匹配的账号' }}
        rowSelection={admins ? undefined : {
          selectedRowKeys: ids, onChange: keys => setIds(keys.map(String)),
          getCheckboxProps: row => ({ 'aria-label': `选择账号 ${row.account}` }),
        }}
        pagination={{
          current: page, pageSize: size, total: list.data?.total ?? 0, showSizeChanger: true,
          hideOnSinglePage: admins && size === 10,
          showTotal: total => `共 ${total} 条`,
          onChange: (next, count) => { setIds([]); setPage(size === count ? next : 1); setSize(count) },
        }}
        columns={[
          { title: '账号', dataIndex: 'account', ellipsis: true },
          { title: '姓名', dataIndex: 'display_name', ellipsis: true },
          { title: '角色', dataIndex: 'role', width: 96, render: (_, row) => labels[row.role] },
          { title: '状态', dataIndex: 'status', width: 100, render: (_, row) => row.status === 'active'
            ? <Tag color="success" bordered={false}>启用</Tag> : <Tag color="warning" bordered={false}>已禁用</Tag> },
          { title: '创建时间', dataIndex: 'created_at', width: 132, render: (_, row) => row.created_at.slice(0, 10) },
          { title: '操作', key: 'actions', width: 210, render: (_, row) => <Flex>
            <Button type="link" size="small" onClick={() => setAction({ kind: 'edit', row })}>编辑</Button>
            <Button type="link" size="small" onClick={() => setAction({ kind: 'reset', row })}>重置密码</Button>
            <Button type="link" size="small" danger={row.status === 'active'}
              onClick={() => setAction({ kind: 'status', row })}>{row.status === 'active' ? '禁用' : '启用'}</Button>
          </Flex> },
        ]} />
    </ProCard>
    {action && <AccountEditor action={action} admins={admins} currentId={user?.userId}
      busy={busy} error={error} close={close} run={run} />}
  </Flex>
}
