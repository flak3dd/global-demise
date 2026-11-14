import { useEffect, useRef, useState } from "react";

interface FlashProps {
  value: number | null | undefined;
  children: string;
  className?: string;
  /** Ignore changes smaller than this (avoids flashing on float noise). */
  epsilon?: number;
}

/** Renders a number and briefly tints it when the underlying value moves. */
export function Flash({ value, children, className = "", epsilon = 1e-9 }: FlashProps) {
  const prev = useRef<number | null | undefined>(value);
  const [state, setState] = useState<{ dir: "up" | "down" | null; n: number }>({ dir: null, n: 0 });

  useEffect(() => {
    const p = prev.current;
    prev.current = value;
    if (p === null || p === undefined || value === null || value === undefined) return;
    if (Math.abs(value - p) <= epsilon) return;
    setState((s) => ({ dir: value > p ? "up" : "down", n: s.n + 1 }));
  }, [value, epsilon]);

  return (
    <span key={state.n} className={`num ${state.dir ? `flash-${state.dir}` : ""} ${className}`}>
      {children}
    </span>
  );
}
