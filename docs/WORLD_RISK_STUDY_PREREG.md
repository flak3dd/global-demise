# Pre-registration: world-risk on/off study (v1, registered 2026-12-12 before any study run)

Status: registered in commit preceding the first execution of scripts/world_risk_study.py. Any change after the
first run must be logged as an amendment with its reason; results from amended analyses are exploratory.

## Question
Do the world-risk inputs — (a) the CFR conflict dF added to F after standardisation and (b) the news-impulse input to
the fast-fear news shock — change regime behaviour and paper-trading outcomes, and is any change beneficial?

## Arms (paired; identical in everything except the two inputs)
* ON  = MSA_WORLD_RISK_INPUTS=1: conflict dF from the PIT ConflictChannel; news impulse as recorded.
* OFF = MSA_WORLD_RISK_INPUTS=0: conflict dF = 0 and news_impulse_override = 0 inside CommodityFeatureEngine.
  Weights (w_fast_news 0.45 etc.), gates, regime machine, calibration guard, sizing, breaker, locks: identical.
* Both arms use the same bars, same seed, same calibration path (guarded), same start state.
* Explicitly NOT used: the no_fear_twin sleeve (it removes fear, regime, IV blend and timing together).

## Units, folds, roots
* Roots: CL, NG, GC, SI, HG, ZC, ZS, ZW, each reported separately and pooled.
* Unit of analysis: root-session (daily). Folds: consecutive calendar weeks (ISO week) inside the window where
  BOTH inputs have point-in-time data (CFR snapshots in data/world_intel.sqlite3 and scored items in
  data/macrosentiment_v32.sqlite3 news_items).

## Endpoints
Primary (outcome): paired daily difference in per-root paper P&L (ON - OFF) in the direction + tactical books.
Secondary (mechanism, computable without P&L replay):
  S1 mean paired difference in F~ (ON - OFF) per root;
  S2 paired difference in share of sessions classified ANXIETY or PANIC under the guarded thresholds;
  S3 number of sessions where the regime label differs between arms.

## Inference
* 95% CIs by moving-block bootstrap over days (block length 5 sessions, 5,000 resamples, seed 20261212), per root
  and pooled (pooled = resample day blocks jointly across roots to keep cross-root dependence).
* Per-fold point estimates reported alongside; no fold is dropped.

## Decision rules (fixed in advance)
* Power/admissibility: the primary endpoint is only interpreted if there are >= 120 paired root-sessions with
  P&L from BOTH arms AND >= 8 folds. Below that the study is declared UNDERPOWERED and no claim of value (positive
  or negative) is made.
* "World-risk inputs add value": pooled primary CI excludes 0 on the positive side AND same sign in >= 6/8 roots.
* "World-risk inputs harm": pooled primary CI excludes 0 on the negative side (then recommend OFF or reduced weight).
* Otherwise: inconclusive; keep inputs contained and continue archiving.
* Secondary endpoints describe mechanism only and never on their own justify enabling or tuning.

## Known limitations (stated before running)
* About one month of CFR history (snapshots from 2026-11-13); there is no historical CFR archive; the 5-year backtest
  runs with conflicts disabled, so no long-history paired test of (a) is possible yet.
* News items in news_items start 2026-11-10; historical news archive coverage for earlier years is partial.
* Daily-bar replay cannot reproduce the live intraday path (5m/1m bars, intraday news timing).
