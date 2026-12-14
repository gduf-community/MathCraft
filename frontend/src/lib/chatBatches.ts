import type { ChatMessage } from '../types'

type BatchMessage = Pick<ChatMessage, 'role' | 'batch_id' | 'text'>

// The server may insert a provider notice before the group breakdown.
const deliveryReceipt = /^(?:本轮新增 (\d+) 道，累计 (\d+) 道。\n)?出题完成，共 (\d+) 道（请求 (\d+) 道，缺额 (\d+) 道）。(?:\n|$)/

export function batchReceipt(text: string) {
  const paragraph = text.trim().replace(/\r\n/g, '\n').split('\n\n').pop() ?? ''
  const match = deliveryReceipt.exec(paragraph)
  if (!match) return null
  const delivered = Number(match[3])
  const requested = Number(match[4])
  if (delivered <= 0 || delivered + Number(match[5]) !== requested) return null
  const added = match[1] === undefined ? null : Number(match[1])
  if (added !== null && (added <= 0 || added >= delivered || Number(match[2]) !== delivered)) return null
  return { delivered, requested, added }
}

/** Recover a contiguous task only when the application's delivery receipts reconcile. */
export function taskBatchIds(messages: readonly BatchMessage[], target: string): string[] {
  const seen = new Set<string>()
  let ids: string[] = []
  let previous: ReturnType<typeof batchReceipt> = null
  for (const message of messages) {
    const id = message.batch_id
    if (message.role !== 'assistant' || !id || seen.has(id)) continue
    seen.add(id)
    const receipt = batchReceipt(message.text)
    const continues: boolean = receipt?.added != null && previous !== null
      && previous.requested === receipt.requested
      && previous.delivered + receipt.added === receipt.delivered
    ids = continues ? [...ids, id] : [id]
    // A continuation with missing predecessors cannot establish a complete task chain.
    previous = receipt?.added != null && !continues ? null : receipt
    if (id === target) return ids
  }
  return [target]
}
