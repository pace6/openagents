import type { WorkspaceMessage } from '@/lib/types';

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
  }
  return changed ? [...byId.values()].sort(compareMessages) : prev;
}
