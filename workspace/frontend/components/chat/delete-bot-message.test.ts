// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

vi.mock('@/lib/i18n', () => ({ useT: () => (key: string) => key }));
vi.mock('@/lib/workspace-context', () => ({ useWorkspace: () => ({ workspaceId: 'w', currentUser: { id: 'ann@example.com', isAuthenticated: true } }) }));
vi.mock('@/hooks/use-me', () => ({ useMe: () => ({ me: null }) }));
vi.mock('./markdown-content', () => ({ MarkdownContent: ({ content }: { content: string }) => React.createElement('div', null, content) }));
vi.mock('./copy-message-link', () => ({ CopyMessageLink: () => null }));
vi.mock('./agent-message-access', () => ({ AgentOwnershipBadge: () => null, AgentSharingAction: () => null }));
vi.mock('./message-audience', () => ({ CompletionAudience: () => null }));
vi.mock('./approval-card', () => ({ ApprovalCard: () => React.createElement('div', { 'data-card': '' }) }));
vi.mock('@/components/artifacts/message-artifacts', () => ({ MessageArtifacts: () => null }));
vi.mock('@/components/agents/agent-avatar', () => ({ AgentAvatar: () => null }));
import { DialogsProvider } from '@/components/ui/dialogs-provider';
import type { WorkspaceMessage } from '@/lib/types';
import { AgentMessageRow, type AgentMessageRowProps } from './agent-message-row';
import { IntermediateSteps } from './intermediate-steps';

let host: HTMLDivElement, root: Root;
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

const message = (id: string, messageType = 'chat', content = 'wrong', metadata = {}) => ({ messageId: id, senderType: 'agent', senderName: 'golf',
  senderAddress: 'openagents:golf', messageType, content, sessionId: 'general', metadata }) as unknown as WorkspaceMessage;
const row = (over: Partial<AgentMessageRowProps>) => act(async () => root.render(React.createElement(DialogsProvider, { children:
  React.createElement(AgentMessageRow, { message: message('m'), agents: [], agentNames: [], agentLabels: {}, humanNames: {}, timestamp: null,
    attachments: [], approval: null, handoff: null, displayContent: 'wrong', yumiWelcome: false, isLast: false, ...over }) })));
const deletes = () => host.querySelectorAll<HTMLButtonElement>('[aria-label="messageReply.delete"]');
const confirm = async () => {
  await act(async () => { await vi.waitFor(() => expect(document.querySelector('[role="dialog"], [role="alertdialog"]')).not.toBeNull()); });
  expect(document.body.textContent).toContain('messageReply.deleteDescription');
  await act(async () => Array.from(document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button, [role="alertdialog"] button'))
    .find(button => button.textContent === 'messageReply.delete')!.click());
};

it('deletes a reply once confirmed, and offers nothing to a person who does not own the bot', async () => {
  const remove = vi.fn().mockResolvedValue(undefined);
  await row({});
  expect(deletes()).toHaveLength(0);
  await row({ onDelete: remove });
  await act(async () => deletes()[0].click());
  expect(remove).not.toHaveBeenCalled();
  await confirm();
  expect(remove).toHaveBeenCalledWith(expect.objectContaining({ messageId: 'm' }));
});

it('offers the delete on an approval card', async () => {
  await row({ approval: { id: 'a' } as never, message: message('card', 'approval'), onDelete: vi.fn() });
  expect(host.querySelector('[data-card]')).not.toBeNull();
  expect(deletes()).toHaveLength(1);
});

it('shows a deleted message as recalled, with no menu', async () => {
  await row({ message: message('m', 'chat', '', { recalled: true }), displayContent: '', onDelete: undefined, onReply: vi.fn(), onSaveKnowledge: vi.fn() });
  expect(host.textContent).toContain('messageReply.recalled');
  expect(host.querySelectorAll('button')).toHaveLength(0);
});

it('deletes one step, and a task list with the older ones behind it', async () => {
  const remove = vi.fn().mockResolvedValue(undefined);
  const todo = (id: string) => message(id, 'todos', 'todos', { todos: [{ content: id, status: 'completed' }] });
  const steps = [todo('t1'), message('s1', 'status', '**Running:** `ls`'), todo('t2')];
  const render = (canDelete: boolean) => act(async () => root.render(React.createElement(DialogsProvider, { children:
    React.createElement(IntermediateSteps, { steps, canDelete: () => canDelete, onDelete: remove }) })));
  await render(false);
  await act(async () => host.querySelector<HTMLButtonElement>('[data-slot="trace-collapsible-trigger"]')!.click());
  expect(deletes()).toHaveLength(0);
  await render(true);
  expect(deletes()).toHaveLength(2);
  await act(async () => deletes()[0].click());
  await confirm();
  expect(remove).toHaveBeenLastCalledWith([steps[1]]);
  await act(async () => deletes()[1].click());
  await confirm();
  expect(remove).toHaveBeenLastCalledWith([steps[0], steps[2]]);
});
