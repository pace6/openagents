'use client';
import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react';
import { useConfirm } from '@/components/ui/dialogs-provider';
import { CopyMessageLink } from './copy-message-link';
import { WithTooltip } from '@/components/ui/with-tooltip';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import { destructiveIconClass } from '@/lib/destructive-icon';
import { Plus, Reply, SmilePlus, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import { workspaceApi } from '@/lib/api';
import { useWorkspace } from '@/lib/workspace-context';
import { useMe } from '@/hooks/use-me';
import { useT } from '@/lib/i18n';
import type { WorkspaceMessage, MessageReaction as Reaction } from '@/lib/types';
import { ReactionEmojiPicker } from './reaction-emoji-picker';
import { ReactionPressContext } from './use-reaction-press';

const legacy = ['👍','❤️','😂','🎉','👀','✅','🙏','🚀'];
const defaultQuick = ['❤️', '😆', '😮', '😢', '😡', '👍'];
const quickKey = 'quick_reactions';
const Context = createContext<{
  rows: Record<string, Reaction[]>;
  update: (id: string, emoji: string, active: boolean) => Promise<void>;
  enabled: boolean;
  quick: readonly string[];
  customizable: boolean;
  saveQuick: (value: string[]) => Promise<void>;
  open: string | null;
  setOpen: (id: string | null) => void;
} | null>(null);

export function MessageReactionsProvider({ messages, children }: { messages: WorkspaceMessage[]; children: ReactNode }) {
  const { workspace } = useWorkspace();
  const me = useMe(workspace?.workspaceId);
  const [data,setData] = useState<{ key:string; rows:Record<string,Reaction[]> }>({key:'',rows:{}});
  const key = `${workspace?.workspaceId}:${me?.email}:${messages[0]?.sessionId}`;
  const current = useRef(key); current.current = key;
  const revision = useRef(0);
  const scope = workspace?.workspaceId && me?.email ? `${workspace.workspaceId}:${me.email}` : '';
  const currentScope = useRef(scope);
  currentScope.current = scope;
  const [setting, setSetting] = useState<{ scope: string; value: string[] } | null>(null);
  const [openMenu, setOpenMenu] = useState<{ key: string; id: string } | null>(null);
  const setOpen = useCallback((id: string | null) => setOpenMenu(id ? { key, id } : null), [key]);
  // A bot's message takes reactions as a person's does (reactions.py's _is_reactable).
  const ids = JSON.stringify(messages.filter(m => m.messageType==='chat' && !m.messageId.startsWith('optimistic-')).map(m => m.messageId));
  const enabled = !!me?.email;
  useEffect(() => {
    if (!scope) return;
    let active = true;
    async function loadQuick() {
      try {
        const saved = await workspaceApi.getPersonalSetting<string[]>(quickKey);
        if (active && saved.persisted) setSetting({ scope, value: saved.value ?? defaultQuick });
      } catch {
        // Older servers don't know the setting and only accept the original emoji.
      }
    }
    void loadQuick();
    return () => { active = false; };
  }, [scope]);
  const saveQuick = useCallback(async (value: string[]) => {
    await workspaceApi.putPersonalSetting(quickKey, value);
    if (currentScope.current === scope) setSetting({ scope, value });
  }, [scope]);
  useEffect(() => {
    let active=true;
    const load=async () => {
      if (!enabled) return;
      const version=revision.current;
      const names=JSON.parse(ids) as string[];
      try {
        const rows:Record<string,Reaction[]>={};
        for (let offset=0;offset<names.length;offset+=200) Object.assign(rows,await workspaceApi.getReactions(names.slice(offset,offset+200)));
        if(active && current.current===key && revision.current===version) setData({key,rows});
      } catch { /* Keep the last confirmed reactions if refreshing fails. */ }
    };
    void load(); const timer=setInterval(load,15000);
    return () => {active=false;clearInterval(timer);};
  },[key,ids,enabled]);
  const update=useCallback(async(id:string,emoji:string,active:boolean)=> {
    ++revision.current;
    const rows=await workspaceApi.setReaction(id,emoji,active);
    ++revision.current;
    if(current.current===key) setData(previous=>({key,rows:{...(previous.key===key?previous.rows:{}),[id]:rows}}));
  },[key]);
  const customizable = !!scope && setting?.scope === scope;
  return (
    <Context.Provider value={{
      rows: data.key === key ? data.rows : {}, update, enabled,
      quick: customizable ? setting.value : legacy, customizable, saveQuick,
      open: openMenu?.key === key ? openMenu.id : null, setOpen,
    }}>
      <ReactionPressContext.Provider value={enabled ? setOpen : null}>{children}</ReactionPressContext.Provider>
    </Context.Provider>
  );
}

/** The box of actions at a message's top corner, shown on hover, on focus and on touch screens. */
export function MessageMenu({ open = false, children }: { open?: boolean; children: ReactNode }) {
  return <div className={cn('absolute top-1 right-0 z-10 flex items-center gap-0.5 rounded-md border bg-background p-0.5 shadow-sm transition-opacity', open ? 'opacity-100' : 'opacity-0 group-hover/message:opacity-100 focus-within:opacity-100 [@media(hover:none)]:opacity-100')}>{children}</div>;
}

/** A message's hover menu and the reactions under it, the same for a person's message and a bot's. `children` are extra menu buttons (a bot's). */
export function MessageReactions({ messageId, onReply, onRecall, onDelete, children }: {messageId:string; onReply?:()=>void; onRecall?:()=>Promise<void>; onDelete?:()=>Promise<void>; children?:ReactNode}) {
  const context=useContext(Context);
  const t=useT();
  const [picker,setPicker]=useState(false);
  const pickerTrigger=useRef<HTMLButtonElement>(null);
  const [busy,setBusy]=useState(false);
  const pending=useRef(false);
  if(messageId.startsWith('optimistic-')) return null;
  // Reacting needs the viewer's email; the rest of the menu does not.
  const enabled=!!context?.enabled;
  const open=context?.open===messageId;
  const rows=(context?.enabled && context.rows[messageId]) || [];
  const toggle=async(emoji:string)=> {
    if(pending.current || !context) return;
    pending.current=true;setBusy(true);
    try {await context.update(messageId,emoji,!rows.some(row=>row.emoji===emoji&&row.mine));setPicker(false);context.setOpen(null);}
    catch {toast.error(t('reactions.failed'));}
    finally {pending.current=false;setBusy(false);}
  };
  return <div className={cn((rows.length || open) && 'mt-1 flex flex-wrap items-center gap-1')} onKeyDown={event=>{if(event.key==='Escape' && !picker)context?.setOpen(null);}}>
    {rows.map(row=><Button key={row.emoji} variant={row.mine ? 'secondary' : 'outline'} size="xs" disabled={busy} onClick={()=>void toggle(row.emoji)} aria-pressed={row.mine} aria-label={t('reactions.count',{emoji:row.emoji,count:row.count})} className="rounded-full">{row.emoji} {row.count}</Button>)}
    <MessageMenu open={open}>
    {enabled && <WithTooltip label={t('reactions.add')}><Button variant="ghost" size="icon-xs" className="text-muted-foreground" aria-label={t('reactions.add')} aria-expanded={open} disabled={busy} onClick={()=>context?.setOpen(open ? null : messageId)}><SmilePlus /></Button></WithTooltip>}
    {onRecall && <RecallMessageButton disabled={busy} onRecall={onRecall} />}
    {onDelete && <RecallMessageButton bot disabled={busy} onRecall={onDelete} />}
    {onReply && <WithTooltip label={t('reactions.reply')}><Button variant="ghost" size="icon-xs" className="text-muted-foreground" aria-label={t('reactions.reply')} onClick={onReply}><Reply /></Button></WithTooltip>}
    <CopyMessageLink messageId={messageId} />
    {children}
    </MessageMenu>
    {open && context && (
      <div role="group" aria-label={t('reactions.choose')} className="mt-1 flex w-fit max-w-full flex-nowrap gap-0.5 overflow-x-auto rounded-xl border bg-background p-1 shadow-sm">
        {context.quick.map(emoji => <Button key={emoji} variant="ghost" size="icon-sm" className="shrink-0 text-lg"
          aria-label={emoji} disabled={busy} onClick={() => void toggle(emoji)}>{emoji}</Button>)}
        {context.customizable && <Button ref={pickerTrigger} variant="secondary" size="icon-sm" className="shrink-0 rounded-lg"
          aria-label={t('reactions.picker')} aria-haspopup="dialog" disabled={busy} onClick={() => setPicker(true)}><Plus /></Button>}
      </div>
    )}
    {open && picker && context && <ReactionEmojiPicker quick={context.quick} onClose={() => setPicker(false)} busy={busy}
      trigger={pickerTrigger.current} onPick={(emoji) => void toggle(emoji)} onSave={context.saveQuick} />}
  </div>;
}

/** Takes a message back once confirmed: your own, or (`bot`) one your bot posted. */
export function RecallMessageButton({ disabled = false, bot = false, className, onRecall }: { disabled?: boolean; bot?: boolean; className?: string; onRecall: () => Promise<void> }) {
  const t = useT();
  const label = t(bot ? 'messageReply.delete' : 'messageReply.recall');
  const confirm = useConfirm();
  const pending = useRef(false);
  const [busy, setBusy] = useState(false);
  const recall = async () => {
    if (pending.current) return;
    pending.current = true; setBusy(true);
    try {
      const accepted = await confirm({
        title: t(bot ? 'messageReply.deleteTitle' : 'messageReply.confirmTitle'),
        description: t(bot ? 'messageReply.deleteDescription' : 'messageReply.confirmDescription'),
        confirmText: label,
        cancelText: t('common.cancel'),
        destructive: true,
      });
      if (accepted) await onRecall();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t(bot ? 'messageReply.deleteFailed' : 'messageReply.recallFailed'));
    } finally { pending.current = false; setBusy(false); }
  };
  return <WithTooltip label={label}><Button variant="ghost" size="icon-xs" className={cn(destructiveIconClass, className)} aria-label={label} disabled={disabled || busy} onClick={() => void recall()}><Trash2 /></Button></WithTooltip>;
}
