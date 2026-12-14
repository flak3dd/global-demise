# Strategy Authoring Guide (`msa.strategy.v1`)

Strategies in this directory are **pure declarative YAML/JSON manifests** validated and compiled by
`macrosentiment.core.strategy_spec`. You do **not** need to read or modify the core engine to author,
validate, backtest, or shadow-deploy a strategy.

## What You Can Edit vs. What Is Immutable

| Editable in a Manifest | Immutable Inside the Core Engine |
| :--- | :--- |
| `universe` (subset of `CL, NG, GC, SI, HG, ZC, ZS, ZW`) | Point-in-time causality (`t-1` rolling stats, Fri 15:30 ET COT, Panama rolls) |
| `direction_model` (`carry_weight`, `trend_weight`, `deadband`, `entry_threshold`, `rebalance_band`, `custom_filter`) | `CircuitBreaker` (2% daily stop, 3%/5% 20d DD, 10% HWM lock) |
| `fear_sizing` (`fear_kappa`, `fear_floor`, `regime_mult`) | `concentration_cap` (`<=20%` single name, `<=40%` sector) |
| `world_risk` (`mode`, `adverse_cut_mult`, `relief_decay_mult`) | Gross notional leverage caps (`3x` CME / `5x` CFD + `2.0x` MCO buffer) |
| `risk_envelope` (clamped inside hard public ceilings) | `SentimentGate`, `EdgeCostGate`, `OOSGate`, `OrderRouter` & broker keys |
| `tactical_rules` (up to 8 sandboxed AST rules) | Live capital protection (manifest submissions mount into isolated paper shadow sleeves) |

## Safe Predicate Syntax (`when` / `custom_filter`)

Predicates are parsed into a strictly whitelisted AST (no `eval`, no imports, no dunders, no `**`):
- **Operators:** `and`, `or`, `not`, `+`, `-`, `*`, `/`, `==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`
- **Functions:** `abs(x)`, `min(a, b, ...)`, `max(a, b, ...)`, `clamp(x, lo, hi)`
- **Key read-only fields:** `root`, `sector`, `regime`, `direction`, `carry`, `trend`, `f_raw`, `f_tilde`, `f_vel`, `g_tilde`, `stretch`, `news_shock`, `conflict_df`, `iv30_pct`, `vol_fc_ann`, `cot_pct_rank`, `structural_stress`, `curve_not_breaking`, `direction_position`, `cluster.*` (`present`, `channel`, `urgency`, `side`, `tier1`, `explicit_match`, `exposure`, `age_hours`, `retracted`, `rumor_only`), `world_risk.*` (`active`, `side`, `tier1`, `exposure`, `pressure`, `pressure_delta`, `age_days`).

Fetch the full machine-readable schema, feature dictionary, and hard bounds from:
- `GET /api/strategies/schema`
- `GET /api/strategies`
- `POST /api/strategies/validate` (dry-run lint + compile)
- `POST /api/strategies/shadow` (mount into an isolated paper `ManagedShadowSleeve` — never touches live capital)
- `POST /api/strategies/backtest` (isolated causal 5-year stitched backtest & optional purged Walk-Forward CV)
