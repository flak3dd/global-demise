import MapKit
import SwiftUI

private enum FleetWorldMode: String, CaseIterable, Identifiable {
    case fleet = "GX10"
    case pump = "Pump :8092"
    case sentinel = "Sentinel"
    case world = "World Map"

    var id: String { rawValue }
}

struct WorldFleetTabView: View {
    @ObservedObject var store: ConsoleStore
    @State private var section: FleetWorldMode = {
        switch ProcessInfo.processInfo.environment["MSA_INITIAL_WORLD_SUB"] {
        case "pump": return .pump
        case "sentinel": return .sentinel
        case "world": return .world
        default: return .fleet
        }
    }()
    @State private var selectedConflict: ConflictView?
    @State private var cameraPosition: MapCameraPosition = .region(
        MKCoordinateRegion(
            center: CLLocationCoordinate2D(latitude: 24.0, longitude: 26.0),
            span: MKCoordinateSpan(latitudeDelta: 95.0, longitudeDelta: 135.0)
        )
    )

    var body: some View {
        MSATabScroll {
            ConnectionStatusHeader(store: store)
            AuthGateBanner(store: store)

            Picker("Fleet & World", selection: $section) {
                ForEach(FleetWorldMode.allCases) { m in
                    Text(m.rawValue).tag(m)
                }
            }
            .pickerStyle(.segmented)

            switch section {
            case .fleet:
                gx10FleetSection
            case .pump:
                pumpFunAnalyticsSection
            case .sentinel:
                sentinelSupervisorSection
            case .world:
                grokWorldMapAndWiresSection
            }
        }
        .refreshable {
            await store.refreshManual()
        }
        .onChange(of: section) { _, next in
            if next == .pump {
                Task { await store.refreshPumpOnce() }
            } else if next == .sentinel {
                Task { await store.refreshSentinelOnce() }
            }
        }
        .sheet(item: $selectedConflict) { cf in
            ConflictDetailSheet(conflict: cf)
        }
    }

    // MARK: - 1. GX10 Multi-Bot Fleet (:8090)

    @ViewBuilder
    private var gx10FleetSection: some View {
        SurfaceCard(padding: 14, accentEdge: MSATheme.info) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("GX10 TAILSCALE TRADING STACK")
                        .font(.system(size: 10.5, weight: .bold))
                        .tracking(0.6)
                        .foregroundStyle(MSATheme.muted)
                    Text(store.preset.fleetBaseURL ?? "No Fleet URL Configured")
                        .font(MSATheme.mono(11.5))
                        .foregroundStyle(MSATheme.text2)
                }
                Spacer()
                if let fleet = store.fleet {
                    Text("\(fleet.count) BOTS")
                        .font(MSATheme.mono(10.5, weight: .bold))
                        .foregroundStyle(MSATheme.calm)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(MSATheme.calm.opacity(0.14))
                        .clipShape(Capsule())
                }
            }

            if let err = store.fleetError, store.fleet == nil {
                Text("Fleet endpoint unreachable: \(err)")
                    .font(.system(size: 12))
                    .foregroundStyle(MSATheme.negative)
            }
        }

        if let bots = store.fleet?.bots, !bots.isEmpty {
            ForEach(bots) { bot in
                fleetBotCard(bot)
            }
        } else if store.fleetError == nil {
            SurfaceCard(padding: 20) {
                HStack(spacing: 10) {
                    ProgressView().tint(MSATheme.calm)
                    Text("Polling GX10 Fleet (:8090/api/results)…")
                        .font(MSATheme.mono(11.5))
                        .foregroundStyle(MSATheme.muted)
                }
            }
        }
    }

    private func fleetBotCard(_ bot: FleetBot) -> some View {
        let stateUpper = bot.state.uppercased()
        let stateColor: Color = {
            switch stateUpper {
            case "RUNNING": return MSATheme.calm
            case "STALE", "STOPPED": return MSATheme.anxiety
            case "ERROR": return MSATheme.panic
            default: return MSATheme.muted
            }
        }()

        return SurfaceCard(padding: 14, accentEdge: stateColor) {
            HStack {
                Text(bot.bot)
                    .font(MSATheme.mono(15, weight: .bold))
                    .foregroundStyle(MSATheme.text)
                Spacer()
                if bot.bot == "pumpfunbots-reverse" {
                    Button {
                        section = .pump
                        MSAHaptics.selection()
                    } label: {
                        Text("Open :8092 →")
                            .font(MSATheme.mono(10, weight: .bold))
                            .foregroundStyle(MSATheme.info)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 4)
                            .background(MSATheme.info.opacity(0.14))
                            .clipShape(Capsule())
                    }
                    .buttonStyle(.plain)
                }
                Text(stateUpper)
                    .font(MSATheme.mono(10, weight: .bold))
                    .foregroundStyle(stateColor)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 4)
                    .background(stateColor.opacity(0.15))
                    .clipShape(Capsule())
            }

            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                let cur = bot.currency ?? "USD"
                MetricTile(
                    label: "P&L (\(cur))",
                    value: bot.pnl != nil ? String(format: "%+.2f", bot.pnl ?? 0) : "—",
                    valueColor: MSATheme.signedColor(bot.pnl ?? 0)
                )
                MetricTile(
                    label: "Equity",
                    value: bot.equity != nil ? MSAFormat.usd(bot.equity ?? 0, decimals: 2) : "—"
                )
                MetricTile(
                    label: "Heartbeat",
                    value: MSAFormat.relativeAge(seconds: bot.heartbeatAgeS),
                    detail: "Pos: \(bot.positions.map(String.init) ?? "-")"
                )
            }

            if let action = bot.lastAction, !action.isEmpty {
                HStack {
                    Text("Last:")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(MSATheme.faint)
                    Text(action)
                        .font(MSATheme.mono(11))
                        .foregroundStyle(MSATheme.text2)
                        .lineLimit(2)
                }
            }

            if let err = bot.lastError, !err.isEmpty {
                Text("⚠ \(err)")
                    .font(MSATheme.mono(11))
                    .foregroundStyle(MSATheme.panic)
            }

            if let details = bot.details, !details.isEmpty {
                Divider().overlay(MSATheme.hair)
                let topKeys = details.keys.sorted().prefix(6)
                LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 5) {
                    ForEach(Array(topKeys), id: \.self) { k in
                        HStack {
                            Text(k)
                                .font(MSATheme.mono(10))
                                .foregroundStyle(MSATheme.faint)
                            Spacer()
                            Text(details[k]?.displayString ?? "—")
                                .font(MSATheme.mono(10.5, weight: .medium))
                                .foregroundStyle(MSATheme.text2)
                                .lineLimit(1)
                        }
                    }
                }
            }
        }
    }

    // MARK: - 2. Pump.fun :8092 Live Analytics & Sniper/TWAP Blotter (#8)

    @ViewBuilder
    private var pumpFunAnalyticsSection: some View {
        SurfaceCard(padding: 14, accentEdge: MSATheme.calm) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("PUMP.FUN V3 LIVE ANALYTICS (:8092)")
                        .font(.system(size: 10.5, weight: .bold))
                        .tracking(0.6)
                        .foregroundStyle(MSATheme.muted)
                    Text(store.preset.normalizedPumpAnalyticsURL?.absoluteString ?? "No :8092 endpoint")
                        .font(MSATheme.mono(11))
                        .foregroundStyle(MSATheme.text2)
                }
                Spacer()
                if let ps = store.pumpStats {
                    Text("UP \(ps.uptime / 3600)h \((ps.uptime % 3600) / 60)m")
                        .font(MSATheme.mono(10, weight: .bold))
                        .foregroundStyle(MSATheme.calm)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(MSATheme.calm.opacity(0.14))
                        .clipShape(Capsule())
                }
            }

            if let ps = store.pumpStats {
                LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                    MetricTile(label: "New Tokens", value: "\(ps.creates)", detail: String(format: "%.1f/min", ps.createsPerMin))
                    MetricTile(label: "Total Trades", value: Self.compactInt(ps.trades), detail: String(format: "%.0f/min", ps.buysPerMin + ps.sellsPerMin))
                    MetricTile(label: "Volume (SOL)", value: Self.compactSol(ps.volume), detail: String(format: "%.0f/min", ps.volumePerMin))
                    MetricTile(label: "Buy Ratio", value: String(format: "%.1f%%", ps.buyRatio), valueColor: ps.buyRatio >= 50 ? MSATheme.calm : MSATheme.negative)
                    MetricTile(label: "Traders", value: "\(ps.uniqueTraders)", detail: "Active window")
                    MetricTile(label: "Tracked", value: "\(ps.tokensTracked)", detail: "Mints")
                }

                if let top = ps.topTokens, !top.isEmpty {
                    Divider().overlay(MSATheme.hair)
                    Text("TOP BONDING-CURVE VOLUME TOKENS")
                        .font(.system(size: 10, weight: .bold))
                        .foregroundStyle(MSATheme.muted)
                    ForEach(top.prefix(5)) { tk in
                        HStack {
                            Text(tk.label ?? tk.short)
                                .font(MSATheme.mono(12, weight: .bold))
                                .foregroundStyle(MSATheme.text)
                            Text(tk.short)
                                .font(MSATheme.mono(10.5))
                                .foregroundStyle(MSATheme.faint)
                            Spacer()
                            Text("\(Self.compactSol(tk.volume)) SOL")
                                .font(MSATheme.mono(11.5, weight: .semibold))
                                .foregroundStyle(MSATheme.calm)
                        }
                        .padding(.vertical, 2)
                    }
                }
            } else {
                HStack(spacing: 8) {
                    ProgressView().tint(MSATheme.calm)
                    Text("Loading pump.fun :8092 telemetry…")
                        .font(MSATheme.mono(11.5))
                        .foregroundStyle(MSATheme.muted)
                }
            }
        }

        // Sniper & TWAP Closed Trades Filter (:8092/api/paper/trades)
        SurfaceCard(padding: 14) {
            HStack {
                Text("SNIPER & TWAP BOT TRADES")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.6)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                HStack(spacing: 5) {
                    ForEach(["all", "live", "paper"], id: \.self) { m in
                        let sel = (store.pumpModeFilter == m)
                        Button {
                            store.selectPumpMode(m)
                        } label: {
                            Text(m.uppercased())
                                .font(MSATheme.mono(9.5, weight: .bold))
                                .foregroundStyle(sel ? MSATheme.bg : MSATheme.text2)
                                .padding(.horizontal, 8)
                                .padding(.vertical, 4)
                                .background(sel ? MSATheme.calm : MSATheme.raised)
                                .clipShape(Capsule())
                        }
                        .buttonStyle(.plain)
                    }
                }
            }

            if let pt = store.pumpTrades {
                let netSol = pt.report?["netPnl"]?.doubleValue ?? pt.trades.reduce(0.0) { $0 + $1.pnl }
                HStack {
                    Text("\(pt.total) closed in scope")
                        .font(MSATheme.mono(11))
                        .foregroundStyle(MSATheme.text2)
                    Spacer()
                    Text(String(format: "Net %+.4f SOL", netSol))
                        .font(MSATheme.mono(11.5, weight: .bold))
                        .foregroundStyle(MSATheme.signedColor(netSol))
                }

                ForEach(pt.trades.prefix(12)) { tr in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            HStack(spacing: 5) {
                                Text(tr.symbol ?? (tr.mint.map { String($0.prefix(6)) } ?? "TOKEN"))
                                    .font(MSATheme.mono(12, weight: .bold))
                                    .foregroundStyle(MSATheme.text)
                                Text(tr.bot)
                                    .font(MSATheme.mono(10))
                                    .foregroundStyle(MSATheme.info)
                                Text((tr.mode ?? "paper").uppercased())
                                    .font(MSATheme.mono(9, weight: .bold))
                                    .foregroundStyle(tr.mode == "live" ? MSATheme.calm : MSATheme.muted)
                            }
                            Text("Reason: \(tr.reason) · Held \(Int(tr.heldSec ?? 0))s")
                                .font(MSATheme.mono(10))
                                .foregroundStyle(MSATheme.muted)
                        }
                        Spacer()
                        VStack(alignment: .trailing, spacing: 2) {
                            Text(String(format: "%+.4f SOL", tr.pnl))
                                .font(MSATheme.mono(11.5, weight: .bold))
                                .foregroundStyle(MSATheme.signedColor(tr.pnl))
                            if let pct = tr.pnlPct {
                                Text(MSAFormat.signedPct(pct, decimals: 1))
                                    .font(MSATheme.mono(10))
                                    .foregroundStyle(MSATheme.signedColor(pct))
                            }
                        }
                    }
                    .padding(8)
                    .background(MSATheme.raised)
                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
            }
        }
    }

    // MARK: - 3. MSA-Sentinel Autonomous Supervisor & Ablation Attribution (#8)

    @ViewBuilder
    private var sentinelSupervisorSection: some View {
        let eng = store.snapshot?.engine
        let br = store.snapshot?.breaker
        let ledgers = store.snapshot?.portfolio.ledgers ?? []

        SurfaceCard(padding: 14, accentEdge: MSATheme.euphoria) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("MSA-SENTINEL · EPISTEMIC SUPERVISOR")
                        .font(.system(size: 10.5, weight: .bold))
                        .tracking(0.6)
                        .foregroundStyle(MSATheme.muted)
                    Text(store.sentinelStatus?.running == true ? "Daemon Active (PID \(store.sentinelStatus?.pid ?? 0))" : "Read-Only Telemetry & Twin Attribution")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(MSATheme.text)
                }
                Spacer()
                Text((eng?.dataFault ?? false) ? "FAULT" : "HEALTHY")
                    .font(MSATheme.mono(10, weight: .bold))
                    .foregroundStyle((eng?.dataFault ?? false) ? MSATheme.panic : MSATheme.calm)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 4)
                    .background(((eng?.dataFault ?? false) ? MSATheme.panic : MSATheme.calm).opacity(0.15))
                    .clipShape(Capsule())
            }

            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                MetricTile(label: "Sample N_eff", value: String(format: "%.1f", eng?.nEff ?? 0), detail: "De-clustered")
                MetricTile(label: "Panic Episodes", value: "\(eng?.declusteredPanicEpisodes ?? 0)", detail: "Trials \(eng?.trialsCount ?? 0)")
                MetricTile(label: "CB Starvation", value: MSAFormat.pct((br?.starvationShare ?? 0) * 100, decimals: 1), detail: "\(br?.opportunitiesStarved ?? 0)/\(br?.opportunitiesTotal ?? 0) gated")
            }

            if let counts = store.sentinelStatus?.counts, !counts.isEmpty {
                Divider().overlay(MSATheme.hair)
                Text("SENTINEL SQLITE STORE (READ-ONLY WAL)")
                    .font(.system(size: 10, weight: .bold))
                    .foregroundStyle(MSATheme.muted)
                LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], spacing: 6) {
                    ForEach(["telemetry", "market_bars", "equity_marks", "drift_checks", "experiments", "interrupts"], id: \.self) { k in
                        if let c = counts[k] {
                            MetricTile(label: k.replacingOccurrences(of: "_", with: " "), value: "\(c)")
                        }
                    }
                }
            }
        }

        // Algebraic Lockstep Ablation Attribution
        SurfaceCard(padding: 14) {
            Text("ALGEBRAIC TWIN ABLATION ATTRIBUTION")
                .font(.system(size: 10.5, weight: .bold))
                .tracking(0.6)
                .foregroundStyle(MSATheme.muted)

            let primary = ledgers.first(where: { $0.id == "full_v32" })?.returnPct ?? 0
            let noFear = ledgers.first(where: { $0.id == "no_fear_twin" })?.returnPct ?? primary
            let noTrim = ledgers.first(where: { $0.id == "no_trim_twin" })?.returnPct ?? primary
            let passive = ledgers.first(where: { $0.id == "passive_roll" })?.returnPct ?? 0
            let tbill = ledgers.first(where: { $0.id == "tbill_cash" })?.returnPct ?? 0
            let frac = ledgers.first(where: { $0.id == "fractional_shadow" })?.returnPct ?? primary
            let cfdRow = ledgers.first(where: { $0.id == "cfd_realistic" })

            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                MetricTile(
                    label: "Excess vs T-Bill",
                    value: MSAFormat.signedPct(primary - tbill, decimals: 2),
                    valueColor: MSATheme.signedColor(primary - tbill),
                    detail: "Primary − Cash Hurdle"
                )
                MetricTile(
                    label: "Signal vs Passive",
                    value: MSAFormat.signedPct(primary - passive, decimals: 2),
                    valueColor: MSATheme.signedColor(primary - passive),
                    detail: "Primary − Buy & Roll"
                )
                MetricTile(
                    label: "Fear Overlay Value",
                    value: MSAFormat.signedPct(primary - noFear, decimals: 2),
                    valueColor: MSATheme.signedColor(primary - noFear),
                    detail: "Primary − No-Fear Twin"
                )
                MetricTile(
                    label: "Lot Rounding Drag",
                    value: MSAFormat.signedPct(primary - frac, decimals: 2),
                    valueColor: MSATheme.signedColor(primary - frac),
                    detail: "Whole-Lot − Fractional"
                )
                if let cfd = cfdRow {
                    MetricTile(
                        label: "CFD Reality Drag",
                        value: MSAFormat.signedPct(cfd.returnPct - primary, decimals: 2),
                        valueColor: MSATheme.signedColor(cfd.returnPct - primary),
                        detail: "Swap \(MSAFormat.usd(cfd.swapCost ?? 0, decimals: 0)) · Sprd \(MSAFormat.usd(cfd.spreadCost ?? 0, decimals: 0))"
                    )
                }
            }
            if noTrim != primary {
                Text("Trim Overlay Delta: \(MSAFormat.signedPct(primary - noTrim, decimals: 2))")
                    .font(MSATheme.mono(10.5))
                    .foregroundStyle(MSATheme.muted)
            }
        }

        // Provider Feed Health Matrix
        if let ph = eng?.providerHealth, !ph.isEmpty {
            SurfaceCard(padding: 14) {
                Text("LIVE PROVIDER FEED INTEGRITY")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.6)
                    .foregroundStyle(MSATheme.muted)
                ForEach(ph.keys.sorted(), id: \.self) { provider in
                    let val = ph[provider] ?? "unknown"
                    let ok = val.lowercased().contains("ok") || val.lowercased().contains("live") || val.lowercased().contains("fresh")
                    HStack {
                        Circle()
                            .fill(ok ? MSATheme.calm : MSATheme.anxiety)
                            .frame(width: 6, height: 6)
                        Text(provider)
                            .font(MSATheme.mono(11.5, weight: .semibold))
                            .foregroundStyle(MSATheme.text)
                        Spacer()
                        Text(val)
                            .font(MSATheme.mono(10.5))
                            .foregroundStyle(ok ? MSATheme.calm : MSATheme.muted)
                            .lineLimit(1)
                    }
                    .padding(.vertical, 2)
                }
            }
        }
    }

    // MARK: - 4. Interactive MapKit Geopolitical Conflict Map & Wires (#7)

    @ViewBuilder
    private var grokWorldMapAndWiresSection: some View {
        let summary = store.conflictsResponse?.summary ?? store.snapshot?.world
        let conflicts = store.conflictsResponse?.conflicts ?? []
        let mappable = conflicts.filter { $0.lat != nil && $0.lon != nil }

        SurfaceCard(padding: 12, accentEdge: MSATheme.geo) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("GROK GEOPOLITICAL CONFLICT MAP")
                        .font(.system(size: 10.5, weight: .bold))
                        .tracking(0.6)
                        .foregroundStyle(MSATheme.muted)
                    if let summary {
                        let stabPct = summary.stability > 1.5 ? summary.stability : summary.stability * 100.0
                        Text("\(summary.nConflicts) Conflicts · \(summary.nWorsening) Worsening · Stability \(Int(stabPct.rounded()))%")
                            .font(.system(size: 12.5, weight: .semibold))
                            .foregroundStyle(MSATheme.text)
                    }
                }
                Spacer()
            }

            // Region Quick-Zoom Pills
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 6) {
                    regionPill("Global", lat: 24, lon: 26, spanLat: 95, spanLon: 135)
                    regionPill("MidEast", lat: 29, lon: 42, spanLat: 28, spanLon: 34)
                    regionPill("Europe", lat: 49, lon: 31, spanLat: 24, spanLon: 32)
                    regionPill("Asia", lat: 24, lon: 112, spanLat: 42, spanLon: 50)
                    regionPill("Africa", lat: 9, lon: 22, spanLat: 48, spanLon: 48)
                    regionPill("Americas", lat: 16, lon: -88, spanLat: 52, spanLon: 58)
                }
            }

            Map(position: $cameraPosition) {
                ForEach(mappable) { cf in
                    if let lat = cf.lat, let lon = cf.lon {
                        Annotation("", coordinate: CLLocationCoordinate2D(latitude: lat, longitude: lon)) {
                            Button {
                                MSAHaptics.selection()
                                selectedConflict = cf
                            } label: {
                                conflictMapPin(cf)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
            }
            .mapStyle(.standard(elevation: .flat, emphasis: .muted, pointsOfInterest: .excludingAll))
            .environment(\.colorScheme, .dark)
            .frame(height: 235)
            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(MSATheme.hairStrong, lineWidth: 1)
            )

            if let ch = summary?.channel {
                HStack {
                    Text("Conflict Fear Channel (ΔF)")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(MSATheme.text2)
                    Spacer()
                    Text(ch.enabled ? "ACTIVE (cap +\(String(format: "%.2f", ch.cap)))" : "DISPLAY ONLY")
                        .font(MSATheme.mono(9.5, weight: .bold))
                        .foregroundStyle(ch.enabled ? MSATheme.calm : MSATheme.muted)
                }
                LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], spacing: 6) {
                    ForEach(CommodityUniverse.order, id: \.self) { root in
                        if let r = ch.roots[root] {
                            VStack(spacing: 2) {
                                Text(root)
                                    .font(MSATheme.mono(10.5, weight: .bold))
                                    .foregroundStyle(MSATheme.text)
                                Text(String(format: "+%.2f", r.deltaF))
                                    .font(MSATheme.mono(10.5))
                                    .foregroundStyle(r.deltaF > 0.01 ? MSATheme.geo : MSATheme.muted)
                            }
                            .padding(.vertical, 6)
                            .frame(maxWidth: .infinity)
                            .background(MSATheme.raised)
                            .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
                        }
                    }
                }
            }
        }

        // Top Conflict Cards
        ForEach(conflicts.prefix(10)) { cf in
            Button {
                selectedConflict = cf
            } label: {
                SurfaceCard(padding: 12) {
                    HStack(alignment: .top) {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(cf.name)
                                .font(.system(size: 13.5, weight: .semibold))
                                .foregroundStyle(MSATheme.text)
                                .multilineTextAlignment(.leading)
                            Text("\(cf.region) · \(cf.status)")
                                .font(MSATheme.mono(10.5))
                                .foregroundStyle(cf.status.lowercased().contains("worsen") ? MSATheme.panic : MSATheme.muted)
                        }
                        Spacer()
                        let normSev = cf.severity > 1.5 ? cf.severity / 100.0 : cf.severity
                        Text(cf.severity > 1.5 ? String(format: "Sev %.0f", cf.severity) : String(format: "Sev %.2f", cf.severity))
                            .font(MSATheme.mono(10.5, weight: .bold))
                            .foregroundStyle(normSev >= 0.65 ? MSATheme.panic : MSATheme.geo)
                    }

                    if let affected = cf.affected, !affected.isEmpty {
                        HStack(spacing: 6) {
                            ForEach(affected.prefix(5)) { a in
                                Text("\(a.root) \(a.side > 0 ? "↑" : "↓")")
                                    .font(MSATheme.mono(10, weight: .semibold))
                                    .foregroundStyle(a.activeTrading ? MSATheme.calm : MSATheme.text2)
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 3)
                                    .background(MSATheme.raised)
                                    .clipShape(Capsule())
                            }
                        }
                    }
                }
            }
            .buttonStyle(.plain)
        }

        liveWiresCard
    }

    private func regionPill(_ title: String, lat: Double, lon: Double, spanLat: Double, spanLon: Double) -> some View {
        Button {
            MSAHaptics.selection()
            withAnimation(.easeInOut(duration: 0.35)) {
                cameraPosition = .region(
                    MKCoordinateRegion(
                        center: CLLocationCoordinate2D(latitude: lat, longitude: lon),
                        span: MKCoordinateSpan(latitudeDelta: spanLat, longitudeDelta: spanLon)
                    )
                )
            }
        } label: {
            Text(title)
                .font(MSATheme.mono(10, weight: .semibold))
                .foregroundStyle(MSATheme.text2)
                .padding(.horizontal, 9)
                .padding(.vertical, 5)
                .background(MSATheme.raised)
                .clipShape(Capsule())
                .overlay(Capsule().strokeBorder(MSATheme.hairStrong, lineWidth: 1))
        }
        .buttonStyle(.plain)
    }

    private func conflictMapPin(_ cf: ConflictView) -> some View {
        let normSev = min(1.0, max(0.0, cf.severity > 1.5 ? cf.severity / 100.0 : cf.severity))
        let worsening = cf.status.lowercased().contains("worsen")
        let pinColor = worsening ? MSATheme.panic : (normSev >= 0.6 ? MSATheme.geo : MSATheme.anxiety)
        let size = CGFloat(7 + normSev * 9)
        let topRoot = cf.affected?.first?.root

        return VStack(spacing: 2) {
            ZStack {
                Circle()
                    .fill(pinColor.opacity(0.30))
                    .frame(width: size + 6, height: size + 6)
                Circle()
                    .fill(pinColor)
                    .frame(width: size, height: size)
                    .overlay(Circle().strokeBorder(.white.opacity(0.85), lineWidth: 1))
            }
            if let topRoot, worsening || normSev >= 0.65 {
                Text(topRoot)
                    .font(MSATheme.mono(8, weight: .bold))
                    .foregroundStyle(.white)
                    .padding(.horizontal, 3.5)
                    .padding(.vertical, 1)
                    .background(MSATheme.bg.opacity(0.9))
                    .clipShape(RoundedRectangle(cornerRadius: 3))
            }
        }
    }

    private var liveWiresCard: some View {
        let items = store.snapshot?.news ?? []
        return SurfaceCard(padding: 14) {
            HStack {
                Text("LIVE COMMODITY & GEOPOLITICAL WIRES")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.6)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                Text("\(items.count) items")
                    .font(MSATheme.mono(10.5))
                    .foregroundStyle(MSATheme.faint)
            }

            if items.isEmpty {
                Text("No wire headlines in the current window.")
                    .font(.system(size: 12))
                    .foregroundStyle(MSATheme.muted)
            } else {
                ForEach(items.prefix(15)) { item in
                    VStack(alignment: .leading, spacing: 5) {
                        HStack {
                            Text(item.source.uppercased())
                                .font(MSATheme.mono(9.5, weight: .bold))
                                .foregroundStyle(item.tier1 ? MSATheme.calm : MSATheme.info)
                            Text("· \(item.channel)")
                                .font(MSATheme.mono(9.5))
                                .foregroundStyle(MSATheme.muted)
                            Spacer()
                            Text(MSAFormat.shortTimestamp(item.publishTs))
                                .font(MSATheme.mono(9.5))
                                .foregroundStyle(MSATheme.faint)
                        }
                        Text(item.headline)
                            .font(.system(size: 12.5, weight: .medium))
                            .foregroundStyle(MSATheme.text)
                    }
                    .padding(9)
                    .background(MSATheme.raised)
                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
            }
        }
    }

    private static func compactInt(_ n: Int) -> String {
        if n >= 1_000_000 { return String(format: "%.2fM", Double(n) / 1_000_000.0) }
        if n >= 1_000 { return String(format: "%.1fk", Double(n) / 1_000.0) }
        return "\(n)"
    }

    private static func compactSol(_ v: Double) -> String {
        if v >= 1_000_000 { return String(format: "%.2fM", v / 1_000_000.0) }
        if v >= 1_000 { return String(format: "%.1fk", v / 1_000.0) }
        return String(format: "%.1f", v)
    }
}

struct ConflictDetailSheet: View {
    let conflict: ConflictView
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    SurfaceCard(padding: 14, accentEdge: MSATheme.geo) {
                        Text(conflict.name)
                            .font(.system(size: 17, weight: .bold))
                            .foregroundStyle(MSATheme.text)
                        Text("\(conflict.region) · Status: \(conflict.status) · US Impact: \(conflict.usImpact)")
                            .font(MSATheme.mono(11))
                            .foregroundStyle(MSATheme.geo)
                        Text(conflict.overviewSnippet)
                            .font(.system(size: 13))
                            .foregroundStyle(MSATheme.text2)
                    }

                    if let affected = conflict.affected, !affected.isEmpty {
                        SurfaceCard(padding: 14) {
                            Text("EXPOSED COMMODITIES")
                                .font(.system(size: 10.5, weight: .bold))
                                .foregroundStyle(MSATheme.muted)
                            ForEach(affected) { a in
                                HStack {
                                    Text("\(a.root) · \(a.name)")
                                        .font(.system(size: 13, weight: .semibold))
                                        .foregroundStyle(MSATheme.text)
                                    Spacer()
                                    Text("wt \(String(format: "%.2f", a.weight)) · F̃ \(MSAFormat.signed(a.fTilde))")
                                        .font(MSATheme.mono(11))
                                        .foregroundStyle(MSATheme.text2)
                                }
                            }
                        }
                    }
                }
                .padding(14)
            }
            .background(MSATheme.bg.ignoresSafeArea())
            .navigationTitle("Conflict Dossier")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("Done") { dismiss() }
                }
            }
        }
        .preferredColorScheme(.dark)
    }
}
