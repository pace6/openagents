import React from "react"

import { cn } from "@renderer/lib/utils"
import { BrandMark } from "./brand-mark"

/** The mark and the name beside it, sized by the text size in `className`. */
export function BrandWordmark({ className }: { className?: string }): React.JSX.Element {
  return (
    <span className={cn("inline-flex shrink-0 items-center gap-[0.4em] font-semibold tracking-tight text-foreground select-none", className)}>
      <BrandMark className="size-[1.5em]" />
      Pixel Team
    </span>
  )
}
