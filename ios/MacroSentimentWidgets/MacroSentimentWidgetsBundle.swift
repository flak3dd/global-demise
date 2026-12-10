import ActivityKit
import Charts
import SwiftUI
import WidgetKit

// MARK: - Widget Palette Helpers

private enum WPalette {
    static let bg = Color(red: 0.027, green: 0.035, blue: 0.051)
    static let panel = Color(red: 0.059, green: 0.075, blue: 0.106)
    static let hair = Color(red: 0.118, green: 0.149, blue: 0.204)
    static let text = Color(red: 0.929, green: 0.941, blue: 0.961)
    static let muted = Color(red: 0.518, green: 0.565, blue: 0.639)
    static let calm = Color(red: 0.176, green: 0.831, blue: 0.749)
    static let anxiety = Color(red: 0.961, green: 0.620, blue: 0.043)
    static let panic = Color(red: 0.957, green: 0.247, blue: 0.369)
    static let euphoria = Color(red: 0.753, green: 0.518, blue: 0.988)

    static func regime(_ s: String) -> Color {
        switch s.lowercased() {
        case "panic": return panic
        case "anxiety": return anxiety
        case "euphoria": return euphoria
        default: return calm
        }
    }

    static func usd(_ val: Double) -> String {
        let nf = NumberFormatter()
        nf.numberStyle = .currency
        nf.currencySymbol = "$"
        nf.maximumFractionDigits = 0
        return nf.string(from: NSNumber(value: val)) ?? String(format: "$%.0f", val)
    }

    static func signedUSD(_ val: Double) -> String {
        let s = usd(abs(val))
        return val >= 0 ? "+\(s)" : "-\(s)"
    }
}

// MARK: - Home Screen & StandBy Timeline Provider (Enhancement #2)

struct MSATimelineEntry: TimelineEntry {
    let date: Date
    let payload: SharedWidgetPayload
}

struct MSATimelineProvider: TimelineProvider {
    func placeholder(in context: Context) -> MSATimelineEntry {
        MSATimelineEntry(date: Date(), payload: .sample)
    }

    func getSnapshot(in context: Context, completion: @escaping (MSATimelineEntry) -> Void) {
        if context.isPreview {
            completion(MSATimelineEntry(date: Date(), payload: .sample))
            return
        }
        Task {
            let live = await Self.fetchLivePayload() ?? .sample
            completion(MSATimelineEntry(date: Date(), payload: live))
        }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<MSATimelineEntry>) -> Void) {
        Task {
            let payload = await Self.fetchLivePayload() ?? .sample
            let now = Date()
            let nextRefresh = Calendar.current.date(byAdding: .minute, value: 5, to: now) ?? now.addingTimeInterval(300)
            let timeline = Timeline(entries: [MSATimelineEntry(date: now, payload: payload)], policy: .after(nextRefresh))
            completion(timeline)
        }
    }

    /// Fetches unauthenticated `/api/state` (:8091) and `/api/results` (:8090) over Tailscale/LAN.
    private static func fetchLivePayload() async -> SharedWidgetPayload? {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 5
        let session = URLSession(configuration: cfg)

        let consoleBase = "http://100.67.13.78:8091"
        let fleetBase = "http://100.67.13.78:8090"

        guard let stateURL = URL(string: "\(consoleBase)/api/state"),
              let (data, resp) = try? await session.data(from: stateURL),
              (resp as? HTTPURLResponse)?.statusCode == 200,
              let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let pf = root["portfolio"] as? [String: Any],
              let eng = root["engine"] as? [String: Any],
              let br = root["breaker"] as? [String: Any],
              let comms = root["commodities"] as? [String: [String: Any]] else {
            return nil
        }

        let equity = pf["equity"] as? Double ?? 250_000
        let startEq = pf["starting_equity"] as? Double ?? 250_000
        let netPnl = equity - startEq
        let retPct = startEq > 0 ? (netPnl / startEq) * 100.0 : 0
        let positions = (pf["positions"] as? [[String: Any]])?.count ?? 0
        let activeRoots = (eng["active_roots"] as? [String])?.count ?? 0
        let selectedRoot = eng["selected_root"] as? String ?? "CL"
        let selRegime = ((comms[selectedRoot]?["regime"] as? [String: Any])?["state"] as? String) ?? "calm"
        let breakerState = br["state"] as? String ?? "normal"

        var marketItems: [WidgetMarketItem] = []
        for code in ["CL", "GC", "SI", "NG"] {
            if let c = comms[code] {
                let px = (c["close"] as? Double) ?? (c["f1"] as? Double) ?? 0
                let chg = (c["change_pct"] as? Double) ?? 0
                let act = (c["active_trading"] as? Bool) ?? false
                let reg = ((c["regime"] as? [String: Any])?["state"] as? String) ?? "calm"
                marketItems.append(WidgetMarketItem(root: code, price: px, changePct: chg, active: act, regime: reg))
            }
        }

        var botItems: [WidgetBotItem] = []
        if let fleetURL = URL(string: "\(fleetBase)/api/results"),
           let (fData, fResp) = try? await session.data(from: fleetURL),
           (fResp as? HTTPURLResponse)?.statusCode == 200,
           let fObj = try? JSONSerialization.jsonObject(with: fData) as? [String: Any],
           let bots = fObj["bots"] as? [[String: Any]] {
            for b in bots.prefix(3) {
                let name = b["bot"] as? String ?? "bot"
                let st = b["state"] as? String ?? "UNKNOWN"
                let pnl = b["pnl"] as? Double ?? 0
                let cur = b["currency"] as? String ?? "USD"
                let pText = cur == "USD" ? WPalette.signedUSD(pnl) : String(format: "%+.1f %@", pnl, cur)
                botItems.append(WidgetBotItem(name: name, state: st, pnlText: pText))
            }
        }

        return SharedWidgetPayload(
            serverLabel: "GX10",
            consoleURL: consoleBase,
            fleetURL: fleetBase,
            equity: equity,
            netPnl: netPnl,
            returnPct: retPct,
            regime: selRegime,
            breakerState: breakerState,
            openPositions: positions,
            activeRootsCount: activeRoots,
            markets: marketItems,
            bots: botItems,
            sparkline: [startEq, startEq + netPnl * 0.35, startEq + netPnl * 0.65, equity],
            updatedAt: Date()
        )
    }
}

struct PortfolioHomeWidgetView: View {
    @Environment(\.widgetFamily) private var family
    let entry: MSATimelineEntry

    var body: some View {
        let p = entry.payload
        switch family {
        case .accessoryRectangular:
            VStack(alignment: .leading, spacing: 2) {
                HStack {
                    Text("MSA α · \(p.serverLabel)")
                        .font(.system(size: 11, weight: .bold, design: .monospaced))
                    Spacer()
                    Text(p.regime.uppercased())
                        .font(.system(size: 10, weight: .bold, design: .monospaced))
                }
                Text("\(WPalette.usd(p.equity)) (\(WPalette.signedUSD(p.netPnl)))")
                    .font(.system(size: 12, weight: .semibold, design: .monospaced))
                Text("\(p.activeRootsCount) active · \(p.openPositions) open · CB \(p.breakerState)")
                    .font(.system(size: 10))
                    .foregroundStyle(.secondary)
            }
        case .systemMedium:
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 5) {
                        Circle().fill(WPalette.calm).frame(width: 6, height: 6)
                        Text("MSA α · \(p.serverLabel)")
                            .font(.system(size: 10, weight: .bold, design: .monospaced))
                            .foregroundStyle(WPalette.muted)
                    }
                    Text(WPalette.usd(p.equity))
                        .font(.system(size: 20, weight: .bold, design: .monospaced))
                        .foregroundStyle(WPalette.text)
                    Text("\(WPalette.signedUSD(p.netPnl)) (\(String(format: "%+.2f%%", p.returnPct)))")
                        .font(.system(size: 11, weight: .semibold, design: .monospaced))
                        .foregroundStyle(p.netPnl >= 0 ? WPalette.calm : WPalette.panic)
                    Spacer(minLength: 2)
                    HStack(spacing: 6) {
                        Text(p.regime.uppercased())
                            .font(.system(size: 9.5, weight: .bold, design: .monospaced))
                            .foregroundStyle(WPalette.regime(p.regime))
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(WPalette.regime(p.regime).opacity(0.16))
                            .clipShape(Capsule())
                        Text("\(p.activeRootsCount)/8 ON")
                            .font(.system(size: 9.5, weight: .semibold, design: .monospaced))
                            .foregroundStyle(WPalette.muted)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)

                VStack(alignment: .leading, spacing: 5) {
                    Text("GX10 FLEET & MARKETS")
                        .font(.system(size: 9, weight: .bold))
                        .foregroundStyle(WPalette.muted)
                    ForEach(p.markets.prefix(2), id: \.root) { m in
                        HStack {
                            Circle().fill(m.active ? WPalette.calm : WPalette.muted).frame(width: 5, height: 5)
                            Text(m.root)
                                .font(.system(size: 11, weight: .bold, design: .monospaced))
                                .foregroundStyle(WPalette.text)
                            Spacer()
                            Text(String(format: "%.2f", m.price))
                                .font(.system(size: 11, design: .monospaced))
                                .foregroundStyle(WPalette.text)
                        }
                    }
                    Divider().overlay(WPalette.hair)
                    ForEach(p.bots.prefix(2), id: \.name) { b in
                        HStack {
                            Text(b.name.prefix(10))
                                .font(.system(size: 10, design: .monospaced))
                                .foregroundStyle(WPalette.muted)
                            Spacer()
                            Text(b.state)
                                .font(.system(size: 9.5, weight: .bold, design: .monospaced))
                                .foregroundStyle(b.state == "RUNNING" ? WPalette.calm : WPalette.anxiety)
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        default:
            VStack(alignment: .leading, spacing: 5) {
                HStack {
                    Text("MSA α")
                        .font(.system(size: 11, weight: .bold, design: .monospaced))
                        .foregroundStyle(WPalette.calm)
                    Spacer()
                    Text(p.regime.uppercased())
                        .font(.system(size: 9, weight: .bold, design: .monospaced))
                        .foregroundStyle(WPalette.regime(p.regime))
                }
                Spacer(minLength: 0)
                Text(WPalette.usd(p.equity))
                    .font(.system(size: 18, weight: .bold, design: .monospaced))
                    .foregroundStyle(WPalette.text)
                    .minimumScaleFactor(0.75)
                Text("\(WPalette.signedUSD(p.netPnl)) (\(String(format: "%+.2f%%", p.returnPct)))")
                    .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                    .foregroundStyle(p.netPnl >= 0 ? WPalette.calm : WPalette.panic)
                Text("\(p.activeRootsCount)/8 Trading · \(p.openPositions) Open")
                    .font(.system(size: 9.5, design: .monospaced))
                    .foregroundStyle(WPalette.muted)
            }
        }
    }
}

struct PortfolioHomeWidget: Widget {
    let kind = "PortfolioHomeWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: MSATimelineProvider()) { entry in
            PortfolioHomeWidgetView(entry: entry)
                .containerBackground(WPalette.bg, for: .widget)
        }
        .configurationDisplayName("MacroSentiment α")
        .description("Live paper equity, commodity prices, and GX10 Tailscale bot health.")
        .supportedFamilies([.systemSmall, .systemMedium, .accessoryRectangular])
    }
}

// MARK: - Dynamic Island & Lock Screen Live Activity (Enhancement #1)

struct MacroSentimentLiveActivityWidget: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: TradingActivityAttributes.self) { context in
            // Lock Screen / Notification Center Banner
            let s = context.state
            VStack(spacing: 8) {
                HStack {
                    HStack(spacing: 6) {
                        Circle()
                            .fill(s.engineStatus == "running" ? WPalette.calm : WPalette.anxiety)
                            .frame(width: 7, height: 7)
                        Text("MacroSentiment α · \(context.attributes.serverName)")
                            .font(.system(size: 12, weight: .bold, design: .monospaced))
                            .foregroundStyle(WPalette.text)
                    }
                    Spacer()
                    Text(s.regime.uppercased())
                        .font(.system(size: 10, weight: .bold, design: .monospaced))
                        .foregroundStyle(WPalette.regime(s.regime))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(WPalette.regime(s.regime).opacity(0.18))
                        .clipShape(Capsule())
                }

                HStack(alignment: .firstTextBaseline) {
                    Text(WPalette.usd(s.equity))
                        .font(.system(size: 22, weight: .bold, design: .monospaced))
                        .foregroundStyle(WPalette.text)
                    Text("\(WPalette.signedUSD(s.netPnl)) (\(String(format: "%+.2f%%", s.returnPct)))")
                        .font(.system(size: 12, weight: .semibold, design: .monospaced))
                        .foregroundStyle(s.netPnl >= 0 ? WPalette.calm : WPalette.panic)
                    Spacer()
                    Text("\(s.selectedRoot) \(String(format: "%.2f", s.selectedPrice))")
                        .font(.system(size: 12, weight: .semibold, design: .monospaced))
                        .foregroundStyle(WPalette.text)
                }

                HStack {
                    Text("\(s.activeRootsCount)/8 Markets Trading · \(s.openPositions) Open · Breaker: \(s.breakerState.uppercased())")
                        .font(.system(size: 10.5, design: .monospaced))
                        .foregroundStyle(WPalette.muted)
                    Spacer()
                }
            }
            .padding(14)
            .activityBackgroundTint(WPalette.bg)
            .activitySystemActionForegroundColor(WPalette.calm)
        } dynamicIsland: { context in
            let s = context.state
            return DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("MSA α · \(context.attributes.serverName)")
                            .font(.system(size: 10, weight: .bold, design: .monospaced))
                            .foregroundStyle(WPalette.muted)
                        Text(WPalette.usd(s.equity))
                            .font(.system(size: 16, weight: .bold, design: .monospaced))
                            .foregroundStyle(WPalette.text)
                    }
                }
                DynamicIslandExpandedRegion(.trailing) {
                    VStack(alignment: .trailing, spacing: 2) {
                        Text(s.regime.uppercased())
                            .font(.system(size: 10, weight: .bold, design: .monospaced))
                            .foregroundStyle(WPalette.regime(s.regime))
                        Text(WPalette.signedUSD(s.netPnl))
                            .font(.system(size: 15, weight: .bold, design: .monospaced))
                            .foregroundStyle(s.netPnl >= 0 ? WPalette.calm : WPalette.panic)
                    }
                }
                DynamicIslandExpandedRegion(.bottom) {
                    HStack {
                        Text("\(s.selectedRoot) \(String(format: "%.2f", s.selectedPrice))")
                        Spacer()
                        Text("\(s.activeRootsCount)/8 ON · \(s.openPositions) Open · CB \(s.breakerState.uppercased())")
                    }
                    .font(.system(size: 11, weight: .medium, design: .monospaced))
                    .foregroundStyle(WPalette.muted)
                }
            } compactLeading: {
                HStack(spacing: 4) {
                    Circle().fill(WPalette.regime(s.regime)).frame(width: 6, height: 6)
                    Text("α \(s.selectedRoot)")
                        .font(.system(size: 11.5, weight: .bold, design: .monospaced))
                        .foregroundStyle(WPalette.text)
                }
            } compactTrailing: {
                Text(WPalette.signedUSD(s.netPnl))
                    .font(.system(size: 11.5, weight: .bold, design: .monospaced))
                    .foregroundStyle(s.netPnl >= 0 ? WPalette.calm : WPalette.panic)
            } minimal: {
                Text("α")
                    .font(.system(size: 13, weight: .bold, design: .monospaced))
                    .foregroundStyle(WPalette.calm)
            }
        }
    }
}

@main
struct MacroSentimentWidgetsBundle: WidgetBundle {
    var body: some Widget {
        PortfolioHomeWidget()
        MacroSentimentLiveActivityWidget()
    }
}
