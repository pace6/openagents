import Avatar from 'boring-avatars';
import { useState } from 'react';
import { cn } from '@/lib/utils';
import { useAgentPicture } from '@/lib/agent-pictures';

export const OA_PALETTE = ['#6366F1', '#8B5CF6', '#06B6D4', '#10B981', '#F59E0B'];

// The built-in Yumi assistant has a fixed brand avatar instead of a generated
// one. Its agent name is reserved/unique (provider "openagents"), so matching
// on the name is sufficient to identify it wherever an avatar is rendered.
const YUMI_AVATAR_SRC = '/yumi-avatar.png';
const isYumi = (name: string) => (name || '').toLowerCase() === 'yumi';

interface AgentAvatarProps {
  name: string;
  size?: number;
  status?: string;
  showStatus?: boolean;
  className?: string;
  square?: boolean;
  /** The bot's own picture ("beam:<seed>" or an https URL); looked up from the workspace when left out. */
  avatar?: string | null;
}

/** What a picture value asks for: an image, a beam from another seed, or the default. */
export function pictureOf(value: string | null | undefined): { url: string } | { seed: string } | null {
  if (!value) return null;
  if (value.startsWith('beam:') && value.length > 5) return { seed: value.slice(5) };
  if (value.startsWith('https://') || value.startsWith('data:image/')) return { url: value };
  return null;
}

export function AgentAvatar({ name, size = 28, status, showStatus = false, className, square = false, avatar }: AgentAvatarProps) {
  const known = useAgentPicture(name);
  const value = avatar !== undefined ? avatar : known;
  const [failed, setFailed] = useState<string | null>(null);
  const picture = pictureOf(value);
  const url = picture && 'url' in picture && picture.url !== failed ? picture.url : null;
  const seed = picture && 'seed' in picture ? picture.seed : name;
  return (
    <div className={cn('relative shrink-0', className)} style={{ width: size, height: size }}>
      <div className={cn(square ? 'rounded-lg' : 'rounded-full', 'overflow-hidden')} style={{ width: size, height: size }}>
        {isYumi(name) ? (
          <img
            src={YUMI_AVATAR_SRC}
            alt="Yumi"
            width={size}
            height={size}
            className="size-full object-cover"
            draggable={false}
          />
        ) : url ? (
          <img src={url} alt="" width={size} height={size} className="size-full object-cover" draggable={false}
            onError={() => setFailed(url)} />
        ) : (
          <Avatar name={seed} size={size} variant="beam" colors={OA_PALETTE} square={square} />
        )}
      </div>
      {showStatus && (
        <span className={cn(
          'absolute -bottom-0.5 -right-0.5 rounded-full border-2 border-background',
          size >= 28 ? 'size-2.5' : 'size-2',
          // Same dots for everyone: green online, amber waiting for a person
          // (a pending approval), grey offline.
          status === 'online' ? 'bg-success'
            : status === 'waiting' ? 'bg-warning ring-2 ring-warning/30'
            : 'bg-muted-foreground/40'
        )} />
      )}
    </div>
  );
}
