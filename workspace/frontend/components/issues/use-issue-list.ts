'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { workspaceApi } from '@/lib/api';
import { useLiveStream } from '@/lib/live-stream-context';
import type { IssueStatus, WorkspaceIssue } from '@/lib/types';
import { errorMessage } from './issue-ui';
import type { IssueStatusFilter } from './issues-toolbar';

interface IssueListFilters {
  kanban: boolean;
  status: IssueStatusFilter;
  query: string;
  assignee: string;
  boardId: string;
}

/**
 * Loads pages for the filters and drops
 * responses that a newer request (or a local delete) has overtaken.
 */
export function useIssueList({ status, query, assignee, boardId, kanban }: IssueListFilters) {
  const activeOnly = !kanban && (status === 'all' || status === 'mine');
  const live = useLiveStream();
  const [issues, setIssues] = useState<WorkspaceIssue[]>([]);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [nextInColumn, setNextInColumn] = useState<Partial<Record<IssueStatus, string>>>({});
  const [revision, setRevision] = useState(0);
  const [pages, setPages] = useState(1);
  const requestVersion = useRef(0);
  const reload = useCallback(() => setRevision((v) => v + 1), []);
  /** Clear the list before a filter or board change so stale rows don't flash. */
  const resetList = useCallback(() => { setIssues([]); setNextOffset(null); setNextInColumn({}); setPages(1); }, []);
  /** Drop a poll in flight: it may still list a just-deleted issue. */
  const invalidate = useCallback(() => { ++requestVersion.current; }, []);

  // <Activity> re-runs this when Issues is shown again with the same filters:
  // refresh in the background instead of flipping back into a loading state.
  const loadedFor = useRef<string | null>(null);
  useEffect(() => {
    let active = true;
    const loadKey = JSON.stringify([status, activeOnly, query, assignee, pages, boardId, kanban]);
    if (loadedFor.current !== loadKey) setLoading(true);
    let lastLoad = 0;
    const load = async () => {
      const version = ++requestVersion.current;
      try {
        const batches = await Promise.all(
          Array.from({ length: pages }, (_, page) =>
            workspaceApi.listIssues({
              status: status === 'all' || status === 'mine' ? undefined : status,
              assignedToMe: status === 'mine',
              assignee: assignee || undefined,
              activeOnly,
              kanban,
              query,
              board: boardId,
              offset: page * 100,
            }),
          ),
        );
        const result = {
          issues: Array.from(new Map(batches.flatMap((batch) => batch.issues).map((issue) => [issue.id, issue])).values()),
          next_offset: batches.at(-1)!.next_offset,
        };
        if (!active || version !== requestVersion.current) return;
        setIssues(result.issues);
        setNextOffset(result.next_offset);
        setNextInColumn(batches.at(-1)!.next_in_column ?? {});
        lastLoad = Date.now();
        setError('');
        loadedFor.current = loadKey;
        return true;
      } catch (e) {
        if (active && version === requestVersion.current) setError(errorMessage(e));
      } finally {
        if (active && version === requestVersion.current) setLoading(false);
      }
    };
    let lastVersion: string | undefined;
    let probing = false;
    const pollingBoard = kanban && live.state !== 'live';
    const refresh = async () => {
      if (kanban && document.hidden) return;
      if (!pollingBoard) { await load(); return; }
      if (probing) return;
      probing = true;
      try {
        const version = await workspaceApi.boardVersion(boardId);
        // Count and newest timestamp are inexpensive hints. Periodically
        // refresh even if an older transaction committed behind that timestamp.
        if (active && (version !== lastVersion || !lastLoad || Date.now() - lastLoad >= 120000)) {
          if (await load()) lastVersion = version;
        }
      } catch {
        if (active && (!lastLoad || Date.now() - lastLoad >= 120000)) await load();
      } finally { probing = false; }
    };
    const debounce = setTimeout(refresh, 200);
    let debounceWake: ReturnType<typeof setTimeout>;
    const wake = () => {
      if (document.hidden) return;
      clearTimeout(debounceWake); debounceWake = setTimeout(load, 100);
    };
    const offWake = kanban && live.stream?.onWake(topics => { if (topics.includes('issues')) wake(); });
    const offSync = kanban && live.stream?.onResync(wake);
    const interval = kanban && live.state === 'live' ? undefined : setInterval(refresh, kanban ? 5000 : 15000);
    if (kanban) document.addEventListener('visibilitychange', wake);
    return () => {
      active = false;
      clearTimeout(debounce);
      clearInterval(interval);
      if (kanban) document.removeEventListener('visibilitychange', wake);
      clearTimeout(debounceWake);
      if (offWake) offWake();
      if (offSync) offSync();
    };
  }, [status, activeOnly, query, assignee, revision, pages, boardId, kanban, live.stream, live.state]);

  return { issues, setIssues, error, loading, nextOffset, nextInColumn, setNextOffset, setPages, reload, resetList, invalidate };
}
