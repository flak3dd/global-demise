# MacroSentiment Alpha v3.2 — Frozen Pre-Registration: Option D (`D1` Physical Calendar Spreads)

- **Status:** **FROZEN** (adopted 2026-12-15 prior to implementing or executing any Option D spread code)
- **Baseline commit:** `1555c31` (following `KILL B` + `KILL C` on 8-market outrights)
- **Live capital status:** **BLOCKED** (unchanged; Option D is a complementary research sleeve and never authorises live capital on its own)
- **Datasets:**
  - Licensed individual-contract OHLCV archive: `data/licensed_curve` (`100.0%` exact paired `c1–c2`, roll-window `c2–c3`, and same-pair `t+1` next-open availability across all 6 physical roots over `2019-01-01 -> 2023-12-08`, `1,244` sessions).
  - Point-in-time historical news archive: `data/historical_cache/news_archive.sqlite3` (`7,447` items spanning `2019-01-03 -> 2026-12-11` after `2019–2021` backfill; `2,652` pre-holdout items across `2019–2023`).

---

## 1. Universe & Economic Scope (Frozen Before Any Run)

- **Included (6 physical storage-constrained roots):** `("CL", "NG", "HG", "ZC", "ZS", "ZW")`.
- **Excluded upfront on economic grounds (`GC`, `SI`):** Precious metals are financial carry curves (`r_usd - lease_rate`), with 1-day spread std `52–54×` smaller than outrights (`$3.2/day` `MGC`, `$8.6/day` `SIL`); round-turn spread commissions consume >20–50% of a 1-sigma daily move.
- **Contract size:** **Full-size CME calendar spreads** (`CL $1,000/pt`, `NG $10,000/pt`, `HG $25,000/pt`, `ZC/ZS/ZW $50/pt`), where pre-holdout 1-day spread std is `$72–$283/spread` — whole-lot friendly at `$250k` equity (including `ZS`, which had 0 outright fills) with `3–4×` lower commission drag than micros.

---

## 2. Atomic Calendar-Spread Execution, Roll Hygiene & Cost Model (Frozen)

- **Active prompt pair on date `d`:** `(c1, c2)` (`+1 c1, -1 c2`) outside `c1`'s roll window; `(c2, c3)` (`+1 c2, -1 c3`) inside `in_roll_window(spec, d, hol)` (`buffer_bdays = 5`).
- **Strict `--next-open` execution (mandatory):**
  - Signals are evaluated at settlement close of session `t` using ONLY bars `<= t` and PIT news with `prev_settle < available_ts <= settlement_utc(spec, t)`.
  - Entries fill at **session `t+1` exact paired OPEN**: `entry_spread = open(near, t+1) - open(far, t+1) + slip_pts`.
  - Exits fill at **session `t_exit + 1` exact paired OPEN**: `exit_spread = open(near, t+1) - open(far, t+1) - slip_pts`.
  - Daily mark-to-market uses exact same-pair `(near, far)` settlement closes (zero synthetic splice across rolls).
  - Non-positive price guard (`open <= 0` or `close <= 0` on either leg) blocks new entries and forces next-open exit on open spreads.
- **Costs & margin (conservative CME ICS schedule):**
  - Commission: **`$4.50` per spread per side** (`2 legs × $2.25` = **`$9.00` round-turn**).
  - Slippage: `1` tick per side in normal spread vol; `2` ticks per side when `|delta_sp| > 2 × spread_atr20`.
  - Margin: `25%` of outright CME initial margin (`75%` SPAN intra-commodity offset), stressed `1.5×` when `|delta_sp| > 2 × spread_atr20`; portfolio margin cap `40%` equity; idle cash earns `4.25%` T-bill rate (matching main engine for apples-to-apples Excess Sharpe).
- **Risk sizing & exits (shared identically across all D1 arms):**
  - Causal 20-session spread volatility `spread_atr20` = EWMA(`halflife=14`, min `10` same-pair obs) of `|delta_sp|`, strictly prior `t-1`.
  - Risk budget per trade: `0.50%` of equity (`$1,250` at `$250k`), stop distance `2.5 × spread_atr20` (min `4 ticks`), whole-lot floored (`max 10` spreads/root, max `1` open spread per root — no pyramiding).
  - Exits (evaluated at close `t`, filled at `t+1` open):
    1. Hard disaster stop: `sp_close(t) <= entry_spread - 2.5 × entry_spread_atr`
    2. Profit target: `sp_close(t) >= entry_spread + 3.5 × entry_spread_atr`
    3. Time horizon: `15` holding sessions
    4. Mandatory pre-roll exit: if an open spread's near leg enters `in_roll_window` (never hold into FND/LTD delivery)
  - Circuit breaker: identical `-2%` daily / `-6%` halve / `-10%` halt / `-15%` lock thresholds.

---

## 3. Frozen Arms (Pre-Registered Variants)

1. **`D1a` — Conflict / Supply-Disruption News Long Front Spread:**
   - **Pre-holdout event audit (`2019–2023`, zero PnL peeking):** `94` candidate root-days balanced across all 6 roots (`CL: 24`, `ZW: 21`, `ZS: 19`, `HG: 12`, `ZC: 12`, `NG: 6`).
   - **Trigger at close `t`:** At least one PIT headline arriving in `(prev_settle, settle_t]` targeting root `r` in channels `{"GEOPOLITICAL", "SUPPLY_DISRUPTION", "POLICY_OPEC"}` with either `tier1 == True` OR `>= 2` corroborated headlines on root `r` in that window, **AND** physical curve confirmation `sp_close(t) > sp_close(t-1)` (same pair — confirms front-end tightening rather than demand collapse).
2. **`D1b` — Curve-Observable Physical Tightness Breakout Long Front Spread:**
   - **Trigger at close `t` (pure curve data across all `1,244` pre-holdout sessions):**
     - Causal 5-session same-pair spread widening z-score `z_dsp5 = (sp_t - sp_{t-5}) / max(spread_std_20(t-1) * sqrt(5), 2 * tick) >= 1.75`, **AND**
     - Anti-glut filter: either `sp_t > 0.0` (backwardated) OR `sp_t > median_60(active_spreads, <= t-1)` (not buying dead-cat bounces during a storage-glut collapse).
3. **`D1a+D1b` — Combined Option D Sleeve:**
   - Union trigger (`D1a` OR `D1b`), max `1` open spread per root, identical sizing/stops/exits.

---

## 4. Walk-Forward Split, Holdout Lock & Pass/Kill Criteria (Frozen)

- **Warm-up:** First `60` sessions (`2019-01-02 -> 2019-03-28`) warm up causal spread vol & 60d medians without trading.
- **Pre-holdout walk-forward:** `2019-03-29 -> 2023-12-08` (`1,184` OOS sessions) across **`4` purged folds** (`5d` purge, `~296d`/fold), `$250k` whole-lot CME, `--next-open`.
- **Reserved holdout:** **`2023-12-11 -> 2026-12-14` (`756` sessions)** — strictly **UNTOUCHED** unless pre-holdout clears ALL pass criteria below.
- **Trial registry:** `D1a`, `D1b`, and `D1a+D1b` each append a row to `data/trial_registry.jsonl` (`trial_no = 5, 6, 7`; DSR evaluated at cumulative `M >= 23`).

### Pass Criteria (Required to Authorise One-Shot Holdout Evaluation)
An Option D arm passes pre-holdout iff **ALL** hold:
1. **Power floor:** `>= 30` closed trades across `>= 4` of the 6 physical roots (`< 30` trades -> `UNDERPOWERED`, cannot pass).
2. **Risk-adjusted return:** Traded Pooled Excess Sharpe **`>= +0.35`** (net of `$9/rt` commission, spread slippage, and next-open gaps) AND positive net trading PnL (`> $0`).
3. **Fold consistency:** At least `2/4` positive folds AND mean fold Excess Sharpe `> 0.0`.
4. **Concentration & regime robustness (LOMO + drop-2022):**
   - Dropping the top-1 PnL root keeps pooled Excess Sharpe **`> 0.0`** (no single-root fluke).
   - Excluding calendar year `2022` (Russia–Ukraine war outlier) keeps net trading PnL **`> $0`** (edge cannot come solely from one war year).

### Kill Criterion (`KILL D`)
If none of `D1a`, `D1b`, or `D1a+D1b` passes all 4 criteria on pre-holdout:
- **Do NOT sweep** z-thresholds (`1.75`), horizons (`15d`), stop/target ATR multiples (`2.5` / `3.5`), or channel filters on this sample.
- Leave the `2023–26` holdout unopened, commit all failure artifacts transparently to `main`, and proceed directly to **Option A (cross-asset breadth expansion to 28–35 markets)**.
