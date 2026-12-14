import { useEffect, useRef, useState } from 'react'
import type { DragEvent } from 'react'
import { Bot, Copy, Download, FileText, Image, Loader2, Paperclip, Pencil, RotateCcw } from 'lucide-react'
import { downloadChatAttachment } from '../../../api/backend'
import type { ChatAttachment } from '../../../types'
import { CHAT_ATTACHMENT_TYPES_LABEL } from '../../../lib/chatAttachments'
import { isGenerationMode } from '../../../types'
import { useApp } from '../../../store/AppContext'
import { Latex } from '../../../lib/latex'
import { ChapterDeliveryReport } from '../../ui/ChapterDeliveryReport'
import { OriginalShortageNotice } from '../../ui/OriginalShortageNotice'
import RobotAvatar from './RobotAvatar'
import ChatInput from './ChatInput'
import { QuestionRevisionPanel, RevisionQuestion } from './QuestionRevisionPanel'
import { DataOperationReceipt } from './DataOperationDetails'

const GENERATION_EXAMPLES = [
  { title: '知识点练习', prompt: '请围绕导数的应用出 5 道中等难度的选择题，覆盖单调性与极值，并附答案和解析。' },
  { title: '章节组卷', prompt: '请根据所选文档的第一章组一份练习卷，包含 4 道选择题、3 道填空题和 2 道解答题，附答案与解析。' },
  { title: '分层训练', prompt: '请围绕定积分出 6 道解答题，基础、提高、挑战各 2 道，并给出详细解题步骤。' },
  { title: '考研专项', prompt: '请按考研数学一的风格，围绕数列极限出 3 道中等难度的解答题，附考点说明与完整解析。' },
]

const DATA_EXAMPLES = [
  { title: '查看收藏', prompt: '请列出我最近收藏的题目。' },
  { title: '组卷记录', prompt: '请列出我最近创建的试卷。' },
  { title: '学习空间', prompt: '请查看我可以访问的学习空间。' },
  { title: '收藏统计', prompt: '请按题型统计我收藏的题目数量。' },
]

function MessageAttachment({ sessionId, attachment }: { sessionId: string; attachment: ChatAttachment }) {
  const { showToast } = useApp()
  const [downloading, setDownloading] = useState(false)
  const request = useRef<AbortController | null>(null)

  useEffect(() => () => request.current?.abort(), [])

  const download = async () => {
    if (request.current) return
    const controller = new AbortController()
    request.current = controller
    setDownloading(true)
    try {
      await downloadChatAttachment(sessionId, attachment, AbortSignal.any([controller.signal, AbortSignal.timeout(60_000)]))
    } catch (error: unknown) {
      if (!controller.signal.aborted) showToast(error instanceof Error ? error.message : '下载附件失败', 'error')
    } finally {
      if (!controller.signal.aborted) setDownloading(false)
      if (request.current === controller) request.current = null
    }
  }

  const Icon = attachment.kind === 'image' ? Image : FileText
  return (
    <button
      type="button"
      aria-label={`下载附件 ${attachment.filename}${attachment.truncated ? '，提取内容已截断' : ''}`}
      aria-busy={downloading}
      disabled={downloading}
      onClick={() => void download()}
      className="flex min-w-0 max-w-full items-center gap-2 rounded-lg bg-white px-2.5 py-2 text-left text-sm leading-5 text-ink hover:bg-primary-weak focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-white disabled:opacity-70"
    >
      <Icon size={16} aria-hidden="true" className="shrink-0 text-primary" />
      <span className="min-w-0">
        <span title={attachment.filename} className="block truncate">{attachment.filename}</span>
        {attachment.truncated && <span className="block text-xs text-ink-2">提取内容已截断</span>}
      </span>
      {downloading
        ? <Loader2 size={14} aria-hidden="true" className="shrink-0 text-ink-2 motion-safe:animate-spin" />
        : <Download size={14} aria-hidden="true" className="shrink-0 text-ink-2" />}
    </button>
  )
}

/** Agent出题标签页：机器人欢迎态、对话与输入框附着审批；支持图片与文档拖入 */
export default function GenerateTab() {
  const {
    messages, botThinking, profile, retryChat, editChat, activeSessionId, failedChatTurns, questionRevision,
    showToast, chatProgress, chatStartedAt, addChatAttachments, pendingConfirm, confirmBusy,
    sessionLoading, questionsClearing, chatStatusUnconfirmed,
    chatPauseStatus, confirmChatShortage, pendingOriginalShortageMessageId, sessionMode,
    mode, inputDraft, setInputDraft, checkingChatStatus,
  } = useApp()
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const showWelcome = !questionRevision && messages.length === 0 && !botThinking
    && pendingConfirm === null && !sessionLoading
  const examples = isGenerationMode(mode) ? GENERATION_EXAMPLES : mode === 'data' ? DATA_EXAMPLES : []
  const showExamples = inputDraft.length === 0 && examples.length > 0
  const interactionBusy = botThinking || sessionLoading || questionsClearing || chatStatusUnconfirmed
    || confirmBusy || pendingConfirm !== null
  const [dragOver, setDragOver] = useState(false)
  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    if (!botThinking) return
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [botThinking])

  const elapsed = chatStartedAt ? Math.max(0, Math.floor((now - chatStartedAt) / 1000)) : 0
  const elapsedText = elapsed >= 60 ? `${Math.floor(elapsed / 60)} 分 ${elapsed % 60} 秒` : `${elapsed} 秒`

  const onDrop = (e: DragEvent) => {
    if (!e.dataTransfer.types.includes('Files')) return
    e.preventDefault()
    setDragOver(false)
    if (questionRevision || sessionLoading) return
    addChatAttachments(Array.from(e.dataTransfer.files))
  }

  // 用户消息：最新一条有复制、编辑后重发；历史消息只保留复制。AI 回复最新一条保留重新生成。
  const lastAssistantIndex = messages.reduce((acc, m, i) => (m.role === 'assistant' ? i : acc), -1)
  const lastUserIndex = messages.reduce((acc, m, i) => (m.role === 'user' ? i : acc), -1)
  const regenerateFrom = (assistantIndex: number) => {
    if (interactionBusy) return
    for (let j = assistantIndex - 1; j >= 0; j--) {
      if (messages[j].role === 'user') {
        retryChat(messages[j].id)
        return
      }
    }
  }

  const copyText = (text: string) => {
    if (!navigator.clipboard) {
      showToast('当前环境无法复制，请手动复制', 'error')
      return
    }
    void navigator.clipboard.writeText(text).then(
      () => showToast('已复制'),
      () => showToast('复制失败'),
    )
  }

  return (
    <div
      className="relative flex h-full min-h-0 flex-col"
      onDragOver={(e) => {
        if (!e.dataTransfer.types.includes('Files')) return
        e.preventDefault()
        if (!questionRevision && !sessionLoading) setDragOver(true)
      }}
      onDragLeave={(e) => {
        e.preventDefault()
        if (!(e.relatedTarget instanceof Node) || !e.currentTarget.contains(e.relatedTarget)) setDragOver(false)
      }}
      onDrop={onDrop}
    >
      <div className="flex min-h-0 flex-1 flex-col lg:flex-row">
        {questionRevision && (
          <QuestionRevisionPanel key={activeSessionId} revision={questionRevision} />
        )}
      <div className={`min-h-0 min-w-0 flex-1 ${showWelcome ? 'overflow-hidden' : 'overflow-y-auto'}`}>
        {sessionLoading ? (
          <div className="flex h-full items-center justify-center" role="status" aria-label="正在加载历史会话" aria-live="polite">
            <Loader2 size={22} className="animate-spin text-primary" />
          </div>
        ) : showWelcome ? (
            <div className="flex h-full min-h-0 flex-col items-center justify-center px-4 py-3 sm:px-6">
              <RobotAvatar />
              <h2 className="mt-2 shrink-0 text-center text-xl font-bold text-ink">
                {mode === 'data' ? '你好，我是AI数据助手' : '你好，我是AI出题助手'}
              </h2>
              {showExamples && (
                <section aria-label={mode === 'data' ? '数据管理提示词示例' : '出题提示词示例'} className="mt-4 w-full max-w-[600px] shrink-0">
                  <div className="grid grid-cols-2 gap-2">
                    {examples.map(example => (
                      <button
                        key={example.title}
                        type="button"
                        title={example.prompt}
                        disabled={interactionBusy || chatPauseStatus !== null || checkingChatStatus}
                        onClick={() => {
                          setInputDraft(example.prompt)
                          inputRef.current?.focus()
                        }}
                        className="group min-w-0 rounded-lg border border-line/70 bg-page/60 px-3 py-2 text-left transition-colors enabled:hover:border-primary/40 enabled:hover:bg-primary-weak focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary disabled:cursor-default"
                      >
                        <span className="block truncate text-xs font-medium leading-5 text-ink-2 group-hover:text-primary group-disabled:text-ink-2">{example.title}</span>
                        <span className="block truncate text-xs leading-5 text-ink-3">{example.prompt}</span>
                      </button>
                    ))}
                  </div>
                </section>
              )}
            </div>
          ) : (
            <div className="mx-auto flex w-full max-w-[980px] flex-col gap-4 px-6 py-6">
              {questionRevision && !messages.length && !botThinking && (
                <p className="text-sm text-ink-2">输入你想调整的内容，例如补全解析或修改选项。</p>
              )}
              {messages.map((m, i) => {
                const failure = failedChatTurns?.get(m.id)
                return (
                <div key={m.id} className={`group flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}>
                  <div className={`flex max-w-[88%] items-start gap-3.5 ${m.role === 'user' ? 'flex-row-reverse' : ''}`}>
                    <span
                      className={`mt-1 flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-sm ${
                        m.role === 'user' ? 'bg-primary font-semibold text-white' : 'bg-primary-light text-primary'
                      }`}
                    >
                      {m.role === "user" ? profile.name.charAt(0) : <Bot size={16} />}
                    </span>
                    <div className="flex min-w-0 flex-col">
                      <div
                        className={`max-w-full overflow-hidden whitespace-pre-wrap break-words rounded-2xl px-4 py-2.5 text-[15px] leading-7 ${
                          m.role === 'user'
                            ? 'rounded-tr-sm bg-primary text-white'
                            : 'chat-answer rounded-tl-sm border border-line bg-white text-ink'
                        }`}
                      >
                        {activeSessionId && m.attachments?.length ? (
                          <ul aria-label="消息附件" className={`flex flex-wrap gap-2 ${m.text ? 'mb-2' : ''}`}>
                            {m.attachments.map(attachment => (
                              <li key={attachment.id} className="min-w-0 max-w-full">
                                <MessageAttachment sessionId={activeSessionId} attachment={attachment} />
                              </li>
                            ))}
                          </ul>
                        ) : null}
                        {m.role === 'assistant' && m.mode !== 'data' && !m.data_receipt ? <Latex text={m.text} /> : m.text}
                      </div>
                      {m.role === 'assistant' && m.data_receipt && <DataOperationReceipt receipt={m.data_receipt} />}
                      {m.role === 'assistant' && m.chapter_delivery && (
                        <div className="mt-2">
                          <ChapterDeliveryReport delivery={m.chapter_delivery} />
                        </div>
                      )}
                      {m.role === 'assistant' && m.original_shortage && (
                        <OriginalShortageNotice
                          shortage={m.original_shortage}
                          onChoose={isGenerationMode(sessionMode) && m.id === pendingOriginalShortageMessageId
                            ? choice => confirmChatShortage(m.id, choice) : undefined}
                          disabled={interactionBusy || chatPauseStatus !== null}
                        />
                      )}
                      {m.revision && (
                        <details className="mt-2 min-w-0 rounded-xl border border-line bg-white">
                          <summary className="cursor-pointer px-4 py-2 text-sm font-medium text-primary">
                            查看第 {m.revision.version} 版修题结果
                          </summary>
                          <div className="border-t border-line px-4 py-3"><RevisionQuestion question={m.revision.question} /></div>
                        </details>
                      )}
                      {failure && (
                        <div className="mt-1 flex flex-wrap items-center justify-end gap-x-2 gap-y-1 text-xs">
                          <span role="alert" className="text-red-700">{failure.message}</span>
                          <button
                            type="button"
                            disabled={interactionBusy}
                            onClick={() => retryChat(m.id)}
                            className="rounded px-2 py-1 font-medium text-primary underline focus-visible:outline-2 focus-visible:outline-primary disabled:opacity-45"
                          >
                            重试本轮
                          </button>
                        </div>
                      )}
                      {m.role === 'user' && (
                        <div className="mt-1 flex justify-end gap-0.5 transition-opacity md:opacity-0 md:group-hover:opacity-100 md:focus-within:opacity-100">
                          <button
                            type="button"
                            title="复制"
                            aria-label="复制用户消息"
                            onClick={() => copyText(m.text)}
                            className="rounded p-1 text-ink-3 transition-colors hover:bg-page hover:text-primary"
                          >
                            <Copy size={13} />
                          </button>
                          {!questionRevision && i === lastUserIndex && (
                            <button
                              type="button"
                              title="编辑后重发"
                              aria-label="编辑后重发"
                              disabled={interactionBusy}
                              onClick={() => {
                                if (!interactionBusy) editChat(m.id)
                              }}
                              className="rounded p-1.5 text-ink-3 transition-colors hover:bg-page hover:text-primary disabled:cursor-not-allowed disabled:opacity-45"
                            >
                              <Pencil size={13} />
                            </button>
                          )}
                        </div>
                      )}
                      {m.role === 'assistant' && (
                        <div className="mt-1 flex items-center gap-0.5 transition-opacity md:opacity-0 md:group-hover:opacity-100 md:focus-within:opacity-100">
                          <button
                            type="button"
                            title="复制"
                            aria-label="复制助手消息"
                            onClick={() => copyText(m.text)}
                            className="rounded p-1 text-ink-3 transition-colors hover:bg-page hover:text-primary"
                          >
                            <Copy size={13} />
                          </button>
                          {!questionRevision && i === lastAssistantIndex && (
                            <button
                              type="button"
                              title="基于你的上一条消息重新生成"
                              disabled={interactionBusy}
                              onClick={() => regenerateFrom(i)}
                              className="ml-2 flex items-center gap-1 rounded p-1 text-xs text-ink-3 transition-colors hover:bg-page hover:text-primary disabled:cursor-not-allowed disabled:opacity-45"
                            >
                              <RotateCcw size={13} />
                              重新生成
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                  </div>
                </div>
                )
              })}
              {botThinking && (
                <div className="flex justify-start" role="status" aria-label="正在处理对话请求" aria-live="polite">
                  <div className="flex flex-col gap-2 rounded-2xl rounded-tl-sm border border-line bg-white px-4 py-3">
                    <div className="flex items-center gap-1.5">
                      <span className="h-1.5 w-1.5 animate-dot rounded-full bg-primary/60" />
                      <span className="h-1.5 w-1.5 animate-dot rounded-full bg-primary/60 [animation-delay:0.15s]" />
                      <span className="h-1.5 w-1.5 animate-dot rounded-full bg-primary/60 [animation-delay:0.3s]" />
                    </div>
                    {chatProgress?.stage && (
                      <div className="flex items-center gap-2">
                        <span className="h-1 w-24 overflow-hidden rounded-full bg-page" role="progressbar" aria-label="对话处理进度" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.max(0, Math.min(100, chatProgress.percent))}>
                          <span
                            className="block h-full rounded-full bg-primary transition-all duration-500"
                            style={{ width: `${Math.max(4, Math.min(100, chatProgress.percent))}%` }}
                          />
                        </span>
                        <span className="text-xs text-ink-3">
                          {chatProgress.stage}
                          <span className="ml-1 text-ink-3/70">· 已等待 {elapsedText}</span>
                        </span>
                      </div>
                    )}
                  </div>
                </div>
              )}
            </div>
          )}
      </div>
      </div>
      <ChatInput inputRef={inputRef} />

      {/* 拖拽上传遮罩 */}
      {dragOver && !questionRevision && !sessionLoading && (
        <div className="pointer-events-none absolute inset-0 z-20 flex flex-col items-center justify-center gap-2 bg-primary-light/70 backdrop-blur-[1px]">
          <span className="flex h-14 w-14 items-center justify-center rounded-full bg-white text-primary shadow-lg">
            <Paperclip size={26} aria-hidden="true" />
          </span>
          <p className="text-sm font-semibold text-primary">松开即可添加</p>
          <p className="text-xs text-ink-2">{CHAT_ATTACHMENT_TYPES_LABEL}，每条消息最多 4 个附件</p>
        </div>
      )}
    </div>
  )
}
