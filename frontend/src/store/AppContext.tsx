import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import * as api from '../api/backend'
import * as banksApi from '../api/banks'
import { getSessionGeneration } from '../api/session'
import type {
  AssembleRecord,
  ChatConfirm,
  ChatMessage,
  ChatMode,
  Difficulty,
  ExamWindow,
  FavoriteGroup,
  KbDocument,
  KnowledgeBase,
  OriginalShortageChoice,
  PaperModule,
  Question,
  QuestionRevision,
  QuestionType,
  StudySpace,
  TeacherProfile,
} from '../types'
import type { ChapterDelivery } from '../types/chapter'
import { orderQuestionsByModules } from '../lib/order'
import { batchReceipt, taskBatchIds } from '../lib/chatBatches'
import { validateDraftAttachments } from '../lib/chatAttachments'
import type { DraftAttachment } from '../lib/chatAttachments'
import { CHAT_MODE_LABELS, isGenerationMode } from '../types'

import { useAuth } from './AuthContext'
import { useToast } from './ToastContext'
import type { ToastMessage, ToastVariant } from './ToastContext'
import type { AuthRole, AuthUser } from '../api/auth'
import { useQuestionPreview } from './useQuestionPreview'
import type { PreviewClearTarget } from './useQuestionPreview'

const isChatMode = (value: unknown): value is ChatMode =>
  typeof value === 'string' && Object.prototype.hasOwnProperty.call(CHAT_MODE_LABELS, value)
const QUESTION_DELETE_BATCH_SIZE = 200
function documentDraftKey(bankId: string, documentId: string) {
  return JSON.stringify([bankId, documentId])
}

function sessionDraftKey(sessionId: string) {
  return `session:${sessionId}`
}

interface ChatTurn {
  requestId: string
  sessionId: string
  bankId: string
  docId: string
  revision?: boolean
}

function chatBinding(detail: api.BackendChatDetail, fallback?: { bankId: string; docId: string }) {
  const bankId = detail.bank_id === undefined ? fallback?.bankId : detail.bank_id
  const docId = detail.document_id === undefined ? fallback?.docId : detail.document_id
  return bankId && docId ? { bankId, docId } : { bankId: '', docId: '' }
}

function mapChatHistory(detail: api.BackendChatDetail): ChatMessage[] {
  return detail.messages.map((message, index) => ({
    id: message.id || `m-his-${index}`,
    role: message.role,
    batch_id: message.batch_id,
    mode: message.mode,
    data_receipt: message.data_receipt,
    text: message.text,
    attachments: message.attachments,
    original_shortage: message.original_shortage,
    chapter_delivery: message.chapter_delivery,
    revision: message.role === 'assistant' && message.revision
      ? api.mapQuestionRevision(message.revision) : undefined,
  }))
}

function getHistoryPreview(detail: api.BackendChatDetail) {
  const recent = [...detail.messages].reverse()
  return {
    batchId: recent.find(message => message.batch_id)?.batch_id ?? null,
    chapterDelivery: recent.find(message => message.batch_id || message.chapter_delivery)?.chapter_delivery,
  }
}

async function restoreHistoryBatch(
  batchIds: readonly string[],
  chapterDelivery: ChapterDelivery | null | undefined,
  isCurrent: () => boolean,
  requestSignal?: () => AbortSignal,
) {
  const unique = new Map<string, api.ApiQuestion>()
  let latest: api.LatestGenerationBatch | undefined
  for (const id of batchIds) {
    latest = await readHistoryBatch(id, id === batchIds[batchIds.length - 1] ? chapterDelivery : null, isCurrent, requestSignal)
    if (!latest || !isCurrent()) return
    for (const question of latest.questions) unique.set(question.id, question)
  }
  if (latest) return { ...latest, questions: [...unique.values()], batchIds }
}

async function readHistoryBatch(
  batchId: string,
  chapterDelivery: ChapterDelivery | null | undefined,
  isCurrent: () => boolean,
  requestSignal?: () => AbortSignal,
): Promise<api.LatestGenerationBatch | undefined> {
  if (!isCurrent()) return
  if (chapterDelivery) {
    const batch = await api.getGenerationBatch(batchId, requestSignal?.())
    if (isCurrent()) return { ...batch, chapter_delivery: batch.chapter_delivery ?? chapterDelivery }
    return
  }

  const pageSize = 100
  const questions: api.ApiQuestion[] = []
  for (let page = 1; isCurrent(); page += 1) {
    const { items, total } = await api.listQuestions(
      { batch_id: batchId, page, page_size: pageSize },
      requestSignal?.(),
    )
    if (!isCurrent()) return
    questions.push(...items)
    if (!items.length || page * pageSize >= total) return { batch_id: batchId, questions }
  }
}

async function waitForChatTurn(
  turn: ChatTurn,
  state: api.ChatTurnStatus,
  signal: AbortSignal,
): Promise<api.ChatTurnStatus> {
  while (!signal.aborted && (state.status === 'running' || !state.execution_finished)) {
    await new Promise<void>(resolve => window.setTimeout(resolve, 750))
    signal.throwIfAborted()
    state = await api.getChatTurn(turn.sessionId, turn.requestId, AbortSignal.any([signal, AbortSignal.timeout(15000)]))
  }
  return state
}

interface DraftContent {
  text: string
  textVersion: number
  attachments: DraftAttachment[]
}

interface ChatDraft extends DraftContent {
  beforeEdit?: DraftContent
}

interface ActiveChatTurn extends ChatTurn {
  snapshot?: DraftContent
  optimisticMessageId?: string
  retryOf?: string
  retryMessageId?: string
}

interface ChatFlight {
  controller: AbortController
  finished: Promise<void>
}

interface FailedChatTurn {
  requestId: string
  message: string
}

interface UnconfirmedChatTurn {
  turn: ActiveChatTurn
  saved?: api.ApiChatMessage | null
}

function chatRequestStorageKey(userId: string, sessionId: string) {
  return `mathcraft:chat-request:${userId}:${sessionId}`
}

function storeChatRequest(userId: string | undefined, sessionId: string, pending?: UnconfirmedChatTurn) {
  if (!userId) return
  try {
    const key = chatRequestStorageKey(userId, sessionId)
    if (!pending) {
      sessionStorage.removeItem(key)
      return
    }
    const { requestId, retryMessageId } = pending.turn
    sessionStorage.setItem(key, JSON.stringify({ requestId, retryMessageId, savedId: pending.saved?.id }))
  } catch {
    // The active tab still retains the request if browser storage is unavailable.
  }
}

function loadChatRequest(
  userId: string | undefined, session: Pick<ChatSessionSummary, 'id' | 'bankId' | 'docId'>, detail: api.BackendChatDetail,
): UnconfirmedChatTurn | undefined {
  if (!userId) return
  try {
    const record = sessionStorage.getItem(chatRequestStorageKey(userId, session.id))
    if (!record) return
    const entry: unknown = JSON.parse(record)
    if (!entry || typeof entry !== 'object' || !('requestId' in entry)
      || typeof entry.requestId !== 'string' || !entry.requestId) return
    const { requestId } = entry
    return {
      turn: {
        requestId, sessionId: session.id, bankId: session.bankId, docId: session.docId,
        retryMessageId: 'retryMessageId' in entry && typeof entry.retryMessageId === 'string'
          ? entry.retryMessageId : undefined,
      },
      saved: 'savedId' in entry ? detail.messages.find(message => message.role === 'user' && message.id === entry.savedId) : undefined,
    }
  } catch {
    return undefined
  }
}

function getChatStatusOutcome(state: api.ChatTurnStatus, fallback: string) {
  const { result } = state
  const saved = state.user_message ?? result?.user_message
  let failure = state.error?.message ?? result?.error?.message
  if (!failure && (!result || state.status !== 'done')) {
    failure = state.status === 'canceled' ? '已暂停本次生成。' : fallback
  }
  return { result, saved, failure }
}

function isChatRequestMissing(error: unknown) {
  return error instanceof api.ApiError && error.status === 404 && error.code === 'CHAT_REQUEST_NOT_FOUND'
}

function isAmbiguousChatSend(error: unknown) {
  return !(error instanceof api.ApiError) || error.status === 0
    || error.status === 408 || error.status === 409 || error.status >= 500
}

async function readChatTurnStatus(turn: ChatTurn, signal: AbortSignal, cancelIfMissing = false) {
  try {
    return await api.getChatTurn(turn.sessionId, turn.requestId, signal)
  } catch (error: unknown) {
    if (!cancelIfMissing || !isChatRequestMissing(error)) throw error
    signal.throwIfAborted()
    return api.cancelChat(turn.sessionId, turn.requestId, signal)
  }
}

const EMPTY_CHAT_DRAFT: ChatDraft = { text: '', textVersion: 0, attachments: [] }
const CHAT_SEND_TIMEOUT = 120_000
const CHAT_STATUS_TIMEOUT = 15_000
const CHAT_STATUS_INTERVAL = 750

export type TabKey = 'generate' | 'preview' | 'bank' | 'records' | 'fav' | 'space' | 'me'

/** 历史会话侧边栏列表项（来自后端，按账号隔离） */
export interface ChatSessionSummary {
  id: string
  title: string
  bankId: string
  docId: string
  mode: ChatMode
  documentName?: string | null
  lastMessageAt: string | null
}

function buildProfile(user: AuthUser | null): TeacherProfile {
  return {
    name: user?.displayName ?? '',
    avatar: user?.avatarUrl ?? '',
    gender: user?.gender === '男' || user?.gender === '女' ? user.gender : '',
    phone: user?.phone ?? '',
    email: user?.email ?? '',
    teacherId: user?.username ?? '',
    school: user?.school ?? '',
    identity: user?.identity ?? '',
  }
}

function profileFromApi(user: api.ApiUser, token: string): TeacherProfile {
  const mapped = api.mapAuthUser(user, token)
  return buildProfile(mapped)
}

interface AppState {
  activeTab: TabKey
  setActiveTab: (t: TabKey) => void
  navCollapsed: boolean
  toggleNav: () => void
  historyCollapsed: boolean
  toggleHistory: () => void

  kbs: KnowledgeBase[]
  docs: KbDocument[]
  spaces: StudySpace[]
  selectedKbId: string
  selectedDocId: string
  sourceDocumentsStatus: 'loading' | 'error' | null
  retrySourceDocuments: () => void
  selectKb: (id: string) => void
  selectDoc: (id: string) => void
  /** 重新拉取题库列表（题库新建/加入/退出后侧边栏实时同步） */
  refreshKbs: () => Promise<void>
  /** 删除受理后立即清理选中项与缓存，阻止旧请求重新写入。 */
  invalidateDocument: (bankId: string, documentId: string) => void

  /** 个人 API 配置（脱敏）；未配置 DeepSeek Key 时出题被拦截 */
  modelSettings: api.ModelSettings | null
  refreshModelSettings: () => Promise<void>
  /** 未配置 API 时的引导弹窗 */
  apiConfigOpen: boolean
  closeApiConfigModal: () => void

  questionsClearing: boolean
  previewClearTarget: PreviewClearTarget | null
  questions: Question[]
  previewChapterDelivery?: ChapterDelivery | null
  previewBatchIds: readonly string[]
  previewLoading: boolean
  choosePreviewBatches: (batchIds: readonly string[]) => Promise<void>
  favorites: Question[]
  favGroups: FavoriteGroup[]
  addFavGroup: () => Promise<FavoriteGroup>
  renameFavGroup: (id: string, name: string) => void
  removeFavGroup: (id: string) => void
  addToFavorites: (q: Question, groupId: string) => void
  unfavoriteQuestion: (questionId: string) => void
  setFavoriteGroup: (questionId: string, groupId: string) => void
  profile: TeacherProfile
  updateProfile: (patch: Partial<TeacherProfile>) => Promise<void>

  selectedIds: string[]
  toggleSelect: (id: string) => void
  selectAll: (ids: string[]) => void
  clearSelection: () => void
  typeFilter: QuestionType | 'all'
  setTypeFilter: (t: QuestionType | 'all') => void
  diffFilter: Difficulty | 'all'
  setDiffFilter: (d: Difficulty | 'all') => void
  updateQuestion: (q: Question) => Promise<boolean>
  deleteQuestion: (id: string) => Promise<void>
  toggleStar: (id: string) => Promise<void>

  records: AssembleRecord[]
  publishPaper: (
    modules: PaperModule[],
    spaceIds: string[],
    saveRecord: boolean,
    name?: string,
    published?: boolean,
    questions?: Question[],
    examWindow?: ExamWindow | null,
    allowReview?: boolean,
    allowRetake?: boolean,
  ) => Promise<boolean>
  /** 一键清空（题目预览）：只清空题目内容与勾选，不影响对话记录和当前会话 */
  clearQuestions: (target: PreviewClearTarget | null) => Promise<void>
  deleteSelected: (target: PreviewClearTarget, ids: readonly string[]) => Promise<void>
  uploadDocument: (file: File) => Promise<void>
  deleteRecord: (id: string, opts?: { withPaper?: boolean }) => Promise<boolean>
  deleteRecords: (ids: string[]) => Promise<boolean>
  deleteRecordQuestions: (recordId: string, ids: string[]) => Promise<boolean>
  setRecordClosed: (id: string, closed: boolean) => Promise<boolean>
  refreshRecord: (id: string) => Promise<void>
  publishRecords: (ids: string[]) => void
  role: AuthRole | null
  createSpace: (name: string, capacity: number) => Promise<StudySpace>
  updateRecord: (record: AssembleRecord) => void
  joinSpaceByCode: (code: string) => Promise<StudySpace | null>
  leaveSpace: (id: string) => void
  dissolveSpace: (id: string) => void
  removeSpaceMember: (spaceId: string, name: string) => void
  renameSpace: (spaceId: string, newName: string) => void
  markRecordAnswered: (recordId: string, answered: boolean) => void
  openPaperId: string | null
  requestOpenPaper: (recordId: string) => void
  clearOpenPaper: () => void

  /** 催交：学生未读角标、通知列表、清除红点 */
  urgeUnread: number
  urgeItems: api.ApiUrge[]
  clearUrgeBadge: () => void
  /** 单条催交标记已读（点击立即查看时消除该条红点） */
  markUrgeRead: (urgeId: string) => void
  /** 删除单条催交通知 */
  deleteUrge: (urgeId: string) => void

  /** 题库通知：文档入库完成/失败，全员可见，红点 + 列表 */
  bankNotifUnread: number
  bankNotifItems: api.ApiNotification[]
  clearBankNotifs: () => void
  /** 删除单条题库通知 */
  deleteBankNotif: (id: string) => void
  /** 通知「立即查看」：跳转到学习空间中该试卷的作答标签页 */
  pendingSpacePaper: { spaceId: string; paperId: string } | null
  requestOpenSpacePaper: (spaceId: string, paperId: string) => void
  clearPendingSpacePaper: () => void

  messages: ChatMessage[]
  botThinking: boolean
  /** 历史会话消息加载中：切换会话时为真，期间不渲染欢迎态避免布局弹跳 */
  sessionLoading: boolean
  inputDraft: string
  setInputDraft: (v: string) => void
  /** 历史会话列表（当前账号，后端持久化） */
  sessions: ChatSessionSummary[]
  /** 当前激活的会话 id；null 表示新对话（欢迎态） */
  activeSessionId: string | null
  questionRevision: QuestionRevision | null
  revisionBusy: boolean
  openQuestionRevision: (questionId: string) => Promise<void>
  resolveQuestionRevision: (action: 'save' | 'discard', expected: QuestionRevision) => Promise<void>
  /** 打开历史会话：恢复题库文档选择与消息，可继续对话 */
  openSession: (session: ChatSessionSummary) => Promise<void>
  /** 新建对话：清空当前对话视图回到欢迎态（不改历史记录） */
  startNewChat: () => void
  /** 删除一条历史会话（同步后端）；若删除的是当前会话则回到欢迎态 */
  removeSession: (sessionId: string) => Promise<void>
  /** 分段控制器当前模式：用户显式选择，优先级最高 */
  mode: ChatMode
  setMode: (m: ChatMode) => void
  /** 后端已确认生效的会话模式 */
  sessionMode: ChatMode
  /** 最近一次意图识别建议的模式（仅提示，不自动切换） */
  modeSuggested: ChatMode | null
  modeSuggestionId: string | null
  /** 数据管理高危操作待确认载荷 */
  pendingConfirm: ChatConfirm | null
  confirmBusy: boolean
  confirmError: api.ChatTurnError | null
  confirmReceiptUnconfirmed: boolean
  confirmOperation: (accepted: boolean) => Promise<void>
  recoverConfirmation: () => Promise<void>
  chatAttachments: DraftAttachment[]
  addChatAttachments: (files: File[]) => void
  removeChatAttachment: (id: string) => void
  sendChat: (text: string, attachments?: DraftAttachment[], opts?: {
    switchOnly?: boolean
    mode?: ChatMode
    consumeDraft?: boolean
    modeSuggestionId?: string
  }) => Promise<void>
  failedChatTurns: ReadonlyMap<string, FailedChatTurn> | undefined
  chatStatusUnconfirmed: boolean
  checkingChatStatus: boolean
  checkChatStatus: () => void
  /** 中止当前对话请求（服务端仍会跑完，前端不再等结果） */
  pauseChat: () => void
  chatPauseStatus: 'pending' | 'failed' | null
  /** 回退到这条消息重新发送 */
  pendingOriginalShortageMessageId: string | null
  confirmChatShortage: (messageId: string, choice: OriginalShortageChoice) => void
  retryChat: (messageId: string) => void
  /** 把这条消息放回输入框继续编辑 */
  editChat: (messageId: string) => void
  /** 对话生成的实时阶段，等待时显示 */
  chatProgress: { percent: number; stage: string } | null
  /** 本次对话开始时间，用于显示已等待时长 */
  chatStartedAt: number | null

  toast: ToastMessage | null
  showToast: (text: string, variant?: ToastVariant) => void
  dismissToast: () => void
}

const AppContext = createContext<AppState | null>(null)

export function AppProvider({ children }: { children: ReactNode }) {
  const user = useAuth().user
  const userId = user?.userId
  const { toast, showToast: showSharedToast, dismissToast } = useToast()
  const [activeTab, setActiveTabState] = useState<TabKey>('generate')
  const activeTabRef = useRef<TabKey>('generate')
  const [navCollapsed, setNavCollapsed] = useState(false)
  const [historyCollapsed, setHistoryCollapsed] = useState(false)

  const [kbs, setKbs] = useState<KnowledgeBase[]>([])
  const [docs, setDocs] = useState<KbDocument[]>([])
  const [spaces, setSpaces] = useState<StudySpace[]>([])
  const [selectedKbId, setSelectedKbId] = useState('')
  const [selectedDocId, setSelectedDocId] = useState('')
  const [sourceDocumentsLoad, setSourceDocumentsLoad] = useState<{
    bankId: string
    status: 'loading' | 'error'
  } | null>(null)

  const {
    questions, previewChapterDelivery, previewBatchIds, previewLoading, previewRef, previewClearTarget,
    previewVersionRef, publishPreview, replacePreview,
    invalidatePreview, setQuestions, selectedIds, setSelectedIds, applyDeletedQuestions, refreshPreviewTarget,
  } = useQuestionPreview()
  const [favorites, setFavorites] = useState<Question[]>([])
  const [favGroups, setFavGroups] = useState<FavoriteGroup[]>([])
  const [profile, setProfile] = useState<TeacherProfile>(() => buildProfile(user))
  const [typeFilter, setTypeFilter] = useState<QuestionType | 'all'>('all')
  const [diffFilter, setDiffFilter] = useState<Difficulty | 'all'>('all')

  const [records, setRecords] = useState<AssembleRecord[]>([])
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [pendingOriginalShortageMessageId, setPendingOriginalShortageMessageId] = useState<string | null>(null)
  const restoreChatHistory = useCallback((detail: api.BackendChatDetail) => {
    setMessages(mapChatHistory(detail))
    setPendingOriginalShortageMessageId(detail.pending_original_shortage_message_id ?? null)
  }, [])
  const [sessions, setSessions] = useState<ChatSessionSummary[]>([])
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null)
  const [questionRevision, setQuestionRevision] = useState<QuestionRevision | null>(null)
  const [revisionBusy, setRevisionBusy] = useState(false)
  const revisionRef = useRef<QuestionRevision | null>(null)
  const revisionOperation = useRef<AbortController | null>(null)
  const revisionSessionKey = user?.role === 'teacher' ? `mathcraft:question-revision:${user.userId}` : null
  const [sessionLoading, setSessionLoading] = useState(false)
  const sessionLoadingRef = useRef(false)
  const [questionsClearing, setQuestionsClearing] = useState(false)
  const questionDeletionFlight = useRef<{ target: PreviewClearTarget; clear: boolean; promise: Promise<void> } | null>(null)
  const sessionsRequestVersion = useRef(0)
  const [chatProgress, setChatProgress] = useState<{ percent: number; stage: string } | null>(null)
  const [chatStartedAt, setChatStartedAt] = useState<number | null>(null)
  const [retryingMessageId, setRetryingMessageId] = useState<string>()
  const [botThinking, setBotThinking] = useState(false)
  const [chatPauseStatus, setChatPauseStatus] = useState<'pending' | 'failed' | null>(null)
  const [chatDrafts, setChatDrafts] = useState(() => new Map<string, ChatDraft>())
  const draftStore = useRef(chatDrafts)
  const draftTextVersion = useRef(0)
  const [chatFailures, setChatFailures] = useState(() => new Map<string, Map<string, FailedChatTurn>>())
  const [unconfirmedChatTurns, setUnconfirmedChatTurns] = useState(() => new Map<string, UnconfirmedChatTurn>())
  const unconfirmedChatTurnsRef = useRef(unconfirmedChatTurns)
  const [checkingChatStatus, setCheckingChatStatus] = useState(false)
  const draftKey = activeSessionId
    ? sessionDraftKey(activeSessionId)
    : documentDraftKey(selectedKbId, selectedDocId)
  const { text: inputDraft, attachments: chatAttachments } = chatDrafts.get(draftKey) ?? EMPTY_CHAT_DRAFT
  const failedChatTurns = useMemo(() => {
    if (!activeSessionId) return undefined
    const failures = chatFailures.get(activeSessionId)
    const pendingId = unconfirmedChatTurns.get(activeSessionId)?.turn.retryMessageId ?? retryingMessageId
    if (!pendingId || !failures?.has(pendingId)) return failures
    const visible = new Map(failures)
    visible.delete(pendingId)
    return visible
  }, [activeSessionId, chatFailures, retryingMessageId, unconfirmedChatTurns])
  const chatStatusUnconfirmed = activeSessionId !== null && unconfirmedChatTurns.has(activeSessionId)
  const updateDraft = useCallback((key: string, update: (draft: ChatDraft) => ChatDraft) => {
    const current = draftStore.current
    const previous = current.get(key) ?? EMPTY_CHAT_DRAFT
    const next = update(previous)
    if (next === previous) return
    const drafts = new Map(current)
    if (next.text || next.attachments.length || next.beforeEdit) drafts.set(key, next)
    else drafts.delete(key)
    draftStore.current = drafts
    setChatDrafts(drafts)
  }, [])
  const moveDraft = useCallback((from: string, to: string) => {
    const current = draftStore.current
    const value = current.get(from)
    if (!value || from === to || current.has(to)) return
    const drafts = new Map(current)
    drafts.delete(from)
    drafts.set(to, value)
    draftStore.current = drafts
    setChatDrafts(drafts)
  }, [])
  const [mode, setModeState] = useState<ChatMode>('generate')
  const [sessionMode, setSessionMode] = useState<ChatMode>('generate')
  const [modeSuggested, setModeSuggested] = useState<ChatMode | null>(null)
  const [modeSuggestionId, setModeSuggestionId] = useState<string | null>(null)
  const [pendingConfirm, setPendingConfirmState] = useState<ChatConfirm | null>(null)
  const [confirmBusy, setConfirmBusy] = useState(false)
  const [confirmError, setConfirmError] = useState<api.ChatTurnError | null>(null)
  const [confirmReceiptUnconfirmed, setConfirmReceiptUnconfirmed] = useState(false)
  const [openPaperId, setOpenPaperId] = useState<string | null>(null)
  const [urgeUnread, setUrgeUnread] = useState(0)
  const [urgeItems, setUrgeItems] = useState<api.ApiUrge[]>([])
  const [bankNotifUnread, setBankNotifUnread] = useState(0)
  const [bankNotifItems, setBankNotifItems] = useState<api.ApiNotification[]>([])
  const [pendingSpacePaper, setPendingSpacePaper] = useState<{ spaceId: string; paperId: string } | null>(null)
  // 个人 API 配置：登录后读取一次；未配置 DeepSeek Key 时弹出引导并拦截出题
  const [modelSettings, setModelSettings] = useState<api.ModelSettings | null>(null)
  const [apiConfigOpen, setApiConfigOpen] = useState(false)
  const apiConfigPromptedRef = useRef(false)

  const chatSessionRef = useRef<{ id: string; bankId: string; docId: string } | null>(null)
  const chatAbortRef = useRef<AbortController | null>(null)
  const chatBusyRef = useRef(false)
  const activeChatTurn = useRef<ActiveChatTurn | null>(null)
  const pendingChatPause = useRef<ActiveChatTurn | null>(null)
  const chatFlights = useRef(new Map<string, ChatFlight>())
  const chatPauseController = useRef<AbortController | null>(null)
  const chatPauseKey = user ? `mathcraft:chat-pause:${user.userId}` : null
  const chatVersionRef = useRef(0)
  const messageIdRef = useRef(0)
  const chatEditRequest = useRef<AbortController | null>(null)
  const chatStatusRequest = useRef<AbortController | null>(null)
  const pendingConfirmRef = useRef<ChatConfirm | null>(null)
  const sessionConfirms = useRef(new Map<string, ChatConfirm>())
  const confirmRequestRef = useRef<AbortController | null>(null)
  const selectedDocRef = useRef('')
  const selectedKbRef = useRef('')
  const getDraftKey = useCallback(() => {
    const session = chatSessionRef.current
    return session ? sessionDraftKey(session.id) : documentDraftKey(selectedKbRef.current, selectedDocRef.current)
  }, [])
  const setPendingConfirm = useCallback((confirm: ChatConfirm | null) => {
    pendingConfirmRef.current = confirm
    setPendingConfirmState(confirm)
    setConfirmError(null)
    setConfirmReceiptUnconfirmed(false)
  }, [])
  const setSessionConfirm = useCallback((sessionId: string, confirm: ChatConfirm | null) => {
    if (confirm) sessionConfirms.current.set(sessionId, confirm)
    else sessionConfirms.current.delete(sessionId)
    if (chatSessionRef.current?.id === sessionId) setPendingConfirm(confirm)
  }, [setPendingConfirm])
  const chatPollRef = useRef<number | null>(null)
  const providerSession = useRef(getSessionGeneration())
  const bankRequestVersion = useRef(0)
  const documentRequestVersion = useRef(0)
  const favoritesRequestVersion = useRef(0)
  const recordsRequestVersion = useRef(0)
  const pendingDocumentSelection = useRef<{
    bankId: string
    documentId: string
    chatVersion: number
  } | null>(null)
  const mounted = useRef(true)
  const sessionIsCurrent = useCallback(
    () => mounted.current && providerSession.current === getSessionGeneration(),
    [],
  )

  const refreshModelSettings = useCallback(async () => {
    const fresh = await api.getModelSettings()
    if (!sessionIsCurrent()) return
    setModelSettings(fresh)
    const missing = !fresh.deepseek_key_configured || !fresh.mineru_token_configured
    if (missing && !apiConfigPromptedRef.current) {
      apiConfigPromptedRef.current = true
      setApiConfigOpen(true)
    }
  }, [sessionIsCurrent])
  const closeApiConfigModal = useCallback(() => setApiConfigOpen(false), [])

  useEffect(() => {
    mounted.current = true
    const flights = chatFlights.current
    return () => {
      mounted.current = false
      if (chatPollRef.current !== null) window.clearInterval(chatPollRef.current)
      chatAbortRef.current?.abort()
      revisionOperation.current?.abort()
      for (const flight of flights.values()) flight.controller.abort()
      flights.clear()
      chatEditRequest.current?.abort()
      chatStatusRequest.current?.abort()
      chatPauseController.current?.abort()
      chatPauseController.current = null
      confirmRequestRef.current?.abort()
    }
  }, [])

  const stopChatStatusCheck = useCallback(() => {
    chatStatusRequest.current?.abort()
    chatStatusRequest.current = null
    setCheckingChatStatus(false)
  }, [])

  const showToast = useCallback((text: string, variant: ToastVariant = 'info') => {
    if (!sessionIsCurrent()) return
    showSharedToast(text, variant)
  }, [sessionIsCurrent, showSharedToast])

  const setInputDraft = useCallback((text: string) => {
    if (!sessionIsCurrent() || sessionLoadingRef.current) return
    const textVersion = ++draftTextVersion.current
    updateDraft(getDraftKey(), draft => ({ ...draft, text, textVersion }))
  }, [getDraftKey, sessionIsCurrent, updateDraft])

  const addChatAttachments = useCallback((files: File[]) => {
    if (!sessionIsCurrent() || revisionRef.current || sessionLoadingRef.current || !files.length) return
    const key = getDraftKey()
    const current = draftStore.current.get(key) ?? EMPTY_CHAT_DRAFT
    const { attachments, errors } = validateDraftAttachments(current.attachments, files)
    if (attachments.length !== current.attachments.length) {
      updateDraft(key, draft => ({ ...draft, attachments }))
    }
    if (errors.length) showToast(errors.join('；'), 'error')
  }, [getDraftKey, sessionIsCurrent, showToast, updateDraft])

  const removeChatAttachment = useCallback((id: string) => {
    if (!sessionIsCurrent() || sessionLoadingRef.current) return
    updateDraft(getDraftKey(), draft => ({
      ...draft, attachments: draft.attachments.filter(attachment => attachment.id !== id),
    }))
  }, [getDraftKey, sessionIsCurrent, updateDraft])

  const setActiveTab = useCallback((tab: TabKey): boolean => {
    if (tab === activeTabRef.current) return true
    activeTabRef.current = tab
    setActiveTabState(tab)
    return true
  }, [])

  // 同步失效会话回调，防止清空、切库或切文档后的旧结果回填。
  const rememberRevision = useCallback((sessionId: string | null) => {
    if (!revisionSessionKey) return
    try {
      if (sessionId) sessionStorage.setItem(revisionSessionKey, sessionId)
      else sessionStorage.removeItem(revisionSessionKey)
    } catch (error: unknown) {
      console.warn('修题会话存储不可用', error)
    }
  }, [revisionSessionKey])

  const updateRevision = useCallback((incoming: api.ApiQuestionRevision) => {
    const current = revisionRef.current
    if (current && (incoming.version <= current.version || incoming.question.id !== current.question.id)) return
    const mapped = api.mapQuestionRevision(incoming)
    revisionRef.current = mapped
    setQuestionRevision(mapped)
  }, [])

  const revisionTurnStorage = useCallback((sessionId: string, requestId?: string | null): string | null => {
    if (!revisionSessionKey) return null
    const key = `${revisionSessionKey}:turn:${sessionId}`
    try {
      if (requestId === undefined) return sessionStorage.getItem(key)
      if (requestId === null) sessionStorage.removeItem(key)
      else sessionStorage.setItem(key, requestId)
    } catch (error: unknown) {
      console.warn('修题请求存储不可用', error)
    }
    return null
  }, [revisionSessionKey])

  const resetChat = useCallback((preservePreview = revisionRef.current !== null, clearRememberedRevision = true) => {
    if (pendingChatPause.current) return
    chatVersionRef.current += 1
    const currentPreview = previewRef.current
    if (currentPreview.loading || !preservePreview) previewVersionRef.current += 1
    if (currentPreview.loading) publishPreview({ ...currentPreview, loading: false })
    sessionLoadingRef.current = false
    pendingDocumentSelection.current = null
    if (!activeChatTurn.current) chatAbortRef.current?.abort()
    chatEditRequest.current?.abort()
    stopChatStatusCheck()
    confirmRequestRef.current?.abort()
    chatAbortRef.current = null
    activeChatTurn.current = null
    confirmRequestRef.current = null
    chatSessionRef.current = null
    revisionRef.current = null
    setQuestionRevision(null)
    if (clearRememberedRevision) rememberRevision(null)
    chatBusyRef.current = false
    if (chatPollRef.current !== null) window.clearInterval(chatPollRef.current)
    chatPollRef.current = null
    setRetryingMessageId(undefined)
    setBotThinking(false)
    setSessionLoading(false)
    setConfirmBusy(false)
    setChatProgress(null)
    setChatStartedAt(null)
    setMessages([])
    setPendingOriginalShortageMessageId(null)
    setModeState('generate')
    setSessionMode('generate')
    setModeSuggested(null)
    setModeSuggestionId(null)
    setPendingConfirm(null)
    setActiveSessionId(null)
  }, [previewRef, previewVersionRef, publishPreview, rememberRevision, setPendingConfirm, stopChatStatusCheck])

  /** 按请求版本刷新历史会话列表，失败保留已有记录。 */
  const loadSessions = useCallback(async () => {
    if (!sessionIsCurrent()) return
    const version = ++sessionsRequestVersion.current
    try {
      const rows = await api.listChatSessions()
      if (!sessionIsCurrent() || version !== sessionsRequestVersion.current) return
      setSessions(rows.map((row) => ({
        id: row.session_id,
        title: row.title,
        bankId: row.bank_id ?? '',
        docId: row.document_id ?? '',
        mode: isChatMode(row.mode) ? row.mode : 'generate',
        documentName: row.document_name,
        lastMessageAt: row.last_message_at ?? null,
      })))
    } catch (error: unknown) {
      if (sessionIsCurrent() && version === sessionsRequestVersion.current) {
        showToast(error instanceof Error ? error.message : '历史会话列表加载失败，请重试', 'error')
      }
    }
  }, [sessionIsCurrent, showToast])

  const loadFavorites = useCallback(async (isActive = sessionIsCurrent) => {
    if (!sessionIsCurrent() || !isActive()) return
    const version = ++favoritesRequestVersion.current
    const [apiFavs, apiGroups] = await Promise.all([api.listFavorites(), api.listFavoriteGroups()])
    if (!sessionIsCurrent() || !isActive() || version !== favoritesRequestVersion.current) return
    setFavorites(apiFavs.map(api.mapQuestion))
    setFavGroups(apiGroups.map((g) => ({ id: g.id, name: g.name, isDefault: g.is_default })))
  }, [sessionIsCurrent])

  useEffect(() => {
    if (questionsClearing) return
    const favoriteIds = new Set(favorites.map((question) => question.id))
    setQuestions((previous) => {
      let changed = false
      const next = previous.map((question) => {
        const starred = favoriteIds.has(question.id)
        if (question.starred === starred) return question
        changed = true
        return { ...question, starred }
      })
      return changed ? next : previous
    })
  }, [favorites, questions, questionsClearing, setQuestions])

  const loadRecords = useCallback(async (isActive = sessionIsCurrent) => {
    if (!sessionIsCurrent() || !isActive()) return
    const version = ++recordsRequestVersion.current
    const rows = await api.listPapers()
    if (!sessionIsCurrent() || !isActive() || version !== recordsRequestVersion.current) return
    const details = await Promise.all(
      rows.map(async (p) => {
        try {
          return await api.getPaperApi(p.id, p.deleted)
        } catch (error) {
          console.error('加载试卷详情失败', error)
          return p
        }
      }),
    )
    if (!sessionIsCurrent() || !isActive() || version !== recordsRequestVersion.current) return
    setRecords(details.map(api.mapPaper))
    setOpenPaperId(current => current && !rows.some(paper => paper.id === current) ? null : current)
  }, [sessionIsCurrent])

  const refreshSpaces = useCallback(async () => {
    if (!sessionIsCurrent()) return
    const rows = await api.listSpaces()
    if (!sessionIsCurrent()) return
    setSpaces(rows.map(api.mapSpace))
  }, [sessionIsCurrent])

  const applyDocumentRows = useCallback((bankId: string, rows: KbDocument[]) => {
    const pending = pendingDocumentSelection.current
    if (pending && pending.chatVersion !== chatVersionRef.current) {
      pendingDocumentSelection.current = null
    }
    const uploadedId = pending?.bankId === bankId && pending.chatVersion === chatVersionRef.current
      && rows.some(document => document.id === pending.documentId) ? pending.documentId : ''
    if (uploadedId) pendingDocumentSelection.current = null
    const nextId = uploadedId
      || (rows.some(document => document.id === selectedDocRef.current) ? selectedDocRef.current : '')
    if (selectedDocRef.current !== nextId) {
      if (!revisionRef.current && !sessionLoadingRef.current) resetChat()
      invalidatePreview(bankId, nextId)
    }
    if (nextId && !selectedDocRef.current) {
      moveDraft(documentDraftKey(bankId, ''), documentDraftKey(bankId, nextId))
    }
    selectedDocRef.current = nextId
    setDocs(rows)
    setSourceDocumentsLoad((current) => current?.bankId === bankId ? null : current)
    setSelectedDocId(nextId)
  }, [invalidatePreview, moveDraft, resetChat])

  // 全局题库与当前文档分别计数，切库不会丢弃仍有效的题库列表。
  const refreshKbs = useCallback(async () => {
    if (!sessionIsCurrent()) return
    const bankVersion = ++bankRequestVersion.current
    let version: number | undefined
    let target: string | undefined
    try {
      const bankRows = await banksApi.listKnowledgeBases()
      if (!sessionIsCurrent() || bankVersion !== bankRequestVersion.current) return
      setKbs(bankRows)
      target = selectedKbRef.current
      if (!target) return
      version = ++documentRequestVersion.current
      if (!bankRows.some(bank => bank.id === target)) {
        if (!revisionRef.current) resetChat()
        selectedDocRef.current = ''
        pendingDocumentSelection.current = null
        selectedKbRef.current = ''
        setSelectedKbId('')
        setSelectedDocId('')
        invalidatePreview('', '')
        setDocs([])
        return
      }
      const rows = await banksApi.listKnowledgeBaseDocuments(target)
      if (!sessionIsCurrent() || selectedKbRef.current !== target
        || version !== documentRequestVersion.current) return
      applyDocumentRows(target, rows)
    } catch (error: unknown) {
      if (sessionIsCurrent() && bankVersion === bankRequestVersion.current
        && (version === undefined || version === documentRequestVersion.current)
        && (target === undefined || selectedKbRef.current === target)) {
        if (target) {
          const failedBank = target
          setSourceDocumentsLoad((current) => current?.bankId === failedBank && current.status === 'loading'
            ? { bankId: failedBank, status: 'error' } : current)
        }
        showToast(error instanceof Error ? error.message : '刷新题库或文档失败，请重试', 'error')
      }
    }
  }, [applyDocumentRows, invalidatePreview, resetChat, sessionIsCurrent, showToast])

  const invalidateDocument = useCallback((bankId: string, documentId: string) => {
    if (!sessionIsCurrent() || selectedKbRef.current !== bankId) return
    documentRequestVersion.current += 1
    if (pendingDocumentSelection.current?.documentId === documentId) pendingDocumentSelection.current = null
    setDocs(current => current.filter(document => document.id !== documentId))
    if (selectedDocRef.current === documentId) {
      if (!revisionRef.current) resetChat()
      selectedDocRef.current = ''
      setSelectedDocId('')
      invalidatePreview(bankId, '')
    }
  }, [invalidatePreview, resetChat, sessionIsCurrent])

  // 催交：学生每 30 秒轮询角标与通知列表
  const loadUrges = useCallback(async () => {
    if (!sessionIsCurrent()) return
    try {
      const feed = await api.listMyUrges()
      if (!sessionIsCurrent()) return
      setUrgeUnread(feed.unread_count)
      setUrgeItems(feed.items)
    } catch {
      /* 轮询失败静默忽略 */
    }
  }, [sessionIsCurrent])

  const clearUrgeBadge = useCallback(() => {
    if (user?.role !== 'student' || !sessionIsCurrent()) return
    void api.clearUrgeBadge().then(loadUrges)
      .catch((err) => showToast(err instanceof Error ? err.message : '清除催交红点失败'))
  }, [user?.role, sessionIsCurrent, loadUrges, showToast])

  const markUrgeRead = useCallback(
    (urgeId: string) => {
      void api
        .markUrgeRead(urgeId)
        .then(loadUrges)
        .catch(() => undefined)
    },
    [loadUrges],
  )

  const deleteUrge = useCallback(
    (urgeId: string) => {
      void api
        .deleteUrge(urgeId)
        .then(() => {
          setUrgeItems((prev) => prev.filter((u) => u.id !== urgeId))
          return loadUrges()
        })
        .catch((err) => showToast(err instanceof Error ? err.message : '删除通知失败'))
    },
    [loadUrges, showToast],
  )

  useEffect(() => {
    if (user?.role !== 'student') {
      setUrgeUnread(0)
      setUrgeItems([])
      return
    }
    void loadUrges()
    const timer = window.setInterval(() => void loadUrges(), 30000)
    return () => window.clearInterval(timer)
  }, [user, loadUrges])

  // 题库通知：每 10 秒轮询未读角标与列表；出现新通知时刷新题库与文档下拉
  const knownNotifIds = useRef<Set<string>>(new Set())
  const notifFirstLoad = useRef(true)
  const loadBankNotifs = useCallback(async () => {
    if (!sessionIsCurrent()) return
    try {
      const feed = await api.listNotifications()
      if (!sessionIsCurrent()) return
      setBankNotifUnread(feed.unread_count)
      setBankNotifItems(feed.items)
      const fresh = feed.items.filter((n) => !knownNotifIds.current.has(n.id))
      if (!notifFirstLoad.current && fresh.length) {
        void refreshKbs()
      }
      notifFirstLoad.current = false
      knownNotifIds.current = new Set(feed.items.map((n) => n.id))
    } catch {
      /* 轮询失败静默忽略 */
    }
  }, [refreshKbs, sessionIsCurrent])

  const clearBankNotifs = useCallback(() => {
    if (!sessionIsCurrent()) return
    void api.markNotificationsRead().then(loadBankNotifs)
      .catch((err) => showToast(err instanceof Error ? err.message : '清除题库通知红点失败'))
  }, [sessionIsCurrent, loadBankNotifs, showToast])

  const deleteBankNotif = useCallback(
    (id: string) => {
      void api
        .deleteNotification(id)
        .then(() => {
          setBankNotifItems((prev) => prev.filter((n) => n.id !== id))
          return loadBankNotifs()
        })
        .catch((err) => showToast(err instanceof Error ? err.message : '删除通知失败'))
    },
    [loadBankNotifs, showToast],
  )

  useEffect(() => {
    if (!user) return
    void loadBankNotifs()
    const timer = window.setInterval(() => void loadBankNotifs(), 10000)
    return () => window.clearInterval(timer)
  }, [user, loadBankNotifs])

  const requestOpenSpacePaper = useCallback((spaceId: string, paperId: string) => {
    if (!setActiveTab('space')) return
    setPendingSpacePaper({ spaceId, paperId })
    // 切到学习空间页：未打开时挂载 SpaceTab 后由其消费 pending 打开作答标签
  }, [setActiveTab])

  const clearPendingSpacePaper = useCallback(() => setPendingSpacePaper(null), [])

  const switchTab = useCallback(
    (tab: TabKey) => {
      if (!setActiveTab(tab)) return
      if (tab === 'records') void loadRecords()
      if (tab === 'space') {
        void refreshSpaces()
        void loadRecords()
      }
    },
    [loadRecords, refreshSpaces, setActiveTab],
  )

  useEffect(() => {
    if (!user) return
    const version = previewVersionRef.current
    setProfile(buildProfile(user))
    banksApi.setCurrentUser(user.displayName)
    void (async () => {
      try {
        const [bankRows, latest] = await Promise.all([banksApi.listKnowledgeBases(), api.latestBatch()])
        if (!sessionIsCurrent()) return
        setKbs(bankRows)
        await Promise.all([loadFavorites(), loadRecords(), refreshSpaces(), loadSessions()])
        if (!sessionIsCurrent()) return
        if ((latest.batch_id || latest.chapter_delivery) && version === previewVersionRef.current
          && (!pendingChatPause.current || pendingChatPause.current.revision)) {
          replacePreview('', '', latest.batch_id, latest.questions.map(api.mapQuestion), {
            chapterDelivery: latest.chapter_delivery,
          })
        }
      } catch (err) {
        showToast(err instanceof Error ? err.message : '加载数据失败，请检查后端服务')
      }
    })()
  }, [previewVersionRef, user, loadFavorites, loadRecords, loadSessions, refreshSpaces, replacePreview, sessionIsCurrent, showToast])

  useEffect(() => {
    if (!user) return
    void refreshModelSettings().catch(() => undefined)
  }, [user, refreshModelSettings])

  const loadSourceDocuments = useCallback(async (bankId: string, background = false) => {
    const version = ++documentRequestVersion.current
    if (!background) setSourceDocumentsLoad(bankId ? { bankId, status: 'loading' } : null)
    if (!bankId) return
    const isCurrent = () => sessionIsCurrent() && selectedKbRef.current === bankId
      && version === documentRequestVersion.current
    try {
      const rows = await banksApi.listKnowledgeBaseDocuments(bankId)
      if (isCurrent()) applyDocumentRows(bankId, rows)
    } catch (error: unknown) {
      if (!isCurrent()) return
      if (background) {
        console.error('刷新文档来源失败', error)
        return
      }
      setSourceDocumentsLoad({ bankId, status: 'error' })
      showToast(error instanceof Error ? error.message : '加载文档失败')
    }
  }, [applyDocumentRows, sessionIsCurrent, showToast])

  const sourceDocumentsStatus = sourceDocumentsLoad?.bankId === selectedKbId ? sourceDocumentsLoad.status : null
  const processingDocuments = docs.some(doc => doc.status && !['ready', 'failed', 'deleting'].includes(doc.status))
  useEffect(() => {
    if (!selectedKbId || !processingDocuments || sourceDocumentsStatus || !sessionIsCurrent()) return
    let canceled = false
    let timer: number
    const poll = async () => {
      if (canceled || !sessionIsCurrent() || selectedKbRef.current !== selectedKbId) return
      await loadSourceDocuments(selectedKbId, true)
      if (!canceled) timer = window.setTimeout(() => void poll(), 3000)
    }
    timer = window.setTimeout(() => void poll(), 3000)
    return () => {
      canceled = true
      window.clearTimeout(timer)
    }
  }, [loadSourceDocuments, processingDocuments, selectedKbId, sessionIsCurrent, sourceDocumentsStatus])

  const retrySourceDocuments = useCallback(() => {
    if (sessionIsCurrent()) void loadSourceDocuments(selectedKbRef.current)
  }, [loadSourceDocuments, sessionIsCurrent])

  const selectKb = useCallback(
    (id: string) => {
      if (!sessionIsCurrent() || pendingChatPause.current || revisionRef.current) return
      const previousBank = selectedKbRef.current
      if (previousBank === id && !selectedDocRef.current) {
        void loadSourceDocuments(id)
        return
      }
      resetChat()
      invalidatePreview(id, '')
      if (id && !previousBank) moveDraft(documentDraftKey('', ''), documentDraftKey(id, ''))
      selectedDocRef.current = ''
      pendingDocumentSelection.current = null
      selectedKbRef.current = id
      setSelectedKbId(id)
      setSelectedDocId('')
      setDocs([])
      void loadSourceDocuments(id)
    },
    [invalidatePreview, loadSourceDocuments, moveDraft, resetChat, sessionIsCurrent],
  )

  const selectDoc = useCallback(
    (id: string) => {
      if (!sessionIsCurrent() || pendingChatPause.current || revisionRef.current) return
      const bankId = selectedKbRef.current
      const previousDoc = selectedDocRef.current
      if (id && !previousDoc) moveDraft(documentDraftKey(bankId, ''), documentDraftKey(bankId, id))
      if (previousDoc !== id) resetChat()
      selectedDocRef.current = id
      pendingDocumentSelection.current = null
      setSelectedDocId(id)
      const currentPreview = previewRef.current
      const sameScope = Boolean(id) && previousDoc === id
        && currentPreview.target.bankId === bankId && currentPreview.target.documentId === id
      const version = sameScope ? ++previewVersionRef.current : invalidatePreview(bankId, id, Boolean(id))
      if (!id) return
      if (sameScope) publishPreview({ ...currentPreview, loading: true })
      const isCurrent = () => sessionIsCurrent() && version === previewVersionRef.current
        && selectedKbRef.current === bankId && selectedDocRef.current === id && previewRef.current.loading
      void (async () => {
        try {
          const latest = await api.latestBatch(bankId || undefined, id)
          if (!isCurrent()) return
          replacePreview(bankId, id, latest.batch_id, latest.questions.map(api.mapQuestion), {
            chapterDelivery: latest.chapter_delivery,
          })
        } catch (error: unknown) {
          if (!isCurrent()) return
          publishPreview({ ...previewRef.current, loading: false })
          showToast(error instanceof Error ? error.message : '加载历史题目失败', 'error')
        }
      })()
    },
    [previewRef, previewVersionRef, invalidatePreview, moveDraft, publishPreview, replacePreview, resetChat, sessionIsCurrent, showToast],
  )

  const setMode = useCallback((next: ChatMode) => {
    const session = chatSessionRef.current
    if (!sessionIsCurrent() || revisionRef.current || sessionLoadingRef.current || pendingChatPause.current || questionDeletionFlight.current
      || chatBusyRef.current || confirmRequestRef.current || pendingConfirmRef.current || chatStatusRequest.current
      || (session && unconfirmedChatTurnsRef.current.has(session.id))) return
    if (session && (next === 'data') !== (sessionMode === 'data')) {
      moveDraft(sessionDraftKey(session.id), documentDraftKey(selectedKbRef.current, selectedDocRef.current))
      resetChat(true)
    }
    setModeState(next)
  }, [moveDraft, resetChat, sessionIsCurrent, sessionMode])

  const restoreChatMode = useCallback((detail: api.BackendChatDetail) => {
    const suggested = isChatMode(detail.pending_mode_switch) ? detail.pending_mode_switch : null
    setModeState(detail.mode)
    setSessionMode(detail.mode)
    setModeSuggested(suggested)
    setModeSuggestionId(detail.mode_suggestion_id ?? null)
  }, [])

  const choosePreviewBatches = useCallback(async (selection: readonly string[]) => {
    const session = chatSessionRef.current
    if (!session || previewRef.current.loading || sessionLoadingRef.current || chatBusyRef.current || questionDeletionFlight.current) return
    const available = messages.filter(message => message.role === 'assistant' && message.batch_id)
    const ids = [...new Set(available.flatMap(message =>
      message.batch_id && selection.includes(message.batch_id) ? [message.batch_id] : []))]
    if (!ids.length || ids.length !== selection.length) return
    const version = ++previewVersionRef.current
    const current = () => sessionIsCurrent() && chatSessionRef.current === session && version === previewVersionRef.current
    try {
      const delivery = available.find(message => message.batch_id === ids[ids.length - 1])?.chapter_delivery
      const restored = await restoreHistoryBatch(ids, delivery, current)
      if (restored && current()) {
        replacePreview(session.bankId, session.docId, restored.batch_id, restored.questions.map(api.mapQuestion), {
          batchIds: ids, chapterDelivery: restored.chapter_delivery,
        })
      }
    } catch (error: unknown) {
      if (current()) showToast(error instanceof Error ? error.message : '读取所选批次失败', 'error')
    }
  }, [messages, previewRef, previewVersionRef, replacePreview, sessionIsCurrent, showToast])

  const applyChatQuestions = useCallback((res: api.ChatMessageResult, previewVersion: number) => {
    if (previewVersion !== previewVersionRef.current) return
    const current = previewRef.current
    if (res.questions.length || (res.batch_id && res.chapter_delivery)) {
      const incoming = res.questions.map(api.mapQuestion)
      const bankId = chatSessionRef.current?.bankId ?? selectedKbRef.current
      const documentId = chatSessionRef.current?.docId ?? selectedDocRef.current
      const version = ++previewVersionRef.current
      const showIncoming = () => replacePreview(bankId, documentId, res.batch_id, incoming, {
        chapterDelivery: res.chapter_delivery,
      })
      const session = chatSessionRef.current
      const batchId = res.batch_id
      if (session && batchId && batchReceipt(res.reply)?.added != null) {
        replacePreview(bankId, documentId, batchId, [], { loading: true })
        const isCurrent = () => sessionIsCurrent() && chatSessionRef.current === session && version === previewVersionRef.current
        const restore = async () => {
          const detail = await api.getChatSession(session.id)
          const ids = taskBatchIds(detail.messages, batchId)
          if (!isCurrent()) return
          if (ids.length < 2) return showIncoming()
          const restored = await restoreHistoryBatch(ids, res.chapter_delivery, isCurrent)
          if (restored && isCurrent()) replacePreview(bankId, documentId, batchId, restored.questions.map(api.mapQuestion), {
            chapterDelivery: restored.chapter_delivery, batchIds: ids,
          })
        }
        void restore().catch((error: unknown) => {
          if (!isCurrent()) return
          showIncoming()
          showToast(`仅显示本批，读取续题历史失败：${error instanceof Error ? error.message : '请重新选择历史批次'}`, 'error')
        })
      } else {
        showIncoming()
      }
      if (incoming.length) showToast(`已生成 ${incoming.length} 道题目`)
    } else if (res.chapter_delivery) {
      publishPreview({ ...current, chapterDelivery: res.chapter_delivery })
    }
  }, [previewRef, previewVersionRef, publishPreview, replacePreview, sessionIsCurrent, showToast])

  const applyChatResult = useCallback((res: api.ChatMessageResult, previewVersion: number, appendReply = true) => {
    if (revisionRef.current) {
      if (res.revision) updateRevision(res.revision)
      if (appendReply) {
        const revision = res.revision ? api.mapQuestionRevision(res.revision) : undefined
        setMessages((prev) => [...prev, {
          id: `m-${++messageIdRef.current}`, role: 'assistant', text: res.reply, revision,
        }])
      }
      return
    }
    if (appendReply) {
      setModeState(res.mode)
      setSessionMode(res.mode)
      setModeSuggested(
        res.kind === 'mode_mismatch' && res.suggested_template
        && isChatMode(res.suggested_template) ? res.suggested_template : null,
      )
      setModeSuggestionId(res.mode_suggestion_id ?? null)
      const storedShortageId = res.slot_state.original_shortage_message_id
      setPendingOriginalShortageMessageId(!isGenerationMode(res.mode) ? null
        : res.original_shortage && res.assistant_message_id ? res.assistant_message_id
        : typeof storedShortageId === 'string' ? storedShortageId : null)
      const reply: ChatMessage = {
        id: res.assistant_message_id ?? `m-${++messageIdRef.current}`,
        role: 'assistant',
        mode: res.mode,
        text: res.reply,
        batch_id: res.batch_id,
        original_shortage: res.original_shortage,
        chapter_delivery: res.chapter_delivery,
      }
      setMessages(previous => previous.some(message => message.id === reply.id) ? previous : [...previous, reply])
    }
    applyChatQuestions(res, previewVersion)
  }, [applyChatQuestions, updateRevision])

  const acknowledgeChatMessage = useCallback((
    turn: ActiveChatTurn, saved: api.ApiChatMessage | null | undefined, visible: boolean, legacySuccess = false,
  ) => {
    if (saved || (legacySuccess && !turn.snapshot?.attachments.length)) {
      const snapshot = turn.snapshot
      if (snapshot) {
        const sentIds = new Set(snapshot.attachments.map(attachment => attachment.id))
        updateDraft(sessionDraftKey(turn.sessionId), draft => {
          const text = draft.textVersion === snapshot.textVersion ? '' : draft.text
          const attachments = draft.attachments.filter(attachment => !sentIds.has(attachment.id))
          if (!text && !attachments.length && draft.beforeEdit) return draft.beforeEdit
          return { ...draft, text, attachments }
        })
      }
    }
    if (!saved || !visible) return
    const { id, role, text, attachments } = saved
    setMessages(previous => {
      if (previous.some(message => message.id === id)) {
        return turn.optimisticMessageId
          ? previous.filter(message => message.id !== turn.optimisticMessageId)
          : previous
      }
      const userMessage: ChatMessage = { id, role, text, attachments }
      if (!turn.optimisticMessageId) return [...previous, userMessage]
      return previous.some(message => message.id === turn.optimisticMessageId)
        ? previous.map(message => message.id === turn.optimisticMessageId ? userMessage : message)
        : [...previous, userMessage]
    })
  }, [updateDraft])

  const setChatTurnFailure = useCallback((
    sessionId: string, messageId: string, failure: FailedChatTurn | null,
  ) => {
    setChatFailures(current => {
      if (!failure && !current.get(sessionId)?.has(messageId)) return current
      const next = new Map(current)
      const failures = new Map(current.get(sessionId))
      if (failure) failures.set(messageId, failure)
      else failures.delete(messageId)
      if (failures.size) next.set(sessionId, failures)
      else next.delete(sessionId)
      return next
    })
  }, [])

  const restoreChatTurnFailures = useCallback((sessionId: string, detail: api.BackendChatDetail) => {
    if (!detail.retryable_requests) return
    const userIds = new Set(detail.messages.filter(message => message.role === 'user').map(message => message.id))
    const failures = new Map<string, FailedChatTurn>()
    for (const { user_message_id, request_id, message } of detail.retryable_requests) {
      if (userIds.has(user_message_id) && request_id) {
        failures.set(user_message_id, { requestId: request_id, message })
      }
    }
    setChatFailures(current => {
      const next = new Map(current)
      if (failures.size) next.set(sessionId, failures)
      else next.delete(sessionId)
      return next
    })
  }, [])

  const setUnconfirmedChatTurn = useCallback((sessionId: string, pending?: UnconfirmedChatTurn) => {
    const next = new Map(unconfirmedChatTurnsRef.current)
    if (pending) next.set(sessionId, pending)
    else next.delete(sessionId)
    unconfirmedChatTurnsRef.current = next
    setUnconfirmedChatTurns(next)
    storeChatRequest(userId, sessionId, pending)
  }, [userId])

  const applyChatOutcome = useCallback((
    turn: ActiveChatTurn,
    saved: api.ApiChatMessage | null | undefined,
    result: api.ChatMessageResult | null,
    failure: string | undefined,
    visible: boolean,
    previewVersion: number,
  ) => {
    acknowledgeChatMessage(turn, saved, visible, Boolean(result && !failure))
    if (failure) {
      if (saved) {
        setChatTurnFailure(turn.sessionId, saved.id, { requestId: turn.requestId, message: failure })
      } else if (visible) {
        setMessages(previous => previous.filter(message => message.id !== turn.optimisticMessageId))
        showToast(failure, 'error')
      }
    } else if (result) {
      if (turn.retryMessageId) setChatTurnFailure(turn.sessionId, turn.retryMessageId, null)
      setSessionConfirm(turn.sessionId, result.confirm ?? null)
      if (visible) applyChatResult(result, previewVersion)
    }
  }, [acknowledgeChatMessage, applyChatResult, setChatTurnFailure, setSessionConfirm, showToast])

  const clearChatBinding = useCallback((sessionId: string) => {
    chatSessionRef.current = { id: sessionId, bankId: '', docId: '' }
    documentRequestVersion.current += 1
    pendingDocumentSelection.current = null
    selectedKbRef.current = ''
    selectedDocRef.current = ''
    setSelectedKbId('')
    setSelectedDocId('')
    setSourceDocumentsLoad(null)
    setDocs([])
    replacePreview('', '', null, [])
  }, [replacePreview])

  const recoverCompletedChatTurn = useCallback(async (
    turn: ActiveChatTurn,
    saved: api.ApiChatMessage | null | undefined,
    result: api.ChatMessageResult,
    previewVersion: number,
    requestSignal: () => AbortSignal,
    isVisible: () => boolean,
  ) => {
    const { sessionId } = turn
    const detail = await api.getChatSession(sessionId, requestSignal())
    if (!isVisible()) return

    const { batchId, chapterDelivery } = getHistoryPreview(detail)
    const previewIsCurrent = () => isVisible() && previewVersion === previewVersionRef.current
    const { bankId, docId } = chatBinding(detail, turn)
    const detached = !bankId && Boolean(turn.bankId) && detail.mode !== 'data'
    if (detached) clearChatBinding(sessionId)
    const batchDelivery = chapterDelivery ?? (batchId === result.batch_id ? result.chapter_delivery : undefined)
    const restored = batchId && (batchDelivery
      || (batchId !== result.batch_id && batchId !== previewRef.current.target.batchId))
      ? await restoreHistoryBatch(taskBatchIds(detail.messages, batchId), batchDelivery, previewIsCurrent, requestSignal)
      : undefined
    if (!isVisible()) return

    acknowledgeChatMessage(turn, saved, false, true)
    restoreChatHistory(detail)
    restoreChatMode(detail)
    setSessions(current => current.map(item => item.id === sessionId ? { ...item, bankId, docId, documentName: bankId ? item.documentName : null, mode: detail.mode } : item))
    setSessionConfirm(sessionId, detail.pending_confirmation === undefined
      ? sessionConfirms.current.get(sessionId) ?? null : detail.pending_confirmation)
    if (detail.retryable_requests !== undefined) {
      restoreChatTurnFailures(sessionId, detail)
    } else if (turn.retryMessageId) {
      setChatTurnFailure(sessionId, turn.retryMessageId, null)
    }
    if (previewVersion !== previewVersionRef.current) return
    if (restored) {
      replacePreview(bankId, docId, restored.batch_id, restored.questions.map(api.mapQuestion), {
        chapterDelivery: restored.chapter_delivery, batchIds: restored.batchIds,
      })
    } else if (batchId && result.batch_id === batchId) {
      applyChatQuestions({ ...result, chapter_delivery: chapterDelivery ?? result.chapter_delivery }, previewVersion)
    } else if (batchId || chapterDelivery) {
      publishPreview({ ...previewRef.current, chapterDelivery })
    }
  }, [previewRef, previewVersionRef, clearChatBinding, acknowledgeChatMessage, applyChatQuestions, publishPreview, replacePreview, restoreChatHistory, restoreChatMode, restoreChatTurnFailures,
    setChatTurnFailure, setSessionConfirm])

  const recoverRevisionTurn = useCallback(async (turn: ActiveChatTurn) => {
    const controller = new AbortController()
    chatAbortRef.current = controller
    activeChatTurn.current = turn
    chatBusyRef.current = true
    setBotThinking(true)
    setChatStartedAt(Date.now())
    const isActive = () => sessionIsCurrent() && !controller.signal.aborted && chatAbortRef.current === controller
    const signal = () => AbortSignal.any([controller.signal, AbortSignal.timeout(15000)])
    let resolved = false
    try {
      const first = await api.getChatTurn(turn.sessionId, turn.requestId, signal())
      const state = await waitForChatTurn(turn, first, controller.signal)
      if (!isActive()) return
      resolved = true
      revisionTurnStorage(turn.sessionId, null)
      acknowledgeChatMessage(turn, state.user_message ?? state.result?.user_message, true, Boolean(state.result))
      if (state.result) applyChatResult(state.result, previewVersionRef.current, false)
      const detail = await api.getChatSession(turn.sessionId, signal())
      if (!isActive()) return
      if (detail.revision) updateRevision(detail.revision)
      setMessages(mapChatHistory(detail))
      if (!state.result) showToast('本轮修题已结束，请重新发送修改要求')
      void loadSessions()
    } catch (error: unknown) {
      if (!isActive()) return
      if (!resolved && error instanceof api.ApiError && error.status === 404 && error.code === 'CHAT_REQUEST_NOT_FOUND') {
        resolved = true
        revisionTurnStorage(turn.sessionId, null)
        showToast('未找到本轮修题请求，请重新发送修改要求', 'error')
      } else if (resolved) {
        showToast('本轮修题已结束，请重新打开会话刷新记录', 'error')
      } else {
        showToast('暂时无法确认本轮修题结果。再次点击发送或重新打开会话可继续查询原请求。', 'error')
      }
    } finally {
      if (isActive()) {
        chatAbortRef.current = null
        if (resolved) activeChatTurn.current = null
        chatBusyRef.current = false
        setBotThinking(false)
        setChatStartedAt(null)
      }
    }
  }, [previewVersionRef, acknowledgeChatMessage, applyChatResult, loadSessions, revisionTurnStorage, sessionIsCurrent, showToast, updateRevision])

  const runChat = useCallback(async (
    text: string,
    attachments: DraftAttachment[],
    opts?: { switchOnly?: boolean; mode?: ChatMode; retryOf?: string; messageId?: string; consumeDraft?: boolean
      originalShortageConfirmation?: api.OriginalShortageConfirmation; modeSuggestionId?: string },
  ) => {
    const revision = revisionRef.current
    const sessionAtSend = chatSessionRef.current
    const originalShortageConfirmation = opts?.originalShortageConfirmation
    if ((!text.trim() && !attachments.length && !opts?.retryOf
      && !originalShortageConfirmation)
      || sessionLoadingRef.current
      || pendingChatPause.current || questionDeletionFlight.current
      || chatBusyRef.current || revisionOperation.current || confirmRequestRef.current
      || pendingConfirmRef.current || !sessionIsCurrent()) return
    if (revision) {
      if (!sessionAtSend || !text.trim() || attachments.length || opts) return
      const pendingTurn = activeChatTurn.current
      if (pendingTurn?.sessionId === sessionAtSend.id) {
        await recoverRevisionTurn(pendingTurn)
        return
      }
      const requestId = revisionTurnStorage(sessionAtSend.id)
      if (requestId) {
        await recoverRevisionTurn({
          requestId, sessionId: sessionAtSend.id, bankId: sessionAtSend.bankId, docId: sessionAtSend.docId, revision: true,
        })
        return
      }
    }
    if (sessionAtSend && unconfirmedChatTurnsRef.current.has(sessionAtSend.id)) return
    const sendMode = opts?.mode ?? mode
    const dataMode = sendMode === 'data'
    const changesDataMode = !opts?.switchOnly && Boolean(sessionAtSend) && dataMode !== (sessionMode === 'data')
    const hasDocument = Boolean(selectedDocId && selectedKbId)
    const sourceBank = hasDocument ? selectedKbId : ''
    const reuseSession = sessionAtSend && !changesDataMode
      && sessionAtSend.bankId === sourceBank && sessionAtSend.docId === selectedDocId
    const hasHistory = sessionAtSend && messages.some(message => message.role === 'user' && message.attachments?.length)
    if (!revision && opts?.switchOnly && !dataMode && sessionAtSend && !hasHistory
      && (!sessionAtSend.bankId || !sessionAtSend.docId)) {
      showToast('当前数据会话未绑定文档，无法自动继续刚才的请求。原消息与模式建议已保留；请选择文档后，在新会话重新发送该请求。')
      return
    }
    if (!revision && !opts?.switchOnly
      && (selectedKbRef.current !== selectedKbId || selectedDocRef.current !== selectedDocId)) return
    if (!revision && !opts?.switchOnly && !dataMode && !hasDocument
      && !attachments.length && !(reuseSession && hasHistory)) {
      showToast('请先选择文档或添加附件，再出题或答疑')
      return
    }
    if (opts?.switchOnly && (!sessionAtSend || chatStatusRequest.current)) return
    if (originalShortageConfirmation && (!sessionAtSend
      || originalShortageConfirmation.message_id !== pendingOriginalShortageMessageId)) return
    if (modelSettings && !modelSettings.deepseek_key_configured) {
      apiConfigPromptedRef.current = true
      setApiConfigOpen(true)
      return
    }

    const sourceDraftKey = getDraftKey()
    const draft = draftStore.current.get(sourceDraftKey) ?? EMPTY_CHAT_DRAFT
    const snapshot = !opts?.switchOnly && !opts?.retryOf && opts?.consumeDraft !== false
      ? { text, textVersion: draft.text === text ? draft.textVersion : -1, attachments: [...attachments] }
      : undefined
    const files = attachments.map(attachment => attachment.file)
    const version = chatVersionRef.current
    const currentPreview = previewRef.current
    const { bankId: previewBankId, documentId: previewDocId } = currentPreview.target
    const questionContext = !revision && !dataMode && (hasDocument || reuseSession)
      && previewBankId === sourceBank && previewDocId === selectedDocId
      ? currentPreview.questions : []
    const previewVersion = revision || currentPreview.loading
      ? previewVersionRef.current : ++previewVersionRef.current
    const controller = new AbortController()
    chatBusyRef.current = true
    chatAbortRef.current = controller
    const isCurrent = () => sessionIsCurrent() && !controller.signal.aborted
    const isVisible = () => isCurrent() && version === chatVersionRef.current
      && chatAbortRef.current === controller
    let poll: number | undefined
    let turn: ActiveChatTurn | undefined
    let finish: (() => void) | undefined
    const optimisticMessageId = !opts?.retryOf && !files.length && !originalShortageConfirmation
      ? `m-${++messageIdRef.current}` : undefined
    if (optimisticMessageId) {
      setMessages(previous => [...(changesDataMode ? [] : previous), { id: optimisticMessageId, role: 'user', text }])
    }
    setChatProgress(null)
    setChatStartedAt(Date.now())
    setBotThinking(true)

    try {
      let session = sessionAtSend
      if (!session || (!revision && (changesDataMode
        || (!opts?.switchOnly && !dataMode && !reuseSession)))) {
        const created = await api.createChatSession(dataMode ? { mode: 'data' }
          : !hasDocument ? { mode: sendMode, source: 'attachment' }
          : { bank_id: selectedKbId, document_id: selectedDocId, mode: sendMode }, controller.signal)
        if (!isVisible()) return
        session = { id: created.session_id, bankId: created.bank_id ?? '', docId: created.document_id ?? '' }
        chatSessionRef.current = session
        if (!dataMode && !hasDocument) clearChatBinding(session.id)
        setSessionMode(sendMode)
        setModeState(sendMode)
        moveDraft(sourceDraftKey, sessionDraftKey(session.id))
        setActiveSessionId(session.id)
        void loadSessions()
      }
      const { id: sessionId, bankId, docId } = session
      const requestId = crypto.randomUUID()
      const sending: ActiveChatTurn = {
        requestId, sessionId, bankId, docId, snapshot, optimisticMessageId, revision: Boolean(revision),
        retryOf: opts?.retryOf, retryMessageId: opts?.messageId,
      }
      turn = sending
      activeChatTurn.current = sending
      setRetryingMessageId(sending.retryMessageId)
      if (revision) revisionTurnStorage(sessionId, requestId)
      else storeChatRequest(userId, sessionId, { turn: sending })
      const finished = new Promise<void>(resolve => { finish = resolve })
      chatFlights.current.set(sessionId, { controller, finished })
      poll = window.setInterval(() => {
        if (!isVisible()) return
        void api.getChatProgress(sessionId, controller.signal).then((progress) => {
          if (isVisible() && progress.active) {
            setChatProgress({ percent: progress.percent, stage: progress.stage })
          }
        }).catch((error: unknown) => {
          if (isVisible()) showToast(error instanceof Error ? error.message : '读取出题进度失败')
        })
      }, 1500)
      chatPollRef.current = poll

      let saved: api.ApiChatMessage | null | undefined
      let failure: string | undefined
      let result: api.ChatMessageResult | null
      try {
        result = await api.sendChatMessage(
          sessionId, revision ? text.trim() : text, questionContext,
          AbortSignal.any([controller.signal, AbortSignal.timeout(CHAT_SEND_TIMEOUT)]),
          files, sendMode, opts?.switchOnly ?? false, requestId,
          { retryOf: opts?.retryOf, revisionVersion: revision?.version,
            originalShortageConfirmation, modeSuggestionId: opts?.modeSuggestionId },
        )
        saved = result.user_message
        failure = result.error?.message
        if (revision) revisionTurnStorage(sessionId, null)
      } catch (error: unknown) {
        if (!isCurrent()) return
        if (revision) {
          const rejected = error instanceof api.ApiError && error.status >= 400 && error.status < 500 && error.status !== 408
          if (!rejected) {
            if (poll !== undefined) window.clearInterval(poll)
            chatPollRef.current = null
            controller.abort()
            setChatProgress(null)
            await recoverRevisionTurn(sending)
            return
          }
          revisionTurnStorage(sessionId, null)
          if (error.status === 409) {
            try {
              const detail = await api.getChatSession(sessionId, controller.signal)
              if (isVisible() && detail.revision) updateRevision(detail.revision)
            } catch (refreshError: unknown) {
              if (isVisible()) showToast(refreshError instanceof Error ? refreshError.message : '刷新修题草稿失败', 'error')
            }
          }
          throw error
        }
        if (error instanceof api.ApiError && ([401, 403, 404].includes(error.status)
          || error.code === 'CHAT_MODE_SUGGESTION_STALE'
          || error.code === 'CHAT_ORIGINAL_SHORTAGE_STALE' || error.code === 'CHAT_ORIGINAL_SHORTAGE_REQUIRED')) throw error
        const ambiguous = isAmbiguousChatSend(error)
        const readStatus = (cancelIfMissing = false) => readChatTurnStatus(sending, AbortSignal.any([
          controller.signal, AbortSignal.timeout(CHAT_STATUS_TIMEOUT),
        ]), cancelIfMissing)
        let state
        try {
          state = await readStatus(ambiguous)
          while (isCurrent()) {
            const confirmed = state.user_message ?? state.result?.user_message
            if (confirmed && !saved) {
              saved = confirmed
              acknowledgeChatMessage(sending, saved, isVisible())
            }
            if (state.status !== 'running' && state.execution_finished) break
            await new Promise<void>(resolve => window.setTimeout(resolve, CHAT_STATUS_INTERVAL))
            if (!isCurrent()) return
            state = await readStatus()
          }
          if (state.status === 'done' && !state.result) {
            setUnconfirmedChatTurn(sessionId, { turn: sending, saved })
            return
          }
        } catch (statusError: unknown) {
          if (!isCurrent()) return
          const needsConfirmation = saved || ambiguous
            || (!isChatRequestMissing(statusError) && (files.length || opts?.retryOf))
          if (!needsConfirmation) throw error
          setUnconfirmedChatTurn(sessionId, { turn: sending, saved })
          return
        }
        const outcome = getChatStatusOutcome(state, error instanceof Error ? error.message : '本轮处理已结束，请重试。')
        result = outcome.result
        saved = outcome.saved ?? saved
        failure = outcome.failure
        if (result && !failure) {
          try {
            if (isVisible()) {
              await recoverCompletedChatTurn(sending, saved, result, previewVersion, () => AbortSignal.any([
                controller.signal, AbortSignal.timeout(CHAT_STATUS_TIMEOUT),
              ]), isVisible)
            }
          } catch (refreshError: unknown) {
            if (isCurrent()) setUnconfirmedChatTurn(sessionId, { turn: sending, saved })
            if (isVisible()) showToast(refreshError instanceof Error ? refreshError.message : '读取会话状态失败', 'error')
          }
          return
        }
      }
      if (!isCurrent()) return
      applyChatOutcome(sending, saved, result, failure, isVisible(), previewVersion)
    } catch (error: unknown) {
      if (!isVisible()) return
      if (sessionAtSend && error instanceof api.ApiError
        && (error.code === 'CHAT_MODE_SUGGESTION_STALE'
          || error.code === 'CHAT_ORIGINAL_SHORTAGE_STALE' || error.code === 'CHAT_ORIGINAL_SHORTAGE_REQUIRED')) {
        try {
          const detail = await api.getChatSession(sessionAtSend.id, controller.signal)
          if (isVisible()) {
            restoreChatHistory(detail)
            restoreChatMode(detail)
          }
        } catch (refreshError: unknown) {
          if (isVisible()) showToast(refreshError instanceof Error ? refreshError.message : '读取会话状态失败', 'error')
        }
      }
      if (!isVisible()) return
      setMessages(previous => previous.filter(message => message.id !== optimisticMessageId))
      showToast(error instanceof Error ? error.message : '服务异常，请稍后再试', 'error')
    } finally {
      if (poll !== undefined) window.clearInterval(poll)
      if (turn && chatFlights.current.get(turn.sessionId)?.controller === controller) {
        chatFlights.current.delete(turn.sessionId)
      }
      if (turn && !turn.revision && isCurrent() && !unconfirmedChatTurnsRef.current.has(turn.sessionId)) {
        storeChatRequest(userId, turn.sessionId)
      }
      finish?.()
      if (isVisible()) {
        chatPollRef.current = null
        chatAbortRef.current = null
        activeChatTurn.current = null
        chatBusyRef.current = false
        setChatProgress(null)
        setChatStartedAt(null)
        setRetryingMessageId(undefined)
        setBotThinking(false)
      }
      if (isCurrent()) void loadSessions()
    }
  }, [previewRef, previewVersionRef, clearChatBinding, acknowledgeChatMessage, applyChatOutcome, getDraftKey, loadSessions,
    messages, mode, modelSettings, moveDraft, pendingOriginalShortageMessageId, sessionMode,
    recoverCompletedChatTurn, recoverRevisionTurn, restoreChatHistory, restoreChatMode, revisionTurnStorage,
    selectedDocId, selectedKbId,
    sessionIsCurrent, setUnconfirmedChatTurn, showToast, updateRevision, userId])

  const sendChat = useCallback((
    text: string, attachments?: DraftAttachment[], opts?: {
      switchOnly?: boolean
      mode?: ChatMode
      consumeDraft?: boolean
    modeSuggestionId?: string
    },
  ) => runChat(text, attachments ?? (opts?.switchOnly ? [] : draftStore.current.get(getDraftKey())?.attachments ?? []), opts),
  [getDraftKey, runChat])

  const confirmChatShortage = useCallback((messageId: string, choice: OriginalShortageChoice) => {
    if (pendingOriginalShortageMessageId !== messageId || !isGenerationMode(sessionMode)
      || !messages.find(message => message.id === messageId)?.original_shortage?.choices.includes(choice)) return
    void runChat('', [], {
      mode: sessionMode, consumeDraft: false, originalShortageConfirmation: { message_id: messageId, choice },
    })
  }, [messages, pendingOriginalShortageMessageId, runChat, sessionMode])

  const resolveConfirmation = useCallback(async (accepted?: boolean) => {
    const target = pendingConfirmRef.current
    const sessionId = chatSessionRef.current?.id
    if (!sessionIsCurrent() || sessionLoadingRef.current || pendingChatPause.current || questionDeletionFlight.current
      || !target || !sessionId || confirmRequestRef.current || chatStatusRequest.current
      || chatBusyRef.current) return
    const version = chatVersionRef.current
    const controller = new AbortController()
    confirmRequestRef.current = controller
    const isActive = () => sessionIsCurrent() && version === chatVersionRef.current
      && confirmRequestRef.current === controller && !controller.signal.aborted
      && chatSessionRef.current?.id === sessionId
    let consumed = false
    setConfirmBusy(true)
    setConfirmError(null)
    try {
      const res = accepted === undefined
        ? await api.readChatConfirmation(sessionId, target.id, controller.signal)
        : await api.confirmChat(sessionId, target.id, accepted, controller.signal)
      if (!sessionIsCurrent() || sessionConfirms.current.get(sessionId)?.id !== target.id) return
      if (target.task_id && res.task_id !== target.task_id) {
        throw new api.ApiError('操作回执与原任务不匹配，请重新读取状态', 'INVALID_CONFIRM_RESPONSE')
      }
      if (!res.done && res.status !== 'expired') {
        if (isActive()) {
          setConfirmReceiptUnconfirmed(false)
          setConfirmError({ code: 'CONFIRM_PENDING', message: res.reply })
        }
        return
      }
      setSessionConfirm(sessionId, null)
      if (!isActive()) return
      consumed = true
      const receipt = res.confirm_id && res.session_id && res.targets && res.accepted !== undefined
        ? { confirm_id: res.confirm_id, session_id: res.session_id, task_id: res.task_id ?? null,
          targets: res.targets, reply: res.reply, done: res.done, accepted: res.accepted,
          operation: res.operation ?? target.operation, explanation: res.explanation ?? target.explanation,
          status: res.status, expires_at: res.expires_at }
        : undefined
      const message: ChatMessage = {
        id: res.confirm_id ? `receipt-${res.confirm_id}` : `m-${++messageIdRef.current}`,
        role: 'assistant', mode: 'data', text: res.reply, data_receipt: receipt,
      }
      setMessages(previous => previous.some(item => item.id === message.id) ? previous : [...previous, message])
      const applied = res.accepted ?? accepted
      if (applied && target.entity === 'favorites' && target.action === 'delete') {
        await loadFavorites(isActive)
      } else if (applied && target.entity === 'papers'
        && (target.action === 'delete' || target.action === 'update')) {
        await loadRecords(isActive)
      }
    } catch (error: unknown) {
      if (sessionIsCurrent() && error instanceof api.ApiError && error.code === 'CONFIRM_EXPIRED'
        && sessionConfirms.current.get(sessionId)?.id === target.id) {
        setSessionConfirm(sessionId, null)
      }
      if (isActive()) {
        const message = consumed
          ? '操作已完成，但最新列表加载失败，请刷新页面查看；请勿重复执行该操作'
          : error instanceof Error ? error.message : '确认失败，请重试'
        if (!consumed && pendingConfirmRef.current?.id === target.id) {
          setConfirmError({ code: error instanceof api.ApiError ? error.code : 'CONFIRM_FAILED', message })
          setConfirmReceiptUnconfirmed(!(error instanceof api.ApiError) || error.status === 0 || error.status >= 500)
        }
        showToast(message, 'error')
      }
    } finally {
      if (sessionIsCurrent() && version === chatVersionRef.current
        && confirmRequestRef.current === controller) {
        confirmRequestRef.current = null
        setConfirmBusy(false)
      }
    }
  }, [loadFavorites, loadRecords, sessionIsCurrent, setSessionConfirm, showToast])

  const confirmOperation = useCallback((accepted: boolean) => resolveConfirmation(accepted), [resolveConfirmation])
  const recoverConfirmation = useCallback(() => resolveConfirmation(), [resolveConfirmation])

  const settleChatPause = useCallback(async (turn: ActiveChatTurn) => {
    if (!sessionIsCurrent() || chatPauseController.current) return
    const controller = new AbortController()
    chatPauseController.current = controller
    pendingChatPause.current = turn
    chatBusyRef.current = true
    const version = chatVersionRef.current
    const { loading, target } = previewRef.current
    const recoveringSameDocument = loading && chatSessionRef.current?.id === turn.sessionId
      && target.bankId === turn.bankId && target.documentId === turn.docId
    const previewVersion = turn.revision || recoveringSameDocument
      ? previewVersionRef.current : ++previewVersionRef.current
    const isActive = () => sessionIsCurrent() && !controller.signal.aborted
      && chatPauseController.current === controller
    setBotThinking(true)
    setRetryingMessageId(turn.retryMessageId)
    setChatPauseStatus('pending')
    try {
      if (chatPauseKey) {
        const { requestId, sessionId, bankId, docId, revision, retryMessageId } = turn
        sessionStorage.setItem(chatPauseKey, JSON.stringify({ requestId, sessionId, bankId, docId, revision, retryMessageId }))
      }
      const requestSignal = () => AbortSignal.any([controller.signal, AbortSignal.timeout(CHAT_STATUS_TIMEOUT)])
      const canceled = await api.cancelChat(turn.sessionId, turn.requestId, requestSignal())
      const state = await waitForChatTurn(turn, canceled, controller.signal)
      if (!isActive()) return
      if (state.status === 'done' && !state.result) throw new Error('未能恢复本轮已保存的结果')
      const restoring = chatSessionRef.current === null && version === chatVersionRef.current
      let result = state.result
      if (turn.revision) {
        const detail = await api.getChatSession(turn.sessionId, requestSignal())
        if (!isActive() || version !== chatVersionRef.current
          || (!restoring && chatSessionRef.current?.id !== turn.sessionId)) return
        if (!detail.revision) throw new Error('未能恢复修题会话')
        if (restoring) {
          chatSessionRef.current = { id: turn.sessionId, ...chatBinding(detail, turn) }
          setActiveSessionId(turn.sessionId)
          rememberRevision(turn.sessionId)
        }
        updateRevision(detail.revision)
        setMessages(mapChatHistory(detail))
      } else if (restoring) {
        const signal = requestSignal()
        const detail = await api.getChatSession(turn.sessionId, signal)
        const { bankId, docId } = chatBinding(detail, turn)
        const documents = detail.mode === 'data' || !bankId ? [] : await api.listDocuments(bankId, signal)
        let previous: (api.LatestGenerationBatch & { batchIds?: readonly string[] }) | undefined
        const previewIsCurrent = () => isActive() && version === chatVersionRef.current
          && previewVersion === previewVersionRef.current
        if (!detail.revision && state.batch_id && result?.chapter_delivery) {
          const restored = await readHistoryBatch(
            state.batch_id, result.chapter_delivery, previewIsCurrent, requestSignal,
          )
          if (restored) {
            result = { ...result, questions: restored.questions, chapter_delivery: restored.chapter_delivery }
          }
        } else if (!detail.revision && detail.mode !== 'data' && !state.batch_id) {
          const { batchId, chapterDelivery } = getHistoryPreview(detail)
          if (batchId) {
            previous = await restoreHistoryBatch(taskBatchIds(detail.messages, batchId), chapterDelivery, previewIsCurrent, requestSignal)
          } else if (bankId && docId) {
            const latest = await api.latestBatch(bankId, docId, requestSignal())
            previous = { ...latest, chapter_delivery: chapterDelivery ?? latest.chapter_delivery }
          }
        }
        if (!isActive()) return
        if (version === chatVersionRef.current) {
          chatSessionRef.current = { id: turn.sessionId, bankId, docId }
          setActiveSessionId(turn.sessionId)
          if (detail.revision) {
            updateRevision(detail.revision)
            rememberRevision(turn.sessionId)
          } else {
            if (detail.mode !== 'data') {
              selectedKbRef.current = bankId
              selectedDocRef.current = docId
              setSelectedKbId(bankId)
              setSelectedDocId(docId)
              applyDocumentRows(bankId, documents.map(api.mapDocument))
            }
            restoreChatMode(detail)
            restoreChatTurnFailures(turn.sessionId, detail)
          }
          if (!detail.revision && previewVersion === previewVersionRef.current) {
            replacePreview(bankId, docId, previous?.batch_id ?? null,
              previous?.questions.map(api.mapQuestion) ?? [], { chapterDelivery: previous?.chapter_delivery, batchIds: previous?.batchIds })
          }
          restoreChatHistory(detail)
        }
      }
      const visible = chatSessionRef.current?.id === turn.sessionId && version === chatVersionRef.current
      const saved = state.user_message ?? result?.user_message
      const failure = state.error?.message ?? result?.error?.message
        ?? (saved && state.status !== 'done' ? '本轮处理已结束，可以重试。' : undefined)
      acknowledgeChatMessage(turn, saved, visible, !failure && Boolean(result))
      if (!turn.revision && saved && failure) setChatTurnFailure(turn.sessionId, saved.id, { requestId: turn.requestId, message: failure })
      if (result && !failure && turn.retryMessageId) {
        setChatTurnFailure(turn.sessionId, turn.retryMessageId, null)
      }
      if (visible && result && !failure) {
        setSessionConfirm(turn.sessionId, result.confirm ?? null)
        if (!turn.revision) applyChatResult(result, previewVersion, !restoring)
        showToast('本轮已完成，已恢复结果')
      } else if (visible) {
        setMessages(previous => previous.filter(message => message.id !== turn.optimisticMessageId))
        if (turn.revision) {
          const message = failure ?? (state.status === 'canceled' ? '已暂停本轮修题。' : '本轮处理已结束，请重新发送。')
          setMessages(previous => [...previous, { id: `m-${++messageIdRef.current}`, role: 'assistant', text: message }])
        } else if (!saved || !failure) {
          const message = failure ?? (state.status === 'canceled' ? '已暂停本次生成。' : '本轮处理已结束，请重新发送。')
          showToast(message, failure ? 'error' : 'info')
        }
      }
      if (turn.revision) revisionTurnStorage(turn.sessionId, null)
      if (chatPauseKey) sessionStorage.removeItem(chatPauseKey)
      storeChatRequest(userId, turn.sessionId)
      pendingChatPause.current = null
      chatBusyRef.current = false
      setRetryingMessageId(undefined)
      setChatPauseStatus(null)
      setBotThinking(false)
      void loadSessions()
    } catch (error: unknown) {
      if (!isActive()) return
      setChatPauseStatus('failed')
      showToast(error instanceof Error ? error.message : '服务端暂停未确认', 'error')
    } finally {
      if (chatPauseController.current === controller) chatPauseController.current = null
    }
  }, [previewRef, previewVersionRef, acknowledgeChatMessage, applyChatResult, applyDocumentRows, chatPauseKey, loadSessions, rememberRevision, replacePreview,
    restoreChatHistory, restoreChatMode, restoreChatTurnFailures, revisionTurnStorage, sessionIsCurrent, setChatTurnFailure, setSessionConfirm, showToast,
    updateRevision, userId])

  const pauseChat = useCallback(() => {
    if (!sessionIsCurrent() || chatPauseController.current
      || (!chatBusyRef.current && !pendingChatPause.current)) return
    const turn = pendingChatPause.current ?? activeChatTurn.current
    chatAbortRef.current?.abort()
    if (chatPollRef.current !== null) window.clearInterval(chatPollRef.current)
    chatPollRef.current = null
    chatAbortRef.current = null
    activeChatTurn.current = null
    setChatProgress(null)
    setChatStartedAt(null)
    if (turn) {
      void settleChatPause(turn)
    } else {
      chatBusyRef.current = false
      const optimisticMessageId = `m-${messageIdRef.current}`
      setMessages(previous => previous.filter(message => message.id !== optimisticMessageId))
      setBotThinking(false)
    }
  }, [sessionIsCurrent, settleChatPause])

  useEffect(() => {
    if (!chatPauseKey) return
    try {
      const saved = sessionStorage.getItem(chatPauseKey)
      if (!saved) return
      const turn: Partial<ActiveChatTurn> | null = JSON.parse(saved)
      if (turn && typeof turn.requestId === 'string' && typeof turn.sessionId === 'string'
        && typeof turn.bankId === 'string' && typeof turn.docId === 'string') {
        void settleChatPause({
          requestId: turn.requestId, sessionId: turn.sessionId, bankId: turn.bankId, docId: turn.docId,
          revision: turn.revision === true,
          retryMessageId: typeof turn.retryMessageId === 'string' ? turn.retryMessageId : undefined,
        })
      }
    } catch (error: unknown) {
      showToast(error instanceof Error ? error.message : '读取暂停记录失败', 'error')
    }
  }, [chatPauseKey, settleChatPause, showToast])

  const readMessageFiles = useCallback(async (sessionId: string, message: ChatMessage) => {
    chatEditRequest.current?.abort()
    const controller = new AbortController()
    chatEditRequest.current = controller
    const version = chatVersionRef.current
    const isCurrent = () => sessionIsCurrent() && version === chatVersionRef.current
      && chatSessionRef.current?.id === sessionId && !controller.signal.aborted
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(CHAT_STATUS_TIMEOUT)])
      const attachments = await Promise.all((message.attachments ?? []).map(async (attachment) => {
        const blob = await api.readChatAttachment(sessionId, attachment, signal)
        return {
          id: crypto.randomUUID(),
          file: new File([blob], attachment.filename, { type: attachment.mime_type }),
          kind: attachment.kind,
        }
      }))
      if (isCurrent()) return attachments
    } catch (error: unknown) {
      if (isCurrent()) showToast(error instanceof Error ? error.message : '读取消息附件失败', 'error')
    } finally {
      if (chatEditRequest.current === controller) chatEditRequest.current = null
    }
  }, [sessionIsCurrent, showToast])

  const retryChat = useCallback((messageId: string) => {
    if (!sessionIsCurrent() || revisionRef.current || sessionLoadingRef.current || pendingChatPause.current || questionDeletionFlight.current
      || chatBusyRef.current || confirmRequestRef.current
      || pendingConfirmRef.current) return
    const sessionId = chatSessionRef.current?.id
    const message = messages.find(item => item.id === messageId && item.role === 'user')
    if (!sessionId || !message || unconfirmedChatTurnsRef.current.has(sessionId)) return
    const failure = failedChatTurns?.get(messageId)
    if (failure) {
      void runChat('', [], { retryOf: failure.requestId, messageId })
    } else if (message.attachments?.length) {
      void (async () => {
        const attachments = await readMessageFiles(sessionId, message)
        if (attachments) await runChat(message.text, attachments, { consumeDraft: false })
      })()
    } else {
      void runChat(message.text, [], { consumeDraft: false })
    }
  }, [failedChatTurns, messages, readMessageFiles, runChat, sessionIsCurrent])

  const editChat = useCallback((messageId: string) => {
    if (!sessionIsCurrent() || revisionRef.current || sessionLoadingRef.current || pendingChatPause.current || questionDeletionFlight.current
      || chatBusyRef.current || confirmRequestRef.current || pendingConfirmRef.current) return
    const sessionId = chatSessionRef.current?.id
    const message = messages.find(item => item.id === messageId && item.role === 'user')
    if (!sessionId || !message) return
    const key = sessionDraftKey(sessionId)
    const draftBeforeRead = draftStore.current.get(key)
    const beginEdit = (attachments: DraftAttachment[]) => {
      const textVersion = ++draftTextVersion.current
      updateDraft(key, () => ({
        text: message.text, textVersion, attachments,
        beforeEdit: draftBeforeRead?.beforeEdit ?? draftBeforeRead ?? EMPTY_CHAT_DRAFT,
      }))
    }
    if (!message.attachments?.length) {
      beginEdit([])
      return
    }
    void (async () => {
      const attachments = await readMessageFiles(sessionId, message)
      if (!attachments || draftStore.current.get(key) !== draftBeforeRead || chatBusyRef.current) return
      beginEdit(attachments)
    })()
  }, [messages, readMessageFiles, sessionIsCurrent, updateDraft])

  const loadChatSession = useCallback(
    async (sessionId: string, source?: { bankId: string; docId: string }, welcome?: string, requireRevision = false) => {
      if (!sessionIsCurrent() || pendingChatPause.current || confirmRequestRef.current
        || pendingConfirmRef.current || revisionOperation.current) return
      if (chatBusyRef.current && (revisionRef.current || chatSessionRef.current?.id === sessionId)) return
      resetChat(false, false)
      const currentPreview = previewRef.current
      publishPreview({ ...currentPreview, target: {
        ...currentPreview.target, ids: currentPreview.questions.map(question => question.id),
      } })
      const version = chatVersionRef.current
      sessionLoadingRef.current = true
      const isActive = () => sessionIsCurrent() && version === chatVersionRef.current
      setActiveSessionId(sessionId)
      setSessionLoading(true)
      try {
        await chatFlights.current.get(sessionId)?.finished
        if (!isActive()) return
        const detail = await api.getChatSession(sessionId)
        if (!isActive()) return
        if (requireRevision && !detail.revision) throw new Error('未能加载修题会话')
        if (detail.revision && user?.role !== 'teacher') throw new Error('仅教师可以打开修题会话')
        const { bankId, docId } = chatBinding(detail, source)
        chatSessionRef.current = { id: sessionId, bankId, docId }
        const history = mapChatHistory(detail)
        if (detail.revision) {
          updateRevision(detail.revision)
          rememberRevision(sessionId)
          setMessages(history.length || !welcome ? history : [{ id: 'revision-welcome', role: 'assistant', text: welcome }])
          const requestId = revisionTurnStorage(sessionId)
          if (requestId) void recoverRevisionTurn({ requestId, sessionId, bankId, docId, revision: true })
          return
        }
        rememberRevision(null)
        const previewVersion = invalidatePreview(bankId, docId)
        if (detail.mode !== 'data') {
          selectedKbRef.current = bankId
          selectedDocRef.current = docId
          setSelectedKbId(bankId)
          setSelectedDocId(docId)
          setDocs([])
          void loadSourceDocuments(bankId)
        }
        restoreChatTurnFailures(sessionId, detail)
        if (!unconfirmedChatTurnsRef.current.has(sessionId)) {
          const pending = loadChatRequest(userId, { id: sessionId, bankId, docId }, detail)
          if (pending) setUnconfirmedChatTurn(sessionId, pending)
        }
        restoreChatMode(detail)
        setSessions((current) => current.map((session) => session.id === sessionId
          ? { ...session, bankId, docId, documentName: bankId ? session.documentName : null, mode: detail.mode } : session))
        if (detail.pending_confirmation === undefined) {
          setPendingConfirm(sessionConfirms.current.get(sessionId) ?? null)
        } else {
          setSessionConfirm(sessionId, detail.pending_confirmation)
        }
        restoreChatHistory(detail)
        // 恢复该会话最近一次产出的题目到预览，继续出题时用于查重
        const { batchId, chapterDelivery } = getHistoryPreview(detail)
        if (chapterDelivery && previewVersion === previewVersionRef.current) {
          publishPreview({ ...previewRef.current, chapterDelivery })
        }
        if (batchId) {
          const previewIsCurrent = () => isActive() && chatSessionRef.current?.id === sessionId
            && previewVersion === previewVersionRef.current
          try {
            const restored = await restoreHistoryBatch(taskBatchIds(detail.messages, batchId), chapterDelivery, previewIsCurrent)
            if (!restored || !previewIsCurrent()) return
            replacePreview(bankId, docId, restored.batch_id, restored.questions.map(api.mapQuestion), {
              chapterDelivery: restored.chapter_delivery, batchIds: restored.batchIds,
            })
          } catch (error: unknown) {
            if (previewIsCurrent()) {
              showToast(error instanceof Error ? error.message : '恢复历史题目失败，请重新打开会话重试', 'error')
            }
          }
        }
      } catch (error: unknown) {
        if (isActive()) {
          if (error instanceof api.ApiError && (error.status === 404 || error.status === 403)) rememberRevision(null)
          showToast(error instanceof Error ? error.message : '读取历史会话失败', 'error')
          chatSessionRef.current = null
          setActiveSessionId(null)
          setModeState('generate')
          setSessionMode('generate')
        }
      } finally {
        // 仅由当前这一次加载负责收尾；用户已切走时交给新的加载流程管理
        if (sessionIsCurrent() && version === chatVersionRef.current) {
          sessionLoadingRef.current = false
          setSessionLoading(false)
        }
      }
    },
    [previewRef, previewVersionRef, invalidatePreview, loadSourceDocuments, publishPreview, recoverRevisionTurn, rememberRevision, replacePreview, resetChat,
      restoreChatHistory, restoreChatMode, restoreChatTurnFailures,
      revisionTurnStorage, sessionIsCurrent, setPendingConfirm, setSessionConfirm, setUnconfirmedChatTurn,
      showToast, updateRevision, user?.role, userId],
  )

  const openSession = useCallback(async (target: ChatSessionSummary) => {
    await loadChatSession(target.id, target)
  }, [loadChatSession])

  useEffect(() => {
    if (!revisionSessionKey || pendingChatPause.current || chatSessionRef.current) return
    try {
      const sessionId = sessionStorage.getItem(revisionSessionKey)
      if (sessionId) void loadChatSession(sessionId, undefined, undefined, true)
    } catch (error: unknown) {
      showToast(error instanceof Error ? error.message : '读取修题会话失败', 'error')
    }
  }, [loadChatSession, revisionSessionKey, showToast])

  const openQuestionRevision = useCallback(async (questionId: string) => {
    if (!sessionIsCurrent() || user?.role !== 'teacher' || !questionId
      || (activeTabRef.current !== 'preview' && activeTabRef.current !== 'fav')) return
    if (revisionOperation.current || sessionLoadingRef.current || chatBusyRef.current || pendingChatPause.current
      || questionDeletionFlight.current || confirmRequestRef.current || pendingConfirmRef.current) {
      showToast('请等待当前操作完成后再打开修题', 'error')
      return
    }
    const tab = activeTabRef.current
    const version = chatVersionRef.current
    const controller = new AbortController()
    revisionOperation.current = controller
    setRevisionBusy(true)
    const isActive = () => sessionIsCurrent() && version === chatVersionRef.current && activeTabRef.current === tab
    try {
      const created = await api.createQuestionRevisionSession(questionId, controller.signal)
      if (!isActive()) return
      revisionOperation.current = null
      setRevisionBusy(false)
      setActiveTab('generate')
      rememberRevision(created.session_id)
      await loadChatSession(created.session_id, { bankId: created.bank_id ?? '', docId: created.document_id ?? '' }, created.welcome, true)
      void loadSessions()
    } catch (error: unknown) {
      if (isActive()) showToast(error instanceof Error ? error.message : '打开修题会话失败，请重试', 'error')
    } finally {
      if (revisionOperation.current === controller) {
        revisionOperation.current = null
        if (sessionIsCurrent()) setRevisionBusy(false)
      }
    }
  }, [loadChatSession, loadSessions, rememberRevision, sessionIsCurrent, setActiveTab, showToast, user?.role])

  const resolveQuestionRevision = useCallback(async (action: 'save' | 'discard', expected: QuestionRevision) => {
    const session = chatSessionRef.current
    if (!sessionIsCurrent() || !session || revisionRef.current !== expected || !expected.hasDraft
      || revisionOperation.current || questionDeletionFlight.current || sessionLoadingRef.current || chatBusyRef.current) {
      throw new Error('当前草稿已变化，请核对最新预览后重试')
    }
    const version = chatVersionRef.current
    const controller = new AbortController()
    const isActive = () => sessionIsCurrent() && version === chatVersionRef.current
      && chatSessionRef.current?.id === session.id
    const applyLatest = (latest: api.ApiQuestionRevision) => {
      if (!isActive() || revisionRef.current !== expected
        || latest.version <= expected.version || latest.question.id !== expected.question.id) return false
      updateRevision(latest)
      if (latest.has_draft) return false
      const question = api.mapQuestion(latest.question)
      const updateOriginal = (items: Question[]) => items.map(item => item.id === question.id
        ? { ...question, no: item.no, starred: item.starred, favGroupId: item.favGroupId }
        : item)
      setQuestions(updateOriginal)
      setFavorites(updateOriginal)
      return true
    }
    revisionOperation.current = controller
    setRevisionBusy(true)
    try {
      const result = await api.resolveQuestionRevision(session.id, action, expected.version, controller.signal)
      if (applyLatest(result)) showToast(action === 'save' ? '已保存到原题' : '已放弃草稿并重新读取原题')
    } catch (error: unknown) {
      if (!isActive()) return
      if (!(error instanceof api.ApiError) || error.status === 409 || error.status === 408
        || error.status < 400 || error.status >= 500) {
        try {
          const detail = await api.getChatSession(session.id, AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]))
          if (!isActive()) return
          if (detail.revision && applyLatest(detail.revision)) {
            showToast('已从修题会话同步题库原题')
            return
          }
        } catch (refreshError: unknown) {
          if (isActive()) showToast(refreshError instanceof Error ? refreshError.message : '刷新修题草稿失败', 'error')
        }
      }
      if (isActive()) throw error
    } finally {
      if (revisionOperation.current === controller) {
        revisionOperation.current = null
        if (sessionIsCurrent()) setRevisionBusy(false)
      }
    }
  }, [sessionIsCurrent, setQuestions, showToast, updateRevision])

  const checkChatStatus = useCallback(async () => {
    const session = chatSessionRef.current
    if (!session || !sessionIsCurrent() || sessionLoadingRef.current
      || chatBusyRef.current || confirmRequestRef.current || chatStatusRequest.current) return
    const pending = unconfirmedChatTurnsRef.current.get(session.id)
    if (!pending) return
    const { turn } = pending
    const version = chatVersionRef.current
    const previewVersion = previewVersionRef.current
    const controller = new AbortController()
    chatStatusRequest.current = controller
    setCheckingChatStatus(true)
    const isCurrent = () => sessionIsCurrent() && version === chatVersionRef.current && chatStatusRequest.current === controller
      && chatSessionRef.current?.id === session.id && !controller.signal.aborted
    const requestSignal = () => AbortSignal.any([controller.signal, AbortSignal.timeout(CHAT_STATUS_TIMEOUT)])
    let saved = pending.saved
    try {
      const state = await readChatTurnStatus(turn, requestSignal(), !saved)
      if (!isCurrent()) return
      const outcome = getChatStatusOutcome(state, '本轮处理已结束，可以重试。')
      saved = outcome.saved ?? saved
      if (saved && !pending.saved) {
        acknowledgeChatMessage(turn, saved, true)
        setUnconfirmedChatTurn(session.id, { ...pending, saved })
      }
      if (state.status === 'running' || !state.execution_finished) {
        showToast('本轮仍在处理，请稍后查看状态')
        return
      }
      if (state.status === 'done' && !outcome.result) throw new Error('暂时无法读取本轮结果，请再次查看状态')

      const { result } = outcome
      if (result && !outcome.failure) {
        await recoverCompletedChatTurn(turn, saved, result, previewVersion, requestSignal, isCurrent)
        if (!isCurrent()) return
      } else {
        applyChatOutcome(turn, saved, result, outcome.failure, true, previewVersion)
      }
      setUnconfirmedChatTurn(session.id)
      void loadSessions()
    } catch (error: unknown) {
      if (!isCurrent()) return
      showToast(error instanceof Error ? error.message : '暂时无法读取发送状态，请稍后再试', 'error')
    } finally {
      if (chatStatusRequest.current === controller) {
        chatStatusRequest.current = null
        setCheckingChatStatus(false)
      }
    }
  }, [previewVersionRef, acknowledgeChatMessage, applyChatOutcome, loadSessions, recoverCompletedChatTurn,
    sessionIsCurrent, setUnconfirmedChatTurn, showToast])

  /** 新建对话：回到欢迎态；当前会话保留在历史列表中 */
  const startNewChat = useCallback(() => {
    if (!sessionIsCurrent() || pendingChatPause.current || revisionOperation.current
      || (revisionRef.current && chatBusyRef.current)) return
    if (!setActiveTab('generate')) return
    resetChat()
  }, [resetChat, sessionIsCurrent, setActiveTab])

  /** 服务端删除成功后更新列表，失败交由确认弹窗显示并重试。 */
  const removeSession = useCallback(
    async (sessionId: string) => {
      if (!sessionIsCurrent()) throw new Error('登录状态已变化，请重新打开页面')
      if (chatSessionRef.current?.id === sessionId
        && (chatBusyRef.current || confirmRequestRef.current || pendingConfirmRef.current || revisionOperation.current)) {
        throw new Error('当前对话正在处理中，请稍后删除')
      }
      await api.deleteChatSession(sessionId)
      if (!sessionIsCurrent()) return
      chatFlights.current.get(sessionId)?.controller.abort()
      sessionConfirms.current.delete(sessionId)
      sessionsRequestVersion.current += 1
      revisionTurnStorage(sessionId, null)
      setSessions((prev) => prev.filter((s) => s.id !== sessionId))
      updateDraft(sessionDraftKey(sessionId), () => EMPTY_CHAT_DRAFT)
      setUnconfirmedChatTurn(sessionId)
      setChatFailures(current => {
        if (!current.has(sessionId)) return current
        const next = new Map(current)
        next.delete(sessionId)
        return next
      })
      if (chatSessionRef.current?.id === sessionId) resetChat()
      showToast('已删除该对话')
    },
    [resetChat, revisionTurnStorage, sessionIsCurrent, setUnconfirmedChatTurn, showToast, updateDraft],
  )

  const updateQuestion = useCallback(
    async (q: Question) => {
      if (revisionOperation.current && revisionRef.current?.question.id === q.id) {
        showToast('原题正在同步，请等待修题操作完成后再编辑', 'error')
        return false
      }
      try {
        const saved = api.mapQuestion(await api.updateQuestionApi(q))
        setQuestions((prev) => prev.map((item) => (item.id === saved.id ? saved : item)))
        setFavorites((prev) => prev.map((item) => (item.id === saved.id ? saved : item)))
        showToast('修改已保存')
        return true
      } catch (err) {
        showToast(err instanceof Error ? err.message : '保存失败', 'error')
        return false
      }
    },
    [setQuestions, showToast],
  )

  const deleteQuestion = useCallback(
    async (id: string) => {
      try {
        await api.deleteQuestionApi(id)
        setQuestions((prev) => prev.filter((item) => item.id !== id))
        setFavorites((prev) => prev.filter((item) => item.id !== id))
        setSelectedIds((prev) => prev.filter((v) => v !== id))
        showToast('已删除该题')
      } catch (err) {
        showToast(err instanceof Error ? err.message : '删除失败')
      }
    },
    [setSelectedIds, setQuestions, showToast],
  )

  const toggleStar = useCallback(
    async (id: string) => {
      const target = questions.find((q) => q.id === id) ?? favorites.find((q) => q.id === id)
      if (!target) return
      const favorite = favorites.find((question) => question.id === id)
      const starred = favorite !== undefined || target.starred
      try {
        if (starred) {
          await api.removeFavorite(id)
          setQuestions((prev) => prev.map((item) => (item.id === id ? { ...item, starred: false } : item)))
          setFavorites((prev) => prev.filter((item) => item.id !== id))
        } else {
          const defaultGroup = favGroups.find((g) => g.isDefault || g.name === '默认')?.id ?? 'default'
          await api.addFavorite(id, defaultGroup)
          setQuestions((prev) => prev.map((item) => (item.id === id ? { ...item, starred: true } : item)))
          setFavorites((prev) =>
            prev.some((f) => f.id === id)
              ? prev
              : [{ ...target, starred: true, favGroupId: defaultGroup }, ...prev],
          )
        }
      } catch (err) {
        showToast(err instanceof Error ? err.message : '收藏操作失败')
      }
    },
    [questions, favorites, favGroups, setQuestions, showToast],
  )

  const toggleSelect = useCallback((id: string) => {
    setSelectedIds((prev) => (prev.includes(id) ? prev.filter((v) => v !== id) : [...prev, id]))
  }, [setSelectedIds])
  const selectAll = useCallback((ids: string[]) => setSelectedIds(ids), [setSelectedIds])
  const clearSelection = useCallback(() => setSelectedIds([]), [setSelectedIds])

  const addFavGroup = useCallback(async () => {
    // 默认名去重：未命名、未命名(1)、未命名(2)…
    const nextName = () => {
      const names = new Set(favGroups.map((g) => g.name))
      if (!names.has('未命名')) return '未命名'
      let i = 1
      while (names.has(`未命名(${i})`)) i += 1
      return `未命名(${i})`
    }
    const desired = nextName()
    try {
      const created = await api.createFavoriteGroup(desired)
      const group: FavoriteGroup = { id: created.id, name: created.name, isDefault: false }
      setFavGroups((prev) => [...prev, group])
      return group
    } catch (err) {
      showToast(err instanceof Error ? err.message : '新建分组失败')
      const fallback: FavoriteGroup = { id: `tmp-${Date.now()}`, name: desired, isDefault: false }
      setFavGroups((prev) => [...prev, fallback])
      return fallback
    }
  }, [favGroups, showToast])

  const renameFavGroup = useCallback(
    (id: string, name: string) => {
      const trimmed = name.trim()
      if (!trimmed) return
      void api
        .renameFavoriteGroup(id, trimmed)
        .then(() => setFavGroups((prev) => prev.map((g) => (g.id === id ? { ...g, name: trimmed } : g))))
        .catch((err) => showToast(err instanceof Error ? err.message : '重命名失败'))
    },
    [showToast],
  )

  const removeFavGroup = useCallback(
    (id: string) => {
      void api
        .deleteFavoriteGroup(id)
        .then(() => loadFavorites())
        .catch((err) => showToast(err instanceof Error ? err.message : '删除分组失败'))
    },
    [loadFavorites, showToast],
  )

  const addToFavorites = useCallback(
    (q: Question, groupId: string) => {
      void api
        .addFavorite(q.id, groupId || 'default')
        .then(() => {
          setQuestions((prev) => prev.map((item) => (item.id === q.id ? { ...item, starred: true } : item)))
          setFavorites((prev) =>
            prev.some((f) => f.id === q.id)
              ? prev.map((f) => (f.id === q.id ? { ...q, starred: true, favGroupId: groupId } : f))
              : [{ ...q, starred: true, favGroupId: groupId }, ...prev],
          )
        })
        .catch((err) => showToast(err instanceof Error ? err.message : '收藏失败'))
    },
    [setQuestions, showToast],
  )

  const unfavoriteQuestion = useCallback(
    (questionId: string) => {
      void api
        .removeFavorite(questionId)
        .then(() => {
          setFavorites((prev) => prev.filter((f) => f.id !== questionId))
          setQuestions((prev) => prev.map((item) => (item.id === questionId ? { ...item, starred: false } : item)))
        })
        .catch((err) => showToast(err instanceof Error ? err.message : '取消收藏失败'))
    },
    [setQuestions, showToast],
  )

  const setFavoriteGroup = useCallback(
    (questionId: string, groupId: string) => {
      void api
        .moveFavorite(questionId, groupId)
        .then(() => setFavorites((prev) => prev.map((f) => (f.id === questionId ? { ...f, favGroupId: groupId } : f))))
        .catch((err) => showToast(err instanceof Error ? err.message : '移动分组失败'))
    },
    [showToast],
  )

  const updateProfile = useCallback(
    async (patch: Partial<TeacherProfile>) => {
      if (!user) throw new Error('请先登录')
      const updated = await api.updateProfile({ name: patch.name, gender: patch.gender, phone: patch.phone, school: patch.school })
      if (!sessionIsCurrent()) return
      setProfile(profileFromApi(updated, user.token))
    },
    [user, sessionIsCurrent],
  )

  const publishPaper = useCallback(
    async (
      modules: PaperModule[],
      spaceIds: string[],
      saveRecord: boolean,
      name?: string,
      published = true,
      qs?: Question[],
      examWindow?: ExamWindow | null,
      allowReview = true,
      allowRetake = false,
    ) => {
      if (published && !spaceIds.length) {
        showToast('请至少选择一个学习空间')
        return false
      }
      const pool = orderQuestionsByModules(qs, modules)
      try {
        const created = await api.createPaperApi({
          name: name || `试卷_${new Date().toLocaleDateString('zh-CN')}`,
          questions: pool.map((q) => q.id),
          space_ids: spaceIds,
          save_to_records: saveRecord,
          is_published: published,
          exam_window: examWindow ?? null,
          allow_review: allowReview,
          allow_retake: allowRetake,
        })
        setRecords((prev) => [api.mapPaper(created), ...prev])
        setSelectedIds([])
        showToast(published ? '组卷已发布' : '已保存到组卷记录')
        return true
      } catch (err) {
        showToast(err instanceof Error ? err.message : '组卷失败')
        return false
      }
    },
    [setSelectedIds, showToast],
  )

  const updateRecord = useCallback(
    (record: AssembleRecord) => {
      const spaceIds = record.spaces
        .map((name) => spaces.find((s) => s.name === name)?.id)
        .filter((x): x is string => !!x)
      void api
        .updatePaperApi(record.id, {
          name: record.name,
          space_ids: spaceIds,
          is_published: !!record.published,
          exam_window: record.examWindow ?? null,
          modules_order: record.modulesOrder,
          allow_review: record.allowReview,
          allow_retake: record.allowRetake,
        })
        .then((updated) => setRecords((prev) => prev.map((r) => (r.id === updated.id ? api.mapPaper(updated) : r))))
        .catch((err) => showToast(err instanceof Error ? err.message : '试卷更新失败'))
    },
    [spaces, showToast],
  )

  const deleteRecord = useCallback(
    async (id: string, opts?: { withPaper?: boolean }) => {
      try {
        // 默认仅删组卷记录（已发布到空间的试卷保留）；withPaper 时整卷删除
        await api.deletePaperApi(id, opts?.withPaper ? 'paper' : 'record')
        if (!sessionIsCurrent()) return false
        await loadRecords()
        if (!sessionIsCurrent()) return false
        showToast(opts?.withPaper ? '试卷已删除' : '组卷记录已删除')
        return true
      } catch (err) {
        showToast(err instanceof Error ? err.message : '删除失败', 'error')
        return false
      }
    },
    [loadRecords, sessionIsCurrent, showToast],
  )

  const deleteRecords = useCallback(
    async (ids: string[]) => {
      if (!ids.length) return false
      try {
        await api.batchDeletePapers(ids)
        if (!sessionIsCurrent()) return false
        await loadRecords()
        if (!sessionIsCurrent()) return false
        showToast(`已删除 ${ids.length} 条组卷记录`)
        return true
      } catch (err) {
        showToast(err instanceof Error ? err.message : '批量删除失败', 'error')
        return false
      }
    },
    [loadRecords, sessionIsCurrent, showToast],
  )

  const deleteRecordQuestions = useCallback(
    async (recordId: string, ids: string[]) => {
      try {
        const updated = await api.removePaperQuestions(recordId, ids)
        if (!sessionIsCurrent()) return false
        recordsRequestVersion.current += 1
        setRecords((prev) => prev.map((r) => (r.id === recordId ? api.mapPaper(updated) : r)))
        showToast('题目已删除，历史作答保留', 'success')
        return true
      } catch (err) {
        showToast(err instanceof Error ? err.message : '删除题目失败', 'error')
        return false
      }
    },
    [sessionIsCurrent, showToast],
  )

  const refreshRecord = useCallback(async (id: string) => {
    const updated = await api.getPaperApi(id)
    if (!sessionIsCurrent()) return
    recordsRequestVersion.current += 1
    setRecords(prev => updated.deleted
      ? prev.filter(record => record.id !== id)
      : prev.map(record => record.id === id ? api.mapPaper(updated) : record))
  }, [sessionIsCurrent])

  const setRecordClosed = useCallback(async (id: string, closed: boolean) => {
    try {
      const updated = await (closed ? api.closePaperApi(id) : api.reopenPaperApi(id))
      if (!sessionIsCurrent()) return false
      recordsRequestVersion.current += 1
      setRecords(prev => prev.map(record => record.id === id ? api.mapPaper(updated) : record))
      showToast(closed ? '试卷已关闭，各空间停止状态保持不变' : '试卷已恢复开放，各空间停止状态保持不变', 'success')
      return true
    } catch (err) {
      showToast(err instanceof Error ? err.message : '试卷状态更新失败', 'error')
      return false
    }
  }, [sessionIsCurrent, showToast])

  const publishRecords = useCallback(
    (ids: string[]) => {
      const targets = records.filter((r) => ids.includes(r.id) && !r.published)
      if (!targets.length) {
        showToast('所选试卷均已发布')
        return
      }
      void Promise.all(
        targets.map(async (r) => {
          const spaceIds = r.spaces
            .map((name) => spaces.find((s) => s.name === name)?.id)
            .filter((x): x is string => !!x)
          if (!spaceIds.length) throw new Error(`「${r.name}」未选择学习空间`)
          const updated = await api.publishPaperApi(r.id, spaceIds, r.examWindow ?? null)
          return api.mapPaper(updated)
        }),
      )
        .then((updated) => {
          setRecords((prev) => prev.map((r) => updated.find((u) => u.id === r.id) ?? r))
          showToast(`已发布 ${targets.length} 份试卷`)
        })
        .catch((err) => showToast(err instanceof Error ? err.message : '发布失败'))
    },
    [records, spaces, showToast],
  )

  const deletePreviewQuestions = useCallback((
    target: PreviewClearTarget | null, selected?: readonly string[],
  ): Promise<void> => {
    const clear = selected === undefined
    if (!sessionIsCurrent()) return Promise.reject(new Error('登录状态已变化，请重新打开页面'))
    const staleTargetError = () => new Error('题目预览已变化，请重新确认删除范围')
    if (!target?.ids.length) return Promise.reject(staleTargetError())
    const matchesPreview = () => target === previewRef.current.target && !previewRef.current.loading
      && target.bankId === selectedKbRef.current && target.documentId === selectedDocRef.current
    if (!matchesPreview()) return Promise.reject(staleTargetError())
    const existing = questionDeletionFlight.current
    if (existing) {
      if (clear && existing.clear && existing.target === target) return existing.promise
      return Promise.reject(new Error('正在删除预览题目，请等待完成'))
    }
    if (sessionLoadingRef.current || chatBusyRef.current || pendingChatPause.current || confirmRequestRef.current
      || revisionOperation.current || pendingConfirmRef.current) {
      return Promise.reject(new Error(`当前任务正在处理中，请等待完成后再${clear ? '清空' : '删除'}题目`))
    }
    const ids = clear ? target.ids : [...new Set(selected)]
    if (!ids.length) return Promise.reject(new Error('请先选择要删除的题目'))
    if (!clear) {
      const visible = new Set(target.ids)
      if (!ids.every(id => visible.has(id))) return Promise.reject(staleTargetError())
    }
    const revisionQuestionId = revisionRef.current?.question.id
    if (revisionQuestionId && ids.includes(revisionQuestionId)) {
      return Promise.reject(new Error(`已选范围包含当前修题的原题，请先离开该修题会话再${clear ? '清空' : '删除'}`))
    }
    const version = ++previewVersionRef.current
    const isCurrent = () => sessionIsCurrent() && version === previewVersionRef.current && matchesPreview()
    setQuestionsClearing(true)
    const promise = Promise.resolve().then(async () => {
      let deletedCount = 0
      try {
        for (let offset = 0; offset < ids.length; offset += QUESTION_DELETE_BATCH_SIZE) {
          if (!isCurrent()) return
          const chunk = ids.slice(offset, offset + QUESTION_DELETE_BATCH_SIZE)
          await api.batchDeleteQuestions(chunk)
          if (!sessionIsCurrent()) return
          deletedCount += chunk.length
          const deleted = new Set(chunk)
          favoritesRequestVersion.current += 1
          setFavorites(previous => previous.filter(question => !deleted.has(question.id)))
          applyDeletedQuestions(deleted, isCurrent())
        }
      } catch (error: unknown) {
        if (!isCurrent()) return
        if (deletedCount) {
          const reason = error instanceof Error ? error.message : '批量删除失败'
          const action = clear ? '清空剩余题目' : '删除未完成的题目'
          showToast(`已删除 ${deletedCount} 道题目。${reason}，请重新确认${action}。`, 'error')
        }
        throw error
      }
      if (!isCurrent()) return
      if (clear) replacePreview(target.bankId, target.documentId, null, [])
      showToast(clear ? '已删除预览中的全部题目' : `已删除 ${ids.length} 道题目`)
    }).finally(() => {
      questionDeletionFlight.current = null
      if (sessionIsCurrent()) {
        if (matchesPreview()) refreshPreviewTarget()
        setQuestionsClearing(false)
      }
    })
    questionDeletionFlight.current = { target, clear, promise }
    return promise
  }, [applyDeletedQuestions, previewRef, previewVersionRef, refreshPreviewTarget, replacePreview, sessionIsCurrent, showToast])

  const clearQuestions = useCallback((target: PreviewClearTarget | null) => (
    deletePreviewQuestions(target)
  ), [deletePreviewQuestions])

  const deleteSelected = useCallback((target: PreviewClearTarget, ids: readonly string[]) => (
    deletePreviewQuestions(target, ids)
  ), [deletePreviewQuestions])

  const uploadDocument = useCallback(
    async (file: File) => {
      if (!sessionIsCurrent() || revisionRef.current) return
      if (!selectedKbId) {
        showToast('请先通过「题库选择」选定题库')
        return
      }
      showToast(`正在上传「${file.name}」…`)
      const chatVersion = chatVersionRef.current
      let ingested = false
      try {
        const uploaded = await banksApi.uploadAndWait(selectedKbId, file)
        if (!sessionIsCurrent() || selectedKbRef.current !== selectedKbId) return
        ingested = true
        if (chatVersion === chatVersionRef.current) {
          pendingDocumentSelection.current = { bankId: selectedKbId, documentId: uploaded.id, chatVersion }
        }
        showToast(`「${file.name}」已上传并入库`, 'success')
        const version = ++documentRequestVersion.current
        const rows = await banksApi.listKnowledgeBaseDocuments(selectedKbId)
        if (!sessionIsCurrent() || selectedKbRef.current !== selectedKbId
          || version !== documentRequestVersion.current) return
        applyDocumentRows(selectedKbId, rows)
      } catch (err) {
        const message = err instanceof Error ? err.message : '请重试'
        showToast(ingested ? `文档已入库，但刷新列表失败：${message}` : `上传失败：${message}`, 'error')
      }
    },
    [applyDocumentRows, selectedKbId, sessionIsCurrent, showToast],
  )

  const createSpace = useCallback(
    async (name: string, capacity: number) => {
      const created = await api.createSpace(name, capacity)
      const mapped = api.mapSpace(created)
      setSpaces((prev) => [...prev, mapped])
      showToast(`学习空间「${name}」创建成功`)
      return mapped
    },
    [showToast],
  )

  const joinSpaceByCode = useCallback(
    async (code: string) => {
      try {
        const joined = api.mapSpace(await api.joinSpace(code))
        setSpaces((prev) => (prev.some((s) => s.id === joined.id) ? prev : [...prev, joined]))
        await loadRecords()
        showToast(`已加入学习空间「${joined.name}」`)
        return joined
      } catch (err) {
        showToast(err instanceof Error ? err.message : '加入失败')
        return null
      }
    },
    [loadRecords, showToast],
  )

  const leaveSpace = useCallback(
    (id: string) => {
      void api
        .leaveSpace(id)
        .then(() => setSpaces((prev) => prev.filter((s) => s.id !== id)))
        .catch((err) => showToast(err instanceof Error ? err.message : '退出失败'))
    },
    [showToast],
  )

  const dissolveSpace = useCallback(
    (id: string) => {
      void api
        .dissolveSpace(id)
        .then(() => setSpaces((prev) => prev.filter((s) => s.id !== id)))
        .catch((err) => showToast(err instanceof Error ? err.message : '解散失败'))
    },
    [showToast],
  )

  const removeSpaceMember = useCallback(
    (spaceId: string, name: string) => {
      const target = spaces.find((s) => s.id === spaceId)
      if (!target) return
      void api
        .listSpaceMembers(spaceId)
        .then(async (members) => {
          const member = members.find((m) => m.user.display_name === name)
          if (!member) throw new Error('成员不存在')
          await api.removeSpaceMember(spaceId, member.user.id)
          setSpaces((prev) =>
            prev.map((s) =>
              s.id === spaceId
                ? { ...s, members: s.members.filter((m) => m !== name), memberCount: Math.max(0, s.memberCount - 1) }
                : s,
            ),
          )
        })
        .catch((err) => showToast(err instanceof Error ? err.message : '移出成员失败'))
    },
    [spaces, showToast],
  )

  const renameSpace = useCallback(
    (spaceId: string, newName: string) => {
      void api
        .updateSpace(spaceId, newName)
        .then((updated) => {
          setSpaces((prev) => prev.map((s) => (s.id === spaceId ? api.mapSpace(updated) : s)))
          void loadRecords()
        })
        .catch((err) => showToast(err instanceof Error ? err.message : '重命名失败'))
    },
    [loadRecords, showToast],
  )

  const markRecordAnswered = useCallback((recordId: string, answered: boolean) => {
    setRecords((prev) => prev.map((r) => (r.id === recordId ? { ...r, answered } : r)))
  }, [])

  const requestOpenPaper = useCallback((recordId: string) => setOpenPaperId(recordId), [])
  const clearOpenPaper = useCallback(() => setOpenPaperId(null), [])

  const value: AppState = {
    activeTab,
    setActiveTab: switchTab,
    navCollapsed,
    toggleNav: () => setNavCollapsed((v) => !v),
    historyCollapsed,
    toggleHistory: () => setHistoryCollapsed((v) => !v),
    kbs,
    docs,
    spaces,
    selectedKbId,
    selectedDocId,
    sourceDocumentsStatus,
    retrySourceDocuments,
    selectKb,
    selectDoc,
    refreshKbs,
    invalidateDocument,
    modelSettings,
    refreshModelSettings,
    apiConfigOpen,
    closeApiConfigModal,
    questionsClearing,
    previewClearTarget,
    questions,
    previewChapterDelivery,
    previewBatchIds,
    previewLoading,
    choosePreviewBatches,
    favorites,
    favGroups,
    addFavGroup,
    renameFavGroup,
    removeFavGroup,
    addToFavorites,
    unfavoriteQuestion,
    setFavoriteGroup,
    profile,
    updateProfile,
    selectedIds,
    toggleSelect,
    selectAll,
    clearSelection,
    typeFilter,
    setTypeFilter,
    diffFilter,
    setDiffFilter,
    updateQuestion,
    deleteQuestion,
    toggleStar,
    records,
    publishPaper,
    clearQuestions,
    deleteSelected,
    uploadDocument,
    deleteRecord,
    deleteRecords,
    deleteRecordQuestions,
    setRecordClosed,
    refreshRecord,
    publishRecords,
    role: user?.role ?? null,
    createSpace,
    updateRecord,
    joinSpaceByCode,
    leaveSpace,
    dissolveSpace,
    removeSpaceMember,
    renameSpace,
    markRecordAnswered,
    openPaperId,
    requestOpenPaper,
    clearOpenPaper,
    urgeUnread,
    urgeItems,
    clearUrgeBadge,
    markUrgeRead,
    deleteUrge,
    bankNotifUnread,
    bankNotifItems,
    clearBankNotifs,
    deleteBankNotif,
    pendingSpacePaper,
    requestOpenSpacePaper,
    clearPendingSpacePaper,
    messages,
    botThinking,
    sessionLoading,
    inputDraft,
    setInputDraft,
    sessions,
    activeSessionId,
    questionRevision,
    revisionBusy,
    openQuestionRevision,
    resolveQuestionRevision,
    openSession,
    startNewChat,
    removeSession,
    mode,
    setMode,
    sessionMode,
    modeSuggested,
    modeSuggestionId,
    pendingConfirm,
    confirmBusy,
    confirmError,
    confirmReceiptUnconfirmed,
    confirmOperation,
    recoverConfirmation,
    chatAttachments,
    addChatAttachments,
    removeChatAttachment,
    failedChatTurns,
    chatStatusUnconfirmed,
    checkingChatStatus,
    checkChatStatus,
    sendChat,
    pauseChat,
    chatPauseStatus,
    chatProgress,
    chatStartedAt,
    pendingOriginalShortageMessageId,
    confirmChatShortage,
    retryChat,
    editChat,
    toast,
    showToast,
    dismissToast,
  }

  return <AppContext.Provider value={value}>{children}</AppContext.Provider>
}

// eslint-disable-next-line react-refresh/only-export-components
export function useApp(): AppState {
  const ctx = useContext(AppContext)
  if (!ctx) throw new Error('useApp must be used within AppProvider')
  return ctx
}
