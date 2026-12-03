'use client';

import { CircleDot, Plus } from 'lucide-react';
import { useState } from 'react';
import { useT } from '@/lib/i18n';
import { cn } from '@/lib/utils';
import type { IssueStatus, WorkspaceIssue } from '@/lib/types';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@/components/ui/empty';
import { StatusIcon, statusKeys, statuses } from './issue-ui';

/** No issues at all, or none matching the filters. */
export function IssuesEmpty({ filtered, onCreate }: { filtered: boolean; onCreate: () => void }) {
  const t = useT();
  return (
    <Empty className="mx-auto max-w-sm px-6 py-24">
      <EmptyHeader>
        <EmptyMedia variant="icon">
          <CircleDot />
        </EmptyMedia>
        <EmptyTitle>{t(filtered ? 'issues.noMatches' : 'issues.emptyTitle')}</EmptyTitle>
        <EmptyDescription>{t(filtered ? 'issues.noMatchesHint' : 'issues.emptyDescription')}</EmptyDescription>
      </EmptyHeader>
      {!filtered && (
        <EmptyContent>
          <Button variant="outline" size="sm" onClick={onCreate}>
            <Plus data-icon="inline-start" />
            {t('issues.newIssue')}
          </Button>
        </EmptyContent>
      )}
    </Empty>
  );
}

export type CardMove = { id: string; status: IssueStatus; before: string | null };

export function applyCardMove(issues: WorkspaceIssue[], move: CardMove) {
  const card = issues.find(i => i.id === move.id);
  if (!card) return issues;
  const next = issues.filter(i => i.id !== move.id);
  const anchor = next.findIndex(i => i.id === move.before);
  next.splice(anchor < 0 ? next.length : anchor, 0, { ...card, status: move.status });
  return next;
}

export function IssueBoardColumns({ issues, card, saving, onMove, nextInColumn }: {
  issues: WorkspaceIssue[];
  nextInColumn: Partial<Record<IssueStatus, string>>;
  card: (issue: WorkspaceIssue) => React.ReactNode;
  saving: boolean;
  onMove: (move: CardMove) => void;
}) {
  const t = useT();
  const [drag, setDrag] = useState<string | null>(null);
  const [over, setOver] = useState<Omit<CardMove, 'id'> | null>(null);
  const clear = () => { setDrag(null); setOver(null); };
  return (
    <div className="grid min-h-full w-full gap-3 bg-muted/15 p-4"
      style={{ gridTemplateColumns: `repeat(${statuses.length}, minmax(13rem, 1fr))` }}>
      {statuses.map((value) => {
        const column = issues.filter((issue) => issue.status === value);
        const beforeAt = (e: React.DragEvent<HTMLElement>) => {
          for (const el of e.currentTarget.querySelectorAll<HTMLElement>('[data-card]')) {
            if (el.dataset.card === drag) continue;
            const rect = el.getBoundingClientRect();
            if (e.clientY < rect.top + rect.height / 2) return el.dataset.card!;
          }
          return nextInColumn[value] ?? null;
        };
        return (
          <section key={value} data-status={value}
            className={cn('min-w-0 rounded-md p-1', drag && over?.status === value && 'bg-accent/60')}
            onDragOver={e => {
              if (!drag || saving) return;
              e.preventDefault();
              e.dataTransfer.dropEffect = 'move';
              setOver({ status: value, before: beforeAt(e) });
            }}
            onDrop={e => {
              if (!drag || saving) return;
              e.preventDefault();
              const before = beforeAt(e);
              const from = column.findIndex(i => i.id === drag);
              if (from < 0 || before !== (column[from + 1]?.id ?? nextInColumn[value] ?? null)) {
                onMove({ id: drag, status: value, before });
              }
              clear();
            }}>
            <div className="mb-4 flex items-center gap-2.5 px-1">
              <StatusIcon status={value} />
              <h2 className="text-xs font-medium">{t(statusKeys[value])}</h2>
              <Badge variant="secondary" className="tabular-nums">{column.length}</Badge>
            </div>
            <div className="flex flex-col gap-3">
              {column.map(issue => {
                return <div key={issue.id} data-card={issue.id} draggable={!!issue.can_drag && !saving}
                  className={cn('relative', issue.can_drag && 'cursor-grab', drag === issue.id && 'opacity-50',
                    drag && over?.status === value && over?.before === issue.id && 'before:absolute before:inset-x-0 before:-top-2 before:border-t-2 before:border-primary')}
                  onDragStart={e => {
                    if (!issue.can_drag || saving) { e.preventDefault(); return; }
                    e.dataTransfer.effectAllowed = 'move';
                    e.dataTransfer.setData('text/plain', issue.id);
                    setDrag(issue.id);
                  }}
                  onDragEnd={clear}>{card(issue)}</div>;
              })}
              {!column.length && (
                <Empty className="border border-dashed border-border/60 px-4 py-8">
                  <EmptyDescription className="text-xs">{t('issues.emptyColumn')}</EmptyDescription>
                </Empty>
              )}
            </div>
          </section>
        );
      })}
    </div>
  );
}
