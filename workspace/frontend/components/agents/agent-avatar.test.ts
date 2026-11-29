// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
const state = vi.hoisted(() => ({ agents: [{ agentName: 'nok', avatar: 'https://team.example/v1/pictures/abc.jpg' }] as { agentName: string; avatar: string | null }[] }));
vi.mock('@/lib/agent-pictures', () => ({ useAgentPicture: (name: string) => state.agents.find(a => a.agentName === name)?.avatar }));
import { AgentAvatar, pictureOf } from './agent-avatar';
import { HumanAvatarFace } from '@/components/chat/human-avatar-face';
vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);

it('reads a picture value: an image, a beam from another seed, or the default', () => {
  expect(pictureOf('https://team.example/v1/pictures/a.jpg')).toEqual({ url: 'https://team.example/v1/pictures/a.jpg' });
  expect(pictureOf('beam:nok-7')).toEqual({ seed: 'nok-7' });
  expect(pictureOf('beam:')).toBeNull();
  expect(pictureOf('🚀')).toBeNull();
  expect(pictureOf(null)).toBeNull();
});

it('draws a bot\'s uploaded picture from the workspace, and a beam seed when it has one', async () => {
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(React.createElement(AgentAvatar, { name: 'nok' })));
    expect(host.querySelector('img')?.getAttribute('src')).toBe('https://team.example/v1/pictures/abc.jpg');
    await act(async () => root.render(React.createElement(AgentAvatar, { name: 'nok', avatar: 'beam:other' })));
    expect(host.querySelector('img')).toBeNull(); expect(host.querySelector('svg')).not.toBeNull();
    await act(async () => root.render(React.createElement(HumanAvatarFace, { seed: 'a@b.c', url: 'beam:a-2' })));
    expect(host.querySelector('img')).toBeNull(); expect(host.querySelector('svg')).not.toBeNull();
  } finally { await act(async () => root.unmount()); host.remove(); }
});
