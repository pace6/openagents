import { isOwnedAgent } from './sidebar-agents';
import type { WorkspaceAgent, WorkspaceMessage } from './types';

const STEP_TYPES = new Set(['thinking', 'status', 'todos']);
const isBotStep = (m: WorkspaceMessage) => m.senderType === 'agent' && STEP_TYPES.has(m.messageType);

/** A bot's owner may delete what it posted in a room, never in a direct chat. The server decides; this is what to offer. */
export function canDeleteBotMessage(message: WorkspaceMessage, agents: WorkspaceAgent[] | undefined, email: string): boolean {
  if (message.senderType !== 'agent' || message.metadata?.recalled || message.metadata?.routing_assignment) return false;
  if (message.sessionId.startsWith('dm:') || message.messageId.startsWith('optimistic-')) return false;
  const name = message.senderAddress?.replace(/^openagents:/, '') || message.senderName;
  const agent = agents?.find(item => item.agentName === name);
  return !!agent && isOwnedAgent(agent, email);
}

/** The messages one delete takes: a reply goes with the thinking that already carried its text. */
export function messagesToDelete(message: WorkspaceMessage, all: WorkspaceMessage[]): WorkspaceMessage[] {
  if (message.messageType !== 'chat') return [message];
  const at = all.findIndex(m => m.messageId === message.messageId);
  const drafts: WorkspaceMessage[] = [];
  for (let i = at - 1; i >= 0; i--) {
    const m = all[i];
    if (m.senderName !== message.senderName) continue;
    if (!isBotStep(m)) break;
    const text = m.content.replace(/\.\.\.$/, '').trim();
    if (m.messageType === 'thinking' && text && message.content.startsWith(text)) drafts.push(m);
  }
  return [...drafts, message];
}

/** Apply fresh recall events to history already loaded by incremental polling. */
export function applyMessageRecalls(messages: WorkspaceMessage[], local: ReadonlySet<string> = new Set()): WorkspaceMessage[] {
  const recalled = new Set([...local, ...messages.filter(m => m.metadata?.recalled).map(m => m.messageId),
    ...messages.map(m => m.metadata?.recalled_message_id).filter((id): id is string => typeof id === 'string')]);
  const assigned = new Set(messages.map(m => (m.metadata?.routing_assignment as { message_id?: string } | undefined)?.message_id).filter(Boolean));
  // A deleted step leaves no line behind.
  return messages.filter(m => !m.metadata?.recalled_message_id && !(isBotStep(m) && recalled.has(m.messageId))).map(original => {
    let m = original;
    // A bot can put its own text in any field, so nothing of a deleted message is kept to show.
    if (recalled.has(m.messageId) && m.senderType === 'agent') return { ...m, content: '', metadata: { recalled: true } };
    if (recalled.has(m.messageId)) return { ...m, content: '', metadata: { ...m.metadata, recalled: true, attachments: [], reply_to: undefined } };
    if (assigned.has(m.messageId)) m = { ...m, metadata: { ...m.metadata, routing_choice: { ...(m.metadata?.routing_choice as object || {}), status: 'assigned' } } };
    const quote = m.metadata?.reply_to as { message_id?: string } | undefined;
    return quote?.message_id && recalled.has(quote.message_id)
      ? { ...m, metadata: { ...m.metadata, reply_to: { ...quote, content: '', recalled: true } } } : m;
  });
}
