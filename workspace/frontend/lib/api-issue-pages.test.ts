import { afterEach, expect, it, vi } from 'vitest';
import { workspaceApi } from './api';

afterEach(() => vi.unstubAllGlobals());

it('reads separate status pages when a v52 node ignores per_column', async () => {
  const ok = (data: unknown) => new Response(JSON.stringify({ code: 0, data }));
  const mock = vi.fn(async (path: string) => {
    const q = new URL(path, 'http://localhost').searchParams;
    expect(q.get('board')).toBe('sales');
    expect(q.get('offset')).toBe('100');
    expect(q.get('q')).toBe('lead');
    if (!q.get('status')) return ok({ issues: [{ id: 'wrong-global-page' }], next_offset: 200 });
    expect(q.get('limit')).toBe('101');
    return ok({ issues: q.get('status') === 'closed' ? Array.from({length:101}, (_, i) => ({id: 'c'+i}))
      : q.get('status') === 'open' ? [{id:'open-card'}] : [], next_offset:null });
  });
  vi.stubGlobal('fetch', mock);
  const result = await workspaceApi.listIssues({board:'sales', kanban:true, query:'lead', offset:100});
  expect(mock).toHaveBeenCalledTimes(6);
  expect(result.issues).toHaveLength(101);
  expect(result.issues[0].id).toBe('open-card');
  expect(result.next_in_column).toEqual({closed:'c100'});
  expect(result.next_offset).toBe(200);
});
