import type { DocumentSourceAvailability, DocumentStatus, GenerationSourceMode } from '../types'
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

export function documentSourceIssue(
  document: { status?: DocumentStatus; sourceAvailability?: DocumentSourceAvailability } | undefined,
  source: GenerationSourceMode,
): string | undefined {
  const availability = document?.sourceAvailability
  if (!document) return '文档来源状态暂不可用'
  if (document.status === 'deleting') return '文档正在删除'
  if (source !== 'original' || availability?.original) return undefined
  return availability?.originalError ? `原文段落不可用：${availability.originalError}` : '原文段落尚未就绪'
}
