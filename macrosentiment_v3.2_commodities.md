# MacroSentiment Alpha Trading Bot — Commodities Edition

**Conceptual Strategy Document**
Version: 3.2 (Commodities adaptation of v3.1.1) — 2026-11-14
Status: Research / Paper-trading framework — not financial advice

**What v3.2 is.** v3.2 carries the v3.1.1 machinery over to a pooled universe of liquid commodity futures (`CL`, `NG`, `GC`, `SI`, `HG`, `ZC`, `ZS`, `ZW`). The carried-over parts are point-in-time timestamps, the hardened `RegimeMachine`, the dual-horizon `CircuitBreaker`, `position_size` with its beyond-stop gap cap, episode locks, de-clustered validation and Restart & Recovery. The inputs change to match what drives commodities: futures-options implied vol with a per-commodity skew sign, the futures curve, CFTC positioning, ETF flows, and physical tightness (inventories, cracks, spreads, lease rates). The biggest change is in design, not inputs, and it comes from the SOL paper test (§0). **Fear now sets position size, volatility targeting and entry timing. Direction comes from curve carry and time-series trend.** The `REDUCE` overlays shrink to `10%` steps.

**Reuse rule.** `regime.py`, `breaker.py`, `sizing.py`, `episodes.py` and `test_properties.py` are imported **unchanged** from v3.1.1 (§4.2, §4.4, §7.1, §7.3, Appendix A of that document) and are not reproduced here. v3.2 adds five modules, `commodity.py`, `pit.py`, `panic_kind.py`, `sizing_c.py` and `test_properties_v32.py`, which are printed in full below. Every numeric parameter that was not derived from data is marked **(new in v3.2, illustrative)**. Values inherited from v3.1.1 keep their v3.1.1 status.

---

## Changelog vs v3.1.1 (read first)

*Design changes (`v3.1.1 → v3.2`):*
- **Instrument universe:** `SPY`/`QQQ`/`MES`/`MNQ` (+ optional crypto) → **8 commodity futures** `CL, NG, GC, SI, HG, ZC, ZS, ZW`, with micro contracts (`MCL`, `MGC`, `SIL`, `MHG`, and the CBOT micro grains where listed) for small accounts (§1.1).
- **Role of `F`:** regime trigger plus direction source for `H1` → regime trigger plus **size, vol-target and entry-timing input** (`M_fear`, `vol_forecast`, `apply_timing`). `F` never sets the sign of a direction-book position (§0, §5.1, §7.1).
- **Direction source:** none (core long book was passive; `H1`/`H3` tactical) → new **direction book `D`** = carry (seasonally adjusted roll yield) + time-series trend, both documented return predictors in commodities (§5.1, Appendix C). This must be re-validated on our own data.
- **What `H2a`/`H4a` protect:** the passive core long book → the **direction book**, in whichever direction it is crowded (long legs at crowded-long extremes, short legs at crowded-short extremes).
- **Trim size:** `ρ = 1/3` of `E_core`, cumulative cap `2/3` → **`ρ = 10%`** of the current direction-book position per trim, cumulative cap **`30%`** *(new in v3.2, illustrative)*.
- **Tactical reserve:** none → **`10%` of equity held as unencumbered excess margin for `H1`/`H3`** *(new in v3.2, illustrative)*. In the SOL test `H1` could never size.
- **`F_slow` inputs:** `z_log(VIX)`, `VIX/VIX3M`, `25Δ` put/call skew → per commodity: `z_log(IV30)` (model-free from CME options; `OVX`/`GVZ` where available), `IV1m/IV3m`, and **signed** `25Δ` risk reversal using a fixed per-commodity sign map (§3.3).
- **`F_fast` inputs:** intraday Δ`log VIX` + news + social → intraday Δ`log IV` (where live), realised-vol burst, and a fear-direction-weighted price impulse, plus commodity news channels (Phase 3) (§3.1).
- **`G` inputs:** `25Δ` call skew, price stretch, IV−RV → CFTC managed-money net-length percentile, seasonally adjusted roll-yield z, ETF flow z (`GLD`, `SLV`, `USO`, `UNG`), OI-change × price-direction, and price stretch `(C − EMA50)/ATR20` (§3.4).
- **`structural_stress`:** `VIX ≥ 28` or `VIX/VIX3M ≥ 1.05` → per commodity, **any** of: IV30 above its own trailing-5y 90th percentile, IV term inversion, seasonally adjusted curve shape beyond `±2σ`, or physical tightness beyond `±1.5σ` of the PIT 5-year seasonal norm, plus a macro overlay (§3.5). All thresholds are quantiles *(new in v3.2, illustrative)*.
- **Regimes:** 4 states unchanged (`CALM`, `ANXIETY`, `PANIC`, `EUPHORIA`) → still 4 states with the same edges, dwell and severity, **plus a `panic_kind` label** on each Panic episode (`SUPPLY_SHOCK`, `DEMAND_COLLAPSE`, `MACRO_LIQUIDATION`, `UNCLASSIFIED`) taken from the curve and price, never from `F` (§4.2). The label conditions hypotheses but never changes regime transitions.
- **`RegimeParams` thresholds:** one equity-calibrated set → **per-commodity quantile re-mapping** of the same exceedance rates (§3.2). This is mechanical, logged, and not tuned.
- **Hypotheses:** `H1` (equity capitulation) → `H1` restricted to `DEMAND_COLLAPSE`/`MACRO_LIQUIDATION` Panics, traded in the **second** listed contract, with a `curve_not_breaking` veto. `H2a`/`H4a` trim the direction book. `H2b`/`H4b` stay disabled. `H3` gets commodity playbooks. The direction book is registered as **`H5` (carry)** and **`H6` (trend)** (§5).
- **Execution:** equity-index roll `±1` session around the roll date → full **roll calendar per contract**: roll `5` business days *(new in v3.2, illustrative)* before the earlier of first notice day and last trade date, done as an exchange-listed calendar spread. Also new: Panama-adjusted levels for point indicators, held-contract returns for P&L and statistics, **never** an unadjusted continuous series, a negative-price guard, margin caps, daily price limits and limit-locked marking (§8).
- **Event calendar:** CPI/NFP/FOMC → adds EIA petroleum (Wed) and gas storage (Thu), WASDE, USDA crop reports, OPEC+ meetings, the COT release, contract expiry and first notice, options expiry, and hurricane advisories (§8.3).
- **Point-in-time:** wire `available_ts` → also **agency release-time models** (`COT` Tuesday as-of / Friday 15:30 ET; EIA; USDA; FRED/ALFRED vintages), settlement-price publication times, and revision vintages (§2.2, `pit.py`).
- **Validation:** equity eras / `VIX` thresholds → commodity eras, **cross-sectional pooling with universe-wide de-clustering**, a factor-replication sanity gate, a **vol-prediction** Phase 0.5 test next to the return test, and a fear-sizing ablation as the main paper-pilot test (§10, §11.1).
- **Removed:** §8.2 Profile A ETF shorting scope (futures short symmetrically). It is replaced by §8.2 ETF-proxy scope for accounts that cannot trade futures.

*Unchanged from v3.1.1 (imported as-is):* `RegimeMachine` code and all 15 `RegimeParams` fields, with 2 tunable and 13 frozen (thresholds re-expressed per commodity by quantile mapping only). Also: `CircuitBreaker` (20d + HWM, `PROBATION`, `LOCKED` with named `manual_reset`, `2%` daily stop); `position_size` (now used as a hard cap); `EpisodeTracker`, `EpisodeLocks` (reserve / consume on fill / release); `decluster()`; the 8 Appendix A properties; the §8.1 event path; §9.2 Restart & Recovery (extended for rolls); Deflated Sharpe and the Trials Registry; `≤ 8` free parameters per hypothesis.

---

## Core Philosophy

The v3.1.1 philosophy stands: fear and greed are separate axes, every signal is a falsifiable hypothesis, and edge is counted in de-clustered episodes. Commodities add three facts:

1. **Commodities have physical fundamentals, and the futures curve prices them.** Backwardation means tight stocks now. Steep contango means a glut and paid storage. The curve is the most direct, least spoofable "sentiment" gauge in these markets, and it is also where the documented return premium sits (carry).
2. **Fear is not one-signed.** In crude, natural gas and grains, the frightening event is often a **supply shock that sends price up** (war, OPEC+ cuts, drought, a hurricane in the Gulf). Gold's calls get bid in **macro** fear. Copper is a growth asset and fears the downside. A sign that is right for `SPY` is wrong for half this universe, so every directional input carries an explicit per-commodity sign (§3.3).
3. **There is no reliable structural long drift to lean on.** Whether long-only commodity futures carry a risk premium is contested (Gorton & Rouwenhorst 2006 vs Erb & Harvey 2006; Appendix C). Much of the documented excess return is attributed to roll yield and rebalancing, not to spot drift. The v3.1.1 "trim the core long" framing therefore gives way to a symmetric direction book that can be long or short.

## 0. What the SOL Paper Test Taught Us (binding on v3.2)

The v3.1.1 machinery ran as a live paper trader and a replay on SOL (Solana) from 2026-07-26 to 2026-11-13, starting with 10 SOL. These are the actual results. **They are smoke-level: about 120 daily observations on one asset, so they are not evidence of edge.**

| Finding | Number | Consequence for v3.2 |
|---|---|---|
| Fear predicts **volatility** | v2 `F_slow` vs the next day's realised vol: Spearman IC `0.58` (t `7.8`). The v1 feature set gave `0.24`. | Use `F` (and implied vol) to **forecast vol and size positions** (§7.1). |
| Fear does **not** predict **direction** | Next-day return IC ≈ `0` for every feature, old and new | `F` never sets direction. Direction comes from carry and trend (§5.1). |
| Positioning `G` is unstable | `G`'s correlation with realised vol flipped sign between the pre-replay window (`−0.33`) and the replay window (`+0.28`) | `G` drives only small trims, never direction. Its stability across eras is a gate (§10.5). |
| Large trims destroyed value | `H4a`: `27` trims of `1/3`, net `−$145.69`. `H2a`: `1` trim, `−$12.16`. The account finished at `9.115 SOL` vs `10.000` for holding (`−0.885 SOL`). | Trims fall to `10%` steps with a `30%` cap. Trims must beat a no-trim twin on paper before they are promoted. |
| Risk control did help | USD max drawdown `23.0%` vs `37.2%` for holding (SOL-denominated drawdown `29.2%`) | Keep the regime and breaker machinery as **risk** infrastructure. |
| Threshold calibration matters | Equity-calibrated thresholds put SOL in `EUPHORIA` `23.5%` of the time. Quantile re-mapping brought it to `6.0%`. | Per-commodity quantile re-mapping is mandatory (§3.2). |
| Breaker lock starved the strategy | The breaker went `LOCKED` on 2026-08-23 and stayed there to the end of the replay. `28` of the `41` `H1` candidates were vetoed by the lock. | Report the share of opportunities lost to the breaker. Recovery needs a named `manual_reset` (unchanged). |
| `H1` never traded | At 10 SOL with no cash, its risk-sized order was about `$7`, below the `$10` minimum. | A **tactical margin reserve** and a minimum-account check per contract (§7.2). |
| Engine stalls | Two stalls. The second was traced to a market-data request with **no timeout**. | Hard timeouts on every feed request, plus watchdog SLOs (§9.2). |

---

## 1. Architecture & Deployment Profiles

```
                   ┌──────── Slow clock (daily settlement, per commodity) ────────┐
[Point-in-time  ]  │ IV30 / IV term / signed 25Δ RR → F_slow;  COT, curve, ETF,   │
[Data Store     ]──┤ OI, stretch → G;  inventories / spreads / macro → stress     ├─→ [Regime + panic_kind] ─┐
[(3 timestamps) ]  │ Fast clock (5-min Globex bars): ΔIV, RV burst, impulse, news │                         │
[+ release-time ]  └──────────────────────────────────────────────────────────────┘                         │
[  models       ]                                                                                           ▼
[Curve store: every listed contract] ─→ carry + trend → Direction book D_c ─→ [Sizing: vol target × M_fear × M_regime × M_cb, capped by stop / gap / margin] ─→ [Roll-aware execution] ─→ [Parquet/SQLite]
[Tier-1 item / live IV or price tick] ──(event path §8.1)──→ unsmoothed F_t → RegimeMachine.on_item → risk cuts
[Snapshots + decision log + roll state (§9.2)]                       [External heartbeat watchdog] ──→ flatten-only key
```

- There is **one `RegimeMachine`, `EpisodeTracker` and `PanicKindTracker` per commodity**, plus **one portfolio-level `CircuitBreaker`** on total account equity.
- The direction book rebalances **once per day** after the last settlement in the universe (grains settle earliest, energy next, then metals; see §2.4). Overlays (`H2a`/`H4a`) and risk cuts run on the bar and event clocks.

### 1.1 Instrument & Session Profiles

| Profile | Instruments | Fear feeds | Minimum capital | Role |
|---|---|---|---|---|
| **A — Micro pilot** | `MGC`, `MCL` first (then `SIL`, `MHG`, micro grains where listed) | `GVZ`, `OVX` (Cboe, RTH of the ETF options) + CME options EOD where licensed | See the §7.2 check. The paper pilot assumes **USD 250k** paper equity *(new in v3.2, illustrative)* | **Phase 1–2 paper pilot: gold + crude (§11.1)** |
| **B — Full universe** | `CL, NG, GC, SI, HG, ZC, ZS, ZW` (full size, or micros where they exist) | Model-free IV from CME options per commodity (licensed), or CME `CVOL` indices (licensed) | Account-specific (§7.2 check per contract) | Phase 3+ |
| **C — ETF proxy** (research only) | `GLD`, `SLV`, `USO`, `UNG`, `CPER`, grain ETPs | Same as A | small | Only for accounts that cannot trade futures (§8.2) |

**Contract facts** (exchange specs. Verify against the CME product pages before production; the micro listings especially change):

| Root | Exchange | Unit | Point value (USD per 1.0) | Tick (value) | Roll cycle used | Delivery | Micro |
|---|---|---|---|---|---|---|---|
| `CL` | NYMEX | 1,000 bbl | 1,000 | 0.01 (\$10) | every month | physical (Cushing) | `MCL` (100 bbl) |
| `NG` | NYMEX | 10,000 MMBtu | 10,000 | 0.001 (\$10) | every month | physical (Henry Hub) | check listing |
| `GC` | COMEX | 100 oz | 100 | 0.10 (\$10) | G J M Q V Z | physical | `MGC` (10 oz) |
| `SI` | COMEX | 5,000 oz | 5,000 | 0.005 (\$25) | H K N U Z | physical | `SIL` (1,000 oz) |
| `HG` | COMEX | 25,000 lb | 25,000 | 0.0005 (\$12.50) | H K N U Z | physical | `MHG` (2,500 lb) |
| `ZC` | CBOT | 5,000 bu | 50 per cent | ¼ cent (\$12.50) | H K N U Z | physical (shipping certs) | CBOT micro grains (check listing) |
| `ZS` | CBOT | 5,000 bu | 50 per cent | ¼ cent (\$12.50) | F H K N X (skips Q/U old/new-crop months) | physical | same |
| `ZW` | CBOT | 5,000 bu | 50 per cent | ¼ cent (\$12.50) | H K N U Z | physical | same |

> **Session handling.** CME Globex runs roughly Sunday–Friday 18:00–17:00 ET for energy and metals, while grains have a shorter, split session. Each commodity has its own `active` flag for the `RegimeMachine` (out-of-session bars add `0` dwell minutes, unchanged). `OVX`/`GVZ` update only while their ETF options trade (US RTH), so overnight the fast channel relies on futures realised-vol bursts and price impulses (§3.1), the same way v3.1.1 Profile B used `VX1` and Parkinson vol outside RTH.

---

## 2. Data Ingestion Layer

### 2.1 Sources

| Category | Sources | Captures | Spoof-resistance | Phase |
|---|---|---|---|---|
| Futures prices, whole curve | CME Globex MDP (via Databento or a broker feed), CME daily settlements | Price, curve shape, roll yield, calendar spreads, OI, volume | High | **Phase 1** |
| Implied vol (level / term / skew) | Model-free IV from CME futures-options EOD and intraday (licensed); CME `CVOL` (licensed); Cboe `OVX` (crude, from `USO` options), `GVZ` (gold, from `GLD` options) | Hedging demand, tail pricing by wing | High | **Phase 1** (`OVX`/`GVZ`), Phase 2 (CME options) |
| Positioning | CFTC Commitments of Traders, **Disaggregated** report (Managed Money, Producer/Merchant, Swap Dealers) | Speculative crowding | High (regulatory) | **Phase 1** |
| ETF flows | Issuer daily holdings / shares outstanding (`GLD`, `SLV`, `USO`, `UNG`) | Retail and institutional flow | Medium-high | Phase 2 |
| Inventories / physical | EIA Weekly Petroleum Status Report; EIA Weekly Natural Gas Storage Report; COMEX warehouse stocks (CME daily); LME stocks (licensed); USDA WASDE, Grain Stocks, Crop Progress, Export Sales | Physical tightness | High (official) | Phase 2 |
| Spreads | `RB`, `HO` futures for the 3-2-1 crack; calendar spreads from the curve store; implied lease rate (gold/silver) from the curve and a USD rate | Refining margin, prompt tightness, metal scarcity | High | Phase 2 |
| Macro overlay | Fed broad dollar index (FRED `DTWEXBGS`) or ICE `DXY` (licensed); 10y TIPS real yield (FRED `DFII10`); China manufacturing PMI (NBS / Caixin) for copper; `VIX` for cross-asset stress | Dollar, real rates, China demand | High | Phase 2 |
| News | Licensed wires; OPEC press releases; NHC advisories; USDA / EIA releases themselves | Supply disruptions, policy, weather | Medium | Phase 3 |
| Social | X, Reddit | Retail emotion | Low | Phase 4 (coherence-gated, unchanged) |

### 2.2 Point-in-Time & Leakage Rules (mandatory, extended)

All v3.1.1 rules stand: three timestamps per record (`event_ts`, `publish_ts`, `available_ts`), backtests read only `available_ts ≤ decision_ts`, and the pre-training cutoff ban applies to text models. Commodity data adds the following:

- **Agency release-time models (`pit.py`).** For a scheduled release, `event_ts` is what the number describes and `publish_ts` is the agency's release time. `available_ts = publish_ts + p95 ingest latency`. Production uses the agency's **published calendar** (`overrides`), and the weekday rule is only a flagged fallback.

  | Series | `event_ts` | Normal `publish_ts` | Notes |
  |---|---|---|---|
  | CFTC COT (Disaggregated) | Tuesday close | **Friday 15:30 ET** | Holiday weeks shift (typically to Monday). Government shutdowns have suspended releases for weeks and then backfilled them; replay the **actual** release dates. **Never** use COT at its Tuesday as-of date. |
  | EIA Weekly Petroleum Status | week ending Friday | **Wednesday 10:30 ET** | Holiday weeks shift. Figures are revised; store vintages. |
  | EIA Natural Gas Storage | week ending Friday | **Thursday 10:30 ET** | Revisions and reclassifications are stored as new vintages. |
  | USDA WASDE | month | ~monthly, **12:00 ET** | Published calendar only. |
  | USDA Crop Progress | week | Monday 16:00 ET (in season) | |
  | FRED daily series (dollar, TIPS) | day `d` | typically the next business day | Use **ALFRED** vintages where they exist. |
  | Futures settlement | trade date | after each contract's settlement window (grains, energy and metals each settle at a different time of day) | The slow channel's "daily close" is the official settlement, with `available_ts` = publication + latency. |
  | ETF holdings | day `d` | issuer file, usually the morning of `d+1` | |
- **Revisions are vintages, not overwrites** (`PITRecord.vintage`). `asof()` returns the latest event visible at `decision_ts` in the latest vintage **available** at `decision_ts`.
- **Seasonal norms are PIT.** The 5-year norm for a week or month uses only the five **prior** calendar years as they were available at `decision_ts` (`seasonal_norm()`), never the current year and never revised data from the future.
- **Backfilled history is flagged.** CFTC's Disaggregated categories start in mid-2006 but were first published in 2009 with a retroactive classification. Pre-publication rows are flagged `backfilled` in every report.
- **Continuous futures are built PIT from individual contracts** (`stitch()`). A vendor's pre-spliced continuous series (for example Yahoo `CL=F`) has an undocumented roll rule and is **banned** from backtests. It is allowed only in smoke tests.

### 2.3 Pre-filtering & Wire-Syndication Collapse

Unchanged from v3.1.1 (root-wire dedup with urgency-max, bot filter). Commodity specifics:
- OPEC/OPEC+ statements, EIA/USDA releases and NHC advisories are **tier-1 primary sources**. Their own `publish_ts` is the root, and wire re-reports merge into that root.
- Trade-press price assessments (Argus, Platts) are licensed and are used as tier-1 where licensed.

### 2.4 History Availability & Instrument Facts

| Item | Reality | Consequence |
|---|---|---|
| `OVX` / `GVZ` | Cboe indices with history from about **2007** (`OVX`) and **2008** (`GVZ`), computed from `USO`/`GLD` options | IV-based features for crude and gold start in 2007–08. `USO` options embed the ETF's roll structure, so `OVX` is a proxy, not `CL` IV. |
| CME futures-options EOD (model-free IV, `25Δ` RR, term) | Licensed (CME DataMine or a vendor). History depth varies by product and vendor; **verify the start date per product** | Until licensed: `F_slow` for `CL`/`GC` is the `OVX`/`GVZ` **level** only (neither index has a 3-month companion or a skew series, so term and skew are absent and renormalised, §3.2). For the other six, `F_slow` uses a `z_log` of 20-session realised vol as a stand-in, a registered feature change that is replaced and re-validated once options data is licensed. |
| CME `CVOL` | CME's own 30-day implied-vol indices per product; licensed; launched recently, so its history is short | A convenient live source. Too short for 20-year validation. |
| Disaggregated COT | Mid-2006 onward (backfilled until 2009); weekly | About 20 years of weekly data at most. |
| EIA weekly petroleum and gas storage | Decades of history; revisions occur | Store vintages. Early vintages may not be retrievable, so flag where only latest-vintage history exists. |
| Gold lease rates | The LBMA GOFO and lease-rate publications were **discontinued** | Use the futures-implied lease rate (`implied_lease_rate()`). |
| Negative prices | WTI's May-2020 contract settled at **−\$37.63** on 2020-04-20 | Percentage returns are undefined there. `stitch()` returns `NaN` and keeps point P&L, and sizing returns `0` for non-positive prices. Backtests must include this day. |
| Daily price limits | CBOT grains have daily price limits (reset periodically by CME, with expanded limits after a limit close). Energy and metals use dynamic circuit breakers / special price-fluctuation limits rather than hard daily limits; **verify the current rulebook** | Grain gap budgets assume `≥ 2` consecutive limit days; limit-locked positions are marked per §7.3. |
| Micro contracts | `MCL`, `MGC`, `SIL`, `MHG` launched in recent years; history is shorter than the full-size contract | Pre-launch backtests use the full-size contract scaled by the size ratio, with micro costs applied separately; flag the splice (same rule as v3.1.1 `ES→MES`). |
| Gap-through stops | Unchanged (first print after the gap) | §8 item 7. |

---

## 3. Sentiment, Fear & Greed Engine (per commodity)

Everything in this section is computed **per commodity `c`**, standardised on that commodity's own history, with the v3.1.1 transforms: a parametric `z_log` over `504` sessions for positive right-skewed stress measures, a winsorised `504d` z-score for bounded ratios and skews, and standardisation strictly up to `t − 1`.

### 3.1 Slow & Fast Fear Channels

| Channel | Cadence | Components (per commodity) | Purpose |
|---|---|---|---|
| **Slow ($F^{slow}_{c,d}$)** | Daily settlement | (1) `z_log(IV30_c)`; (2) term `IV1m/IV3m` (residualised on `log IV30`); (3) **signed** `25Δ` risk reversal `s_c · z(RR_c)` (§3.3) | Option-implied fear level, term inversion, wing demand |
| **Fast ($F^{fast}_{c,t}$)** | 5-min Globex bars | (a) intraday Δ`log IV` (when a live IV exists); (b) realised-vol burst; (c) fear-direction-weighted price impulse; (d) commodity news shock $S^{news}_{c,t}$ (Phase 3); (e) social burst (Phase 4) | Shock overrides and $\dot F$; total filter half-life `≤ 15 min` (unchanged) |

**Definitions:**
- **`IV30_c`:** the model-free 30-calendar-day implied variance from the CME options on `c`'s futures (VIX-style strip, interpolated between the two listed expiries straddling 30 days, each priced off **its own underlying future**, because commodity options on different months have different underlyings). Where unlicensed: `OVX` for `CL` and `GVZ` for `GC`, with history from 2007–08. Otherwise the component is *absent* and is renormalised per §3.2.
- **Seasonal IV (NG, ZC, ZS, ZW):** natural-gas IV rises every winter and grain IV every summer weather market. For these four, `z_log` is applied to `log IV30 − m_c(month)`, where `m_c(month)` is the PIT 5-year mean of `log IV30` for that calendar month (`seasonal_norm()`). Otherwise every January in NG would read as fear.
- **RV burst:** $b_{c,t} = \log\!\big(RV^{1h}_{c,t} / \operatorname{median}_{20}(RV^{1h}_{c,\text{same time of day}})\big)$, using 1-minute returns within the last hour. The time-of-day bucket strips the settlement-window and report-time spikes that recur daily.
- **Fear-direction impulse:** $i_{c,t} = \big(w^{up}_c \max(r^{1h}_{c,t}, 0) + w^{dn}_c \max(-r^{1h}_{c,t}, 0)\big) / \sigma^{1h}_{c}$, with $\sigma^{1h}$ the trailing 20-session std of 1h returns. Weights *(new in v3.2, illustrative)*:

  | Commodities | $w^{up}$ | $w^{dn}$ | Why |
  |---|---|---|---|
  | `CL`, `NG`, `ZC`, `ZS`, `ZW` | 1.0 | 0.5 | Supply shocks (war, OPEC+, hurricane, drought) spike price **up**. Demand crashes still count, at half weight, and are also caught by IV level/term and the curve. |
  | `GC`, `SI` | 1.0 | 1.0 | Haven bids (up) and liquidation dumps (down, e.g. a dash for cash) are both fear episodes |
  | `HG` | 0.5 | 1.0 | Copper is a growth asset; its fear is mostly to the downside |

- **News shock (Phase 3):** the v3.1.1 impulse-before-decay construction is unchanged, applied per commodity. An item contributes to $I^{news}_{c,t}$ only for commodities in its `commodities` set (§3.6), signed by the item's fear pressure for that commodity.

**Velocity** $\dot F_{c,t}$ is unchanged: `4.0 × (EWMA_15m(F_fast)[t] − EWMA_15m(F_fast)[t − 3])`, in z-units per hour on the fast channel's own 60-session scale.

### 3.2 Composite `F`, Weights, Quantile Re-mapping & Audit

The composite is unchanged from v3.1.1: $F^{raw} = \alpha F^{slow} + (1-\alpha) F^{fast}$ with $\alpha = 0.55$ fixed, re-standardised over `N = 504` sessions (expanding, minimum 252) and smoothed with $\tilde F = \text{EWMA}_{15m}(F)$. The Panic shock reads the **unsmoothed** $F$ per bar and per event (§8.1).

**Channel weights** (within-channel sums = 1.0; slow-channel weights inherited from v3.1.1; the fast "market stress" bucket keeps v3.1.1's `0.35` total, split three ways *(new in v3.2, illustrative)*):

| Channel | Feature | Within-channel | Global | Notes |
|---|---|---|---|---|
| Slow (`0.55`) | `z_log(IV30_c)` (seasonally adjusted for NG/grains) | 0.40 | 0.220 | Tail-preserving anchor |
| Slow | `IV1m/IV3m` (residualised) | 0.35 | 0.1925 | Term inversion = acute fear |
| Slow | `s_c · z(RR25_c)` | 0.25 | 0.1375 | Wing demand, with the per-commodity sign |
| Fast (`0.45`) | Δ`log IV` | 0.15 | 0.0675 | Absent outside IV hours, then renormalised |
| Fast | RV burst | 0.10 | 0.045 | Always available |
| Fast | Fear-direction impulse | 0.10 | 0.045 | Always available |
| Fast | Commodity news shock | 0.45 | 0.2025 | Phase 3; absent before then |
| Fast | Social burst | 0.20 | 0.090 | Phase 4; coherence-gated |

- **Phase renormalisation (unchanged rule).** Absent features are renormalised within their own channel, so in Phase 1–2 the fast channel is Δ`log IV` `3/7`, RV burst `2/7` and impulse `2/7` (≈ `0.43 / 0.29 / 0.29`). Outside IV hours it is RV burst `0.5` and impulse `0.5`. Every switch is logged on the bar.
- **Combined-weight audit (unchanged rule).** Report each feature's variance contribution to $F^{raw}$ at every phase gate. The pre-registered cap of `0.65` on the implied-vol family stays. *For reference, the SOL v2 feature set measured `0.64` (pre-replay window), just under the cap.*
- **Per-commodity quantile re-mapping (mandatory; mechanical, not tuned).** The v3.1.1 thresholds (`2.2, 1.8, 1.5, 1.4, 1.0, 0.7, 0.3, 0.0`) are z-levels calibrated on equity-index fear. For each commodity `c` and threshold `θ`:
  1. Take `π_θ`, the exceedance rate of `θ` on the v3.1.1 reference distribution (equity-index `F`, 2008 onward, training folds only).
  2. Set $\theta_c = Q_c(1 - \pi_\theta)$, the matching quantile of commodity `c`'s own training-fold distribution of the same variable ($\tilde F$, unsmoothed $F$, $\tilde G$ or $\dot F$).
  3. Version and log $\theta_c$ in the Trials Registry with its phase tag, and redo the mapping at every phase gate and annual review.

  This is not a free parameter, because no outcome variable is consulted, but every re-mapping still counts toward every hypothesis's DSR `n_trials` (§10.3). In the SOL test this re-mapping took Euphoria occupancy from `23.5%` to `6.0%`.
- **Collinearity:** residualise `IV1m/IV3m` and `RR25` on `log IV30` over rolling training windows (unchanged rule).

### 3.3 `25Δ` Skew Sign Map (new in v3.2)

Define the risk reversal on commodity `c` as $RR_c = IV_c(25\Delta\ \text{call}) - IV_c(25\Delta\ \text{put})$ at the 30-day tenor, read off the same options strip as `IV30`. Its fear contribution is $s_c \cdot z(RR_c)$ with a **fixed, pre-registered sign** $s_c$:

| Commodity | $s_c$ | Fear behaviour the sign encodes |
|---|---|---|
| `CL`, `NG` | **+1** | In a **supply** scare, upside calls are bid and the risk reversal rises. Crude usually trades with put skew in quiet markets (producer hedging), so a move **toward or above call parity** is the fear signal. |
| `ZC`, `ZS`, `ZW` | **+1** | Weather and supply scares (drought, export bans) bid upside calls. The grain call skew in the summer weather market is seasonal, so `z(RR)` uses the PIT seasonal adjustment as for IV. |
| `GC` | **+1** | Gold calls are bid in **macro** fear (haven demand), so rising call skew signals fear in the wider system. |
| `SI` | **+1 (provisional)** | Silver is part haven, part industrial. `+1` is the a-priori choice. Switching it to `−1` or `0` is a **registered trial** and is charged to every hypothesis. |
| `HG` | **−1** | Copper fears growth shocks, so **put** skew (falling RR) is the fear signal. |

Design notes:
- **The sign map lives only in the skew and impulse terms.** IV level and IV term inversion are direction-agnostic, so a demand collapse in crude (when put skew blows out and the `+1` skew term points the other way) still shows up through IV level (`0.40`), term inversion (`0.35`) and the curve (§3.5, §4.2). The net effect of the skew term in such episodes is reported in §10.4.
- **The sign map is frozen a priori** and is not fitted to returns. *For context: in the SOL test the skew feature's correlation with next-day realised vol was `−0.38` in the replay window but `−0.06` before it, so skew is unstable and gets the smallest slow weight.*

### 3.4 Greed / Positioning Index `G_c` (crowding)

$G_c$ is oriented so that **positive = crowded long and negative = crowded short**. It is built with the same standardisation and the 15-min EWMA ($\tilde G_c$). It is slow-only until Phase 4.

| Component | Definition | Weight | Notes |
|---|---|---|---|
| **COT managed-money net length** | $MM_{net}/OI$ from the CFTC Disaggregated report (futures + options combined), as a percentile over the trailing `156` weekly reports, mapped through a clamped probit | 0.30 | `available_ts` per `pit.py`, normally Friday 15:30 ET plus latency. **Never** at the Tuesday as-of date. |
| **Curve shape** | z of the **seasonally adjusted** roll yield $RY^{sa}_c$ (below) over `504d` | 0.20 | Steep backwardation = tight and crowded long; steep contango = glut |
| **ETF flow** | 20-session net creations/redemptions as a % of holdings, z-scored (`GLD` for `GC`, `SLV` for `SI`, `USO` for `CL`, `UNG` for `NG`) | 0.15 | No liquid ETF for `HG` or the grains, so weight is renormalised to the other components |
| **OI change × price direction** | $\Delta_{20}\log OI_c \cdot \operatorname{sgn}(r^{20d}_c)$, z-scored | 0.10 | Price up with OI up = new longs; price down with OI up = new shorts |
| **Price stretch** | $(C - \text{EMA50}_{1d}) / \text{ATR20}_{1d}$ on the Panama-adjusted series | 0.25 | Unchanged definition |

All component weights are *(new in v3.2, illustrative)*.

**Roll yield** (`roll_yield()`): $RY_c = \dfrac{\ln F_{1} - \ln F_{3}}{\tau_3 - \tau_1}$, annualised, where $F_1$ and $F_3$ are the first and third listed contracts in `c`'s roll cycle and $\tau$ is time to expiry in years. Positive means backwardation, and the value is `NaN` for non-positive prices. **Seasonal adjustment:** $RY^{sa}_c = RY_c - \overline{RY}_c(\text{front month})$, the PIT 5-year mean of $RY_c$ for the same front contract month (`seasonal_norm()`). This matters for `NG` (winter premium) and grains (old- vs new-crop spreads). For `GC`/`SI`, $RY$ is approximately $-(r_{USD} - \text{lease})$, so the implied lease rate (§3.5) is the informative part.

> **Known tension (stated, deliberate):** steep backwardation raises `G` (crowding) *and* is the carry signal that makes the direction book long (§5.1). `H2a` therefore trims a carry-long only when **all of** crowded COT, price stretch, steep backwardation **and** a `G` rollover coincide, and only in `10%` steps. Whether that beats a no-trim twin is an explicit paper-pilot test (§11.1). In the SOL test the large trims lost money.

### 3.5 `structural_stress` (physical tightness & macro overlay)

`structural_stress_c` is a **floor**, not a trigger: it blocks `CALM`/`EUPHORIA` and proposes `ANXIETY`, exactly as in v3.1.1, and it can never cause `PANIC`. It is `True` when **any** of the following holds. All thresholds are quantiles of PIT trailing distributions *(new in v3.2, illustrative)*.

| Group | Condition | Applies to |
|---|---|---|
| Implied vol | `IV30_c` (seasonally adjusted where §3.1 says so) `≥` its trailing 5-year **90th** percentile | all |
| Term inversion | `IV1m/IV3m ≥` its trailing 5-year **95th** percentile | all with options data |
| Curve | $\lvert z(RY^{sa}_c)\rvert \ge 2.0$, or $\lvert z(F_1 - F_2)\rvert \ge 2.0$ (prompt calendar spread) | all |
| Inventories vs 5-year seasonal norm | $\lvert z\rvert \ge 1.5$ against the PIT norm for that week or month, **with curve confirmation in the same direction** (tight with backwardation, or glut with contango), so stale inventory prints alone never set stress | `CL`: EIA US commercial crude and Cushing (weekly, Wed). `NG`: EIA working gas in storage (weekly, Thu). `HG`: COMEX + LME stocks (daily). `ZC`/`ZS`/`ZW`: WASDE US ending stocks-to-use (monthly). |
| Refining margin | 3-2-1 crack (`crack_321()`) z `≥ 2.0` vs its PIT seasonal norm | `CL` |
| Metal scarcity | Implied lease rate (`implied_lease_rate()`) z `≥ 2.0` | `GC`, `SI` |
| Macro overlay | `VIX ≥ 28` (the frozen v3.1.1 value) | `CL`, `HG`, `SI` (risk-sensitive) |
| Macro overlay | 20-session change in the 10y TIPS real yield or in the broad dollar index beyond its trailing 5-year 95th percentile (in either direction) | `GC`, `SI` |
| Macro overlay | China manufacturing PMI (NBS or Caixin, at its release time) at or below its trailing 5-year 10th percentile | `HG` |

Sensitivity is reported at the 85th/90th/95th percentiles for the IV condition and at `1.5 / 2.0 / 2.5σ` for the curve condition (§10.4).

### 3.6 Item Scoring & Input Security (commodity schema)

The closed schema and security rules of v3.1.1 stand (untrusted-text wrapping, no tools, strict JSON, distilled hot-path classifier, async LLM auditor, pre-cutoff rule). The schema is extended:
- `channel`: `SUPPLY_DISRUPTION` | `DEMAND_SHOCK` | `WEATHER_CROP` | `POLICY_OPEC` | `INVENTORY_SURPRISE` | `INFLATION_HAWKISH` | `DEFLATION_DOVISH` | `CREDIT_LIQUIDITY_STRESS` | `IDIOSYNCRATIC`
- `commodities`: a subset of the universe (for example `{CL}` for a pipeline outage, `{ZW, ZC}` for a Black Sea export halt).
- `fear_pressure[c] ∈ [−1, +1]` per listed commodity: `+1` = maximal fear in that market, `−1` = relief. This feeds $S^{news}_c$.
- `price_direction[c] ∈ {−1, 0, +1}`: the expected price impact. This is used **only** by `H3` playbooks (§6.3), never by `F`.
- `urgency`, `is_rumor_or_unconfirmed` and `is_retraction_or_denial` are unchanged.

### 3.7 Narrative Clustering & Retraction Decay

Unchanged from v3.1.1 (§3.5 there). Clusters carry the union of their items' `commodities`.

---

## 4. Regime Detection (per commodity)

### 4.1 Transitions & Dwell Rules

The v3.1.1 transition table, invariants and mermaid diagram apply **unchanged**: Panic shock on unsmoothed `F` with `0m` dwell, `30m` confirms, `60m` Panic exit dwell, `min_state_min = 60` for de-escalations only, a shared escalation attempt, cumulative `max_missed_bars = 1`, gap clearing, warm-up seeding to the most severe level, `NaN` fail-closed, and never `PANIC → CALM`. Only the **threshold values** differ per commodity, through the quantile re-mapping in §3.2, and only `panic_enter`/`panic_exit` remain tunable.

| From → To | Condition (per commodity, re-mapped thresholds $\theta_c$) | Confirmation | `min_state_min` |
|---|---|---|---|
| any (≠ Panic) → **Panic** | Unsmoothed $F_c \ge \theta_c(2.2)$ and $\dot F_c > 0$, or $F_c \ge \theta_c(1.8)$ and $\dot F_c \ge \theta_c(v_{fast})$, per bar **and** per event (§8.1) | `0m` | No |
| Calm / Euphoria → **Anxiety** | $\tilde F_c \ge \theta_c(1.0)$ or `structural_stress_c` | `30m` (shared attempt) | No |
| Euphoria → **Calm** | $\tilde G_c < \theta_c(0.8)$ or $\tilde F_c > \theta_c(0.3)$ | `30m` (shared attempt) | No |
| Panic → **Anxiety** | $\tilde F_c < \theta_c(1.4)$ | `60m` | Yes |
| Anxiety → **Calm** | $\tilde F_c < \theta_c(0.7)$ and not stress | `30m` | Yes |
| Calm → **Euphoria** | $\tilde G_c \ge \theta_c(1.5)$, $\tilde F_c \le \theta_c(0.0)$, not stress | `30m` | Yes |

**What the regimes mean in commodities:**
- **`EUPHORIA_c`** needs crowded positioning. Through §3.4 that means a high COT managed-money percentile, price stretch, and usually steep backwardation and ETF inflows, all at low fear. It is only the **crowded-long** extreme. The crowded-**short** extreme is not a regime. It is the predicate `crowded_short` (§6.1), because adding a fifth state would change the property-tested severity order.
- **`PANIC_c`** keeps one severity level but gets a **`panic_kind`** label (§4.2).

### 4.2 Reference Implementation

`regime.py` is imported **unchanged** from v3.1.1 §4.2, with one `RegimeMachine(RegimeParams(**theta_c))` per commodity. `RegimeParams` is a frozen dataclass, so per-commodity values are separate instances, each snapshotted with its parameters (§9.2).

**`panic_kind` (new in v3.2).** When a commodity's `RegimeMachine` commits a transition into `PANIC`, and on every later bar of the same `episode_id` until it closes, `classify()` labels the episode from the **curve and price**, never from `F` (which is direction-agnostic by design):

| Label | Rule *(thresholds new in v3.2, illustrative)* | Canonical example |
|---|---|---|
| `SUPPLY_SHOCK` | 5-session change in $RY^{sa}$ has z `≥ +2.0` (backwardation spike) **and** 5-session vol-normalised return z `≥ +1.0` | Crude after the Feb–Mar 2022 invasion of Ukraine; a hurricane shutting Gulf output; a drought rally in grains |
| `DEMAND_COLLAPSE` | 5-session change in $RY^{sa}$ has z `≤ −2.0` (contango blowout) **and** return z `≤ −1.0` | WTI in March–April 2020 (storage-constrained contango, a negative May-contract settlement) |
| `MACRO_LIQUIDATION` | `≥ 50%` of the universe in `ANXIETY`/`PANIC`, cross-asset stress (`VIX ≥ 28`), and return z `≤ −0.5` | Late 2008; March 2020 across metals and energy |
| `UNCLASSIFIED` | otherwise, or any non-finite input | — |

`PanicKindTracker` rules: a label is set once per `episode_id` (an `UNCLASSIFIED` episode can be upgraded once). A labelled episode **never changes label**. A contradicting classification sets `conflict`, which blocks `H1` for the rest of the episode and is logged. Gold's curve carries little supply information, so gold Panics will mostly be `MACRO_LIQUIDATION` or `UNCLASSIFIED`. That is expected and is reported in §10.4.

**Why a label and not two Panic states:** the property-tested invariants (severity ordering, legal edges, dwell, liveness) stay exactly as verified in v3.1.1. The label only conditions which hypotheses may act.

```python
# file: panic_kind.py — Panic sub-type label: supply shock vs demand collapse (v3.2; research code)
from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum


class PanicKind(Enum):
    SUPPLY_SHOCK = "supply_shock"            # price up, curve into steeper backwardation
    DEMAND_COLLAPSE = "demand_collapse"      # price down, curve into contango blowout
    MACRO_LIQUIDATION = "macro_liquidation"  # broad cross-commodity + cross-asset de-risking
    UNCLASSIFIED = "unclassified"


@dataclass(frozen=True)
class KindParams:   # all (new in v3.2, illustrative); frozen a priori, logged in the Trials Registry
    curve_z: float = 2.0         # |z| of the 5-session change in seasonally adjusted roll yield
    ret_z: float = 1.0           # z of the 5-session return (vol-normalised)
    breadth: float = 0.5         # share of the universe in ANXIETY or PANIC
    breadth_ret_z: float = -0.5


def classify(d_ry_z: float, ret_z: float, breadth: float, macro_stress: bool,
             p: KindParams = KindParams()) -> PanicKind:
    """Label a Panic from the curve and price, never from F (F is direction-agnostic)."""
    if not all(math.isfinite(x) for x in (d_ry_z, ret_z, breadth)):
        return PanicKind.UNCLASSIFIED                       # fail safe: UNCLASSIFIED blocks H1
    if d_ry_z >= p.curve_z and ret_z >= p.ret_z:
        return PanicKind.SUPPLY_SHOCK
    if d_ry_z <= -p.curve_z and ret_z <= -p.ret_z:
        return PanicKind.DEMAND_COLLAPSE
    if breadth >= p.breadth and macro_stress and ret_z <= p.breadth_ret_z:
        return PanicKind.MACRO_LIQUIDATION
    return PanicKind.UNCLASSIFIED


@dataclass
class PanicKindTracker:
    """One label per Panic episode_id (§4.4). UNCLASSIFIED may be upgraded once; a labelled
    episode never changes label. A contradicting label sets `conflict`, which blocks H1 for
    the rest of the episode (logged)."""
    labels: dict = field(default_factory=dict)
    conflicts: set = field(default_factory=set)

    def update(self, episode_id: str, kind: PanicKind) -> PanicKind:
        cur = self.labels.get(episode_id, PanicKind.UNCLASSIFIED)
        if cur is PanicKind.UNCLASSIFIED:
            self.labels[episode_id] = kind
        elif kind is not PanicKind.UNCLASSIFIED and kind is not cur:
            self.conflicts.add(episode_id)
        return self.labels[episode_id]

    def h1_eligible(self, episode_id: str) -> bool:
        return (self.labels.get(episode_id) in (PanicKind.DEMAND_COLLAPSE,
                                                PanicKind.MACRO_LIQUIDATION)
                and episode_id not in self.conflicts)

    def snapshot(self) -> dict:
        return {"labels": {k: v.value for k, v in self.labels.items()},
                "conflicts": sorted(self.conflicts)}

    @classmethod
    def restore(cls, snap: dict) -> "PanicKindTracker":
        return cls({k: PanicKind(v) for k, v in snap["labels"].items()}, set(snap["conflicts"]))


if __name__ == "__main__":
    assert classify(2.5, 1.8, 0.1, False) is PanicKind.SUPPLY_SHOCK      # e.g. Mar-2022 crude
    assert classify(-3.0, -2.5, 0.2, False) is PanicKind.DEMAND_COLLAPSE  # e.g. Apr-2020 WTI
    assert classify(-0.5, -1.2, 0.75, True) is PanicKind.MACRO_LIQUIDATION
    assert classify(math.nan, 0.0, 0.0, False) is PanicKind.UNCLASSIFIED
    t = PanicKindTracker()
    t.update("CL:panic:1", PanicKind.UNCLASSIFIED)
    assert not t.h1_eligible("CL:panic:1")
    t.update("CL:panic:1", PanicKind.DEMAND_COLLAPSE)
    assert t.h1_eligible("CL:panic:1")
    assert t.update("CL:panic:1", PanicKind.SUPPLY_SHOCK) is PanicKind.DEMAND_COLLAPSE
    assert not t.h1_eligible("CL:panic:1")                                # conflict blocks H1
    assert PanicKindTracker.restore(t.snapshot()).snapshot() == t.snapshot()
    print("panic_kind.py: all asserts passed")
```

### 4.3 Design Decisions Resolved in v3.2

1. **One machine per commodity, one breaker per account.** Fear is local (an `NG` storage scare says nothing about gold), but losses are pooled, so the circuit breaker sees total equity.
2. **No new regime states.** Supply versus demand is a label; crowded-short is a predicate. Both keep Appendix A properties 1–6 valid without modification.
3. **`F` is direction-agnostic.** The sign map shapes only *which* moves count as fear (skew, impulse). Direction for any position comes from §5.1 or from a hypothesis's own playbook.
4. **Thresholds by quantile, not by search** (§3.2). Only `panic_enter`/`panic_exit` are tuned, on pooled training folds, and they are charged to every hypothesis.

### 4.4 Episodes, Swings & Lock Keys

`episodes.py` is imported unchanged (`EpisodeTracker` with a `24 h` merge window, `swing_id`, `EpisodeLocks` reserve/consume/release, `decluster()`). Commodity specifics:
- Lock keys carry the commodity root (`"CL:panic:…"`). A **roll does not end an episode or release a lock**. The episode belongs to the commodity, not to the contract month.
- **Universe-wide de-clustering for evidence.** Commodity Panics co-occur (crude and products; corn, soy and wheat; every market in 2008 and 2020). `decluster()` runs over **all** instrument-episodes across the universe, with the same `[open, close + 2d]` single-linkage rule, and every count in §10 is a de-clustered count. Per-sector de-clustered counts are reported as well.

---

## 5. Hypothesis Register

| ID | Hypothesis | Action | Default status | Horizon & stop TF | Baseline & hurdle |
|---|---|---|---|---|---|
| **H5** | **Carry:** seasonally adjusted roll yield predicts the sign of excess return | Direction book, long or short | **Enabled (Core, Track 1)** | rebalanced daily, holding weeks to months; stop: §6.4 | Equal-risk long-only roll (passive); cash/T-bill; must beat published-style carry on our own data (§10.6) |
| **H6** | **Trend:** time-series momentum over 1/3/12-month lookbacks | Direction book, long or short | **Enabled (Core, Track 1)** | as `H5` | Single 12-month TSMOM; passive; T-bill |
| **H1** | `DEMAND_COLLAPSE` or `MACRO_LIQUIDATION` Panic + decelerating fear + price holding + curve not breaking → rebound | `LONG` the **second** listed contract | Enabled (Pilot Track 2, `r ≤ 0.15%`) | 1–10d (`ATR_1d`) | `IV30_c` above its 80th percentile and falling; vol-matched passive; T-bill |
| **H2a** | `EUPHORIA_c` (crowded long + stretch + steep backwardation) + greed rolling over → trim the direction book's long | `REDUCE` (`10%` step) | Enabled (Overlay, Track 1) | 2–15d (`ATR_1d`) | **No-trim twin** of the direction book; must improve OOS Calmar/Sharpe net of costs |
| **H2a-S** | Mirror: `crowded_short` + downside stretch + steep contango + `G` turning up → trim the direction book's short | `REDUCE` (`10%` step) | Enabled (Overlay, Track 1); shares `H2a`'s parameters (symmetric, no new parameters) | 2–15d | No-trim twin |
| **H2b** | As `H2a` → standalone tactical short | `TACTICAL_SHORT` | **Disabled** (research only) | 2–10d | Must beat the direction book's own signal after roll costs |
| **H3** | Tier-1 commodity cluster + bounded pullback/breakout → continuation | `LONG`/`SHORT` per playbook (§6.3) | Enabled (Phase 3+) | 4h–3d (`ATR_1h`) | Identical breakout without the narrative filter |
| **H4a** | Greed-fade divergence at a confirmed swing high (or swing low, mirrored) → trim the direction book | `REDUCE` (`10%` step) | Enabled (Overlay, Track 1) | 1–5d (`ATR_1d`) | No-trim twin; 1h RSI divergence |
| **H4b** | As `H4a` → standalone short | `TACTICAL_SHORT` | **Disabled; not registered until `H2b` is promoted** | 1–5d | — |
| — | Supply-shock spike fade (short after a `SUPPLY_SHOCK` Panic decelerates) | — | **Not registered** (a separate hypothesis with its own trials budget if ever proposed) | — | — |

### 5.1 Direction Book, Reduction Fraction & Tactical Reserve (replaces the v3.1.1 core long book)

**Direction score** for commodity `c` at the daily rebalance (all inputs PIT; parameters *(new in v3.2, illustrative)*):

$$
D_c = \operatorname{clip}\Big(\,0.5 \cdot \tanh\!\big(z^{carry}_c / 2\big) \;+\; 0.5 \cdot \tfrac{1}{3}\textstyle\sum_{L \in \{21, 63, 252\}} \tanh\!\big(r^{L}_c / (\sigma_c \sqrt{L/252})\big),\; -1,\; 1\Big)
$$

- $z^{carry}_c$: $RY^{sa}_c$ standardised by its trailing 3-year std (time-series carry, so the book can be net long or net short).
- $r^{L}_c$: the cumulative **held-contract** return over `L` sessions (from `stitch()`, never an unadjusted splice); $\sigma_c$: annualised forecast vol (§7.1).
- **Free parameters charged to `H5`/`H6`:** the carry/trend blend (`0.5`), the lookback set, the `tanh` scales, and the rebalance band. That is `≤ 6`, leaving room for the 2 charged `RegimeParams`.

**Fear's role (the §0 lesson made concrete):**
- **Size:** units scale by `σ_target / σ_forecast` (vol targeting), where $\sigma_{forecast}$ blends realised vol and `IV30` (`vol_forecast()`). They also scale by $M_{fear,c} = \operatorname{clip}\big(1/(1 + 0.5 \max(\tilde F_c, 0)),\ 0.35,\ 1\big)$ *(new in v3.2, illustrative)* and by the inherited `M_regime`.
- **Timing:** while commodity `c`'s fear is **rising** ($\dot F_c > 0$ and $\tilde F_c \ge \theta_c(1.0)$), the book may only **reduce** `|position|`. Increases and sign flips wait (`apply_timing()`), and a flip goes flat first.
- **Never sign:** $D_c$ contains no `F` term, and `M_fear` is always positive.

**Reduction fraction (`H2a`, `H2a-S`, `H4a`).** Each trim cuts **`ρ = 10%`** of the current direction-book position in the crowded direction (whole contracts, truncated, never rounded up from 0). There is at most one trim per (hypothesis, `episode_id` | `swing_id`), and the cumulative cut from all overlays is capped at **`30%`** of the pre-trim position *(both new in v3.2, illustrative)*. Exposure is restored in one `reduce_only`-safe step when the episode or swing closes or the horizon ends, whichever comes first. With fewer than 10 contracts, a `10%` trim rounds to `0` and is skipped (logged `below_min_trim`). The fractional-shadow ledger (§11.1) records what the trim would have done.

**Tactical reserve.** `10%` of equity *(new in v3.2, illustrative)* is held back as **excess margin** that the direction book may not use, so `H1` and `H3` can size when they fire. The reserve counts toward neither the direction book's margin cap nor the vol target.

**Short gating.** Futures short symmetrically, so direction-book shorts (`H5`/`H6`) are enabled. `H2b`/`H4b` tactical shorts stay gated in the Trials Registry exactly as in v3.1.1.

---

## 6. Signal Generation

### 6.1 Causal, Timeframe-Bound Predicates

v3.1.1 predicates `fear_decelerating`, `price_holding`, `greed_rolling_over`, `urgency_high`, `post_shock_hold` and `greed_divergence` are unchanged in definition and are computed per commodity on the **Panama-adjusted** series, so roll gaps never create fake swings, lows or ATRs. New or changed predicates:

| Predicate | TF | Definition |
|---|---|---|
| `price_extended` | 1d | $\lvert C - \text{EMA50}\rvert / \text{ATR20} \ge \theta_c(2.5)$, in the crowded direction (above the EMA for crowded-long, below it for crowded-short) |
| `crowded_short` | 1d | $\tilde G_c \le -\theta_c(1.5)$ **and** $\tilde F_c \le \theta_c(0.5)$ **and** not `structural_stress_c` (mirror of the Euphoria entry; not a regime) |
| `greed_turning_up` | 1h | Mirror of `greed_rolling_over`: $\tilde G$ troughed `≤ −θ_c(1.5)` within 5 sessions and $\tilde G > \text{trough} + 0.5$ |
| `curve_not_breaking` | 1d | For `H1`: today's $RY^{sa}_c$ is **above** its 5-session minimum (contango has stopped widening), **and** the front-to-second spread is not at a new episode low |
| `fear_rising` | 5m | $\dot F_c > 0$ and $\tilde F_c \ge \theta_c(1.0)$ |
| `in_roll_window` | 1d | From the roll date `− 1` session to the roll date `+ 1` session (`commodity.roll_date()`): no new entries (inherited rule, now with a per-contract calendar) |
| `event_blackout` | 5m | Inside the §8.3 window for a tier-A event that affects `c` |

### 6.2 Core Loop

```text
on each tier-1 item / live IV or price tick (event path, §8.1):
  for c in item.commodities (or the ticking market):
    regime[c].on_item(now, F_unsmoothed[c], F_vel[c], stress[c])   # shock only; risk cuts immediate

on each completed 5m bar, for each commodity c with fresh data:
  F~, F, F_vel, G~, stress = engine[c].update()          # PIT inputs only
  regime[c].update(now, F~, F, F_vel, G~, stress, active=session_open[c])
  ep = episodes[c].current
  if regime[c] == PANIC: panic_kind.update(ep, classify(dRY_z[c], ret_z[c], breadth, vix_stress))
  candidates = []

  # H1: demand/macro panics only, second listed contract, curve must stop breaking
  if regime[c] == PANIC and panic_kind.h1_eligible(ep) and locks.can_enter("H1", ep, now):
      if fear_decelerating[c] and price_holding[c] and curve_not_breaking[c] \
         and not in_roll_window[c] and not event_blackout[c]:
          candidates.append(Candidate(LONG, contract=second_listed(c), tag="H1",
                                      lock_key=ep, stop_atr=ATR_1d[c], k=2.0, sleeve="tactical"))

  # Overlays trim the direction book in its crowded direction (10% steps, 30% cap)
  pos = book.direction_position(c)
  if regime[c] == EUPHORIA and pos > 0 and price_extended_up[c] and greed_rolling_over[c] \
     and locks.can_enter("H2a", ep, now):
      candidates.append(Candidate(REDUCE, c, tag="H2a", lock_key=ep, frac=0.10))
  if crowded_short[c] and pos < 0 and price_extended_down[c] and greed_turning_up[c]:
      key = crowded_short_episode_id(c)                    # EpisodeTracker on the predicate
      if locks.can_enter("H2a-S", key, now):
          candidates.append(Candidate(REDUCE, c, tag="H2a-S", lock_key=key, frac=0.10))
  if greed_divergence[c] (high, with pos > 0) or greed_divergence_low[c] (with pos < 0):
      key = swing_id(c, divergence.fractal_ts)
      if locks.can_enter("H4a", key, now):
          candidates.append(Candidate(REDUCE, c, tag="H4a", lock_key=key, frac=0.10))

  # H3: commodity playbooks (Phase 3)
  for cl in clusters.active_high_urgency(c):
      if cl.type in playbook and post_shock_hold(cl, c) and locks.can_enter("H3", cl.id, now):
          candidates.append(Candidate(playbook_side(cl, c), c, tag="H3", lock_key=cl.id,
                                      stop_atr=ATR_1h[c], k=2.5, sleeve="tactical"))

  for group in group_by_commodity(candidates):            # netting & conflicts as v3.1.1
      ... risk.approve → size (REDUCE: book.trim_units(c, 0.10, max_cum=0.30);
          tactical: position_size within the tactical reserve) → locks.reserve → submit_protected
          (lock consumed on fill, released on zero-fill)
  log_decision(); log_snapshot()

once per day after the last settlement in the universe (direction book; H5/H6):
  for c in universe:
      D = direction_score(c)                                # carry + trend, no F term
      tgt = target_contracts(equity, D, σ_target, vol_forecast(c), price[c], PV[c], n_eff,
                             ATR_1d[c], 3.0, ATR_1d[c], r, margin[c], margin_free_for_book,
                             m_fear(F~[c]), M_regime[c], M_cb, M_corr, M_event[c])
      tgt = apply_timing(book.direction_position(c), tgt - overlay_trims(c), fear_rising[c])
      if not in_roll_window[c] and not event_blackout[c]: rebalance(c, tgt)   # reductions always allowed
```

### 6.3 Playbook (commodity `PlaybookType` → side)

| `PlaybookType` | Side & scope | Caveat |
|---|---|---|
| `SUPPLY_DISRUPTION` | Long the affected commodity (`price_direction = +1`), e.g. a pipeline or export outage, a refinery fire (cracks) | Fades fast if the outage is short; requires `post_shock_hold` |
| `POLICY_OPEC` | Side from the item's `price_direction` (a cut is `+1` for `CL`); `CL` only | Pre-meeting leaks are rumours (`ρ = 0.5`). The meeting itself is a blackout (§8.3). |
| `WEATHER_CROP` | Side per `price_direction` for the named grain or `NG` | Forecast revisions reverse quickly; `H3` horizon only |
| `DEMAND_SHOCK` | Short the affected commodity (`price_direction = −1`) | Blocked when `CREDIT_LIQUIDITY_STRESS` is co-active (crowded exits) |
| `INVENTORY_SURPRISE` | Side from the release surprise vs the PIT seasonal expectation (or licensed consensus) | Only after the §8.3 post-release blackout |
| `INFLATION_HAWKISH` / `DEFLATION_DOVISH` | `GC`/`SI` via the real-yield channel (hawkish = short, dovish = long) | Requires the macro overlay to agree |
| `CREDIT_LIQUIDITY_STRESS` | Flatten tactical longs; veto `H1` while spreads widen (unchanged) | — |

### 6.4 Horizon-Matched Exits

- **Tactical (`H1`, `H3`):** unchanged from v3.1.1: a server-side stop at `2.0 × ATR_1d` / `2.5 × ATR_1h`, a `2R` target or `1.5 × ATR` trail after `+1R`, a time exit, and invalidation exits. `H1` also exits if the episode's `panic_kind` gains a `conflict`.
- **Direction book (`H5`/`H6`):** exits come from the daily rebalance (target `0`). A **disaster stop** sits at `3 × ATR_1d` beyond the rebalance price *(new in v3.2, illustrative)* as a broker-resident protective order, re-pegged at each rebalance and on every roll. It is sized consistently with the `position_size` cap, so the stop distance used in the cap is `3 × ATR_1d` for the book.
- **Overlay restores:** `reduce_only`, one step, as in §5.1.

---

## 7. Risk Management, Sizing & Circuit Breakers

### 7.1 Sizing: Vol Target × Fear, Capped by Stop, Gap and Margin

For the direction book, signed whole contracts are:

$$
u_c = \operatorname{sgn}(D_c)\cdot\min\!\Big(
\Big\lfloor \tfrac{E \cdot |D_c| \cdot (\sigma^{*}/\hat\sigma_c) / n_{eff} \cdot M_{fear,c} M_{regime,c} M_{cb} M_{corr} M_{event,c}}{P_c \cdot PV_c} \Big\rfloor,\;
\underbrace{\text{position\_size}(\cdot)}_{\text{v3.1.1: stop risk + beyond-stop gap}},\;
\Big\lfloor \tfrac{\text{margin}_{free}}{\text{IM}_c} \Big\rfloor \Big)
$$

- $\sigma^{*}$: the portfolio vol target, `10%` annualised *(new in v3.2, illustrative)*. $n_{eff}$: the effective number of independent markets (§7.2). $P_c \cdot PV_c$: contract notional.
- $\hat\sigma_c = $ `vol_forecast()` $= (1 - w)\,RV^{EWMA}_c + w\,IV30_c$ with $w = 0.5$ *(new in v3.2, illustrative)*. Implied vol enters here because fear **did** forecast volatility in the SOL test. Whether the IV blend beats realised-only is a registered test (§10.6 Phase 0.5b).
- **`position_size` (v3.1.1, unchanged code) is now a hard cap.** It uses the book's disaster-stop distance (`k = 3`, `ATR_1d`), `L_gap = 2%`, `σ_gap = 3` (grains: `σ_gap` at least two limit moves in `ATR_1d` units, whichever is larger), and the same `M_cb · M_regime · M_corr · M_event`. `M_regime` keeps v3.1.1's values (Panic `0.35`, Anxiety `0.65`, Calm `1.0`, Euphoria `0.50`), applied per commodity.
- **Margin cap:** the book may use at most `margin_free = 40% × E − tactical reserve − IM already used` *(new in v3.2, illustrative)*, using the exchange initial margin `IM_c` (stressed: `×1.5` in `ANXIETY`/`PANIC`, because exchanges raise margins in stress).
- **Non-positive prices return `0`.** Percent-notional sizing is undefined there, so the commodity is frozen to reductions only and the operator is paged.
- **Truncation toward zero; never round `0` up to `1`** (unchanged).
- **Tactical sleeve (`H1`, `H3`):** v3.1.1 `position_size` directly (`r = 0.15%` for `H1`, `0.25–0.50%` for `H3`), funded only from the tactical reserve.

```python
# file: sizing_c.py — vol-targeted direction book with fear sizing and hard caps (v3.2; research code)
from __future__ import annotations

import math

from sizing import position_size      # v3.1.1 §7.1, unchanged: stop-risk + beyond-stop gap cap


def m_fear(f_smooth: float, kappa: float = 0.5, floor: float = 0.35) -> float:
    """Fear sizing multiplier on the commodity's own smoothed F~ (z-units). 1.0 at or below
    F~ = 0, falling as fear rises; floor keeps it in (0, 1]. kappa, floor: (new in v3.2, illustrative).
    Rationale: in the SOL pilot F_slow ranked next-day realised vol (Spearman 0.58) but not
    next-day return (~0), so fear scales SIZE, never sign."""
    if not math.isfinite(f_smooth):
        return floor                                   # fail safe: minimum size, not zero-risk-on
    return min(1.0, max(floor, 1.0 / (1.0 + kappa * max(f_smooth, 0.0))))


def vol_forecast(rv_ewma_ann: float, iv30_ann: float | None, w_iv: float = 0.5) -> float:
    """Blend realised (EWMA) and 30d implied vol. Without IV, realised alone.
    w_iv: (new in v3.2, illustrative); fitted only on training folds if ever tuned."""
    if iv30_ann is None or not math.isfinite(iv30_ann) or iv30_ann <= 0:
        return rv_ewma_ann
    return (1 - w_iv) * rv_ewma_ann + w_iv * iv30_ann


def target_contracts(
    equity: float,
    direction: float,             # D_c in [-1, 1] from carry + trend (§5.1); sign = side
    sigma_target_ann: float,      # portfolio vol target, e.g. 0.10 (new in v3.2, illustrative)
    sigma_fc_ann: float,          # vol_forecast() for this contract's returns
    price: float,
    point_value: float,
    n_eff: float,                 # effective number of independent markets (§7.2)
    stop_atr: float, k_stop: float, daily_atr: float, risk_frac: float,
    margin_per_contract: float, margin_available: float,
    m_fear_c: float = 1.0, m_regime: float = 1.0, m_cb: float = 1.0,
    m_corr: float = 1.0, m_event: float = 1.0,
    max_gap_loss_frac: float = 0.02, gap_sigma: float = 3.0,
) -> int:
    """Signed whole contracts = sign(D) * min(vol-target units, stop/gap cap, margin cap).
    Truncates toward zero; never rounds 0 up to 1; any invalid input -> 0."""
    vals = (equity, sigma_target_ann, sigma_fc_ann, price, point_value, n_eff,
            margin_per_contract)
    mults = (m_fear_c, m_regime, m_cb, m_corr, m_event)
    if not math.isfinite(direction) or abs(direction) > 1.0 or direction == 0.0:
        return 0
    if any(not math.isfinite(x) or x <= 0.0 for x in vals):
        return 0                                 # includes price <= 0 (negative-price regime)
    if any(not math.isfinite(x) or x <= 0.0 or x > 1.0 for x in mults):
        return 0
    if not math.isfinite(margin_available) or margin_available <= 0.0:
        return 0
    scale = m_fear_c * m_regime * m_cb * m_corr * m_event
    notional = equity * abs(direction) * (sigma_target_ann / sigma_fc_ann) / n_eff * scale
    vt_units = math.floor(notional / (price * point_value))
    cap_units = position_size(equity, risk_frac, stop_atr, k_stop, point_value, daily_atr,
                              m_regime, m_cb, m_corr, m_event, max_gap_loss_frac, gap_sigma)
    margin_units = math.floor(margin_available / margin_per_contract)
    units = max(0, min(vt_units, cap_units, margin_units))
    return units if direction > 0 else -units


def apply_timing(current: int, target: int, fear_rising: bool, band: float = 0.25) -> int:
    """Entry timing: while the commodity's fear is rising (F_vel > 0 and F~ >= anx_enter), the
    book may only REDUCE |position| (toward 0, never through it); increases and flips wait.
    No-trade band: skip changes smaller than max(1, band * |target|) contracts.
    band: (new in v3.2, illustrative)."""
    if abs(target - current) < max(1, band * abs(target)) and not (target == 0 and current != 0):
        return current
    if not fear_rising:
        return target
    if current == 0 or (target != 0 and (target > 0) != (current > 0)):
        return 0                                           # no new risk; a flip goes flat first
    return target if abs(target) < abs(current) else current


if __name__ == "__main__":
    assert m_fear(-1.0) == 1.0 and m_fear(2.0) == 0.5 and m_fear(10.0) == 0.35
    assert vol_forecast(0.20, 0.30) == 0.25 and vol_forecast(0.20, None) == 0.20
    # Illustrative inputs only (not market data): MGC at $2,000/oz, PV $10, vol 16%/yr,
    # ATR_1d $30, $2,000 margin/contract.
    kw = dict(equity=250_000, sigma_target_ann=0.10, sigma_fc_ann=0.16, price=2_000,
              point_value=10, n_eff=4, stop_atr=30, k_stop=2.0, daily_atr=30,
              risk_frac=0.005, margin_per_contract=2_000, margin_available=50_000)
    full = target_contracts(direction=1.0, **kw)
    assert full == 1     # vol target 1.95 -> 1; stop cap 250k*0.5%/(60*10)=2; gap cap 5000/1500=3
    assert target_contracts(direction=-1.0, **kw) == -1
    assert target_contracts(direction=0.4, **kw) == 0       # 0.78 truncates to 0, never up
    assert target_contracts(direction=1.0, **{**kw, "price": -5.0}) == 0
    assert target_contracts(direction=1.0, m_cb=0.0, **kw) == 0
    assert target_contracts(direction=1.0, **{**kw, "margin_available": 1_000}) == 0
    # timing: rising fear blocks increases and flips, allows cuts
    assert apply_timing(4, 8, fear_rising=True) == 4
    assert apply_timing(4, 2, fear_rising=True) == 2
    assert apply_timing(4, -3, fear_rising=True) == 0
    assert apply_timing(0, 3, fear_rising=True) == 0 and apply_timing(0, 3, False) == 3
    assert apply_timing(8, 9, fear_rising=False) == 8       # inside no-trade band
    print("sizing_c.py: all asserts passed")
```

### 7.2 Portfolio, Sector & Pre-Event Limits

- **`n_eff` and `M_corr`:** $n_{eff} = N / (1 + (N-1)\bar\rho)$ from the trailing 1-year average pairwise correlation $\bar\rho$ of held-contract returns. $M_{corr}$ is `1` in Calm, and `1/√k` (Anxiety) or `1/k` (Panic) for the `k` commodities in the same sector that are simultaneously in `ANXIETY`/`PANIC` (correlations converge in stress; same intent as v3.1.1).
- **Sector caps** *(new in v3.2, illustrative)*: energy (`CL`, `NG`), metals (`GC`, `SI`, `HG`) and grains (`ZC`, `ZS`, `ZW`) each `≤ 40%` of total book risk; any single commodity `≤ 20%`.
- **Gross notional cap:** `≤ 3 × E` *(new in v3.2, illustrative)*.
- **Aggregate open stop risk** (tactical sleeve): `≤ 1.5%` equity (`≤ 0.75%` if any held commodity is in Panic), unchanged.
- **Pre-event trim:** `30–60 min` before a tier-A event for `c` (§8.3), trim `c` so that its `3 × ATR_1d` gap exposure is `≤ 1.0%` of equity, and the portfolio's `≤ 2.0%` (unchanged rule, commodity events added).
- **Minimum-account check (lesson from SOL `H1`).** For each commodity and sleeve, compute the equity at which one contract clears every cap in §7.1 in Panic (`M_regime = 0.35`). For example, the tactical `H1` cap is $E_{min} = k \cdot ATR_{1d} \cdot PV / (r \cdot 0.35)$. A sleeve or commodity whose $E_{min}$ exceeds current equity is marked **`not_tradeable`** at start-up and reported, instead of silently never trading. *Illustration only (hypothetical inputs, not market data): with `MGC` (`PV = 10`), `ATR_1d = 30`, `k = 2`, `r = 0.15%`, $E_{min} = 60 \cdot 10 / (0.0015 \cdot 0.35)$ ≈ USD 1.14M, so on a USD 250k paper account `H1` on gold is `not_tradeable` at pilot risk unless `r` or the contract changes.* This is the commodity version of v3.1.1's "`MES` in Panic needs ~\$1.14M".

### 7.3 Dual-Horizon Circuit Breaker

`breaker.py` is imported **unchanged** (20d peak: `3%` halve, `5%` halt; HWM: `6%` halve, `10%` `LOCKED` with `manual_reset(anchor, reviewer, note)`; `PROBATION` needs `≥ 10` closed trades with net profit; `2%` daily loss stop; `trades_closed: int`; the run-length loss-streak limit). It runs on **total account equity**. Commodity specifics:
- **Session boundary:** `new_session()` is called at the CME trading-day boundary (17:00 ET close → 18:00 ET open), not at midnight. Grain-only accounts use the grain session open.
- **Marking:** equity is marked at the latest trade or mid, and at each daily settlement for variation margin. **Limit-locked markets** (grains at the daily limit) are marked at a **shadow price**: the options-implied synthetic future (put–call parity at the nearest strikes) where options trade, otherwise the limit price plus one further limit move against the position, flagged `limit_locked`. This avoids marking at a price nobody can trade at, which would understate the loss.
- **What counts as a trade:** direction-book rebalances that **reduce or close** a position count as closed trades for `PROBATION` (`trades_closed`), and so do tactical exits. Rolls do not count.
- **Report the starvation share:** the fraction of direction-book target changes and tactical candidates blocked by `M_cb = 0` (`HALTED`, `LOCKED`, daily stop). In the SOL replay the lock vetoed `28` of `41` `H1` candidates.

---

## 8. Execution & Position Lifecycle

1. **Volatility-scaled limit collars** (unchanged logic). Direction-book rebalances work as **passive limits during the most liquid window** of each contract (US day session), with a `30–60 min` working window before crossing. Tactical orders use the v3.1.1 collars: `touch ± max(2 ticks, 0.05 × ATR_1h)`.
2. **Broker-resident protective orders + `reduce_only`** (unchanged): every position has a broker-resident stop (tactical OCO; direction-book disaster stop). Every bot exit carries `reduce_only = True` with atomic cancel-replace.
3. **Roll handling (new in v3.2; replaces the equity-index roll rule):**
   - **Roll calendar:** for each contract, `roll_date = (earlier of first notice day and last trade date) − 5 business days` *(buffer new in v3.2, illustrative)*, using the **exchange-published calendar**. `commodity.py` encodes simplified rulebook formulas for research only. The book holds `held_contract(d)`, the first cycle contract whose roll date is after `d`. **A physically delivered long is never held into the notice period** (Appendix A, property 9).
   - **Roll cycles** follow §1.1 (for example `GC` in G/J/M/Q/V/Z, `ZS` in F/H/K/N/X to avoid the thin August/September old-to-new-crop months).
   - **Execution:** roll with the **exchange-listed calendar spread** (one order, no legging risk), worked passively over the roll day, and crossed at `T − 1` session if unfilled. If legged, the leg state machine (`ROLL_PENDING → NEAR_CLOSED → FAR_OPENED → BRACKET_REPEGGED`) is persisted write-ahead (§9.2). Protective orders are re-attached to the new contract atomically.
   - **Blackout:** no new entries from the roll date `− 1` to `+ 1` session (inherited); reductions are always allowed.
   - **Liquidity override:** if the next contract's open interest exceeds the held contract's before the calendar roll date, roll early (logged).
4. **Continuous series (research and signals):**
   - **Never backtest on an unadjusted continuous series.** A front-month splice books the roll gap (contango or backwardation) as a fake return.
   - **Returns, P&L, IC and Sharpe** come from the **held contract's own returns** (`stitch().ret` and `.pnl_pts`), so every return is earned on one contract.
   - **Point-difference indicators** (`ATR`, `C − EMA50`, fractals, `price_holding`) use the **Panama (additive) back-adjusted** level (`stitch().panama`).
   - **Ratio-adjusted levels** (a product of held-contract returns) may be used for long-horizon log-scale charts and trend lookbacks **only where every price is positive**. Panama levels can go negative after decades of contango, and ratio levels are undefined through negative prices (WTI, April 2020).
   - **Negative prices:** `ret = NaN` (flagged) and point P&L kept. Sizing returns `0` for that commodity.
5. **Margin:** track exchange initial and maintenance margin per contract from the clearing house's published schedule (PIT: margin changes have effective dates). Variation margin settles daily at settlement. The paper ledger holds cash, posted margin and excess margin separately, and a margin call in paper (excess < 0) forces reductions exactly as a broker would.
6. **Ticks and limits:** orders are rounded to the contract tick (§1.1). Grain daily limits are enforced in the paper fill engine: no fills beyond the limit, and a **limit-locked day produces no fill**, so orders carry over. Energy and metals dynamic circuit breakers are modelled as a `2–5 min` halt with no fills.
7. **Gap-through stop fills** (unchanged): a gapped stop fills at the first print after the gap `∓` slippage, sampled from the empirical post-gap distribution (Panic sampled separately). For grains, a limit-locked day means **no stop fill until the market unlocks**.
8. **Cost model** *(parameters new in v3.2, illustrative; calibrated per contract from paper fills)*: commission plus exchange and clearing fees per side (from the broker's schedule, micro contracts separately); half-spread at the decision timestamp (from recorded top of book); slippage at `0.5` tick in Calm, `1–2` ticks in Anxiety, and `2–4×` the Calm value in Panic (inherited multiplier); roll cost as the half-spread of the calendar spread; limit non-fill penalties for collars. Collateral earns the T-bill rate in the ledger, and the passive benchmark gets the same credit.
9. **Episode & cooldown locks** (unchanged), keyed by commodity, surviving rolls.
10. **Conservative paper fills** (unchanged): mark at the crossing touch plus the regime slippage penalty, never at an optimistic broker paper fill.

### 8.1 Event-Driven Risk Path & Latency SLOs

The v3.1.1 event path and SLO table are unchanged (tier-1 item → risk action `≤ 2 s` p99, bar close → `H3` entry `≤ 5 s`). Commodity event sources added to the event path:
- **Agency releases** (EIA, USDA, CFTC) are ingested at `publish_ts` from the agency's own feed or API and trigger an immediate recompute of `structural_stress` and $S^{news}$ for affected commodities.
- **Live IV ticks** (`OVX`/`GVZ` during RTH, CME options where licensed) and **price ticks that breach `2 × ATR_1h` within 5 minutes** call `on_item()` with recomputed unsmoothed `F`.
- **Hurricane advisories** (NHC) for storms with forecast tracks through Gulf of Mexico production areas are tier-1 items for `CL`, `NG` and (through refining) the crack spread.

**Hard timeouts on every external request** *(new in v3.2, from the SOL paper trader's second stall, which was a market-data request with no timeout)*: connect `≤ 5 s`, read `≤ 10 s` (illustrative), with bounded retries and backoff. A timed-out feed marks its features **stale**, so the bar is `active = False` for the `RegimeMachine` (adding no dwell) and new entries for that commodity are frozen. It never blocks the loop.

### 8.2 Profile C (ETF proxy) Scope

ETF proxies are **research-only** and are not a drop-in replacement: `USO` and `UNG` have their own roll schedules and changed structure after 2020; ETF options and the ETFs trade only in US RTH; commodity ETPs can be K-1 partnerships, and inverse and leveraged ETPs reset daily (path-dependent; **not** approved). Shorts need a locate and a borrow, with possible short-sale restriction. Enabling Profile C requires a written spec covering the ETF's own roll and contango cost model, a borrow model, and SSR handling, as v3.1.1 §8.2 required for equity ETFs.

### 8.3 Event Calendar: Blackouts & Modelling (new in v3.2)

All times are ET and come from each agency's **published** calendar, with PIT `available_ts` (§2.2). Tier A events get the full treatment: no new entries for the affected commodities from `30 min` before to `15 min` after the release, `M_event = 0.5` for the `2 h` before, and the §7.2 pre-event trim. Tier B gets `M_event = 0.5` only. Window lengths are *(new in v3.2, illustrative)*.

| Event | Typical timing | Affects | Tier | Modelling |
|---|---|---|---|---|
| EIA Weekly Petroleum Status | Wed 10:30 (holiday weeks shift) | `CL` (and `RB`/`HO` cracks) | A | Surprise = actual − PIT seasonal expectation (or licensed consensus); inventory z feeds stress |
| API weekly inventory (licensed) | Tue 16:30 | `CL` | B | Only if licensed; private data, low reliability |
| EIA Natural Gas Storage | Thu 10:30 | `NG` | A | Surprise vs the 5-year seasonal norm |
| USDA WASDE | monthly, 12:00 | grains (also `CL`/`NG` indirectly) | A | Stocks-to-use z feeds stress |
| USDA Grain Stocks, Prospective Plantings, Acreage | quarterly / end-March / end-June, 12:00 | grains | A | Historically large gap days; the grain gap budget uses `≥ 2` limit moves |
| USDA Crop Progress | Mon 16:00 (in season) | grains | B | Condition ratings vs seasonal norm |
| USDA Export Sales | Thu 08:30 | grains | B | — |
| OPEC / OPEC+ (ministerial, JMMC) | scheduled, plus ad hoc (often over weekends) | `CL` | A | A weekend meeting means a Sunday-open gap. Positions are trimmed into Friday's close per §7.2. |
| FOMC decision | 14:00 on the decision day | `GC`, `SI`, `HG`, `CL` | A | Real-yield channel |
| CPI, NFP | 08:30 | `GC`, `SI` (A); others (B) | A/B | Inherited |
| China PMIs (NBS, Caixin) | monthly; Asia hours | `HG` | B | Release time is PIT `available_ts` |
| CFTC COT | Fri 15:30 (holiday shifts) | all (`G` update) | B | `G` only changes after `available_ts`. No blackout, but the `G` recompute is logged. |
| Futures last trade / first notice | per contract calendar | that contract | A (structural) | Handled by roll (§8 item 3). Nothing may be held into notice. |
| Options expiry on the future | per contract calendar | that commodity | B | Pinning and gamma near large strikes; `M_event = 0.5` on expiry day |
| Hurricane advisories (Jun–Nov) | unscheduled | `CL`, `NG` | event path | §8.1 |
| Exchange margin changes | effective date as announced | that contract | B | PIT margin schedule (§8 item 5) |

---

## 9. Logging, Feedback & Change Control

### 9.1 Decision Log & Change Control

The v3.1.1 decision log is extended with: the commodity, the **held contract code** and its roll state, `RY`/`RY^sa`, `D_c` and its carry/trend parts, `σ_forecast` (RV and IV parts), `M_fear`, the vol-target units against the stop/gap/margin caps (which cap bound), `panic_kind` and `conflict`, COT/EIA record ids with their `available_ts` and vintage, the `limit_locked` flag, margin used and free, and the tactical reserve. Monthly change control is unchanged (no intraday retuning; `≥ 200` OOS trades before re-fitting `H3`/`H4a`/overlays; `H1` refit only at the annual episode-level review). `H5`/`H6` parameters are refit only at the annual review.

### 9.2 Restart & Recovery (extended)

The v3.1.1 procedure is unchanged: freeze entries; restore the snapshot and replay the log; degraded seed (most-severe rule, breaker in `PROBATION`, never default `CALM`); broker reconciliation; recompute equity, the 20d peak and the HWM from statements; then a `RECOVERY` record before unfreezing. The external flatten-only watchdog is unchanged. Commodity additions:

- **Snapshot contents** add, per commodity, the `RegimeMachine` snapshot with its own `θ_c`, the `PanicKindTracker` (`snapshot()`/`restore()` in `panic_kind.py`), the roll state machine, and the held contract. They also add the PIT cursor of each scheduled series (last `available_ts` consumed) and the margin ledger.
- **Overdue roll first.** If the bot was down through a roll date, recovery performs the **roll before anything else**. If a physically delivered long is now inside `roll_date … first notice day`, it is **closed immediately** (no roll attempt into thin liquidity), and the operator is paged.
- **Half-done rolls.** For a persisted `NEAR_CLOSED` state without `FAR_OPENED`, reconciliation against broker positions decides: if the far leg is absent, re-open it under the current target (after `apply_timing`); never double-open.
- **Missed releases.** Replay ingests any COT, EIA or USDA release whose `available_ts` fell inside the outage, in `available_ts` order, before recomputing `G` and stress.
- **Settlement and margin.** Pull daily settlements and variation-margin statements for the outage. A paper margin call during the outage is applied retroactively as forced reductions at the next valid prices, and logged.
- **Watchdog timings** are unchanged (`5 s` heartbeat; `120 s`, or `30 s` in Panic or for an unprotected position). **Every data request has a hard timeout** (§8.1). The supervisor restarts on heartbeat staleness, and a hang-dump tool records thread stacks on every restart. The SOL paper trader already has this; it is how the no-timeout request was found.

---

## 10. Validation Protocol & Promotion Gates

### 10.1 Splits, Costs, Pooling & De-clustered Statistics

- **Splits** (unchanged rules): expanding-window walk-forward with purging and an embargo of at least the maximum horizon. A sealed final `12–18` months for moderate-frequency rules (`H5`, `H6`, overlays, `H3`). The **episode holdout** for `H1` is the last `4` de-clustered **universe-wide** episodes, sealed before research.
- **Cross-sectional pooling (why 8 markets).** One commodity gives too few independent Panic and Euphoria episodes. Pooling eight raises the count, but only after de-clustering: commodity episodes co-occur within sectors (crude and gas in energy shocks, the three grains in weather years) and across everything in macro liquidations. Every evidence count uses **universe-wide `decluster()`** (§4.4). Report `instrument-episodes / de-clustered episodes`, also split by sector and by `panic_kind`.
- **Pooled parameters, per-commodity thresholds.** Hypothesis parameters are shared across commodities; there are no per-commodity fits. Only the mechanical `θ_c` re-mapping (§3.2) differs by commodity.
- **Costs** (§8 item 8): commissions and fees, half-spread, regime slippage, roll spread cost, limit non-fills and limit-locked days, gap-through stops, and margin financing. Collateral earns T-bills in both the strategy and the benchmarks.
- **Multiple testing** (unchanged): `≤ 8` free parameters per hypothesis, including the 2 charged `RegimeParams`. **Every** trial is logged (sign-map changes, weight changes, quantile re-mappings, stress sensitivities, cost-model revisions), and the Deflated Sharpe Ratio uses the full `n_trials`. Entry-timestamp permutation tests are used for overlays and tactical hypotheses. For `H5`/`H6`, use sign-randomised and block-shuffled signal tests that keep each commodity's own return path.
- **Bootstrap:** a block bootstrap over whole de-clustered episodes (tactical) or over contiguous monthly blocks resampled **jointly across all commodities** (direction book), so cross-commodity correlation is preserved.

### 10.2 Promotion Gates

| Track | Scope | Required evidence | Initial live risk |
|---|---|---|---|
| **Track 1 — Direction book & overlays** | `H5`, `H6`, the fear-sizing layer, `H2a`/`H2a-S`/`H4a`, `H3` | Walk-forward OOS from the start of usable data (§2.4) with a joint block-bootstrap `CI_lower > 0` net of costs vs T-bills; DSR probability `≥ 0.95` *(new in v3.2, illustrative)*; `≥ 3` months of paper with realised/target vol in `[0.7, 1.3]`; paper costs within the backtest cost model's 80% band; `0` unbracketed faults in 30 days; overlays must beat their **no-trim twin**; the fear layer must pass its ablation (below) | `25%` of target `σ*`, scaling to `100%` after 6 months live within gates |
| **Track 2 — Rare-regime pilot** | `H1` | De-clustered universe-wide episode bootstrap `CI_lower > 0` with `N_dates ≥ 15`; the episode holdout inside the bootstrap band; a passed Phase 0.5 event study for the relevant `panic_kind`s; `≥ 3` months fault-free; crisis-replay fire drills passed (2008, Mar–Apr 2020 including the negative WTI settlement, Feb–Mar 2022, and the 2022 European gas spike as an `NG`-adjacent stress) | `r = 0.15%` until `≥ 10` de-clustered episodes |

**Fear-layer ablation (the central v3.2 test).** Compare the full book against the same book with `M_fear = 1`, `w_iv = 0` and `apply_timing` disabled, on identical signals, costs and fills. Pre-registered rule: the fear layer is **kept only if** the paired joint block-bootstrap CI for the improvement in Sharpe **or** in 95% CVaR excludes zero in its favour, with no significant loss in the other. Otherwise it is switched off and the switch is logged.

### 10.3 Parameter Budget & `RegimeParams` Charging

Unchanged from v3.1.1: 13 `RegimeParams` plus `warmup_bars` are frozen; `panic_enter`/`panic_exit` are tuned once on **pooled** training folds and charged to every hypothesis; every configuration ever evaluated counts in every DSR. New items charged the same way: the §3.3 sign map (frozen; any change is a trial), the `panic_kind` thresholds (frozen), `structural_stress` quantiles (frozen; sensitivity runs counted), and the `H5`/`H6` parameters (§5.1).

### 10.4 Regime Occupancy, `panic_kind` & Stress Sensitivity

Report per commodity, per year and per sector, at the §3.5 sensitivity settings:

| Report | Purpose |
|---|---|
| % of active bars in each regime, per commodity | Dead or stuck regimes; checks the quantile re-mapping worked (SOL: Euphoria `23.5% → 6.0%`) |
| Transitions per year; episode length | Churn |
| De-clustered episodes per year (universe and sector) | The real evidence rate |
| `panic_kind` counts and `conflict` rate | Whether supply versus demand is separable in practice. **Pre-registered:** if `UNCLASSIFIED + conflict` exceeds `50%` of Panic episodes *(illustrative)*, `H1` reverts to the v3.1.1 unlabelled rule for `MACRO_LIQUIDATION` only. |
| Joint occupancy of $\tilde G \ge \theta_c(1.5) \wedge \tilde F \le \theta_c(0)$, and of `crowded_short` | Which condition binds Euphoria and its mirror |
| Share of transitions with `structural_stress = True`, by stress group (IV, curve, inventory, macro) | Which floor drives the regime |
| Net sign of the skew term in `DEMAND_COLLAPSE` episodes for `CL`/`NG`/grains | Whether the `+1` skew sign fights the other fear inputs in demand crashes |
| Starvation share (§7.3) | Opportunities lost to the breaker |

The v3.1.1 rule stands: a hypothesis family whose de-clustered episode supply cannot meet its track at every sensitivity setting is **shelved, not re-tuned**.

### 10.5 Threshold & Feature Stability Across Eras

Report each `θ_c` exceedance rate, each `G` component's correlation with forward realised vol and forward return, and `H5`/`H6` returns per era:

| Era | Boundary |
|---|---|
| E1: start of data – Jun 2008 | Commodity super-cycle to the 2008 peak (`OVX`/`GVZ` begin 2007–08; Disaggregated COT backfilled) |
| E2: Jul 2008 – Jun 2014 | GFC crash and rebound, QE, the ~\$100 oil plateau |
| E3: Jul 2014 – Dec 2019 | Oil collapse (OPEC market-share war, US shale), low metals vol |
| E4: 2020 – 2021 | COVID demand collapse, negative WTI, reflation |
| E5: 2022 – present | Russia–Ukraine supply shock, European gas crisis, the rate shock |

Pre-registered rules (inherited `2× / 0.5×` band): a threshold outside the band in any era is re-expressed as a trailing quantile (logged as a trial). **A `G` component whose correlation with forward realised vol changes sign between eras is dropped from `G`** (weight renormalised and logged). This is the SOL lesson, where `G`'s correlation flipped from `−0.33` to `+0.28` between windows.

### 10.6 Phase 0.5 — Cheap Kill Tests

Run these on held-contract returns (`stitch()`) for `CL` and `GC` first, then the full universe, with de-clustered events and episode-bootstrap CIs:

- **0.5a — Return event study (kills `H1`).** Forward 1/5/10-session returns after (i) `z_log(IV30_c)` crossing `θ_c(1.8)`/`θ_c(2.2)`, (ii) the first session of each contango blowout ($z(\Delta RY^{sa}) \le -2$) and each backwardation spike ($\ge +2$), split by `panic_kind`. Compare with the unconditional forward return and T-bills. **No raw conditional rebound after `DEMAND_COLLAPSE`/`MACRO_LIQUIDATION` events means `H1` is shelved.**
- **0.5b — Volatility prediction (decides `w_iv` and `M_fear`).** Spearman IC of `F_slow_c` and `IV30_c` with next-session and next-5-session realised vol, and a forecast comparison of `vol_forecast()` against realised-only (QLIKE loss, Diebold–Mariano test). If the IV blend does not beat realised-only, set `w_iv = 0`. If `F` adds nothing to vol prediction beyond IV, `M_fear` is dropped. *(SOL reference: `F_slow` vs next-day realised vol, Spearman `0.58`, t `7.8`, about 120 days, one asset. It must be re-established for each commodity, not assumed.)*
- **0.5c — Factor replication (pipeline sanity gate).** In-sample `H5` (carry) and `H6` (trend) on 2007–2019 data should show the **sign** reported in the literature (Appendix C). **Failure to replicate the sign is treated first as a data or roll bug** (`stitch()`, roll calendar, seasonal adjustment) and debugged before any other research. Matching the sign is not evidence of future edge (post-publication decay; Appendix C).

---

## 11. MVP Build Order (Gated)

| Phase | Build | Exit gate |
|---|---|---|
| **0** | PIT store (3 timestamps + vintages); release-time models (`pit.py`) with **published** agency calendars; per-contract price store and CME roll calendars; `stitch()` held-contract series; costed backtest with roll, limit and margin simulation; Trials Registry; Day-1 live capture of CME top of book, `OVX`/`GVZ`, COT, EIA and news | Bit-for-bit day replay; Appendix A green; Day-1 capture running with **hard timeouts** |
| **0.5** | Phase 0.5a/b/c (§10.6) on `CL`, `GC` | 0.5c sign replicates (otherwise fix the pipeline); 0.5b decides `w_iv`/`M_fear`; 0.5a decides `H1` |
| **1** | **Gold + crude direction book** (`H5`, `H6`) with vol targeting, `M_fear`, `apply_timing`, per-commodity `RegimeMachine` + `panic_kind`, breaker, margin ledger, roll execution, restart/recovery and watchdog | Walk-forward OOS + joint block bootstrap; fear-layer ablation; regime occupancy and era reports |
| **2** | `G` (COT, curve, ETF, OI, stretch), `structural_stress` physical and macro inputs, overlays `H2a`/`H2a-S`/`H4a` (`10%` steps) | Overlays beat the no-trim twin net of costs; `G` passes era stability |
| **3** | Universe expansion: `SI`, `HG`, then `NG`, `ZC`, `ZS`, `ZW` (micro or full size per §7.2 check); CME options model-free IV, `RR25` and term; commodity news and `H3`; event path (§8.1) | Incremental OOS lift; SLOs met in a replayed EIA/OPEC burst |
| **4** | Social (coherence-gated); `H1` Track 2 evaluation | Track gates |
| **5** | Paper → live promotion (§10.2) | All gates passed |

At every phase gate: renormalise channel weights, re-map `θ_c` by quantile, re-run the combined-weight audit, and log all three.

### 11.1 Paper-Trading Pilot Plan: Gold + Crude First

**Scope.** Signals on `GC` and `CL` (full-size curves for features), executed in paper on **`MGC` and `MCL`**, with a **fractional shadow ledger** alongside the whole-contract ledger so rounding effects are measured, not hidden. Paper equity is **USD 250k** *(illustrative; see Open Questions)*.

**Data for the pilot** (cheapest stack that is still PIT-honest):

| Need | Pilot source | Caveat |
|---|---|---|
| Futures prices, all listed months, intraday + settlement | Databento CME Globex (usage-based, paid), or a futures broker's paper API | Yahoo continuous symbols are **smoke tests only** and banned from evaluation (undocumented roll, no curve) |
| Fear level (no term or skew) | Cboe `OVX` and `GVZ` (daily history free from Cboe; intraday needs a licensed feed or broker) | ETF-options based; proxy for `CL`/`GC` options |
| `RR25`, IV term, model-free `IV30` | Deferred to Phase 3 (CME options data, licensed) | Until then term and skew are absent and renormalised |
| Positioning | CFTC Public Reporting API (Disaggregated) | Release-time model, Friday 15:30 ET |
| Inventories | EIA API v2 (free key): weekly petroleum, Cushing | Store vintages |
| Flows | `GLD` and `USO` issuer daily holdings files | `available_ts` = next morning |
| Macro | FRED/ALFRED (`DFII10`, `DTWEXBGS`), `VIX` | Next-business-day availability |
| Calendars | CME product calendars (expiry, FND), EIA/USDA/CFTC release schedules, OPEC meeting dates | Published calendars, not formulas |

**Steps:**
1. **Weeks 1–2, build and backtest:** Phase 0 adapters and Phase 0.5a/b/c on `CL`/`GC` history. The existing paper trader's supervisor, heartbeat, hang-dump and status-report tooling is reused, with hard request timeouts added.
2. **Weeks 3–4, shadow mode:** live signals and target positions with **no fills**. Check every COT/EIA `available_ts` against the actual release, plus roll calendars, timeouts and recovery (a forced kill mid-roll).
3. **Months 1–3+, paper fills:** the conservative fill engine (§8), the margin ledger, and a daily report (AEDT) with regime per market, `panic_kind`, `D_c`, targets vs held, which cap bound, `M_fear`, vol forecast vs realised, P&L by sleeve, costs and roll costs, and faults.
4. **Review at 3 months:** the Track 1 engineering and risk gates.

**Parallel ledgers on identical fills** (this is how the SOL lessons get tested, not assumed):

| Ledger | What it isolates |
|---|---|
| Full v3.2 book | — |
| **No-fear twin** (`M_fear = 1`, `w_iv = 0`, no timing gate) | Does fear sizing and timing reduce risk without killing return? (§10.2 ablation) |
| **No-trim twin** (overlays off) | Do `10%` trims add value, unlike the SOL `1/3` trims? |
| Passive equal-risk long `MGC` + `MCL` (rolled on the same calendar) | Long-only commodity beta |
| T-bill cash | Hurdle |

**Pre-registered pilot criteria** *(new in v3.2, illustrative)*: `0` unbracketed positions; `0` positions held past a roll deadline; realised/target vol in `[0.7, 1.3]` over the window; paper costs inside the backtest cost model's 80% band; no unhandled feed stall (every stall must recover through the supervisor, with a hang dump). **What 3 months cannot show:** whether carry and trend make money. Trend and carry need years of data, so return evidence comes from the walk-forward backtest (§10). The pilot validates engineering, costs, vol targeting and the fear layer's effect on risk.

**Then:** add `SI`/`HG` (metals sector) and the CME options skew data, then `NG` and the grains with their event calendars.

---

## Appendix A — Property-Based Tests

**Inherited (unchanged, from v3.1.1 Appendix A, file `test_properties.py`):** 1 legal edges / never `PANIC → CALM`; 2 a gap clears the pending attempt; 3 dwell never completes on inactive or gap bars; 4 only escalations inside `min_state_min`; 5 lossless snapshot/restore; 6 A1 liveness; 7 breaker scale and `LOCKED` absorbing; 8 `position_size` within both budgets. These hold per commodity because the modules are unchanged and per-commodity thresholds are just `RegimeParams` instances.

**New in v3.2 (`test_properties_v32.py`):**

9. The held contract is in the roll cycle, and the book is always at least `buffer` business days before the earlier of FND and LTD (**never held into notice or expiry**).
10. Stitched returns are **always the held contract's own return**. A level gap between consecutive contracts **never** appears as a return. Panama differences equal point P&L.
11. `target_contracts()` never exceeds the vol-target, stop/gap (`position_size`) or margin budgets, returns whole contracts, and its sign follows `D`.
12. COT data is **never visible before the Friday 15:30 ET release** of its as-of week, with or without holidays.
13. A Panic episode's `panic_kind` **never flips** once labelled, and any contradiction removes `H1` eligibility.
14. A seasonal norm is unchanged by the current year's value (**no look-ahead in seasonal adjustment**).
15. While fear is rising, `apply_timing()` **never increases** `|position|` and never flips sign.

```python
# file: test_properties_v32.py — v3.2 commodity invariants (run: pytest -q test_properties_v32.py)
import math
from datetime import date, timedelta

from hypothesis import given, settings, strategies as st

from commodity import (MONTH_CODES, SPECS, first_notice_date, held_contract, last_trade_date,
                       roll_date, seasonal_norm, stitch)
from panic_kind import PanicKind, PanicKindTracker
from pit import ET, cot_available_ts
from sizing import position_size
from sizing_c import apply_timing, target_contracts

roots = st.sampled_from(sorted(SPECS))
days = st.dates(min_value=date(2008, 1, 1), max_value=date(2035, 12, 31))
hols = st.sets(st.dates(min_value=date(2008, 1, 1), max_value=date(2036, 6, 30)), max_size=40)


@settings(max_examples=500, deadline=None)
@given(roots, days, st.integers(min_value=2, max_value=10), hols)
def test_never_hold_into_notice_or_expiry(root, d, buf, hol):
    """9. The held contract is in the cycle and d is >= `buf` business days before min(FND, LTD)."""
    spec, hol = SPECS[root], frozenset(hol)
    y, m = held_contract(spec, d, buf, hol)
    assert MONTH_CODES[m - 1] in spec.cycle
    fnd = first_notice_date(spec, y, m, hol)
    deadline = min(last_trade_date(spec, y, m, hol), fnd) if fnd else last_trade_date(spec, y, m, hol)
    assert d < roll_date(spec, y, m, buf, hol) < deadline


@settings(max_examples=300, deadline=None)
@given(roots, st.dates(min_value=date(2010, 1, 1), max_value=date(2030, 1, 1)),
       st.lists(st.floats(-0.03, 0.03), min_size=5, max_size=120),
       st.floats(-0.2, 0.2))
def test_stitch_returns_never_contain_roll_gaps(root, d0, rets, gap):
    """10. Every return is the held contract's own return; Panama differences equal point P&L;
    a level gap between consecutive contracts never appears as a return."""
    spec = SPECS[root]
    ds = [d0 + timedelta(days=i) for i in range(len(rets) * 2)]
    ds = [d for d in ds if d.weekday() < 5][: len(rets)]
    contracts = sorted({held_contract(spec, d) for d in ds})
    prices = {}
    for j, c in enumerate(contracts):            # each later contract sits `gap` higher/lower
        lvl, px = 100.0 * (1 + gap) ** j, {}
        for d, r in zip(ds, rets):
            lvl *= 1 + r * (1 + 0.3 * j)                # contracts move differently
            px[d] = lvl
        prices[c] = px
    rows, jmax = stitch(spec, prices, ds), len(contracts) - 1
    for (t0, t1), row in zip(zip(ds, ds[1:]), rows):
        h = held_contract(spec, t0)
        assert math.isclose(row["ret"], prices[h][t1] / prices[h][t0] - 1, abs_tol=1e-12)
        assert abs(row["ret"]) <= 0.03 * (1 + 0.3 * jmax) + 1e-9       # never a roll gap
    for a, b in zip(rows, rows[1:]):
        assert math.isclose(b["panama"] - a["panama"], b["pnl_pts"], abs_tol=1e-9)


@settings(max_examples=500, deadline=None)
@given(st.floats(1e4, 1e7), st.floats(-1, 1), st.floats(0.02, 0.3), st.floats(0.05, 1.5),
       st.floats(0.5, 5000), st.sampled_from([10.0, 50.0, 100.0, 1000.0, 5000.0]),
       st.floats(1, 8), st.floats(0.01, 200), st.floats(0.5, 4), st.floats(1e-4, 0.01),
       st.floats(100, 20000), st.floats(0, 5e5), st.floats(0.05, 1), st.floats(0.05, 1))
def test_target_never_exceeds_any_budget(eq, D, st_, sfc, px, pv, n, atr, k, rf, mpc, mav, mf, mcb):
    """11. |units| <= vol target, stop/gap cap, and margin cap; sign follows D; whole units."""
    u = target_contracts(eq, D, st_, sfc, px, pv, n, atr, k, atr, rf, mpc, mav,
                         m_fear_c=mf, m_cb=mcb)
    assert isinstance(u, int)
    if u != 0:
        assert (u > 0) == (D > 0)
    a = abs(u)
    assert a <= position_size(eq, rf, atr, k, pv, atr, 1.0, mcb)
    assert a * mpc <= mav + 1e-6
    assert a * px * pv <= eq * abs(D) * (st_ / sfc) / n * mf * mcb * (1 + 1e-9) + 1e-6


@settings(max_examples=300, deadline=None)
@given(st.dates(min_value=date(2009, 1, 1), max_value=date(2035, 1, 1)), hols)
def test_cot_never_visible_before_friday_release(d, hol):
    """12. COT (as-of Tuesday) is never available before that week's Friday 15:30 ET."""
    tue = d + timedelta(days=(1 - d.weekday()) % 7)
    ts, _ = cot_available_ts(tue, frozenset(hol))
    local = ts.astimezone(ET)
    assert local.date() >= tue + timedelta(days=3)
    assert (local.date(), local.hour, local.minute) >= (tue + timedelta(days=3), 15, 30)


@settings(max_examples=300, deadline=None)
@given(st.lists(st.sampled_from(list(PanicKind)), min_size=1, max_size=30))
def test_panic_kind_never_flips_supply_demand(seq):
    """13. Once labelled, an episode keeps its label; any contradiction blocks H1."""
    t, first = PanicKindTracker(), None
    for k in seq:
        lab = t.update("ep", k)
        if first is None and lab is not PanicKind.UNCLASSIFIED:
            first = lab
        if first is not None:
            assert lab is first
    if first is not None and any(k not in (first, PanicKind.UNCLASSIFIED) for k in seq):
        assert not t.h1_eligible("ep")


@settings(max_examples=300, deadline=None)
@given(st.lists(st.floats(-50, 50), min_size=8, max_size=8), st.floats(-1e3, 1e3))
def test_seasonal_norm_ignores_current_year(vals, perturb):
    """14. Changing the current year's value never changes its own seasonal norm."""
    hist = [(date(2018 + i, 6, 1), date(2018 + i, 6, 3), 22, v) for i, v in enumerate(vals)]
    as_of = date(2025, 6, 10)                         # the 8th row is 2025-06-01
    a = seasonal_norm(hist, as_of, 22)
    hist[-1] = (hist[-1][0], hist[-1][1], 22, perturb)
    assert a == seasonal_norm(hist, as_of, 22)


@settings(max_examples=500, deadline=None)
@given(st.integers(-50, 50), st.integers(-50, 50))
def test_rising_fear_never_adds_risk(cur, tgt):
    """15. While fear is rising the book never increases |position| and never flips sign."""
    out = apply_timing(cur, tgt, fear_rising=True)
    assert abs(out) <= abs(cur)
    assert out == 0 or cur == 0 or (out > 0) == (cur > 0)
```

**Results:** on a run with all nine modules in one directory, **15 passed** (7 new + 8 inherited), plus 3 more random seeds, all 15/15. All five v3.2 modules pass their self-test asserts, and the four inherited modules still pass theirs. **Mutation check:** each of 8 planted bugs fails at least one new property: using the post-roll contract for the roll-day return; removing the roll buffer; including the current year in the seasonal norm; making COT visible at its Tuesday as-of; letting `panic_kind` overwrite a label; ignoring rising fear in `apply_timing`; dropping the margin cap; rounding the vol-target units up.

**Run:** `pip install hypothesis pytest && pytest -q test_properties.py test_properties_v32.py`, with `regime.py`, `breaker.py`, `sizing.py`, `episodes.py` and `test_properties.py` from v3.1.1, plus `commodity.py`, `pit.py`, `panic_kind.py`, `sizing_c.py` and `test_properties_v32.py` from this document (each code block starts with its `# file:` line), all in one directory. Each module self-tests via `python3 <module>.py`.

---

## Appendix B — Reference Code: Contracts, Rolls, Curve & PIT Release Models

```python
# file: commodity.py — contract specs, roll schedule, continuous series, curve features (v3.2; research code)
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable

MONTH_CODES = "FGHJKMNQUVXZ"   # Jan..Dec


@dataclass(frozen=True)
class ContractSpec:
    root: str
    sector: str                    # energy | metals | grains
    point_value: float             # USD per 1.0 move in the quoted price
    tick: float
    cycle: str                     # traded/rolled months, as month codes
    ltd_rule: str                  # see last_trade_date()
    fnd_rule: str | None           # see first_notice_date(); None = no FND before LTD
    micro: str | None = None       # micro root, if one exists (verify current CME listings)
    micro_point_value: float | None = None

    @property
    def tick_value(self) -> float:
        return self.tick * self.point_value


# Exchange facts for the reference universe. Expiry *rules* below are simplified encodings of
# CME rulebook text; production MUST use the exchange-published product calendar (CME
# DataMine / product pages), never these formulas. Holidays are a parameter, not built in.
SPECS = {
    "CL": ContractSpec("CL", "energy", 1_000, 0.01, "FGHJKMNQUVXZ", "cl", None, "MCL", 100),
    "NG": ContractSpec("NG", "energy", 10_000, 0.001, "FGHJKMNQUVXZ", "ng", None),
    "GC": ContractSpec("GC", "metals", 100, 0.10, "GJMQVZ", "metal", "prior_month_last", "MGC", 10),
    "SI": ContractSpec("SI", "metals", 5_000, 0.005, "HKNUZ", "metal", "prior_month_last", "SIL", 1_000),
    "HG": ContractSpec("HG", "metals", 25_000, 0.0005, "HKNUZ", "metal", "prior_month_last", "MHG", 2_500),
    "ZC": ContractSpec("ZC", "grains", 50, 0.25, "HKNUZ", "grain", "prior_month_last"),
    "ZS": ContractSpec("ZS", "grains", 50, 0.25, "FHKNX", "grain", "prior_month_last"),
    "ZW": ContractSpec("ZW", "grains", 50, 0.25, "HKNUZ", "grain", "prior_month_last"),
}
# Grain prices are quoted in cents/bushel: 5,000 bu x $0.01 = $50 per cent; tick 1/4 cent = $12.50.


# ---------------- business-day helpers ----------------
def is_bday(d: date, holidays: frozenset[date] = frozenset()) -> bool:
    return d.weekday() < 5 and d not in holidays


def add_bdays(d: date, n: int, holidays: frozenset[date] = frozenset()) -> date:
    step = 1 if n >= 0 else -1
    while n != 0:
        d += timedelta(days=step)
        if is_bday(d, holidays):
            n -= step
    return d


def prev_or_same_bday(d: date, holidays: frozenset[date] = frozenset()) -> date:
    while not is_bday(d, holidays):
        d -= timedelta(days=1)
    return d


def _month_add(y: int, m: int, k: int) -> tuple[int, int]:
    i = y * 12 + (m - 1) + k
    return i // 12, i % 12 + 1


def _last_day(y: int, m: int) -> date:
    ny, nm = _month_add(y, m, 1)
    return date(ny, nm, 1) - timedelta(days=1)


# ---------------- expiry calendar (simplified rules; see note above) ----------------
def last_trade_date(spec: ContractSpec, y: int, m: int, hol: frozenset[date] = frozenset()) -> date:
    py, pm = _month_add(y, m, -1)
    if spec.ltd_rule == "cl":       # 3 bdays before the 25th of the prior month (25th -> prior bday if not a bday)
        return add_bdays(prev_or_same_bday(date(py, pm, 25), hol), -3, hol)
    if spec.ltd_rule == "ng":       # 3 bdays before the 1st calendar day of the delivery month
        return add_bdays(date(y, m, 1), -3, hol)
    if spec.ltd_rule == "metal":    # 3rd-last bday of the delivery month
        return add_bdays(prev_or_same_bday(_last_day(y, m), hol), -2, hol)
    if spec.ltd_rule == "grain":    # bday before the 15th of the delivery month
        return add_bdays(date(y, m, 15), -1, hol)
    raise ValueError(spec.ltd_rule)


def first_notice_date(spec: ContractSpec, y: int, m: int, hol: frozenset[date] = frozenset()) -> date | None:
    if spec.fnd_rule is None:
        return None
    if spec.fnd_rule == "prior_month_last":   # last bday of the month before delivery
        py, pm = _month_add(y, m, -1)
        return prev_or_same_bday(_last_day(py, pm), hol)
    raise ValueError(spec.fnd_rule)


def roll_date(spec: ContractSpec, y: int, m: int, buffer_bdays: int = 5,
              hol: frozenset[date] = frozenset()) -> date:
    """Roll `buffer_bdays` business days before the EARLIER of FND and LTD. Longs in physically
    delivered contracts are never held into the notice period. buffer = 5 (new in v3.2, illustrative)."""
    ltd = last_trade_date(spec, y, m, hol)
    fnd = first_notice_date(spec, y, m, hol)
    return add_bdays(min(ltd, fnd) if fnd else ltd, -buffer_bdays, hol)


def held_contract(spec: ContractSpec, d: date, buffer_bdays: int = 5,
                  hol: frozenset[date] = frozenset()) -> tuple[int, int]:
    """The contract the book holds at the close of day d: the first cycle contract whose roll
    date is strictly after d. On its roll date the book is already in the next contract."""
    y, m = d.year, d.month
    for k in range(0, 30):
        cy, cm = _month_add(y, m, k)
        if MONTH_CODES[cm - 1] in spec.cycle and roll_date(spec, cy, cm, buffer_bdays, hol) > d:
            return cy, cm
    raise RuntimeError("no contract found")


def contract_code(spec: ContractSpec, y: int, m: int) -> str:
    return f"{spec.root}{MONTH_CODES[m - 1]}{y % 100:02d}"


# ---------------- continuous series ----------------
def stitch(spec: ContractSpec, prices: dict[tuple[int, int], dict[date, float]],
           days: Iterable[date], buffer_bdays: int = 5, price_floor: float = 1e-6,
           hol: frozenset[date] = frozenset()) -> list[dict]:
    """Roll-correct continuous series. For each day t the return is earned on the contract HELD
    over (t-1, t], i.e. held_contract(t-1), using that contract's own two prices, so a roll gap
    between contracts can never appear as a return. Outputs per day:
      pnl_pts  — point P&L of one held contract (valid even for negative prices; use for $ P&L)
      ret      — percent return of the held contract; NaN when its prior price <= price_floor
                 (e.g. WTI 20-Apr-2020), flagged rather than invented
      panama   — additive back-adjusted level (point-difference indicators only: ATR, C - EMA50)
    Never backtest on an UNADJUSTED continuous series (front-month splice)."""
    days = sorted(days)
    rows, cum = [], 0.0
    for t0, t1 in zip(days, days[1:]):
        h = held_contract(spec, t0, buffer_bdays, hol)
        p0, p1 = prices[h][t0], prices[h][t1]
        pnl = p1 - p0
        ret = (p1 / p0 - 1.0) if p0 > price_floor else math.nan
        cum += pnl
        rows.append({"date": t1, "held": contract_code(spec, *h), "pnl_pts": pnl, "ret": ret,
                     "cum_pts": cum, "rolled": held_contract(spec, t1, buffer_bdays, hol) != h})
    if rows:   # anchor so the latest Panama value equals the latest held-contract price
        last_h = held_contract(spec, days[-1], buffer_bdays, hol)
        offset = prices[last_h][days[-1]] - rows[-1]["cum_pts"]
        for r in rows:
            r["panama"] = r["cum_pts"] + offset
    return rows


# ---------------- curve & physical features ----------------
def roll_yield(f_near: float, f_far: float, tau_near: float, tau_far: float) -> float:
    """Annualised log roll yield; > 0 = backwardation (near above far). tau in years to expiry.
    NaN for non-positive prices or a non-increasing tenor (fail closed upstream)."""
    if not (f_near > 0 and f_far > 0 and tau_far > tau_near >= 0):
        return math.nan
    return (math.log(f_near) - math.log(f_far)) / (tau_far - tau_near)


def implied_lease_rate(r_usd: float, f_near: float, f_far: float,
                       tau_near: float, tau_far: float) -> float:
    """Gold/silver implied lease rate = USD rate - futures-implied carry (GOFO / LBMA lease
    rates are no longer published, so this is the replacement proxy)."""
    if not (f_near > 0 and f_far > 0 and tau_far > tau_near >= 0):
        return math.nan
    return r_usd - math.log(f_far / f_near) / (tau_far - tau_near)


def crack_321(cl_usd_bbl: float, rb_usd_gal: float, ho_usd_gal: float) -> float:
    """3-2-1 crack spread in USD/bbl: (2 x RBOB + 1 x HO - 3 x WTI) / 3, products x 42 gal/bbl."""
    return (2 * rb_usd_gal * 42 + ho_usd_gal * 42 - 3 * cl_usd_bbl) / 3


def seasonal_norm(history: Iterable[tuple[date, date, int, float]], as_of: date, key: int,
                  years: int = 5, min_years: int = 3) -> tuple[float, float, int] | None:
    """Point-in-time seasonal norm. history rows = (obs_date, available_date, key, value), where
    key is the ISO week (inventories) or the front contract month (curve shape). Uses ONLY rows
    from the `years` calendar years BEFORE as_of.year that were available by as_of. Returns
    (mean, std, n_years) or None if fewer than `min_years` years exist."""
    vals = [v for od, ad, k, v in history
            if k == key and as_of.year - years <= od.year <= as_of.year - 1 and ad <= as_of
            and math.isfinite(v)]
    if len(vals) < min_years:
        return None
    mu = sum(vals) / len(vals)
    sd = math.sqrt(sum((v - mu) ** 2 for v in vals) / (len(vals) - 1)) if len(vals) > 1 else 0.0
    return mu, sd, len(vals)


if __name__ == "__main__":
    cl, gc, zs = SPECS["CL"], SPECS["GC"], SPECS["ZS"]
    # CL Jan-2027 (CLF27): 25-Dec-2026 is a Friday -> rule gives 22-Dec-2026 with no holidays;
    # with Christmas as a holiday the 25th is not a bday -> previous bday 24th, minus 3 = 21st.
    assert last_trade_date(cl, 2027, 1) == date(2026, 12, 22)
    assert last_trade_date(cl, 2027, 1, frozenset({date(2026, 12, 25)})) == date(2026, 12, 21)
    assert first_notice_date(gc, 2026, 12) == date(2026, 11, 30)
    assert roll_date(gc, 2026, 12) == date(2026, 11, 23)
    assert held_contract(gc, date(2026, 11, 20)) == (2026, 12)
    assert held_contract(gc, date(2026, 11, 23)) == (2027, 2)       # on roll date: already rolled
    assert held_contract(zs, date(2026, 7, 1)) == (2026, 11)          # cycle FHKNX skips Q/U
    assert contract_code(zs, 2026, 11) == "ZSX26"
    assert SPECS["ZC"].tick_value == 12.5 and SPECS["CL"].tick_value == 10.0

    # stitch: a 10-point contango gap at the roll never shows up as a return
    days = [date(2026, 11, 16) + timedelta(days=i) for i in range(14) if
            (date(2026, 11, 16) + timedelta(days=i)).weekday() < 5]
    px = {(2026, 12): {d: 2000.0 + i for i, d in enumerate(days)},
          (2027, 2): {d: 2010.0 + i for i, d in enumerate(days)}}
    rows = stitch(gc, px, days)
    assert all(abs(r["pnl_pts"] - 1.0) < 1e-12 for r in rows)
    assert any(r["rolled"] for r in rows)
    assert abs(rows[-1]["panama"] - px[(2027, 2)][days[-1]]) < 1e-9
    # negative prior price -> NaN return, but point P&L still defined
    h = held_contract(cl, days[0])
    r = stitch(cl, {h: {days[0]: -37.63, days[1]: 10.01}}, days[:2])[0]
    assert math.isnan(r["ret"]) and abs(r["pnl_pts"] - 47.64) < 1e-9

    assert roll_yield(80.0, 78.0, 0.05, 0.22) > 0 and math.isnan(roll_yield(-1.0, 20.0, 0.0, 0.1))
    assert abs(implied_lease_rate(0.04, 2000, 2000 * math.exp(0.035 * 0.5), 0.0, 0.5) - 0.005) < 1e-12
    assert abs(crack_321(70.0, 2.10, 2.40) - (2 * 88.2 + 100.8 - 210) / 3) < 1e-9
    hist = [(date(y, 3, 1), date(y, 3, 2), 9, float(y - 2020)) for y in range(2019, 2027)]
    mu, sd, n = seasonal_norm(hist, date(2026, 3, 10), 9)
    assert n == 5 and mu == 3.0            # 2021..2025 only; 2026 (current year) excluded
    print("commodity.py: all asserts passed")
```

```python
# file: pit.py — release-time models and as-of reads for scheduled data (v3.2; research code)
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from commodity import add_bdays

ET = ZoneInfo("America/New_York")
INGEST_LATENCY = timedelta(minutes=5)      # p95 ingest latency stand-in (new in v3.2, illustrative)


def _et(d: date, hh: int, mm: int) -> datetime:
    return datetime.combine(d, time(hh, mm), ET).astimezone(timezone.utc)


def _shift(d: date, lo: date, hol: frozenset[date]) -> date:
    """Fallback holiday rule: move a release forward one business day per weekday holiday that
    falls in [lo, d]. Production uses the agency's published calendar (`overrides`)."""
    n = sum(1 for h in hol if lo <= h <= d and h.weekday() < 5)
    for _ in range(n):
        d = add_bdays(d, 1, hol)
    return d


def cot_available_ts(asof_tuesday: date, hol: frozenset[date] = frozenset(),
                     overrides: dict[date, datetime] | None = None) -> tuple[datetime, str]:
    """CFTC Commitments of Traders: positions as of Tuesday close (event_ts), normally released
    Friday 15:30 ET (publish_ts). available_ts = publish_ts + ingest latency. Returns
    (available_ts_utc, source) where source = 'schedule' | 'rule_fallback'."""
    if asof_tuesday.weekday() != 1:
        raise ValueError("COT as-of date must be a Tuesday")
    if overrides and asof_tuesday in overrides:
        return overrides[asof_tuesday].astimezone(timezone.utc) + INGEST_LATENCY, "schedule"
    rel = _shift(asof_tuesday + timedelta(days=3), asof_tuesday - timedelta(days=1), hol)
    return _et(rel, 15, 30) + INGEST_LATENCY, "rule_fallback"


def eia_wpsr_available_ts(week_ending_friday: date, hol: frozenset[date] = frozenset(),
                          overrides: dict[date, datetime] | None = None) -> tuple[datetime, str]:
    """EIA Weekly Petroleum Status Report: week ending Friday, normally released the following
    Wednesday 10:30 ET; holiday weeks shift (often to Thursday)."""
    if overrides and week_ending_friday in overrides:
        return overrides[week_ending_friday].astimezone(timezone.utc) + INGEST_LATENCY, "schedule"
    wed = week_ending_friday + timedelta(days=5)
    return _et(_shift(wed, wed - timedelta(days=2), hol), 10, 30) + INGEST_LATENCY, "rule_fallback"


def eia_storage_available_ts(week_ending_friday: date, hol: frozenset[date] = frozenset(),
                             overrides: dict[date, datetime] | None = None) -> tuple[datetime, str]:
    """EIA Weekly Natural Gas Storage Report: week ending Friday, normally released the following
    Thursday 10:30 ET."""
    if overrides and week_ending_friday in overrides:
        return overrides[week_ending_friday].astimezone(timezone.utc) + INGEST_LATENCY, "schedule"
    thu = week_ending_friday + timedelta(days=6)
    return _et(_shift(thu, thu - timedelta(days=3), hol), 10, 30) + INGEST_LATENCY, "rule_fallback"


@dataclass(frozen=True)
class PITRecord:
    series: str
    event_ts: datetime        # what the number describes (e.g. Tuesday close for COT)
    publish_ts: datetime      # agency release time
    available_ts: datetime    # our ingest completion; the ONLY time a backtest may use it
    value: float
    vintage: int = 0          # revisions (EIA, FRED/ALFRED) are new vintages, never overwrites


def asof(records: list[PITRecord], series: str, decision_ts: datetime) -> PITRecord | None:
    """Latest event visible at decision_ts, using the latest vintage AVAILABLE at decision_ts."""
    vis = [r for r in records if r.series == series and r.available_ts <= decision_ts]
    if not vis:
        return None
    latest_event = max(r.event_ts for r in vis)
    return max((r for r in vis if r.event_ts == latest_event), key=lambda r: r.vintage)


if __name__ == "__main__":
    # Normal week: as-of Tue 2026-11-10 -> Fri 2026-11-13 15:30 ET (20:30 UTC in EST) + latency
    ts, src = cot_available_ts(date(2026, 11, 10))
    assert ts == datetime(2026, 11, 13, 20, 35, tzinfo=timezone.utc) and src == "rule_fallback"
    # Thanksgiving (Thu 2026-11-26): fallback shifts to Mon 2026-11-30
    ts, _ = cot_available_ts(date(2026, 11, 24), frozenset({date(2026, 11, 26)}))
    assert ts.astimezone(ET).date() == date(2026, 11, 30)
    # Published schedule wins over the rule
    ov = {date(2026, 11, 24): datetime(2026, 11, 30, 15, 30, tzinfo=ET)}
    assert cot_available_ts(date(2026, 11, 24), overrides=ov)[1] == "schedule"
    # EIA: week ending Fri 2026-11-06 -> Wed 2026-11-11 10:30 ET when no holiday is passed in
    # (agencies may still shift for Veterans Day; that is what `overrides` is for)
    assert eia_wpsr_available_ts(date(2026, 11, 6))[0].astimezone(ET) == \
        datetime(2026, 11, 11, 10, 35, tzinfo=ET)
    assert eia_storage_available_ts(date(2026, 11, 6))[0].astimezone(ET).date() == date(2026, 11, 12)

    tue = datetime(2026, 11, 10, 21, 0, tzinfo=timezone.utc)
    avail, _ = cot_available_ts(date(2026, 11, 10))
    recs = [PITRecord("cot_mm_net_CL", tue, avail - INGEST_LATENCY, avail, 150_000.0)]
    assert asof(recs, "cot_mm_net_CL", tue + timedelta(days=2)) is None      # Thursday: not out
    assert asof(recs, "cot_mm_net_CL", avail).value == 150_000.0
    rev = PITRecord("eia_crude_stocks", tue, avail, avail + timedelta(days=7), 1.0, vintage=1)
    org = PITRecord("eia_crude_stocks", tue, avail, avail, 2.0, vintage=0)
    assert asof([org, rev], "eia_crude_stocks", avail + timedelta(days=1)).value == 2.0
    assert asof([org, rev], "eia_crude_stocks", avail + timedelta(days=8)).value == 1.0
    print("pit.py: all asserts passed")
```

---

## Appendix C — Literature Behind the Design Choices

These are published findings we rely on as **priors**. None is re-verified here, and each must pass §10.6 on our own data. Published anomalies tend to weaken after publication (McLean & Pontiff 2016, for equities; assume the same risk here).

- **Carry, basis and the theory of storage:** Kaldor (1939), Working (1949); Fama & French (1987), *Journal of Business*; Gorton, Hayashi & Rouwenhorst (2013), "The Fundamentals of Commodity Futures Returns", *Review of Finance* (inventories, basis and premia); Szymanowska, de Roon, Nijman & van den Goorbergh (2014), "An Anatomy of Commodity Futures Risk Premia", *Journal of Finance*; Koijen, Moskowitz, Pedersen & Vrugt (2018), "Carry", *Journal of Financial Economics*.
- **Trend:** Moskowitz, Ooi & Pedersen (2012), "Time Series Momentum", *JFE*; Hurst, Ooi & Pedersen (2017), "A Century of Evidence on Trend-Following Investing", *Journal of Portfolio Management*.
- **Long-only premium debate:** Gorton & Rouwenhorst (2006), "Facts and Fantasies about Commodity Futures", *Financial Analysts Journal*; Erb & Harvey (2006), "The Strategic and Tactical Value of Commodity Futures", *FAJ*.
- **Open interest as a signal:** Hong & Yogo (2012), "What Does Futures Market Interest Tell Us about the Macroeconomy and Asset Prices?", *JFE*.
- **Supply vs demand shocks (basis for `panic_kind`):** Kilian (2009), "Not All Oil Price Shocks Are Alike", *American Economic Review*.
- **Multiple testing:** Bailey & López de Prado (2014), "The Deflated Sharpe Ratio", *Journal of Portfolio Management*.
- **Model-free implied vol:** the Cboe VIX methodology white paper (variance-swap strip), applied per futures-options expiry.

---

## Open Questions (for the owner)

1. **Paper equity for the pilot:** USD 250k is assumed so that `MGC`/`MCL` round sensibly. At smaller sizes the §7.2 check marks more sleeves `not_tradeable` (gold `H1` already is at 250k at pilot risk).
2. **Data budget:** the pilot needs a paid CME price feed (for example Databento) for an honest whole-curve history. CME options data (for `RR25` and model-free IV on all eight markets) and LME stocks are further licences. Without them, the skew term stays absent and copper stress uses COMEX stocks only.
3. **Silver skew sign:** `+1` (haven) is the a-priori choice. Changing it later costs a trial in every hypothesis.
4. **Direction-book shorts:** enabled by default (futures short symmetrically). If you want a long-only or long-flat book, say so before Phase 1, because it changes `H5`/`H6` and their benchmarks.
5. **Account currency:** everything is in USD. An AUD-based account adds FX translation of P&L and margin (not modelled here).

---

## Disclaimer

This is a conceptual research framework for paper trading and system design. It is **not** financial, investment, or trading advice. Futures are leveraged, can gap through stops, can be limit-locked, and can go to negative prices; losses can exceed posted margin. Past or hypothetical performance does not guarantee future results, and the SOL figures quoted in §0 come from a short paper test on a different asset class. Validate on your own data and risk only capital you can afford to lose.

---

## Version History

**v3.2 (2026-11-14) — Commodities adaptation.** See *Changelog vs v3.1.1* at the top.

**v3.1.1 (2026-11-14) — Review merge** of the v3.1 Hardened Specification (shared escalation attempt, unsmoothed shock with an event path, daily loss stop, beyond-stop gap cap, episode/swing locks, Restart & Recovery, Phase 0.5, Appendix A property tests).

**v3.1 (2026-11-13)** — post-audit hardening. **v3.0 (2026-11-13)** — slow/fast channels, `RegimeMachine`, `PROBATION` breaker. **v2.0 (2026-11-13)**, **v1.1** — earlier drafts.
