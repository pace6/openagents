'use client';

import { createContext, useContext, useEffect, useRef, type MouseEvent, type PointerEvent } from 'react';

export const ReactionPressContext = createContext<((messageId: string) => void) | null>(null);
const interactive = 'a, button, input, textarea, [role="button"], [contenteditable]';

export function useReactionPress(messageId: string, enabled: boolean) {
  const show = useContext(ReactionPressContext);
  const hold = useRef<{ timer: ReturnType<typeof setTimeout>; x: number; y: number } | null>(null);
  useEffect(() => () => {
    if (hold.current) clearTimeout(hold.current.timer);
  }, [messageId, enabled]);
  if (!show || !enabled || messageId.startsWith('optimistic-')) return {};

  function clear() {
    if (hold.current) clearTimeout(hold.current.timer);
    hold.current = null;
  }

  return {
    onPointerDown(event: PointerEvent<HTMLDivElement>) {
      if (event.button !== 0 || (event.target as Element).closest(interactive)) return;
      clear();
      hold.current = {
        x: event.clientX, y: event.clientY,
        timer: setTimeout(() => show(messageId), 500),
      };
    },
    onPointerMove(event: PointerEvent<HTMLDivElement>) {
      const start = hold.current;
      if (start && Math.hypot(event.clientX - start.x, event.clientY - start.y) > 8) clear();
    },
    onPointerUp: clear,
    onPointerCancel: clear,
    onPointerLeave: clear,
    onContextMenu(event: MouseEvent<HTMLDivElement>) {
      if ((event.target as Element).closest(interactive)) return;
      clear();
      event.preventDefault();
      show(messageId);
    },
  };
}
