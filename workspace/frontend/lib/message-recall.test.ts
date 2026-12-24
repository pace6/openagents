import { expect, it } from 'vitest';
import { applyMessageRecalls, canDeleteBotMessage, messagesToDelete } from './message-recall';
import { eventToMessage, type WorkspaceAgent, type WorkspaceMessage } from './types';
const message = (id: string, metadata = {}): WorkspaceMessage => ({ messageId: id, content: 'original text', metadata } as WorkspaceMessage);
it('removes recalled text, attachments and quote snapshots from already-loaded history', () => {
  const original = message('original', { attachments: [{ fileId: 'private-file' }] });
  const quote = message('reply', { reply_to: { message_id: 'original', content: 'original text' } });
  const notice = message('control', { recalled_message_id: 'original' });
  const result = applyMessageRecalls([original, quote, notice]);
  expect(result).toHaveLength(2);
  expect(result[0].content).toBe('');
  expect(result[0].metadata.attachments).toEqual([]);
  expect(result[1].metadata.reply_to).toEqual({ message_id: 'original', content: '', recalled: true });
  expect(original.content).toBe('original text');
});
it('marks resolved routing choices so stale originals no longer offer assignment or recall', () => {
  const result = applyMessageRecalls([message('original', { routing_choice: { status: 'pending' } }), message('dispatch', { routing_assignment: { message_id: 'original' } })]);
  expect(result[0].metadata.routing_choice).toEqual({ status: 'assigned' });
});
it('does not treat an ordinary user payload as a recall control event', () => {
  const value = eventToMessage({ id: 'x', type: 'workspace.message.posted', source: 'human:ann', target: 'channel/general', timestamp: 1, payload: { recalled_message_id: 'original' }, metadata: { recalled_message_id: 'original' } } as any);
  expect(value.metadata.recalled_message_id).toBeUndefined();
});

const bot = (id: string, messageType: string, content: string, over = {}): WorkspaceMessage => ({ messageId: id, sessionId: 'general',
  senderType: 'agent', senderName: 'golf', senderAddress: 'openagents:golf', messageType, content, metadata: {}, ...over } as WorkspaceMessage);
it('leaves nothing of a deleted bot message, and no line for a deleted step', () => {
  const card = bot('card', 'approval', 'Drop the table?', { metadata: { approval: { id: 'a', action: 'Drop the table?' }, suggestions: ['Yes'] } });
  const result = applyMessageRecalls([card, bot('step', 'thinking', 'secret'), bot('todo', 'todos', 'todos', { metadata: { todos: [{ content: 'secret' }] } }), bot('kept', 'status', 'ls')],
    new Set(['card', 'step', 'todo']));
  expect(result.map(m => m.messageId)).toEqual(['card', 'kept']);
  expect(result[0]).toMatchObject({ content: '', metadata: { recalled: true } });
  expect(JSON.stringify(result[0])).not.toContain('Drop');
});
it('offers a delete only to the owner of the bot, in a room', () => {
  const agents = [{ agentName: 'golf', ownerEmail: 'ann@example.com' }, { agentName: 'nobody', ownerEmail: null }] as WorkspaceAgent[];
  const can = (over = {}, email = 'ann@example.com') => canDeleteBotMessage(bot('m', 'chat', 'hi', over), agents, email);
  expect(can()).toBe(true);
  expect(can({ messageType: 'approval' })).toBe(true);
  expect(can({ messageType: 'thinking' })).toBe(true);
  expect(can({}, 'Ann@Example.com')).toBe(true);
  expect(can({}, 'bob@example.com')).toBe(false);
  expect(can({ sessionId: 'dm:human:ann@example.com,openagents:golf' })).toBe(false);
  expect(can({ senderAddress: 'openagents:nobody', senderName: 'nobody' })).toBe(false);
  expect(can({ senderAddress: 'openagents:gone', senderName: 'gone' })).toBe(false);
  expect(can({ metadata: { recalled: true } })).toBe(false);
  expect(can({ metadata: { routing_assignment: { message_id: 'x' } } })).toBe(false);
  expect(can({ senderType: 'human', senderAddress: 'human:ann@example.com' })).toBe(false);
});
it('takes the thinking that already carried a reply, and nothing from the run before', () => {
  const reply = bot('reply', 'chat', 'The answer is 42.');
  const all = [bot('old-draft', 'thinking', 'The answer'), bot('old', 'chat', 'Earlier'), bot('thought', 'thinking', 'Read the file first'),
    bot('other', 'thinking', 'The answer', { senderName: 'pixel' }), bot('draft', 'thinking', 'The answer is...'), reply];
  expect(messagesToDelete(reply, all).map(m => m.messageId)).toEqual(['draft', 'reply']);
  expect(messagesToDelete(all[4], all).map(m => m.messageId)).toEqual(['draft']);
});
