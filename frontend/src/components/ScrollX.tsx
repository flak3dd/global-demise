import { useEffect, useRef, useState, type ReactNode } from "react";

/**
 * Horizontal scroll container that fades whichever edge still hides columns,
 * so operators on narrow screens can see there is more table to the side.
 */
export function ScrollX({ className = "", label, children }: { className?: string; label: string; children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  const [edges, setEdges] = useState({ left: false, right: false });

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => {
      const max = el.scrollWidth - el.clientWidth;
      const left = el.scrollLeft > 2;
      const right = max - el.scrollLeft > 2;
      setEdges((e) => (e.left === left && e.right === right ? e : { left, right }));
    };
    measure();
    el.addEventListener("scroll", measure, { passive: true });
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    if (el.firstElementChild) ro.observe(el.firstElementChild);
    return () => {
      el.removeEventListener("scroll", measure);
      ro.disconnect();
    };
  }, []);

  const scrollable = edges.left || edges.right;
  return (
    <div
      ref={ref}
      className={`scroll-x ${className}`}
      data-fade-left={edges.left || undefined}
      data-fade-right={edges.right || undefined}
      tabIndex={scrollable ? 0 : undefined}
      role={scrollable ? "region" : undefined}
      aria-label={scrollable ? `${label} (scrolls horizontally)` : undefined}
    >
      {children}
    </div>
  );
}
