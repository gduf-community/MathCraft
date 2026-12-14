import type { QuestionProvenance } from '../types'

export function formatQuestionProvenance(provenance: QuestionProvenance, fallbackName?: string) {
  const { document_name, page, section, paragraph } = provenance
  const location = page != null
    ? `第 ${page} 页`
    : [section, paragraph == null ? undefined : `第 ${paragraph} 段`].filter(Boolean).join(' · ')
  return [document_name || fallbackName, location].filter(Boolean).join(' · ')
}
