// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import type { IssueDetail } from '@/lib/types';
import { IssueProperties } from './issue-properties';

let effectiveRole: 'admin' | 'owner' | 'member';
vi.mock('@/hooks/use-me', () => ({ useMe: () => ({ email: 'ann@acme.test', effectiveRole }) }));
vi.mock('@/lib/workspace-context', () => ({ useWorkspace: () => ({ agents: [] }) }));
vi.mock('@/lib/api', () => ({ workspaceApi: { getTeam: async () => [] } }));
vi.mock('@/lib/i18n', () => ({ useI18n: () => ({ locale: 'en-US' }), useT: () => (key: string) => key }));
vi.mock('@/components/chat/human-avatar', () => ({ HumanAvatar: () => null }));
vi.mock('@/components/agents/agent-avatar', () => ({ AgentAvatar: () => null }));
vi.mock('./issue-label-picker', () => ({ IssueLabelPicker: () => null }));

const issue: IssueDetail = {
  id: 'one',
  title: 'Bot-opened issue',
  description: '',
  created_by: 'openagents:agent-alpha',
  created_at: '2026-12-04T00:00:00Z',
  updated_at: '2026-12-04T00:00:00Z',
  status: 'open',
  assignee: 'human:ben@acme.test',
  assignee_name: 'Ben',
  due_date: '2028-02-29',
  comments: [],
  threads: [],
  participants: [],
};

it.each([
  ['admin', true],
  ['owner', true],
  ['member', false],
] as const)('shows edit controls for an unrelated %s according to their workspace role', async (role, editable) => {
  effectiveRole = role;
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  const host = document.createElement('div');
  document.body.appendChild(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(IssueProperties, { issue, busy: false, update: vi.fn() })));
    expect(host.querySelector('button[aria-labelledby="issue-assignee-one"]') !== null).toBe(editable);
    expect(host.querySelector('button[aria-label^="issues.dueDate:"]') !== null).toBe(editable);
    expect(host.textContent).toContain('Ben');
    expect(host.textContent).toContain('2028-02-29');
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});
