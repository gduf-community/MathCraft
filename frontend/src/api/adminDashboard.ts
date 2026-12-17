import { loadUsageSummary } from './adminUsage'
import { request, sessionFetch } from './session'

export function loadDashboardUsage(signal: AbortSignal) {
  const from = new Date(Date.now() - 86_400_000).toISOString()
  return loadUsageSummary({ from }, signal)
}

export interface HealthCheck {
  name: string
  detail: string
  result: string | boolean | undefined
}

const core = [
  ['database', '数据库', '连接可用'],
  ['redis', 'Redis', '写入可用'],
  ['chroma', 'Chroma', '向量存储可用'],
] as const

function readCheck(payload: unknown, key: string) {
  if (!payload || typeof payload !== 'object') return undefined
  const value: unknown = Reflect.get(payload, key)
  if (value === 'ok' || value === 'fail' || typeof value === 'boolean') return value
  if (typeof value === 'string' && /^ok\(\d+d\)$/.test(value)) return value
}

export async function loadLive(signal: AbortSignal): Promise<HealthCheck> {
  const payload = await request<unknown>('/api/health/live', { signal, cache: 'no-store' }, false)
  return { name: 'API 服务', detail: '进程存活', result: readCheck(payload, 'status') }
}

export async function loadCore(signal: AbortSignal): Promise<HealthCheck[]> {
  const response = await sessionFetch('/api/health/ready', { signal, cache: 'no-store' }, false)
  if (!response.ok && response.status !== 503) throw new Error('核心服务检查失败')
  const payload: unknown = await response.json()
  return core.map(([key, name, detail]) => ({ name, detail, result: readCheck(payload, key) }))
}

export async function loadExternal(signal: AbortSignal): Promise<HealthCheck[]> {
  const payload = await request<unknown>('/api/health', { signal, cache: 'no-store' }, false)
  const embedding = readCheck(payload, 'siliconflow_embedding')
  return [
    { name: '嵌入服务', detail: typeof embedding === 'string' && embedding.startsWith('ok(')
      ? `向量维度 ${embedding.slice(3, -2)}` : '文本向量化', result: embedding },
    { name: '重排服务', detail: '检索结果重排', result: readCheck(payload, 'siliconflow_rerank') },
    { name: 'MinerU', detail: '仅检查默认凭据配置', result: readCheck(payload, 'mineru_default_token') },
  ]
}
