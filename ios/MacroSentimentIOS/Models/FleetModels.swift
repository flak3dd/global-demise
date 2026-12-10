import Foundation

/// Response from GX10 Trading Bots Stack Dashboard (`GET http://100.67.13.78:8090/api/results`).
struct FleetResponse: Codable, Sendable {
    let generated: Double
    let count: Int
    let bots: [FleetBot]

    var generatedDate: Date {
        Date(timeIntervalSince1970: generated)
    }
}

struct FleetBot: Codable, Identifiable, Hashable, Sendable {
    let bot: String
    let state: String
    let pnl: Double?
    let currency: String?
    let equity: Double?
    let positions: Int?
    let lastAction: String?
    let lastError: String?
    let heartbeatAgeS: Int?
    let startedAt: Double?
    let details: [String: JSONValue]?

    var id: String { bot }

    enum CodingKeys: String, CodingKey {
        case bot
        case state
        case pnl
        case currency
        case equity
        case positions
        case lastAction = "last_action"
        case lastError = "last_error"
        case heartbeatAgeS = "heartbeat_age_s"
        case startedAt = "started_at"
        case details
    }

    var startedDate: Date? {
        guard let startedAt, startedAt > 0 else { return nil }
        return Date(timeIntervalSince1970: startedAt)
    }

    var uiPortHint: Int? {
        switch bot {
        case "global-demise": return 8091
        case "pumpfunbots-reverse": return 8092
        default: return nil
        }
    }
}

/// Maps raw GX10 `details` snake_case keys / JSON values to operator-friendly labels.
enum FleetDetailFormatter {
    static let knownLabels: [String: String] = [
        "active_bots_24h": "Active bots (24h)",
        "bars": "Bars processed",
        "breaker": "Circuit breaker",
        "cash": "Cash",
        "data_fault": "Data fault",
        "equity": "Equity",
        "feed": "Data feed",
        "kill_switch": "Kill switch",
        "last_trade": "Last trade",
        "loss_streak": "Loss streak",
        "mode": "Mode",
        "pnl_24h_sol": "P&L 24h (SOL)",
        "pnl_24h": "P&L (24h)",
        "positions": "Open positions",
        "profile": "Strategy profile",
        "roots": "Markets",
        "trades_24h": "Trades (24h)",
        "trades_total": "Trades (total)",
        "uptime": "Uptime",
    ]

    private static let acronyms: [String: String] = [
        "pnl": "P&L", "sol": "SOL", "usd": "USD", "api": "API", "id": "ID",
        "ws": "WS", "pid": "PID", "db": "DB", "atr": "ATR", "24h": "(24h)", "1h": "(1h)",
    ]

    static func label(for key: String) -> String {
        if let known = knownLabels[key] { return known }
        let words = key.split(whereSeparator: { $0 == "_" || $0 == "-" }).map(String.init)
        guard !words.isEmpty else { return key }
        let mapped = words.enumerated().map { idx, w -> String in
            if let a = acronyms[w.lowercased()] { return a }
            return idx == 0 ? w.prefix(1).uppercased() + w.dropFirst() : w.lowercased()
        }
        return mapped.joined(separator: " ")
    }

    static func value(_ v: JSONValue?, key: String = "") -> String {
        guard let v else { return "—" }
        switch v {
        case .array(let a):
            if a.isEmpty { return "none" }
            return a.map { value($0) }.joined(separator: ", ")
        case .bool(let b):
            switch key {
            case "kill_switch": return b ? "ENGAGED" : "off"
            case "data_fault": return b ? "FAULT" : "none"
            default: return b ? "yes" : "no"
            }
        case .object(let o):
            if o.isEmpty { return "none" }
            return o.keys.sorted().prefix(3).map { "\(label(for: $0)): \(value(o[$0], key: $0))" }.joined(separator: ", ")
        case .string(let s):
            return s.isEmpty ? "—" : s
        default:
            return v.displayString
        }
    }
}
