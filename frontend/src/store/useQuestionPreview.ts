import { useCallback, useRef, useState } from 'react'
import type { Question } from '../types'
import type { ChapterDelivery } from '../types/chapter'

export interface PreviewClearTarget {
  readonly bankId: string
  readonly documentId: string
  readonly batchId: string | null
  readonly ids: readonly string[]
}

interface QuestionPreview {
  batchIds: readonly string[]
  target: PreviewClearTarget
  questions: Question[]
  loading: boolean
  chapterDelivery?: ChapterDelivery | null
}

interface PreviewOptions {
  batchIds?: readonly string[]
  loading?: boolean
  chapterDelivery?: ChapterDelivery | null
}

export function useQuestionPreview() {
  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const [preview, setPreview] = useState<QuestionPreview>({
    target: { bankId: '', documentId: '', batchId: null, ids: [] }, batchIds: [], questions: [], loading: false,
  })
  const previewRef = useRef(preview)
  const clearedPreviewIds = useRef(new Set<string>())
  const { questions } = preview
  const publishPreview = useCallback((next: QuestionPreview) => {
    previewRef.current = next
    setPreview(next)
  }, [])
  const replacePreview = useCallback((
    bankId: string, documentId: string, batchId: string | null, items: Question[],
    { loading = false, chapterDelivery, batchIds = batchId ? [batchId] : [] }: PreviewOptions = {},
  ) => {
    const visible = items.filter(question => !clearedPreviewIds.current.has(question.id))
    publishPreview({
      target: { bankId, documentId, batchId, ids: visible.map(question => question.id) },
      questions: visible, loading, chapterDelivery, batchIds,
    })
    setSelectedIds([])
  }, [publishPreview])
  const setQuestions = useCallback((update: (items: Question[]) => Question[]) => {
    const current = previewRef.current
    const items = update(current.questions)
    const ids = items.map(question => question.id)
    const sameIds = ids.length === current.target.ids.length && ids.every((id, index) => id === current.target.ids[index])
    publishPreview({ ...current, target: sameIds ? current.target : { ...current.target, ids }, questions: items })
  }, [publishPreview])
  const previewVersionRef = useRef(0)
  const invalidatePreview = useCallback((bankId: string, documentId: string, loading = false) => {
    const version = ++previewVersionRef.current
    replacePreview(bankId, documentId, null, [], { loading })
    return version
  }, [replacePreview])

  const applyDeletedQuestions = useCallback((deleted: ReadonlySet<string>, keepTarget: boolean) => {
    for (const id of deleted) clearedPreviewIds.current.add(id)
    setSelectedIds(previous => previous.filter(id => !deleted.has(id)))
    const current = previewRef.current
    const remaining = current.questions.filter(question => !deleted.has(question.id))
    if (remaining.length === current.questions.length) return
    // 保留进行中的确认目标，直到本次删除结束。
    if (keepTarget) publishPreview({ ...current, questions: remaining })
    else setQuestions(() => remaining)
  }, [publishPreview, setQuestions])

  const refreshPreviewTarget = useCallback(() => {
    if (previewRef.current.target.ids.length !== previewRef.current.questions.length) setQuestions(items => items)
  }, [setQuestions])

  return {
    questions,
    previewChapterDelivery: preview.chapterDelivery,
    previewBatchIds: preview.batchIds,
    previewLoading: preview.loading,
    previewRef,
    previewClearTarget: !preview.loading && preview.target.ids.length ? preview.target : null,
    previewVersionRef,
    publishPreview,
    replacePreview,
    invalidatePreview,
    setQuestions,
    selectedIds,
    setSelectedIds,
    applyDeletedQuestions,
    refreshPreviewTarget,
  }
}
