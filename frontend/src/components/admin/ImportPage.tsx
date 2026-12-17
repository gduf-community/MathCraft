import { useEffect, useRef, useState } from 'react'
import { ProCard } from '@ant-design/pro-components'
import { Alert, Button, Flex, Grid, Modal, Table, Tag, Typography } from 'antd'
import {
  createBatch, manualTemplate, previewAccounts, type Credential, type ImportRow,
} from '../../api/adminImport'
import { ApiError, onSessionCleared } from '../../api/session'
import { ManualInput, TemplateInput, type Draft } from './ImportForms'
import { ImportResult } from './ImportResult'

const card = { borderRadius: 8, background: '#fff', minWidth: 0 }
const initialRows: Draft[] = [{ key: 1, account: '', display_name: '', role: 'student' }]

function Progress({ step }: { step: number }) {
  const { md } = Grid.useBreakpoint()
  return <Flex align="center" justify="space-between" style={{
    maxWidth: 820, margin: '0 auto', paddingTop: 'clamp(0px, 8vh - 56px, 16px)',
  }}>
    {['上传文件', '核对信息', '领取初始密码'].map((label, index) => {
      const active = index <= step
      return <Flex key={label} align="center" style={{ flex: index === 2 ? 'none' : 1 }}>
        <Flex vertical={!md} align="center" gap={md ? 14 : 6} aria-current={index === step ? 'step' : undefined}>
          <span style={{
            width: 32, lineHeight: '32px', textAlign: 'center', borderRadius: '50%',
            color: active ? '#fff' : '#667085', background: active ? '#1677ff' : '#f5f7fa',
          }}>{index + 1}</span>
          <Typography.Text style={{ fontSize: md ? 15 : 12, color: active ? '#172438' : '#536275' }}>
            {label}
          </Typography.Text>
        </Flex>
        {index !== 2 && <span style={{ flex: 1, height: 1, background: '#e9edf2', marginInline: md ? 32 : 6 }} />}
      </Flex>
    })}
  </Flex>
}

function Preview({ rows, manual, fileName, eligible, creating, onEdit, onConfirm }: {
  rows: ImportRow[]
  manual: boolean
  fileName?: string
  eligible: boolean
  creating: boolean
  onEdit: () => void
  onConfirm: () => void
}) {
  const [errorsOnly, setErrorsOnly] = useState(false)
  const invalid = rows.filter(row => row.errors.length)
  const ordered = errorsOnly ? invalid : [...invalid, ...rows.filter(row => !row.errors.length)]
  return <Flex vertical style={{ padding: eligible ? '0 4px' : '0 clamp(0px, 2vw, 20px)' }}>
    {eligible ? <Alert type="success" showIcon
      style={{ margin: '18px -28px 40px', padding: '12px 20px', border: 0, background: '#ecfbf4' }}
      title={`${rows.length} 行全部通过预检。提交时将再次检查账号是否已被占用。`} /> :
      <Flex vertical gap={12} style={{ marginBottom: 30 }}>
        <Typography.Text strong style={{ fontSize: 17, overflowWrap: 'anywhere' }}>
          {manual ? '手动录入' : fileName}<span style={{ marginInline: 20 }}>·</span>
          共 {rows.length} 人，{invalid.length} 行需要修正
        </Typography.Text>
        <Flex justify="space-between" align="center" wrap gap={8}>
          <Typography.Text type="danger">
            {manual ? '请返回修改后重新预检。' : '请修正原文件后重新上传。'}当前没有创建任何账号。
          </Typography.Text>
          <Button size="small" type="link" onClick={() => setErrorsOnly(!errorsOnly)}>
            {errorsOnly ? '查看全部' : '只看错误'}
          </Button>
        </Flex>
      </Flex>}
    <Table<ImportRow> key={String(errorsOnly)} rowKey="row" scroll={{ x: 660 }}
      dataSource={ordered} pagination={{ hideOnSinglePage: true, defaultPageSize: 10 }}
      columns={[
        { title: '行号', render: (_, row) => row.row - (manual ? 1 : 0) },
        { title: '账号', ellipsis: true, render: (_, row) => row.item?.account ?? '—' },
        { title: '姓名', ellipsis: true, render: (_, row) => row.item?.display_name ?? '—' },
        { title: '角色', render: (_, row) => row.item ? (row.item.role === 'teacher' ? '教师' : '学生') : '—' },
        { title: '预检结果', render: (_, row) => row.errors.length
          ? <Tag color="error" variant="filled" style={{ whiteSpace: 'normal' }}>{row.errors.join('；')}</Tag>
          : <Tag color="success" variant="filled">可用</Tag> },
      ]} />
    {eligible && <Typography.Text type="secondary" style={{ marginTop: 48 }}>
      系统会为每人生成独立的初始密码。创建成功后请立即下载并安全分发。
    </Typography.Text>}
    <Flex justify={eligible ? 'end' : 'space-between'} wrap gap={14}
      style={{ marginTop: 'clamp(32px, 8vw, 112px)', paddingBottom: 36 }}>
      <Button type={eligible ? 'default' : 'primary'} disabled={creating} onClick={onEdit}
        style={{ minWidth: eligible ? 96 : 124 }}>{manual ? '返回修改' : '重新上传'}</Button>
      <Button type="primary" disabled={!eligible || creating} onClick={onConfirm}
        style={{ minWidth: eligible ? 174 : 136 }}>确认创建 {rows.length} 人</Button>
    </Flex>
  </Flex>
}

export function ImportPage({ onBack, onDirty, onBusy }: {
  onBack: () => void
  onDirty: (dirty: boolean) => void
  onBusy: (busy: boolean) => void
}) {
  const [manual, setManual] = useState(false)
  const [file, setFile] = useState<File | null>(null)
  const [drafts, setDrafts] = useState(initialRows)
  const [rows, setRows] = useState<ImportRow[]>([])
  const [accounts, setAccounts] = useState<Credential[]>([])
  const [error, setError] = useState('')
  const [checking, setChecking] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [creating, setCreating] = useState(false)
  const submitting = useRef(false)
  const dirty = !!file || drafts !== initialRows || !!rows.length || !!accounts.length || creating
  const teachers = rows.filter(row => row.item?.role === 'teacher').length
  const eligible = rows.length > 0 && rows.every(row => row.item && !row.errors.length)

  useEffect(() => {
    onDirty(dirty)
    if (!dirty) return
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault()
      event.returnValue = true
    }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty, onDirty])
  useEffect(() => () => onDirty(false), [onDirty])
  useEffect(() => () => onBusy(false), [onBusy])
  useEffect(() => {
    const clear = () => {
      setAccounts([])
      setFile(null)
      setDrafts(initialRows)
      setRows([])
      setConfirming(false)
      setError('')
    }
    const unsubscribe = onSessionCleared(clear)
    window.addEventListener('pagehide', clear)
    return () => {
      unsubscribe()
      window.removeEventListener('pagehide', clear)
    }
  }, [])

  async function inspect() {
    const source = manual ? manualTemplate(drafts) : file
    if (!source || checking) return
    setChecking(true)
    setError('')
    try {
      setRows(await previewAccounts(source))
    } catch (cause) {
      setError(cause instanceof ApiError && ['INVALID_TEMPLATE', 'FILE_TOO_LARGE'].includes(cause.code)
        ? '请按模板填写三列纯文本，最多 500 人、512 KiB，不支持公式或多工作表。'
        : '预检失败，请检查网络和登录状态后重试。')
    } finally {
      setChecking(false)
    }
  }

  async function submit() {
    if (!eligible || submitting.current) return
    submitting.current = true
    setCreating(true)
    onBusy(true)
    try {
      const credentials = await createBatch(rows)
      setAccounts(credentials)
      setFile(null)
      setDrafts(initialRows)
      setRows([])
    } catch (cause) {
      setRows([])
      if (cause instanceof ApiError && cause.code === 'ACCOUNT_EXISTS') {
        setError('账号已存在或批内重复，整批未创建。请重新预检并修改冲突账号。')
      } else if (cause instanceof ApiError && cause.status === 422) {
        setError('账号信息校验失败，请检查后重新预检。')
      } else {
        setError('未能确认创建结果，请先返回账号管理核实，避免重复提交。已创建但未收到凭证的账号需单独重置密码。')
      }
    } finally {
      setConfirming(false)
      setCreating(false)
      submitting.current = false
      onBusy(false)
    }
  }

  return <ProCard style={{ ...card, minHeight: 'min(clamp(520px, 71vh, 680px), 100vh - 186px)' }}
    styles={{ body: { padding: 'clamp(16px, 4vh - 12px, 24px) 24px' } }}>
    {eligible ? <Typography.Text strong style={{ fontSize: 17 }}>确认创建账号</Typography.Text> :
      <Progress step={accounts.length ? 2 : rows.length ? 1 : 0} />}
    {accounts.length ? <ImportResult accounts={accounts} onBack={onBack} onReset={() => setAccounts([])} /> :
      rows.length ? <div style={{ marginTop: eligible ? 0 : 48 }}>
        <Preview rows={rows} manual={manual} fileName={file?.name} eligible={eligible} creating={creating}
          onEdit={() => { setRows([]); if (!manual) setFile(null) }} onConfirm={() => setConfirming(true)} />
      </div> :
      <Flex vertical gap={16} style={{
        margin: 'min(clamp(36px, 5vw, 68px), clamp(16px, 24vh - 148px, 68px)) auto clamp(0px, 12vh - 84px, 24px)',
        maxWidth: manual ? 1040 : 848,
      }}>
        {error && <Alert showIcon type="error" title={error}
          action={!manual && <Button size="small" disabled={checking} onClick={onBack}>返回用户列表</Button>} />}
        {manual ? <>
          <ManualInput rows={drafts} disabled={checking} onChange={setDrafts} />
          <Flex justify="space-between" wrap gap={12}>
            <Flex gap={12} wrap>
              <Button disabled={checking} onClick={() => { setManual(false); setError('') }}>文件导入</Button>
              <Button type="link" disabled={checking} onClick={onBack}>返回用户列表</Button>
            </Flex>
            <Button type="primary" loading={checking} onClick={inspect}
              disabled={!drafts.some(row => row.account.trim() || row.display_name.trim())}>开始预检</Button>
          </Flex>
        </> : <TemplateInput file={file} onChange={setFile} disabled={checking} onInspect={inspect}
          onManual={() => { setManual(true); setError('') }} />}
      </Flex>}
    <Modal open={confirming} title="确认批量创建账号" okText="确认创建" cancelText="取消"
      confirmLoading={creating} closable={!creating} keyboard={!creating}
      cancelButtonProps={{ disabled: creating }} onCancel={() => { if (!submitting.current) setConfirming(false) }}
      onOk={submit}>
      <Flex vertical gap={16}>
        <Typography.Text>即将创建 {rows.length} 个账号，其中教师 {teachers} 人、学生 {rows.length - teachers} 人。</Typography.Text>
        <Alert showIcon type="warning" title="每人将获得独立的随机初始密码"
          description="密码只在本次创建成功后返回。请勿刷新或关闭页面，创建完成后请立即安全保存凭证。" />
      </Flex>
    </Modal>
  </ProCard>
}
