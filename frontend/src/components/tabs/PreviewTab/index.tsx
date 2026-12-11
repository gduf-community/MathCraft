import { useMemo, useState } from 'react'
import { Bot, FileDown, ListFilter, Trash2, Users } from 'lucide-react'
import { useApp } from '../../../store/AppContext'
import type { PreviewClearTarget } from '../../../store/useQuestionPreview'
import { DIFFICULTIES, TYPE_LABELS, TYPE_ORDER } from '../../../constants'
import type { Difficulty } from '../../../types'
import QuestionCard from './QuestionCard'
import AssembleModal from './AssembleModal'
import ExportModal from './ExportModal'
import Dropdown from '../../ui/Dropdown'
import ConfirmDialog from '../../ui/ConfirmDialog'
import { ChapterDeliveryReport } from '../../ui/ChapterDeliveryReport'

/** 题目预览标签页：题型筛选、难度筛选、题目列表（滚轮滚动，无翻页） */
export default function PreviewTab() {
  const {
    questions,
    messages,
    activeSessionId,
    previewBatchIds,
    previewLoading,
    choosePreviewBatches,
    botThinking,
    sessionLoading,
    previewChapterDelivery,
    selectedIds,
    selectAll,
    clearSelection,
    typeFilter,
    setTypeFilter,
    diffFilter,
    setDiffFilter,
    deleteSelected,
    previewClearTarget,
    questionsClearing,
    role,
    openQuestionRevision,
  } = useApp()
  const [assembling, setAssembling] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [loadingBatches, setLoadingBatches] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState<{ target: PreviewClearTarget; ids: readonly string[] } | null>(null)

  const counts = useMemo(() => {
    const map: Record<string, number> = { all: questions.length }
    for (const q of questions) map[q.type] = (map[q.type] ?? 0) + 1
    return map
  }, [questions])

  const filtered = useMemo(
    () =>
      questions.filter(
        (q) =>
          (typeFilter === 'all' || q.type === typeFilter) && (diffFilter === 'all' || q.difficulty === diffFilter),
      ),
    [questions, typeFilter, diffFilter],
  )

  const deleteDialog = confirmDelete && confirmDelete.target === previewClearTarget ? (
    <ConfirmDialog
      title="删除题目"
      message={`确定永久删除已选的 ${confirmDelete.ids.length} 道原题吗？相关修题记录仍可查看，已删除的原题无法继续修改。`}
      confirmText="确认删除"
      onConfirm={() => deleteSelected(confirmDelete.target, confirmDelete.ids)}
      onClose={() => setConfirmDelete(null)}
    />
  ) : null

  const visibleIds = filtered.map((q) => q.id)
  const allSelected = filtered.length > 0 && filtered.every((q) => selectedIds.includes(q.id))

  const chapterReport = previewChapterDelivery?.chapters.length ? (
    <ChapterDeliveryReport delivery={previewChapterDelivery} title="最近一次分章交付结果" />
  ) : null
  const content = (previewLoading && !questions.length) || loadingBatches ? (
    <p role="status" className="p-6 text-sm text-ink-2">正在读取预览题目…</p>
  ) : !questions.length && chapterReport ? (
    <div className="h-full overflow-y-auto px-6 pb-8 pt-4">{chapterReport}</div>
  ) : !questions.length ? (
    <div className="flex h-full flex-col items-center justify-center gap-3 text-ink-3">
      <span className="flex h-16 w-16 items-center justify-center rounded-full bg-primary-light text-primary">
        <Bot size={30} />
      </span>
      <p className="text-sm">暂无题目</p>
      <p className="text-xs">请先在「智能生成」标签页选择题型并生成题目</p>
    </div>
  ) : (
    <div className="flex h-full min-h-0 flex-col">
      {/* 题型筛选胶囊 */}
      <div className="flex flex-wrap items-center gap-2.5 px-6 pb-3 pt-4">
        <Pill label={`全部 (${counts.all ?? 0})`} active={typeFilter === 'all'} onClick={() => setTypeFilter('all')} />
        {TYPE_ORDER.filter((t) => (counts[t] ?? 0) > 0).map((t) => (
          <Pill
            key={t}
            label={`${TYPE_LABELS[t]} (${counts[t]})`}
            active={typeFilter === t}
            onClick={() => setTypeFilter(t)}
          />
        ))}
      </div>

      {/* 工具栏 */}
      <div className="flex flex-wrap items-center gap-3 border-b border-line px-6 pb-3">
        <label className="flex cursor-pointer items-center gap-2 text-sm text-ink-2">
          <input
            type="checkbox"
            className="h-4 w-4 accent-primary"
            checked={allSelected}
            onChange={(e) => (e.target.checked ? selectAll(visibleIds) : clearSelection())}
          />
          全选
        </label>
        <button
          type="button"
          disabled={!selectedIds.length || !previewClearTarget || questionsClearing}
          onClick={() => {
            if (previewClearTarget) setConfirmDelete({ target: previewClearTarget, ids: [...selectedIds] })
          }}
          className={`flex items-center gap-1 rounded-md border px-2 py-1 text-xs transition-colors ${
            selectedIds.length
              ? 'border-red-200 bg-red-50 text-red-500 hover:bg-red-100'
              : 'cursor-not-allowed border-line bg-page text-ink-3 opacity-60'
          }`}
        >
          <Trash2 size={12} />
          删除
        </button>
        <span className="text-sm text-ink-3">共 {filtered.length} 道题</span>
        <div className="flex-1" />
        <div className="flex items-center gap-2 text-sm text-ink-2">
          <ListFilter size={15} className="text-ink-3" />
          <Dropdown
            className="w-28"
            value={diffFilter}
            options={[{ value: 'all', label: '题目难度' }, ...DIFFICULTIES.map((d) => ({ value: d, label: d }))]}
            onChange={(v) => setDiffFilter(v as Difficulty | 'all')}
          />
        </div>
        <span className="rounded-full bg-primary-light px-2.5 py-1 text-xs text-primary">
          已选 {selectedIds.length} 题
        </span>
        <button
          type="button"
          disabled={!selectedIds.length}
          onClick={() => setExporting(true)}
          title={selectedIds.length ? '把已选题目导出为 Word 文档' : '先勾选题目再导出'}
          className={`flex items-center gap-1.5 rounded-full bg-primary px-4 py-2 text-sm font-medium text-white shadow-[0_4px_12px_rgba(30,111,255,0.30)] transition-all hover:bg-[#1a5fe6] active:scale-[0.97] ${
            !selectedIds.length ? 'cursor-not-allowed opacity-45 hover:bg-primary active:scale-100' : ''
          }`}
        >
          <FileDown size={15} />
          导出
        </button>
        <button
          type="button"
          onClick={() => setAssembling(true)}
          className="flex items-center gap-1.5 rounded-full bg-primary px-4 py-2 text-sm font-medium text-white shadow-[0_4px_12px_rgba(30,111,255,0.30)] transition-all hover:bg-[#1a5fe6] active:scale-[0.97]"
        >
          <Users size={15} />
          组卷
        </button>
      </div>

      {/* 题目列表：滚轮滚动 */}
      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-6 pb-8 pt-4">
        {chapterReport}
        {filtered.map((q, idx) => (
          <QuestionCard key={q.id} q={q} index={idx + 1} onRevise={role === 'teacher' ? openQuestionRevision : undefined} />
        ))}
        {!filtered.length && <div className="py-16 text-center text-sm text-ink-3">当前筛选条件下没有题目</div>}
      </div>

      {assembling && <AssembleModal onClose={() => setAssembling(false)} />}
      {exporting && <ExportModal onClose={() => setExporting(false)} />}
    </div>
  )

  const batchMessages = messages.filter(message => message.role === 'assistant' && message.batch_id)
  return (
    <div className="flex h-full min-h-0 flex-col">
      {activeSessionId && batchMessages.length > 1 && (
        <details className="mx-6 mt-3 shrink-0 text-sm text-ink-2">
          <summary className="cursor-pointer">选择历史批次</summary>
          <form key={JSON.stringify([activeSessionId, previewBatchIds, batchMessages.length])}
            className="mt-2 flex max-h-40 flex-col gap-2 overflow-y-auto"
            onSubmit={async event => {
              event.preventDefault()
              const ids = new FormData(event.currentTarget).getAll('batch').map(String)
              if (!ids.length || loadingBatches) return
              setLoadingBatches(true)
              try { await choosePreviewBatches(ids) } finally { setLoadingBatches(false) }
            }}>
            {batchMessages.map((message, index) => (
              <label key={message.id} className="flex items-center gap-2">
                <input type="checkbox" name="batch" value={message.batch_id ?? ''}
                  defaultChecked={previewBatchIds.includes(message.batch_id ?? '')} />
                <span className="truncate">第 {index + 1} 批 · {message.text.split('\n')[0]}</span>
              </label>
            ))}
            <button type="submit" disabled={loadingBatches || previewLoading || botThinking || sessionLoading || questionsClearing}
              className="self-start rounded border border-line px-3 py-1 disabled:opacity-50">
              {loadingBatches ? '正在读取题目…' : '预览所选批次'}
            </button>
          </form>
        </details>
      )}
      <div className="min-h-0 flex-1">{content}</div>
      {deleteDialog}
    </div>
  )
}

function Pill({ label, active, onClick }: { label: string; active: boolean; onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`rounded-lg px-3.5 py-1.5 text-[14px] transition-colors ${
        active
          ? 'bg-primary font-medium text-white shadow-[0_2px_8px_rgba(30,111,255,0.30)]'
          : 'border border-line bg-white text-ink-2 hover:border-primary/50 hover:text-primary'
      }`}
    >
      {label}
    </button>
  )
}
