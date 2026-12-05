import type { WorkspaceMessage } from '@/lib/types';

export type AssistantReceipt = { display_name: string } & (
  { delivered: true } |
  { delivered: false; pending_until: number; missed?: true }
);
export type AssistantReceipts = Record<string, AssistantReceipt>;

/** History requests can finish after a newer delivery receipt has arrived. */
export function mergeAssistantReceipts(previous?: AssistantReceipts, incoming?: AssistantReceipts) {
  if (!previous || !incoming) return incoming ?? previous;
  let merged = previous;
  for (const [name, receipt] of Object.entries(incoming)) {
    const existing = previous[name];
    if (existing?.delivered) continue;
    if (existing && !receipt.delivered) {
      if (receipt.pending_until < existing.pending_until) continue;
      if (receipt.pending_until === existing.pending_until &&
          (existing.missed || (!receipt.missed && receipt.display_name === existing.display_name))) continue;
    }
    if (merged === previous) merged = { ...previous };
    merged[name] = receipt;
  }
  return merged;
}

/** Chronological comparator — createdAt first, messageId as tiebreaker. */
export function compareMessages(a: WorkspaceMessage, b: WorkspaceMessage): number {
  const ta = a.createdAt ?? '';
  const tb = b.createdAt ?? '';
  if (ta !== tb) return ta < tb ? -1 : 1;
  return a.messageId < b.messageId ? -1 : a.messageId > b.messageId ? 1 : 0;
}

/**
 * Merge incoming messages into the list, deduped by id and kept in
 * chronological order. A plain append is not enough: history hydration, the
 * catch-up poll and the SSE stream all run concurrently, so an older batch
 * can arrive after a newer SSE-delivered reply — appended naively it would
 * become the trailing message and make the UI report the agent as still
 * working (the "is the agent busy" heuristics look at the last message).
 */
export function mergeMessages(prev: WorkspaceMessage[], incoming: WorkspaceMessage[]): WorkspaceMessage[] {
  const byId = new Map(prev.map((m) => [m.messageId, m]));
  let changed = false;
  for (const message of incoming) {
    const existing = byId.get(message.messageId);
    if (!existing) {
      byId.set(message.messageId, message);
      changed = true;
    } else if (existing.metadata.link_preview_pending === true && 'link_preview' in message.metadata) {
      const metadata: Record<string, unknown> = { ...existing.metadata, link_preview: message.metadata.link_preview };
      delete metadata.link_preview_pending;
      byId.set(message.messageId, { ...existing, metadata });
      changed = true;
    }
    const previous = byId.get(message.messageId);
    if (existing && previous) {
      const receipts = mergeAssistantReceipts(previous.metadata.assistant_agents as AssistantReceipts | undefined,
        message.metadata.assistant_agents as AssistantReceipts | undefined);
      if (receipts !== previous.metadata.assistant_agents) {
        byId.set(message.messageId, { ...previous, metadata: { ...previous.metadata, assistant_agents: receipts } });
        changed = true;
      }
    }
  }
  return changed ? [...byId.values()].sort(compareMessages) : prev;
}
