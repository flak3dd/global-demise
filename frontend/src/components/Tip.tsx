import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";

interface TipProps {
  tip: ReactNode;
  children: ReactNode;
  className?: string;
}

/**
 * Accessible institutional tooltip primitive:
 * - Opens on pointer hover, keyboard focus, and touch tap/click.
 * - Closes on Escape, pointer leave, blur, scroll, or outside tap.
 * - Rendered via portal with viewport-clamped fixed positioning so it never clips
 *   inside overflow containers or causes horizontal overflow on 375px viewports.
 */
export function Tip({ tip, children, className = "" }: TipProps) {
  const [open, setOpen] = useState(false);
  const [coords, setCoords] = useState<{ top: number; left: number; placement: "top" | "bottom" }>({
    top: 0,
    left: 8,
    placement: "bottom",
  });
  const triggerRef = useRef<HTMLSpanElement>(null);
  const popRef = useRef<HTMLDivElement>(null);
  const tipId = useId();

  const reposition = useCallback(() => {
    const el = triggerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const popW = popRef.current?.offsetWidth ?? 260;
    const popH = popRef.current?.offsetHeight ?? 64;
    const pad = 8;
    const vw = window.innerWidth;
    const vh = window.innerHeight;

    const centeredLeft = rect.left + rect.width / 2 - popW / 2;
    const left = Math.max(pad, Math.min(vw - popW - pad, centeredLeft));

    const preferBottom = rect.bottom + 6 + popH <= vh - pad || rect.top - 6 - popH < pad;
    const top = preferBottom ? rect.bottom + 6 : Math.max(pad, rect.top - popH - 6);

    setCoords({ top, left, placement: preferBottom ? "bottom" : "top" });
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    reposition();
  }, [open, tip, reposition]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    const onPointerDown = (e: PointerEvent) => {
      const t = e.target as Node | null;
      if (t && (triggerRef.current?.contains(t) || popRef.current?.contains(t))) return;
      setOpen(false);
    };
    const onViewportChange = () => reposition();

    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("resize", onViewportChange);
    window.addEventListener("scroll", onViewportChange, true);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("resize", onViewportChange);
      window.removeEventListener("scroll", onViewportChange, true);
    };
  }, [open, reposition]);

  return (
    <>
      <span
        ref={triggerRef}
        className={`tip ${open ? "tip-open" : ""} ${className}`.trim()}
        tabIndex={0}
        aria-describedby={open ? tipId : undefined}
        onMouseEnter={() => setOpen(true)}
        onMouseLeave={() => setOpen(false)}
        onFocus={() => setOpen(true)}
        onBlur={() => setOpen(false)}
        onClick={(e) => {
          e.stopPropagation();
          setOpen((prev) => !prev);
        }}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            setOpen((prev) => !prev);
          }
        }}
      >
        {children}
      </span>
      {open && typeof document !== "undefined"
        ? createPortal(
            <div
              ref={popRef}
              id={tipId}
              role="tooltip"
              className="tip-pop"
              data-placement={coords.placement}
              style={{ top: `${coords.top}px`, left: `${coords.left}px` }}
            >
              {tip}
            </div>,
            document.body,
          )
        : null}
    </>
  );
}
