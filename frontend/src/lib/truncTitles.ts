/**
 * Tooltips for truncated text: when the pointer enters a table cell (or any `.trunc`
 * element) whose text is cut off by ellipsis, expose the full text as a native title.
 * One delegated listener; never overrides a title a component set itself.
 */
const SEL = "td, th, .trunc, .rail-name, .crow-news, .lh-head";

export function installTruncationTitles(): () => void {
  const onOver = (e: Event) => {
    const t = e.target as Element | null;
    const el = t?.closest?.(SEL) as HTMLElement | null;
    if (!el) return;
    const owned = el.dataset.autoTitle === "1";
    if (el.hasAttribute("title") && !owned) return;
    const cut = el.scrollWidth > el.clientWidth + 1;
    const text = (el.textContent ?? "").replace(/\s+/g, " ").trim();
    if (cut && text) {
      el.setAttribute("title", text);
      el.dataset.autoTitle = "1";
    } else if (owned) {
      el.removeAttribute("title");
      delete el.dataset.autoTitle;
    }
  };
  document.addEventListener("pointerover", onOver, { passive: true });
  return () => document.removeEventListener("pointerover", onOver);
}
