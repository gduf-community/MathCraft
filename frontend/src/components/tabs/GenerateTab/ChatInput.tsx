import { useRef } from 'react'
import { CheckCircle2, FileText, Image, LoaderCircle, Paperclip, ShieldAlert, SendHorizontal, Square, X, XCircle } from 'lucide-react'
import { CHAT_ATTACHMENT_ACCEPT, CHAT_ATTACHMENT_TYPES_LABEL } from '../../../lib/chatAttachments'
import { useApp } from '../../../store/AppContext'
import { CHAT_DATA_OPERATION_LABELS, CHAT_MODE_LABELS, isGenerationMode } from '../../../types'
import SegmentedControl from '../../ui/SegmentedControl'
import { ChatSourcePicker } from './ChatSourcePicker'
import { DataOperationTargets } from './DataOperationDetails'

/** 数据管理高危操作的输入框附着审批弹窗：简洁说明操作内容，同意执行 / 拒绝取消 */
function ConfirmOverlay() {
  const { pendingConfirm, confirmBusy, confirmError, confirmReceiptUnconfirmed, checkingChatStatus, confirmOperation, recoverConfirmation } = useApp()
  if (!pendingConfirm) return null
  const isDelete = pendingConfirm.action === 'delete'
  const verb = pendingConfirm.operation ? CHAT_DATA_OPERATION_LABELS[pendingConfirm.operation] : isDelete ? '删除' : '重命名'
  const headline = `是否确定要${verb} ${pendingConfirm.affected} 条${pendingConfirm.entity_label}？`
  const incompletePreview = Boolean(pendingConfirm.task_id && pendingConfirm.targets?.length !== pendingConfirm.affected)
  return (
    <div
      className="absolute bottom-full right-0 z-30 mb-2 max-h-[70vh] w-[min(640px,100%)] overflow-y-auto animate-pop rounded-xl border border-amber-300 bg-white shadow-[0_12px_36px_rgba(30,90,180,0.14)]"
      role="alertdialog"
      aria-label="高危操作确认"
    >
      <div className="flex items-start gap-2.5 px-4 pb-2.5 pt-3.5">
        <span className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-full ${isDelete ? 'bg-red-50 text-red-500' : 'bg-primary-light text-primary'}`}>
          <ShieldAlert size={15} />
        </span>
        <div className="min-w-0 flex-1">
          <p className="text-[14px] font-semibold leading-6 text-ink">{headline}</p>
          {pendingConfirm.task_id && <p className="mt-1 break-all text-xs text-ink-2">原任务：{pendingConfirm.task_id}</p>}
          {pendingConfirm.expires_at && (
            <p className="text-xs text-ink-2">有效期至：<time dateTime={pendingConfirm.expires_at}>{new Date(pendingConfirm.expires_at).toLocaleString()}</time></p>
          )}
          {pendingConfirm.targets?.length
            ? <DataOperationTargets targets={pendingConfirm.targets} action={pendingConfirm.action} operation={pendingConfirm.operation} />
            : pendingConfirm.samples.map((sample, index) => <p key={index} className="mt-0.5 whitespace-pre-wrap break-words text-xs text-ink-2">{sample}</p>)}
          {!pendingConfirm.targets?.length && pendingConfirm.new_name && (
            <p className="mt-0.5 break-words text-sm text-ink">新名称：{pendingConfirm.new_name}</p>
          )}
          {pendingConfirm.explanation && (
            <p className="mt-0.5 text-xs text-ink-3">{pendingConfirm.explanation}</p>
          )}
          {confirmError && (
            <p role="alert" className="mt-2 break-words text-sm text-red-700">
              {confirmError.message}（{confirmError.code}）
            </p>
          )}
          {incompletePreview && <p role="alert" className="mt-2 text-sm text-red-700">冻结目标不完整，请重新打开会话获取完整预览。</p>}
          {confirmReceiptUnconfirmed && <p className="mt-1 text-xs text-ink-2">确认结果尚未核实，请先查看操作回执。</p>}
        </div>
      </div>
      <div className="flex items-center justify-end gap-2 border-t border-line/70 px-4 py-2.5">
        {confirmError && (
          <button type="button" disabled={confirmBusy || checkingChatStatus}
            onClick={() => void recoverConfirmation()}
            className="mr-auto rounded px-2 py-1 text-sm text-primary underline disabled:opacity-45">
            查看操作回执
          </button>
        )}
        <button
          type="button"
          disabled={confirmBusy || checkingChatStatus || confirmReceiptUnconfirmed}
          onClick={() => void confirmOperation(false)}
          className="flex items-center gap-1 rounded-lg border border-line bg-white px-3.5 py-1.5 text-sm text-ink-2 transition-colors hover:bg-page disabled:cursor-not-allowed disabled:opacity-45"
        >
          <XCircle size={14} />
          拒绝
        </button>
        <button
          type="button"
          disabled={confirmBusy || checkingChatStatus || confirmReceiptUnconfirmed || incompletePreview}
          onClick={() => void confirmOperation(true)}
          className={`flex items-center gap-1 rounded-lg px-3.5 py-1.5 text-sm font-medium text-white transition-all active:scale-[0.97] disabled:cursor-not-allowed disabled:opacity-45 ${
            isDelete ? 'bg-red-500 hover:bg-red-500/90' : 'bg-primary hover:bg-[#1a5fe6]'
          }`}
        >
          <CheckCircle2 size={14} />
          {confirmBusy ? '执行中…' : '同意执行'}
        </button>
      </div>
    </div>
  )
}


export default function ChatInput() {
  const {
    inputDraft, setInputDraft, sendChat, botThinking, showToast,
    selectedDocId, pauseChat, chatPauseStatus, chatAttachments, addChatAttachments, removeChatAttachment,
    mode, setMode, sessionMode, modeSuggested, modeSuggestionId, activeSessionId, confirmBusy, pendingConfirm,
    sessionLoading, questionsClearing,
    modelSettings, chatStatusUnconfirmed, checkingChatStatus, checkChatStatus, questionRevision, revisionBusy,
  } = useApp()
  const fileInput = useRef<HTMLInputElement>(null)
  const revising = questionRevision !== null
  const deepseekReady = modelSettings ? modelSettings.deepseek_key_configured : true
  const interactionBusy = botThinking || chatPauseStatus != null || sessionLoading || questionsClearing || revisionBusy
    || (!revising && (confirmBusy || pendingConfirm !== null))
  const modeSwitchDisabled = interactionBusy || chatStatusUnconfirmed || checkingChatStatus
  const canSend = (inputDraft.trim().length > 0 || (!revising && chatAttachments.length > 0))
    && !interactionBusy && !chatStatusUnconfirmed && deepseekReady

  const submit = () => {
    if (!deepseekReady) {
      showToast('请先在「个人中心 → API 配置」保存 DeepSeek API Key，再发送消息')
      return
    }
    if (!canSend) return
    if (!revising && mode !== 'data' && !selectedDocId) {
      showToast('请先通过「题库选择」选定文档，才能基于知识库出题')
      return
    }
    void sendChat(inputDraft, revising ? [] : chatAttachments)
  }

  const onModeChange = (next: typeof mode) => {
    if (revising || modeSwitchDisabled) return
    // 统一按钮仍按服务端建议续跑被冻结的旧模式请求。
    const target = next === 'generate' && isGenerationMode(modeSuggested) ? modeSuggested
      : next === 'generate' && isGenerationMode(sessionMode) ? sessionMode : next
    if (!activeSessionId || (sessionMode === 'data' && target !== 'data' && target !== modeSuggested)
      || (target === sessionMode && target !== modeSuggested)) {
      setMode(target)
    } else {
      void sendChat(`已切换到${CHAT_MODE_LABELS[target]}`, [], { switchOnly: true, mode: target,
        modeSuggestionId: target === modeSuggested ? modeSuggestionId ?? undefined : undefined })
    }
  }

  return (
    <div className="shrink-0 px-6 pb-4">
      <div className="relative">
        {/* 高危操作审批弹窗：附着在输入框上方，确认后才执行 */}
        {!revising && pendingConfirm && <ConfirmOverlay />}
        {!revising && (
          <div className="relative z-10 mx-1">
            <SegmentedControl value={mode} onChange={onModeChange} disabled={modeSwitchDisabled} />
          </div>
        )}
        <div className="rounded-xl bg-white p-2.5 shadow-[0_-2px_16px_rgba(30,90,180,0.05)]">
        {chatStatusUnconfirmed && (
          <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg border border-line bg-page px-3 py-2 text-sm">
            <span role="status" className="text-ink-2">
              {checkingChatStatus ? '正在查看上一轮发送状态…' : '上一轮发送状态未确认'}
            </span>
            <button
              type="button"
              disabled={checkingChatStatus || confirmBusy || sessionLoading}
              onClick={checkChatStatus}
              className="rounded text-primary underline focus-visible:outline-2 focus-visible:outline-primary disabled:opacity-45"
            >
              查看发送状态
            </button>
          </div>
        )}
        {!revising && chatAttachments.length > 0 && (
          <ul aria-label="待发送附件" className="mb-2 flex flex-wrap gap-2">
            {chatAttachments.map(({ id, file, kind }) => {
              const Icon = kind === 'image' ? Image : FileText
              return (
                <li key={id} className="flex min-w-0 max-w-full items-center gap-2 rounded-lg border border-line bg-page pl-2.5 text-sm text-ink">
                  <Icon size={16} aria-hidden="true" className="shrink-0 text-primary" />
                  <span title={file.name} className="truncate">{file.name}</span>
                  <button
                    type="button"
                    aria-label={`移除附件 ${file.name}`}
                    onClick={() => removeChatAttachment(id)}
                    className="grid size-9 shrink-0 place-items-center rounded-lg text-ink-2 hover:bg-primary-weak hover:text-primary focus-visible:outline-2 focus-visible:outline-primary"
                  >
                    <X size={14} aria-hidden="true" />
                  </button>
                </li>
              )
            })}
          </ul>
        )}
        <div className="relative">
          <div
            aria-hidden="true"
            className="invisible max-h-[4.5rem] min-h-12 overflow-hidden whitespace-pre-wrap px-1 text-sm leading-6 [overflow-wrap:break-word] [scrollbar-gutter:stable]"
          >
            {inputDraft}{inputDraft.endsWith('\n') && '\u200b'}
          </div>
          <textarea
            rows={2}
            aria-label={revising ? '修题要求' : '出题消息'}
            maxLength={2000}
            value={inputDraft}
            onChange={(e) => setInputDraft(e.target.value)}
            onPaste={(event) => {
              if (revising || sessionLoading) return
              const images = Array.from(event.clipboardData.files).filter(file => file.type.startsWith('image/'))
              if (!images.length) return
              if (!event.clipboardData.getData('text/plain')) event.preventDefault()
              addChatAttachments(images)
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                submit()
              }
            }}
            placeholder={revising ? '输入对当前题目的修改要求…'
              : chatAttachments.length > 0 ? '补充附件说明，或直接发送…' : '请输入你的问题，或粘贴相关文档内容…'}
            className="absolute inset-0 block h-full w-full resize-none overflow-y-auto bg-transparent px-1 text-sm leading-6 text-ink outline-none [scrollbar-gutter:stable] placeholder:text-ink-3"
          />
        </div>
        <div className="relative mt-0.5 flex flex-wrap items-center gap-2">
          {!revising && !sessionLoading && (
            <>
              <input
                ref={fileInput}
                type="file"
                accept={CHAT_ATTACHMENT_ACCEPT}
                aria-label="选择对话附件"
                multiple
                hidden
                onChange={(event) => {
                  addChatAttachments(Array.from(event.currentTarget.files ?? []))
                  event.currentTarget.value = ''
                }}
              />
              <button
                type="button"
                title={`添加附件（${CHAT_ATTACHMENT_TYPES_LABEL}）`}
                onClick={() => fileInput.current?.click()}
                className="flex items-center gap-1.5 rounded-lg border border-line px-2.5 py-1.5 text-xs font-medium text-ink-2 hover:border-primary/60 hover:text-primary focus-visible:outline-2 focus-visible:outline-primary"
              >
                <Paperclip size={14} aria-hidden="true" />
                添加附件
              </button>
              <ChatSourcePicker key={interactionBusy ? 'busy' : 'ready'} disabled={interactionBusy} />
            </>
          )}
          {chatPauseStatus === 'failed' && (
            <div className="flex items-center gap-2 text-xs text-ink-2">
              <span role="status">暂停未确认</span>
              <button type="button" onClick={pauseChat} className="font-medium text-primary underline">
                重试暂停
              </button>
            </div>
          )}
          {!deepseekReady && (
            <span className="text-xs text-red-600">未配置 DeepSeek API Key，无法发送；请前往「个人中心 → API 配置」保存</span>
          )}
          <div className="ml-auto flex shrink-0 items-center gap-3">
            <span className="text-xs text-ink-3">{inputDraft.length}/2000</span>
            {chatPauseStatus != null ? (
              <button
                type="button"
                disabled
                aria-busy={chatPauseStatus === 'pending'}
                className="flex cursor-not-allowed items-center gap-1.5 rounded-lg bg-line px-4 py-1.5 text-sm font-medium text-ink-2"
              >
                {chatPauseStatus === 'pending' && (
                  <LoaderCircle size={14} aria-hidden="true" className="motion-safe:animate-spin" />
                )}
                {chatPauseStatus === 'pending' ? '正在暂停' : '暂停未确认'}
              </button>
            ) : botThinking ? (
              <button
                type="button"
                onClick={pauseChat}
                className="flex items-center gap-1.5 rounded-lg bg-ink px-4 py-1.5 text-sm font-medium text-white transition-all hover:bg-ink/90 active:scale-[0.97]"
              >
                <Square size={12} fill="currentColor" />
                暂停
              </button>
            ) : (
              <button
                type="button"
                disabled={!canSend}
                onClick={submit}
                className="flex items-center gap-1.5 rounded-lg bg-primary px-4 py-1.5 text-sm font-medium text-white transition-all hover:bg-[#1a5fe6] active:scale-[0.97] disabled:cursor-not-allowed disabled:opacity-45"
              >
                <SendHorizontal size={14} />
                发送
              </button>
            )}
          </div>
        </div>
        </div>
      </div>
    </div>
  )
}
