# MSA-Sentinel — Autonomous Trade Monitoring & Self-Refinement Bot

**Conceptual Design v0.1 — 2026-11-14**
**Status:** concept for discussion · not yet implemented
**Applies to:** MacroSentiment α v3.2 Commodities Edition (`backend/src/macrosentiment`)

---

## Contents

- [0. Executive summary](#0-executive-summary)
- [1. Role & design philosophy](#1-role--design-philosophy)
- [2. System topology](#2-system-topology)
- [3. The nine-stage continuous loop](#3-the-nine-stage-continuous-loop)
- [4. Component specifications](#4-component-specifications)
- [5. Control loop & operating cadence](#5-control-loop--operating-cadence)
- [6. Sentinel data model (`data/sentinel.sqlite3`)](#6-sentinel-data-model-datasentinelsqlite3)
- [7. Integration map — what exists today](#7-integration-map--what-exists-today)
- [8. Safety, guardrails & anti-self-deception](#8-safety-guardrails--anti-self-deception)
- [9. Measuring the Sentinel itself](#9-measuring-the-sentinel-itself)
- [10. Phased implementation roadmap](#10-phased-implementation-roadmap)
- [11. Risks & mitigations](#11-risks--mitigations)
- [12. Open questions](#12-open-questions)

---

## 0. Executive summary

**MSA-Sentinel** is a second, always-on supervisory bot that wraps the existing MacroSentiment
paper-trading engine. It does **not** trade. It **watches** the engine continuously, **logs**
everything it sees to an immutable store, **benchmarks** results against external references
(peer bots and public online trading sources), **analyses** effectiveness, **conceptualises**
enhancements, **tests them simultaneously** as challenger books running on identical
point-in-time data, **reviews** the evidence under pre-registered statistical gates, and — only
when an enhancement proves itself — **applies** it to the live paper engine through the engine's
existing mutation API. When its core beliefs degrade, it **pivots**: re-weighting modules,
retracting hypotheses, and rewriting its own world-model with recorded rationale and evidence.

In short: **the engine is the trader; the Sentinel is the risk manager, performance analyst,
research desk, and change-control officer — running 24/7, never sleeping, always reviewing.**

The existing codebase already gives the Sentinel most of its instrumentation for free:

- a deterministic engine with **6 simultaneous ablation ledgers** (`full_v32`, `no_fear_twin`,
  `no_trim_twin`, `passive_roll`, `tbill_cash`, `fractional_shadow`) — i.e. built-in
  champion/challenger machinery;
- a **persistent GROK outlook forecast track record** (`core/outlook.py::ForecastLog`) that can
  be scored for calibration;
- a **circuit breaker** with `PROBATION / HALTED / LOCKED` states (`core/risk.py`);
- per-hypothesis toggles (`POST /api/hypotheses/{hid}`) and per-root activation
  (`POST /api/commodities/{root}`) — i.e. a safe, existing "apply" surface;
- full read-only APIs (`/api/state`, `/api/trades`, `/api/events`, `/api/history`,
  `/api/news`, `/api/conflicts`, `/api/outlook/{root}`) and a WAL-mode SQLite audit trail.

The Sentinel concept is therefore an **incremental wrapper, not a rewrite**.

---

## 1. Role & design philosophy

### 1.1 The problem

A trading system that is deployed and never examined is a slow-motion accident. Humans review
weekly at best, get bored, and over-fit anecdotes. The Sentinel exists because the review
cadence should be **continuous**, the benchmarking **external as well as internal**, and every
change to the trader **evidence-gated, reversible, and auditable**.

### 1.2 Seven principles

1. **Observe-only by default.** The Sentinel's steady state is read-only. It mutates the
   engine only via the engine's own authenticated API, only after a review gate passes, and
   only within an operator-set change budget.
2. **Evidence-gated autonomy.** No enhancement is applied because it "looks good". Every
   promotion must clear pre-registered statistical gates (§4.7), survive multiple-testing
   correction across simultaneous experiments, and carry a rollback plan.
3. **Pre-registration.** Every experiment's success criteria and falsification conditions are
   written down *before* data is collected (§4.5). This is the main defence against
   self-deception in a bot that both proposes and judges improvements.
4. **Point-in-time (PIT) discipline.** Everything the Sentinel logs is stamped; nothing is
   retro-edited. Replays use only data that was knowable at the time, mirroring
   `core/pit.py`.
5. **Bounded blast radius.** Enhancements are applied as canaries first (one root, reduced
   risk fraction), then promoted, then only audited further. Rollback is one snapshot diff.
6. **Constant operation, constant review.** Multiple nested cadences — a 5-minute fast
   loop, a session loop, a weekly review, a monthly meta-review — so nothing waits for a human.
7. **Pivots are first-class citizens.** A pivot (re-weighting a module, retracting a
   hypothesis, flipping an assumption) is an explicit, versioned, reversible artefact with a
   written rationale and links to the evidence that forced it (§4.9).

### 1.3 What the Sentinel is *not*

- It is **not** a second trader. It never places orders, never changes sizing directly, and
  never touches broker internals (`broker/futures_paper.py`).
- It is **not** an unconditional auto-tuner. It cannot exceed the operator's risk envelope
  (`MSA_SIGMA_TARGET`, `MSA_BOOK_RISK_FRAC`, pilot equity, active-root allowlist).
- It is **not** a black box. Every decision is a row in `sentinel.sqlite3` with the full
  reasoning payload attached.


---

## 2. System topology

```
                        ┌──────────────────────────────────────────────────────────────┐
                        │                     MSA-SENTINEL (new)                       │
                        │                                                              │
   every 5 min ────────►│  ① OBSERVER ──► ② ARCHIVIST ──► ③ REFERENCER ──► ④ ANALYST  │
                        │       │              (immutable          (external          │
                        │       │               sentinel.sqlite3)  benchmarks)       │
                        │       ▼                                                      │
                        │  ⑤ CONCEPTUALISER ──► ⑥ CHALLENGER (N simultaneous         │
                        │       (hypothesis           shadow books on identical       │
                        │        grammar)             PIT data)                       │
                        │       │                           │                        │
                        │       │                      ⑦ REVIEWER                   │
                        │       │                    (statistical gates,            │
                        │       │                     corrections, rollback plan)     │
                        │       ▼                           │ pass                  │
                        │  ⑨ PIVOT ENGINE ◄──────────  ⑧ APPLIER ──────────────────│
                        │  (meta-reasoning,        (mutation API only, canary first) │
                        │   belief re-weighting,                                        │
                        │   world-model rewrites)                                       │
                        └───────────┬───────────────────────────▲────────────────────┘
                                    │ read (API + WAL SQLite)   │ write (POST, gated)
                                    ▼                           │
   ┌────────────────────────────────────────────┐   ┌───────────┴──────────────┐
   │  MacroSentiment α v3.2 ENGINE (existing)    │   │  EXTERNAL REFERENCES      │
   │  • 8-commodity futures paper trading         │   │  • peer bot instances     │
   │  • 6 simultaneous ablation ledgers          │◄──┤  • public online sources   │
   │  • circuit breaker (PROBATION/HALTED/LOCKED)│   │    (ETF NAVs, indices,    │
   │  • GROK outlook + ForecastLog track record   │   │     CFTC COT aggregates,  │
   │  • FastAPI /api/* + /ws                     │   │     paper leaderboards)   │
   └─────────────────────────────────────────────┘   └──────────────────────────┘

   HUMAN OPERATOR: sets risk envelope & change budget, receives reports,
   may veto promotions (gate width configurable), owns the kill switch.
```

Key property: **all write paths to the trading engine flow through one narrow gate (⑧ APPLIER)**,
which only speaks the engine's existing mutation API. Everything else is read-only.


---

## 3. The nine-stage continuous loop

| # | Stage | Runs on | Reads | Writes | Purpose |
|---|---|---|---|---|---|
| ① | **Observe** | 5-min fast loop (aligned to 5M Globex bars) | engine `/api/*`, WAL SQLite, `/ws` | telemetry buffer | Snapshot the trader's world: state, trades, equity ledgers, events, news, conflicts, breaker, feed health |
| ② | **Log** | continuous, batched | telemetry buffer | `sentinel.sqlite3` (append-only) | Immutable PIT audit trail of everything observed |
| ③ | **Reference** | 15-min / daily | peer bots, public sources | `external_refs` | Normalise external comparator series onto the same clock |
| ④ | **Analyse** | session close + hourly | logs, ledgers, refs | `effectiveness_snapshots` | Effectiveness vs hurdle, per-hypothesis attribution, outlook calibration, anomaly detection |
| ⑤ | **Conceptualise** | daily + event-driven | analyst output, world-model | `hypotheses` (pre-registered) | Generate enhancement hypotheses with falsification criteria |
| ⑥ | **Test** | continuously, N in parallel | `hypotheses`, PIT replay data | `experiments` | Run simultaneous challenger books on identical data & cost model |
| ⑦ | **Review** | on experiment maturity | `experiments` | `decisions` | Apply statistical gates, multiple-testing correction, interaction & risk checks |
| ⑧ | **Apply** | on promotion pass | `decisions` | mutations via engine API, snapshots | Canary-first promotion + automatic rollback hooks |
| ⑨ | **Pivot** | weekly + trigger-driven | everything | `pivots`, world-model vN+1 | Meta-reasoning: retract/de-weight modules, rewrite assumptions, replan the agenda |

The loop is **not a waterfall**. Stages ①–④ run unconditionally and constantly; ⑤–⑧ run
whenever there is something to do; ⑨ runs both on schedule and on hard triggers. Any stage can
raise an **interrupt** (e.g. ① sees `breaker=LOCKED`, ③ sees a stale feed) that jumps the
loop straight to ⑨ (pivot/escalation).

### 3.1 Observe (①)

- Polls the engine's read APIs at the 5M bar cadence: `/api/state`, `/api/trades`,
  `/api/events`, `/api/history?root=`, `/api/news`, `/api/conflicts`, `/api/outlook/{root}`,
  `/api/health`.
- Directly reads `data/macrosentiment_v32.sqlite3` in **WAL mode** (safe concurrent
  reader) for the equity/ledger series — cheaper than polling the API for history.
- Computes **feed-health signals**: bar-timestamp staleness per root, gap detection on the
  11 news wires, COT release gating (PIT), Cboe index freshness. A silent feed is a lying
  trader; the Observer treats stale data as an anomaly, not as calm.
- Watches the **breaker state machine** (`core/risk.py`): `PROBATION` → note and continue;
  `HALTED` → record and start a halt-forensics sub-task; `LOCKED` → alert + never auto-reset.

### 3.2 Log (②)

- Append-only, PIT-stamped rows in the Sentinel's own `sentinel.sqlite3` (WAL, 15s busy
  timeout, same discipline as `sqlite_util.py`). No `UPDATE`/`DELETE` in normal operation;
  corrections are new rows that supersede, with a `superseded_by` link.
- Every observation batch carries: UTC timestamp, engine run_id, feed mode, breaker state,
  and a content hash so the audit trail can be independently verified later.

### 3.3 Reference (③)

Two families of comparators, both normalised to the Sentinel's clock and stored with
provenance:

1. **Peer bots** — other trading systems whose results the Sentinel can reference: additional
   MacroSentiment instances (e.g. a frozen v3.1 baseline kept running purely as a control),
   third-party bots with verifiable published track records, and simple reference strategies
   implemented inside the Sentinel itself (passive roll, MA cross, always-fear, never-fear).
2. **Online trading sources** — public, non-peer benchmarks: commodity ETF NAVs as tradable
   proxies; CFTC Disaggregated COT aggregates (already ingested by the engine) re-cut as
   positioning-regime references; public volatility indices (OVX/GVZ already in-engine);
   published CTA/commodity index levels where freely available.

Reference discipline: the Sentinel never treats an external source as *ground truth for
prices* (the engine's CME feed is the price source of record) — external sources answer
*"is the engine's behaviour consistent with the world everyone else sees?"* Divergence beyond
tolerance (e.g. engine CL P&L direction vs an energy ETF NAV over the same window) raises a
data-integrity flag, not a strategy judgement.


### 3.4 Analyse (④)

Four analytical lenses, all snapshot-logged with their inputs (recomputable later):

1. **Effectiveness vs hurdle.** Rolling Sharpe/Sortino/Calmar, max drawdown, hit rate,
   profit factor, turnover, margin utilisation, and realised-vs-target vol tracking error —
   computed for the live book and **for each of the 6 ablation ledgers**, so the Sentinel
   always knows what each module (fear sizing `M_fear`, timing, overlay trims, whole-lot
   rounding) is actually contributing. The `tbill_cash` ledger is the hard alpha hurdle.
2. **Forecast calibration.** The GROK outlook (`core/outlook.py::ForecastLog`) already keeps
   a persistent track record of directional calls. The Sentinel scores it: Brier score and
   reliability curves per root, per regime — is the outlook adding information or narrative?
3. **Regime-conditional performance.** P&L and risk statistics bucketed by each
   commodity's regime state `θ_c` and by world conflict pressure (`conflict_channel.py`) —
   because an average that hides a regime-dependent failure mode is worse than no average.
4. **Anomaly & drift detection.** CUSUM drift detectors and z-score fences on: execution
   slippage vs model, signal-to-trade latency, news-wire volume, sentiment channel balance
   (`F`/`G`), and P&L autocorrelation. Drift is the early warning that the world changed
   before the stats prove it.

### 3.5 Conceptualise (⑤)

The Conceptualiser turns analysis gaps into **pre-registered enhancement hypotheses** using a
strict grammar:

```
HYPOTHESIS {
  id, created_ts,
  motivation:      <analyst finding or reference divergence that motivates it>,
  target:          <parameter | overlay | hypothesis-toggle | root-config | sizing rule>,
  mutation:        <exact change, e.g. "conflict_weight 0.15 → 0.10 (ΔF cap unchanged)">,
  prior:           <expected direction & rough magnitude, and why>,
  success_criteria:<pre-registered: metric, window, threshold, statistical test>,
  falsification:   <what result would kill this idea>,
  risk_budget:     <max acceptable marginal DD / vol / turnover increase>,
  max_duration:    <hard expiry — stale experiments are re-registered or retired>
}
```

Idea sources, in priority order: (a) **ablation gaps** — e.g. `no_fear_twin` outperforming
`full_v32` implies the fear model needs recalibration, not deletion; (b) **regime-conditional
weaknesses** from lens 3; (c) **outlook calibration failures** from lens 2; (d) **reference
divergences** — peers or public sources exploiting something the engine ignores; (e)
**operator-seeded** ideas (a human can drop hypotheses into the queue with elevated priority).

Anti-churn rule: the Conceptualiser cannot propose a mutation whose *inverse* was retired
within the cooldown window unless the motivating regime state itself changed (recorded as a
pivot).

### 3.6 Test — simultaneous enhanced-feature trials (⑥)

This is the requirement for *simultaneous* enhancement testing, and it reuses the engine's
native pattern — the 6 simultaneous ablation ledgers prove the architecture:

1. **In-engine shadow ledgers.** New challenger books are registered as *additional*
   parallel ledgers inside the engine (the existing 6-book design generalised to N), each
   holding identical positions in prices but differing only in the candidate enhancement.
   Everything — fills, slippage, margin, rolls — is identical by construction.
2. **Out-of-engine deterministic replay.** For structural changes that cannot be expressed as
   a ledger variant, the Challenger replays logged PIT snapshots through the engine's own
   pricing/sizing functions deterministically (same code paths, not a re-implementation), so
   challenger P&L is comparable tick-for-tick with the recorded champion P&L.
3. **Concurrency discipline.** Up to `SENTINEL_MAX_EXPERIMENTS` (default 4) challengers run
   simultaneously; each is paired against the *same* champion window, the same cost model and
   the same starting equity. Interactions between concurrent challengers are tracked so the
   Reviewer can detect enhancement overlap (two fixes for the same gap).
4. **Champion / challenger naming.** `champion = full_v32`; challengers are named
   `chall-{hyp-id}` and expire with their hypothesis (`max_duration`), or are retired when
   falsified. No experiment runs forever; nothing accumulates silently.


### 3.7 Review (⑦)

An experiment is only reviewable when it reaches **maturity** (pre-registered sample size —
e.g. ≥ 60 trading days and ≥ 200 round-trip-equivalent decisions for a sizing change, or
≥ 30 directional calls for an outlook-weighting change). The Reviewer then applies, in order:

1. **Primary gate — pre-registered criteria.** The exact test written into the hypothesis
   before data collection. If it fails here, the experiment is retired (falsified), never
   "rescued" by a different metric.
2. **Multiple-testing correction.** Because several challengers run simultaneously, per-
   family error control is applied across the currently-open experiments (Benjamini-Hochberg
   FDR by default; Romano-Wolf if the improvements are correlated, as commodity books are).
   A marginal p-value that survives alone but not the family is *not* a pass.
3. **Robustness.** Walk-forward consistency (improvement must hold in ≥ 3 of 4 rolling
   sub-windows), regime balance (no improvement that comes entirely from one `θ_c` state that
   has since ended), and deflated-Sharpe adjustment for the number of trials the Sentinel has
   run to date on the same data (a running "research expenditure" counter).
4. **Interaction & risk checks.** No adverse interaction with other live overlays; risk
   budget from the hypothesis not exceeded (marginal DD, vol, turnover); margin utilisation
   still within envelope; breaker trip-frequency not increased.
5. **Rollback plan attached.** A promotion decision is invalid without a concrete rollback
   (snapshot diff + expected detection latency + auto-rollback trigger).

Review outcomes: `PROMOTE` (→ Applier), `EXTEND` (not yet mature — keep running), `FALSIFY`
(retire the idea; log the evidence against the original falsification clause), `AMBIGUOUS`
(re-register with sharper criteria, once only). Human veto window: promotions wait
`SENTINEL_VETO_WINDOW` (default 24h, `0` = fully autonomous) unless the operator has flagged
the target as high-touch.

### 3.8 Apply (⑧)

- **Canary-first.** A passing enhancement is applied to one root (or at reduced
  `MSA_BOOK_RISK_FRAC`) for a canary window before full promotion. Auto-rollback triggers:
  canary-window Sharpe below champion by more than pre-registered tolerance, risk-budget
  breach, or breaker state change attributable to the canary.
- **Mutation surface is the engine's existing API only** — no direct writes to engine memory
  or DB: `POST /api/hypotheses/{hid}` (module toggles), `POST /api/commodities/{root}`
  (activation), restart-safe config knobs (`MSA_SIGMA_TARGET`,
  `MSA_CONFLICT_WEIGHT`, …), and `POST /api/breaker/reset` (PROBATION transitions only,
  with logged rationale). All POSTs carry `X-API-Key` (`MSA_API_TOKEN`).
- **Change budget.** Max `SENTINEL_MAX_PROMOTIONS_PER_MONTH` (default 2) full promotions;
  7-day cooldown after any apply; never two root-level canaries at once.
- **Snapshot before / after.** The Applier records the full engine configuration and ledger
  state pre- and post-apply, so any promotion is a one-command revert (`sentinel rollback`).

### 3.9 Pivot (⑨) — "pivots its reasoning if necessary"

The Pivot Engine is the meta-reasoning layer that keeps the whole loop honest. It maintains:

- a **belief state** — a weighted set of assumptions the engine currently rests on (e.g.
  "conflict channel caps ΔF usefully", "25Δ skew leads fear spikes", "HG put skew helps in
  demand-downturn regimes", "micro-contract rounding cost is tolerable"), each with a
  running evidence score assembled from the ablation ledgers, calibration scores and
  reference comparisons; and
- a **world-model document** (versioned, in the Sentinel DB, human-readable) describing why
  the current configuration is the way it is.

**Pivot triggers** (any of): sustained live-book underperformance vs `tbill_cash` hurdle over
a pre-registered window; outlook Brier score degrading vs its own history; a core belief's
evidence score falling below its floor; a challenger falsifying a live module; a reference
divergence that survives a data-integrity check; research-exhaustion (many trials, no
confirmed improvements — "we are mining noise").

**Pivot actions**, escalating: de-weight the failing module in new experiments; schedule a
direct A/B of the module (`full_v32` vs `no_module_twin` — the ablation twin already
exists); flip or bound an assumption (e.g. skew sign `s_c` for one root) as a *new
pre-registered hypothesis*; rewrite the world-model section with the evidence links; or
escalate to the human operator with a written brief. Pivots are recorded as rows in `pivots`
(old belief → new belief, trigger, evidence, reversibility), and each world-model version is
kept — so the Sentinel's *reasoning* has an audit trail, not just its trades.


---

## 4. Component specifications

Each stage maps to one Python module inside the Sentinel package (proposed layout
`backend/src/macrosentiment/sentinel/`), sharing the repo's existing conventions (Python
3.11, pydantic v2 models, SQLite WAL via `sqlite_util.py`, ruff 120-col).

| Component | Module (proposed) | Core responsibility | Key design notes |
|---|---|---|---|
| Observer | `sentinel/observer.py` | Poll engine read APIs + WAL DB; feed-health & breaker watch | All fetches carry timeouts; failures are logged as telemetry, never crash the loop |
| Archivist | `sentinel/archivist.py` | Append-only persistence, batched writes, content hashes | Own DB file; supersede-with-link pattern instead of updates |
| Referencer | `sentinel/referencer.py` | Pull & normalise external comparator series | Adapter per source; rate-limited; provenance + fetch-time recorded |
| Analyst | `sentinel/analyst.py` | 4 lenses (§3.4); writes effectiveness snapshots | Pure functions over logged data — deterministic & unit-testable |
| Conceptualiser | `sentinel/conceptualiser.py` | Hypothesis grammar, queue management, anti-churn | Templates per idea source; operator-seeded queue |
| Challenger | `sentinel/challenger.py` | Register/track simultaneous shadow experiments | Talks to the engine's ledger registry; enforces `SENTINEL_MAX_EXPERIMENTS` |
| Reviewer | `sentinel/reviewer.py` | Maturity gates, corrections, robustness, risk checks | Emits `decisions` rows; veto-window state machine |
| Applier | `sentinel/applier.py` | Canary promotion, snapshot/rollback, change budget | Only module allowed to POST to the engine |
| Pivot Engine | `sentinel/pivot.py` | Belief scores, world-model versions, pivot records | Weekly run + interrupt-driven |
| Supervisor | `sentinel/__main__.py` | Cadence scheduler, interrupt bus, crash-only design | Single process; all state in DB so restarts are free |

**Crash-only design.** The Sentinel is expected to run constantly (launchd/systemd or a
`make sentinel` target) and is safe to kill at any instant: it holds no critical in-memory
state — every component's progress is a DB row, so a restart resumes the loop exactly where
it left off (mirrors the engine's own run/recovery discipline, §9 of the v3.2 spec).

---

## 5. Control loop & operating cadence

| Loop | Cadence | Stages | Typical work |
|---|---|---|---|
| Fast | every 5 min (per 5M bar) | ①② | Snapshot state/trades/ledgers/events; feed health; breaker watch |
| Reference | every 15 min / daily EOD | ③ | Refresh external comparator series |
| Session | at session close + hourly | ④ | Effectiveness snapshots; calibration scoring; drift detectors |
| Daily | once per UTC day | ⑤⑥ | Generate/register hypotheses; open new challengers; retire expired ones |
| Review | on maturity (async) | ⑦ | Gate experiments; emit decisions |
| Weekly | Sun 00:00 UTC | ⑨ | Belief re-scoring; world-model review; pivot if triggered |
| Monthly | 1st of month | ⑨ | Meta-review: promotion precision, research expenditure, agenda replan |
| Interrupts | event-driven | any → ⑨ | `breaker=LOCKED`, stale feed > 2 bars, engine down, reference divergence |

### 5.1 Supervisor sketch (illustrative)

```python
"""sentinel/__main__.py — supervisor loop sketch (concept only)."""
from __future__ import annotations

import time

from macrosentiment.sentinel.archivist import Archivist
from macrosentiment.sentinel.applier import Applier
from macrosentiment.sentinel.challenger import Challenger
from macrosentiment.sentinel.observer import Observer
from macrosentiment.sentinel.pivot import PivotEngine
from macrosentiment.sentinel.referencer import Referencer
from macrosentiment.sentinel.reviewer import Reviewer
from macrosentiment.sentinel.analyst import Analyst
from macrosentiment.sentinel.conceptualiser import Conceptualiser

FAST, REFERENCE, SESSION, DAILY, WEEKLY = 300, 900, 3600, 86400, 7 * 86400


def run_forever() -> None:  # crash-only: restart anywhere, resume from sentinel.sqlite3
    observer, archivist = Observer(), Archivist()
    referencer, analyst = Referencer(), Analyst()
    conceptualiser, challenger = Conceptualiser(), Challenger()
    reviewer, applier, pivots = Reviewer(), Applier(), PivotEngine()
    next_due = {"fast": 0.0, "ref": 0.0, "session": 0.0, "daily": 0.0, "weekly": 0.0}

    while True:
        now = time.time()
        snapshot = observer.observe()          # ① includes feed-health & breaker watch
        archivist.record(snapshot)            # ② immutable, PIT-stamped

        if now >= next_due["ref"]:
            referencer.refresh()              # ③ peers + online sources
            next_due["ref"] = now + REFERENCE
        if now >= next_due["session"]:
            analyst.analyse(archivist)        # ④ four lenses -> effectiveness snapshots
            next_due["session"] = now + SESSION
        if now >= next_due["daily"]:
            for hyp in conceptualiser.propose(analyst.latest()):   # ⑤ pre-registered
                challenger.open_experiment(hyp)                   # ⑥ shadow book
            next_due["daily"] = now + DAILY
        for decision in reviewer.review_matured(challenger):       # ⑦ gates
            applier.apply(decision)                               # ⑧ canary-first
        if now >= next_due["weekly"]:
            pivots.meta_review(archivist, analyst, challenger)    # ⑨ beliefs & world-model
            next_due["weekly"] = now + WEEKLY

        for interrupt in observer.drain_interrupts():              # event-driven jump to ⑨
            pivots.handle_interrupt(interrupt)

        time.sleep(FAST)
```


---

## 6. Sentinel data model (`data/sentinel.sqlite3`)

All tables append-only (WAL). Minimal column sketch:

```sql
telemetry        (ts, engine_run_id, feed_mode, breaker_state, state_json,
                  trades_json, ledgers_json, events_json, content_hash)
external_refs    (ts, source, kind /*peer|etf|index|cot|vol*/, root,
                  value, provenance_url, fetch_ts)
effectiveness_   (ts, window_start, window_end, book /*live|ledger-id|chall-id*/,
snapshots          sharpe, sortino, calmar, max_dd, hit_rate, turnover,
                  margin_util, brier, n_obs, inputs_hash)
hypotheses       (hyp_id, created_ts, motivation, target, mutation_json,
                  prior, success_criteria_json, falsification, risk_budget_json,
                  max_duration_days, status /*open|testing|falsified|promoted|retired*/,
                  origin /*analyst|reference|operator|pivot*/)
experiments      (exp_id, hyp_id, opened_ts, closed_ts, mode /*ledger|replay*/,
                  challenger_name, paired_champion_window, status,
                  result_json, correction_method)
decisions        (decision_id, exp_id, ts, outcome /*PROMOTE|EXTEND|FALSIFY|AMBIGUOUS*/,
                  gate_report_json, veto_deadline_ts, applied_ts)
mutations        (mutation_id, decision_id, ts, api_call_json, snapshot_before_json,
                  snapshot_after_json, canary /*root|risk_frac*/, rollback_state)
pivots           (pivot_id, ts, trigger, belief_before, belief_after,
                  evidence_json, world_model_version_from, world_model_version_to,
                  action, reversible)
world_model      (version, written_ts, body_md, written_by /*sentinel|operator*/)
audit_log        (ts, actor, action, payload_hash, superseded_by)
```

Design notes: `inputs_hash` on effectiveness snapshots makes every historical judgement
recomputable; `correction_method` records which multiple-testing family an experiment
belonged to; `mutations` makes every change to the trader a `git diff`-like artefact.

---

## 7. Integration map — what exists today

| Sentinel need | Existing asset (file / endpoint) | Gap |
|---|---|---|
| Observe state, trades, events, news, conflicts | `GET /api/state`, `/api/trades`, `/api/events`, `/api/news`, `/api/conflicts` | none — read-only consumption |
| Equity + 6 ablation ledgers time series | `store.py` (`equity.ledgers` JSON) + `GET /api/history` | none for reading; N>6 challenger ledgers is an engine extension |
| Outlook track record for calibration | `core/outlook.py::ForecastLog` (persistent, per-slot) | scoring (Brier) is new |
| Breaker awareness | `core/risk.py::CircuitBreaker` (PROBATION/HALTED/LOCKED), `GET /api/state` | none for awareness; auto-reset policy is new |
| Apply module toggles | `POST /api/hypotheses/{hid}` (`H5,H6,H1,H2a,H2a-S,H4a,H3`) | none |
| Apply root activation / canary | `POST /api/commodities/{root}` `{"active": true/false}` | none |
| Apply config knobs | `MSA_SIGMA_TARGET`, `MSA_BOOK_RISK_FRAC`, `MSA_CONFLICT_WEIGHT` env | restart-safe setter path is new (env-only today) |
| Breaker probation reset | `POST /api/breaker/reset` (`confirm: "RESET"`) | policy layer (when allowed) is new |
| Auth for mutations | `MSA_API_TOKEN` (`X-API-Key`) | none |
| PIT discipline for replays | `core/pit.py`, news/COT gating in feed layer | replay harness is new |
| Conflict/regime context | `conflict_tracker.py`, `core/regime.py` (`θ_c`) | regime-conditional analytics new |
| Sentinel's own persistence | `sqlite_util.py` WAL helpers | new schema (§6) |


---

## 8. Safety, guardrails & anti-self-deception

**Hard limits (operator-set, non-negotiable):**

- The Sentinel **cannot** change pilot equity, add/remove roots outside an allowlist, disable
  the circuit breaker, or place orders. It is structurally a read-mostly client.
- `LOCKED` breaker states are terminal for the Sentinel — only `PROBATION` resets are
  permitted, each requiring a logged rationale (`reviewer`, `note`).
- Change budget: ≤ N promotions/month, canary-first, cooldowns, single-canary-at-a-time.
- Every mutation carries `X-API-Key`; if the engine runs without a token (loopback only),
  the Sentinel logs that fact as a finding.

**Anti-self-deception (the subtle risks of a bot judging its own ideas):**

- **Pre-registration before data** (§3.5) — the Reviewer grades against criteria the
  Conceptualiser wrote *before* the experiment ran.
- **Multiple-testing corrections** across the simultaneous experiment family (§3.7) — the
  cost of "trying many things" is paid in the statistical gate, not ignored.
- **Deflated Sharpe / research-expenditure counter** — the more trials run on the same
  data, the higher the promotion bar creeps.
- **Out-of-sample holdout** — a slice of the PIT log is reserved and never used for
  experiment evaluation until final promotion confirmation.
- **No lookahead** — replays consume only PIT-gated data (same discipline as `core/pit.py`).
- **Separation of powers** — Conceptualiser proposes, Reviewer disposes, Applier executes;
  they are separate modules with separate DB writes, so one compromised lens cannot quietly
  push through a bad change.
- **Human veto window** on every promotion (configurable to zero for full autonomy).

---

## 9. Measuring the Sentinel itself

The Sentinel needs its own scoreboard, reviewed in the monthly meta-review:

| Meta-metric | Definition |
|---|---|
| Promotion precision | Share of promotions whose post-apply performance persisted beyond the canary window |
| Regret vs static engine | Live book P&L under Sentinel-managed config vs a frozen v3.2 control instance |
| Detection latency | Time from anomaly (feed gap, drift, breaker trip) to Sentinel flag |
| Experiment throughput & hit rate | Experiments concluded / month; share leading to decisions |
| Calibration of its own priors | Did promoted enhancements deliver the magnitude the hypothesis' `prior` predicted? |
| Pivot quality | Were pivots later vindicated (evidence scores recovered) or churn? |
| Research expenditure | Trials consumed per confirmed improvement — the noise-mining meter |

---

## 10. Phased implementation roadmap

| Phase | Delivers | Autonomy | Exit criterion |
|---|---|---|---|
| **P0 — Eyes** | Observer + Archivist + `make sentinel` target | read-only | 30 days of gap-free telemetry; feed-health alerts working |
| **P1 — Judgement** | Referencer + Analyst (+ console "Sentinel" tab: effectiveness, calibration, drift) | read-only | effectiveness snapshots reproducible; Brier scoring live |
| **P2 — Laboratory** | Conceptualiser + Challenger (simultaneous shadow experiments) | reads engine, writes only sentinel DB | first 2+ concurrent challenger books running to maturity |
| **P3 — Hands (gated)** | Reviewer + Applier with canary-first promotion, veto window 24h | mutate via API, budget-capped | first promotion + clean rollback drill executed |
| **P4 — Mind** | Pivot Engine: belief scores, world-model versions, pivot records | P3 + auto de-weighting of experiment agenda | first recorded pivot with recovered evidence score |
| **P5 — Full autonomy (optional)** | veto window → 0; monthly meta-review only | full loop | operator sign-off after P3/P4 track record |

Each phase is independently useful and deployable; nothing requires skipping ahead.

---

## 11. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Self-deception: the bot promotes its own lucky ideas | Pre-registration, family corrections, deflated Sharpe, holdout (§8) |
| Overfitting to the paper environment (slippage/margin model ≠ real) | Everything framed as paper-evidence; promotions carry a "paper-only" confidence tag; sizing realism cross-checked via the `fractional_shadow` ledger |
| Feedback loops / oscillation between configs | Anti-churn rule (§3.5), change budget, cooldowns, inverse-mutation quarantine |
| External reference quality (bad online sources) | Provenance recorded; references used for divergence flags, not ground truth (§3.3) |
| Data-integrity false positives causing churn | Reference divergence must survive an integrity sub-check before triggering anything |
| Sentinel itself drifting (a bug in scoring) | Effectiveness snapshots are pure functions with `inputs_hash`; monthly replay-verify of a random sample |
| Runaway experiment load | `SENTINEL_MAX_EXPERIMENTS`, hypothesis `max_duration`, daily retirement sweep |
| Operator trust decay (black-box fear) | World-model document, human-readable pivot records, veto window, one-command rollback |

---

## 12. Open questions

1. **Challenger ledger capacity** — does the engine's ledger registry generalise cleanly to
   N > 6 books, or should structural experiments run exclusively in the out-of-engine replay
   harness? (Prototyping in P2 will answer.)
2. **Config mutation without restart** — `MSA_SIGMA_TARGET`/`MSA_BOOK_RISK_FRAC` are
   env-only today; do we add an audited `POST /api/config` endpoint, or accept
   restart-scoped changes? Recommendation: add the endpoint, gated by the token.
3. **Reference set** — which external sources are worth the plumbing: ETF NAVs only, or also
   third-party track-record platforms? (P1 can start ETF-only.)
4. **Veto default** — is 24h right for this operator, or start at manual-approve-everything?
5. **Where the world-model lives** — Sentinel DB (`world_model` table) vs a versioned
   markdown file in the repo; DB keeps it with the evidence, repo gives it diffs and PR
   review.







