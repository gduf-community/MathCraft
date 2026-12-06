import { useRef, useState } from 'react'
import type { Dispatch, SetStateAction } from 'react'
import * as bankApi from '../../../api/banks'
import type { BankDoc } from '../../../api/banks'
import { assertCurrentSession, getSessionGeneration } from '../../../api/session'
import { useToast } from '../../../store/ToastContext'

export function useDocReprocess(
  bankId: string,
  setDocs: Dispatch<SetStateAction<BankDoc[]>>,
  onChanged: () => void,
  refreshDocs: () => Promise<void>,
) {
  const { showToast } = useToast()
  const locks = useRef(new Set<string>())
  const [reprocessingIds, setReprocessingIds] = useState(new Set<string>())

  const reprocess = async (doc: BankDoc) => {
    if (locks.current.has(doc.id)) return
    locks.current.add(doc.id)
    setReprocessingIds(new Set(locks.current))
    const session = getSessionGeneration()
    try {
      const queued = await bankApi.reprocessDoc(bankId, doc.id)
      assertCurrentSession(session)
      setDocs(previous => previous.map(item => item.id === doc.id
        ? { ...item, ...queued, errorMessage: null, ocrStatus: null } : item))
    } catch (error) {
      if (session === getSessionGeneration()) {
        showToast(error instanceof Error ? error.message : '重新解析失败', 'error')
      }
      return
    } finally {
      locks.current.delete(doc.id)
      setReprocessingIds(new Set(locks.current))
    }

    onChanged()
    showToast(`「${doc.name}」已重新排队解析`, 'success')
    void refreshDocs()
  }

  return { reprocess, reprocessingIds }
}