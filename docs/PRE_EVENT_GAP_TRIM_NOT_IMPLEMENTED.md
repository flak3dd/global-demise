# Pre-event gap trim (spec §7.2) — not implemented, and why

Source: `macrosentiment_v3.2_commodities.md` §7.2 (line 685) and §8.3.

> **Pre-event trim:** `30–60 min` before a tier-A event for `c` (§8.3), trim `c` so that its `3 × ATR_1d` gap
> exposure is `≤ 1.0%` of equity, and the portfolio's `≤ 2.0%` (unchanged rule, commodity events added).

What *is* clear: per-commodity gap exposure = `|qty| · 3 · ATR_1d · PV / equity`, reduce-only, cap 1.0%.

What is ambiguous (so this was **skipped** rather than guessed, because it changes live paper positions):

1. **Trigger.** "30–60 min before" is a window, not an instant. Is the trim evaluated once (first bar inside the
   window) or on every bar? Is the position allowed to be re-grown inside the 30-min blackout? (§8.3 says no new
   entries from −30 min, which suggests "trim once at ≤ −60 min, hold flat of growth").
2. **Portfolio 2.0%.** Sum of per-commodity gap exposures over *all* held commodities, or only those with an event
   in the window? Correlation-aware or a straight sum? Which commodity is trimmed first when the sum breaches?
3. **Sleeves.** Does the trim apply to the direction book, the tactical sleeve (which already has an OCO stop and
   open-stop-risk cap) or both? Trimming the direction book interacts with `pre_trim_qty` / `trimmed_qty`
   bookkeeping used by the 10% overlays (H2a / H2a-S / H4a).
4. **Calendar coverage.** `core/pit.py:scheduled_event_state` only models EIA WPSR (CL), EIA NG storage (NG) and NFP
   (GC/SI tier A). WASDE, Grain Stocks / Plantings / Acreage, FOMC, CPI, OPEC and expiries — all tier A in §8.3 — are
   not in the engine's calendar, so a trim would silently cover only part of the table.
5. **Re-entry.** After the event, does the book rebuild at the next rebalance (current behaviour for `m_event`) or
   wait for the next settlement?

Suggested next step: write the five answers into §7.2, extend the event calendar, then implement as a
reduce-only step in `Engine.step_bars` using `FuturesPaperBroker.reduce_position`-style partial closes, with a
property test (`gap exposure ≤ 1.0% after trim`). Nothing in the current code loosens any limit in the meantime.
