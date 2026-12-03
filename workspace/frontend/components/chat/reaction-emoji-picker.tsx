'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { Search } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogBody, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { workspaceApi } from '@/lib/api';
import { useT } from '@/lib/i18n';
import { cn } from '@/lib/utils';
import type { ReactionEmojiGroup } from '@/lib/types';

const PAGE_SIZE = 160;
const groupIcons: Record<string, string> = {
  'Smileys & Emotion': '🙂', 'People & Body': '👋', Component: '🎨', 'Animals & Nature': '🐾',
  'Food & Drink': '🍎', 'Travel & Places': '✈️', Activities: '🏆', Objects: '💡', Symbols: '🔣', Flags: '🏳️',
};

export function ReactionEmojiPicker({ quick, onPick, onSave, onClose, busy, trigger }: {
  quick: readonly string[];
  onPick: (emoji: string) => void;
  onSave: (emoji: string[]) => Promise<void>;
  onClose: () => void;
  busy: boolean;
  trigger: HTMLButtonElement | null;
}) {
  const t = useT();
  const [groups, setGroups] = useState<ReactionEmojiGroup[] | null>(null);
  const [category, setCategory] = useState(0);
  const [search, setSearch] = useState('');
  const [limit, setLimit] = useState(PAGE_SIZE);
  const [draft, setDraft] = useState<string[] | null>(null);
  const [slot, setSlot] = useState(0);
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState(false);
  const scroller = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let active = true;
    workspaceApi.getReactionCatalog().then((catalog) => {
      if (active) setGroups(catalog);
    }).catch(() => {
      if (active) setFailed(true);
    });
    return () => { active = false; };
  }, []);

  const query = search.trim().toLowerCase();
  const emoji = useMemo(() => {
    if (!query) return groups?.[category]?.emojis ?? [];
    const terms = query.split(/\s+/);
    return (groups ?? []).flatMap((group) => group.emojis.filter((item) => {
      const words = item.name.toLowerCase().split(/[-\s:()]+/);
      return item.emoji === query || terms.every((term) => words.some((word) => word.startsWith(term)));
    }));
  }, [category, groups, query]);

  function resetList() {
    setLimit(PAGE_SIZE);
    scroller.current?.scrollTo({ top: 0 });
  }

  function choose(value: string) {
    if (!draft) {
      onPick(value);
      return;
    }
    const updated = [...draft];
    const existing = updated.indexOf(value);
    if (existing >= 0) updated[existing] = updated[slot];
    updated[slot] = value;
    setDraft(updated);
    setSaveError(false);
  }

  async function save() {
    if (!draft || saving) return;
    setSaving(true);
    setSaveError(false);
    try {
      await onSave(draft);
      setDraft(null);
    } catch {
      setSaveError(true);
    } finally {
      setSaving(false);
    }
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !saving) onClose(); }}>
      <DialogContent className="sm:max-w-md" onCloseAutoFocus={(event) => {
        event.preventDefault();
        trigger?.focus();
      }}>
        <DialogHeader>
          <DialogTitle>{t('reactions.choose')}</DialogTitle>
          <label className="relative mt-2 block">
            <Search className="pointer-events-none absolute top-2.5 left-3 size-4 text-muted-foreground" />
            <Input value={search} className="pl-9" placeholder={t('reactions.search')}
              aria-label={t('reactions.search')} onChange={(event) => { setSearch(event.target.value); resetList(); }} />
          </label>
          <div className="mt-2 flex items-center justify-between gap-2">
            <span className="text-sm font-semibold">{t('reactions.yours')}</span>
            {draft ? (
              <div className="flex items-center gap-1">
                <Button variant="ghost" size="sm" disabled={saving} onClick={() => { setDraft(null); setSaveError(false); }}>{t('common.cancel')}</Button>
                <Button size="sm" disabled={saving} onClick={() => void save()}>{t('reactions.saveSet')}</Button>
              </div>
            ) : (
              <Button variant="ghost" size="sm" disabled={busy} onClick={() => { setDraft([...quick]); setSlot(0); }}>{t('reactions.customize')}</Button>
            )}
          </div>
          <div className="flex gap-1">
            {(draft ?? quick).map((value, index) => (
              <Button key={index} variant={draft && slot === index ? 'secondary' : 'outline'} size="icon-sm"
                className="rounded-xl text-lg" disabled={busy || saving}
                aria-label={draft ? t('reactions.replace', { emoji: value }) : value}
                aria-pressed={draft ? slot === index : undefined}
                onClick={() => draft ? setSlot(index) : onPick(value)}>{value}</Button>
            ))}
          </div>
          {draft && <p className="mt-1.5 text-xs text-muted-foreground">{t('reactions.customizeHint')}</p>}
          {saveError && <p role="alert" className="text-xs text-destructive">{t('reactions.saveSetFailed')}</p>}
        </DialogHeader>
        <DialogBody>
          {!query && groups?.[category] && <div className="mb-1 text-xs font-medium text-muted-foreground">{groups[category].name}</div>}
          <div ref={scroller} className="h-54 overflow-y-auto overscroll-contain">
            {failed ? <p role="alert" className="py-5 text-muted-foreground">{t('reactions.loadFailed')}</p> :
              !groups ? <div aria-busy="true" /> :
                !emoji.length ? <p className="py-5 text-muted-foreground">{t('reactions.noMatches')}</p> : (
                  <div className="grid grid-cols-7 gap-0.5 sm:grid-cols-9">
                    {emoji.slice(0, limit).map((item) => (
                      <button key={item.emoji} type="button" aria-label={item.name} title={item.name}
                        className="grid min-h-9 place-items-center rounded-md text-xl hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
                        disabled={busy || saving} onClick={() => choose(item.emoji)}>{item.emoji}</button>
                    ))}
                    {emoji.length > limit && <Button className="col-span-full mt-1" variant="outline" size="sm"
                      onClick={() => setLimit(limit + PAGE_SIZE)}>{t('reactions.showMore')}</Button>}
                  </div>
                )}
          </div>
        </DialogBody>
        <div role="group" aria-label={t('reactions.categories')} className="flex justify-between gap-0.5 border-t px-3 py-2">
          {groups?.map((group, index) => (
            <Button key={group.name} variant={!query && category === index ? 'secondary' : 'ghost'} size="icon-sm"
              className={cn('min-w-0 text-base', query && 'opacity-70')} aria-pressed={!query && category === index}
              title={group.name} aria-label={group.name}
              onClick={() => { setCategory(index); setSearch(''); resetList(); }}>{groupIcons[group.name] ?? '•'}</Button>
          ))}
        </div>
      </DialogContent>
    </Dialog>
  );
}
