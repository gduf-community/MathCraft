import type { DocumentSourceAvailability } from '../../types'

export function DocumentSources({
  availability, processing = false, showErrors = true,
}: {
  availability?: DocumentSourceAvailability
  processing?: boolean
  showErrors?: boolean
}) {
  if (!availability) return null
  const { original, originalError, simplified, simplifiedError } = availability
  const sources = [
    { name: '简化稿', available: simplified, error: simplifiedError },
    { name: '原文段落', available: original, error: originalError },
  ].filter(({ available }) => !processing || available === true)
  if (!sources.length) return null
  return (
    <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
      {sources.map(({ name, available, error }) => (
        <span key={name} className={available ? 'text-ink' : 'text-ink-2'}>
          {name}{available === true ? '可用' : available === false ? '不可用' : '状态未知'}
          {!processing && showErrors && error && <span className="block break-words text-red-700">{error}</span>}
        </span>
      ))}
    </span>
  )
}
