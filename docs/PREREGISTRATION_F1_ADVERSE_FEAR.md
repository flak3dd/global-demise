# Program F1 Pre-Registration: Adverse-Only Fear Sizing & Schmitt-Trigger Decoupling (Architecture Test)

- **Status:** **FROZEN — SIGNED OFF WITH 3 RECORDED NOTES (2026-12-16)** (zero Program F1 runs executed prior to freeze)
- **Date frozen:** 2026-12-16
- **Baseline commit:** `1f07545`
- **Dataset:** `data/licensed_cme31/` (primary `FINANCIAL_14_ROOTS`; diagnostic `CORE_8_ROOTS` on `data/licensed_curve/`)
- **Holdout protection:** Tail `756` trading days (`2023-12-13 -> 2026-12-15`) remain **STRICTLY LOCKED AND UNTOUCHED**. **Program F1 NEVER opens the confirmation holdout under any outcome** — it decides solely which fear-sizing architecture carries into the subsequent Financials-Trend Pivot pre-registration.
- **Live capital status:** **BLOCKED**, unchanged.

---

## 1. Purpose & Architectural Hypothesis

Across `29` registered trials, the **Fear overlay** is the only non-directional subsystem with consistent empirical evidence (`-15.0%` CVaR95 on 18y licensed, `-32.4%` on 5y), while `A2_fin14_C1 @ $1M` whole-lot (`+0.733` ExSh, `5/5` positive folds, `PSR = 0.979`, `DSR = 0.550 @ M=20`) is the sole surviving directional sleeve.

However, the current sizing layer (`engine.py`, `core/sizing_c.py`) couples **two potentially conflicting mechanisms**:
1. **Symmetric fear shrink (`m_fear` + `fear_rising`):** Shrinks exposure and blocks entries **equally** whether elevated stress is moving *against* the book (e.g., long `ES` in a crash, long `ZB` in the 2022 inflation selloff) or *in favor* of the book (e.g., short `ES`/`ZB` riding a crisis downtrend, long `ZB` in a flight-to-quality rally).
2. **Double-compounding with the 4-state Schmitt trigger (`m_reg`):** Multiplies continuous `m_fear(F~)` (`[0.35, 1.0]`) by discrete `REGIME_MULTIPLIER[regime]` (`CALM=1.00`, `ANXIETY=0.90`, `EUPHORIA=0.50`, `PANIC=0.35`), compounding down to `0.35 × 0.35 = 0.1225` in `PANIC` on top of `sigma_fc_ann` volatility targeting.

Program **F1** cleanly separates these two effects in a zero-new-parameter factorial architecture test.

---

## 2. Exact Four-Arm Architecture Design (Zero Tuned Parameters)

All four arms share identical signal direction (`C1` on `fin14`), volatility forecast (`sigma_fc_ann`), `4.0`-ATR stop (`0.6%` book risk), `2%` gap cap, `M_corr`, stressed margin (`1.5×` in `ANXIETY`/`PANIC`), `--next-open` execution, and frozen fear parameters (`kappa = 0.50`, `floor = 0.35`). Only direction-book fear scaling and the Schmitt sizing multiplier vary:

| Arm ID | Direction `m_fear` | Direction `fear_rising` Gate | Direction Schmitt `m_reg` | Purpose |
|---|---|---|---|---|
| **`F1_base`** | Symmetric `m_fear(F~)` | Symmetric (`feats.fear_rising`) | Coupled (`CALM 1.00 / ANX 0.90 / EUPH 0.50 / PANIC 0.35`) | Existing architecture control (must match Trial 16 `A2_fin14_C1 @ $1M` `+0.733`) |
| **`F1_no_fear`** | Off (`1.0`) | Off (`False`) | Decoupled (`1.0`) | Pure vol-target control (`sigma_fc_ann` + stop/gap/margin caps only) |
| **`F1_decoupled_sym`** | Symmetric `m_fear(F~)` | Symmetric (`feats.fear_rising`) | **Decoupled (`1.0`)** | Isolates splitting the Schmitt trigger from continuous fear sizing |
| **`F1_adverse_only`** | **Adverse-only `m_fear(F~)`** | **Adverse-only (`feats.fear_rising and adverse`)** | **Decoupled (`1.0`)** | Primary candidate: continuous fear applies strictly when stress opposes position direction |

### Frozen Causal Definition of `adverse` (Zero Free Parameters)
Evaluated strictly from bar-$t$ causal `CommodityFeatures` (`feats.ret_5d_z` = 5-session vol-normalized return) and direction-book signal `d_eff`:
$$\text{adverse}_{c,t} \;\iff\; \big(\text{sign}(d_{\text{eff},c,t}) \cdot \text{ret\_5d\_z}_{c,t} \le 0\big) \;\lor\; \neg\text{finite}(\text{ret\_5d\_z}_{c,t})$$

- **Why `sign(d_eff) * ret_5d_z <= 0` instead of static `skew_sign`:** Handles regime-flipping assets cleanly without hindsight (e.g., `ZB`/`ZN` rallying UP in 2020 COVID hurts shorts and helps longs; `ZB`/`ZN` crashing DOWN in 2022 inflation hurts longs and helps shorts; `ES` crashing DOWN hurts longs and helps shorts).
- **Signal-sign vs. held-position edge case (frozen choice):** Because the predicate keys off the target signal sign `sign(d_eff)` rather than the currently held position sign, (a) a flat book with a weak positive signal in a falling market counts as **adverse** (protecting against initiating into adverse stress), and (b) a held long whose signal has flipped negative in a falling market counts as **favorable** while still exposed (allowing the reversal rather than blocking the flip). This behavior is intentionally frozen before results and is covered by the §4 anti-tuning rule (no post-hoc switching to held-position sign).
- **When `adverse == True`:** `m_fear_eff = m_fear(feats.f_tilde; kappa=0.50, floor=0.35)` and `fear_rising_eff = feats.fear_rising`.
- **When `adverse == False` (favorable stress tailwind):** `m_fear_eff = 1.0` and `fear_rising_eff = False`. Volatility scaling (`sigma_fc_ann`), `4-ATR` stop, `2%` gap cap, `M_corr`, and `1.5×` stressed margin remain 100% active.
- **Note on Schmitt trigger decoupling (`m_reg = 1.0`):** `RegimeMachine` still runs for stressed margin (`1.5×`), `M_corr`, telemetry, and tactical routing (`H1`/`H2a`); only the redundant direction-sizing multiplier `m_reg` is set to `1.0` in `F1_no_fear`, `F1_decoupled_sym`, and `F1_adverse_only`.

---

## 3. Single Deciding Benchmark, Vol-Normalized Metrics & Lean Trial Budget

### Single Deciding Benchmark (Zero Tier Shopping)
- **Primary (SOLE deciding benchmark):** **`fin14_C1 @ $1,000,000` whole-lot CME (`prefer_micro=False`)** on `data/licensed_cme31/` (`5` purged folds, `purge_days = 5`, `holdout_days = 756` reserved untouched `2023-12-13 -> 2026-12-15`, `--next-open`, tactical `H1/H3/H2b` off). Chosen because all `14/14` financial roots (Equities, US Treasuries, FX) trade whole lots cleanly at `$1M`, avoiding `$250k` Treasury lot-flooring distortion.
- **Diagnostic-only cross-checks (non-deciding, explicitly logged):**
  1. `fin14_C1 @ $250k` fractional (granularity-free consistency check for `F1_adverse_only` vs `F1_base`).
  2. `core8` 18y licensed `H5+H6` pre-holdout (`<= 2023-12-12`, `$250k` whole-lot) **tail-risk safety check** confirming `F1_adverse_only` does not degrade commodity `TailRatio` (`CVaR95_daily / std_daily`) by `> 15%` vs `F1_base`.

### Exact Trial Budget (`5` New Registry Entries -> `M = 30..34`)
- `F1_base` on `fin14_C1 @ $1M` is run strictly as a regression verification against Trial 16 (`+0.733`) — **0 new trials**.
- `3` new primary trials registered monotonically in `data/trial_registry.jsonl`: `F1_no_fear` (`M=30`), `F1_decoupled_sym` (`M=31`), `F1_adverse_only` (`M=32`).
- `2` diagnostic cross-check trials registered monotonically: `F1_adverse_only` on `fin14_250k_frac` (`M=33`) and `core8` 18y pre-holdout (`M=34`).

### Strictly Vol-Normalized Endpoints (No Credit for Merely Running Higher Vol)
Removing `m_reg` or relaxing favorable-side fear mechanically raises average exposure, so raw dollar PnL is NOT judged. Every arm is evaluated strictly on vol-normalized ratios:
1. **Pooled Traded Excess Sharpe (`ExSh`)** & **Calendar Pooled Excess Sharpe** + **PSR (`> 0`)** + **DSR (`M`)**
2. **Unitless Tail Thickness (`TailRatio`):** $\text{CVaR}_{95,\text{daily}} / \sigma_{\text{daily}}$ (lower is better)
3. **Vol-Normalized Drawdown (`DD_per_Vol`):** $|\text{Worst\_Fold\_MaxDD}| / \sigma_{\text{realised,ann}}$ (lower is better)
4. **Excess Calmar (`Calmar_Ex`):** $\text{Excess\_CAGR} / |\text{Worst\_Fold\_MaxDD}|$
5. **Realised Vol / Target Vol Utilization** & **Total Fills / Execution Cost Ratio**

---

## 4. Binding Decision & Kill Rules (Pre-Holdout Only — Zero Holdout Opening)

Evaluated exclusively on the primary `fin14_C1 @ $1M` benchmark (with the `core8` commodity tail safety guardrail):

1. **Adopt `F1_adverse_only`** strictly for the upcoming **Financials-Trend Pivot (`fin14`, `$1M` institutional whole-lot tier)** ONLY IF **ALL FOUR** hold:
   - `ExSh(F1_adverse_only) >= ExSh(F1_base) + 0.05` **AND** `ExSh(F1_adverse_only) > ExSh(F1_no_fear)`
   - `TailRatio(F1_adverse_only) <= TailRatio(F1_no_fear)` (proves genuine vol-normalized tail compression over pure vol-targeting)
   - `DD_per_Vol(F1_adverse_only) <= 1.10 * DD_per_Vol(F1_base)` **AND** `Positive Folds >= 4/5`
   - Commodity safety guardrail: `core8` `TailRatio(F1_adverse_only) <= 1.15 * TailRatio(F1_base)`
   - *Scope of adoption (explicit):* Passing adopts the winning fear architecture **exclusively for the `$1M` financials pivot**. The `core8` diagnostic is strictly a tail-safety guardrail, **not** evidence that the architecture improves commodities; adoption does **not** carry over automatically to any future `$250k` commodity book without its own separate pre-registered check.
   - *Margin honesty note:* With `5` folds and `M = 34`, a `+0.05` ExSh delta alone is well within statistical noise and is accepted here **only** because it is paired with the four joint compensating guards above; the §5 results write-up must report the exact observed ΔExSh, PSR, and DSR candidly without framing a thin margin as decisive on its own.
2. **Adopt `F1_decoupled_sym`** (under the same `$1M` financials-pivot scope and honesty caveat) if `F1_adverse_only` fails above, AND `F1_decoupled_sym` clears the identical four criteria vs `F1_base` and `F1_no_fear`.
3. **Kill adverse-only / decoupled fear** if neither clears:
   - If `F1_no_fear` beats all three fear arms on **both** `ExSh` and `TailRatio`, document honestly that the fear overlay adds no vol-normalized edge on `fin14_C1` (vol-targeting `sigma_fc_ann` suffices).
   - If `F1_base` beats both new arms, keep the existing coupled architecture unchanged.
   - **Hard anti-tuning rule:** No sweeping `ret_5d_z` to `3d/10d/20d`, no adding a deadband around `0.0`, no re-tuning `kappa` or `floor`, and no blending `skew_sign` post-hoc.
4. **Holdout firewall:** Regardless of which architecture wins, the `2023-12-13 -> 2026-12-15` confirmation holdout remains **LOCKED** until a separate Financials-Trend Pivot pre-registration is frozen and signed off.
