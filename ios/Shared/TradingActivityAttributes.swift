import ActivityKit
import Foundation

// MARK: - Live Activity Contract (Enhancement #1)

struct TradingActivityAttributes: ActivityAttributes {
    public struct ContentState: Codable, Hashable, Sendable {
        var equity: Double
        var netPnl: Double
        var returnPct: Double
        var selectedRoot: String
        var selectedPrice: Double
        var regime: String
        var breakerState: String
        var openPositions: Int
        var activeRootsCount: Int
        var engineStatus: String
        var updatedAt: Date
    }

    var serverName: String
    var specVersion: String
}

// MARK: - Shared Widget Snapshot Contract (Enhancement #2)

struct WidgetMarketItem: Codable, Hashable, Sendable {
    var root: String
    var price: Double
    var changePct: Double
    var active: Bool
    var regime: String
}

struct WidgetBotItem: Codable, Hashable, Sendable {
    var name: String
    var state: String
    var pnlText: String
}

struct SharedWidgetPayload: Codable, Sendable {
    var serverLabel: String
    var consoleURL: String
    var fleetURL: String?
    var equity: Double
    var netPnl: Double
    var returnPct: Double
    var regime: String
    var breakerState: String
    var openPositions: Int
    var activeRootsCount: Int
    var markets: [WidgetMarketItem]
    var bots: [WidgetBotItem]
    var sparkline: [Double]
    var updatedAt: Date

    static let defaultsKey = "msa.ios.widgetPayload.v1"

    static let sample = SharedWidgetPayload(
        serverLabel: "GX10",
        consoleURL: "http://100.67.13.78:8091",
        fleetURL: "http://100.67.13.78:8090",
        equity: 250_760.02,
        netPnl: 760.02,
        returnPct: 0.30,
        regime: "calm",
        breakerState: "normal",
        openPositions: 0,
        activeRootsCount: 2,
        markets: [
            WidgetMarketItem(root: "CL", price: 84.34, changePct: -0.35, active: true, regime: "panic"),
            WidgetMarketItem(root: "GC", price: 3852.60, changePct: -0.10, active: true, regime: "panic"),
            WidgetMarketItem(root: "SI", price: 47.19, changePct: -0.28, active: false, regime: "panic"),
        ],
        bots: [
            WidgetBotItem(name: "global-demise", state: "RUNNING", pnlText: "+$760"),
            WidgetBotItem(name: "stonk", state: "RUNNING", pnlText: "$0"),
            WidgetBotItem(name: "pumpfun", state: "STALE", pnlText: "0 SOL"),
        ],
        sparkline: [250_020, 250_180, 250_310, 250_490, 250_610, 250_717, 250_760],
        updatedAt: Date()
    )
}
