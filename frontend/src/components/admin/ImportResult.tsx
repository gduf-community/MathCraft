import { useEffect, useState } from 'react'
import { CopyOutlined, EyeInvisibleOutlined, EyeOutlined } from '@ant-design/icons'
import { Alert, App, Button, Flex, Modal, Table, Tag, Typography } from 'antd'
import { saveFile, type Credential } from '../../api/adminImport'

export function ImportResult({ accounts, onBack, onReset }: {
  accounts: Credential[]
  onBack: () => void
  onReset: () => void
}) {
  const { message, modal } = App.useApp()
  const [details, setDetails] = useState(false)
  const teachers = accounts.filter(account => account.role === 'teacher').length
  const role = teachers === 0 ? '学生' : teachers === accounts.length ? '教师' : '师生'
  const [visible, setVisible] = useState<string | null>(null)
  useEffect(() => {
    if (!visible) return
    const hide = () => setVisible(null)
    const timer = window.setTimeout(hide, 15000)
    document.addEventListener('visibilitychange', hide)
    return () => {
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', hide)
    }
  }, [visible])

  async function copy(item: Credential) {
    try {
      await navigator.clipboard.writeText(`账号：${item.account}\n初始密码：${item.initial_password}`)
      void message.success('已复制该账号及初始密码，请私下分发并清理剪贴板')
    } catch {
      void message.error('复制失败，请单独查看或下载凭证')
    }
  }

  function download() {
    try {
      const lines = accounts.map(item => [
        '账号：' + item.account,
        '姓名：' + item.display_name.replace(/[\r\n\u2028\u2029]/g, ' '),
        '角色：' + (item.role === 'teacher' ? '教师' : '学生'),
        '初始密码：' + item.initial_password,
      ].join('\r\n'))
      saveFile(new Blob(['\uFEFF', lines.join('\r\n\r\n')], { type: 'text/plain;charset=utf-8' }), '账号凭证.txt')
    } catch {
      void message.error('下载失败，请重试或逐人复制')
    }
  }

  return <Flex vertical align="center" style={{ paddingTop: 'clamp(54px, 8vw, 104px)', textAlign: 'center' }}>
    <Tag color="success" variant="filled" style={{ paddingInline: 12 }}>成功</Tag>
    <Typography.Title level={3} style={{ margin: '32px 0' }}>
      已创建 {accounts.length} 个{role}账号
    </Typography.Title>
    <Typography.Text type="secondary">
      初始密码仅本次提供，请立即下载并安全分发。关闭后只能逐个重置。
    </Typography.Text>
    <Button type="primary" style={{ margin: '52px 0 20px', minWidth: 212 }} onClick={download}>
      下载账号与初始密码
    </Button>
    <Button type="link" onClick={onBack}>返回用户列表</Button>
    <Flex justify="center" wrap gap={12} style={{ marginTop: 24 }}>
      <Button type="text" onClick={() => setDetails(true)}>查看凭证</Button>
      <Button type="text" onClick={() => modal.confirm({
        title: '已妥善保存本批凭证？', content: '继续导入会清除当前页面的一次性密码。',
        okText: '清除并继续', cancelText: '取消', onOk: onReset,
      })}>继续导入</Button>
    </Flex>
    <Modal title="账号凭证" open={details} destroyOnHidden width={920} footer={null}
      onCancel={() => { setVisible(null); setDetails(false) }}>
      <Alert showIcon type="warning" title="请逐人安全分发，提醒用户登录后修改密码。下载的文件含明文密码，请在分发后删除。"
        style={{ marginBottom: 16 }} />
      <Table<Credential> rowKey="id" size="middle" dataSource={accounts} scroll={{ x: 720 }}
        onChange={() => setVisible(null)} pagination={{ hideOnSinglePage: true, pageSize: 10, showSizeChanger: false }}
        columns={[
          { title: '账号', dataIndex: 'account', ellipsis: true },
          { title: '姓名', dataIndex: 'display_name', ellipsis: true },
          { title: '角色', width: 80, render: (_, item) => item.role === 'teacher' ? '教师' : '学生' },
          { title: '初始密码', width: 300, render: (_, item) => {
            const shown = visible === item.id
            return <Flex align="center" gap={8}>
              <Typography.Text style={{ fontFamily: 'monospace', overflowWrap: 'anywhere' }}>
                {shown ? item.initial_password : '••••••••'}
              </Typography.Text>
              <Button type="text" aria-label={`${shown ? '隐藏' : '显示'} ${item.account} 的初始密码`}
                icon={shown ? <EyeInvisibleOutlined /> : <EyeOutlined />}
                onClick={() => setVisible(shown ? null : item.id)} />
            </Flex>
          } },
          { title: '操作', width: 130, render: (_, item) =>
            <Button type="link" icon={<CopyOutlined />} onClick={() => copy(item)}>复制凭证</Button> },
        ]}
      />
    </Modal>
  </Flex>
}
