'use client';

import { useEffect, useRef, useState } from 'react';
import { Check, Copy } from 'lucide-react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { WithTooltip } from '@/components/ui/with-tooltip';
import { useT } from '@/lib/i18n';

/** Copies a message's text and says "Copied" for 2s; `compact` is the icon a message's hover menu holds. */
export function CopyMessageButton({ text, compact = false }: { text: string; compact?: boolean }) {
  const t = useT();
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => { if (timer.current) clearTimeout(timer.current); }, []);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      toast.error(t('chat.copyFailed'));
    }
  };

  if (compact) {
    return <WithTooltip label={copied ? t('common.copied') : t('chat.copyMessage')}>
      <Button variant="ghost" size="icon-xs" className="text-muted-foreground" onClick={handleCopy} aria-label={t('chat.copyMessage')} data-copy-message="">
        {copied ? <Check /> : <Copy />}
      </Button>
    </WithTooltip>;
  }

  return (
    <Button variant="ghost" size="xs" className="text-muted-foreground" onClick={handleCopy} aria-label={t('chat.copyMessage')} data-copy-message="">
      {copied ? <Check data-icon="inline-start" /> : <Copy data-icon="inline-start" />}
      {copied ? t('common.copied') : t('common.copy')}
    </Button>
  );
}
