# World-risk hardening 2026-12-12 — flags, defaults and decisions

| Flag (env) | Default | Effect |
|---|---|---|
| MSA_REGIME_CALIBRATION_GUARD | 1 | Guarded remap + reference fallback (docs/REGIME_CALIBRATION.md). 0 = legacy remap |
| MSA_EVENT_SHOCK_MODE | contain | Tier-1 urgency>=0.80 items: explicit relevance only, <= MSA_EVENT_SHOCK_MAX_ROOTS (1) roots, no forced regime change; held root is reduce-only for MSA_EVENT_HOLD_MIN (60). legacy = old forced PANIC on every mapped root; off = never act on single items |
| MSA_H3_REQUIRE_RELEVANCE / MSA_H3_REQUIRE_TIER1 | 1 / 1 | H3 only trades a root explicitly named by the cluster, from a genuine tier-1 source (eia_press, fed_press, us_state_dept). GEOPOLITICAL stays excluded from H3 (pre-existing) |
| MSA_CONFLICT_GATE_MODE | global | global = unchanged (stale CFR blocks new risk on all roots). per_root = tested degraded mode: CFR dF is 0 once stale (MAX_AGE 7d, pre-existing); roots with last-known dF >= MSA_CONFLICT_GATE_MATERIAL_DF (0.05) stay blocked, others get status "degraded" (recorded, non-blocking). Unknown exposure stays blocked |
| MSA_WORLD_RISK_INPUTS | 1 | Study toggle: 0 zeroes CFR dF and news impulse only |
| MSA_PROVENANCE | 1 | prov_* archive + fills.decision_id |
| MSA_FEED_ALERT_NEWS_STALL_MIN / _CFR_STALL_H | 30 / 48 | feed_degraded/feed_recovered events + stale_feed push alert |

Never touched: circuit breaker, episode locks, margin caps, kill switch, edge-cost gate. Containment only blocks
risk-increasing entries; _gate_entry is consulted only for increases, so exits, stops, trims, rolls and reductions
keep working (direction targets are clipped with gate_increase(..., False) = reduce-only).

## Classifier msa-news.v2
* CREDIT_LIQUIDITY_STRESS now needs a stress phrase (credit crunch/stress/freeze..., bank failure/run, margin call,
  defaults on, contagion...). "credit unions", "tax credits", "credit rating agency" no longer qualify.
* New output 'relevant': roots named by a WORD-BOUNDARY commodity keyword, or nation-matrix exposure >= 0.8 for
  geopolitics. Channel fall-backs and _GEO_DEFAULT_EXPOSURE never confer relevance. (Substring matching made "spr"
  match "widespread"/"Sprint".) The legacy substring list still drives commodities/fear, so F is unchanged except
  for the credit-stress fix.
* Known remaining issue (flagged, not fixed): irrelevant items still add fear impulse through the default/fallback
  mappings (e.g. "Frost Bank" -> WEATHER_CROP fear for grains). Fixing that changes F and should go through the
  pre-registered study first.

## Decision: one-sided relief drop — FLAG, not fix
NarrativeClusterTracker.ingest only emits positive impulses (fp > 0), for every channel, so relief/de-escalation
headlines never lower F. Making impulses symmetric would change the news-shock distribution the weights were set
on, without validation. Decision: keep as is, document, and test it as a pre-registered amendment once the PIT archive
has enough history. Suppressed relief impulses can be reconstructed from prov_news (fear_pressure < 0).
