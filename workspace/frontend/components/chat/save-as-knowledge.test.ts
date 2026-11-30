// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
const mocks = vi.hoisted(() => ({ getReactions: vi.fn(), setReaction: vi.fn() }));
vi.mock('@/lib/api', () => ({ workspaceApi: mocks }));
vi.mock('@/hooks/use-me', () => ({ useMe: () => ({ email: 'me@example.com' }) }));
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/lib/i18n', () => ({ useT: () => (key: string) => key }));
vi.mock('@/lib/workspace-context', () => ({ useWorkspace: () => ({ currentUser: { id: 'me@example.com' }, agents: [] }) }));
vi.mock('./markdown-content', () => ({ MarkdownContent: () => null }));
vi.mock('./copy-message-link', () => ({ CopyMessageLink: () => null }));
vi.mock('./agent-message-access', () => ({ AgentOwnershipBadge: () => null, AgentSharingAction: () => null }));
vi.mock('./message-audience', () => ({ CompletionAudience: () => null }));
vi.mock('@/components/artifacts/message-artifacts', () => ({ MessageArtifacts: () => null }));
vi.mock('@/components/agents/agent-avatar', () => ({ AgentAvatar: () => null }));
import { AgentMessageRow, type AgentMessageRowProps } from './agent-message-row';
import { MessageReactionsProvider } from './message-reactions';

let host: HTMLDivElement, root: Root;
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  vi.clearAllMocks(); mocks.getReactions.mockResolvedValue({});
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

const message = { messageId: 'evt-1', senderType: 'agent', senderName: 'coder', senderAddress: 'openagents:coder',
  messageType: 'chat', content: 'The pool made p95 worse.', sessionId: 'thread', metadata: {} } as never;
const props = (over: Partial<AgentMessageRowProps> = {}): AgentMessageRowProps => ({
  message, agents: [], agentNames: [], agentLabels: {}, humanNames: {}, timestamp: null, attachments: [],
  approval: null, handoff: null, displayContent: 'The pool made p95 worse.', yumiWelcome: false, isLast: false, ...over,
});
const saveButton = () => host.querySelector<HTMLButtonElement>('[aria-label="reactions.saveKnowledge"]');

it('asks the agent to save its own message', async () => {
  const save = vi.fn();
  await act(async () => root.render(React.createElement(AgentMessageRow, props({ onSaveKnowledge: save }))));
  await act(async () => saveButton()!.click());
  expect(save).toHaveBeenCalledWith(message);
});

it('offers no save for an empty, pending or read-only message', async () => {
  await act(async () => root.render(React.createElement(AgentMessageRow, props())));
  expect(saveButton()).toBeNull();
  await act(async () => root.render(React.createElement(AgentMessageRow, props({ onSaveKnowledge: vi.fn(), displayContent: ' ' }))));
  expect(saveButton()).toBeNull();
  await act(async () => root.render(React.createElement(AgentMessageRow, props({
    onSaveKnowledge: vi.fn(), message: { ...(message as object), messageId: 'optimistic-1' } as never,
  }))));
  expect(saveButton()).toBeNull();
});

it('gives a bot message the hover menu a person’s has, with its reactions and its own actions in it', async () => {
  const reply = vi.fn();
  mocks.getReactions.mockResolvedValue({ 'evt-1': [{ emoji: '👍', count: 2, mine: false }] });
  await act(async () => root.render(React.createElement(MessageReactionsProvider, { messages: [message],
    children: React.createElement(AgentMessageRow, props({ onReply: reply, onSaveKnowledge: vi.fn() })) })));
  expect(mocks.getReactions).toHaveBeenCalledWith(['evt-1']);
  const add = host.querySelector<HTMLButtonElement>('[aria-label="reactions.add"]')!;
  expect(add).not.toBeNull();
  const menu = add.parentElement!;
  expect(menu.className).toContain('absolute top-1 right-0');
  expect(menu.className).toContain('group-hover/message:opacity-100');
  expect(menu.contains(host.querySelector('[aria-label="reactions.reply"]'))).toBe(true);
  expect(menu.contains(saveButton())).toBe(true);
  expect(menu.contains(host.querySelector('[data-copy-message]'))).toBe(true);
  expect(host.querySelector('[aria-label="reactions.count"]')?.textContent).toBe('👍 2');
  expect(host.querySelector('[aria-label="messageReply.recall"]')).toBeNull();
  await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="reactions.reply"]')!.click());
  expect(reply).toHaveBeenCalledWith(message);
});

it('keeps Acenta starter cards available after a reply and opens assistant setup', async () => {
  const send = vi.fn();
  const welcome = {
    ...(message as object),
    senderName: 'acenta-1a2b3c4d',
    metadata: { acenta_welcome: true, suggestions: ['Help me find a job', 'Be my personal assistant'] },
  } as never;
  const render = (isLast: boolean) => act(async () => root.render(React.createElement(
    AgentMessageRow, props({ message: welcome, isLast, onSuggestion: send }),
  )));
  const buttonWith = (text: string) => Array.from(host.querySelectorAll('button')).find(button => button.textContent?.includes(text));
  await render(true);
  await act(async () => buttonWith('Be my personal assistant')!.click());
  await act(async () => buttonWith('connect.acentaAssistantCalendar')!.click());
  expect(send).toHaveBeenCalledWith(expect.stringContaining('calendar export'));
  await render(false);
  expect(buttonWith('Help me find a job')).toBeDefined();
  expect(buttonWith('connect.acentaAssistantCalendar')).toBeDefined();
});
