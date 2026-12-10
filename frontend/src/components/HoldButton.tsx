import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";

interface HoldButtonProps {
  /** Fired once the button has been held for `holdMs` (pointer or Enter/Space). Never fired by a plain click. */
  onHoldComplete: () => void;
  holdMs?: number;
  disabled?: boolean;
  className?: string;
  title?: string;
  children: ReactNode;
  /** Accessible description id (e.g. what the action does). */
  describedBy?: string;
  /** Short hint shown when the operator releases too early. */
  hint?: string;
}

/**
 * Press-and-hold safety button (emergency controls). A progress fill grows while held; releasing early,
 * leaving the button or losing focus cancels. Keyboard: hold Enter or Space. A plain click only shows the
 * hint — it never fires the action, so nothing can trigger by accident.
 */
export function HoldButton({
  onHoldComplete,
  holdMs = 800,
  disabled = false,
  className = "",
  title,
  children,
  describedBy,
  hint = "Hold to confirm",
}: HoldButtonProps) {
  const [progress, setProgress] = useState(0);
  const [showHint, setShowHint] = useState(false);
  const raf = useRef<number | undefined>(undefined);
  const start = useRef<number | null>(null);
  const fired = useRef(false);
  const hintTimer = useRef<number | undefined>(undefined);
  const cbRef = useRef(onHoldComplete);
  cbRef.current = onHoldComplete;

  const stop = useCallback((completed: boolean) => {
    if (raf.current !== undefined) cancelAnimationFrame(raf.current);
    raf.current = undefined;
    const wasHolding = start.current !== null;
    start.current = null;
    setProgress(0);
    if (wasHolding && !completed && !fired.current) {
      setShowHint(true);
      window.clearTimeout(hintTimer.current);
      hintTimer.current = window.setTimeout(() => setShowHint(false), 1800);
    }
  }, []);

  const tick = useCallback(() => {
    if (start.current === null) return;
    const p = Math.min(1, (performance.now() - start.current) / holdMs);
    setProgress(p);
    if (p >= 1) {
      fired.current = true;
      stop(true);
      cbRef.current();
      return;
    }
    raf.current = requestAnimationFrame(tick);
  }, [holdMs, stop]);

  const begin = useCallback(() => {
    if (disabled || start.current !== null) return;
    fired.current = false;
    setShowHint(false);
    start.current = performance.now();
    raf.current = requestAnimationFrame(tick);
  }, [disabled, tick]);

  useEffect(
    () => () => {
      if (raf.current !== undefined) cancelAnimationFrame(raf.current);
      window.clearTimeout(hintTimer.current);
    },
    [],
  );

  useEffect(() => {
    if (disabled) stop(true);
  }, [disabled, stop]);

  const pct = Math.round(progress * 100);
  return (
    <span className="hold-wrap">
      <button
        type="button"
        className={`hold-btn ${className}`}
        disabled={disabled}
        title={title}
        aria-describedby={describedBy}
        data-holding={progress > 0 || undefined}
        style={{ ["--hold" as string]: `${pct}%` }}
        onPointerDown={(e) => {
          if (e.button !== 0) return;
          begin();
        }}
        onPointerUp={() => stop(false)}
        onPointerLeave={() => start.current !== null && stop(false)}
        onPointerCancel={() => stop(true)}
        onBlur={() => stop(true)}
        onContextMenu={(e) => e.preventDefault()}
        onKeyDown={(e) => {
          if (e.key !== "Enter" && e.key !== " ") return;
          e.preventDefault();
          if (!e.repeat) begin();
        }}
        onKeyUp={(e) => {
          if (e.key !== "Enter" && e.key !== " ") return;
          e.preventDefault();
          stop(false);
        }}
        onClick={(e) => e.preventDefault()}
      >
        <span className="hold-fill" aria-hidden="true" />
        <span className="hold-label">{children}</span>
      </button>
      <span className="hold-hint" role="status" aria-live="polite">
        {showHint ? hint : ""}
      </span>
    </span>
  );
}
