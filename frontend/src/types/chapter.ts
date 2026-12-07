import type { QuestionType } from './index'

export interface TargetChapter {
  id: string
  title: string
}

export interface ChapterDeliveryItem {
  chapter: TargetChapter
  requested: number
  delivered: number
  original: number
  missing_types: QuestionType[]
  reasons: string[]
  complete: boolean
}

export interface ChapterDelivery {
  chapters: ChapterDeliveryItem[]
}
