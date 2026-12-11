import Foundation

// MARK: - Commodity Universe Metadata

enum CommodityUniverse {
    static let order: [String] = ["CL", "GC", "NG", "SI", "HG", "ZC", "ZS", "ZW"]

    static let shortName: [String: String] = [
        "CL": "WTI Crude",
        "GC": "Gold",
        "NG": "Nat Gas",
        "SI": "Silver",
        "HG": "Copper",
        "ZC": "Corn",
        "ZS": "Soybeans",
        "ZW": "Wheat",
    ]

    static let sectorLabel: [String: String] = [
        "energy": "Energy",
        "metals": "Metals",
        "grains": "Grains",
    ]

    static func friendly(_ root: String, fallback: String? = nil) -> String {
        shortName[root.uppercased()] ?? fallback ?? root.uppercased()
    }
}

// MARK: - FastAPI Multi-Format ISO8601 Date Parser

enum MSADateParser {
    private static let isoFractional: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    private static let isoStandard: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()

    private static let fallbackFormatters: [DateFormatter] = {
        let patterns = [
            "yyyy-MM-dd'T'HH:mm:ss.SSSSSSXXXXX",
            "yyyy-MM-dd'T'HH:mm:ssXXXXX",
            "yyyy-MM-dd'T'HH:mm:ss.SSSSSS",
            "yyyy-MM-dd'T'HH:mm:ss",
        ]
        return patterns.map { pat in
            let df = DateFormatter()
            df.locale = Locale(identifier: "en_US_POSIX")
            df.timeZone = TimeZone(secondsFromGMT: 0)
            df.dateFormat = pat
            return df
        }
    }()

    static func parse(_ raw: String?) -> Date? {
        guard let raw = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return nil
        }
        if let d = isoFractional.date(from: raw) { return d }
        if let d = isoStandard.date(from: raw) { return d }
        for df in fallbackFormatters {
            if let d = df.date(from: raw) { return d }
        }
        return nil
    }
}

// MARK: - Core Engine & Snapshot Wire Schemas

struct HealthResponse: Codable, Sendable {
    let ok: Bool
    let version: String?
    let spec: String?
    let status: String
    let mode: String?
    let feed: String?
    let activeRoots: [String]?

    enum CodingKeys: String, CodingKey {
        case ok, version, spec, status, mode, feed
        case activeRoots = "active_roots"
    }
}

struct ActionResult: Codable, Sendable {
    let ok: Bool?
    let message: String?
}

struct EngineView: Codable, Sendable {
    var status: String
    var mode: String?
    var specVersion: String?
    var selectedRoot: String
    var activeRoots: [String]
    var preferMicro: Bool
    var barIntervalS: Double
    var barsProcessed: Int
    var marketTime: String?
    var dataFault: Bool
    var feed: String
    var authRequired: Bool
    var nEff: Double
    var declusteredPanicEpisodes: Int
    var trialsCount: Int
    var providerHealth: [String: String]?
    var strategyProfile: String?
    var profile: [String: JSONValue]?
    var profileWeights: [String: Double]?
    var profileEffective: [String: JSONValue]?
    /// Weight-engine schema advertised by the backend (`"groups-v1"` = 3-key margin/risk/tempo weights +
    /// `POST /api/profile/preset`). Absent on older servers (e.g. gx10 :8091) → weight controls are read-only.
    var profileSchema: String?
    var marginModel: String?
    var cfdMaxPortfolioLeverage: Double?
    var cfdMinMcoBuffer: Double?
    var cfdDated: Bool?

    enum CodingKeys: String, CodingKey {
        case status, mode, feed, profile
        case specVersion = "spec_version"
        case selectedRoot = "selected_root"
        case activeRoots = "active_roots"
        case preferMicro = "prefer_micro"
        case barIntervalS = "bar_interval_s"
        case barsProcessed = "bars_processed"
        case marketTime = "market_time"
        case dataFault = "data_fault"
        case authRequired = "auth_required"
        case nEff = "n_eff"
        case declusteredPanicEpisodes = "declustered_panic_episodes"
        case trialsCount = "trials_count"
        case providerHealth = "provider_health"
        case strategyProfile = "strategy_profile"
        case profileWeights = "profile_weights"
        case profileEffective = "profile_effective"
        case profileSchema = "profile_schema"
        case marginModel = "margin_model"
        case cfdMaxPortfolioLeverage = "cfd_max_portfolio_leverage"
        case cfdMinMcoBuffer = "cfd_min_mco_buffer"
        case cfdDated = "cfd_dated"
    }

    static let weightGroupsSchema = "groups-v1"

    /// True only when the server runs the 3-group (margin / risk / tempo) weight engine.
    var supportsWeightGroups: Bool {
        profileSchema?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == Self.weightGroupsSchema
    }

    var profileName: String { strategyProfile ?? "balanced" }
    var marketDate: Date? { MSADateParser.parse(marketTime) }
}

/// Pure staleness rule shared by the header pill: a feed is STALE when nothing has arrived for
/// longer than max(3 × tick interval, 30 s).
enum FeedFreshness {
    static let minimumStaleSeconds: TimeInterval = 30

    static func staleThreshold(tickInterval: Double?) -> TimeInterval {
        let tick = (tickInterval ?? 0).isFinite ? max(0, tickInterval ?? 0) : 0
        return max(3.0 * tick, minimumStaleSeconds)
    }

    static func isStale(lastUpdate: Date?, now: Date, tickInterval: Double?) -> Bool {
        guard let lastUpdate else { return false }
        return now.timeIntervalSince(lastUpdate) > staleThreshold(tickInterval: tickInterval)
    }
}

struct RegimeDetailView: Codable, Hashable, Sendable {
    var state: String
    var activeInStateMin: Double
    var pendingTarget: String?
    var pendingElapsedMin: Double
    var pendingRequiredMin: Double?
    var panicEpisodeId: String?
    var euphoriaEpisodeId: String?
    var panicKind: String?
    var panicConflict: Bool?
    var h1Eligible: Bool?
    var thresholds: [String: Double]?

    enum CodingKeys: String, CodingKey {
        case state, thresholds
        case activeInStateMin = "active_in_state_min"
        case pendingTarget = "pending_target"
        case pendingElapsedMin = "pending_elapsed_min"
        case pendingRequiredMin = "pending_required_min"
        case panicEpisodeId = "panic_episode_id"
        case euphoriaEpisodeId = "euphoria_episode_id"
        case panicKind = "panic_kind"
        case panicConflict = "panic_conflict"
        case h1Eligible = "h1_eligible"
    }
}

struct SignalCheckView: Codable, Hashable, Sendable {
    var status: String
    var value: JSONValue?
    var ageMin: Double?
    var limitMin: Double?
    var required: Bool?

    enum CodingKeys: String, CodingKey {
        case status, value, required
        case ageMin = "age_min"
        case limitMin = "limit_min"
    }
}

struct EdgeCostView: Codable, Hashable, Sendable {
    var sleeve: String
    var action: String
    var root: String
    var regime: String
    var deltaQty: Double
    var notionalUsd: Double
    var expectedEdgeUsd: Double
    var expectedEdgeTicks: Double
    var expectedEdgeBps: Double
    var commissionUsd: Double
    var commissionTicks: Double
    var slippageUsd: Double
    var slippageTicks: Double
    var totalCostUsd: Double
    var totalCostTicks: Double
    var totalCostBps: Double
    var netEdgeUsd: Double
    var netEdgeTicks: Double
    var netEdgeBps: Double
    var edgeToCostRatio: Double?
    var clearsFriction: Bool
    var suppressed: Bool
    var reason: String
    var marginModel: String?
    var spreadUsd: Double?
    var spreadTicks: Double?
    var financingUsd: Double?
    var financingTicks: Double?

    enum CodingKeys: String, CodingKey {
        case sleeve, action, root, regime, suppressed, reason
        case deltaQty = "delta_qty"
        case notionalUsd = "notional_usd"
        case expectedEdgeUsd = "expected_edge_usd"
        case expectedEdgeTicks = "expected_edge_ticks"
        case expectedEdgeBps = "expected_edge_bps"
        case commissionUsd = "commission_usd"
        case commissionTicks = "commission_ticks"
        case slippageUsd = "slippage_usd"
        case slippageTicks = "slippage_ticks"
        case totalCostUsd = "total_cost_usd"
        case totalCostTicks = "total_cost_ticks"
        case totalCostBps = "total_cost_bps"
        case netEdgeUsd = "net_edge_usd"
        case netEdgeTicks = "net_edge_ticks"
        case netEdgeBps = "net_edge_bps"
        case edgeToCostRatio = "edge_to_cost_ratio"
        case clearsFriction = "clears_friction"
        case marginModel = "margin_model"
        case spreadUsd = "spread_usd"
        case spreadTicks = "spread_ticks"
        case financingUsd = "financing_usd"
        case financingTicks = "financing_ticks"
    }
}

struct CommoditySnapshot: Codable, Identifiable, Sendable {
    var root: String
    var name: String
    var sector: String
    var execSymbol: String
    var activeTrading: Bool
    var sessionOpen: Bool
    var stale: Bool
    var limitLocked: Bool
    var inRollWindow: Bool
    var eventBlackout: Bool
    var activeEvent: String?

    var heldContract: String
    var secondContract: String
    var thirdContract: String
    var rollDate: String
    var daysToRoll: Int
    var pointValue: Double
    var tick: Double
    var marginPerContract: Double

    var close: Double
    var panamaClose: Double
    var changePct: Double
    var f1: Double
    var f2: Double
    var f3: Double
    var rollYieldAnn: Double
    var rollYieldSa: Double
    var zCarry: Double
    var carryComp: Double
    var trendComp: Double
    var direction: Double

    var mFear: Double
    var mRegime: Double
    var mCorr: Double
    var mEvent: Double
    var targetContracts: Double
    var fractionalTarget: Double
    var heldContracts: Double
    var bindingCap: String

    var signals: [String: SignalCheckView]?
    var signalsOk: Bool?
    var signalsBlocking: [String]?
    var edgeCost: EdgeCostView?
    var edgeSuppressedCount: Int?
    var bookTradeable: Bool?
    var h1Tradeable: Bool?
    var bookMinEquity: Double?
    var h1MinEquity: Double?

    var fullSymbol: String?
    var fullPointValue: Double?
    var lotRatio: Double?
    var execContract: String?
    var fractionalTargetFull: Double?
    var minEquityOneLot: Double?

    var iv30Pct: Double
    var iv30Standin: Bool
    var ivTermRatio: Double?
    var rr25: Double?
    var signedRr25Z: Double
    var skewSign: Int
    var cotMmNetPctOi: Double?
    var cotPctRank: Double?
    var crack321Usd: Double?
    var impliedLease: Double?

    var fSlow: Double
    var fFast: Double
    var f: Double
    var fTilde: Double
    var fVel: Double
    var gTilde: Double
    var newsShock: Double
    var conflictDf: Double?
    var mFearExConflict: Double?
    var stretch: Double
    var atr1d: Double?
    var rvEwmaAnn: Double
    var volFcAnn: Double
    var structuralStress: Bool
    var stressReasons: [String]?
    var fearRising: Bool
    var crowdedShort: Bool
    var curveNotBreaking: Bool
    var weightMode: String
    var ivVarShare: Double
    var regime: RegimeDetailView

    var id: String { root }

    enum CodingKeys: String, CodingKey {
        case root, name, sector, stale, tick, close, f1, f2, f3, direction, signals, rr25, f, stretch, regime
        case execSymbol = "exec_symbol"
        case activeTrading = "active_trading"
        case sessionOpen = "session_open"
        case limitLocked = "limit_locked"
        case inRollWindow = "in_roll_window"
        case eventBlackout = "event_blackout"
        case activeEvent = "active_event"
        case heldContract = "held_contract"
        case secondContract = "second_contract"
        case thirdContract = "third_contract"
        case rollDate = "roll_date"
        case daysToRoll = "days_to_roll"
        case pointValue = "point_value"
        case marginPerContract = "margin_per_contract"
        case panamaClose = "panama_close"
        case changePct = "change_pct"
        case rollYieldAnn = "roll_yield_ann"
        case rollYieldSa = "roll_yield_sa"
        case zCarry = "z_carry"
        case carryComp = "carry_comp"
        case trendComp = "trend_comp"
        case mFear = "m_fear"
        case mRegime = "m_regime"
        case mCorr = "m_corr"
        case mEvent = "m_event"
        case targetContracts = "target_contracts"
        case fractionalTarget = "fractional_target"
        case heldContracts = "held_contracts"
        case bindingCap = "binding_cap"
        case signalsOk = "signals_ok"
        case signalsBlocking = "signals_blocking"
        case edgeCost = "edge_cost"
        case edgeSuppressedCount = "edge_suppressed_count"
        case bookTradeable = "book_tradeable"
        case h1Tradeable = "h1_tradeable"
        case bookMinEquity = "book_min_equity"
        case h1MinEquity = "h1_min_equity"
        case fullSymbol = "full_symbol"
        case fullPointValue = "full_point_value"
        case lotRatio = "lot_ratio"
        case execContract = "exec_contract"
        case fractionalTargetFull = "fractional_target_full"
        case minEquityOneLot = "min_equity_one_lot"
        case iv30Pct = "iv30_pct"
        case iv30Standin = "iv30_standin"
        case ivTermRatio = "iv_term_ratio"
        case signedRr25Z = "signed_rr25_z"
        case skewSign = "skew_sign"
        case cotMmNetPctOi = "cot_mm_net_pct_oi"
        case cotPctRank = "cot_pct_rank"
        case crack321Usd = "crack_321_usd"
        case impliedLease = "implied_lease"
        case fSlow = "f_slow"
        case fFast = "f_fast"
        case fTilde = "f_tilde"
        case fVel = "f_vel"
        case gTilde = "g_tilde"
        case newsShock = "news_shock"
        case conflictDf = "conflict_df"
        case mFearExConflict = "m_fear_ex_conflict"
        case atr1d = "atr_1d"
        case rvEwmaAnn = "rv_ewma_ann"
        case volFcAnn = "vol_fc_ann"
        case structuralStress = "structural_stress"
        case stressReasons = "stress_reasons"
        case fearRising = "fear_rising"
        case crowdedShort = "crowded_short"
        case curveNotBreaking = "curve_not_breaking"
        case weightMode = "weight_mode"
        case ivVarShare = "iv_var_share"
    }

    var displayPrice: Double { close != 0 ? close : f1 }
    var displayContract: String {
        if let ec = execContract, !ec.isEmpty { return ec }
        return heldContract
    }
    var combinedMultiplier: Double { mFear * mRegime * mCorr * mEvent }
}

struct BreakerView: Codable, Sendable {
    var state: String
    var riskScale: Double
    var hwm: Double
    var dd20d: Double
    var ddHwm: Double
    var ddDaily: Double
    var dailyLossStop: Double
    var dailyStopped: Bool
    var cooldownUntil: String?
    var probationTrades: Int
    var halveDd20d: Double
    var haltDd20d: Double
    var halveDdHwm: Double
    var lockDdHwm: Double
    var probationCleanTrades: Int
    var starvationShare: Double?
    var opportunitiesStarved: Int?
    var opportunitiesTotal: Int?

    enum CodingKeys: String, CodingKey {
        case state, hwm
        case riskScale = "risk_scale"
        case dd20d = "dd_20d"
        case ddHwm = "dd_hwm"
        case ddDaily = "dd_daily"
        case dailyLossStop = "daily_loss_stop"
        case dailyStopped = "daily_stopped"
        case cooldownUntil = "cooldown_until"
        case probationTrades = "probation_trades"
        case halveDd20d = "halve_dd_20d"
        case haltDd20d = "halt_dd_20d"
        case halveDdHwm = "halve_dd_hwm"
        case lockDdHwm = "lock_dd_hwm"
        case probationCleanTrades = "probation_clean_trades"
        case starvationShare = "starvation_share"
        case opportunitiesStarved = "opportunities_starved"
        case opportunitiesTotal = "opportunities_total"
    }
}

struct PositionView: Codable, Identifiable, Sendable {
    var id: String
    var root: String
    var execSymbol: String
    var contract: String
    var sleeve: String
    var hypothesis: String
    var side: String
    var qty: Double
    var pointValue: Double
    var entryPrice: Double
    var markPrice: Double
    var notionalUsd: Double
    var unrealizedPnl: Double
    var stopPrice: Double
    var targetPrice: Double?
    var horizonTs: String?
    var openedAt: String
    var openStopRiskUsd: Double
    var trimmedQty: Double?
    var limitLocked: Bool?

    enum CodingKeys: String, CodingKey {
        case id, root, contract, sleeve, hypothesis, side, qty
        case execSymbol = "exec_symbol"
        case pointValue = "point_value"
        case entryPrice = "entry_price"
        case markPrice = "mark_price"
        case notionalUsd = "notional_usd"
        case unrealizedPnl = "unrealized_pnl"
        case stopPrice = "stop_price"
        case targetPrice = "target_price"
        case horizonTs = "horizon_ts"
        case openedAt = "opened_at"
        case openStopRiskUsd = "open_stop_risk_usd"
        case trimmedQty = "trimmed_qty"
        case limitLocked = "limit_locked"
    }
}

struct RollView: Codable, Identifiable, Sendable {
    var ts: String
    var root: String
    var execSymbol: String
    var fromContract: String
    var toContract: String
    var qty: Double
    var state: String
    var nearExitPrice: Double
    var farEntryPrice: Double
    var realizedPnl: Double
    var rollCostUsd: Double

    var id: String { "\(ts)-\(root)-\(fromContract)-\(toContract)" }

    enum CodingKeys: String, CodingKey {
        case ts, root, qty, state
        case execSymbol = "exec_symbol"
        case fromContract = "from_contract"
        case toContract = "to_contract"
        case nearExitPrice = "near_exit_price"
        case farEntryPrice = "far_entry_price"
        case realizedPnl = "realized_pnl"
        case rollCostUsd = "roll_cost_usd"
    }
}

struct LedgerView: Codable, Identifiable, Sendable {
    var id: String
    var label: String
    var equity: Double
    var returnPct: Double
    var maxDdPct: Double
    var trades: Int
    var swapCost: Double?
    var spreadCost: Double?
    var mcoLiquidations: Int?

    enum CodingKeys: String, CodingKey {
        case id, label, equity, trades
        case returnPct = "return_pct"
        case maxDdPct = "max_dd_pct"
        case swapCost = "swap_cost"
        case spreadCost = "spread_cost"
        case mcoLiquidations = "mco_liquidations"
    }
}

struct PortfolioView: Codable, Sendable {
    var equity: Double
    var cash: Double
    var startingEquity: Double
    var realizedPnl: Double
    var unrealizedPnl: Double
    var grossNotional: Double
    var grossNotionalCap: Double
    var initialMarginUsed: Double
    var tacticalReserve: Double
    var marginFreeBook: Double
    var marginFreeTactical: Double
    var excessMargin: Double
    var tacticalOpenRisk: Double
    var tacticalOpenRiskCap: Double
    var cumulativeFees: Double
    var cumulativeRollCosts: Double
    var cumulativeTbillInterest: Double
    var positions: [PositionView]
    var rolls: [RollView]?
    var ledgers: [LedgerView]?

    enum CodingKeys: String, CodingKey {
        case equity, cash, positions, rolls, ledgers
        case startingEquity = "starting_equity"
        case realizedPnl = "realized_pnl"
        case unrealizedPnl = "unrealized_pnl"
        case grossNotional = "gross_notional"
        case grossNotionalCap = "gross_notional_cap"
        case initialMarginUsed = "initial_margin_used"
        case tacticalReserve = "tactical_reserve"
        case marginFreeBook = "margin_free_book"
        case marginFreeTactical = "margin_free_tactical"
        case excessMargin = "excess_margin"
        case tacticalOpenRisk = "tactical_open_risk"
        case tacticalOpenRiskCap = "tactical_open_risk_cap"
        case cumulativeFees = "cumulative_fees"
        case cumulativeRollCosts = "cumulative_roll_costs"
        case cumulativeTbillInterest = "cumulative_tbill_interest"
    }

    var netPnl: Double { equity - startingEquity }
    var returnPct: Double {
        guard startingEquity > 0 else { return 0 }
        return ((equity - startingEquity) / startingEquity) * 100.0
    }

    /// Initial margin used as % of equity (single source for Terminal header, Book gauge & slider card).
    var marginUsedPct: Double? {
        guard equity > 0, equity.isFinite else { return nil }
        return max(0, initialMarginUsed / equity * 100.0)
    }

    /// Book margin ceiling = used + tactical reserve + free book headroom (`max_margin_frac × equity`).
    var marginCap: Double { max(0, initialMarginUsed) + max(0, tacticalReserve) + max(0, marginFreeBook) }

    /// Margin ceiling as % of equity (e.g. 40%).
    var marginCapPct: Double? {
        guard equity > 0, marginCap > 0 else { return nil }
        return marginCap / equity * 100.0
    }
}

struct HypothesisView: Codable, Identifiable, Sendable {
    var id: String
    var name: String
    var action: String
    var track: String
    var description: String
    var enabled: Bool
    var implemented: Bool
    var researchOnly: Bool

    enum CodingKeys: String, CodingKey {
        case id, name, action, track, description, enabled, implemented
        case researchOnly = "research_only"
    }

    var isLocked: Bool { researchOnly || !implemented }
}

struct NewsItemView: Codable, Identifiable, Sendable {
    var itemId: String
    var source: String
    var tier1: Bool
    var publishTs: String
    var headline: String
    var channel: String
    var commodities: [String]
    var fearPressure: [String: Double]?
    var priceDirection: [String: Int]?
    var urgency: Double
    var isRumor: Bool
    var isRetraction: Bool
    var clusterId: String
    var url: String?
    var conflicts: [String]?

    var id: String { itemId }

    enum CodingKeys: String, CodingKey {
        case source, tier1, headline, channel, commodities, urgency, url, conflicts
        case itemId = "item_id"
        case publishTs = "publish_ts"
        case fearPressure = "fear_pressure"
        case priceDirection = "price_direction"
        case isRumor = "is_rumor"
        case isRetraction = "is_retraction"
        case clusterId = "cluster_id"
    }

    var publishDate: Date? { MSADateParser.parse(publishTs) }
}

struct ClusterView: Codable, Identifiable, Sendable {
    var clusterId: String
    var channel: String
    var commodities: [String]
    var urgency: Double
    var priceDirection: [String: Int]?
    var latestTs: String
    var retracted: Bool
    var rumorOnly: Bool

    var id: String { clusterId }

    enum CodingKeys: String, CodingKey {
        case channel, commodities, urgency, retracted
        case clusterId = "cluster_id"
        case priceDirection = "price_direction"
        case latestTs = "latest_ts"
        case rumorOnly = "rumor_only"
    }
}

struct EventView: Codable, Identifiable, Sendable {
    var id: Int
    var ts: String
    var kind: String
    var level: String
    var message: String
    var data: [String: JSONValue]?

    var date: Date? { MSADateParser.parse(ts) }
}

struct TradeView: Codable, Identifiable, Sendable {
    var id: String
    var root: String
    var execSymbol: String
    var contract: String
    var sleeve: String
    var hypothesis: String
    var side: String
    var qty: Double
    var entryTs: String
    var exitTs: String
    var entryPrice: Double
    var exitPrice: Double
    var grossPnl: Double
    var fees: Double
    var netPnl: Double
    var exitReason: String

    enum CodingKeys: String, CodingKey {
        case id, root, contract, sleeve, hypothesis, side, qty, fees
        case execSymbol = "exec_symbol"
        case entryTs = "entry_ts"
        case exitTs = "exit_ts"
        case entryPrice = "entry_price"
        case exitPrice = "exit_price"
        case grossPnl = "gross_pnl"
        case netPnl = "net_pnl"
        case exitReason = "exit_reason"
    }
}

struct FillView: Codable, Identifiable, Sendable {
    var id: Int
    var ts: String
    var root: String
    var execSymbol: String
    var contract: String
    var sleeve: String
    var hypothesis: String
    var side: String
    var qty: Double
    var posQtyAfter: Double?
    var price: Double
    var commission: Double
    var slippagePts: Double?
    var realizedPnl: Double?
    var reason: String

    var date: Date? { MSADateParser.parse(ts) }

    enum CodingKeys: String, CodingKey {
        case id, ts, root, contract, sleeve, hypothesis, side, qty, price, commission, reason
        case execSymbol = "exec_symbol"
        case posQtyAfter = "pos_qty_after"
        case slippagePts = "slippage_pts"
        case realizedPnl = "realized_pnl"
    }
}

struct TickPoint: Codable, Identifiable, Sendable {
    var ts: String
    var root: String
    var contract: String
    var price: Double
    var volume: Double?
    var equity: Double

    var id: String { "\(root)-\(ts)" }
    var date: Date? { MSADateParser.parse(ts) }
}

struct BarPoint: Codable, Identifiable, Sendable {
    var ts: String
    var root: String
    var contract: String
    var open: Double
    var high: Double
    var low: Double
    var close: Double
    var panamaClose: Double
    var fTilde: Double
    var gTilde: Double
    var fVel: Double
    var iv30Pct: Double
    var rollYieldSa: Double
    var direction: Double
    var equity: Double
    var regime: String
    var structuralStress: Bool

    var id: String { "\(root)-\(ts)" }
    var date: Date? { MSADateParser.parse(ts) }

    enum CodingKeys: String, CodingKey {
        case ts, root, contract, open, high, low, close, direction, equity, regime
        case panamaClose = "panama_close"
        case fTilde = "f_tilde"
        case gTilde = "g_tilde"
        case fVel = "f_vel"
        case iv30Pct = "iv30_pct"
        case rollYieldSa = "roll_yield_sa"
        case structuralStress = "structural_stress"
    }
}

struct EquityPoint: Codable, Identifiable, Sendable {
    var ts: String
    var equity: Double
    var ledgers: [String: Double]?

    var id: String { ts }
    var date: Date? { MSADateParser.parse(ts) }
}

struct EquityHistory: Codable, Sendable {
    var startingEquity: Double
    var liveSince: String?
    var totalPoints: Int
    var downsampled: Bool
    var ledgerLabels: [String: String]?
    var points: [EquityPoint]

    var liveSinceDate: Date? { MSADateParser.parse(liveSince) }

    enum CodingKeys: String, CodingKey {
        case downsampled, points
        case startingEquity = "starting_equity"
        case liveSince = "live_since"
        case totalPoints = "total_points"
        case ledgerLabels = "ledger_labels"
    }
}

// MARK: - GROK World & Outlook Wire Schemas

struct WorldTopView: Codable, Identifiable, Sendable {
    var slug: String
    var name: String
    var status: String
    var severity: Double
    var roots: [String]

    var id: String { slug }
}

struct ConflictChannelRootView: Codable, Sendable {
    var pressure: Double
    var worsening: Double
    var deltaF: Double
    var capped: Bool
    var asOf: String?

    enum CodingKeys: String, CodingKey {
        case pressure, worsening, capped
        case deltaF = "delta_f"
        case asOf = "as_of"
    }
}

struct ConflictChannelView: Codable, Sendable {
    var enabled: Bool
    var version: String
    var weight: Double
    var cap: Double
    var nObservations: Int
    var evaluatedAt: String
    var roots: [String: ConflictChannelRootView]

    enum CodingKeys: String, CodingKey {
        case enabled, version, weight, cap, roots
        case nObservations = "n_observations"
        case evaluatedAt = "evaluated_at"
    }
}

struct WorldSummaryView: Codable, Sendable {
    var displayOnly: Bool?
    var modelVersion: String
    var source: String?
    var sourceUrl: String?
    var stability: Double
    var nConflicts: Int
    var nWorsening: Int
    var updatedAt: String?
    var health: String
    var stale: Bool
    var version: Int
    var pressure: [String: Double]?
    var top: [WorldTopView]?
    var channel: ConflictChannelView?

    enum CodingKeys: String, CodingKey {
        case source, stability, health, stale, version, pressure, top, channel
        case displayOnly = "display_only"
        case modelVersion = "model_version"
        case sourceUrl = "source_url"
        case nConflicts = "n_conflicts"
        case nWorsening = "n_worsening"
        case updatedAt = "updated_at"
    }
}

struct ConflictAffectedView: Codable, Identifiable, Sendable {
    var root: String
    var name: String
    var weight: Double
    var side: Int
    var regime: String
    var f: Double
    var fTilde: Double
    var fFast: Double
    var fSlow: Double
    var newsShock: Double
    var activeTrading: Bool
    var conflictDf: Double?

    var id: String { root }

    enum CodingKeys: String, CodingKey {
        case root, name, weight, side, regime, f
        case fTilde = "f_tilde"
        case fFast = "f_fast"
        case fSlow = "f_slow"
        case newsShock = "news_shock"
        case activeTrading = "active_trading"
        case conflictDf = "conflict_df"
    }
}

struct ConflictNewsView: Codable, Identifiable, Sendable {
    var date: String
    var title: String
    var bullets: [String]?
    var sourceNames: [String]?
    var sourceUrls: [String]?
    var url: String

    var id: String { "\(date)-\(title)" }

    enum CodingKeys: String, CodingKey {
        case date, title, bullets, url
        case sourceNames = "source_names"
        case sourceUrls = "source_urls"
    }
}

struct ConflictView: Codable, Identifiable, Sendable {
    var slug: String
    var name: String
    var url: String
    var region: String
    var types: [String]
    var usImpact: String
    var status: String
    var overviewSnippet: String
    var dateModified: String?
    var lat: Double?
    var lon: Double?
    var severity: Double
    var stale: Bool
    var latestNews: [ConflictNewsView]?
    var exposure: [String: Double]?
    var affected: [ConflictAffectedView]?
    var worstRegime: String?
    var liveWire: [NewsItemView]?
    var sentimentNote: String?

    var id: String { slug }

    enum CodingKeys: String, CodingKey {
        case slug, name, url, region, types, status, lat, lon, severity, stale, exposure, affected
        case usImpact = "us_impact"
        case overviewSnippet = "overview_snippet"
        case dateModified = "date_modified"
        case latestNews = "latest_news"
        case worstRegime = "worst_regime"
        case liveWire = "live_wire"
        case sentimentNote = "sentiment_note"
    }
}

struct StatusChangeView: Codable, Identifiable, Sendable {
    var availableTs: String
    var slug: String
    var name: String
    var oldStatus: String
    var newStatus: String

    var id: String { "\(availableTs)-\(slug)" }

    enum CodingKeys: String, CodingKey {
        case slug, name
        case availableTs = "available_ts"
        case oldStatus = "old_status"
        case newStatus = "new_status"
    }
}

struct ConflictsResponse: Codable, Sendable {
    var summary: WorldSummaryView
    var conflicts: [ConflictView]
    var statusChanges: [StatusChangeView]?
    var headlines: [String: [NewsItemView]]?
    var nWireItems: Int?

    enum CodingKeys: String, CodingKey {
        case summary, conflicts, headlines
        case statusChanges = "status_changes"
        case nWireItems = "n_wire_items"
    }
}

struct DriverView: Codable, Identifiable, Sendable {
    var key: String
    var label: String
    var value: Double

    var id: String { key }
}

struct OutlookHorizonView: Codable, Identifiable, Sendable {
    var horizon: String
    var days: Int
    var sdPct: Double
    var mid: Double
    var lo68: Double
    var hi68: Double
    var lo95: Double
    var hi95: Double

    var id: String { horizon }

    enum CodingKeys: String, CodingKey {
        case horizon, days, mid, lo68, hi68, lo95, hi95
        case sdPct = "sd_pct"
    }
}

struct ReliabilityBinView: Codable, Sendable {
    var binLo: Double
    var binHi: Double
    var meanPred: Double
    var obsFreq: Double
    var count: Int

    enum CodingKeys: String, CodingKey {
        case count
        case binLo = "bin_lo"
        case binHi = "bin_hi"
        case meanPred = "mean_pred"
        case obsFreq = "obs_freq"
    }
}

struct CalibrationView: Codable, Sendable {
    var status: String
    var method: String
    var probabilityTrusted: Bool
    var stripped: Bool
    var stripReason: String
    var nScored: Int
    var rawBrier: Double?
    var calibratedBrier: Double?
    var bssVsCoin: Double?
    var bssVsClimatology: Double?
    var ece: Double?
    var volScale: Double
    var reliabilityBins: [ReliabilityBinView]?

    enum CodingKeys: String, CodingKey {
        case status, method, stripped, ece
        case probabilityTrusted = "probability_trusted"
        case stripReason = "strip_reason"
        case nScored = "n_scored"
        case rawBrier = "raw_brier"
        case calibratedBrier = "calibrated_brier"
        case bssVsCoin = "bss_vs_coin"
        case bssVsClimatology = "bss_vs_climatology"
        case volScale = "vol_scale"
        case reliabilityBins = "reliability_bins"
    }
}

struct OutlookView: Codable, Sendable {
    var displayOnly: Bool?
    var root: String
    var modelVersion: String
    var madeTs: String?
    var price: Double
    var volAnnPct: Double
    var baseVolAnnPct: Double
    var volScale: Double?
    var ivStandin: Bool
    var conflictPressure: Double
    var volDrivers: [DriverView]?
    var lean: Double
    var pUp: Double
    var pUpRaw: Double?
    var pUpCalibrated: Double?
    var directionDrivers: [DriverView]?
    var horizons: [OutlookHorizonView]
    var calibration: CalibrationView?

    enum CodingKeys: String, CodingKey {
        case root, price, lean, horizons, calibration
        case displayOnly = "display_only"
        case modelVersion = "model_version"
        case madeTs = "made_ts"
        case volAnnPct = "vol_ann_pct"
        case baseVolAnnPct = "base_vol_ann_pct"
        case volScale = "vol_scale"
        case ivStandin = "iv_standin"
        case conflictPressure = "conflict_pressure"
        case volDrivers = "vol_drivers"
        case pUp = "p_up"
        case pUpRaw = "p_up_raw"
        case pUpCalibrated = "p_up_calibrated"
        case directionDrivers = "direction_drivers"
    }
}

// MARK: - Top-Level Snapshot & WebSocket Envelopes

struct StateSnapshot: Codable, Sendable {
    var engine: EngineView
    var commodities: [String: CommoditySnapshot]
    var breaker: BreakerView
    var portfolio: PortfolioView
    var hypotheses: [HypothesisView]
    var news: [NewsItemView]?
    var clusters: [ClusterView]?
    var lastBar: BarPoint?
    var world: WorldSummaryView?
    var outlook: OutlookView?

    enum CodingKeys: String, CodingKey {
        case engine, commodities, breaker, portfolio, hypotheses, news, clusters, world, outlook
        case lastBar = "last_bar"
    }
}

struct WSMessageEnvelope: Codable, Sendable {
    var type: String
    var state: StateSnapshot?
    var bars: [String: BarPoint]?
    var ticks: [String: TickPoint]?
    var events: [EventView]?
    var trades: [TradeView]?
    var fills: [FillView]?
}

// MARK: - Stage 1 Pilot Limits & 20-Session IBKR Paper Burn-In

struct PilotStageLimitsView: Codable, Sendable {
    var stage: Int
    var name: String
    var maxEffectiveEquityUsd: Double?
    var maxContractsPerRoot: Int?
    var maxTotalOpenContracts: Int?
    var allowedRoots: [String]?
    var maxGrossLeverage: Double
    var maxDailyLossStop: Double
    var maxHwmLockDd: Double
    var allowLiveOrders: Bool
    var purpose: String?

    enum CodingKeys: String, CodingKey {
        case stage, name, purpose
        case maxEffectiveEquityUsd = "max_effective_equity_usd"
        case maxContractsPerRoot = "max_contracts_per_root"
        case maxTotalOpenContracts = "max_total_open_contracts"
        case allowedRoots = "allowed_roots"
        case maxGrossLeverage = "max_gross_leverage"
        case maxDailyLossStop = "max_daily_loss_stop"
        case maxHwmLockDd = "max_hwm_lock_dd"
        case allowLiveOrders = "allow_live_orders"
    }
}

struct BurnInStatusView: Codable, Sendable {
    var status: String
    var runId: String?
    var sandbox: String?
    var stagePurpose: String?
    var thresholdsDigest: String?
    var sessionsPassed: Int?
    var sessionsExcused: Int?
    var sessionsCredited: Int?
    var sessionsTarget: Int?
    var killDrillsPassed: Int?
    var killDrillsRequired: Int?
    var halts: Int?
    var maxHalts: Int?
    var pendingRootCause: Bool?
    var exitCriteriaMet: Bool?
    var pilotStage: Int?
    var pilotName: String?
    var pilotPurpose: String?

    enum CodingKeys: String, CodingKey {
        case status, sandbox, halts
        case runId = "run_id"
        case stagePurpose = "stage_purpose"
        case thresholdsDigest = "thresholds_digest"
        case sessionsPassed = "sessions_passed"
        case sessionsExcused = "sessions_excused"
        case sessionsCredited = "sessions_credited"
        case sessionsTarget = "sessions_target"
        case killDrillsPassed = "kill_drills_passed"
        case killDrillsRequired = "kill_drills_required"
        case maxHalts = "max_halts"
        case pendingRootCause = "pending_root_cause"
        case exitCriteriaMet = "exit_criteria_met"
        case pilotStage = "pilot_stage"
        case pilotName = "pilot_name"
        case pilotPurpose = "pilot_purpose"
    }
}

struct PilotStatusView: Codable, Sendable {
    var executionAdapter: String
    var isLive: Bool
    var requestedStage: Int
    var stagePurpose: String?
    var activeLimits: PilotStageLimitsView
    var hasUncertainOrders: Bool?
    var securityFindings: [String]?
    var burnin: BurnInStatusView?

    enum CodingKeys: String, CodingKey {
        case burnin
        case executionAdapter = "execution_adapter"
        case isLive = "is_live"
        case requestedStage = "requested_stage"
        case stagePurpose = "stage_purpose"
        case activeLimits = "active_limits"
        case hasUncertainOrders = "has_uncertain_orders"
        case securityFindings = "security_findings"
    }
}

struct BurnInPreMarketResponse: Codable, Sendable {
    var ok: Bool
    var sessionDate: String
    var realtimeDetail: String?
    var fails: [String]

    enum CodingKeys: String, CodingKey {
        case ok, fails
        case sessionDate = "session_date"
        case realtimeDetail = "realtime_detail"
    }
}

struct BurnInReportResponse: Codable, Sendable {
    var sha256: String
    var signatureMode: String
    var summary: BurnInStatusView

    enum CodingKeys: String, CodingKey {
        case sha256, summary
        case signatureMode = "signature_mode"
    }
}
