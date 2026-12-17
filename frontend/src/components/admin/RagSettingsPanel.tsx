import { useEffect, useRef, useState } from 'react'
import { ProCard } from '@ant-design/pro-components'
import {
  Alert, Button, Divider, Flex, Form, Grid, Input, Modal, Progress, Skeleton,
  Table, Tag, Typography, theme,
} from 'antd'
import { getAdminRagSettings, rebuildAdminRagSettings, saveAdminRagSettings, testAdminRagSettings } from '../../api/adminRagSettings'
import type { AdminRagSettings, RagService } from '../../api/adminRagSettings'
import { ApiError } from '../../api/session'
import { useAdminLayout } from './useAdminLayout'
import { useToast } from '../../store/ToastContext'

interface ServiceDraft { model: string; baseUrl: string; apiKey: string }
interface SettingsDraft { embedding: ServiceDraft; rerank: ServiceDraft }
type FieldErrors = Partial<Record<RagService, string>>

const EMPTY_DRAFT: SettingsDraft = {
  embedding: { model: '', baseUrl: '', apiKey: '' },
  rerank: { model: '', baseUrl: '', apiKey: '' },
}
const STATUS_LABELS = {
  idle: '尚未启动', queued: '等待重建', running: '运行中', succeeded: '重建成功', failed: '重建失败',
}
const cardStyle = { borderRadius: 8, minWidth: 0, overflowWrap: 'anywhere' } as const

function toDraft(snapshot: AdminRagSettings): SettingsDraft {
  const embedding = snapshot.pending ?? snapshot.active
  return {
    embedding: { model: embedding.embedding_model, baseUrl: embedding.embedding_base_url, apiKey: '' },
    rerank: { model: snapshot.active.rerank_model, baseUrl: snapshot.active.rerank_base_url, apiKey: '' },
  }
}

function validateService(draft: ServiceDraft): string | undefined {
  if (!draft.model.trim()) return '请填写模型名称'
  try {
    const url = new URL(draft.baseUrl.trim())
    if (!['http:', 'https:'].includes(url.protocol) || !url.hostname || url.username || url.password
      || url.href.includes('?') || url.href.includes('#')) {
      return '请使用 http(s) 服务地址，不可包含用户名、密码、查询参数或片段'
    }
  } catch {
    return '请填写完整的 http(s) 服务地址'
  }
  return undefined
}

function isRebuilding(snapshot: AdminRagSettings | null): boolean {
  return snapshot?.rebuild.status === 'queued' || snapshot?.rebuild.status === 'running'
}

function ragErrorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 404) return '当前后端未提供模型与检索接口，请确认已完成数据库迁移并重启到当前版本'
    if (error.status === 502 || error.status === 503 || error.status === 504) return '后端或数据服务暂不可用，请检查服务运行状态后重试'
    if (error.code === 'RAG_SETTINGS_CONFLICT') return '配置已被更新，请刷新状态并载入已保存配置后重试'
    if (error.code === 'RAG_REBUILD_BUSY') return '索引正在重建，请刷新状态查看进度，完成后再修改配置'
    if (error.code === 'RAG_INGESTION_BUSY') return '资料正在处理，请等待处理完成后重试重建'
  }
  if (error instanceof TypeError) return '无法连接后端，请检查网络和后端服务是否已启动'
  return error instanceof Error ? error.message : '操作失败，请重试'
}

interface RagSettingsPanelProps {
  page?: 'embed' | 'rerank' | 'index'
  onDirtyChange?: (dirty: boolean) => void
  onBusyChange?: (busy: boolean) => void
}

/** 管理员系统配置；草稿只保存在组件内存，刷新状态不会覆盖编辑内容。 */
export function RagSettingsPanel(props: RagSettingsPanelProps) {
  return <RagContent key={props.page ?? 'embed'} {...props} />
}

function RagContent({ page = 'embed', onDirtyChange, onBusyChange }: RagSettingsPanelProps) {
  const service = page === 'rerank' ? 'rerank' : 'embedding'
  const [testResult, setTestResult] = useState<{ model: string; ms: number; ok: boolean } | null>(null)
  const { showToast } = useToast()
  const { token } = theme.useToken()
  const desktop = Grid.useBreakpoint().lg
  const { compact, spacious } = useAdminLayout()
  const inputHeight = spacious ? 38 : compact ? 32 : 36
  const gap = spacious ? 16 : 12
  const noticeStyle = { background: token.colorPrimaryBg, border: 0, padding: spacious ? '14px 20px' : '8px 16px' }
  const noticeIcon = <span style={{ width: 12, height: 12, borderRadius: '50%', flexShrink: 0,
    background: token.colorPrimary, marginInlineEnd: 14 }} />
  const [snapshot, setSnapshot] = useState<AdminRagSettings | null>(null)
  const [draft, setDraft] = useState<SettingsDraft>(EMPTY_DRAFT)
  const [errors, setErrors] = useState<FieldErrors>({})
  const [loadError, setLoadError] = useState('')
  const [refreshing, setRefreshing] = useState(true)
  const [refreshVersion, setRefreshVersion] = useState(0)
  const [busy, setBusyState] = useState<'save' | 'rebuild' | RagService | null>(null)
  const [confirmRebuild, setConfirmRebuild] = useState(false)
  const [draftRevision, setDraftRevision] = useState<number | null>(null)
  const snapshotRef = useRef<AdminRagSettings | null>(null)
  const requestGeneration = useRef(0)
  const mutationBusy = useRef(false)
  const mounted = useRef(false)
  const running = isRebuilding(snapshot)

  function setBusy(value: 'save' | 'rebuild' | RagService | null) {
    setBusyState(value)
    onBusyChange?.(value !== null)
  }

  useEffect(() => () => onBusyChange?.(false), [onBusyChange])

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; requestGeneration.current += 1 }
  }, [])

  useEffect(() => {
    let active = true
    let inFlight = false
    async function load() {
      if (inFlight || mutationBusy.current) return
      inFlight = true
      const generation = ++requestGeneration.current
      setRefreshing(true)
      try {
        const next = await getAdminRagSettings()
        if (!active || generation !== requestGeneration.current) return
        const previous = snapshotRef.current
        if (previous && next.revision < previous.revision) return
        if (previous && next.revision !== previous.revision) setConfirmRebuild(false)
        snapshotRef.current = next
        setSnapshot(next)
        setLoadError('')
        if (!previous) { setDraft(toDraft(next)); setDraftRevision(next.revision) }
        if (isRebuilding(previous) && !isRebuilding(next)) {
          if (next.rebuild.status === 'succeeded') showToast('索引重建成功，已切换到新的嵌入配置', 'success')
          if (next.rebuild.status === 'failed') showToast('索引重建失败，旧配置继续可用，请查看错误后重试', 'error')
        }
      } catch (error: unknown) {
        if (active && generation === requestGeneration.current) {
          setLoadError(ragErrorMessage(error))
        }
      } finally {
        inFlight = false
        if (active && generation === requestGeneration.current) setRefreshing(false)
      }
    }
    void load()
    const timer = running ? window.setInterval(() => void load(), 2000) : undefined
    return () => { active = false; window.clearInterval(timer) }
  }, [refreshVersion, running, showToast])

  function edit(service: RagService, next: ServiceDraft) {
    setTestResult(null)
    setDraft(current => ({ ...current, [service]: next }))
    setErrors(current => ({ ...current, [service]: undefined }))
    setConfirmRebuild(false)
  }

  function acceptSnapshot(next: AdminRagSettings, resetDraft: boolean) {
    requestGeneration.current += 1
    snapshotRef.current = next
    setSnapshot(next)
    setLoadError('')
    setRefreshing(false)
    if (resetDraft) { setDraft(toDraft(next)); setDraftRevision(next.revision); setErrors({}) }
  }

  function reportError(error: unknown) {
    if (!mounted.current) return
    showToast(ragErrorMessage(error), 'error')
    if (error instanceof ApiError && ['RAG_SETTINGS_CONFLICT', 'RAG_REBUILD_BUSY', 'RAG_INGESTION_BUSY'].includes(error.code)) {
      setRefreshVersion(value => value + 1)
    }
  }

  async function save() {
    const nextErrors = { embedding: validateService(draft.embedding), rerank: validateService(draft.rerank) }
    setErrors(nextErrors)
    if (!snapshot || mutationBusy.current || running || page === 'index' || !dirty || nextErrors[service]) return
    if (nextErrors[service === 'embedding' ? 'rerank' : 'embedding']) {
      showToast('另一项服务配置不完整，请检查嵌入模型与重排模型的服务地址和名称', 'error')
      return
    }
    if (draftRevision !== snapshot.revision) {
      showToast('配置版本已变化，请先载入已保存配置，再重新编辑', 'error')
      return
    }
    mutationBusy.current = true
    requestGeneration.current += 1
    setBusy('save')
    try {
      const next = await saveAdminRagSettings({
        embedding_model: draft.embedding.model.trim(), embedding_base_url: draft.embedding.baseUrl.trim(),
        ...(draft.embedding.apiKey.trim() ? { embedding_api_key: draft.embedding.apiKey.trim() } : {}),
        rerank_model: draft.rerank.model.trim(), rerank_base_url: draft.rerank.baseUrl.trim(),
        ...(draft.rerank.apiKey.trim() ? { rerank_api_key: draft.rerank.apiKey.trim() } : {}),
        revision: snapshot.revision,
      })
      if (!mounted.current) return
      setTestResult(null)
      acceptSnapshot(next, true)
      setConfirmRebuild(false)
      showToast(next.pending
        ? '配置已保存；嵌入配置需手动重建索引后应用，重排配置和仅密钥更新对后续请求生效'
        : '配置已保存，将用于后续请求', 'success')
    } catch (error: unknown) {
      reportError(error)
    } finally {
      mutationBusy.current = false
      if (mounted.current) { setBusy(null); setRefreshing(false) }
    }
  }

  async function test(service: RagService) {
    const values = draft[service]
    const error = validateService(values)
    setErrors(current => ({ ...current, [service]: error }))
    if (error || mutationBusy.current || running) return
    mutationBusy.current = true
    setBusy(service)
    setTestResult(null)
    const start = performance.now()
    function finish(ok: boolean) {
      if (mounted.current) setTestResult({
        model: values.model.trim(), ms: Math.round(performance.now() - start), ok,
      })
    }
    try {
      const result = await testAdminRagSettings({
        service, model: values.model.trim(), base_url: values.baseUrl.trim(),
        ...(values.apiKey.trim() ? { api_key: values.apiKey.trim() } : {}),
      })
      finish(true)
      if (mounted.current) showToast(result.message || '连接测试成功', 'success')
    } catch (error: unknown) {
      finish(false)
      reportError(error)
    } finally {
      mutationBusy.current = false
      if (mounted.current) setBusy(null)
    }
  }

  async function rebuild() {
    if (!snapshot || mutationBusy.current || !canRebuild || !confirmRebuild) return
    mutationBusy.current = true
    requestGeneration.current += 1
    setBusy('rebuild')
    try {
      const next = await rebuildAdminRagSettings(snapshot.revision)
      if (!mounted.current) return
      acceptSnapshot(next, false)
      setConfirmRebuild(false)
      showToast(next.rebuild.status === 'failed' ? '索引重建失败，旧配置继续可用'
        : next.rebuild.status === 'succeeded' ? '索引重建成功，已应用嵌入配置' : '重建已提交，可在此查看进度',
      next.rebuild.status === 'failed' ? 'error' : 'success')
    } catch (error: unknown) {
      reportError(error)
    } finally {
      mutationBusy.current = false
      if (mounted.current) { setBusy(null); setRefreshing(false) }
    }
  }

  const savedDraft = snapshot ? toDraft(snapshot) : EMPTY_DRAFT
  const values = draft[service]
  const dirty = page !== 'index' && (values.model !== savedDraft[service].model
    || values.baseUrl !== savedDraft[service].baseUrl || Boolean(values.apiKey))
  const locked = Boolean(busy) || running
  const canRebuild = !locked && !dirty && Boolean(snapshot?.pending || snapshot?.rebuild.status === 'failed')

  useEffect(() => { onDirtyChange?.(dirty) }, [dirty, onDirtyChange])
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange])
  useEffect(() => {
    if (!dirty && busy === null) return
    const preventLoss = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', preventLoss)
    return () => window.removeEventListener('beforeunload', preventLoss)
  }, [dirty, busy])

  const refresh = (
    <Button type="link" loading={refreshing} disabled={Boolean(busy)}
      onClick={() => setRefreshVersion(value => value + 1)}>刷新状态</Button>
  )
  const error = loadError && (
    <Alert type="error" showIcon title={`状态刷新失败：${loadError}`}
      description="请刷新状态后重试，当前编辑内容会保留。" />
  )
  if (!snapshot) return (
    <ProCard style={cardStyle} extra={refresh} title="读取系统配置">
      {error || <Skeleton active />}
    </ProCard>
  )

  const { active, pending, rebuild: task, vector_store: store } = snapshot
  const embedding = service === 'embedding'
  const model = embedding ? active.embedding_model : active.rerank_model
  const url = embedding ? active.embedding_base_url : active.rerank_base_url
  const configured = embedding ? active.embedding_key_configured : active.rerank_key_configured
  const stale = draftRevision !== snapshot.revision
  const fieldError = errors[service]
  const modelError = fieldError && !values.model.trim() ? fieldError : undefined
  const urlError = modelError ? undefined : fieldError

  if (page === 'index') {
    const progress = Math.round(Math.min(100, Math.max(0, task.progress)))
    const failed = task.status === 'failed'
    const target = pending ?? active
    const showProgress = task.status !== 'idle' || !pending
    const statusColor = failed ? 'error' : running ? 'processing' : task.status === 'succeeded' ? 'success' : 'default'
    const storage = (
      <details>
        <summary style={{ cursor: 'pointer', color: store.available ? token.colorSuccessText : token.colorError }}>
          Chroma · 存储{store.available ? '可用' : '不可用'}
        </summary>
        <Typography.Text type="secondary">存储路径（只读） · {store.path || '未提供'}</Typography.Text>
      </details>
    )
    const rows = [
      { key: 'active', name: '当前生效', config: active },
      ...(pending ? [{ key: 'pending', name: '目标配置', config: pending }] : []),
    ]
    return (
      <Flex vertical gap={gap} style={{ minWidth: 0 }}>
        {error}
        {showProgress && <>
          <Alert showIcon icon={noticeIcon} style={noticeStyle} type="info"
            title="当前查询继续使用生效索引。新索引重建成功后自动切换，失败时保留原索引。" />
          <ProCard variant="outlined" style={{ ...cardStyle, minHeight: desktop && spacious ? 244 : undefined }}
            title="重建进度" extra={<Tag variant="filled" color={statusColor}>{STATUS_LABELS[task.status]}</Tag>}>
            <Flex vertical gap={20} role="status" aria-live="polite">
              <Flex justify="space-between" align="center" wrap gap={8}>
                <Typography.Text style={{ fontSize: 16 }}>{task.stage || '暂无重建任务'}</Typography.Text>
                <Typography.Text strong style={{ color: failed ? token.colorError : token.colorPrimary, fontSize: 18 }}>
                  {progress}%
                </Typography.Text>
              </Flex>
              <Progress aria-label="索引重建进度" percent={progress} showInfo={false} size={{ height: 10 }}
                status={failed ? 'exception' : running ? 'active' : task.status === 'succeeded' ? 'success' : 'normal'} />
              <Flex wrap align="center" gap={16}>
                {storage}
                {running && <Typography.Text type="secondary">每 2 秒更新状态</Typography.Text>}
              </Flex>
              {task.error && <Alert type="error" showIcon title={task.error} />}
            </Flex>
          </ProCard>
        </>}
        <ProCard variant="outlined" style={{ ...cardStyle, minHeight: desktop && spacious ? (showProgress ? 320 : 580) : undefined }}
          title="索引配置" extra={
            <Flex wrap gap={8}>
              {refresh}
              {!running && <Button type="primary" style={{ minWidth: 124 }} disabled={!canRebuild}
                onClick={() => setConfirmRebuild(true)} aria-label={failed ? '重试重建' : '重建索引并应用'}>
                {failed ? '重试重建' : '重建索引'}
              </Button>}
            </Flex>
          }>
          <Flex vertical gap={16}>
            <Table pagination={false} dataSource={rows} tableLayout="fixed" columns={[
              { title: '配置', render: (_, row) => (
                <span style={{ color: row.key === 'pending' ? token.colorPrimary : undefined }}>{row.name}</span>
              ) },
              { title: '嵌入模型', render: (_, { config }) => (
                <details style={{ overflowWrap: 'anywhere' }}>
                  <summary style={{ cursor: 'pointer' }}>{config.embedding_model || '未配置模型'}</summary>
                  <Flex vertical gap={4}>
                    <Typography.Text type="secondary">{config.embedding_base_url || '未配置服务地址'}</Typography.Text>
                    <Typography.Text type="secondary">{config.embedding_key_configured ? '密钥已配置' : '密钥未配置'}</Typography.Text>
                  </Flex>
                </details>
              ) },
              { title: '状态', width: desktop ? '33%' : 94, render: (_, row) => row.key === 'active'
                ? <Tag variant="filled" color="success">已生效</Tag>
                : <Tag variant="filled" color={running ? 'processing' : 'warning'}>{running ? '重建中' : '待重建'}</Tag> },
            ]} />
            {!showProgress && storage}
            {store.message && <Typography.Text type="secondary">{store.message}</Typography.Text>}
          </Flex>
        </ProCard>
        <Modal title="确认重建全部向量索引？" open={confirmRebuild} centered width={528}
          closable={false} mask={{ closable: false }} keyboard={!busy}
          okText="确认重建" cancelText="取消" confirmLoading={busy === 'rebuild'}
          okButtonProps={{ 'aria-label': '确认重建并应用', disabled: !canRebuild, style: { minWidth: 110 } }}
          cancelButtonProps={{ disabled: Boolean(busy), 'aria-label': '取消', style: { minWidth: 96 } }}
          onOk={() => void rebuild()} onCancel={() => { if (!busy) setConfirmRebuild(false) }}>
          <Flex vertical gap={16} style={{ paddingBlock: 16, overflowWrap: 'anywhere' }}>
            <Flex wrap gap={16} style={{ fontSize: 16 }}>
              <span>目标模型</span><span>{target.embedding_model}</span>
            </Flex>
            {target.embedding_base_url !== active.embedding_base_url && (
              <Typography.Text>目标地址 · {target.embedding_base_url}</Typography.Text>
            )}
            <Typography.Text type="secondary">
              重建完成前继续使用原索引。若重建失败，原索引将保留。重建复用已解析片段，无需重新 OCR。期间所有用户暂时无法变更资料，提交后可离开页面。
            </Typography.Text>
          </Flex>
        </Modal>
      </Flex>
    )
  }

  return (
    <Flex vertical gap={gap} style={{ minWidth: 0 }}>
      {error}
      <Alert type="info" showIcon icon={noticeIcon} style={noticeStyle} title={embedding
        ? '修改模型或地址后，需要手动重建索引才能生效。'
        : '重排配置保存后用于后续检索。'} />
      {running && <Alert showIcon type="warning" title="正在重建索引，完成后可继续编辑和测试。" />}
      {stale && <Alert showIcon type="warning" title="配置版本已变化，草稿保留。请先载入已保存配置，再重新编辑。" />}
      <div style={{ display: 'grid', gap, gridTemplateColumns: desktop
        ? 'minmax(0, 1.9fr) minmax(0, 1fr)' : 'minmax(0, 1fr)' }}>
        <div style={{ minWidth: 0 }}>
          <ProCard variant="outlined" style={{ ...cardStyle, height: '100%' }} title="连接配置"
            styles={{ body: { padding: desktop && spacious ? '20px 52px 52px 32px' : compact ? '12px 20px' : '16px 24px' } }}
            extra={dirty && <Tag color="warning">有未保存修改</Tag>}>
            <Form layout="vertical" disabled={locked} onFinish={() => void save()} requiredMark={false}
              style={{ display: 'flex', flexDirection: 'column', minHeight: desktop && spacious ? 'min(490px, 100dvh - 424px)' : undefined }}>
              <Form.Item label={<Typography.Text type="secondary">服务地址</Typography.Text>} htmlFor={service + '-url'} validateStatus={urlError ? 'error' : undefined}
                help={urlError && <span role="alert" id={service + '-error'}>{urlError}</span>}>
                <Input style={{ height: inputHeight }} id={service + '-url'} type="url" required placeholder="https://api.example.com/v1"
                  value={values.baseUrl} aria-invalid={Boolean(urlError)} aria-describedby={urlError ? service + '-error' : undefined}
                  onChange={event => edit(service, { ...values, baseUrl: event.target.value })} />
              </Form.Item>
              <Form.Item label={<Typography.Text type="secondary">模型标识</Typography.Text>} htmlFor={service + '-model'} validateStatus={modelError ? 'error' : undefined}
                help={modelError && <span role="alert">{modelError}</span>}>
                <Input style={{ height: inputHeight }} id={service + '-model'} aria-label="模型名称" required value={values.model}
                  onChange={event => edit(service, { ...values, model: event.target.value })} />
              </Form.Item>
              <Form.Item label={<Typography.Text type="secondary">API Key</Typography.Text>} htmlFor={service + '-key'}
                extra={values.apiKey && '密钥仅在本页内存中暂存，留空保留原值。仅更新密钥对后续请求生效。'}>
                <Input style={{ height: inputHeight }} id={service + '-key'} aria-label="API 密钥" type="password"
                  autoComplete="new-password" spellCheck={false} placeholder={(embedding && pending ? pending.embedding_key_configured : configured)
                    ? '•  •  •  •  •  •  •  •  •  •  •  •  •  •  •  •' : '请输入 API Key'}
                  title="留空保留已保存密钥，不支持清除"
                  value={values.apiKey} onChange={event => edit(service, { ...values, apiKey: event.target.value })} />
              </Form.Item>
              <Flex vertical gap={spacious ? 20 : 10} style={{ marginTop: 'auto' }}>
                <Flex wrap align="center" gap={12}>
                  <Button style={{ minWidth: 96 }} loading={busy === service} onClick={() => void test(service)}>测试连接</Button>
                  {testResult && <Tag variant="filled" color={testResult.ok ? 'success' : 'error'}>{testResult.ok ? '已连接' : '连接失败'}</Tag>}
                  <Button style={{ marginInlineStart: 'auto', minWidth: 120 }} aria-label="保存配置"
                    type="primary" htmlType="submit" loading={busy === 'save'} disabled={locked || !dirty || stale}>保存修改</Button>
                </Flex>
                <Typography.Text type="secondary" role="status">
                  {testResult ? `${testResult.model} · ${testResult.ms} ms · ${dirty ? '草稿尚未保存' : '已保存配置'}` : '测试连接仅使用本次草稿，不会保存配置。'}
                </Typography.Text>
              </Flex>
            </Form>
          </ProCard>
        </div>
        <div style={{ minWidth: 0 }}>
          <ProCard variant="outlined" style={{ ...cardStyle, height: '100%' }} title="当前生效配置" extra={refresh}>
            <Flex vertical gap={spacious ? 24 : 16} style={{ fontSize: spacious ? 16 : 14 }}>
              <Typography.Text type="success">已生效</Typography.Text>
              <Divider style={{ margin: 0 }} />
              <details>
                <summary style={{ cursor: 'pointer' }}>{model || '未配置模型'}</summary>
                <Typography.Text type="secondary">{url || '未配置服务地址'}</Typography.Text>
              </details>
              <Divider style={{ margin: 0 }} />
              <span>{configured ? '密钥已配置' : '密钥未配置'}</span>
              <Divider style={{ margin: 0 }} />
              <span>全平台共享</span>
              <Divider style={{ margin: 0 }} />
              {embedding && pending && <Alert type="warning" title="已保存，待重建应用" description={
                <Flex vertical gap={8}>
                  <span>{pending.embedding_model}</span>
                  <span>{pending.embedding_base_url}</span>
                  <span>{pending.embedding_key_configured ? '密钥已配置' : '密钥未配置'}</span>
                  <span>如需取消变更，请改回当前生效的模型和地址后保存。</span>
                </Flex>
              } />}
              {(dirty || stale) && <Button disabled={locked} onClick={() => {
                setDraft(toDraft(snapshot))
                setDraftRevision(snapshot.revision)
                setErrors({})
                setTestResult(null)
              }}>载入已保存配置</Button>}
            </Flex>
          </ProCard>
        </div>
      </div>
    </Flex>
  )
}
