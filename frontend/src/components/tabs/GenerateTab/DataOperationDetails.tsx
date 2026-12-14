import type { ChatDataOperation, ChatDataReceipt, ChatDataTarget } from '../../../types'
import { CHAT_DATA_OPERATION_LABELS } from '../../../types'

export function DataOperationTargets({ targets, action, operation }: {
  targets: readonly ChatDataTarget[]
  action?: 'delete' | 'update'
  operation?: ChatDataOperation | null
}) {
  if (!targets.length) return null
  return (
    <div className="mt-2 max-h-64 overflow-auto rounded-lg border border-line">
      <table aria-label="冻结目标及变更" className="w-full text-left text-xs leading-5">
        <thead className="sticky top-0 bg-page text-ink-2">
          <tr>{['ID', '原名', '新名 / 操作', '版本'].map(label => <th key={label} scope="col" className="px-2 py-1.5 font-medium">{label}</th>)}</tr>
        </thead>
        <tbody>
          {targets.map(target => (
            <tr key={target.id} className="border-t border-line align-top">
              <td className="break-all px-2 py-1.5">{target.id}</td>
              <td className="min-w-24 whitespace-pre-wrap break-words px-2 py-1.5">{target.expected_name}</td>
              <td className="min-w-24 whitespace-pre-wrap break-words px-2 py-1.5">{target.new_name ?? (operation ? CHAT_DATA_OPERATION_LABELS[operation] : action === 'delete' ? '删除' : '—')}</td>
              <td className="max-w-32 break-all px-2 py-1.5">{target.version}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export function DataOperationReceipt({ receipt }: { receipt: ChatDataReceipt }) {
  const status = receipt.status === 'expired' ? '已过期' : !receipt.done ? '待确认' : receipt.accepted ? '已执行' : '已拒绝'
  return (
    <section aria-label="数据操作回执" className="mt-2 min-w-0 rounded-xl border border-line bg-white px-4 py-3 text-xs leading-5 text-ink-2">
      <p className="font-medium text-ink">操作回执 · {status}</p>
      {receipt.operation && <p>操作：{CHAT_DATA_OPERATION_LABELS[receipt.operation]}</p>}
      {receipt.explanation && <p className="whitespace-pre-wrap break-words">{receipt.explanation}</p>}
      <p className="break-all">原任务：{receipt.task_id ?? '旧任务未提供标识'}</p>
      <p className="break-all">会话：{receipt.session_id}</p>
      <p className="break-all">审批：{receipt.confirm_id}</p>
      {receipt.expires_at && <p>有效期至：<time dateTime={receipt.expires_at}>{new Date(receipt.expires_at).toLocaleString()}</time></p>}
      <DataOperationTargets targets={receipt.targets} operation={receipt.operation} />
    </section>
  )
}
