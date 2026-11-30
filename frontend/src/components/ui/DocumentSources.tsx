import type { DocumentSourceAvailability } from '../../types'

export function DocumentSources({ availability }: { availability?: DocumentSourceAvailability }) {
  if (!availability) return null
  const { simplified, original } = availability
  const sources = [
    { name: '简化稿', available: simplified },
    { name: '原文段落', available: original },
  ]
  return (
    <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
      {sources.map(({ name, available }) => (
        <span key={name} className={available ? 'text-ink' : 'text-ink-2'}>
          {name}{available === true ? '可用' : available === false ? '不可用' : '状态未知'}
        </span>
      ))}
    </span>
  )
}
