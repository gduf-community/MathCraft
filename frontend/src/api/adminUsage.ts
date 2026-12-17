import { ApiError, request } from './session'

export type Source = 'platform' | 'personal' | 'deployment'
export interface UsageFilters {
  from?: string
  to?: string
  user_id?: string
  source?: Source
  model?: string
  scene?: string
  success?: boolean
}

export interface PriceInput {
  model: string
  input_price: string
  output_price: string
  cached_price: string | null
}

const base = '/api/admin/usage/'

function invalid(): never {
  throw new ApiError('用量或单价数据格式错误', 'INVALID_USAGE_RESPONSE')
}

function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return invalid()
  return Object.fromEntries(Object.entries(value))
}

function list<T>(value: unknown, parse: (row: Record<string, unknown>) => T): T[] {
  if (!Array.isArray(value)) return invalid()
  return value.map(item => parse(object(item)))
}

function string(value: unknown) {
  return typeof value === 'string' ? value : invalid()
}

function count(value: unknown) {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : invalid()
}

function decimal(value: unknown) {
  const raw = string(value)
  return /^\d+(\.\d+)?(e[+-]?\d+)?$/i.test(raw) && Number.isFinite(Number(raw)) ? raw : invalid()
}

function nullable<T>(value: unknown, parse: (v: unknown) => T) {
  return value === null ? null : parse(value)
}

function amounts(row: Record<string, unknown>) {
  return {
    input_tokens: nullable(row.input_tokens, count),
    output_tokens: nullable(row.output_tokens, count),
    cached_tokens: nullable(row.cached_tokens, count),
    total_tokens: nullable(row.total_tokens, count),
    cost_cny: nullable(row.cost_cny, decimal),
  }
}

function summary(row: Record<string, unknown>) {
  return {
    ...amounts(row),
    calls: count(row.calls),
    success_calls: count(row.success_calls),
    failed_calls: count(row.failed_calls),
    unknown_token_calls: count(row.unknown_token_calls),
    unpriced_calls: count(row.unpriced_calls),
  }
}

function user(row: Record<string, unknown>) {
  return {
    user_id: nullable(row.user_id, string),
    account: nullable(row.account, string),
    display_name: nullable(row.display_name, string),
  }
}

function source(value: unknown): Source {
  if (value === 'platform' || value === 'personal' || value === 'deployment') return value
  return invalid()
}

function record(row: Record<string, unknown>) {
  return {
    ...amounts(row), ...user(row),
    id: string(row.id), created_at: string(row.created_at), source: source(row.source),
    scene: string(row.scene), model: string(row.model),
    success: typeof row.success === 'boolean' ? row.success : invalid(),
    input_price: nullable(row.input_price, decimal),
    output_price: nullable(row.output_price, decimal),
    cached_price: nullable(row.cached_price, decimal),
  }
}

function price(row: Record<string, unknown>) {
  return {
    model: string(row.model), updated_at: string(row.updated_at),
    input_price: decimal(row.input_price), output_price: decimal(row.output_price),
    cached_price: nullable(row.cached_price, decimal),
  }
}

export type Price = ReturnType<typeof price>
export type UsageRecord = ReturnType<typeof record>
export type Summary = ReturnType<typeof summary>
export type UserSummary = Summary & ReturnType<typeof user>
export type ModelSummary = Summary & { model: string }
export type DailyUsage = Summary & { day: string }

function get(path: string, filters: UsageFilters & { limit?: number; offset?: number }, signal: AbortSignal) {
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(filters)) {
    if (value !== undefined && value !== '') query.set(key, String(value))
  }
  return request<unknown>(base + path + '?' + query.toString(), { signal, cache: 'no-store' })
}

export async function loadUsageSummary(filters: UsageFilters, signal: AbortSignal) {
  return summary(object(await get('overview', filters, signal)))
}

export async function loadUsage(filters: UsageFilters, signal: AbortSignal) {
  const [overview, trends, models, users] = await Promise.all([
    loadUsageSummary(filters, signal),
    get('trends', filters, signal),
    get('models', filters, signal),
    get('users', filters, signal),
  ])
  return {
    overview,
    trends: list(trends, row => ({ ...summary(row), day: string(row.day) })),
    models: list(models, row => ({ ...summary(row), model: string(row.model) })),
    users: list(users, row => ({ ...summary(row), ...user(row) })),
  }
}

export async function loadRecords(filters: UsageFilters, page: number, limit: number, signal: AbortSignal) {
  const data = object(await get('records', { ...filters, limit, offset: (page - 1) * limit }, signal))
  return { total: count(data.total), items: list(data.items, record) }
}

export async function loadPrices(signal: AbortSignal) {
  return list(await get('prices', {}, signal), price)
}

export async function savePrice(values: PriceInput) {
  return price(object(await request<unknown>(base + 'prices', {
    method: 'PUT', body: JSON.stringify(values),
  })))
}
