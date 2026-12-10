import Foundation

// MARK: - Pump.fun :8092 Analytics Models (Enhancement #8)

struct PumpTopToken: Codable, Identifiable, Sendable {
    var mint: String
    var short: String
    var label: String?
    var volume: Double

    var id: String { mint }
}

struct PumpRecentToken: Codable, Identifiable, Sendable {
    var name: String?
    var symbol: String?
    var mint: String
    var ts: Double?

    var id: String { "\(mint)-\(ts ?? 0)" }
}

struct PumpStatsResponse: Codable, Sendable {
    var uptime: Int
    var serverTime: Double?
    var creates: Int
    var trades: Int
    var buys: Int
    var sells: Int
    var volume: Double
    var avgTradeSol: Double?
    var buyRatio: Double
    var uniqueTraders: Int
    var tokensTracked: Int
    var createsPerMin: Double
    var buysPerMin: Double
    var sellsPerMin: Double
    var volumePerMin: Double
    var topTokens: [PumpTopToken]?
    var recentTokens: [PumpRecentToken]?
}

struct PumpTradeItem: Codable, Identifiable, Sendable {
    var ts: Double
    var mode: String?
    var bot: String
    var mint: String?
    var symbol: String?
    var reason: String
    var pnl: Double
    var pnlPct: Double?
    var sizeSol: Double?
    var fee: Double?
    var heldSec: Double?

    var id: String { "\(ts)-\(bot)-\(mint ?? symbol ?? "")" }
}

struct PumpTradesResponse: Codable, Sendable {
    var total: Int
    var stored: Int?
    var limit: Int?
    var trades: [PumpTradeItem]
    var report: [String: JSONValue]?
}

// MARK: - MSA-Sentinel Supervisor Models (Enhancement #8)

struct SentinelStatusResponse: Codable, Sendable {
    var pid: Int?
    var running: Bool
    var db: String?
    var counts: [String: Int]?
    var lastObservation: [String: JSONValue]?
    var lastAnalysis: JSONValue?
    var hypotheses: [String: String]?
    var recentInterrupts: [[String: JSONValue]]?
    var cusumAlarms: [[String: JSONValue]]?

    enum CodingKeys: String, CodingKey {
        case pid, running, db, counts, hypotheses
        case lastObservation = "last_observation"
        case lastAnalysis = "last_analysis"
        case recentInterrupts = "recent_interrupts"
        case cusumAlarms = "cusum_alarms"
    }
}

struct AlertTestResponse: Codable, Sendable {
    var ok: Bool
    var channelsAttempted: Int
    var note: String

    enum CodingKeys: String, CodingKey {
        case ok, note
        case channelsAttempted = "channels_attempted"
    }
}

struct AlertDeviceRegisterResponse: Codable, Sendable {
    var ok: Bool
    var registeredDevices: Int

    enum CodingKeys: String, CodingKey {
        case ok
        case registeredDevices = "registered_devices"
    }
}
