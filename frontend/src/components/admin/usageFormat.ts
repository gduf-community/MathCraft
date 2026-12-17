import type { Source } from '../../api/adminUsage'

export const cardStyle = { borderRadius: 8, background: '#fff', minWidth: 0 }
export const sources: Record<Source, string> = {
  platform: '平台', personal: '个人', deployment: '部署',
}

export function tokens(value: number | null) {
  return value == null ? '—' : value.toLocaleString('zh-CN')
}

export function money(value: string | null) {
  if (value === null) return '—'
  return '¥' + Number(value).toLocaleString('zh-CN', {
    minimumFractionDigits: 2, maximumFractionDigits: 14,
  })
}

export function unitPrice(value: string | null) {
  if (value === null) return '—'
  const plain = /e/i.test(value) ? Number(value).toFixed(8) : value
  return plain.includes('.') ? plain.replace(/0+$/, '').replace(/\.$/, '') : plain
}
