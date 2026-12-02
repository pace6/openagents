import React from "react"

import { cn } from "@renderer/lib/utils"
import mark from "@renderer/assets/brand/pixelteam-mark.png"

/**
 * The Pixel Team mark: the phone app's icon with its corners cut, the same on
 * every surface and in both themes. `variant` is upstream's, for its cut-outs
 * per theme, and changes nothing here.
 */
export function BrandMark({
  className,
}: {
  /** Size it with `size-*`. */
  className?: string
  variant?: "auto" | "black" | "white"
}): React.JSX.Element {
  return (
    <img
      src={mark}
      alt="Pixel Team"
      draggable={false}
      className={cn("shrink-0 select-none object-contain", className)}
    />
  )
}
