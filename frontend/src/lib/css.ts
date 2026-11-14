import type { CSSProperties } from "react";

/** Typed helper for setting CSS custom properties through React's style prop. */
export const cssVars = (vars: Record<`--${string}`, string | number>): CSSProperties => vars as CSSProperties;
