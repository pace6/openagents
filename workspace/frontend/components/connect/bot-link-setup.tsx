'use client';
/**
 * The Erawan Bot card (founder, 2026-12-11: design A of pixel-team idea/erawan-bot.html). A team connects
 * Erawan once with a one-time code; Erawan then lists its bots, on cloud or local, and the team ticks the
 * ones that join. A ticked bot shows its Routines under it: which the team takes, and the room each reports
 * to. Save pairs the newly ticked bots (the Workspace hands Erawan a code for each), takes the unticked
 * ones out, and saves the routines. The bots run their routines on their own side; the Workspace only
 * posts what they report. A routine reports to a room or to My chat, the chooser's own direct message with
 * the bot (founder, 2026-12-11: design B of pixel-team idea/routine-dm.html). Under the routines sit the
 * bot's Notices, what it tells the team when something happens, in the same rows: each starts in the DM of
 * whoever connected the bot, marked New until somebody saves a choice for it (pixel-team idea/bot-notices.html).
 * A "Can do" line above sums the bot up: answers chat, its routines, its notices.
 */
import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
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
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { useCopyToClipboard } from '@/hooks/use-copy-to-clipboard';
import { useMe } from '@/hooks/use-me';
import { displayNameFromEmail } from '@/lib/collab';
import { useT } from '@/lib/i18n';
import { workspaceApi } from '@/lib/api';
import { useWorkspace } from '@/lib/workspace-context';
import type { BotRoutineItem, BotSource, LinkedBot, PairingCode, SourceBot } from '@/lib/types';

const POLL_MS = 3000;
// After a pairing the bot sends its routines on its own; the card keeps asking this long.
const FRESH_MS = 45000;
const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

type Room = { name: string; title: string };
/** Where a routine reports: a room, or a direct message with the bot (mine, or another member's as it was). */
type Choice = { taken: boolean; room: string | null; dm: 'mine' | 'theirs' | null };
/** What the code on screen is for: Erawan itself, or one bot (a key-added agent reconnecting). */
type CodeFor = { kind: 'source' } | { kind: 'bot'; reconnect: string | null };
/** One row of Select bots: a bot Erawan lists, or a linked bot it does not. */
type Row = { agentName: string; displayName: string; what: string; runs: 'cloud' | 'local' | null; online: boolean;
  /** The source says the bot answers when @mentioned; unknown for a bot the source does not list. */
  answers: boolean; link: LinkedBot | null };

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

function RoomSelect({ rooms, value, onChange, disabled, placeholder }: {
  rooms: Room[]; value: string | null; onChange: (room: string) => void; disabled?: boolean; placeholder?: string;
}) {
  // A room the list does not hold (archived since) still shows by its name.
  const known = value && !rooms.some((r) => r.name === value) ? [{ name: value, title: value }, ...rooms] : rooms;
  return (
    <Select value={value ?? undefined} onValueChange={onChange} disabled={disabled}>
      <SelectTrigger className="h-8 w-40 shrink-0 text-xs"><SelectValue placeholder={placeholder} /></SelectTrigger>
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

function errorText(err: unknown) {
  return err instanceof Error ? err.message : String(err);
}

export function BotLinkSetup({ keyAgents = [] }: {
  /** Agents of this kind added by key. One that is not linked yet gets a code that reconnects it
   *  instead of adding another; one paired since (it sent its key) is a linked bot like the rest. */
  keyAgents?: string[];
}) {
  const t = useT();
  const rooms = useRooms();
  const [bots, setBots] = useState<LinkedBot[] | null>(null);
  const [source, setSource] = useState<BotSource | null>(null);
  const [sourceBots, setSourceBots] = useState<SourceBot[] | null>(null);
  const [sourceError, setSourceError] = useState<string | null>(null);
  const [code, setCode] = useState<PairingCode | null>(null);
  const [codeFor, setCodeFor] = useState<CodeFor>({ kind: 'source' });
  const [expired, setExpired] = useState(false);
  const [minting, setMinting] = useState(false);
  const [freshUntil, setFreshUntil] = useState(0);
  const [now, setNow] = useState(() => Date.now());
  const [confirmSource, setConfirmSource] = useState(false);
  const { isCopied, copyToClipboard } = useCopyToClipboard();

  const load = useCallback(async () => {
    try {
      const [linked, sources] = await Promise.all([workspaceApi.listLinkedBots(), workspaceApi.listBotSources()]);
      setBots(linked);
      const first = sources[0] ?? null;
      setSource(first);
      if (!first) {
        setSourceBots(null);
        setSourceError(null);
        return;
      }
      try {
        setSourceBots(await workspaceApi.listSourceBots(first.id));
        setSourceError(null);
      } catch (err) {
        setSourceError(errorText(err));
      }
    } catch {
      setBots((current) => current ?? []);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  // Wait for Erawan (or a bot) to redeem the code on screen.
  useEffect(() => {
    if (!code || expired) return;
    const tick = setInterval(() => setNow(Date.now()), 1000);
    const poll = setInterval(async () => {
      try {
        const status = await workspaceApi.getBotPairingCodeStatus(code.code);
        if (status.redeemed) {
          setCode(null);
          setFreshUntil(Date.now() + FRESH_MS);
          await load();
        } else if (status.expired) {
          setExpired(true);
        }
      } catch { /* try again on the next tick */ }
    }, POLL_MS);
    return () => { clearInterval(tick); clearInterval(poll); };
  }, [code, expired, load]);

  // Just paired: the bots send their routines right after, maybe in more than one go.
  useEffect(() => {
    if (freshUntil <= Date.now()) return;
    const poll = setInterval(() => {
      setNow(Date.now());
      if (Date.now() > freshUntil) clearInterval(poll);
      void load();
    }, POLL_MS);
    return () => clearInterval(poll);
  }, [freshUntil, load]);

  const legacyAgent = keyAgents.find((name) => !(bots ?? []).some((b) => b.agentName === name)) ?? null;

  const mint = async (what: CodeFor) => {
    setMinting(true);
    try {
      const minted = await workspaceApi.createBotPairingCode(
        what.kind === 'source' ? { source: true } : what.reconnect ? { reconnect: what.reconnect } : {});
      setCodeFor(what);
      setExpired(false);
      setNow(Date.now());
      setCode(minted);
    } catch (err) {
      toast.error(errorText(err));
    } finally {
      setMinting(false);
    }
  };

  const disconnectSource = async () => {
    if (!source) return;
    try {
      await workspaceApi.disconnectBotSource(source.id);
      await load();
    } catch (err) {
      toast.error(errorText(err));
    }
  };

  if (bots === null) {
    return <CardContent className="flex justify-center py-8"><Spinner /></CardContent>;
  }

  if (code) {
    const forSource = codeFor.kind === 'source';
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
          <FieldDescription>{forSource ? t('connect.botSourcePasteWhere') : t('connect.botLinkPasteWhere')}</FieldDescription>
        </Field>
        {expired ? (
          <div className="flex items-center justify-between gap-3 rounded-lg bg-muted px-3 py-2.5 text-sm">
            <span className="text-muted-foreground">{t('connect.botLinkExpired')}</span>
            <Button size="sm" onClick={() => mint(codeFor)} disabled={minting}>{t('connect.botLinkNewCode')}</Button>
          </div>
        ) : (
          <div className="flex items-center gap-2 rounded-lg bg-muted px-3 py-2.5 text-sm text-muted-foreground">
            <Spinner className="size-3.5" />
            {forSource
              ? t('connect.botSourceWaiting', { left: left(code.expiresAt, now) })
              : t('connect.botLinkWaiting', { left: left(code.expiresAt, now) })}
          </div>
        )}
        <Button variant="ghost" size="sm" className="self-end" onClick={() => { setCode(null); setExpired(false); }}>
          {t('connect.botLinkCancel')}
        </Button>
      </CardContent>
    );
  }

  const linked = bots.filter((b) => b.connected);
  // Erawan's bots first, as it lists them; then linked bots it does not list (paired before, or elsewhere).
  const listed = sourceBots ?? [];
  const rows: Row[] = [
    ...listed.map((b) => ({ agentName: b.agentName, displayName: b.displayName, what: b.what, runs: b.runs,
      online: b.online, answers: b.answers === true, link: linked.find((l) => l.agentName === b.agentName) ?? null })),
    ...linked.filter((l) => !listed.some((b) => b.agentName === l.agentName))
      .map((l) => ({ agentName: l.agentName, displayName: l.displayName, what: '', runs: null, online: true, answers: false, link: l })),
  ];

  return (
    <>
      {source ? (
        <CardContent className="flex items-center gap-2 text-sm text-muted-foreground">
          <span className={`size-1.5 shrink-0 rounded-full ${sourceError ? 'bg-destructive' : 'bg-emerald-500'}`} />
          <span className="min-w-0 flex-1 truncate">
            {t('connect.botSourceConnected', { name: source.name, count: listed.length })}
          </span>
          <Button variant="link" size="sm" className="h-auto px-0 text-destructive" onClick={() => setConfirmSource(true)}>
            {t('connect.botSourceDisconnect')}
          </Button>
        </CardContent>
      ) : (
        <CardContent className="flex flex-col gap-3">
          {legacyAgent ? (
            <>
              <p className="text-sm text-muted-foreground">{t('connect.botLinkReconnectHint', { name: legacyAgent })}</p>
              <Button onClick={() => mint({ kind: 'bot', reconnect: legacyAgent })} disabled={minting} className="w-full" size="sm">
                {t('connect.botLinkReconnect')}
              </Button>
            </>
          ) : (
            <>
              <p className="text-sm text-muted-foreground">{t('connect.botSourceConnectHint')}</p>
              <Button onClick={() => mint({ kind: 'source' })} disabled={minting} className="w-full" size="sm">
                {minting && <Spinner data-icon="inline-start" />}
                {t('connect.botSourceConnect')}
              </Button>
            </>
          )}
          <Button variant="link" size="xs" className="h-auto self-start px-0 text-muted-foreground"
            onClick={() => mint({ kind: 'bot', reconnect: null })} disabled={minting}>
            {t('connect.botSourcePairOne')}
          </Button>
        </CardContent>
      )}

      {sourceError && (
        <CardContent className="pt-0 text-sm text-destructive">
          {t('connect.botSourceUnreachable', { name: source?.name ?? '', reason: sourceError })}
        </CardContent>
      )}

      {rows.length > 0 && (
        <SelectBots rows={rows} source={source} rooms={rooms} fresh={freshUntil > now}
          onSaved={(paired) => { if (paired) setFreshUntil(Date.now() + FRESH_MS); return load(); }} />
      )}

      <AlertDialog open={confirmSource} onOpenChange={setConfirmSource}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('connect.botSourceDisconnectTitle', { name: source?.name ?? '' })}</AlertDialogTitle>
            <AlertDialogDescription>{t('connect.botSourceDisconnectBody', { name: source?.name ?? '' })}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('connect.botLinkCancel')}</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={disconnectSource}>{t('connect.botSourceDisconnect')}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}


/** A routine or a notice: what the team chooses about either is the same. */
type Choosable = { key: string; taken: boolean; room: string | null; dmOf?: string | null; pending: boolean };
type Kind = 'routine' | 'notice';

/** One routine or notice: taken or not, and where it goes, a room or a direct message with the bot. */
function ChoiceRow({ id, title, subline, choice, theirs, rooms, dmNote, onChange }: {
  id: string; title: ReactNode; subline: string; choice: Choice; theirs: string | null; rooms: Room[];
  /** Who sees it when it goes to a direct message. */
  dmNote: string; onChange: (next: Partial<Choice>) => void;
}) {
  const t = useT();
  const c = choice;
  return (
    <div className="py-2">
      <div className="flex items-center gap-3">
        <Checkbox id={id} checked={c.taken} onCheckedChange={(v) => onChange({ taken: v === true })} />
        <label htmlFor={id} className="min-w-0 flex-1 cursor-pointer">
          <div className="flex items-center gap-1.5 text-sm">{title}</div>
          {subline && <div className="truncate text-xs text-muted-foreground">{subline}</div>}
        </label>
        {/* Room or My chat, as a segmented control: the room picker shows only for Room. */}
        <ToggleGroup type="single" size="sm" spacing={0} disabled={!c.taken}
          className="h-8 shrink-0 rounded-md bg-muted p-0.5" aria-label={t('connect.botLinkReportsTo')}
          value={c.dm ? 'dm' : 'room'}
          onValueChange={(v) => { if (v) onChange(v === 'dm' ? { dm: c.dm ?? 'mine' } : { dm: null }); }}>
          {(['room', 'dm'] as const).map((v) => (
            <ToggleGroupItem key={v} value={v}
              className="h-7 rounded-[5px]! px-2.5 text-xs text-muted-foreground data-[state=on]:bg-background data-[state=on]:text-foreground data-[state=on]:shadow-sm">
              {v === 'room' ? t('connect.botLinkRoom')
                : theirs ? t('connect.botLinkTheirChat', { name: theirs }) : t('connect.botLinkMyChat')}
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
        {c.dm ? (
          <span className="w-40 shrink-0 text-xs text-muted-foreground">{dmNote}</span>
        ) : (
          <RoomSelect rooms={rooms} value={c.room} disabled={!c.taken} placeholder={t('connect.botLinkPickRoom')}
            onChange={(room) => onChange({ room })} />
        )}
      </div>
    </div>
  );
}

function SelectBots({ rows, source, rooms, fresh, onSaved }: {
  rows: Row[]; source: BotSource | null; rooms: Room[]; fresh: boolean; onSaved: (paired: boolean) => Promise<void>;
}) {
  const t = useT();
  const schedule = useScheduleText();
  const { workspace } = useWorkspace();
  const me = useMe(workspace?.workspaceId);
  const dmOf = (r: Choosable): Choice['dm'] =>
    !r.dmOf ? null : me?.email && r.dmOf.toLowerCase() === me.email.toLowerCase() ? 'mine' : 'theirs';
  const [ticks, setTicks] = useState<Record<string, boolean>>({});
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const [saving, setSaving] = useState(false);
  const [confirming, setConfirming] = useState(false);

  const ticked = (row: Row) => ticks[row.agentName] ?? row.link !== null;
  const keyOf = (kind: Kind, bot: string, r: Choosable) => `${kind}:${bot}/${r.key}`;
  const choiceOf = (kind: Kind, bot: LinkedBot, r: Choosable): Choice =>
    choices[keyOf(kind, bot.agentName, r)] ?? { taken: r.taken, room: r.room ?? (r.dmOf ? null : bot.firstRoom),
      // One with no room to go to starts on My chat: ticking it is then enough.
      dm: dmOf(r) ?? (!r.room && !bot.firstRoom ? 'mine' : null) };
  // A pending one counts as changed: saving it records the team's choice. For a notice that means it is
  // already being delivered (to whoever connected the bot) and the team keeps or moves it.
  const isChanged = (kind: Kind, bot: LinkedBot, r: Choosable) => {
    const c = choices[keyOf(kind, bot.agentName, r)];
    return (c && (c.taken !== r.taken || c.dm !== dmOf(r) || (!c.dm && c.room !== (r.room ?? bot.firstRoom))))
      || r.pending;
  };
  const toBody = (c: Choice, r: Choosable) =>
    // Another member's chat stays theirs: only the taken flag changes.
    c.dm === 'mine' ? (c.taken || r.dmOf ? { taken: c.taken, dm: true } : { taken: false })
      : c.dm === 'theirs' ? { taken: c.taken } : { taken: c.taken, room: c.room ?? undefined };

  const toPair = rows.filter((row) => ticked(row) && !row.link);
  const toDrop = rows.filter((row) => !ticked(row) && row.link);
  const kept = rows.filter((row) => ticked(row) && row.link).map((row) => row.link as LinkedBot);
  const routineChanges = kept.flatMap((bot) => bot.routines
    .filter((r) => isChanged('routine', bot, r)).map((r) => ({ bot, r })));
  const noticeChanges = kept.flatMap((bot) => bot.notices
    .filter((n) => isChanged('notice', bot, n)).map((n) => ({ bot, n })));
  // One taken without a room has nowhere to go: Save waits for its room.
  const roomless = kept.some((bot) =>
    [...bot.routines.map((r) => choiceOf('routine', bot, r)), ...bot.notices.map((n) => choiceOf('notice', bot, n))]
      .some((c) => c.taken && !c.dm && !c.room));
  const changed = toPair.length + toDrop.length + routineChanges.length + noticeChanges.length > 0;

  const save = async () => {
    setConfirming(false);
    setSaving(true);
    let paired = false;
    try {
      for (const row of toPair) {
        if (!source) continue;
        const done = await workspaceApi.pairSourceBot(source.id, row.agentName);
        paired = true;
        toast.success(done.paired ? t('connect.botSourcePaired', { name: row.displayName })
          : t('connect.botSourcePairWaiting', { name: row.displayName }));
      }
      for (const row of toDrop) await workspaceApi.disconnectBot(row.agentName);
      // A new routine left unticked is still a choice: the team saw it and left it.
      for (const { bot, r } of routineChanges) {
        await workspaceApi.chooseBotRoutine(bot.agentName, r.key, toBody(choiceOf('routine', bot, r), r));
      }
      for (const { bot, n } of noticeChanges) {
        await workspaceApi.chooseBotNotice(bot.agentName, n.key, toBody(choiceOf('notice', bot, n), n));
      }
      setTicks({});
      setChoices({});
      toast.success(t('connect.botLinkSaved'));
    } catch (err) {
      toast.error(errorText(err) || t('connect.botLinkSaveFailed'));
    } finally {
      await onSaved(paired);
      setSaving(false);
    }
  };

  const rowFor = (kind: Kind, bot: LinkedBot, r: Choosable, title: ReactNode, subline: string,
    dmNote: (theirs: string | null) => string) => {
    const c = choiceOf(kind, bot, r);
    const theirs = c.dm === 'theirs' && r.dmOf ? displayNameFromEmail(r.dmOf) : null;
    return (
      <ChoiceRow key={r.key} id={`bot-${kind}-${bot.agentName}-${r.key}`} title={title} subline={subline}
        choice={c} theirs={theirs} rooms={rooms}
        dmNote={dmNote(theirs)}
        onChange={(next) => setChoices((all) => ({ ...all, [keyOf(kind, bot.agentName, r)]: { ...c, ...next } }))} />
    );
  };

  const heading = 'text-[11px] font-medium uppercase tracking-wider text-muted-foreground';

  return (
    <CardContent className="flex flex-col gap-3 border-t pt-4">
      <span className="text-xs font-medium uppercase tracking-wider text-muted-foreground">{t('connect.botSourceSelect')}</span>
      <div className="divide-y rounded-lg border">
        {rows.map((row) => {
          const on = ticked(row);
          const bot = row.link;
          const canDo = bot ? [
            row.answers ? t('connect.botSourceAnswersChat') : '',
            bot.routines.length ? t('connect.botSourceRoutineCount', { count: bot.routines.length }) : '',
            bot.notices.length ? t('connect.botSourceNoticeCount', { count: bot.notices.length }) : '',
          ].filter(Boolean) : [];
          return (
            <div key={row.agentName}>
              <div className="flex items-center gap-3 px-3 py-2.5">
                <Checkbox id={`bot-${row.agentName}`} checked={on} disabled={!bot && !source}
                  onCheckedChange={(v) => setTicks((all) => ({ ...all, [row.agentName]: v === true }))} />
                <label htmlFor={`bot-${row.agentName}`} className="min-w-0 flex-1 cursor-pointer">
                  <div className="flex items-center gap-1.5 text-sm font-medium">
                    <span className="truncate">{row.displayName}</span>
                    {row.runs && (
                      <Badge variant="secondary">{row.runs === 'local' ? t('connect.botSourceLocal') : t('connect.botSourceOnCloud')}</Badge>
                    )}
                  </div>
                  {(row.what || !row.online) && (
                    <div className="truncate text-xs text-muted-foreground">
                      {[row.what, row.online ? '' : t('connect.botSourceOffline')].filter(Boolean).join(' · ')}
                    </div>
                  )}
                </label>
              </div>
              {on && !bot && (
                <div className="bg-muted/50 px-3 py-2 pl-10 text-xs text-muted-foreground">{t('connect.botSourceJoinsOnSave')}</div>
              )}
              {on && bot && (
                <div className="flex flex-col gap-1 bg-muted/50 px-3 pt-2 pb-1 pl-10">
                  {canDo.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1.5 pb-1.5">
                      <span className={`${heading} mr-1`}>{t('connect.botSourceCanDo')}</span>
                      {canDo.map((text) => <Badge key={text} variant="outline" className="rounded-full font-normal">{text}</Badge>)}
                    </div>
                  )}
                  <span className={heading}>{t('connect.botSourceRoutines')}</span>
                  {bot.routines.length === 0 ? (
                    <div className="flex items-center gap-2 py-1.5 text-xs text-muted-foreground">
                      {fresh && <Spinner className="size-3" />}
                      {fresh ? t('connect.botLinkWaitingRoutines', { name: bot.displayName })
                        : t('connect.botLinkNoRoutines', { name: bot.displayName })}
                    </div>
                  ) : (
                    <div className="divide-y">
                      {bot.routines.map((r) => {
                        const run = r.lastRun;
                        const status = run ? t(run.status === 'ok' ? 'connect.botLinkStatusOk' : run.status === 'failed' ? 'connect.botLinkStatusFailed' : 'connect.botLinkStatusMissed') : null;
                        const when = run?.dueAt ? new Date(run.dueAt).toLocaleString('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';
                        return rowFor('routine', bot, r,
                          <>
                            <span className="truncate">{r.name}</span>
                            {r.pending && <Badge variant="secondary">{t('connect.botLinkNew')}</Badge>}
                          </>,
                          `${schedule(r)}${r.pending ? ` · ${t('connect.botLinkWaitingForYou')}` : run ? ` · ${t('connect.botLinkLastRan', { when, status: status ?? '' })}` : ''}`,
                          (theirs) => (theirs ? t('connect.botLinkTheirChatNote', { name: theirs }) : t('connect.botLinkMyChatNote')));
                      })}
                    </div>
                  )}
                  {bot.notices.length > 0 && (
                    <>
                      <span className={`${heading} pt-2`}>{t('connect.botSourceNotices')}</span>
                      <div className="divide-y">
                        {bot.notices.map((n) => rowFor('notice', bot, n,
                          <>
                            <span className="truncate">{n.name}</span>
                            {n.loud && <span className="shrink-0 text-[11px] font-semibold text-destructive">{t('connect.botLinkLoud')}</span>}
                            {n.pending && <Badge variant="secondary">{t('connect.botLinkNew')}</Badge>}
                          </>,
                          n.what,
                          (theirs) => (theirs ? t('connect.botLinkNoticeTheirChatNote', { name: theirs }) : t('connect.botLinkNoticeMyChatNote'))))}
                      </div>
                    </>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>
      <div className="flex items-center justify-between gap-3">
        <span className="text-xs text-muted-foreground">{t('connect.botSourceTickedHint')}</span>
        <Button size="sm" onClick={() => (toDrop.length ? setConfirming(true) : save())} disabled={saving || roomless || !changed}>
          {saving && <Spinner data-icon="inline-start" />}
          {t('connect.botLinkSave')}
        </Button>
      </div>

      <AlertDialog open={confirming} onOpenChange={setConfirming}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('connect.botSourceTakeOutTitle', { names: toDrop.map((r) => r.displayName).join(', ') })}</AlertDialogTitle>
            <AlertDialogDescription>{t('connect.botLinkDisconnectBody')}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('connect.botLinkCancel')}</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={save}>{t('connect.botLinkSave')}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </CardContent>
  );
}
