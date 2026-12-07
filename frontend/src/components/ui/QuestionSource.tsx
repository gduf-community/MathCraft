import { formatQuestionProvenance } from '../../lib/questionProvenance'
import type { Question, QuestionClassification } from '../../types'
import { GENERATION_SOURCE_LABELS } from '../../types'

const SOURCE_LABELS: Record<QuestionClassification, string> = {
  original: '原题',
  variant: '变式题',
  innovative: '创新题',
}

export function QuestionSource({ question }: { question: Question }) {
  const label = question.classification ? SOURCE_LABELS[question.classification] : undefined
  const source = question.provenance && formatQuestionProvenance(question.provenance, question.docName)
  const sourceModeLabel = question.sourceMode && GENERATION_SOURCE_LABELS[question.sourceMode]

  return (
    <>
      {label && <span className="rounded bg-page px-2 py-0.5 text-xs font-medium text-ink-2">{label}</span>}
      {question.targetChapter && (
        <span className="min-w-0 break-words text-xs text-ink-2">
          目标章节：{question.targetChapter.title}{sourceModeLabel && ` · ${sourceModeLabel}`}
        </span>
      )}
      {source && <span className="min-w-0 break-words text-xs text-ink-2">出处：{source}</span>}
    </>
  )
}
