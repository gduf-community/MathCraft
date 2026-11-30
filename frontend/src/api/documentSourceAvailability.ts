import type { DocumentSourceAvailability } from '../types'
import type { ApiDocument } from './backend'

export function mapDocumentSourceAvailability(
  { original_status, simplified_status }: Pick<ApiDocument, 'original_status' | 'simplified_status'>,
): DocumentSourceAvailability | undefined {
  if (original_status === undefined && simplified_status === undefined) return undefined
  return {
    original: original_status === undefined ? undefined : original_status === 'ready',
    simplified: simplified_status === undefined ? undefined : simplified_status === 'ready',
  }
}
