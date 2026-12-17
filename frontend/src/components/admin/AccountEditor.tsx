import { Alert, Button, Drawer, Flex, Form, Input, Modal, Select, Typography } from 'antd'
import { validateNewPassword } from '../../api/auth'
import {
  createAdminAccount, resetAdminPassword, setAdminAccountStatus, updateAdminAccount,
  type AdminAccount,
} from '../../api/backend'
import { batchAccountStatus } from '../../api/adminAccounts'

export type AccountAction =
  | { kind: 'create' }
  | { kind: 'edit' | 'reset'; row: AdminAccount }
  | { kind: 'status'; row: AdminAccount }
  | { kind: 'batch'; ids: string[]; names: string[]; status: AdminAccount['status'] }

interface Props {
  action: AccountAction
  admins: boolean
  currentId?: string
  busy: boolean
  error: string
  close: () => void
  run: (save: () => Promise<unknown>, success: string, revoke?: boolean) => void
}

const roles = [
  { label: '教师', value: 'teacher' }, { label: '学生', value: 'student' },
]

export function AccountEditor({ action, admins, currentId, busy, error, close, run }: Props) {
  const [form] = Form.useForm<Parameters<typeof createAdminAccount>[0]>()
  const self = 'row' in action && action.row.id === currentId
  const feedback = error && <Alert type="error" showIcon title={<span role="alert">{error}</span>} />
  if (action.kind === 'batch' || action.kind === 'status') {
    const disable = action.kind === 'batch' ? action.status === 'disabled' : action.row.status === 'active'
    const verb = disable ? '禁用' : '启用'
    const target = action.kind === 'batch' ? `所选 ${action.ids.length} 个账号` : `账号「${action.row.account}」`
    const names = action.kind === 'batch' ? action.names : [action.row.display_name]
    const people = names.slice(0, 4).join('、') + (names.length > 4 ? `等 ${names.length} 人` : '')
    return <Modal open centered width={460} closable={false} title={`${verb}${target}？`}
      okText={`确认${verb}`} cancelText="取消" styles={{ body: { paddingBlock: 18 } }}
      cancelButtonProps={{ style: { minWidth: 96 }, disabled: busy }}
      confirmLoading={busy} okButtonProps={{ danger: disable, style: { minWidth: 112 } }} onCancel={close}
      onOk={() => run(() => action.kind === 'batch'
        ? batchAccountStatus(action.ids, action.status)
        : setAdminAccountStatus(action.row.id, disable ? 'disable' : 'restore'),
      `${target}已${verb}`, self && disable)}>
      {disable ? <Flex vertical gap={12}>
        <span>{people}的所有登录会话将立即失效。</span>
        <Typography.Text type="secondary">重新启用后需再次登录。</Typography.Text>
      </Flex> : <span>{people}可使用原密码登录。</span>}
      {self && disable && <Alert type="warning" title="你将退出当前账号，需由其他管理员恢复。" />}
      {feedback}
    </Modal>
  }

  const creating = action.kind === 'create'
  const resetting = action.kind === 'reset'
  const label = creating ? '创建账号' : resetting ? '确认重置' : '保存修改'
  return <Drawer open size={512} closable={false} onClose={close}
    title={creating ? '新建账号' : resetting ? '重置密码' : '编辑账号'}
    styles={{ header: { padding: '32px 32px 16px', border: 0 }, body: { padding: 32 },
      footer: { padding: '16px 32px 32px', border: 0 } }}
    footer={<Flex justify="end" gap={12}>
      <Button disabled={busy} onClick={close} style={{ minWidth: 96 }}>取消</Button>
      <Button type="primary" aria-label={label} loading={busy} onClick={() => form.submit()} style={{ minWidth: 96 }}>{label}</Button>
    </Flex>}>
    <Form form={form} layout="vertical" requiredMark={false} disabled={busy}
      initialValues={creating ? { role: admins ? 'admin' : 'teacher' } : {
        account: action.row.account, role: action.row.role, display_name: action.row.display_name,
      }}
      onFinish={values => {
        if (action.kind === 'create') {
          run(() => createAdminAccount({
            ...values, account: values.account.trim(), display_name: values.display_name.trim(),
          }), '账号已创建，请提醒用户登录后修改初始密码、按需绑定邮箱')
        } else if (action.kind === 'edit') {
          run(() => updateAdminAccount(action.row.id, values.display_name.trim()), '名称已更新')
        } else {
          run(() => resetAdminPassword(action.row.id, values.password), '密码已重置，请使用新密码登录并及时修改', self)
        }
      }}>
      <Form.Item name="account" label="登录账号" rules={creating ? [
        { required: true, pattern: /^[A-Za-z0-9_.-]+$/, message: '请输入字母、数字、下划线、点或短横线' },
      ] : []}>
        <Input size="large" maxLength={64} disabled={!creating || busy} placeholder="输入登录账号" autoComplete="off" />
      </Form.Item>
      {!resetting && <>
        <Form.Item name="display_name" label="姓名" rules={[{ required: true, whitespace: true, message: '请输入姓名' }]}>
          <Input size="large" maxLength={64} placeholder="输入显示名称" />
        </Form.Item>
        <Form.Item name="role" label="角色">
          <Select size="large" disabled={!creating || admins || busy}
            options={admins ? [{ label: '管理员', value: 'admin' }] : roles} />
        </Form.Item>
      </>}
      {(creating || resetting) && <Form.Item name="password" label={creating ? '初始密码' : '新密码'}
        rules={[{ validator: async (_, value?: string) => {
          const problem = validateNewPassword(value ?? '')
          if (problem) throw new Error(problem)
        } }]}>
        <Input.Password size="large" autoComplete="new-password" placeholder="输入 8 至 64 位密码" />
      </Form.Item>}
      {creating && !admins && <Typography.Text type="secondary">一次创建多人时，可使用批量导入。</Typography.Text>}
      {resetting && <Alert type="warning" showIcon title={self
        ? '重置后将退出当前账号，请使用新密码重新登录。' : '重置后，该账号的所有登录会话将失效。'} />}
      {feedback}
    </Form>
  </Drawer>
}
