'use strict';

/**
 * A tool call's status line and the model's thinking leave the machine with
 * this agent's own secrets masked: everyone in the room reads them.
 *
 * Run: node --test test/progress-secrets.test.js
 */

const { describe, it } = require('node:test');
const assert = require('node:assert/strict');

const BaseAdapter = require('../src/adapters/base');

const KEY = 'or-key-' + 'q7Zp'.repeat(6);

function makeAdapter() {
  const sent = [];
  const a = new BaseAdapter({
    workspaceId: 'w', channelName: 'general', token: 'workspace-token-123', agentName: 'a',
    endpoint: 'http://127.0.0.1:0', agentEnv: { OPENROUTER_API_KEY: KEY, HOME: '/home/a' },
  });
  a._log = () => {};
  a.client = { sendMessage: async (_ws, _ch, _tok, content, opts) => { sent.push({ content, type: opts.messageType }); } };
  return { a, sent };
}

describe('progress text', () => {
  it('masks a known secret in a status line', async () => {
    const { a, sent } = makeAdapter();
    await a.sendStatus('general', `Bash › curl -H "x-key: ${KEY}" https://openrouter.ai/api/v1/models`);
    assert.equal(sent.length, 1);
    assert.ok(!sent[0].content.includes(KEY));
    assert.match(sent[0].content, /\[REDACTED\]/);
  });

  it('masks the workspace token in thinking', async () => {
    const { a, sent } = makeAdapter();
    await a.sendThinking('general', 'I will pass workspace-token-123 to the script');
    assert.equal(sent[0].type, 'thinking');
    assert.ok(!sent[0].content.includes('workspace-token-123'));
  });

  it('leaves prose that only names a variable', async () => {
    const { a, sent } = makeAdapter();
    await a.sendStatus('general', 'set OPENROUTER_API_KEY in the agent settings, then the token limit applies');
    assert.equal(sent[0].content, 'set OPENROUTER_API_KEY in the agent settings, then the token limit applies');
  });
});
