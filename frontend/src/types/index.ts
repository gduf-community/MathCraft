import type { ChapterDelivery, TargetChapter } from './chapter'

/** 题型 */
export type QuestionType = 'single' | 'multiple' | 'judge' | 'blank' | 'compute' | 'proof' | 'essay'

/** 题目难度 */
export type Difficulty = '低' | '中' | '高'

export type QuestionClassification = 'original' | 'variant' | 'innovative'
export type OriginalShortageChoice = 'original_only' | 'fill_with_variants'

export interface QuestionPlanAllocation {
  target_chapter: TargetChapter | null
  type: QuestionType
  difficulty: Difficulty
  count: number
}

/** 服务端校验后的只读方案；取材证据和候选池不对外返回。 */
export interface QuestionPlan {
  total_count: number
  reason: string
  allocations: QuestionPlanAllocation[]
}

export interface QuestionProvenance {
  source_role: 'original' | 'simplified'
  document_id: string
  document_name: string
  chunk_ids: string[]
  page: number | null
  section: string
  paragraph: number | null
  question_number: string | null
}

export interface OriginalShortage {
  scope: string
  choices: OriginalShortageChoice[]
  groups: {
    target_chapter?: TargetChapter | null
    type: QuestionType
    difficulty: Difficulty
    requested: number
    available: number
    reasons: Record<string, number>
    items: {
      question_number: string | null
      excerpt: string
      provenance: QuestionProvenance | null
      reason: string | null
    }[]
  }[]
}

export interface OptionItem {
  label: string
  /** 选项内容，内联 LaTeX 用 $...$ 包裹 */
  text: string
}

export interface QuestionDifficultyReview {
  total?: number
  tier?: string
  scores?: Record<string, number>
  defectCodes?: string[]
  suggestion?: string
  passed?: boolean
  judgeTotals?: number[]
  shadow?: {
    version: string
    tier: Difficulty | '待复核' | '不可用'
    evidence: string
  }
}

export interface Question {
  id: string
  /** 接口返回的原始更新时间，用于校验手动编辑版本。 */
  updatedAt?: string
  /** 试卷快照中的原始题号；题库题目没有题号。 */
  no?: number
  type: QuestionType
  /** 分值 */
  score: number
  difficulty: Difficulty
  /** 四维加权总分 1~5，0 表示未评估 */
  difficultyScore?: number
  /** 四维评分与试行盲评明细 */
  difficultyReview?: QuestionDifficultyReview
  /** 题干，内联 LaTeX 用 $...$ 包裹 */
  stem: string
  /** 客观题选项；主观题为空数组 */
  options: OptionItem[]
  /** 参考答案，可为 LaTeX 源码 */
  answer: string
  /** 答案解析，可为 LaTeX 源码 */
  analysis: string
  knowledgePoint: string
  starred: boolean
  /** 收藏分组 id（仅收藏副本携带，缺省属于 default 组） */
  favGroupId?: string
  /** 生成时使用的文档名 */
  docName: string
  classification?: QuestionClassification
  provenance?: QuestionProvenance
  targetChapter?: TargetChapter
  sourceMode?: GenerationSourceMode
}

export interface KnowledgeBase {
  id: string
  name: string
}

/** 文档入库状态，与后端文档契约一致。 */
export type DocumentStatus = 'uploaded' | 'parsing' | 'ocr' | 'chunking' | 'embedding' | 'ready' | 'failed' | 'deleting'

export const GENERATION_SOURCE_LABELS = {
  original: '取教材原题',
  variant_data: '变式 · 改数据',
  variant_context: '变式 · 换背景',
  new: '全新命题',
} as const

export type GenerationSourceMode = keyof typeof GENERATION_SOURCE_LABELS

export interface DocumentSourceAvailability {
  simplified?: boolean
  original?: boolean
  originalError?: string | null
  simplifiedError?: string | null
}

export interface KbDocument {
  id: string
  kbId: string
  name: string
  status?: DocumentStatus
  stage?: string | null
  progress?: number
  sourceAvailability?: DocumentSourceAvailability
}

export interface StudySpace {
  id: string
  name: string
  /** 空间编号（自动生成，只读） */
  code: string
  memberCount: number
  capacity: number
  /** 创建者姓名，用于区分「我创建的 / 我加入的」 */
  creator: string
  /** 空间成员名单（首项为创建者） */
  members: string[]
}

/** 做题时间窗口（不限时间时不传或为 null） */
export interface ExamWindow {
  start: string | null
  end: string | null
}

export interface GenerateParams {
  /** 题库（知识库）id，与后端向量库 collection 对应；缺省用内置 kb-math */
  kbId?: string
  docId: string
  docName: string
  difficulty: Difficulty
  types: { type: QuestionType; count: number }[]
  /** 知识点或章节范围（可选） */
  scope?: string
  /** 已有题干，用于跨请求去重 */
  existingStems?: string[]
}

export interface PaperModule {
  type: QuestionType
  count: number
  totalScore: number
}

export interface PublishPayload {
  modules: PaperModule[]
  /** 组卷时用户调整后的题型模块顺序快照，供讲解视图分区使用 */
  modulesOrder?: PaperModule[]
  spaceIds: string[]
  /** 发布目标空间名称（与 spaceIds 一一对应，由调用方解析传入） */
  spaceNames: string[]
  saveRecord: boolean
  /** 组卷命名（可选，缺省用日期） */
  name?: string
  /** false=暂不发布（存草稿） */
  published?: boolean
  /** 组卷题目快照，存入组卷记录供查看 */
  questions?: Question[]
  /** 做题时间窗口（不限时间时不传） */
  examWindow?: ExamWindow | null
}

export interface AssembleRecord {
  id: string
  closed: boolean
  deleted: boolean
  name: string
  createdAt: string
  questionCount: number
  totalScore: number
  spaces: string[]
  /** 发布空间的稳定标识及各自停止状态。 */
  publications?: { spaceId: string; stopped: boolean }[]
  /** 发布状态：发布 / 未发布（草稿） */
  published?: boolean
  /** 组卷时的题目快照，供组卷记录查看 */
  questions?: Question[]
  /** 做题时间窗口（不限时间时不传） */
  examWindow?: ExamWindow | null
  /** 已提交作答的人数 */
  submittedCount?: number
  /** 是否已停止作答（提前结束） */
  stopped?: boolean
  /** 最近一次催交时间（空间试卷视图，用于 24 小时冷却置灰） */
  lastUrgeAt?: string | null
  /** 交卷后的操作：是否允许查看答案与解析 / 是否允许修改答案重新提交 */
  allowReview?: boolean
  allowRetake?: boolean
  /** 是否保存到组卷记录；发布时未勾选保存则为 false，仅用于学习空间展示，不出现在组卷记录页 */
  savedToRecords?: boolean
  /** 组卷时的题型模块顺序快照（用户可调整），讲解视图按此分区 */
  modulesOrder?: PaperModule[]
  /** 学生作答状态：已交卷为 true；重新作答后回到 false（学生视角状态标签用） */
  answered?: boolean
}

export interface QuestionRevision {
  version: number
  hasDraft: boolean
  question: Question
}

export interface ChatAttachment {
  id: string
  filename: string
  kind: 'document' | 'image'
  mime_type: string
  size_bytes: number
  truncated: boolean
  download_url: string
}

export interface ChatMessage {
  id: string
  batch_id?: string | null
  role: 'user' | 'assistant'
  mode?: ChatMode
  data_receipt?: ChatDataReceipt | null
  original_shortage?: OriginalShortage | null
  chapter_delivery?: ChapterDelivery | null
  text: string
  revision?: QuestionRevision
  attachments?: ChatAttachment[] | null
}

export type ChatMode = 'generate' | 'creative' | 'qa' | 'data'

export function isGenerationMode(mode: ChatMode | null): mode is 'generate' | 'creative' {
  return mode === 'generate' || mode === 'creative'
}

export const CHAT_MODE_LABELS: Record<ChatMode, string> = {
  generate: '出题模式',
  creative: '出题模式',
  qa: '知识答疑',
  data: '数据管理',
}

export const CHAT_DATA_OPERATION_LABELS = {
  remove_record: '移除组卷记录',
  delete_paper: '整卷删除',
  remove_favorite: '取消收藏',
  rename_paper: '改名',
} as const

export type ChatDataOperation = keyof typeof CHAT_DATA_OPERATION_LABELS

export interface ChatDataTarget {
  id: string
  expected_name: string
  version: string
  new_name?: string | null
}

export interface ChatDataReceipt {
  operation?: ChatDataOperation | null
  explanation?: string | null
  confirm_id: string
  task_id: string | null
  session_id: string
  targets: ChatDataTarget[]
  reply: string
  done: boolean
  accepted: boolean | null
  status?: 'pending' | 'accepted' | 'rejected' | 'expired'
  expires_at?: string
}

/** 数据管理高危操作的确认载荷，旧预览可能没有逐项目标。 */
export interface ChatConfirm {
  operation?: ChatDataOperation | null
  id: string
  action: 'delete' | 'update'
  entity: string
  entity_label: string
  affected: number
  samples: string[]
  explanation: string
  new_name?: string | null
  targets?: ChatDataTarget[]
  task_id?: string | null
  session_id?: string | null
  expires_at?: string | null
}

export interface ChatReply {
  reply: string
  delivery_status?: 'complete' | 'partial' | 'budget_exhausted' | 'waiting_input' | 'failed' | null
  delivery_reason?: string | null
  questions: unknown[]
  done: boolean
  batch_id: string | null
  slot_state: Record<string, unknown>
  question_plan?: QuestionPlan | null
  original_shortage?: OriginalShortage | null
  chapter_delivery?: ChapterDelivery | null
  kind: 'reply' | 'mode_mismatch' | 'mode_confirm'
  mode: ChatMode
  mode_changed: boolean
  suggested_template: ChatMode | 'none' | null
  confirm: ChatConfirm | null
}

/** 题目收藏分组（default 组固定存在，不可删除） */
export interface FavoriteGroup {
  id: string
  name: string
  /** 是否为默认分组 */
  isDefault?: boolean
}

/** 教师个人信息（个人中心展示与编辑） */
export interface TeacherProfile {
  name: string
  avatar: string
  gender: '' | '男' | '女'
  phone: string
  email: string
  teacherId: string
  school: string
  identity: string
}
