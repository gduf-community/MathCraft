import { listAdminAccounts, request, type AdminAccount } from './backend'

export interface AccountFilters {
  query?: string
  role?: AdminAccount['role']
  status?: AdminAccount['status']
}

interface AccountPage {
  items: AdminAccount[]
  total: number
}

function isAccount(value: unknown): value is AdminAccount {
  return typeof value === 'object' && value !== null &&
    'id' in value && typeof value.id === 'string' && /^[A-Za-z0-9_-]+$/.test(value.id) &&
    'account' in value && typeof value.account === 'string' &&
    'display_name' in value && typeof value.display_name === 'string' &&
    'identity' in value && typeof value.identity === 'string' &&
    'created_at' in value && typeof value.created_at === 'string' &&
    'role' in value && (value.role === 'teacher' || value.role === 'student' || value.role === 'admin') &&
    'status' in value && (value.status === 'active' || value.status === 'disabled')
}

export async function getAccountPage(
  { query, role, status }: AccountFilters, page: number, size: number, signal: AbortSignal,
): Promise<AccountPage> {
  // 分页端点仅支持单个角色。师生合并时先排除管理员，由表格在本地分页。
  if (!role) {
    const rows = await listAdminAccounts(query, undefined, status, signal)
    if (!Array.isArray(rows) || !rows.every(isAccount)) throw new Error('账号列表格式错误')
    const users = rows.filter(row => row.role !== 'admin')
    return { items: users, total: users.length }
  }
  const params = new URLSearchParams({ role, page: String(page), page_size: String(size) })
  if (query) params.set('query', query)
  if (status) params.set('status', status)
  const result = await request<unknown>('/api/admin/accounts/page?' + params, { signal })
  if (!result || typeof result !== 'object' || !('items' in result) || !Array.isArray(result.items) ||
      !result.items.every(row => isAccount(row) && row.role === role) ||
      !('total' in result) || typeof result.total !== 'number' ||
      !Number.isSafeInteger(result.total) || result.total < result.items.length) {
    throw new Error('账号分页格式错误')
  }
  return { items: result.items, total: result.total }
}

export function batchAccountStatus(userIds: string[], status: AdminAccount['status']) {
  return request<unknown>('/api/admin/accounts/batch-status', {
    method: 'POST', body: JSON.stringify({ user_ids: userIds, status }),
  })
}
