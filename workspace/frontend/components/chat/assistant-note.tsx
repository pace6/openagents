'use client';

import { useEffect, useState } from 'react';
import { Send } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/responsive-dialog';
import { Textarea } from '@/components/ui/textarea';
import { workspaceApi } from '@/lib/api';
import { useT } from '@/lib/i18n';
import { mergeAssistantReceipts, type AssistantReceipts } from '@/lib/message-merge';

type Bot = { name: string; display_name: string };
export function useAssistantReceipts(value: unknown) {
  const [submitted, setSubmitted] = useState<AssistantReceipts>();
  return {
    receipts: mergeAssistantReceipts(submitted, value as AssistantReceipts | undefined),
    onSent: setSubmitted,
  };
}

export function AssistantNote({ messageId, onSent }: { messageId: string; onSent: (receipts: AssistantReceipts) => void }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const [bots, setBots] = useState<Bot[]>([]);
  const [chosen, setChosen] = useState('');
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function show() {
    if (open || busy) return;
    setOpen(true);
    setBusy(true);
    setBots([]);
    setChosen('');
    setNote(t('assistantNote.defaultNote'));
    setError('');
    try {
      const result = await workspaceApi.assistantCandidates(messageId);
      setBots(result.bots);
      if (result.bots.length === 1) setChosen(result.bots[0].name);
    } catch {
      setError(t('assistantNote.loadError'));
    } finally {
      setBusy(false);
    }
  }

  async function send() {
    if (busy || !chosen || !note.trim()) return;
    setBusy(true);
    setError('');
    try {
      const { assistant_agents: receipts } = await workspaceApi.sendAssistantNote(messageId, chosen, note);
      onSent(receipts);
      setOpen(false);
    } catch {
      setError(t('assistantNote.sendError'));
    } finally {
      setBusy(false);
    }
  }

  return <>
    <Button variant="ghost" size="icon-xs" aria-label={t('assistantNote.title')} title={t('assistantNote.title')} onClick={() => void show()}><Send /></Button>
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t('assistantNote.title')}</DialogTitle>
          <DialogDescription>{t('assistantNote.description')}</DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-3">
          <label className="block">{t('assistantNote.assistant')}
            <select className="mt-1 block w-full rounded-md border bg-background p-2" value={chosen} disabled={busy} onChange={event => setChosen(event.target.value)}>
              <option value="">{t('assistantNote.choose')}</option>
              {bots.map(bot => <option key={bot.name} value={bot.name}>{bot.display_name}</option>)}
            </select>
          </label>
          <label className="block">{t('assistantNote.note')}<Textarea maxLength={4000} value={note} onChange={event => setNote(event.target.value)} /></label>
          {!busy && !error && !bots.length && <p>{t('assistantNote.empty')}</p>}
          {error && <p role="alert">{error}</p>}
        </DialogBody>
        <DialogFooter><Button disabled={busy || !chosen || !note.trim()} onClick={() => void send()}>{t('assistantNote.send')}</Button></DialogFooter>
      </DialogContent>
    </Dialog>
  </>;
}

export function AssistantChips({ value: entries }: { value: AssistantReceipts | undefined }) {
  const t = useT();
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    let next = Infinity;
    for (const state of Object.values(entries ?? {})) {
      if (!state.delivered && !state.missed && state.pending_until > now) {
        next = Math.min(next, state.pending_until);
      }
    }
    if (!Number.isFinite(next)) return;
    const timer = setTimeout(() => setNow(Date.now()), Math.max(0, next - Date.now()));
    return () => clearTimeout(timer);
  }, [entries, now]);
  if (!entries) return null;
  return <div className="flex flex-wrap gap-1">{Object.entries(entries).map(([name, state]) =>
    <span key={name} className="rounded-full bg-muted px-2 py-0.5 text-xs">→ {state.display_name || name}
      {!state.delivered && <span className="text-muted-foreground">
        {' · '}{t(state.missed || state.pending_until <= now ? 'assistantNote.missed' : 'assistantNote.pending')}
      </span>}
    </span>,
  )}</div>;
}
