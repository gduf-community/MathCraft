import { ApiError, assertCurrentSession, getSessionGeneration, request, sessionFetch } from './session'

const base = '/api/admin/accounts'
export const batchLimit = 500
export const maxBytes = 512 * 1024

export interface BatchAccount {
  account: string
  display_name: string
  role: 'teacher' | 'student'
}
export interface ImportRow {
  row: number
  item: BatchAccount | null
  errors: string[]
}
export interface Credential extends BatchAccount {
  id: string
  initial_password: string
}

function invalid(): never {
  throw new ApiError('账号导入响应异常', 'INVALID_IMPORT_RESPONSE')
}

function object(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

function accountItem(value: Record<string, unknown>): BatchAccount {
  const { account, display_name, role } = value
  if (typeof account !== 'string' || !/^[A-Za-z0-9_.-]{1,64}$/.test(account)
    || typeof display_name !== 'string' || !display_name.trim()
    || (role !== 'teacher' && role !== 'student')) return invalid()
  return { account, display_name, role }
}

export async function downloadTemplate(): Promise<Blob> {
  const generation = getSessionGeneration()
  const response = await sessionFetch(base + '/template', { cache: 'no-store' })
  if (!response.ok || !response.headers.get('content-type')?.startsWith('text/csv')) return invalid()
  const blob = await response.blob()
  assertCurrentSession(generation)
  return blob
}

export function manualTemplate(items: BatchAccount[]): File {
  const quote = (field: string) => '"' + field.replace(/"/g, '""') + '"'
  const lines = items.map(item => [item.account, item.display_name, item.role].map(quote).join(','))
  return new File(['\uFEFF账号,姓名,角色\r\n', lines.join('\r\n')], 'manual.csv', { type: 'text/csv' })
}

export async function previewAccounts(file: File): Promise<ImportRow[]> {
  const body = new FormData()
  body.append('file', file)
  const data = await request<unknown>(base + '/import/preview', { method: 'POST', body })
  if (!object(data) || !Array.isArray(data.items) || data.items.length !== data.total
    || !data.total || data.total > batchLimit) return invalid()
  const rows = data.items.map((entry: unknown, index): ImportRow => {
    if (!object(entry) || entry.row !== index + 2 || !Array.isArray(entry.errors)
      || !entry.errors.every((error: unknown) => typeof error === 'string')) return invalid()
    const item = entry.errors.length && entry.account == null ? null : accountItem(entry)
    return { row: index + 2, item, errors: entry.errors }
  })
  const count = rows.filter(row => row.errors.length > 0).length
  if (count !== data.invalid || rows.length - count !== data.valid) return invalid()
  return rows
}

export async function createBatch(rows: ImportRow[]): Promise<Credential[]> {
  const items = rows.map(({ item, errors }) => item && !errors.length ? accountItem({ ...item }) : invalid())
  if (!items.length || items.length > batchLimit) return invalid()
  const result = await request<unknown>(base + '/batch-create', {
    method: 'POST', body: JSON.stringify({ items }), cache: 'no-store',
  })
  if (!Array.isArray(result) || result.length !== items.length) return invalid()
  const expected = new Map(items.map(item => [item.account, item]))
  const ids = new Set<string>()
  return result.map((value: unknown) => {
    if (!object(value)) return invalid()
    const item = accountItem(value)
    const match = expected.get(item.account)
    const { id, initial_password } = value
    if (!match || match.role !== item.role || match.display_name !== item.display_name
      || typeof id !== 'string' || !id || ids.has(id)
      || typeof initial_password !== 'string' || !initial_password) return invalid()
    ids.add(id)
    expected.delete(item.account)
    return { ...item, id, initial_password }
  })
}

export function saveFile(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob)
  try {
    const link = document.createElement('a')
    link.href = url
    link.download = name
    link.click()
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
}
