const CHAT_ATTACHMENT_TYPES: Record<string, DraftAttachment['kind'] | undefined> = {
  pdf: 'document',
  docx: 'document',
  md: 'document',
  markdown: 'document',
  png: 'image',
  jpg: 'image',
  jpeg: 'image',
  webp: 'image',
}

export const CHAT_ATTACHMENT_ACCEPT = Object.keys(CHAT_ATTACHMENT_TYPES).map(ext => `.${ext}`).join(',')
export const CHAT_ATTACHMENT_TYPES_LABEL = 'PDF、DOCX、Markdown、PNG、JPEG、WebP'

const MAX_FILES = 4
const MEBIBYTE = 1024 * 1024
const MAX_TOTAL_MIB = 25

export interface DraftAttachment {
  id: string
  file: File
  kind: 'document' | 'image'
}

export function validateDraftAttachments(current: DraftAttachment[], files: File[]) {
  const attachments = [...current]
  const errors: string[] = []
  let total = current.reduce((bytes, item) => bytes + item.file.size, 0)
  for (const file of files) {
    const dot = file.name.lastIndexOf('.')
    const extension = dot > 0 ? file.name.slice(dot + 1).toLowerCase() : ''
    const kind = Object.prototype.hasOwnProperty.call(CHAT_ATTACHMENT_TYPES, extension)
      ? CHAT_ATTACHMENT_TYPES[extension]
      : undefined
    const maxMib = kind === 'image' ? 5 : 20
    let error: string | undefined
    if (extension === 'doc') error = '请先转换为 DOCX'
    else if (!kind) error = `仅支持 ${CHAT_ATTACHMENT_TYPES_LABEL}`
    else if (!file.size) error = '文件为空'
    else if (file.size > maxMib * MEBIBYTE) error = `单个文件最多 ${maxMib} MiB`
    else if (attachments.length >= MAX_FILES) error = `每条消息最多添加 ${MAX_FILES} 个附件`
    else if (total + file.size > MAX_TOTAL_MIB * MEBIBYTE) error = `附件合计最多 ${MAX_TOTAL_MIB} MiB`
    else {
      attachments.push({ id: crypto.randomUUID(), file, kind })
      total += file.size
    }
    if (error) errors.push(`「${file.name}」${error}`)
  }
  return { attachments, errors }
}
