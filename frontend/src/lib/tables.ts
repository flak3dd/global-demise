import { useCallback, useState } from "react";
import { fmtQty, fmtSignedQty } from "./format";
import { signedQty, type NetPosition } from "./metrics";

/**
 * Per-key disclosure state (e.g. "N legs ▸" under a market roll-up).
 * Stores only the keys flipped away from `defaultOpen`, so new markets follow the default.
 */
export function useDisclosureSet(defaultOpen: boolean) {
  const [flipped, setFlipped] = useState<ReadonlySet<string>>(() => new Set());
  const isOpen = useCallback((key: string) => flipped.has(key) !== defaultOpen, [flipped, defaultOpen]);
  const toggle = useCallback((key: string) => {
    setFlipped((s) => {
      const n = new Set(s);
      if (n.has(key)) n.delete(key);
      else n.add(key);
      return n;
    });
  }, []);
  return { isOpen, toggle };
}

/** "Net of 2 legs: +0.024 · −0.038" (tooltip / aria text for a market roll-up). */
export function legsBreakdown(n: NetPosition): string {
  const parts = n.legs.map((l) => `${fmtSignedQty(signedQty(l))}${l.contract ? ` ${l.contract}` : ""}`);
  return `Net ${fmtSignedQty(n.netQty)} of ${n.legs.length} legs: ${parts.join(" · ")}`;
}

/** Net direction label used in pills: "▲ LONG 0.062" / "▼ SHORT 0.062" / "FLAT". */
export function netSideLabel(netQty: number, withQty = true): string {
  if (netQty > 0) return `▲ LONG${withQty ? ` ${fmtQty(netQty)}` : ""}`;
  if (netQty < 0) return `▼ SHORT${withQty ? ` ${fmtQty(Math.abs(netQty))}` : ""}`;
  return "FLAT";
}

/** Compare NET held contracts with the NET target: "At target" or "+1 to target". */
export function heldVsTarget(held: number, target: number): { text: string; atTarget: boolean } {
  const diff = target - held;
  if (Math.abs(diff) < 1e-9) return { text: "At target", atTarget: true };
  return { text: `${fmtSignedQty(diff)} to target`, atTarget: false };
}
