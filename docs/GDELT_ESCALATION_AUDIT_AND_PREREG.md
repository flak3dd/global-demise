# GDELT Escalation-Change Sleeve: Point-in-Time Audit & Candidate Pre-Registration (`H3_ESC`)

**Status:** Data-first audit complete (Pre-holdout `<= 2023-12-08`); Sleeve rules **NOT yet frozen or added to `core/signals.py`**  
**Date:** 2026-12-15  
**Locked Holdout Window:** `2023-12-11` through `2026-12-14` (`756` sessions; zero return evaluation performed on this window)

---

## 1. Purpose & Decision Gate

This document records the empirical findings from building a point-in-time (PIT) GDELT v2 15-minute event archive (`2015-02-18` through `2026-12-15`) and auditing causal escalation/de-escalation shocks strictly on the pre-holdout period (`<= 2023-12-08`) against the four supply-exposed commodity roots:

- **Gulf / Red Sea (`GULF_RED_SEA`):** `CL` (WTI Crude), `NG` (Henry Hub Natural Gas)
- **Black Sea (`BLACK_SEA`):** `ZW` (CBOT Wheat), `ZC` (CBOT Corn)
- **Levant (`LEVANT`, tracking/monitoring only):** `CL`

Per the agreed data-first sequence, this report must be reviewed **before** freezing any rule set into a pre-registered `H3_ESC` tactical sleeve in [`signals.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/signals.py) or logging a new run in [`trial_registry.jsonl`](file:///Users/adminuser/global-demise/data/trial_registry.jsonl) (`M = 4` prior trials: `Base -0.335`, `B1 -0.14`, `C1 -0.71`, `B1+C1 -0.146` TrdExSh).

---

## 2. PIT GDELT Archive Architecture & Solved Traps

### 2.1 Storage & Sources
- **Historical & incremental store:** [`gdelt_events.sqlite3`](file:///Users/adminuser/global-demise/data/historical_cache/gdelt_events.sqlite3) (`394M`, `1,215,082` aggregated 15-minute theater buckets covering `available_ts` `2015-02-18T22:00:00+00:00` through `2026-12-15T00:00:00+00:00`).
  - `BLACK_SEA`: `405,377` buckets
  - `GULF_RED_SEA`: `405,169` buckets
  - `LEVANT`: `404,536` buckets
- **Backfill source:** BigQuery `gdelt-bq.gdeltv2.events_partitioned` queried via `bq` under the configured GCP billing project (`$MSA_BQ_PROJECT`; `185,112,695,833` bytes billed across 24 windows).
- **Live incremental parity:** Verified [`https://data.gdeltproject.org/gdeltv2/lastupdate.txt`](https://data.gdeltproject.org/gdeltv2/lastupdate.txt) (`fetch_latest_gdelt_15m` in [`gdelt_archive.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/data/gdelt_archive.py)) produces CSV exports matching BigQuery `gdeltv2.events_partitioned` columns bit-for-bit.

### 2.2 Critical Point-in-Time Traps Addressed

1. **`_PARTITIONTIME` / `SQLDATE` vs. `DATEADDED` Look-Ahead Trap:**
   BigQuery `events_partitioned` is partitioned by event occurrence (`SQLDATE`), not ingest publication time (`DATEADDED`). Unfiltered `SQLDATE` queries pull roughly `3,800–4,800` retrospective/anniversary articles per day written up to `365` days after the event date.
   - **Fix in [`gdelt_archive.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/data/gdelt_archive.py):** Group exclusively by `DATEADDED`, require `lag_days BETWEEN -1 AND 3` (`DATE(DATEADDED) - SQLDATE`), and set `available_ts = DATEADDED + timedelta(minutes=15)` (`AVAIL_LAG`).

2. **Maritime Chokepoint Routing (`DJ`, `OS`):**
   GDELT assigns Red Sea / Bab el-Mandeb coverage to `DJ` (Djibouti) alongside `YM`/`SA`/`ER`, and places open-water shipping corridors under FIPS `OS` ("Oceans").
   - **Fix:** `GULF_RED_SEA_FIPS = {"SA", "IR", "IZ", "YM", "AE", "QA", "KU", "MU", "BA", "EG", "DJ", "ER"}` plus `OS` URL/geo regex (`persian gulf|gulf of oman|gulf of aden|red sea|hormuz|bab[- ]el`); `BLACK_SEA_FIPS = {"RS", "UP", "TU", "RO", "BU", "MD", "GG"}` plus `OS` regex (`black sea|sea of azov|kerch|bosphorus`).

3. **Substring False-Positive Noise Filtering:**
   Naive substring matching falsely triggers energy/grain flags (e.g., `"oil"` inside `"turmoil"`, `"oman"` inside `"Romania"`).
   - **Fix:** `classify_supply_flags()` enforces word-boundary regexes across URL tokens and geo names.

4. **Weekend Window Distortion (`evaluate_session` vs. `evaluate`):**
   Taking the maximum shock over a 72-hour weekend window (`evaluate_session()`) clustered `37.7%` (`GULF_RED_SEA`) and `52.8%` (`BLACK_SEA`) of `esc >= 3.0` triggers onto Mondays, inflating stale weekend reverberation relative to true 24-hour trailing `evaluate()` (`25.0%` and `38.5%` Monday share).

5. **Non-Stationarity in GDELT Media Volume (`2015–2023`):**
   Trailing baseline normalization (`TheaterEscalationTracker(baseline_days=60, min_baseline=20)`) is mandatory because `sup_mat_conf_doms_p50` in `GULF_RED_SEA` drifted down from `29.0` (`2015`) and `22.0` (`2019`) to `8.0` (`2023`), while raw count thresholds would either over-fire in 2015 or miss 2023 shocks. Only `10` low-coverage days occurred in `GULF_RED_SEA` across `2015–2023`.

6. **Licensed Curve Pre-2018 OHLC Boundary (`data/licensed_curve`):**
   Across `2008-02-21` -> `2026-12-14` (`804,801` stitched rows, `4,738` unique dates), **2015–2017 stitched front bars are largely settle-only (`O == H == L == C`)**:
   - `CL`: `1764 / 1790` pre-2018 vs. `18 / 1496` in `2018–2023`
   - `NG`: `2205 / 2486` pre-2018 vs. `10 / 1496` in `2018–2023`
   - `ZW`: `235 / 369` pre-2018 vs. `10 / 1496` in `2018–2023`
   - `ZC`: `298 / 515` pre-2018 vs. `28 / 1496` in `2018–2023`
   
   Because daily `--next-open` fills equal prior close (`O == C`) on settle-only bars, all backtests evaluated from `2015` **must** report the `2018–2023` true-OHLC sub-period separately.

---

## 3. Causal Detector Formulation (`escalation_shock.py`)

Evaluated causally before daily settlement (`CL`/`NG`: `18:30`/`19:30 UTC` = 14:30 ET; `ZW`/`ZC`: `18:15`/`19:15 UTC` = 14:15 ET) using trailing 24h buckets vs. a causal `60d` baseline (`min_baseline=20`):

```python
esc_score = (
    0.35 * max(0.0, z_sup_mc)
    + 0.25 * max(0.0, z_core_kin)
    + 0.20 * max(0.0, -z_sup_gs)
    + 0.20 * max(0.0, -z_sup_tn)
)

if d_sup_gs > 0.0 and z_sup_yc > z_sup_mc and z_sup_mc < 2.0:
    deesc_score = (
        0.35 * max(0.0, z_sup_gs)
        + 0.25 * max(0.0, z_sup_tn)
        + 0.40 * max(0.0, z_sup_yc - max(0.0, z_sup_mc))
    )
else:
    deesc_score = 0.0
```

Verified artifacts:
- Detector & causal test suite: [`escalation_shock.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/escalation_shock.py), [`test_escalation_shock.py`](file:///Users/adminuser/global-demise/backend/tests/test_escalation_shock.py)
- Pre-holdout audit script & JSON artifact: [`audit_gdelt_shocks.py`](file:///Users/adminuser/global-demise/scripts/audit_gdelt_shocks.py), [`gdelt_preholdout_audit_2026-12-15.json`](file:///Users/adminuser/global-demise/docs/study/gdelt_preholdout_audit_2026-12-15.json)

---

## 4. Pre-Holdout Empirical Audit Results (`<= 2023-12-08`)

### 4.1 Event Detection Fidelity & Overlap with `H3` News Archive

- **`GULF_RED_SEA`** (`301,061` buckets, `2,220` sessions, `2,190` ready; `esc_p95 = 3.176`, `esc_p98 = 6.216`, `deesc_p95 = 1.135`, `deesc_p98 = 1.452`):
  - Correctly surfaces major maritime/energy kinetic events: `2019-06-14` (`37.444`, Gulf of Oman tankers), `2019-05-14` (`29.344`, Fujairah/Saudi pipeline), `2021-08-02` (`16.99`, *Mercer Street*), `2021-03-08` (`14.631`, Ras Tanura), `2016-10-13` (`11.526`, Red Sea / USS *Mason*), `2023-12-04` (`10.931`, Red Sea missiles / USS *Carney*), `2019-09-16` (`10.715`, Abqaiq-Khurais), `2022-01-18` (`7.6`, ADNOC strike).
  - Top de-escalation: `2020-04-13` (`3.371`, `d_gs = +1.214`, `d_tn = +0.875`, OPEC+ cut deal).
  - **Residual false positives without worsening/tone gate:** Non-worsening OPEC/diplomacy spikes such as `2021-01-05` (`d_gs = +0.347, d_tn = +0.281`) and `2016-04-18` (Doha freeze talks failure: `d_gs = -0.777, core_urls_24h = 996, core_kin_24h = 44`).
  - **Overlap with `H3` (`news_archive.sqlite3`, `2,652` pre-holdout rows from `2021-10-22`):** Only `4` of the top `25` GDELT shock dates intersect the `317` Tier-1 `H3` dates (`2` intersect the `186` `GEOPOLITICAL` dates), confirming genuinely distinct coverage.

- **`BLACK_SEA`** (`301,268` buckets, `2,011` sessions, `1,983` ready; `esc_p95 = 2.581`, `esc_p98 = 5.281`, `deesc_p95 = 1.127`, `deesc_p98 = 1.421`):
  - Cleanly detects `2018-11-26` (`26.666`, Kerch Strait), `2022-02-24` (`26.178`, full-scale invasion), `2022-03-03` (`12.285`), `2023-07-19` (`11.585`, Odesa grain port strikes after Grain Deal collapse), `2023-05-08` (`10.176`), `2023-06-14` (`8.145`), `2022-07-01` (`7.414`), `2023-08-02` (`6.722`, Danube port strikes).
  - Top de-escalation: `2022-07-22` (`5.944`, `z_sup_yc = 10.754`, `d_gs = +2.582`, `d_tn = +1.297` — Black Sea Grain Initiative signing).
  - **Overlap with `H3`:** `8` of top `25` dates intersect `H3` Tier-1 dates (`3` intersect `GEOPOLITICAL`).

### 4.2 Forward ATR Return Audit (Next-Open Execution vs. Same-Day Settle)

| Theater / Root | Signal Rule | `n` (All / `18–23`) | Same-Day Settle Mean (`All`) | `next_open_5d` Mean (`All`) | `next_open_5d` Mean (`18–23` OHLC) | `next_open_5d` Early-Fade (`18–23`) |
| --- | --- | --- | --- | --- | --- | --- |
| `GULF_RED_SEA` / `CL` | `esc_ge_3.0_worsen` | `51 / 41` | `+0.073` (`t=+0.62`, `win=0.569`) | `-0.182` (`t=-0.68`, `win=0.510`) | `-0.185` (`t=-0.71`, `win=0.512`) | `-0.207` (`t=-0.82`) |
| `GULF_RED_SEA` / `CL` | `esc_ge_4.5_worsen` | `32 / 27` | `+0.183` (`t=+1.08`, `win=0.656`) | `-0.223` (`t=-0.80`) | `-0.248` (`t=-0.76`) | — |
| `GULF_RED_SEA` / `CL` | `pure_gs_tone_z1.5` | `64 / 44` | — | `-0.685` (`t=-2.77`, `win=0.391`) | `-0.391` (`t=-1.63`, `win=0.432`) | — |
| `GULF_RED_SEA` / `NG` | `esc_ge_3.0_worsen` | `51 / 41` | — | `+0.076` (`t=+0.31`, `win=0.529`) | `-0.219` (`t=-0.94`, `win=0.463`) | — |
| `GULF_RED_SEA` / `NG` | `esc_ge_4.5_worsen` | `32 / 27` | — | `+0.139` (`t=+0.44`) | `-0.212` (`t=-0.72`) | — |
| `GULF_RED_SEA` / `NG` | `pure_gs_tone_z1.5` | `64 / 44` | — | `-0.015` (`t=-0.07`) | `-0.132` (`t=-0.63`) | — |
| `BLACK_SEA` / `ZW` | `esc_ge_3.0_worsen` | `24 / 21` | `+0.347` (`t=+1.61`, `win=0.583`) | `+0.051` (`t=+0.10`, `win=0.458`) | `+0.121` (`t=+0.22`, `win=0.476`) | `+0.061` (`t=+0.11`) |
| `BLACK_SEA` / `ZW` | `esc_ge_4.5_worsen` | `17 / 16` | `+0.387` (`t=+1.58`, `win=0.588`) | `+0.230` (`t=+0.34`, `win=0.529`) | `+0.227` (`t=+0.31`, `win=0.500`) | — |
| `BLACK_SEA` / `ZW` | `pure_gs_tone_z1.5` | `52 / 41` | — | `+0.163` (`t=+0.76`, `win=0.500`) | `+0.186` (`t=+0.73`, `win=0.512`) | — |
| `BLACK_SEA` / `ZC` | `esc_ge_3.0_worsen` | `26 / 21` | `+0.231` (`t=+1.30`) | `+0.288` (`t=+0.83`, `win=0.462`) | `+0.368` (`t=+0.99`, `win=0.476`) | — |
| `BLACK_SEA` / `ZC` | `esc_ge_4.5_worsen` | `18 / 16` | — | `+0.675` (`t=+1.59`, `win=0.500`) | `+0.646` (`t=+1.55`, `win=0.500`) | `+0.591` (`t=+1.38`) |
| `BLACK_SEA` / `ZC` | `pure_gs_tone_z1.5` | `54 / 41` | — | `+0.427` (`t=+1.87`, `win=0.537`) | `+0.307` (`t=+1.29`, `win=0.537`) | — |

### 4.3 Key Empirical Conclusions

1. **Energy (`CL` / `NG` on `GULF_RED_SEA`) shows negative or zero drift after `--next-open`:**
   - Every tested rule on `CL` produced negative 5-day post-next-open returns (`-0.182` to `-0.685` ATR). Major oil strikes are priced into futures before daily CME settlement and mean-revert afterward — e.g., `2019-09-16` (Abqaiq) had already rallied `+3.14 ATR` by Monday settle and faded `-1.23 ATR` over the next 5 sessions; `2020-01-08` reversed `-1.90 ATR` intraday before settle.
   - Pure Goldstein/tone filters (`pure_gs_tone_z1.5`, `t = -2.77` on `CL`) conflate bearish OPEC price-war/macro oil selloffs (e.g., 2016, 2020-04, 2023-05) with supply disruptions.
   - **Implication:** Under daily `--next-open` execution, going long `CL`/`NG` on `GULF_RED_SEA` escalation is empirically falsified on pre-holdout data. Capturing energy supply shocks would require **intraday Globex-open entry** (outside current daily licensed curve resolution) or **excluding energy from daily `H3_ESC`**.

2. **Grains (`ZW` / `ZC` on `BLACK_SEA`) show weak-to-moderate positive drift on small `N`:**
   - Mean 5-day next-open drift is consistently positive (`+0.12` to `+0.65 ATR`, `t = +0.22` to `+1.87`), concentrated in `ZC` and `2022–2023` Ukraine/Black Sea port strikes.
   - However, sample size for high-conviction kinetic shocks is tight (`n = 16–26` pre-holdout events over 8+ years, `~2–3` trades/year per root), and same-day settle (`+0.23` to `+0.39 ATR`) already captures part of the move before `--next-open` fills. Just as seen when switching `H3` to `--next-open` (`STRATEGY.md`: `+0.22 -> +0.05` ExSh), execution lag substantially compresses realized edge.

3. **Early de-escalation exit has minimal impact at `deesc_p95` (`~1.2`):**
   - `deesc_score >= 1.2` triggered only `0–5` times within 5 days after an escalation shock and slightly lowered (`CL`: `-0.185 -> -0.207`, `ZW`: `+0.121 -> +0.061`, `ZC`: `+0.646 -> +0.591`) 5-day mean returns. At lower thresholds it risks premature whipsaw; at `~1.2+` it acts only as a rare tail-risk guard on diplomatic breakthroughs (e.g., `2022-07-22` Grain Initiative).

---

## 5. Candidate Frozen Pre-Registration Design (`H3_ESC`)

Before editing `core/signals.py` or logging Trial `M = 5` in [`trial_registry.jsonl`](file:///Users/adminuser/global-demise/data/trial_registry.jsonl), two design forks must be decided explicitly:

### Fork A — Scope of Daily `H3_ESC` (Given Negative `CL`/`NG` Result)
- **Option A1 (Recommended if staying on daily bars): `BLACK_SEA` Grains Only (`ZW`, `ZC`).**
  Drop `GULF_RED_SEA` (`CL`/`NG`) from the daily-bar `H3_ESC` test rather than knowingly diluting a small-`N` tactical sleeve with an empirically negative signal, OR run Option A2 as a strict zero-tuning hypothesis test.
- **Option A2 (Original cross-theater hypothesis): Keep all 4 roots (`CL`, `NG`, `ZW`, `ZC`) frozen as one multi-theater `H3_ESC` sleeve**, accepting upfront that `CL`/`NG` failed preliminary `--next-open` inspection and expecting poor pooled Sharpe unless stop/exit dynamics rescue it.
- **Option A3 (Defer energy to intraday bars):** Keep only `BLACK_SEA` (`ZW`/`ZC`) for daily backtesting and defer `GULF_RED_SEA` (`CL`/`NG`) until 15m/1h intraday futures data is ingested so entry aligns with the `available_ts + 15m` GDELT timestamp rather than `T+1` open.

### Fork B — Exact Thresholds & Architecture (Frozen Once Signed Off)

If proceeding to implement `H3_ESC`:

1. **Isolation & Target Interface:**
   - Implement `EscalationChangePlaybook(Hypothesis)` in [`signals.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/signals.py) alongside `H3CommodityPlaybook` on the `10%` tactical reserve (`sleeve="tactical"`, `tactical:{root}` slot via `open_tactical` in [`futures_paper.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/broker/futures_paper.py)).
   - Keep [`ConflictChannel`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/conflict_channel.py) strictly fear-only (`WORSENING_BUMP=0.05`, `CAP=0.15`) so `H5+H6` never takes directional GDELT trades.
   - Maintain independence from `H3CommodityPlaybook` (different event detector, low pre-holdout date overlap).

2. **Frozen Parameters (Single Shot — No Grid Search):**
   - **Direction:** Long only on escalation shock (`Action.LONG`); no short leg on de-escalation.
   - **Entry trigger (`evaluate()` trailing 24h causal snapshot before settlement):**
     - `theater` active for root (`BLACK_SEA -> {ZW, ZC}`, optionally `GULF_RED_SEA -> {CL, NG}` depending on Fork A)
     - `baseline_ready == True` (`min_baseline=20` over `60d`)
     - `esc_score >= 3.0` (`esc_p95`: `3.176` Gulf / `2.581` Black Sea) **and** worsening gate `d_sup_gs < 0.0` (filters non-worsening diplomatic news spikes)
   - **Sizing & Risk:** `risk_frac = 0.0025`, `k_stop = 2.0` (`atr_1d`), `target_r = 2.5` (matches `H3` style convex payoff), `horizon = timedelta(days=5)` (`5` sessions).
   - **Early Fade Exit:** Flatten via `on_bar_mark_and_stops` software exit in [`futures_paper.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/broker/futures_paper.py) on any subsequent session where the same theater posts `deesc_score >= 1.2` (`~p95`: `1.135` Gulf / `1.127` Black Sea).

3. **Pre-Holdout Evaluation & Gate Rules (Holdout `2023-12-11 -> 2026-12-14` Remains Locked):**
   - **Primary evaluation window:** `2018-01-02 -> 2023-12-08` (true OHLC bars under `--next-open` at `$250k` whole-lot CME sizing), with `2015-02-18 -> 2017-12-29` reported separately for transparency (and never relied upon alone due to settle-only `O == H == L == C` bars).
   - **Cross-validation:** Expanding/rolling pre-holdout folds across `2018–2023` (`<= 2023-12-08`), checking stability of trade-weighted excess Sharpe (`TrdExSh`), trade count (`N`), and `--next-open` sensitivity.
   - **Go / Kill Criteria before any holdout unseal:**
     - Increment `M` in [`trial_registry.jsonl`](file:///Users/adminuser/global-demise/data/trial_registry.jsonl) (`M = 5+`).
     - Kill `H3_ESC` immediately if pre-holdout `--next-open` `TrdExSh <= 0.0` OR total executed trades `N < 15` over `2018–2023`.
     - Promote to locked holdout check **only** if pre-holdout `--next-open` `TrdExSh > 0.0` with positive fold median and deflated Sharpe (`DSR`) cleared under cumulative `M`.

---

## 6. Inventory of Added Files & Tests

| Artifact | Purpose | Status |
| --- | --- | --- |
| [`gdelt_archive.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/data/gdelt_archive.py) | BigQuery + live `lastupdate.txt` 15m PIT ingestion & theater/supply classifiers | Implemented & unit tested |
| [`ingest_gdelt.py`](file:///Users/adminuser/global-demise/scripts/ingest_gdelt.py) | CLI backfill & incremental updater for `gdelt_events.sqlite3` | Backfilled (`1,215,082` buckets) |
| [`escalation_shock.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/escalation_shock.py) | Causal 60d rolling escalation (`esc_score`) and de-escalation (`deesc_score`) tracker | Implemented & unit tested |
| [`audit_gdelt_shocks.py`](file:///Users/adminuser/global-demise/scripts/audit_gdelt_shocks.py) | Pre-holdout (`<= 2023-12-08`) PIT, noise, `H3` overlap, and ATR forward-return audit | Executed |
| [`test_gdelt_archive.py`](file:///Users/adminuser/global-demise/backend/tests/test_gdelt_archive.py) | Unit tests for PIT `lag_days`, `+15m` availability, maritime FIPS, boundary regex | Passing |
| [`test_escalation_shock.py`](file:///Users/adminuser/global-demise/backend/tests/test_escalation_shock.py) | Unit tests for causal baseline, strict de-escalation gating, weekend vs. 24h drift | Passing |
| [`gdelt_preholdout_audit_2026-12-15.json`](file:///Users/adminuser/global-demise/docs/study/gdelt_preholdout_audit_2026-12-15.json) | Raw JSON output of the pre-holdout audit | Saved |
