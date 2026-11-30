import type { DocumentSourceAvailability, DocumentSourceMode, DocumentStatus } from '../types'
import type { ApiDocument } from './backend'

export function mapDocumentSourceAvailability(
  { original_error, original_status, simplified_error, simplified_status }: Pick<
    ApiDocument, 'original_error' | 'original_status' | 'simplified_error' | 'simplified_status'
  >,
): DocumentSourceAvailability | undefined {
  if (original_status === undefined && simplified_status === undefined && !original_error && !simplified_error) return undefined
  return {
    original: original_status === undefined ? undefined : original_status === 'ready',
    simplified: simplified_status === undefined ? undefined : simplified_status === 'ready',
    originalError: original_error,
    simplifiedError: simplified_error,
  }
}

export const DOCUMENT_SOURCE_LABELS = {
  variant_data: '按知识点出题（简化稿）',
  original: '取用教材原题（原文段落）',
} as const satisfies Record<DocumentSourceMode, string>

export function documentSourceIssue(
  document: { status?: DocumentStatus; sourceAvailability?: DocumentSourceAvailability } | undefined,
  source: DocumentSourceMode,
): string | undefined {
  const availability = document?.sourceAvailability
  const label = source === 'original' ? '原文段落' : '简化稿'
  if (!document) return '文档来源状态暂不可用'
  if (document.status === 'deleting') return '文档正在删除'
  const ready = source === 'original' ? availability?.original : availability?.simplified
  if (ready === true) return undefined
  const error = source === 'original' ? availability?.originalError : availability?.simplifiedError
  return error ? label + '不可用：' + error : label + '尚未就绪'
}
