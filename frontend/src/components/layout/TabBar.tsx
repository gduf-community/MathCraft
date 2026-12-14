import { useState } from 'react'
import type { LucideIcon } from 'lucide-react'
import { FileText, MessagesSquare, Plus, Trash2 } from 'lucide-react'
import { useApp } from '../../store/AppContext'
import type { TabKey } from '../../store/AppContext'
import type { PreviewClearTarget } from '../../store/useQuestionPreview'
import ConfirmDialog from '../ui/ConfirmDialog'

const TABS: { key: TabKey; label: string; icon: LucideIcon }[] = [
  { key: 'generate', label: 'Agent出题', icon: MessagesSquare },
  { key: 'preview', label: '题目预览', icon: FileText },
]

function PreviewClearButton() {
  const {
    botThinking, chatPauseStatus, clearQuestions, confirmBusy, pendingConfirm, previewClearTarget,
    questionsClearing, questionRevision, revisionBusy, sessionLoading,
  } = useApp()
  const includesRevisionOriginal = questionRevision !== null
    && (previewClearTarget?.ids.includes(questionRevision.question.id) ?? false)
  const disabled = !previewClearTarget || includesRevisionOriginal || botThinking || chatPauseStatus != null
    || sessionLoading || confirmBusy || pendingConfirm !== null || revisionBusy || questionsClearing
  const [target, setTarget] = useState<PreviewClearTarget | null>(null)
  return (
    <>
      <button
        type="button"
        disabled={disabled}
        onClick={() => setTarget(previewClearTarget)}
        title={includesRevisionOriginal ? '预览包含当前修题的原题，请先离开该修题会话' : '删除题目预览中的全部原题'}
        className="ml-auto flex items-center gap-1.5 rounded-lg border border-red-200 bg-red-50 px-3 py-1.5 text-xs text-red-500 transition-colors hover:bg-red-100 disabled:cursor-not-allowed disabled:opacity-45"
      >
        <Trash2 size={13} />
        一键清空
      </button>
      {target && target === previewClearTarget && (
        <ConfirmDialog
          title="一键清空"
          message={`将永久删除「题目预览」中的 ${target.ids.length} 道原题。相关修题记录仍可查看，已删除的原题无法继续修改。确定继续吗？`}
          confirmText="确认清空"
          onConfirm={() => clearQuestions(target)}
          onClose={() => setTarget(current => current === target ? null : current)}
        />
      )}
    </>
  )
}

export default function TabBar() {
  const { activeTab, setActiveTab, startNewChat, botThinking, questionRevision, revisionBusy } = useApp()
  const revising = activeTab === 'generate' && questionRevision !== null
  return (
    <div className="workspace-tabs flex shrink-0 items-center gap-6 border-b border-line px-6">
      {TABS.map(({ key, label, icon: Icon }) => {
        const active = activeTab === key
        return (
          <button
            key={key}
            type="button"
            onClick={() => setActiveTab(key)}
            className={`relative flex items-center gap-1.5 py-3.5 text-[16px] transition-colors ${
              active ? 'font-semibold text-primary' : 'text-ink-2 hover:text-primary'
            }`}
          >
            <Icon size={17} />
            {key === 'generate' && questionRevision ? 'AI 修题' : label}
            {active && <span className="absolute inset-x-1 bottom-0 h-[3px] rounded-t-full bg-primary" />}
          </button>
        )
      })}
      {activeTab === 'generate' ? (
        <button
          type="button"
          disabled={revisionBusy || (revising && botThinking)}
          onClick={startNewChat}
          title="开始一次新的对话，当前对话保留在历史记录中"
          className="ml-auto flex items-center gap-1.5 rounded-lg border border-primary/35 bg-primary-weak px-3 py-1.5 text-xs font-medium text-primary transition-colors hover:border-primary hover:bg-primary hover:text-white disabled:opacity-50"
        >
          <Plus size={13} />
          新建对话
        </button>
      ) : activeTab === 'preview' && <PreviewClearButton />}
    </div>
  )
}
