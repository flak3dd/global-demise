import Foundation

struct ServerPreset: Identifiable, Codable, Hashable, Sendable {
    let id: String
    var name: String
    var subtitle: String
    var consoleBaseURL: String
    var fleetBaseURL: String?

    static let gx10Tailscale = ServerPreset(
        id: "gx10-tailscale",
        name: "GX10 Tailscale",
        subtitle: "100.67.13.78 · Console :8091 + Fleet :8090",
        consoleBaseURL: "http://100.67.13.78:8091",
        fleetBaseURL: "http://100.67.13.78:8090"
    )

    static let gx10MagicDNS = ServerPreset(
        id: "gx10-magicdns",
        name: "GX10 MagicDNS",
        subtitle: "gx10.ayu-sidewinder.ts.net · :8091 + :8090",
        consoleBaseURL: "http://gx10.ayu-sidewinder.ts.net:8091",
        fleetBaseURL: "http://gx10.ayu-sidewinder.ts.net:8090"
    )

    static let localhost = ServerPreset(
        id: "localhost",
        name: "Local Mac (:8000)",
        subtitle: "127.0.0.1:8000 + GX10 Fleet :8090",
        consoleBaseURL: "http://127.0.0.1:8000",
        fleetBaseURL: "http://100.67.13.78:8090"
    )

    static let builtIn: [ServerPreset] = [
        .gx10Tailscale,
        .gx10MagicDNS,
        .localhost,
    ]

    var normalizedConsoleURL: URL? {
        Self.normalizeBaseURL(consoleBaseURL)
    }

    var normalizedFleetURL: URL? {
        guard let raw = fleetBaseURL?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return nil
        }
        return Self.normalizeBaseURL(raw)
    }

    var normalizedPumpAnalyticsURL: URL? {
        guard let fleet = normalizedFleetURL,
              var comps = URLComponents(url: fleet, resolvingAgainstBaseURL: false) else {
            return nil
        }
        comps.port = 8092
        comps.path = ""
        return comps.url
    }

    var keychainAccount: String {
        normalizedConsoleURL?.host?.lowercased() ?? "default"
    }

    var shortBadgeLabel: String {
        switch id {
        case "gx10-tailscale": return "GX10"
        case "gx10-magicdns": return "GX10 DNS"
        case "localhost": return "LOCAL"
        default:
            return normalizedConsoleURL?.host ?? "CUSTOM"
        }
    }

    func webSocketURL(token: String) -> URL? {
        guard let base = normalizedConsoleURL,
              var comps = URLComponents(url: base, resolvingAgainstBaseURL: false) else {
            return nil
        }
        comps.scheme = (comps.scheme?.lowercased() == "https") ? "wss" : "ws"
        let trimmedPath = comps.path.hasSuffix("/") ? String(comps.path.dropLast()) : comps.path
        comps.path = trimmedPath + "/ws"
        let cleanToken = token.trimmingCharacters(in: .whitespacesAndNewlines)
        if !cleanToken.isEmpty {
            comps.queryItems = [URLQueryItem(name: "token", value: cleanToken)]
        } else {
            comps.queryItems = nil
        }
        return comps.url
    }

    static func normalizeBaseURL(_ raw: String) -> URL? {
        var trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        if !trimmed.contains("://") {
            trimmed = "http://" + trimmed
        }
        while trimmed.hasSuffix("/") {
            trimmed.removeLast()
        }
        return URL(string: trimmed)
    }
}
