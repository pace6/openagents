// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

vi.mock('@/lib/i18n', () => ({ useT: () => (key: string) => key }));
vi.mock('@/lib/workspace-context', () => ({ useWorkspace: () => ({ currentUser: { id: 'ann@example.com', isAuthenticated: true } }) }));
vi.mock('./message-reactions', () => ({ MessageReactionsProvider: ({ children }: { children: React.ReactNode }) => children, RecallMessageButton: () => null }));
vi.mock('./use-chat-scroll', () => ({ useChatScroll: () => ({}) }));
vi.mock('./use-message-target', () => ({ useMessageTarget: () => ({}), useScrollToTarget: () => {} }));
vi.mock('./chat-message', () => ({ ChatMessage: () => null }));
vi.mock('./working-bubble', () => ({ WorkingBubble: () => null }));
vi.mock('@/components/agents/agent-avatar', () => ({ AgentAvatar: () => null }));
vi.mock('@tanstack/react-virtual', () => ({ useVirtualizer: ({ count }: { count: number }) => ({ getTotalSize: () => 1000, measureElement: () => {},
  getVirtualItems: () => Array.from({ length: count }, (_, index) => ({ index, start: 0 })) }) }));
import type { WorkspaceMessage } from '@/lib/types';
import { ChatMessages } from './chat-messages';

let host: HTMLDivElement, root: Root;
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

it('keeps the activity open when its first step is deleted', async () => {
  const step = (id: string, metadata = {}) => ({ messageId: id, sessionId: 'general', senderType: 'agent', senderName: 'golf',
    messageType: 'status', content: `**Running:** \`${id}\``, metadata }) as unknown as WorkspaceMessage;
  const render = (messages: WorkspaceMessage[]) => act(async () => root.render(React.createElement(ChatMessages, { messages })));
  const trigger = () => host.querySelector<HTMLButtonElement>('[data-slot="trace-collapsible-trigger"]')!;

  await render([step('one'), step('two')]);
  expect(trigger().getAttribute('aria-expanded')).toBe('false');
  await act(async () => trigger().click());
  expect(trigger().getAttribute('aria-expanded')).toBe('true');

  await render([step('one', { recalled: true }), step('two')]);
  expect(host.querySelector('[data-message-id="steps-two"]')).not.toBeNull();
  expect(trigger().getAttribute('aria-expanded')).toBe('true');
  await act(async () => trigger().click());
  expect(trigger().getAttribute('aria-expanded')).toBe('false');
});
