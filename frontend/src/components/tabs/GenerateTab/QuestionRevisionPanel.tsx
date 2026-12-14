import { useState } from 'react'
import { TYPE_LABELS } from '../../../constants'
import { Latex } from '../../../lib/latex'
import { useApp } from '../../../store/AppContext'
import type { Question, QuestionRevision } from '../../../types'
import ConfirmDialog from '../../ui/ConfirmDialog'
import { QuestionSource } from '../../ui/QuestionSource'

export function RevisionQuestion({ question }: { question: Question }) {
  return (
    <div className="min-w-0 space-y-3 break-words text-sm leading-6 text-ink [&_.katex-display]:overflow-x-auto">
      <div className="flex flex-wrap items-center gap-2 text-xs text-ink-2">
        <span>{TYPE_LABELS[question.type]} · {question.difficulty} · {question.score} 分</span>
        <QuestionSource question={question} />
      </div>
      <div className="whitespace-pre-wrap"><Latex text={question.stem} /></div>
      {question.options.length > 0 && (
        <ul className="space-y-1">
          {question.options.map(({ label, text }) => (
            <li key={label} className="flex min-w-0 items-baseline gap-2">
              <span className="shrink-0 font-medium">{label}.</span>
              <div className="min-w-0 whitespace-pre-wrap"><Latex text={text} /></div>
            </li>
          ))}
        </ul>
      )}
      <dl className="space-y-2 border-t border-line pt-3">
        <div>
          <dt className="font-semibold">答案</dt>
          <dd className="whitespace-pre-wrap"><Latex text={question.answer || '—'} /></dd>
        </div>
        <div>
          <dt className="font-semibold">解析</dt>
          <dd className="whitespace-pre-wrap"><Latex text={question.analysis || '—'} /></dd>
        </div>
      </dl>
    </div>
  )
}

export function QuestionRevisionPanel({ revision }: { revision: QuestionRevision }) {
  const { botThinking, revisionBusy, questionsClearing, resolveQuestionRevision, showToast } = useApp()
  const [confirmSave, setConfirmSave] = useState<QuestionRevision | null>(null)
  const busy = botThinking || revisionBusy || questionsClearing
  const discard = async () => {
    try {
      await resolveQuestionRevision('discard', revision)
    } catch (error: unknown) {
      showToast(error instanceof Error ? error.message : '放弃草稿失败，请重试', 'error')
    }
  }

  return (
    <section aria-label="当前修题预览" className="flex max-h-[42%] min-w-0 shrink-0 flex-col border-b border-line bg-page lg:order-last lg:max-h-none lg:w-[40%] lg:border-b-0 lg:border-l">
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-1.5 px-4 py-2">
        <h2 className="text-sm font-semibold text-ink">当前题目</h2>
        <span className="text-xs text-ink-2" role="status">
          {revision.hasDraft ? '待保存草稿' : '题库原题'} · 第 {revision.version} 版
        </span>
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto px-4 pb-3" tabIndex={0} role="region" aria-label="题目内容">
        <div className="rounded-xl border border-line bg-white p-3">
          <RevisionQuestion question={revision.question} />
        </div>
      </div>
      {revision.hasDraft && (
        <div className="flex shrink-0 flex-wrap justify-end gap-2 border-t border-line px-4 py-2">
          <button type="button" disabled={busy} onClick={() => void discard()}
            className="min-h-10 rounded-lg border border-line bg-white px-3 text-sm text-ink hover:bg-primary-weak disabled:opacity-50">
            放弃草稿
          </button>
          <button type="button" disabled={busy} onClick={() => setConfirmSave(revision)}
            className="min-h-10 rounded-lg bg-primary px-3 text-sm font-medium text-white hover:brightness-95 disabled:opacity-50">
            保存到原题
          </button>
        </div>
      )}
      {revisionBusy && <span role="status" className="sr-only">正在更新题目</span>}
      {confirmSave && (
        <ConfirmDialog
          title="保存修题草稿"
          message={`确认将第 ${confirmSave.version} 版草稿保存到题库原题吗？保存后会更新原题的内容。`}
          confirmText="确认保存到原题"
          danger={false}
          onConfirm={() => resolveQuestionRevision('save', confirmSave)}
          onClose={() => setConfirmSave(null)}
        />
      )}
    </section>
  )
}
