import XCTest
@testable import MacroSentimentIOS

final class WireDecodingTests: XCTestCase {
    func testServerPresetURLs() {
        let gx10 = ServerPreset.gx10Tailscale
        XCTAssertEqual(gx10.webSocketURL(token: "abc123")?.absoluteString, "ws://100.67.13.78:8091/ws?token=abc123")
        XCTAssertEqual(gx10.normalizedPumpAnalyticsURL?.absoluteString, "http://100.67.13.78:8092")

        let local = ServerPreset.localhost
        XCTAssertEqual(local.webSocketURL(token: "")?.absoluteString, "ws://127.0.0.1:8000/ws")
    }

    func testFastAPIDateParsingVariants() {
        XCTAssertNotNil(MSADateParser.parse("2026-11-17T13:16:00Z"))
        XCTAssertNotNil(MSADateParser.parse("2026-11-17T13:16:00.482910Z"))
        XCTAssertNotNil(MSADateParser.parse("2026-11-17T13:16:00.482910+00:00"))
        XCTAssertNotNil(MSADateParser.parse("2026-11-17T13:16:00"))
        XCTAssertNil(MSADateParser.parse(nil))
    }

    func testProfileWeightMath() {
        XCTAssertEqual(WeightGroupSpec.all.map(\.key), ["margin", "risk", "tempo"])
        XCTAssertEqual(WeightGroupSpec.uniformShare, 100.0 / 3.0, accuracy: 1e-6)

        let marginSpec = ProfileFieldSpec.byKey["max_margin_frac"]!
        let sizeSpec = ProfileFieldSpec.byKey["size_mult"]!
        let bandSpec = ProfileFieldSpec.byKey["rebalance_band"]!

        // Uniform 33.33-pt share -> exact configured base value
        let effUniform = sizeSpec.effectiveValue(base: 1.75, weight: WeightGroupSpec.uniformShare)!
        XCTAssertEqual(effUniform, 1.75, accuracy: 1e-6)

        // Zero weight moves monotonically to conservative anchor (0.50); balanced 0.25 band widens toward 0.35 at 0.2x tempo
        let effZero = sizeSpec.effectiveValue(base: 1.75, weight: 0.0)!
        XCTAssertEqual(effZero, 0.50, accuracy: 1e-6)
        let effBandLowTempo = bandSpec.effectiveValue(base: 0.25, weight: 0.2 * WeightGroupSpec.uniformShare)!
        XCTAssertEqual(effBandLowTempo, 0.33, accuracy: 1e-6)

        // Balanced (base == neutral) follows directional axis: 2x weight (66.67 pts) hits active poles
        let effMarginBoost = marginSpec.effectiveValue(base: 0.40, weight: 2.0 * WeightGroupSpec.uniformShare)!
        XCTAssertEqual(effMarginBoost, 0.70, accuracy: 1e-6)
        let effSizeBoost = sizeSpec.effectiveValue(base: 1.0, weight: 2.0 * WeightGroupSpec.uniformShare)!
        XCTAssertEqual(effSizeBoost, 1.75, accuracy: 1e-6)
        let effBandBoost = bandSpec.effectiveValue(base: 0.25, weight: 2.0 * WeightGroupSpec.uniformShare)!
        XCTAssertEqual(effBandBoost, 0.06, accuracy: 1e-6)

        // 3-slider proportional zero-sum auto-rebalancer preserves locked slider and sums to 100.0
        let seed = ProfileWeightBalancer.uniformWeights()
        let reb = ProfileWeightBalancer.rebalance(
            current: seed,
            updates: ["margin": 55.0],
            locked: ["risk"],
            autoBalance: true
        )
        XCTAssertEqual(reb.values.reduce(0, +), 100.0, accuracy: 1e-6)
        XCTAssertEqual(reb["margin"]!, 55.0, accuracy: 1e-6)
        XCTAssertEqual(reb["risk"]!, WeightGroupSpec.uniformShare, accuracy: 1e-6)
        XCTAssertEqual(reb["tempo"]!, 100.0 - 55.0 - WeightGroupSpec.uniformShare, accuracy: 1e-6)
    }

    func testPumpFunAndSentinelDecoding() throws {
        let pumpJSON = """
        {
          "uptime": 134700,
          "creates": 27363,
          "trades": 3364625,
          "buys": 1750000,
          "sells": 1614625,
          "volume": 23230000.5,
          "buyRatio": 52.0,
          "uniqueTraders": 3007,
          "tokensTracked": 4943,
          "createsPerMin": 21.57,
          "buysPerMin": 1350.0,
          "sellsPerMin": 1255.0,
          "volumePerMin": 14600.0,
          "topTokens": [
            {"mint": "So11111111111111111111111111111111111111112", "short": "So11…1112", "label": "BREW", "volume": 412.5}
          ]
        }
        """.data(using: .utf8)!
        let ps = try JSONDecoder().decode(PumpStatsResponse.self, from: pumpJSON)
        XCTAssertEqual(ps.creates, 27363)
        XCTAssertEqual(ps.topTokens?.first?.label, "BREW")

        let sentinelJSON = """
        {
          "pid": 42110,
          "running": true,
          "db": "data/sentinel.sqlite3",
          "counts": {"telemetry": 128, "market_bars": 4800, "experiments": 2}
        }
        """.data(using: .utf8)!
        let sen = try JSONDecoder().decode(SentinelStatusResponse.self, from: sentinelJSON)
        XCTAssertTrue(sen.running)
        XCTAssertEqual(sen.counts?["telemetry"], 128)
    }

    func testLiveActivityAndWidgetPayloadRoundTrip() throws {
        let data = try JSONEncoder().encode(SharedWidgetPayload.sample)
        let decoded = try JSONDecoder().decode(SharedWidgetPayload.self, from: data)
        XCTAssertEqual(decoded.serverLabel, "GX10")
        XCTAssertEqual(decoded.markets.count, 3)
    }

    func testFleetResponseDecoding() throws {
        let json = """
        {
          "generated": 1794769652.01,
          "count": 3,
          "bots": [
            {
              "bot": "global-demise",
              "state": "RUNNING",
              "pnl": 717.73,
              "currency": "USD",
              "equity": 250717.73,
              "positions": 0,
              "last_action": "bars=12324 profile=balanced",
              "last_error": null,
              "heartbeat_age_s": 9,
              "started_at": 1794634065.25,
              "details": {
                "profile": "balanced",
                "roots": 2,
                "data_fault": false
              }
            }
          ]
        }
        """.data(using: .utf8)!

        let decoded = try JSONDecoder().decode(FleetResponse.self, from: json)
        XCTAssertEqual(decoded.count, 3)
        XCTAssertEqual(decoded.bots.first?.bot, "global-demise")
        XCTAssertEqual(decoded.bots.first?.equity, 250717.73)
    }

    func testBackwardsCompatibleSnapshotDecoding() throws {
        let minimalGX10JSON = """
        {
          "engine": {
            "status": "running",
            "mode": "paper",
            "spec_version": "3.2",
            "selected_root": "CL",
            "active_roots": ["CL", "GC"],
            "prefer_micro": true,
            "bar_interval_s": 0.5,
            "bars_processed": 12324,
            "market_time": "2026-11-17T13:16:00Z",
            "data_fault": false,
            "feed": "live",
            "auth_required": true,
            "n_eff": 42.5,
            "declustered_panic_episodes": 2,
            "trials_count": 1
          },
          "commodities": {
            "CL": {
              "root": "CL",
              "name": "WTI Crude Oil",
              "sector": "energy",
              "exec_symbol": "MCL",
              "active_trading": true,
              "session_open": true,
              "stale": false,
              "limit_locked": false,
              "in_roll_window": false,
              "event_blackout": false,
              "active_event": null,
              "held_contract": "CLF27",
              "second_contract": "CLG27",
              "third_contract": "CLH27",
              "roll_date": "2026-12-15",
              "days_to_roll": 27,
              "point_value": 100.0,
              "tick": 0.01,
              "margin_per_contract": 660.0,
              "close": 69.42,
              "panama_close": 69.42,
              "change_pct": 1.15,
              "f1": 69.42,
              "f2": 69.10,
              "f3": 68.85,
              "roll_yield_ann": 0.055,
              "roll_yield_sa": 0.052,
              "z_carry": 0.8,
              "carry_comp": 0.42,
              "trend_comp": 0.31,
              "direction": 0.58,
              "m_fear": 1.0,
              "m_regime": 1.0,
              "m_corr": 1.0,
              "m_event": 1.0,
              "target_contracts": 2,
              "fractional_target": 2.34,
              "held_contracts": 0,
              "binding_cap": "vol_target",
              "iv30_pct": 31.4,
              "iv30_standin": false,
              "signed_rr25_z": -0.3,
              "skew_sign": -1,
              "f_slow": -0.1,
              "f_fast": -0.2,
              "f": -0.15,
              "f_tilde": -0.15,
              "f_vel": -0.02,
              "g_tilde": 0.12,
              "news_shock": 0.0,
              "stretch": 0.2,
              "rv_ewma_ann": 0.28,
              "vol_fc_ann": 0.30,
              "structural_stress": false,
              "fear_rising": false,
              "crowded_short": false,
              "curve_not_breaking": true,
              "weight_mode": "full",
              "iv_var_share": 0.45,
              "regime": {
                "state": "calm",
                "active_in_state_min": 240.0,
                "pending_target": null,
                "pending_elapsed_min": 0.0
              }
            }
          },
          "breaker": {
            "state": "normal",
            "risk_scale": 1.0,
            "hwm": 250717.73,
            "dd_20d": 0.0,
            "dd_hwm": 0.0,
            "dd_daily": 0.0,
            "daily_loss_stop": 0.02,
            "daily_stopped": false,
            "cooldown_until": null,
            "probation_trades": 0,
            "halve_dd_20d": 0.05,
            "halt_dd_20d": 0.08,
            "halve_dd_hwm": 0.08,
            "lock_dd_hwm": 0.12,
            "probation_clean_trades": 0
          },
          "portfolio": {
            "equity": 250717.73,
            "cash": 250717.73,
            "starting_equity": 250000.0,
            "realized_pnl": 717.73,
            "unrealized_pnl": 0.0,
            "gross_notional": 0.0,
            "gross_notional_cap": 752153.19,
            "initial_margin_used": 0.0,
            "tactical_reserve": 25071.77,
            "margin_free_book": 75215.32,
            "margin_free_tactical": 25071.77,
            "excess_margin": 250717.73,
            "tactical_open_risk": 0.0,
            "tactical_open_risk_cap": 3760.77,
            "cumulative_fees": 12.40,
            "cumulative_roll_costs": 0.0,
            "cumulative_tbill_interest": 145.20,
            "positions": []
          },
          "hypotheses": [
            {
              "id": "H3",
              "name": "Commodity Narrative Playbook",
              "action": "tactical",
              "track": "Tactical Sleeve",
              "description": "Trades corroborated supply/demand narrative clusters.",
              "enabled": true,
              "implemented": true,
              "research_only": false
            }
          ]
        }
        """.data(using: .utf8)!

        let snap = try JSONDecoder().decode(StateSnapshot.self, from: minimalGX10JSON)
        XCTAssertEqual(snap.engine.status, "running")
        XCTAssertEqual(snap.commodities["CL"]?.displayPrice, 69.42)
        XCTAssertEqual(snap.portfolio.netPnl, 717.73, accuracy: 0.01)
    }
}
