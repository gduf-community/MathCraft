import type {
  ChatAttachment,
  ChatConfirm,
  ChatDataOperation,
  ChatDataReceipt,
  ChatDataTarget,
  ChatMessage,
  ChatMode,
  ChatReply,
  OriginalShortageChoice,
  Question,
  QuestionPlan,
} from '../types'
import type { ApiQuestion } from './backend'
import { ApiError, assertCurrentSession, getSessionGeneration, request, sessionFetch } from './session'

export interface ChatSession {
  session_id: string
  bank_id: string | null
  document_id: string | null
  welcome?: string
}

export type ChatSessionCreateBody =
  | { mode: 'data' }
  | { mode: Exclude<ChatMode, 'data'>; source: 'attachment' }
  | { bank_id: string; document_id: string; mode?: Exclude<ChatMode, 'data'> }

/** 历史会话列表项：标题取首条用户消息，按账号隔离 */
export interface ApiChatSessionSummary {
  session_id: string
  title: string
  bank_id: string | null
  document_id: string | null
  mode: ChatMode
  document_name?: string | null
  last_message_at?: string | null
  created_at?: string | null
}

export async function listChatSessions(): Promise<ApiChatSessionSummary[]> {
  const data = await request<{ items: ApiChatSessionSummary[] }>('/api/chat/sessions')
  return data.items
}

export interface ApiChatMessage extends Omit<ChatMessage, 'revision'> {
  batch_id?: string | null
  created_at?: string
  revision?: ApiQuestionRevision
}

export interface ApiRetryableChatRequest {
  user_message_id: string
  request_id: string
  message: string
}

export interface BackendChatDetail {
  bank_id?: string | null
  document_id?: string | null
  mode: ChatMode
  messages: ApiChatMessage[]
  question_plan?: QuestionPlan | null
  pending_original_shortage_message_id?: string | null
  pending_confirmation?: ChatConfirm | null
  pending_mode_switch?: ChatMode | null
  mode_suggestion_id?: string | null
  retryable_requests?: ApiRetryableChatRequest[]
  revision?: ApiQuestionRevision
}

export interface ApiQuestionRevision {
  version: number
  has_draft: boolean
  question: ApiQuestion
}

export async function getChatSession(sessionId: string, signal?: AbortSignal): Promise<BackendChatDetail> {
  return request(`/api/chat/sessions/${sessionId}`, { signal })
}

export async function createChatSession(body: ChatSessionCreateBody, signal?: AbortSignal): Promise<ChatSession> {
  return request<ChatSession>('/api/chat/sessions', {
    method: 'POST',
    body: JSON.stringify(body),
    signal,
  })
}

export async function createQuestionRevisionSession(questionId: string, signal?: AbortSignal): Promise<ChatSession> {
  return request('/api/chat/sessions/question-revision', {
    method: 'POST',
    body: JSON.stringify({ question_id: questionId }),
    signal,
  })
}

export async function resolveQuestionRevision(
  sessionId: string,
  action: 'save' | 'discard',
  version: number,
  signal?: AbortSignal,
): Promise<ApiQuestionRevision> {
  return request(`/api/chat/sessions/${sessionId}/question-revision/${action}`, {
    method: 'POST',
    body: JSON.stringify({ version }),
    signal,
  })
}

export interface ChatTurnError {
  code: string
  message: string
}

export interface OriginalShortageConfirmation {
  message_id: string
  choice: OriginalShortageChoice
}

export interface ChatMessageResult extends Omit<ChatReply, 'questions'> {
  mode_suggestion_id?: string | null
  assistant_message_id?: string | null
  questions: ApiQuestion[]
  revision?: ApiQuestionRevision
  user_message?: ApiChatMessage | null
  error?: ChatTurnError | null
}

export interface ChatTurnStatus {
  status: 'running' | 'canceled' | 'done' | 'failed' | 'interrupted'
  execution_finished: boolean
  batch_id: string | null
  result: ChatMessageResult | null
  user_message?: ApiChatMessage | null
  error?: ChatTurnError | null
}

export type QuestionPreview = Pick<Question, 'type' | 'stem' | 'options'>

export async function sendChatMessage(
  sessionId: string,
  message: string,
  existingQuestions: QuestionPreview[],
  signal?: AbortSignal,
  attachments: readonly File[] | readonly string[] = [],
  mode: ChatMode = 'generate',
  switchOnly = false,
  requestId?: string,
  options?: {
    retryOf?: string
    revisionVersion?: number
    originalShortageConfirmation?: OriginalShortageConfirmation
    modeSuggestionId?: string
  },
): Promise<ChatMessageResult> {
  const {
    retryOf, revisionVersion, originalShortageConfirmation, modeSuggestionId,
  } = options ?? {}
  const files = attachments.filter((attachment) => attachment instanceof File)
  const images = attachments.filter((attachment) => typeof attachment === 'string')
  if ((files.length || retryOf) && !requestId) {
    throw new ApiError('对话附件和重试需要请求标识', 'CHAT_REQUEST_ID_REQUIRED')
  }
  const payload = retryOf
    ? { request_id: requestId, retry_of: retryOf, message: '' }
    : revisionVersion !== undefined
      ? { message, request_id: requestId, revision_version: revisionVersion, ...(images.length ? { images } : {}) }
      : {
        message,
        existing_questions: existingQuestions.slice(-200).map(({ type, stem, options }) => ({
          type, stem, options,
        })),
        mode,
        switch_only: switchOnly,
        original_shortage_confirmation: originalShortageConfirmation,
        mode_suggestion_id: modeSuggestionId,
        request_id: requestId,
        ...(images.length ? { images } : {}),
      }
  let body: string | FormData = JSON.stringify(payload)
  if (files.length) {
    const multipart = new FormData()
    multipart.append('payload', body)
    for (const file of files) multipart.append('files', file)
    body = multipart
  }
  return request(`/api/chat/sessions/${sessionId}/messages`, {
    method: 'POST',
    body,
    signal,
  })
}

export async function readChatAttachment(
  sessionId: string, attachment: ChatAttachment, signal: AbortSignal,
): Promise<Blob> {
  const path = `/api/chat/sessions/${encodeURIComponent(sessionId)}/attachments/${encodeURIComponent(attachment.id)}`
  if (attachment.download_url !== path) throw new ApiError('附件下载地址无效')
  const started = getSessionGeneration()
  const response = await sessionFetch(path, { signal, redirect: 'error' })
  assertCurrentSession(started)
  if (!response.ok) throw new ApiError(`附件下载失败（HTTP ${response.status}）`, 'CHAT_ATTACHMENT_DOWNLOAD_FAILED', response.status)
  const blob = await response.blob()
  signal.throwIfAborted()
  assertCurrentSession(started)
  return blob
}

export async function downloadChatAttachment(
  sessionId: string, attachment: ChatAttachment, signal: AbortSignal,
): Promise<void> {
  const blob = await readChatAttachment(sessionId, attachment, signal)
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = attachment.filename
  try {
    document.body.appendChild(link)
    link.click()
  } finally {
    link.remove()
    URL.revokeObjectURL(url)
  }
}

export interface ChatConfirmationResult extends Partial<ChatDataReceipt> {
  reply: string
  done: boolean
}

function isDataTarget(value: unknown): value is ChatDataTarget {
  return value !== null && typeof value === 'object'
    && 'id' in value && typeof value.id === 'string' && value.id.length > 0
    && 'expected_name' in value && typeof value.expected_name === 'string'
    && 'version' in value && typeof value.version === 'string' && value.version.length > 0
    && (!('new_name' in value) || value.new_name === null || typeof value.new_name === 'string')
}

function isDataOperation(value: unknown): value is ChatDataOperation {
  return value === 'remove_record' || value === 'delete_paper'
    || value === 'remove_favorite' || value === 'rename_paper'
}

function confirmationResult(value: unknown, sessionId: string, confirmId: string, requireReceipt = false): ChatConfirmationResult {
  const invalid = () => new ApiError('操作回执与当前审批不匹配，请重新读取状态', 'INVALID_CONFIRM_RESPONSE')
  if (value === null || typeof value !== 'object' || Array.isArray(value)) throw invalid()
  if (!('reply' in value) || typeof value.reply !== 'string' || !('done' in value) || typeof value.done !== 'boolean') throw invalid()
  const accepted = 'accepted' in value ? value.accepted : undefined
  const confirm = 'confirm_id' in value ? value.confirm_id : undefined
  const session = 'session_id' in value ? value.session_id : undefined
  const task = 'task_id' in value ? value.task_id : undefined
  const status = 'status' in value ? value.status : undefined
  const expires = 'expires_at' in value ? value.expires_at : undefined
  const operation = 'operation' in value ? value.operation : undefined
  const explanation = 'explanation' in value ? value.explanation : undefined
  let targets: ChatDataTarget[] | undefined
  if ('targets' in value) {
    if (!Array.isArray(value.targets) || !value.targets.every(isDataTarget)) throw invalid()
    targets = value.targets
  }
  if ((accepted !== undefined && accepted !== null && typeof accepted !== 'boolean')
    || (confirm !== undefined && confirm !== confirmId)
    || (session !== undefined && session !== sessionId)
    || (task !== undefined && task !== null && typeof task !== 'string')
    || (status !== undefined && status !== 'pending' && status !== 'accepted' && status !== 'rejected' && status !== 'expired')
    || (expires !== undefined && typeof expires !== 'string')
    || (operation !== undefined && operation !== null && !isDataOperation(operation))
    || (explanation !== undefined && explanation !== null && typeof explanation !== 'string')
    || (requireReceipt && (confirm !== confirmId || session !== sessionId || !targets
      || typeof status !== 'string' || typeof expires !== 'string'
      || (value.done ? typeof accepted !== 'boolean' && !(status === 'expired' && accepted === null) : accepted !== null)))
    || (!requireReceipt && (!value.done || accepted === null))) throw invalid()
  return {
    reply: value.reply, done: value.done,
    accepted: typeof accepted === 'boolean' || accepted === null ? accepted : undefined,
    confirm_id: typeof confirm === 'string' ? confirm : undefined,
    session_id: typeof session === 'string' ? session : undefined,
    task_id: typeof task === 'string' || task === null ? task : undefined,
    targets,
    status: status === 'pending' || status === 'accepted' || status === 'rejected' || status === 'expired' ? status : undefined,
    expires_at: typeof expires === 'string' ? expires : undefined,
    operation: isDataOperation(operation) ? operation : undefined,
    explanation: typeof explanation === 'string' ? explanation : undefined,
  }
}

export async function confirmChat(
  sessionId: string,
  confirmId: string,
  accepted: boolean,
  signal?: AbortSignal,
): Promise<ChatConfirmationResult> {
  const result = await request<unknown>(`/api/chat/sessions/${sessionId}/confirm`, {
    method: 'POST',
    body: JSON.stringify({ confirm_id: confirmId, accepted }),
    signal,
  })
  return confirmationResult(result, sessionId, confirmId)
}

export async function readChatConfirmation(
  sessionId: string, confirmId: string, signal?: AbortSignal,
): Promise<ChatConfirmationResult> {
  const result = await request<unknown>(`/api/chat/sessions/${encodeURIComponent(sessionId)}/confirm/${encodeURIComponent(confirmId)}`, { signal })
  return confirmationResult(result, sessionId, confirmId, true)
}

export async function getChatProgress(
  sessionId: string,
  signal?: AbortSignal,
): Promise<{ active: boolean; percent: number; stage: string }> {
  return request(`/api/chat/sessions/${sessionId}/progress`, { signal })
}

export async function cancelChat(sessionId: string, requestId: string, signal: AbortSignal): Promise<ChatTurnStatus> {
  return request(`/api/chat/sessions/${sessionId}/cancel?request_id=${encodeURIComponent(requestId)}`, {
    method: 'POST', signal,
  })
}

export async function getChatTurn(sessionId: string, requestId: string, signal: AbortSignal): Promise<ChatTurnStatus> {
  return request(`/api/chat/sessions/${sessionId}/requests/${encodeURIComponent(requestId)}`, { signal })
}

export async function deleteChatSession(sessionId: string): Promise<void> {
  await request<void>(`/api/chat/sessions/${sessionId}`, { method: 'DELETE' })
}
