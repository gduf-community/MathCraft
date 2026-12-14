import { useEffect, useState } from 'react'
import { Pencil, Save, Sparkles, Star, Trash2, X } from 'lucide-react'
import { useApp } from '../../../store/AppContext'
import { TYPE_LABELS } from '../../../constants'
import type { Question } from '../../../types'
import { Latex } from '../../../lib/latex'
import AnswerPanel from './AnswerPanel'
import ScoreEditor from './ScoreEditor'
import FavoriteGroupModal from '../../ui/FavoriteGroupModal'
import { QuestionSource } from '../../ui/QuestionSource'

interface Props {
  q: Question
  index: number
  /** 试卷快照上下文：提供后收藏/编辑/删除/勾选作用于快照而非全局题目 */
  snapshot?: {
    selectedIds: string[]
    toggleSelect: (id: string) => void
    updateQuestion: (q: Question) => Promise<boolean> | void
    deleteQuestion: (id: string) => Promise<unknown> | unknown
    /** 试卷未关闭或删除请求进行中时禁用单题删除。 */
    deleteDisabled?: boolean
    toggleStar: (id: string, starred?: boolean) => Promise<unknown> | unknown
  }
  /** 刷题模式：答案与解析锁定 */
  disableAnswer?: boolean
  onRevise?: (questionId: string) => void
}

/** 题目卡片：题号/收藏、题干选项、答案解析折叠区、右侧分值与操作 */
export default function QuestionCard({ q, index, snapshot, disableAnswer = false, onRevise }: Props) {
  const app = useApp()
  const { selectedIds, toggleSelect, updateQuestion, deleteQuestion, toggleStar } = snapshot ?? app
  const revisionSyncing = onRevise !== undefined && app.revisionBusy && app.questionRevision?.question.id === q.id
  const [editing, setEditing] = useState(false)
  const [saving, setSaving] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const [draft, setDraft] = useState<Question>(q)
  const [starPicking, setStarPicking] = useState(false)

  useEffect(() => {
    if (!editing) setDraft(q)
  }, [q, editing])

  const startEdit = () => {
    setDraft({ ...q, options: q.options.map((o) => ({ ...o })) })
    setExpanded(true)
    setEditing(true)
  }

  const cancelEdit = () => {
    setDraft(q)
    setEditing(false)
  }

  const saveQuestion = async (question: Question) => {
    if (saving || revisionSyncing) return false
    setSaving(true)
    try {
      return await updateQuestion(question)
    } finally {
      setSaving(false)
    }
  }

  const saveEdit = async () => {
    if (await saveQuestion(draft) !== false) setEditing(false)
  }

  const selected = selectedIds.includes(q.id)
  const objective = draft.options.length > 0

  const patchDraft = (patch: Partial<Question>) => setDraft((prev) => ({ ...prev, ...patch }))

  const setOptionText = (label: string, text: string) =>
    patchDraft({ options: draft.options.map((o) => (o.label === label ? { ...o, text } : o)) })

  /** 选项过长时独占一行，短选项可与相邻选项同行；编辑框宽度随文字长度自适应 */
  const isLongOption = (text: string) => {
    const width = [...text].reduce((n, ch) => n + (ch.charCodeAt(0) > 255 ? 2 : 1), 0)
    return width > 22
  }
  const optionInputWidth = (text: string) => {
    const width = [...text].reduce((n, ch) => n + (ch.charCodeAt(0) > 255 ? 2 : 1), 0)
    return `${Math.min(72, Math.max(6, width + 2))}ch`
  }

  const toggleCorrect = (label: string) => {
    if (q.type === 'single' || q.type === 'judge') {
      patchDraft({ answer: label })
    } else {
      const set = new Set(draft.answer.split(''))
      if (set.has(label)) set.delete(label)
      else set.add(label)
      patchDraft({ answer: [...set].sort().join('') })
    }
  }

  const changeScore = (v: number) => {
    if (revisionSyncing) return
    if (editing) patchDraft({ score: v })
    else void saveQuestion({ ...q, score: v })
  }

  return (
    <article
      className={`rounded-xl border bg-white p-4 transition-shadow hover:shadow-[0_4px_16px_rgba(30,90,180,0.08)] ${
        selected
          ? 'border-primary/60 shadow-[0_0_0_1px_rgba(30,111,255,0.25),0_4px_16px_rgba(30,90,180,0.08)]'
          : 'border-line'
      }`}
    >
      <fieldset disabled={saving} className="flex w-full min-w-0 gap-3.5">
        {/* 左侧：选择框、题号、收藏星标 */}
        <div className="flex flex-col items-center gap-1.5 pt-0.5">
          <input
            type="checkbox"
            checked={selected}
            onChange={() => toggleSelect(q.id)}
            className="h-4 w-4 accent-primary"
          />
          <span className="flex h-8 w-8 items-center justify-center rounded-full bg-page text-[16px] font-semibold text-ink-2">
            {index}
          </span>
          <button
            type="button"
            title={q.starred ? '取消收藏' : '收藏本题'}
            onClick={() => {
              if (q.starred) {
                // 取消点亮：直接取消收藏，不弹窗
                void toggleStar(q.id)
                return
              }
              // 点亮：弹收藏分组弹窗
              setStarPicking(true)
            }}
            className={`transition-transform hover:scale-110 ${q.starred ? 'text-star' : 'text-ink-3/70'}`}
          >
            <Star size={16} fill={q.starred ? 'currentColor' : 'none'} />
          </button>
        </div>

        {/* 中间：题目主体 */}
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="rounded bg-primary-light px-2 py-0.5 text-xs font-medium text-primary">
              {TYPE_LABELS[q.type]}
            </span>
            <span className="text-xs text-ink-3">难度：{q.difficulty}</span>
            <QuestionSource question={q} />
          </div>

          {editing ? (
            <textarea
              rows={2}
              value={draft.stem}
              onChange={(e) => patchDraft({ stem: e.target.value })}
              className="mt-2.5 block w-full rounded-lg border border-primary/40 bg-primary-weak/40 p-2.5 text-sm leading-6 text-ink outline-none focus:border-primary"
            />
          ) : (
            <p className="mt-2 text-[16px] font-medium leading-7 text-ink">
              <Latex text={q.stem} />
            </p>
          )}

          {/* 选项：长选项独占一行，短选项与相邻选项同行 */}
          {objective && (
            <div className="mt-2.5 flex flex-wrap items-start gap-x-8 gap-y-2">
              {draft.options.map((o) => (
                <div
                  key={o.label}
                  className={`flex items-center gap-1.5 text-sm text-ink-2 ${
                    isLongOption(o.text) ? 'w-full' : ''
                  }`}
                >
                  <span className="shrink-0 font-medium">{o.label}.</span>
                  {editing ? (
                    <>
                      <input
                        value={o.text}
                        onChange={(e) => setOptionText(o.label, e.target.value)}
                        style={{ width: optionInputWidth(o.text) }}
                        className="min-w-0 rounded-md border border-primary/40 bg-primary-weak/40 px-2 py-1 text-sm text-ink outline-none focus:border-primary"
                      />
                      <label className="flex shrink-0 cursor-pointer items-center gap-1 text-xs text-ink-3">
                        <input
                          type="checkbox"
                          checked={draft.answer.includes(o.label)}
                          onChange={() => toggleCorrect(o.label)}
                          className="h-3.5 w-3.5 accent-primary"
                        />
                        答案
                      </label>
                    </>
                  ) : (
                    <span className="min-w-0">
                      <Latex text={o.text} />
                    </span>
                  )}
                </div>
              ))}
            </div>
          )}

          {/* 答案与解析（默认折叠，编辑时自动展开） */}
          <div className="mt-3">
            <AnswerPanel
              q={editing ? draft : q}
              editing={editing}
              expanded={expanded && !disableAnswer}
              disabled={disableAnswer}
              onToggle={() => setExpanded((v) => !v)}
              onChange={patchDraft}
            />
          </div>
        </div>

        {/* 右侧：分值（可编辑）+ 编辑/删除 */}
        <div className="flex shrink-0 flex-col items-end gap-2">
          <ScoreEditor
            key={editing ? undefined : q.updatedAt}
            value={editing ? draft.score : q.score}
            editing={editing}
            onChange={changeScore}
          />
          <div className="flex items-center gap-2">
            {editing ? (
              <>
                <button
                  type="button"
                  disabled={revisionSyncing}
                  onClick={() => void saveEdit()}
                  className="flex items-center gap-1 rounded-full border border-primary bg-primary px-3.5 py-1.5 text-xs font-medium text-white transition-colors hover:bg-[#1a5fe6] disabled:opacity-50"
                >
                  <Save size={13} /> {saving ? '保存中' : '保存'}
                </button>
                <button
                  type="button"
                  onClick={cancelEdit}
                  className="flex items-center gap-1 rounded-full border border-line px-3.5 py-1.5 text-xs text-ink-2 transition-colors hover:border-ink-3 hover:text-ink"
                >
                  <X size={13} /> 取消
                </button>
              </>
            ) : (
              <>
                <button
                  type="button"
                  disabled={revisionSyncing}
                  onClick={startEdit}
                  className="flex items-center gap-1 rounded-full border border-primary/40 bg-primary-weak px-3.5 py-1.5 text-xs font-medium text-primary transition-colors hover:bg-primary-light disabled:opacity-50"
                >
                  <Pencil size={13} /> 编辑
                </button>
                {onRevise && (
                  <button
                    type="button"
                    onClick={() => onRevise(q.id)}
                    className="flex min-h-8 items-center gap-1 rounded-full border border-primary/40 bg-primary-weak px-3.5 py-1.5 text-xs font-medium text-primary transition-colors hover:bg-primary-light"
                  >
                    <Sparkles size={13} aria-hidden="true" /> AI 修题
                  </button>
                )}
                <button
                  type="button"
                  disabled={snapshot?.deleteDisabled}
                  title={snapshot?.deleteDisabled ? '请先关闭试卷，并等待当前操作完成后再删除'
                    : onRevise ? '永久删除原题，相关修题记录仅供查看' : undefined}
                  onClick={() => void deleteQuestion(q.id)}
                  className="flex items-center gap-1 rounded-full border border-danger/40 bg-white px-3.5 py-1.5 text-xs font-medium text-danger transition-colors hover:bg-[#fef2f2] disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <Trash2 size={13} /> 删除
                </button>
              </>
            )}
          </div>
        </div>
      </fieldset>


      {/* 收藏分组弹窗：选择收藏到哪个标签页 */}
      {starPicking && <FavoriteGroupModal question={q} onClose={() => setStarPicking(false)} />}
    </article>
  )
}
