'use client';
/**
 * Connect a bot that brings its own routines (Erawan OPS first) with a one-time pairing code,
 * then choose which of its routines the team takes and the room each reports to.
 * The bot runs its routines on its own side; the Workspace only posts what it reports.
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { CardContent } from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
import { Field, FieldDescription, FieldLabel } from '@/components/ui/field';
import { Spinner } from '@/components/ui/spinner';
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { useCopyToClipboard } from '@/hooks/use-copy-to-clipboard';
import { useT } from '@/lib/i18n';
import { workspaceApi } from '@/lib/api';
import { useWorkspace } from '@/lib/workspace-context';
import type { BotRoutineItem, LinkedBot, PairingCode } from '@/lib/types';

const POLL_MS = 3000;
const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

type Room = { name: string; title: string };
type Choice = { taken: boolean; room: string | null };

/** "0 9 * * *" → "Every day 09:00, Bangkok"; anything else stays as the bot wrote it. */
function useScheduleText() {
  const t = useT();
  return useCallback((routine: BotRoutineItem) => {
    const [minute, hour, dom, month, dow] = routine.schedule.cron.split(/\s+/);
    const place = (routine.schedule.timezone || 'UTC').split('/').pop()?.replace(/_/g, ' ');
    if (!/^\d+$/.test(minute ?? '') || !/^\d+$/.test(hour ?? '') || dom !== '*' || month !== '*') {
      return `${routine.schedule.cron} · ${place}`;
    }
    const time = `${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`;
    let text = `${routine.schedule.cron}`;
    if (dow === '*') text = t('connect.botLinkEveryDay', { time });
    else if (dow === '1-5') text = t('connect.botLinkWeekdays', { time });
    else if (/^[0-7]$/.test(dow)) text = t('connect.botLinkEveryWeekday', { day: DAYS[Number(dow) % 7], time });
    return `${text}, ${place}`;
  }, [t]);
}

function useRooms(): Room[] {
  const { sessions } = useWorkspace();
  return useMemo(() => sessions
    .filter((s) => s.status === 'active' && !s.sessionId.startsWith('dm:') && !s.sessionId.startsWith('routines:'))
    .sort((a, b) => (b.lastEventAt ?? 0) - (a.lastEventAt ?? 0))
    .map((s) => ({ name: s.sessionId, title: s.title })), [sessions]);
}

function RoomSelect({ rooms, value, onChange, disabled, className }: {
  rooms: Room[]; value: string | null; onChange: (room: string) => void; disabled?: boolean; className?: string;
}) {
  // A room the list does not hold (archived since) still shows by its name.
  const known = value && !rooms.some((r) => r.name === value) ? [{ name: value, title: value }, ...rooms] : rooms;
  return (
    <Select value={value ?? undefined} onValueChange={onChange} disabled={disabled}>
      <SelectTrigger className={className ?? 'h-9 w-full'}><SelectValue /></SelectTrigger>
      <SelectContent>
        <SelectGroup>
          {known.map((r) => <SelectItem key={r.name} value={r.name}>{r.title}</SelectItem>)}
        </SelectGroup>
      </SelectContent>
    </Select>
  );
}

function left(expiresAt: string, now: number) {
  const seconds = Math.max(0, Math.round((new Date(expiresAt).getTime() - now) / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
}

export function BotLinkSetup({ label, legacyAgent, canUseKey, onUseKey }: {
  /** The bot's name as people know it, e.g. "Erawan OPS". */
  label: string;
  /** An agent of this kind already here by key: the code reconnects it instead of adding another. */
  legacyAgent?: string | null;
  canUseKey?: boolean;
  onUseKey?: () => void;
}) {
  const t = useT();
  const rooms = useRooms();
  const [bots, setBots] = useState<LinkedBot[] | null>(null);
  const [room, setRoom] = useState<string | null>(null);
  const [code, setCode] = useState<PairingCode | null>(null);
  const [expired, setExpired] = useState(false);
  const [minting, setMinting] = useState(false);
  const [justLinked, setJustLinked] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const { isCopied, copyToClipboard } = useCopyToClipboard();

  const load = useCallback(async () => {
    try {
      setBots(await workspaceApi.listLinkedBots());
    } catch {
      setBots((current) => current ?? []);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    if (!room && rooms[0]) setRoom(rooms[0].name);
  }, [room, rooms]);

  // Wait for the bot to redeem the code.
  useEffect(() => {
    if (!code || expired) return;
    const tick = setInterval(() => setNow(Date.now()), 1000);
    const poll = setInterval(async () => {
      try {
        const status = await workspaceApi.getBotPairingCodeStatus(code.code);
        if (status.redeemed && status.agentName) {
          setJustLinked(status.agentName);
          setCode(null);
          await load();
        } else if (status.expired) {
          setExpired(true);
        }
      } catch { /* try again on the next tick */ }
    }, POLL_MS);
    return () => { clearInterval(tick); clearInterval(poll); };
  }, [code, expired, load]);

  // Just linked: the bot sends its routines right after, maybe in more than one go; keep the list fresh until Done.
  useEffect(() => {
    if (!justLinked) return;
    const poll = setInterval(() => { void load(); }, POLL_MS);
    return () => clearInterval(poll);
  }, [justLinked, load]);

  const mint = async () => {
    setMinting(true);
    try {
      const minted = await workspaceApi.createBotPairingCode(
        legacyAgent ? { reconnect: legacyAgent, room: room ?? undefined } : { room: room ?? undefined },
      );
      setExpired(false);
      setNow(Date.now());
      setCode(minted);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setMinting(false);
    }
  };

  if (bots === null) {
    return <CardContent className="flex justify-center py-8"><Spinner /></CardContent>;
  }

  const connected = bots.filter((b) => b.connected);
  if (connected.length > 0 && !code) {
    return (
      <>
        {connected.map((bot) => (
          <LinkedBotRoutines key={bot.agentName} bot={bot} rooms={rooms} fresh={bot.agentName === justLinked}
            onChanged={load} onDone={() => setJustLinked(null)} />
        ))}
      </>
    );
  }

  if (code) {
    return (
      <CardContent className="flex flex-col gap-4">
        <Field>
          <FieldLabel>{t('connect.botLinkCode')}</FieldLabel>
          <div className="flex items-center gap-3">
            <span className="font-mono text-2xl font-semibold tracking-[0.12em]">{code.code}</span>
            <Button variant="outline" size="sm" onClick={() => copyToClipboard(code.code)}>
              {isCopied ? t('connect.botLinkCopied') : t('connect.botLinkCopy')}
            </Button>
          </div>
          <FieldDescription>{t('connect.botLinkPasteWhere')}</FieldDescription>
        </Field>
        {expired ? (
          <div className="flex items-center justify-between gap-3 rounded-lg bg-muted px-3 py-2.5 text-sm">
            <span className="text-muted-foreground">{t('connect.botLinkExpired')}</span>
            <Button size="sm" onClick={mint} disabled={minting}>{t('connect.botLinkNewCode')}</Button>
          </div>
        ) : (
          <div className="flex items-center gap-2 rounded-lg bg-muted px-3 py-2.5 text-sm text-muted-foreground">
            <Spinner className="size-3.5" />
            {t('connect.botLinkWaiting', { name: label, left: left(code.expiresAt, now) })}
          </div>
        )}
        <Button variant="ghost" size="sm" className="self-end" onClick={() => { setCode(null); setExpired(false); }}>
          {t('connect.botLinkCancel')}
        </Button>
      </CardContent>
    );
  }

  return (
    <CardContent className="flex flex-col gap-4">
      {legacyAgent && <p className="text-sm text-muted-foreground">{t('connect.botLinkReconnectHint', { name: label })}</p>}
      <Field>
        <FieldLabel>{t('connect.botLinkRoom')}</FieldLabel>
        <RoomSelect rooms={rooms} value={room} onChange={setRoom} />
        <FieldDescription>{t('connect.botLinkRoomHint', { name: label })}</FieldDescription>
      </Field>
      <Button onClick={mint} disabled={minting || !room} className="w-full" size="sm">
        {minting && <Spinner data-icon="inline-start" />}
        {legacyAgent ? t('connect.botLinkReconnect') : t('connect.botLinkGetCode')}
      </Button>
      {canUseKey && onUseKey && (
        <Button variant="link" size="xs" className="h-auto self-start px-0 text-muted-foreground" onClick={onUseKey}>
          {t('connect.botLinkUseKey')}
        </Button>
      )}
    </CardContent>
  );
}

function LinkedBotRoutines({ bot, rooms, fresh, onChanged, onDone }: {
  bot: LinkedBot; rooms: Room[]; fresh: boolean; onChanged: () => Promise<void>; onDone: () => void;
}) {
  const t = useT();
  const schedule = useScheduleText();
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const [saving, setSaving] = useState(false);
  const [confirming, setConfirming] = useState(false);

  const choiceOf = (r: BotRoutineItem): Choice => choices[r.key] ?? { taken: r.taken, room: r.room ?? bot.firstRoom };
  const changed = bot.routines.filter((r) => {
    const c = choices[r.key];
    return c && (c.taken !== r.taken || c.room !== (r.room ?? bot.firstRoom) || (r.pending && c.taken));
  });
  const taken = bot.routines.filter((r) => choiceOf(r).taken).length;
  const roomTitle = rooms.find((r) => r.name === bot.firstRoom)?.title ?? bot.firstRoom ?? '';

  const save = async () => {
    setSaving(true);
    try {
      // A new routine left unticked is still a choice: the team saw it and left it.
      const pendingLeft = bot.routines.filter((r) => r.pending && !choices[r.key]);
      for (const r of [...changed, ...pendingLeft]) {
        const c = choiceOf(r);
        await workspaceApi.chooseBotRoutine(bot.agentName, r.key, { taken: c.taken, room: c.room ?? undefined });
      }
      setChoices({});
      await onChanged();
      toast.success(t('connect.botLinkSaved'));
      onDone();
    } catch (err) {
      toast.error(err instanceof Error && err.message ? err.message : t('connect.botLinkSaveFailed'));
    } finally {
      setSaving(false);
    }
  };

  const disconnect = async () => {
    try {
      await workspaceApi.disconnectBot(bot.agentName);
      await onChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    }
  };

  const connectedOn = bot.connectedAt
    ? new Date(bot.connectedAt).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })
    : '';

  return (
    <CardContent className="flex flex-col gap-4">
      <p className="text-sm text-muted-foreground">
        {fresh
          ? t('connect.botLinkConnected', { name: bot.displayName, room: roomTitle })
          : t('connect.botLinkConnectedOn', { date: connectedOn, taken, total: bot.routines.length })}
      </p>

      {bot.routines.length === 0 ? (
        <div className="flex items-center gap-2 rounded-lg bg-muted px-3 py-2.5 text-sm text-muted-foreground">
          {fresh && <Spinner className="size-3.5" />}
          {fresh ? t('connect.botLinkWaitingRoutines', { name: bot.displayName }) : t('connect.botLinkNoRoutines', { name: bot.displayName })}
        </div>
      ) : (
        <div className="flex flex-col gap-1.5">
          <span className="text-xs font-medium uppercase tracking-wider text-muted-foreground">
            {t('connect.botLinkRoutines', { count: bot.routines.length })}
          </span>
          <div className="divide-y rounded-lg border">
            {bot.routines.map((r) => {
              const c = choiceOf(r);
              const run = r.lastRun;
              const status = run ? t(run.status === 'ok' ? 'connect.botLinkStatusOk' : run.status === 'failed' ? 'connect.botLinkStatusFailed' : 'connect.botLinkStatusMissed') : null;
              const when = run?.dueAt ? new Date(run.dueAt).toLocaleString('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';
              return (
                <div key={r.key} className="flex items-center gap-3 px-3 py-2.5">
                  <Checkbox id={`bot-routine-${r.key}`} checked={c.taken}
                    onCheckedChange={(v) => setChoices((all) => ({ ...all, [r.key]: { ...c, taken: v === true } }))} />
                  <label htmlFor={`bot-routine-${r.key}`} className="min-w-0 flex-1 cursor-pointer">
                    <div className="flex items-center gap-1.5 text-sm font-medium">
                      <span className="truncate">{r.name}</span>
                      {r.pending && <Badge variant="secondary">{t('connect.botLinkNew')}</Badge>}
                    </div>
                    <div className="truncate text-xs text-muted-foreground">
                      {schedule(r)}
                      {r.pending ? ` · ${t('connect.botLinkWaitingForYou')}` : run ? ` · ${t('connect.botLinkLastRan', { when, status: status ?? '' })}` : ''}
                    </div>
                  </label>
                  <RoomSelect rooms={rooms} value={c.room} disabled={!c.taken} className="h-8 w-40 shrink-0 text-xs"
                    onChange={(room) => setChoices((all) => ({ ...all, [r.key]: { ...c, room } }))} />
                </div>
              );
            })}
          </div>
          <p className="text-xs text-muted-foreground">{t('connect.botLinkReportsHint', { name: bot.displayName })}</p>
        </div>
      )}

      <div className="flex items-center justify-between gap-3">
        <Button variant="link" size="sm" className="px-0 text-destructive" onClick={() => setConfirming(true)}>
          {t('connect.botLinkDisconnect')}
        </Button>
        <Button size="sm" onClick={save}
          disabled={saving || (!fresh && changed.length === 0 && !bot.routines.some((r) => r.pending))}>
          {saving && <Spinner data-icon="inline-start" />}
          {fresh ? t('connect.botLinkDone') : t('connect.botLinkSave')}
        </Button>
      </div>

      <AlertDialog open={confirming} onOpenChange={setConfirming}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('connect.botLinkDisconnectTitle', { name: bot.displayName })}</AlertDialogTitle>
            <AlertDialogDescription>{t('connect.botLinkDisconnectBody')}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('connect.botLinkCancel')}</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={disconnect}>{t('connect.botLinkDisconnect')}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </CardContent>
  );
}
