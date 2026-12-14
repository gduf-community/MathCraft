import { TYPE_LABELS } from '../../constants'
import type { ChapterDelivery } from '../../types/chapter'

interface Props {
  delivery: ChapterDelivery
  title?: string
}

export function ChapterDeliveryReport({ delivery, title = '分章交付结果' }: Props) {
  if (!delivery.chapters.length) return null

  return (
    <section aria-label={title} className="min-w-0 rounded-xl border border-line bg-page px-4 py-3 text-ink">
      <h3 className="text-sm font-medium">{title}</h3>
      <ul className="mt-2 divide-y divide-line text-sm">
        {delivery.chapters.map(({ chapter, complete, delivered, missing_types, original, reasons, requested }) => (
          <li key={chapter.id} className="space-y-1 break-words py-2 last:pb-0">
            <div className="flex flex-wrap items-baseline gap-x-2">
              <span className="font-medium">{chapter.title}</span>
              <span className={`text-xs ${complete ? 'text-ink-2' : 'font-medium text-amber-800'}`}>
                {complete ? '已完成' : '未达要求'}
              </span>
            </div>
            <p className="text-xs text-ink-2">已交付 {delivered} 道 / 计划 {requested} 道 · 原题 {original} 道</p>
            {missing_types.length > 0 && (
              <p className="text-xs text-ink-2">缺少题型：{missing_types.map(type => TYPE_LABELS[type]).join('、')}</p>
            )}
            {reasons.length > 0 && (
              <ul aria-label="未达要求的原因" className="list-disc space-y-1 pl-4 text-xs text-ink-2">
                {[...new Set(reasons)].map(reason => <li key={reason}>{reason}</li>)}
              </ul>
            )}
          </li>
        ))}
      </ul>
    </section>
  )
}
