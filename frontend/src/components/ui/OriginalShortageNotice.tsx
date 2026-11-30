import { TYPE_LABELS } from '../../constants'
import type { OriginalShortage, OriginalShortageChoice } from '../../types'
import { formatQuestionProvenance } from '../../lib/questionProvenance'

const SHORTAGE_CHOICE_LABELS: Record<OriginalShortageChoice, string> = {
  original_only: '仅使用可用原题',
  fill_with_variants: '同意用变式题补齐',
}

interface Props {
  shortage: OriginalShortage
  onChoose?: (choice: OriginalShortageChoice) => void
  disabled?: boolean
}

export function OriginalShortageNotice({ shortage, onChoose, disabled }: Props) {
  return (
    <div className="mt-2 space-y-2 rounded-lg border border-line bg-page px-3 py-2 text-sm text-ink">
      <p className="font-medium">指定范围内的原题不足</p>
      {shortage.scope && <p className="break-words text-xs text-ink-2">范围：{shortage.scope}</p>}
      <ul className="space-y-2">
        {shortage.groups.map(({ type, difficulty, requested, available, reasons, items }) => {
          const missing = Math.max(0, requested - available)
          const exclusions = Object.entries(reasons)
          const excludedItems = items.filter(item => item.reason)
          return (
            <li key={`${type}-${difficulty}`} className="text-xs">
              <p>{TYPE_LABELS[type]} · {difficulty}难度 · 可用 {available}/{requested} 道{missing > 0 ? `，缺 ${missing} 道` : ''}</p>
              {exclusions.length > 0 && (
                <ul className="mt-1 space-y-1 text-ink-2">
                  {exclusions.map(([reason, count]) => <li key={reason}>{reason}（{count} 道）</li>)}
                </ul>
              )}
              {excludedItems.length > 0 && (
                <details className="mt-1">
                  <summary className="cursor-pointer text-primary focus-visible:outline-2 focus-visible:outline-primary">
                    查看未采用的原题
                  </summary>
                  <ul className="mt-1 space-y-2 break-words border-l border-line pl-2 text-ink-2">
                    {excludedItems.map(({ question_number, excerpt, provenance, reason }, index) => {
                      const location = provenance ? formatQuestionProvenance(provenance) : ''
                      const title = [question_number && `题号 ${question_number}`, location, reason].filter(Boolean).join(' · ')
                      return (
                        <li key={`${question_number}-${provenance?.chunk_ids[0] ?? ''}-${index}`}>
                          <p>{title}</p>
                          {excerpt && <p className="whitespace-pre-wrap">{excerpt}</p>}
                        </li>
                      )
                    })}
                  </ul>
                </details>
              )}
            </li>
          )
        })}
      </ul>
      {onChoose && (
        <div className="flex flex-wrap gap-2">
          {shortage.choices.map(choice => (
            <button
              key={choice}
              type="button"
              disabled={disabled}
              onClick={() => onChoose(choice)}
              className={`min-h-11 rounded-lg border px-3 font-medium focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary disabled:cursor-not-allowed disabled:opacity-45 ${
                choice === 'fill_with_variants'
                  ? 'border-primary bg-primary text-white hover:bg-primary/90'
                  : 'border-line bg-white text-ink-2 hover:bg-page'
              }`}
            >
              {SHORTAGE_CHOICE_LABELS[choice]}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
