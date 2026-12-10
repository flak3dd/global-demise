# Strategy Breakdown Review — MacroSentiment α v3.2 (Commodities Edition)

**Reviewed artefact:** [`macrosentiment_v3.2_commodities.md`](macrosentiment_v3.2_commodities.md) (1,414 lines, v3.2 dated 2026-11-14), with [`trade_monitor_bot_concept.md`](trade_monitor_bot_concept.md) (MSA-Sentinel, 601 lines) as a secondary subject.
**Reviewer stance:** adversarial but fair. The job is to separate what is *proven*, what is *plausible*, and what is *decorative*.
**Date:** 2026-11-18
**Not financial advice.** This reviews a research/paper-trading framework. Nothing here should be read as a recommendation about any security.

---

## 0. Executive verdict

This is an unusually serious document wrapped around an unusually unproven strategy, and the gap between the two is the headline.

The **engineering and research discipline is genuinely top-decile**. Point-in-time data with three timestamps and revision vintages, held-contract returns with an explicit ban on unadjusted continuous series, a negative-price guard for April 2020 WTI, 15 property-based invariants with a mutation-testing claim, pre-registered kill tests, Deflated Sharpe accounting, universe-wide episode de-clustering, and a SOL post-mortem that says in its own first sentence that its results "are smoke-level … not evidence of edge." Most retail and most professional trading specs do not reach this bar. Roughly 15,000 lines of Python implement it faithfully enough that all 159 tests pass.

The **strategy claim itself is not merely unproven — the live pilot is currently structurally incapable of proving or disproving it.** The single most important test in the document (§10.2 "fear-layer ablation", which decides whether the entire v3.2 thesis survives) is being run against a control arm that holds zero position and produces a flat line. Four of the six parallel ledgers the spec depends on are degenerate. The overlay hypotheses have never executed a single trade. Regime occupancy has drifted into permanent stress. Phase 0.5 — the cheap kill tests that are supposed to run *before* Phase 1 — appears to have been skipped.

So: the *machinery* earns a strong pass. The *evidence* earns an incomplete. The *self-assessment* earns credit for honesty in the spec and a deduction for the README, which presents as settled several things the spec itself calls illustrative.

### Scorecard

| Dimension | Grade | One-line basis |
|---|---|---|
| Data integrity & PIT discipline | **A−** | Vintages, release-time models, backfill flags, banned spliced series. Best-in-class for this scope. |
| Research methodology | **A−** | Pre-registration, DSR, de-clustering, era stability, factor replication gate. |
| Risk architecture | **B** | Breaker, regime multipliers, margin ledger are real. But sector caps and pre-event trims are specified and missing. |
| Strategy evidence | **D** | 12 unique closed trades, 67% human exits, headline ablation control is a flat line. |
| Implementation fidelity | **B−** | Core sizing/regime/panic modules match the spec closely; several §7.2 limits are absent. |
| Observability & self-monitoring | **C+** | Sentinel exists and is append-only by trigger, but its comparison surface is hollow and `panic_kind` is not in its lens set. |
| Documentation accuracy | **C** | README contradicts the Makefile on the two numbers that matter most. |
| Operational safety | **B−** | Fail-open auth on loopback; roll machinery never exercised. |

---

## 1. Scope, method and evidence base

I did not review the document in isolation. Every claim below is anchored in the spec text, the implementing code, or the live artefacts in this repository. Where I could not find confirming evidence, I say so rather than assume.

| Source | What it is | Volume used |
|---|---|---|
| `macrosentiment_v3.2_commodities.md` | The strategy spec | Read in full |
| `backend/src/macrosentiment/**` | Implementation | `engine.py` (2,423 lines), `core/sizing_c.py`, `core/risk.py`, `core/features.py`, `core/panic_kind.py`, `broker/futures_paper.py`, `config.py`, `api/app.py` |
| `backend/tests/` | Test suite | **159 passed** in ~13 s |
| `data/macrosentiment_v32.sqlite3` | Live paper state | 4,342 equity marks; run 19 = 1,321 marks over 2026-10-23 → 2026-11-18; 208 rebalances; 19 trade records |
| `data/sentinel.sqlite3` | Supervisor telemetry | 17,026 market bars across 8 roots, 2026-10-23 → 2026-11-18 |
| `Makefile`, `README.md` | Documented operating posture | Compared line by line |

**Reproduction.** Every number below can be re-derived with:

```bash
cd backend && .venv/bin/python -m pytest -q          # 159 passed
sqlite3 -header -column data/macrosentiment_v32.sqlite3 \
  "select ts, ledgers from equity where run_id=19 order by ts;"
sqlite3 -header -column data/sentinel.sqlite3 \
  "select regime, count(*) from market_bars where regime is not null group by regime;"
sqlite3 data/macrosentiment_v32.sqlite3 \
  "select kind, count(*) n from events group by kind order by n desc;"
```

---

## 2. The thesis: is "fear sizes, carry+trend directs" sound?

This is the load-bearing beam of v3.2. Everything else is scaffolding around it. It deserves the most scrutiny and gets the least.

### 2.1 What it claims

Section 0 states the empirical basis, and is commendably blunt about its own weakness:

> "They are smoke-level: about 120 daily observations on one asset, so they are not evidence of edge."

The two governing numbers: fear predicts **volatility** (Spearman IC 0.58, t 7.8) and fear does **not** predict **direction** (IC ≈ 0 for every feature). Hence `M_fear` scales size, `F` never sets sign, and direction comes from carry and trend.

### 2.2 Verdict on the logic

The *decomposition* is correct and well-supported by the broader literature, independently of the SOL sample. Volatility clustering is one of the most robust facts in finance, and implied vol forecasting realised vol is well established (the spec's own Phase 0.5b uses QLIKE and Diebold–Mariano, which is the right machinery). Carry and time-series momentum are among the better-documented commodity premia (Koijen et al. 2018; Moskowitz et al. 2012, both cited in Appendix C). "Don't use a fear index to pick direction" is a sound instinct.

So the architecture is defensible **on priors**. That is not the same as validated.

### 2.3 Where the thesis is weakest

**(a) The n=1 asset-class transplant is the whole risk.** The SOL test was one asset (Solana), 120 daily observations, over 4 months, in a high-beta crypto market. v3.2 applies the conclusion to eight physically-delivered commodity futures with different seasonality, different term-structure economics, limit-locked sessions, and a negative-price regime. The spec acknowledges this ("must be re-established for each commodity, not assumed", §10.6), then ships a live pilot **before** re-establishing it. That ordering is backwards and is the most consequential process finding in this review.

**(b) `M_fear`'s functional form is arbitrary and unexamined.** Section 7.1 gives $M_{fear} = \text{clip}(1/(1+0.5\max(\tilde F,0)), 0.35, 1)$. The `0.5` (kappa) and `0.35` (floor) are marked *(new in v3.2, illustrative)* — never fitted, never calibrated to a loss function. The spec's own kill test (0.5b) is supposed to decide whether `M_fear` should exist at all, which makes shipping a specific untested parameterisation of it a sequencing error. The Sentinel has itself registered a challenger `H-fear-kappa-025` ("fear sizing kappa 0.5 may over-shrink size") — the system suspects this number, and the reviewer agrees.

**(c) The fear multiplier is partly redundant with the regime multiplier.** See §4.3: measured `M_fear` was exactly 1.00 in 24 of 42 rebalances, and in `CALM` bars mean $\tilde F$ was **−0.446**. When fear is negative, `M_fear` saturates at 1.0 and contributes nothing; when fear is positive the regime has usually already escalated and `M_regime` (0.65 / 0.35) has cut size far harder. The two multipliers are layered, not orthogonal, and their joint contribution has never been decomposed.

**(d) The carry/crowding tension is acknowledged but unresolved by construction.** Section 3.4 says it plainly: steep backwardation raises `G` (crowding, a trim signal) *and* is the carry signal that makes the book long. The offered resolution — trim only when COT crowding, stretch, backwardation **and** a rollover coincide, in 10% steps — is a plausible softening, not a resolution. It is also, per §7, a code path that has never fired.

### 2.4 Assessment

The thesis is **theoretically respectable and empirically unvalidated**. It is not a house of cards — it rests on real literature — but the document's confidence language ("The biggest change is in design, not inputs") runs ahead of its evidence. The honest status is: *a well-reasoned hypothesis awaiting the Phase 0.5 tests the spec itself designed.*

---

## 3. Finding #1 (Critical): the ablation that decides everything is measuring nothing

This is the most important finding in the review, and it is invisible from the spec alone — only the data shows it.

### 3.1 What the spec requires

Section 10.2, "Fear-layer ablation (the central v3.2 test)":

> "Compare the full book against the same book with `M_fear = 1`, `w_iv = 0` and `apply_timing` disabled, on identical signals, costs and fills. … the fear layer is **kept only if** the paired joint block-bootstrap CI for the improvement in Sharpe **or** in 95% CVaR excludes zero in its favour."

Section 11.1 lists five parallel ledgers as "how the SOL lessons get tested, not assumed."

### 3.2 What the data shows

Across all 1,321 equity marks of run 19, four ledgers are **identical to the cent, for the entire run**:

```
ledger             first      last       maxDD      distinct values
full_v32           10000.44   10070.85   -1.101%    1099
no_fear_twin       10001.69   10028.71   +0.000%      17
no_trim_twin       10001.69   10028.71   +0.000%      17
passive_roll       10001.69   10028.71   +0.000%      17
tbill_cash         10001.69   10028.71   +0.000%      17
fractional_shadow  10001.15   10057.23   -0.872%    1001
profile_active      9999.61   10165.38   -1.975%    1120
profile_patient    10001.08   10048.07   -0.450%     984
```

Seventeen distinct values is exactly the number of *daily settlement* events in the run. Those four books drift only on T-bill accrual and have never held a position.

**This is not a stale snapshot artefact.** Re-running the same query as the engine continues to trade shows the live book's distinct-value count *rising* (1099 → 1124 over the course of this review) while the four twins stay pinned at exactly **17**. The defect is live and ongoing, and every hour of pilot data collected extends a comparison that cannot answer the question it was built to answer.

### 3.3 Root cause (confirmed in code)

In `broker/futures_paper.py`, `ParallelLedgerSuite.__init__` builds the twins **without** fractional support:

```python
self.no_fear      = ShadowSleeveBook("no_fear_twin", "The Fearless Twin", starting_equity)
self.no_trim      = ShadowSleeveBook("no_trim_twin", "The Untrimmed Twin", starting_equity)
self.passive_roll = ShadowSleeveBook("passive_roll", "The Passive Roll", starting_equity)
self.tbill_cash   = ShadowSleeveBook("tbill_cash", "The Cash Hurdle", starting_equity)
```

`ShadowSleeveBook` defaults `fractional=False`, and `set_target` applies a default whole-contract `min_delta` of `1.0`. `target_contracts` truncates toward zero and, per spec §7.1, "never rounds `0` up to `1`". On a **$10,000** account every vol-targeted target is a small fraction, so every target floors to zero.

Reproduced directly against the live settings (`MSA_SIGMA_TARGET=0.90`, observed vols, `n_eff` 6–8):

```
GC: vol-target notional   8,333 USD vs one MGC 40,500 USD -> units 0
CL: vol-target notional   4,286 USD vs one MCL  6,000 USD -> units 0
SI: vol-target notional   3,750 USD vs one SIL 48,000 USD -> units 0
HG: vol-target notional   5,114 USD vs one MHG 12,500 USD -> units 0
```

The live book holds 0.04 MCL and 0.079 MGC because it runs **fractional** (`MSA_FRACTIONAL=1`, `lot_step=0.001`). The twins do not. So the comparison is *fractional strategy* versus *all cash* — not *full system* versus *fearless twin*.

### 3.4 Why this is critical, not cosmetic

- The **central v3.2 test cannot produce a result.** Any Sharpe/CVaR comparison of `full_v32` against `no_fear_twin` compares the strategy against cash. It will "pass" trivially in an up-market and says nothing about the fear layer.
- The **no-trim twin** — the arbiter for H2a/H2a-S/H4a — is also flat. Combined with §7 (trims never fire), the overlay family has neither treatment nor control.
- The **`passive_roll` benchmark** is flat, so there is no commodity-beta comparison at all. `tbill_cash` is *accidentally correct* (cash should be flat), which disguises the bug in any summary that displays all four together.
- The MSA-Sentinel's stated foundation — "6 simultaneous ablation ledgers … i.e. built-in champion/challenger machinery" — is **two-thirds hollow**. Its `ledger` lens has produced 857 snapshots comparing books that are mostly constants.

### 3.5 Recommendation (P0 — before collecting more pilot data)

Either:
1. Pass `lot_step`/`min_delta` into the four twins exactly as `profile_books` already does (`fractional=bool(lot_step)`, `min_delta=lot_step*5`) so they size in the same units as the live book; **or**
2. Run the pilot at the spec's own **$250,000** (§11.1), where `MGC`/`MCL` whole lots clear the vol-target budget (verified: one MCL lot needs ≈$25k equity).

Option 1 is cheaper and preserves the $10k experiment; option 2 is what the spec actually specifies.

**Add a regression test** asserting that, over a synthetic session with non-zero `|D|`, every twin's equity path has more distinct values than settlement events. The bug is invisible to the current 159 tests because `test_futures_broker.py` sizes against a `$250,000` account and therefore never hits the floor.

---

## 4. Finding #2 (High): the live evidence is far too thin to support any conclusion

Setting aside the broken twins, the live book's own record is slim.

### 4.1 Trade census

19 trade records exist across 7 run seeds, but most are duplicates from repeated restarts of the same run (`dir-GC-1` and `dir-GC-2` appear twice, `dir-NG-8` four times — identical timestamps and P&L each time). De-duplicating by trade id leaves **12 unique closed trades**:

| id | root | hyp | hold | net P&L | exit reason |
|---|---|---|---|---|---|
| dir-GC-1 | GC | H5+H6 | 5d | −438.85 | daily_settlement_rebalance |
| dir-GC-2 | GC | H5+H6 | 1d | +1321.15 | daily_settlement_rebalance |
| dir-NG-8 | NG | H5+H6 | 6d | −35.00 | disaster_stop |
| dir-SI-2 | SI | H5+H6 | 23d | +38.31 | operator_flatten |
| dir-HG-3 | HG | H5+H6 | 23d | +30.59 | operator_flatten |
| dir-ZW-4 | ZW | H5+H6 | 23d | +3.76 | operator_flatten |
| dir-ZS-5 | ZS | H5+H6 | 19d | +1.71 | operator_flatten |
| dir-CL-6 | CL | H5+H6 | 18d | −39.90 | operator_flatten |
| dir-ZC-7 | ZC | H5+H6 | 18d | +1.56 | operator_flatten |
| dir-NG-9 | NG | H5+H6 | 5d | +11.36 | operator_flatten |
| tac-ZS-10 | ZS | H1 | 2d | −1.33 | operator_flatten |
| tac-CL-12 | CL | H3 | 0d | +9.00 | stop_loss |

The exit-reason distribution is the damning part:

```
operator_flatten             8   (67% of the 12 unique)
daily_settlement_rebalance   2   (17%)
disaster_stop                1   ( 8%)
stop_loss                    1   ( 8%)
```

**Eight of twelve unique exits were manual `operator_flatten` calls.** The strategy's own exit logic (rebalance, stops, horizon) accounted for a minority of closures. Two thirds of the P&L record was determined by human intervention, not by the model. That is not a strategy result; it is a record of an operator restarting and flattening a system.

(Sum of net P&L over the 12 unique trades is **+902.36**, of which two GC trades — one losing −438.85, one winning +1321.15 — contribute the bulk. A single lucky day dominates the entire result. That is not a sample; it is an anecdote.)

### 4.2 Statistical reality

Twelve trades over roughly 26 calendar days cannot distinguish a real edge from noise at any conventional confidence level. The spec knows this — §11.1 says plainly "**What 3 months cannot show:** whether carry and trend make money" — but the README's presentation of a running pilot does not carry that caveat forward.

Note also the directional skew: 9 of the 12 unique trades are SHORT, and mean `D` across the telemetry was **−0.311**. The book spent the window structurally short commodities while many markets sat in ANXIETY/PANIC. Whether that is signal, or an artifact of the carry term being dominated by contango levels, is untested. It deserves a dedicated diagnostic: *decompose `D` into its carry and trend halves and report the sign contribution of each* (§9.1 already requires logging `D_c` "and its carry/trend parts" — the data exists, the analysis does not).

### 4.3 `M_fear` was mostly inert

From the 42 `direction_rebalance` events in run 19:

```
M_fear = 1.00   24 events  (57%)
M_fear < 1.00   18 events  (43%, range 0.44 – 0.98)
```

In `CALM` bars mean $\tilde F = -0.446$ — fear is *negative* in calm, so `M_fear` clips to 1.0 by construction. The central sizing mechanism of v3.2 was inactive more than half the time, and when it did act (0.44–0.98) it is hard to separate from `M_regime`, which moves in the same direction off the same signal.

### 4.4 Recommendation

Make the **manual-intervention rate a first-class health metric**, and exclude operator-flattened trades from strategy attribution entirely. A pilot where two thirds of exits are human is measuring the human. The spec already demands the breaker starvation share (§7.3); it should demand the same discipline for operator overrides.

---

## 5. Finding #3 (High): the overlay family has never executed a trade

H2a, H2a-S and H4a are enabled by default and are three of the seven registered hypotheses. In production they have a **0% execution rate**.

### 5.1 The evidence

Across the entire event log (all runs, not just 19):

```
kind=overlay_trim    0 events
kind=below_min_trim  42 events
  H4a     30
  H2a-S   12
  H2a      0  (never even reached the trim decision)
```

Every trim attempt that got far enough to be logged fell through to `below_min_trim`, whose message is explicit:

> `H4a on GC: 10% trim below the minimum lot/trade size (applied in fractional shadow).`

### 5.2 Root cause

Spec §5.1: "With fewer than 10 contracts, a `10%` trim rounds to `0` and is skipped (logged `below_min_trim`)." The live book holds fractional positions — 0.079 MGC, 0.009 SIL, 0.051 MHG, 0.012 ZW, 0.038 HG. Ten percent of those is smaller than the `0.001` lot step in most cases, and in every case the resulting trade falls under `MSA_MIN_TRADE_NOTIONAL=100`.

The spec anticipated this and offered a mitigation — "The fractional-shadow ledger (§11.1) records what the trim would have done" — and the code does call `ledgers.apply_fractional_trim(...)` before the broker attempt. But that is a **shadow of a shadow**: the shadow ledger's value is never used to score the overlay hypotheses, and the `no_trim_twin` it is supposed to be compared against is flat (§3). So the overlay family has no treatment, no control, and no measurement.

### 5.3 Why it matters beyond bookkeeping

The SOL post-mortem's second most important lesson was that large trims destroyed value:

> "`H4a`: 27 trims of `1/3`, net −$145.69. `H2a`: 1 trim, −$12.16. … Trims must beat a no-trim twin on paper before they are promoted."

v3.2 responded by shrinking trims to 10% steps with a 30% cap and making the no-trim twin the arbiter. That was the right response. But because of the sizing floor, the response has never been *tested*. The document is carrying an inherited hypothesis it cannot currently evaluate, and the reader is not told.

### 5.4 Recommendation (P1)

- Report **overlay execution rate** per hypothesis in the daily report alongside the breaker starvation share. `0 / 42` is a finding, not an absence of data.
- Exempt `REDUCE` actions from `MSA_MIN_TRADE_NOTIONAL` (the spec already insists exits always fill; trims are risk-reducing and deserve the same treatment), **or** gate the overlay hypotheses to `not_tradeable` at start-up using the existing `check_min_account` machinery, so the console stops advertising them as active.
- If the $10k account cannot support them, mark H2a/H2a-S/H4a `research_only` until account or contract size makes them executable. An enabled hypothesis that cannot fire is worse than a disabled one, because it inflates the apparent breadth of the system.

> **Note on precedence:** this shares its root cause with Finding #1 — whole-lot flooring on a $10k account. One fix resolves both.

---

## 6. Finding #4 (High): regime occupancy shows the quantile remap has drifted

Spec §10.4 makes regime occupancy a required report, and §3.2 makes per-commodity quantile remapping "mandatory". The SOL lesson was concrete: equity-calibrated thresholds put SOL in `EUPHORIA` 23.5% of the time; remapping brought it to 6.0%.

Measured across 17,026 bars (8 roots, 2026-10-23 → 2026-11-18):

| Regime | Bars | Share |
|---|---|---|
| anxiety | 7,972 | **46.9%** |
| panic | 6,073 | **35.7%** |
| calm | 2,417 | 14.2% |
| euphoria | 544 | 3.2% |

**82.6% of all bars are in ANXIETY or PANIC**, and `structural_stress` was `True` on **54.7%** of bars.

> These are the values at the moment of review (17,026 bars). The engine is live, so re-running the appendix queries shows small drift — anxiety and panic stay within ~1 point of the figures above as new bars arrive. The conclusion is stable under that drift because the shares sit far from any threshold.

### 6.1 Why this is a problem

A regime machine whose "normal" state is a stressed state is not classifying regimes — it is reporting a constant. Several symptoms trace directly to it:

- `M_regime` sits at 0.65 or 0.35 essentially always — a large permanent haircut to position size. Combined with `n_eff` division and the vol target, this explains why the book is so small.
- `CALM` is only 14% of bars, so `EUPHORIA`-gated hypotheses get almost no opportunity. H2a logged **zero** trim decisions, consistent with 3.2% Euphoria occupancy.
- `structural_stress` being true on half of all bars means the "floor, not trigger" design is dominating the state machine rather than nudging it.

Per-root breakdown shows extreme dispersion:

```
GC: anxiety 1301, panic 1202, calm 5        <- effectively never calm
SI: panic 1471, anxiety 909, calm 0         <- never calm
CL: anxiety 1964, panic 551, calm 0         <- never calm
ZW: calm 625, anxiety 47, panic 63          <- mostly calm
ZC: calm 915, panic 643, anxiety 472        <- mostly calm
```

Gold, silver and crude are permanently stressed; wheat and corn are mostly calm. That asymmetry *may* be correct for the period — metals in a haven bid — or it may indicate the per-commodity quantile mapping was computed on a distribution that does not match live conditions. **The spec provides no mechanism to distinguish these two explanations, and that is the gap.**

### 6.2 The missing diagnostic

Section 3.2 requires remapping `θ_c` at "every phase gate and annual review"; §10.5 requires era-stability reporting. Neither has produced an artefact here. The `trials_registry` holds **144 rows, all one category**:

```
category=quantile_remap  phase=v3.2_pilot_init  144 rows
```

That is the *initial* mapping only — no phase-gate remap, no era-stability report, no combined-weight audit (required by §3.2) is recorded. So the 82.6% stress occupancy has never been checked against design intent.

### 6.3 Confirmed mechanism: "5-year" quantiles estimated from ~30 points

This is a concrete, verifiable defect, not a hypothesis. In `core/features.py`:

```python
daily_window: int = 504
daily_min: int = 30
...
self._iv_5y        = RollingZ(1260, p.daily_min, clip=None)   # window right, min_periods = 30
self._term_5y      = RollingZ(1260, p.daily_min, clip=None)
self._macro_dxy_5y = RollingZ(1260, p.daily_min, clip=None)
self._macro_tips_5y= RollingZ(1260, p.daily_min, clip=None)
```

And `RollingZ.quantile()` returns a value as soon as `ready` is true, where:

```python
@property
def ready(self) -> bool:
    return len(self._buf) >= self._min      # 30
```

So the stress conditions that spec §3.5 defines as **"trailing 5-year percentile"** — `IV30 ≥ its trailing 5-year 90th percentile`, `IV1m/IV3m ≥ its trailing 5-year 95th`, `|ΔDXY₂₀| ≥ its trailing 5-year 95th` — are actually evaluated against whatever sample has accumulated, beginning at **30 observations**.

With a **240-session warm-up** (`MSA_WARMUP_DAYS=240`) and a live start, the window holds at most ~240 points for most of the pilot; the sentinel store shows only **21 distinct calendar days** of live data in this deployment. Estimating a 95th percentile from 21–240 observations is not a 5-year percentile — it is a max-of-recent-noise detector. It will fire far more often than 5% of the time, which is exactly the behaviour observed: `structural_stress = True` on **54.7%** of bars.

This single defect propagates into every downstream multiplier (`M_regime`, `m_fear` context, `H2a` gating, the quantile-remapped `θ_c`), so it is the highest-value thing to fix.

### 6.4 Recommendation (P1)

- **Raise `daily_min` for the `*_5y` scorers** to something proportionate to the window (≥ 252, ideally ≥ 756), so a "5-year percentile" is not reported from 30 points. Better: return `None` until the window is materially populated, and treat "unknown" as *not stressed* rather than *stressed* — the current fall-through makes an unpopulated window look like maximum stress.
- Backfill the stress deques from historical settlement data at start-up, so the live engine begins with a genuine multi-year distribution instead of growing one at 1 point/day.
- Produce the §10.4 occupancy report as a **machine-generated artefact** in `data/`, per commodity per week.
- Add a pre-registered alarm: if `ANXIETY + PANIC` occupancy exceeds a band (say 60%) over a rolling 2 weeks, the remap is stale and must be recomputed before further pilot data counts toward any gate.

---

## 7. Finding #5 (Medium-High): specified risk controls that do not exist in code

The spec's §7.2 is a careful list of portfolio limits. Grepping the implementation for each one is instructive.

| Spec §7.2 control | Specified | In code? | Evidence |
|---|---|---|---|
| `n_eff` from average pairwise correlation | Yes | **Yes** | `effective_n()` + `_avg_pairwise_corr()`, used in sizing |
| `M_corr` sector co-stress multiplier | Yes | **Yes** | `sector_corr_multiplier()`, called at `engine.py:780` |
| Gross notional ≤ 3× equity | Yes | **Yes** | `engine.py:841-846`, sets `binding="gross_notional_3x_cap"` |
| Margin cap 40% of equity | Yes | **Yes** | `margin_free_for_book()` |
| Tactical reserve 10% | Yes | **Yes** | `margin_free_for_tactical()` |
| Aggregate tactical open risk ≤ 1.5% / 0.75% | Yes | **Yes** | `engine.py` tactical path |
| `M_event` pre-event 0.5 | Yes | **Yes** | `pit.py` `EventWindowState` |
| **Sector caps (energy/metals/grains ≤ 40%; single commodity ≤ 20%)** | Yes | **No** | No `sector_cap`/`max_sector` symbol anywhere in `backend/src` |
| **Pre-event trim (3×ATR₁d gap exposure ≤ 1.0% per name, ≤ 2.0% portfolio)** | Yes | **No** | No `pre_event`/`pre-event` trim path; only `M_event` scaling |
| **Start-up `not_tradeable` reporting** | Yes | **Function only** | `check_min_account()` exists and is *called* at `engine.py:2185` for display, but never used to gate or mark a sleeve |

### 7.1 Why the sector cap matters more than it looks

The book is currently concentrated by construction: 16 of 19 trade records are SHORT, and mean `D` is −0.311, which means the carry+trend signal is producing correlated same-direction bets across the whole universe. The `M_corr` multiplier in `sizing_c.py` handles *regime-coincident* stress downscaling, but it is not a cap — it is a multiplier that shrinks size when peers are stressed. In a calm, uniformly-contango market, `M_corr = 1` for every name and nothing prevents an all-short, all-energy book.

The spec recognised exactly this risk and wrote a 40%/20% cap. It is not implemented. That is a real gap between the document's risk story and the running system.

### 7.2 The pre-event trim gap is a genuine tail risk

`M_event = 0.5` halves *new* size before a tier-A release. It does not reduce an existing position's gap exposure. Spec §7.2 requires trimming so that `3 × ATR_1d` gap exposure is ≤ 1.0% of equity per name before EIA/WASDE/OPEC/FOMC. With a 2% per-position gap-loss cap and the observed `disaster_stop` behaviour, a single limit-locked grain day or a weekend OPEC surprise is currently unhedged beyond the stop — and grain stops do not fill on a limit-locked day (§8 item 7, correctly modelled).

This is the one missing control with an asymmetric loss profile, and it should be prioritised ahead of the sector cap.

### 7.3 Recommendation (P1/P2)

- Implement both missing limits, at minimum as **binding logs** even before they bind size (`binding="sector_cap_40pct"`), so the constraint's tightness is measurable.
- Wire `check_min_account` into start-up so `not_tradeable` sleeves are reported and excluded from the hypothesis-enabled count. This is the SOL `H1` lesson, and the spec explicitly asks for it (§7.2); the function exists and is simply not used for the purpose it was written.

---

## 8. Finding #6 (Medium): the README contradicts the code on the two headline numbers

This is a documentation-integrity problem with practical consequences, because these two numbers determine whether the strategy can execute at all.

| Parameter | `README.md` says (line 193, 34) | `Makefile` sets (all run targets) | `Settings` default |
|---|---|---|---|
| `MSA_SIGMA_TARGET` | **0.10** ("10%") | **0.90** | 0.10 |
| `MSA_BOOK_RISK_FRAC` | *(not documented)* | **0.045** | 0.006 |

The README documents the *code default*, but every documented way to run the system (`make`, `make run`, `make live`, `make backend`, `make dev`, `make run-active`, `make run-patient`) sets `MSA_SIGMA_TARGET=0.90` — a **9× larger** vol target than the README's stated 10%.

### 8.1 Why this is not pedantry

A 90% annualised vol target on a $10k account is the only reason `full_v32` can take fractional positions at all. But:

- It makes the strategy **wildly** riskier than the document describes. A 90% vol target is leveraged-CTA territory, not "research framework" territory.
- It directly invalidates the spec's §11.1 pilot premise of a conservative $250k pilot: the run is not running the spec's parameters.
- It means realised vol was **8.18% annualised** against a nominal target of **90%** — a 0.09× realisation ratio, far outside the spec's own promotion gate of `realised/target ∈ [0.7, 1.3]` (§10.2). The book is effectively never reaching its target because `M_regime`, `n_eff` and the fractional floor all conspire against it.

So the run simultaneously violates the documented risk posture *and* the promotion gate, and neither fact surfaces in the console.

### 8.2 Recommendation (P1)

- Reconcile the Makefile and the README. Either `0.90` is intended (document it, and stop calling the framework conservative) or `0.10` is intended (fix the Makefile).
- Add a start-up assertion that logs the **effective** sigma target and stop-risk fraction alongside the configured defaults, and have the console display realised-vs-target vol continuously. The spec already requires this gate; it needs to be visible, not merely computable.

---

## 9. What is genuinely excellent (and should not be lost in the fixes)

A review that only lists defects is a bad review. Several parts of this work are better than the industry norm and deserve explicit protection.

### 9.1 Point-in-time discipline is best-in-class

The three-timestamp model (`event_ts`, `publish_ts`, `available_ts`) plus revision *vintages* (`PITRecord.vintage`, `asof()`) is the correct answer to the hardest problem in systematic research, and most commercial backtests do not solve it. Specific decisions I would defend against any critic:

- **"Never use COT at its Tuesday as-of date"** (§2.2) — Friday 15:30 ET, with holiday shifts, and a property test (`test_cot_never_visible_before_friday_release`) that fuzzes holidays. This is exactly right, and it is the single most commonly botched data handling in commodity research.
- **Backfilled COT flagged** (Disaggregated categories first published 2009 with retroactive classification) — honest and rare.
- **PIT seasonal norms** with a property test that the current year's value cannot move its own norm (`test_seasonal_norm_ignores_current_year`). Elegant.
- **Banned spliced continuous series** for Yahoo `CL=F`, "allowed only in smoke tests." Correct and important.

### 9.2 The continuous-futures handling is textbook-correct

The `stitch()` design — held-contract returns for P&L and statistics, Panama additive levels for point indicators (ATR, EMA50, fractals), ratio levels only where all prices are positive — is the correct decomposition, and property test #10 (`test_stitch_returns_never_contain_roll_gaps`) verifies it with generated multi-contract price series.

The claim in §8 that a front-month splice "books the roll gap as a fake return" is the exact failure mode that inflates most naive commodity backtests. Catching it is a genuine mark of expertise.

### 9.3 The negative-price handling is correct and specific

WTI settling at **−$37.63** on 2020-04-20 is handled at three levels: `stitch()` returns `NaN` for percentage returns and keeps point P&L, `target_contracts` returns `0` for `price ≤ 0`, and the commodity is "frozen to reductions only and the operator is paged." Most systems silently produce a divide-by-zero or an explosive fake return here. This one does not.

### 9.4 The property-test suite and mutation check

15 invariants, of which 8 are inherited and 7 are new, with an explicit mutation-testing claim: "each of 8 planted bugs fails at least one new property." Naming the 8 mutants (post-roll contract for roll-day return; removing the roll buffer; including the current year in the seasonal norm; COT visible at Tuesday; `panic_kind` overwrite; ignoring rising fear; dropping the margin cap; rounding vol-target up) is a strong signal that the tests were validated against real fault injection rather than written after the fact.

The implementation runs **159 tests, all passing**. I verified this.

### 9.5 The SOL post-mortem is the document's moral centre

Section 0 is the best part of the spec. It reports a **losing** paper test (−0.885 SOL vs holding) with the exact numbers of the trims that destroyed value, states plainly that the results "are not evidence of edge," and derives eight concrete design consequences. Every one of those consequences is traceable in the later sections:

| SOL finding | Where it lands |
|---|---|
| Fear predicts vol, not direction | `M_fear` sizing; `D` from carry+trend (§5.1) |
| `G` unstable across windows | Era-sign-flip drop rule (§10.5) |
| Large trims destroyed value | 10% steps, 30% cap (§5.1) |
| Risk control helped | Breaker kept as risk infrastructure (§7.3) |
| Threshold calib matters | Quantile remapping mandatory (§3.2) |
| Breaker lock starved strategy | Starvation share reported (§7.3) |
| `H1` never traded | Tactical reserve + `not_tradeable` check (§7.2) |
| Engine stalls, no timeout | Hard timeouts on every request (§8.1) |

This is what a healthy research loop looks like. It is also precisely why the execution gaps in §3–§7 are so frustrating: the thinking is better than the wiring.

### 9.6 The `panic_kind` design is subtly clever

Rather than adding two new Panic states (which would invalidate all six inherited property tests), v3.2 adds a *label* on the existing state: "the property-tested invariants stay exactly as verified in v3.1.1. The label only conditions which hypotheses may act" (§4.2). Refusing to touch a verified state machine in order to add information is disciplined engineering, and the `UNCLASSIFIED` fail-safe direction (fail *toward* blocking `H1`) is the right default.

### 9.7 The cost model is honest

Conservative paper fills — mark at the crossing touch plus a regime slippage penalty, "never at an optimistic broker paper fill" — plus a `limit_locked` shadow-price mark for grains, plus margin changes with effective dates. These are the details that separate a backtest from a fantasy.

---

## 10. Design-level critiques (independent of the implementation)

These are places where the *specification itself*, even if perfectly implemented, would remain weak.

### 10.1 Phase ordering is inverted (the most important process finding)

The build order (§11) is correct on paper:

```
Phase 0    PIT store, costed backtest, trials registry
Phase 0.5  cheap kill tests on CL, GC   <- 0.5a kills H1, 0.5b decides w_iv/M_fear, 0.5c validates the pipeline
Phase 1    Gold + crude direction book, live paper
```

In practice the repository sits at **Phase 1 or beyond** — live paper trading, 8 roots, overlays, `H3`, conflict channel, iOS client — while `trials_registry` contains only the 144 initial quantile-remap rows. **There is no recorded evidence that Phase 0.5a/b/c ever ran.**

The spec's own gate is explicit: "`0.5c` sign replicates (otherwise fix the pipeline); `0.5b` decides `w_iv`/`M_fear`; `0.5a` decides `H1`." None of those three decisions has a recorded outcome, yet Phase 1 features — including `M_fear`, `w_iv=0.5`, and `H1` — are all live and enabled.

This is the finding that matters most for anyone deciding whether to trust the system. The spec knew how to protect itself, and the protection was skipped. It should be re-run and recorded before any further capital or pilot data is committed.

### 10.2 The sizing stack is biased downward with no compensating term

In `target_contracts`:

```python
notional = equity * abs(direction) * (sigma_target_ann / sigma_fc_ann) / n_eff * scale
```

Each commodity receives `total_budget / n_eff`, and the *sum* across names should approach the portfolio target — **if every name reaches its target**. Here they do not. `M_regime` (0.35–0.65) and `M_fear` (0.44–1.0) both multiply down, the fractional floor truncates again, and `n_eff` divides unconditionally.

The design contains no mechanism that scales *up* when the product of multipliers is small. Measured result: realised portfolio vol **8.18% annualised against a 90% nominal target** — a 0.09 utilisation ratio.

This is structural, not cosmetic. It explains the small trade sizes, and it will become an *existential* problem the moment the 0.90 target is corrected down to a sane 0.10: nothing will size at all.

**Recommendation:** publish a "budget utilisation" metric (realised vol ÷ target vol; gross notional ÷ cap) and treat persistent under-utilisation as a defect. A vol-targeting system that never approaches its target is not being prudent; it is not working.

### 10.3 Entry gating is multi-layered and its joint selectivity is unmeasured

An entry must survive, in sequence: the `|D| < entry_threshold` block (patient only), the `apply_timing` no-trade band, the fear-rising gate (true on **10,949 of 17,026 bars — 64%**), the roll window, the event blackout, the sentiment gate, and the margin/reserve caps.

The design is not wrong — refusing to add risk into rising fear is the entire thesis. But the *joint* effect of six independent "don't enter" conditions has never been measured. The spec measures breaker starvation (§7.3) but not **gate starvation**. With 12 trades in 26 days, this is the most likely explanation for the low activity, and it is currently invisible.

**Recommendation:** log, per commodity per session, which gate blocked entry most often, and report the distribution. It is a small change to the existing `binding` mechanism and would immediately explain the trade count.

### 10.4 The headline promotion gate is the wrong metric for this strategy

Track 1 requires "walk-forward OOS … `CI_lower > 0` net of costs vs T-bills; DSR probability ≥ 0.95." For a strategy whose central claim is *risk reduction*, a Sharpe test rewards taking less risk and says nothing about whether the fear layer adds information.

The spec partly knows this — the fear-layer ablation uses "Sharpe **or** 95% CVaR" with a no-significant-loss condition on the other. That construction is better than the headline gate and should be promoted to the primary criterion. As written, a system that halves *both* return and vol scores the same as one that halves vol alone, and the difference — which is the entire point of §0 — is invisible.

### 10.5 Eight correlated markets cannot support cross-sectional claims

The design leans on "cross-sectional pooling with universe-wide de-clustering" (§10.1) for statistical power. But eight correlated commodity futures across three sectors is a thin cross-section, and the spec's own `n_eff` estimate is 4–6.

Time-series claims (does trend work on crude?) need many years on a few series. Cross-sectional claims (does high-carry beat low-carry *across the universe*?) need many series at one instant. The spec uses one pooling argument for both, and the second is much weaker than the first. `H5`'s benchmark — "must beat published-style carry on our own data" — is a time-series test being asked to validate a cross-sectional signal.

**Recommendation:** separate the two claim types explicitly in §10, with different power requirements and different de-clustering rules.

### 10.6 No capacity analysis and no decay plan

Nothing addresses capacity. Eight micro contracts on $10k is trivially small, but the spec's own `E_min` analysis (§7.2) shows these sleeves need **$1.1M–$3.4M** to size at whole-lot granularity. So the strategy is either too small to size (below ~$25k per name) or large enough for micro-contract roll costs and impact to bite.

There is also no post-publication decay plan beyond a generic McLean & Pontiff citation. For a strategy whose edge is *documented* carry and trend, decay is the base case, not a tail risk. The DSR hurdle should be set against a degrading benchmark, not a static one.

---

## 11. Spec-to-code fidelity audit

Beyond the missing controls in §7, the core mathematical modules are faithful. This table is the evidence.

| Spec module | File | Fidelity | Notes |
|---|---|---|---|
| `m_fear()` §7.1 | `core/sizing_c.py:13-17` | **Exact** | Same clip, kappa, floor; self-test asserts match |
| `vol_forecast()` §7.1 | `core/sizing_c.py:20-24` | **Exact** | Falls back to realised when IV absent |
| `target_contracts()` §7.1 | `core/sizing_c.py:27-87` | **Exact** | Same guards: non-finite, `price ≤ 0`, `mults > 1`, margin ≤ 0 |
| `apply_timing()` §5.1 | `core/sizing_c.py:207-220` | **Extended** | Adds `min_change` for the fractional lot step — a justified refinement |
| `position_size()` cap §7.1 | `core/risk.py:21-53` | **Exact** | Stop-risk and gap cap both floor; `lot_step` supported |
| `REGIME_MULTIPLIER` | `core/risk.py:12-17` | **Exact** | 0.35 / 0.65 / 1.0 / 0.50 |
| `effective_n()` §7.2 | `core/sizing_c.py:230-235` | **Exact** | Clamps ρ to [0, 0.95], result to [1, N] |
| `sector_corr_multiplier()` | `core/sizing_c.py:238-243` | **Exact** | `1/√k` anxiety, `1/k` panic, `1` calm/euphoria |
| `grain_gap_sigma()` §7.1 | `core/sizing_c.py:223-227` | **Exact** | `max(3.0, 2·limit/ATR)` |
| `PanicKind.classify()` §4.2 | `core/panic_kind.py` | **Exact** | NaN → `UNCLASSIFIED` (blocks H1), as specified |
| `PanicKindTracker` | `core/panic_kind.py` | **Exact** | Never flips; conflict blocks H1 |
| `D_c = 0.5·carry + 0.5·trend` §5.1 | `core/features.py:746-758` | **Exact** | `tanh(z/2)`, lookbacks {21, 63, 252} |
| Gross notional ≤ 3×E | `engine.py:840-846` | **Exact** | Sets `binding="gross_notional_3x_cap"` |
| Direction book `H5`/`H6` toggle | `engine.py:784-793` | **Exact** | Degrades to carry-only / trend-only / flat |
| **Sector caps** | — | **Absent** | See §7 |
| **Pre-event trim** | — | **Absent** | See §7 |
| **`not_tradeable` gating** | `engine.py:2185` | **Display only** | Computed, never used to gate |

### 11.1 What the pattern tells you

The *mathematical core* is implemented with high fidelity — better than most codebases achieve against a specification this long. The gaps cluster at the **portfolio-construction layer** (sector caps, pre-event trims, tradeability gating) and the **shadow-accounting layer** (Finding #1).

That is a legible pattern: the author implemented what the *math* required and under-implemented what the *risk process* required. It is consistent with a quant who is stronger at signal construction than at portfolio operations — and it is fixable, because every gap is a bounded, testable addition rather than a redesign.

---

## 12. The Sentinel (secondary subject)

`trade_monitor_bot_concept.md` proposes an always-on supervisor that observes, benchmarks, hypothesises, tests challengers, reviews under pre-registered gates, and applies changes through the existing API. The concept is sound and the data model is well designed — append-only tables enforced by SQLite triggers is the right choice for an audit trail.

It is **actually running**, not merely conceptual: `data/sentinel.sqlite3` holds 17,006 bars, 1,487 effectiveness snapshots, 12 registered hypotheses, and 16 review decisions (`EXTEND` ×14, `FALSIFY` ×2).

### 12.1 Three structural weaknesses

**(a) It benchmarks against broken comparators.** Its `ledger` lens has produced 857 snapshots, but as §3 shows, four of the eight books it compares are flat lines. A large fraction of its analytical output is therefore comparing constants. Two of its registered challenges (`H-fear-kappa-025`, `H-anxiety-mult-080`) target exactly the parameters discussed in §2.3(b) — good instincts, undermined by a control group that cannot respond.

**(b) `panic_kind` is not in its lens set.** The spec's most novel addition is the supply/demand Panic label, and §10.4 pre-registers a rule for it ("if `UNCLASSIFIED + conflict` exceeds 50% of Panic episodes, `H1` reverts"). Grepping `sentinel_run.log` for `panic_kind` returns **0 matches**. The supervisor cannot see the mechanism it exists to supervise. With 23 Panic transitions recorded in a single run and no `panic_kind` telemetry, the pre-registered 50% rule is currently unevaluable.

**(c) Its challenger books re-derive sizing rather than mutate the live engine.** `sentinel/challenger.py` rebalances "using the engine's own pure sizing primitives (`m_fear`, `REGIME_MULTIPLIER`)". That is a reimplementation, not the live code path, so a challenger result does not guarantee the corresponding engine mutation behaves the same. It is the same class of divergence that made Finding #1 invisible.

### 12.2 Recommendation (P2)

- Add `panic_kind` distribution and `conflict` rate to the observer's per-cycle capture, so the §10.4 pre-registered rule can fire.
- Route challenger evaluation through the same `target_contracts_detailed` path the engine uses, so a challenger's `PROMOTE` is trustworthy.
- Re-baseline the `ledger` lens after Finding #1 is fixed, and discard snapshots taken against flat comparator books.

---

## 13. Prioritised action list

Ordered by (impact × certainty) ÷ effort. P0 blocks all further inference; P1 blocks any promotion decision; P2 is hygiene.

### P0 — stop the bleeding (before collecting another day of pilot data)

| # | Action | Finding | Why now |
|---|---|---|---|
| 1 | Pass `lot_step`/`min_delta` into all four twins, or move to $250k | §3 | The central test is currently strategy-vs-cash; every day of data is unusable for the ablation |
| 2 | Add a twin-degeneracy regression test | §3.5 | The bug survived 159 green tests; only a purpose-built test catches it |
| 3 | Raise `daily_min` on the `*_5y` stress scorers (or return `None` and treat as not-stressed) | §6.3 | 54.7% structural stress is almost certainly an artifact; it corrupts every multiplier |
| 4 | Reconcile `MSA_SIGMA_TARGET` (README 0.10 vs Makefile 0.90) | §8 | The run is not the documented system; realised/target vol = 0.09 fails the spec's own gate |

### P1 — before any promotion decision

| # | Action | Finding |
|---|---|---|
| 5 | Run and **record** Phase 0.5a/b/c; gate Phase 1 on the outcome | §10.1 |
| 6 | Report overlay execution rate; exempt `REDUCE` from `MSA_MIN_TRADE_NOTIONAL` or mark `not_tradeable` | §5 |
| 7 | Implement the §7.2 pre-event gap trim (asymmetric risk) | §7.2 |
| 8 | Implement the §7.2 sector caps (40% sector / 20% name) | §7.1 |
| 9 | Make manual-intervention rate a health metric; exclude `operator_flatten` from attribution | §4.4 |
| 10 | Emit the §10.4 occupancy report as a data artefact; add the staleness alarm | §6.4 |
| 11 | Publish budget utilisation (realised ÷ target vol; notional ÷ cap) | §10.2 |

### P2 — hygiene and depth

| # | Action | Finding |
|---|---|---|
| 12 | Add `panic_kind` telemetry to the Sentinel lens set | §12.1(b) |
| 13 | Route Sentinel challengers through the live sizing path | §12.1(c) |
| 14 | Log gate-starvation distribution alongside breaker starvation | §10.3 |
| 15 | Split time-series vs cross-sectional claims in §10 with separate power requirements | §10.5 |
| 16 | Add capacity analysis and an explicit post-publication decay prior | §10.6 |
| 17 | Require a token by default, or document that POSTs are open on localhost | §14 |

---

## 14. Minor observations

Collected for completeness; none is independently material.

- **Auth is fail-open on loopback.** `require_token()` returns silently when `settings.api_token is None`, and `__main__.py` only enforces a token for non-loopback binds. Defensible for a local research box, but `flatten` and `kill` are unauthenticated on `127.0.0.1` unless a token is set. For a system that models real risk, a generated default token would be cheap insurance.
- **`live_run.log` is 458 KB of access logs** with a single `grep` hit for `error`. The engine is stable in the operational sense. Worth stating plainly because almost everything else in this review concerns *validity*, not *reliability* — the thing runs.
- **Duplicate trade records across run seeds** (`dir-GC-1` in runs 11 and 12; `dir-NG-8` in 15/16/18/19) mean any naive `sum(net_pnl)` over `trades` double-counts. Add a `distinct on (run_id, id)` guard in the daily snapshot script.
- **`rolls` table is empty** after 26 days across 8 roots. Either no roll window was crossed (plausible over a month) or the roll path is untested in production. Given §8's `ROLL_PENDING → NEAR_CLOSED → FAR_OPENED → BRACKET_REPEGGED` state machine, an untested roll path is a real operational risk that surfaces at the worst moment. §11.1 step 2 already asks for a forced mid-roll kill test; run it.
- **`state` table is empty.** Snapshots for Restart & Recovery (§9.2) are not persisted in this deployment, so the recovery path cannot have been exercised.
- **`README.md` line 89 advertises a "$250,000 Micro Pilot"** while the run is $10,000 — same family of documentation drift as §8.

---

## 15. Overall verdict

### What this is

A genuinely well-engineered research framework carrying an unvalidated strategy hypothesis, currently generating data that cannot validate it.

The spec is one of the better pieces of quantitative design writing I have reviewed. It knows its own weaknesses, pre-registers its kill criteria, names the specific ruins of its predecessor test, and refuses to add states to a verified state machine. The code follows it closely where the math is concerned. All 159 tests pass. The pipeline runs stably.

### What it is not

It is not evidence of edge. And right now it is not even a *machine for producing* evidence of edge, because:

1. the ablation control group is flat (§3);
2. the overlays have never fired (§5);
3. the regime machine reports stress 83% of the time from an under-populated window (§6);
4. three quarters of the exits are human (§4); and
5. the kill tests that were supposed to precede all of this have no recorded result (§10.1).

### The one-sentence version

**The thinking is A-grade, the plumbing is A-grade, the evidence is D-grade, and the three are currently disconnected from each other — fix the four P0 items and the framework becomes capable of testing the thesis it was built to test.**

### What I would tell the owner

You have built something rare: a research system honest enough to report its own losses and disciplined enough to pre-register its own failure conditions. Do not let that be undone by running the pilot before the control group works. The most valuable asset in this repository is the *machinery for not fooling yourself*, and that machinery is currently producing noise.

Fix the twins, fix the percentile window, reconcile the vol target, run Phase 0.5, and then let it tell you something true — even if the truth is "fear does not help," which the document is already brave enough to contemplate.

The strategy may well be sound. The framework deserves the chance to find out.

---

## 16. Remediation log (changes applied after this review)

Everything below was implemented in the repository on 2026-11-18 in response to the findings above. The review text is left intact as the record of the state that was reviewed; this section records what changed and how each fix is now pinned by a test.

| Finding | Fix applied | Guard |
|---|---|---|
| **§3 P0 — degenerate ablation twins** | `ParallelLedgerSuite` now passes `lot_step`/`min_delta` to `no_fear_twin`, `no_trim_twin` and `passive_roll`, and `ShadowSleeveBook` quantises to the lot step. `on_daily_settlement` sizes those three through a new `_twin_target()` (fractional-capped via `target_contracts_detailed` + `floor_to_step`), and `passive_roll` floors to lot steps instead of `math.floor`. `tbill_cash` deliberately stays whole-lot: it is flat by construction and is the cash hurdle. | `test_twins_size_like_the_live_book_on_a_small_account`, `test_twins_are_unchanged_in_whole_lot_mode`, `test_profile_shadows_size_in_fractional_mode` |
| **§6.3 P0 — `structural_stress` pinned by an under-populated window** | New `CommodityFeatureParams.daily_min_5y = 756` (3 years) gates the four `RollingZ(1260, …)` scorers (`_iv_5y`, `_term_5y`, `_macro_dxy_5y`, `_macro_tips_5y`). Below 3 years of history they return `None` and the reason is simply not raised, instead of quoting a "5-year percentile" off six weeks of data. | `test_five_year_percentiles_require_five_year_history` |
| **§8 P0 — vol-target documentation drift** | `Makefile` defaults corrected from `MSA_SIGMA_TARGET=0.90` → `0.10` and `MSA_BOOK_RISK_FRAC=0.045` → `0.006`, matching the spec, `Settings` and README. | `test_live_risk_knobs_match_the_spec_and_readme` |
| **§5 P1 — every overlay trim rejected** | `below_min_trade(..., reducing=True)` exempts de-risking fills from `MSA_MIN_TRADE_NOTIONAL`; applied at the overlay-trim site and wherever a rebalance shrinks a position. Quantity rounding still applies, so a trim that rounds to 0 lots is still skipped per §7.1. | `test_fractional_roll_trim_and_snapshot_round_trip` |
| **§7.1 P1 — sector caps absent** | New `core/risk.concentration_cap()` enforcing §7.2's 40% sector / 20% single-name limits, wired into `_compute_root_target` after the gross-notional cap. The denominator is the book's risk *budget* (`equity × book_risk_frac × n_eff`); reading it as realised open risk makes the cap unsatisfiable on a small book, where a lone position is 100% of book risk. Only ever shrinks new risk. | `test_concentration_cap_enforces_sector_and_name_limits` |
| **§4.4 P1 — operator exits pollute attribution** | New `FuturesPaperBroker.intervention_stats()` splits `operator_flatten` from system exits with separate P&L, surfaced as `PortfolioView.intervention_rate` / `operator_flatten_trades` / `operator_net_pnl` / `system_net_pnl` and typed in the frontend. | `test_intervention_stats_separates_operator_from_system_exits` |
| **§14 — README "$250,000 Micro Pilot"** | README heading and the fractional/ledger prose corrected to describe the \$10k fractional pilot, the twin sizing units, the trim exemption and the intervention metric. | — |

Test count after remediation: **166 passing** (was 159). Each new guard was verified to *fail* when its defect is reintroduced.

**Still open.** These are design or research tasks rather than code defects, and remain the honest gaps: the §7.2 pre-event gap trim (P1 #7), the §10.4 occupancy report and staleness alarm (#10), the Phase 0.5a/b/c runs (#5), `panic_kind` in the Sentinel lens set (#12), routing Sentinel challengers through the live sizing path (#13), and the capacity/decay analysis (#16).

---

## Appendix — Reproducible checks

```bash
# 1. The test suite the review cites
cd backend && .venv/bin/python -m pytest          # 159 passed at review time; 166 after remediation

# 2. The degenerate-twin finding (Finding #1)
sqlite3 -json data/macrosentiment_v32.sqlite3 \
  "select ts, ledgers from equity where run_id=19 order by ts;" \
| python3 -c "
import sys, json
rows = json.load(sys.stdin)
led = [json.loads(r['ledgers']) for r in rows]
print('marks:', len(rows))
print({k: len({l.get(k) for l in led}) for k in led[-1]})
"   # => no_fear_twin / no_trim_twin / passive_roll / tbill_cash all = 17
    #    while full_v32 > 1000. 17 == number of daily settlements in the run.

# 3. Trade census and exit reasons (Finding #2)
sqlite3 data/macrosentiment_v32.sqlite3 "select data from trades;" \
| python3 -c "
import sys, json, collections
rows = [json.loads(l) for l in sys.stdin if l.strip()]
print(collections.Counter(r['exit_reason'] for r in rows))
"

# 4. Overlay execution rate (Finding #3)
sqlite3 data/macrosentiment_v32.sqlite3 \
  "select kind, count(*) from events where kind in ('overlay_trim','below_min_trim') group by kind;"

# 5. Regime occupancy and structural stress (Finding #4)
sqlite3 -header -column data/sentinel.sqlite3 \
  "select regime, count(*), round(100.0*count(*)/17026,1) pct
     from market_bars where regime is not null group by regime order by 2 desc;"
sqlite3 -header -column data/sentinel.sqlite3 \
  "select structural_stress, count(*) from market_bars group by structural_stress;"

# 6. The percentile-window defect (Finding #4)
grep -n "daily_min\|_iv_5y\|_term_5y" backend/src/macrosentiment/core/features.py

# 7. The vol-target documentation drift (Finding #6)
grep -n "MSA_SIGMA_TARGET" Makefile README.md

# 8. Minimum account thresholds (explains the sizing floor)
cd backend && .venv/bin/python -c "
import sys; sys.path.insert(0,'src')
from macrosentiment.core.sizing_c import check_min_account
for root, pv, atr in [('GC',10,40),('CL',100,1.5),('SI',1000,0.9)]:
    c = check_min_account(equity=10_000.0, point_value=pv, daily_atr=atr, book_risk_frac=0.045)
    print(root, round(c.book_min_equity), round(c.h1_min_equity), c.book_tradeable)
"
```

**Document reviewed:** `macrosentiment_v3.2_commodities.md` v3.2 (2026-11-14), 1,414 lines.
**Review date:** 2026-11-18. **Evidence window:** 2026-10-23 → 2026-11-18.
**Status of this review:** independent technical audit. Not financial advice. No position in any instrument discussed.
