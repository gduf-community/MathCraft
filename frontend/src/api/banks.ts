/** 题库真实 API 适配层：保留题库页原有数据结构，数据全部来自后端。 */
import type { ApiBank, ApiBankMember, ApiDocument } from './backend'
import type { DocumentSourceAvailability, KbDocument, KnowledgeBase } from '../types'
import { mapDocumentSourceAvailability } from './documentSourceAvailability'
import { assertCurrentSession, getSessionGeneration } from './session'
import {
  createBank as createBankApi,
  createBankWithDocument,
  deleteBank as deleteBankApi,
  deleteDocument,
  downloadDocument,
  fetchDocumentText,
  getBank,
  getDocument,
  joinBank,
  listBankMembers,
  addBankMember,
  mapBankToKnowledgeBase,
  mapDocument,
  listBanks,
  listDocuments,
  quitBank,
  removeBankMember,
  reprocessDocument,
  setBankMemberRole,
  transferBank as transferBankApi,
  updateBank as updateBankApi,
  uploadDocument,
  viewDocument,
  formatFileSize,
} from './backend'

export interface BankDoc {
  id: string
  name: string
  format: string
  size: string
  isScanned: boolean
  status?: string
  /** 当前处理阶段描述（如「正在解析文档」「OCR 完成，正在切片」） */
  stage?: string | null
  progress?: number
  errorMessage?: string | null
  ocrStatus?: string | null
  sourceAvailability?: DocumentSourceAvailability
}

export interface BankMember {
  id: string
  name: string
  /** 成员权限：创建者、可编辑或只读。 */
  role: 'creator' | 'editor' | 'readonly'
  userId: string
  isMe: boolean
  isCreator: boolean
}

export interface ManagedBank {
  id: string
  status: ApiBank['status']
  stage?: string | null
  errorMessage?: string | null
  name: string
  code: string
  memberCount: number
  capacity: number
  creator: string
  docs: BankDoc[]
  members: BankMember[]
  quitted?: boolean
  source: 'owned' | 'joined'
  myRole: 'creator' | 'editor' | 'readonly'
  canUpload: boolean
  canDownload: boolean
  canDeleteDoc: boolean
  canManageMembers: boolean
  canEdit: boolean
  canTransfer: boolean
  canDelete: boolean
}

export let CURRENT_USER = ''

export function setCurrentUser(name: string) {
  CURRENT_USER = name
}

export async function listKnowledgeBases(): Promise<KnowledgeBase[]> {
  const banks = await listBanks('all')
  return banks.filter((bank) => bank.status === 'active').map(mapBankToKnowledgeBase)
}

export async function listKnowledgeBaseDocuments(bankId: string): Promise<KbDocument[]> {
  return (await listDocuments(bankId)).map(mapDocument)
}

function mapDoc(d: ApiDocument): BankDoc {
  return {
    id: d.id,
    name: d.name,
    format: d.format,
    size: formatFileSize(d.size_bytes),
    isScanned: d.is_scanned,
    status: d.status,
    stage: d.stage,
    progress: d.progress,
    errorMessage: d.error_message,
    ocrStatus: d.ocr_status,
    sourceAvailability: mapDocumentSourceAvailability(d),
  }
}

function mapMember(m: ApiBankMember): BankMember {
  return {
    id: m.id,
    name: m.user.display_name,
    role: m.role,
    userId: m.user.id,
    isMe: m.is_me,
    isCreator: m.is_creator,
  }
}

async function enrich(bank: ApiBank, started: number): Promise<ManagedBank> {
  assertCurrentSession(started)
  const deleting = bank.status === 'deleting'
  const [members, docs] = deleting
    ? [[], []]
    : await Promise.all([listBankMembers(bank.id), listDocuments(bank.id)])
  assertCurrentSession(started)
  return {
    id: bank.id,
    status: bank.status,
    stage: bank.stage,
    errorMessage: bank.error_message,
    name: bank.name,
    code: bank.code,
    memberCount: bank.member_count,
    capacity: bank.capacity,
    creator: bank.creator?.display_name ?? '',
    docs: docs.map(mapDoc),
    members: members.map(mapMember),
    quitted: bank.quitted,
    source: bank.source,
    myRole: bank.my_role,
    canUpload: !deleting && bank.can_upload_document,
    canDownload: !deleting && bank.can_download_document,
    canDeleteDoc: !deleting && bank.can_delete_document,
    canManageMembers: !deleting && bank.can_manage_members,
    canEdit: !deleting && bank.can_edit_bank,
    canTransfer: !deleting && bank.can_transfer_bank,
    canDelete: bank.can_delete_bank,
  }
}

export async function listOwned(): Promise<ManagedBank[]> {
  const started = getSessionGeneration()
  const banks = await listBanks('owned')
  return Promise.all(banks.map((bank) => enrich(bank, started)))
}

export async function listJoined(): Promise<ManagedBank[]> {
  const started = getSessionGeneration()
  const banks = await listBanks('joined')
  return Promise.all(banks.map((bank) => enrich(bank, started)))
}

export async function getBankDetail(id: string): Promise<ManagedBank> {
  const started = getSessionGeneration()
  return enrich(await getBank(id), started)
}

export async function updateBank(
  id: string,
  patch: { name?: string },
): Promise<ManagedBank> {
  const started = getSessionGeneration()
  const updated = await updateBankApi(id, {
    name: patch.name,
  })
  return enrich(updated, started)
}

export async function deleteBank(id: string): Promise<void> {
  await deleteBankApi(id)
}

export async function createBank(name: string): Promise<ManagedBank> {
  const started = getSessionGeneration()
  return enrich(await createBankApi(name), started)
}

export async function joinByCode(code: string): Promise<ManagedBank> {
  const started = getSessionGeneration()
  return enrich(await joinBank(code), started)
}

export async function quitBankById(id: string): Promise<void> {
  await quitBank(id)
}

export async function addMember(bankId: string, account: string, role: 'editor' | 'readonly'): Promise<BankMember> {
  const member = await addBankMember(bankId, account, role)
  return mapMember(member)
}

export async function setMemberRole(bankId: string, memberId: string, role: 'editor' | 'readonly'): Promise<void> {
  await setBankMemberRole(bankId, memberId, role)
}

export async function removeMember(bankId: string, memberId: string): Promise<void> {
  await removeBankMember(bankId, memberId)
}

export async function transferBank(bankId: string, memberId: string): Promise<void> {
  await transferBankApi(bankId, memberId)
}

export async function removeDoc(bankId: string, docId: string): Promise<void> {
  await deleteDocument(bankId, docId)
}

export async function downloadDoc(bankId: string, docId: string, name: string): Promise<void> {
  await downloadDocument(bankId, docId, name)
}

/** 读取简化版文档文本，供应用内预览渲染。 */
export async function readDoc(bankId: string, docId: string): Promise<string> {
  return fetchDocumentText(bankId, docId)
}

export async function viewDoc(bankId: string, docId: string): Promise<void> {
  await viewDocument(bankId, docId)
}

export const reprocessDoc = reprocessDocument

export async function uploadDoc(
  bankId: string,
  file: File,
  onProgress?: (percent: number) => void,
): Promise<{ documentId: string; etaMinutes: number }> {
  const result = await uploadDocument(bankId, file, onProgress)
  return {
    documentId: result.document_id,
    etaMinutes: result.eta_minutes ?? 1,
  }
}

/** 新建题库并上传首个文档：一次请求完成，返回题库、文档与预计等待分钟数。 */
export async function createBankWithDoc(
  name: string,
  file: File,
  onProgress?: (percent: number) => void,
): Promise<{ bank: ManagedBank; documentName: string; etaMinutes: number }> {
  const started = getSessionGeneration()
  const result = await createBankWithDocument(name, file, onProgress)
  const bank = await enrich(result.bank, started)
  return { bank, documentName: result.document.name, etaMinutes: result.document.eta_minutes }
}

/** 上传并等待后端完成解析、OCR、切片、向量化。 */
export async function uploadAndWait(
  bankId: string,
  file: File,
  onStage?: (phase: 'upload' | 'vector' | 'done', percent: number, stage: string) => void,
): Promise<BankDoc> {
  const started = getSessionGeneration()
  const { documentId: docId } = await uploadDoc(bankId, file, (pct) => onStage?.('upload', pct, '正在上传'))
  for (let i = 0; i < 120; i += 1) {
    assertCurrentSession(started)
    const doc = await getDocument(bankId, docId)
    assertCurrentSession(started)
    if (doc.status === 'ready') {
      onStage?.('done', 100, '入库完成')
      return mapDoc(doc)
    }
    if (doc.status === 'failed') {
      throw new Error(doc.error_message || '文档入库失败')
    }
    onStage?.('vector', doc.progress, doc.stage || '正在解析入库')
    await new Promise((r) => setTimeout(r, 1000))
  }
  throw new Error('文档入库超时，请稍后在题库中查看状态')
}

export function isMyAdmin(bank: ManagedBank): boolean {
  return bank.myRole === 'creator' || bank.myRole === 'editor'
}

export function isMySuperAdmin(bank: ManagedBank): boolean {
  return bank.myRole === 'creator'
}
