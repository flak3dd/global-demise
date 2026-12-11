import Charts
import SwiftUI

private enum HeroChartMode: String, CaseIterable, Identifiable {
    case equity = "Account Equity"
    case market = "Market Price"

    var id: String { rawValue }
}

private enum MarketPlotStyle: String, CaseIterable, Identifiable {
    case candles = "Candles"
    case line = "Line"

    var id: String { rawValue }
}

private enum EquityWindow: String, CaseIterable, Identifiable {
    case all = "ALL"
    case recent = "120M"
    case live = "LIVE"

    var id: String { rawValue }
}

private enum MarketWindow: Int, CaseIterable, Identifiable {
    case b30 = 30
    case b90 = 90
    case b220 = 220

    var id: Int { rawValue }
    var label: String {
        switch self {
        case .b30: return "30B"
        case .b90: return "90B"
        case .b220: return "ALL"
        }
    }
}

struct TerminalTabView: View {
    @ObservedObject var store: ConsoleStore
    @State private var chartMode: HeroChartMode = {
        ProcessInfo.processInfo.environment["MSA_INITIAL_CHART"] == "candles" ? .market : .equity
    }()
    @State private var marketPlotStyle: MarketPlotStyle = .candles
    @State private var equityWindow: EquityWindow = .all
    @State private var marketWindow: MarketWindow = .b90
    @State private var showBenchmarks: Bool = true
    @State private var showTicksRibbon: Bool = true
    @State private var scrubbedDate: Date?

    var body: some View {
        MSATabScroll {
            topTerminalHUD
            AuthGateBanner(store: store)

            heroPortfolioAndChartCard

            if let comm = store.selectedCommodity {
                selectedMarketControlStrip(comm)
                quickMarketSwitcherStrip
                signalAndSizingCard(comm)
                termStructureCard(comm)
            } else if store.snapshot == nil {
                loadingPlaceholderCard
            }
        }
        .refreshable {
            await store.refreshManual()
        }
        .onChange(of: chartMode) { _, _ in scrubbedDate = nil }
        .onChange(of: store.selectedRoot) { _, _ in scrubbedDate = nil }
    }

    // MARK: - Top HUD + Live Activity Pin (#1)

    private var topTerminalHUD: some View {
        HStack(spacing: 8) {
            ConnectionStatusHeader(store: store)

            Button {
                MSAHaptics.impact()
                store.liveActivity.toggle(with: store.snapshot, serverName: store.preset.shortBadgeLabel)
                if let note = store.liveActivity.statusNote {
                    store.showToast(store.liveActivity.isActive ? "Live Activity Active" : "Live Activity", subtitle: note, isError: false)
                }
            } label: {
                HStack(spacing: 4) {
                    Image(systemName: store.liveActivity.isActive ? "platter.filled.top.iphone" : "platter.top.iphone")
                        .font(.system(size: 11, weight: .bold))
                    Text(store.liveActivity.isActive ? "Island ON" : "Island")
                        .font(MSATheme.mono(10, weight: .bold))
                }
                .foregroundStyle(store.liveActivity.isActive ? MSATheme.bg : MSATheme.calm)
                .padding(.horizontal, 9)
                .padding(.vertical, 6)
                .background(store.liveActivity.isActive ? MSATheme.calm : MSATheme.raised)
                .clipShape(Capsule())
                .overlay(Capsule().strokeBorder(MSATheme.calm.opacity(0.45), lineWidth: 1))
            }
            .buttonStyle(.plain)
        }
    }

    // MARK: - Hero Portfolio + Interactive OHLC / Tick / Equity Swift Chart (#5)

    private var heroPortfolioAndChartCard: some View {
        let pf = store.snapshot?.portfolio
        let comm = store.selectedCommodity
        let regimeColor = MSATheme.regimeColor(comm?.regime.state)

        return SurfaceCard(padding: 14, accentEdge: regimeColor) {
            // Top KPI row
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(chartMode == .equity ? "ACCOUNT VALUE · PAPER" : "\(comm?.root ?? store.selectedRoot) · \(comm?.displayContract ?? "FRONT")")
                        .font(.system(size: 10.5, weight: .bold))
                        .tracking(0.6)
                        .foregroundStyle(MSATheme.muted)

                    if chartMode == .equity {
                        let eq = pf?.equity ?? 0
                        let pnl = pf?.netPnl ?? 0
                        let ret = pf?.returnPct ?? 0
                        Text(pf != nil ? MSAFormat.equity(eq) : "—")
                            .font(MSATheme.mono(25, weight: .bold))
                            .foregroundStyle(MSATheme.text)
                            .lineLimit(1)
                            .minimumScaleFactor(0.75)

                        if pf != nil {
                            HStack(spacing: 6) {
                                Text("\(MSAFormat.pnl(pnl)) (\(MSAFormat.signedPct(ret, decimals: 2)))")
                                    .font(MSATheme.mono(12, weight: .semibold))
                                    .foregroundStyle(MSATheme.signedColor(pnl))
                                Text("· \(pf?.positions.count ?? 0) open")
                                    .font(MSATheme.mono(11))
                                    .foregroundStyle(MSATheme.muted)
                            }
                        }
                    } else if let comm {
                        Text(MSAFormat.price(comm.displayPrice, tick: comm.tick))
                            .font(MSATheme.mono(25, weight: .bold))
                            .foregroundStyle(MSATheme.text)
                        HStack(spacing: 6) {
                            Text(MSAFormat.signedPct(comm.changePct, decimals: 2))
                                .font(MSATheme.mono(12, weight: .semibold))
                                .foregroundStyle(MSATheme.signedColor(comm.changePct))
                            Text("· \(comm.execSymbol) · \(comm.sessionOpen ? "Globex Open" : "Closed")")
                                .font(MSATheme.mono(11))
                                .foregroundStyle(MSATheme.muted)
                        }
                    }
                }

                Spacer()

                VStack(alignment: .trailing, spacing: 6) {
                    if let comm {
                        RegimePill(state: comm.regime.state)
                    }
                    if let prof = store.snapshot?.engine.profileName {
                        Text("PROFILE: \(prof.uppercased())")
                            .font(MSATheme.mono(9.5, weight: .semibold))
                            .foregroundStyle(MSATheme.muted)
                    }
                    if let pf {
                        marginUsedChip(pf)
                    }
                }
            }

            // Primary Chart Mode Picker + Window / Candle Sub-Controls
            Picker("Chart Mode", selection: $chartMode) {
                ForEach(HeroChartMode.allCases) { mode in
                    Text(mode.rawValue).tag(mode)
                }
            }
            .pickerStyle(.segmented)

            chartSubToolbar

            // Floating Crosshair Scrub Readout Strip
            if let scrubbedDate {
                scrubReadoutBanner(for: scrubbedDate)
            }

            // Swift Chart Canvas
            Group {
                if chartMode == .equity {
                    equityChartCanvas
                } else {
                    marketPriceChartCanvas
                }
            }
            .frame(height: 215)
            .padding(.top, 2)
        }
    }

    /// Margin used % of equity (vs the book margin cap) — always visible in the account header.
    private func marginUsedChip(_ pf: PortfolioView) -> some View {
        let used = pf.marginUsedPct ?? 0
        let cap = pf.marginCapPct
        let ratio = (cap ?? 0) > 0 ? used / (cap ?? 1) : 0
        let color: Color = ratio >= 0.85 ? MSATheme.panic : (ratio >= 0.6 ? MSATheme.anxiety : MSATheme.text2)
        return HStack(spacing: 4) {
            Image(systemName: "gauge.with.dots.needle.33percent")
                .font(.system(size: 9.5, weight: .bold))
            Text("MARGIN \(MSAFormat.pct(used, decimals: 1))")
                .font(MSATheme.mono(10, weight: .bold))
            if let cap {
                Text("/ \(MSAFormat.pct(cap, decimals: 0))")
                    .font(MSATheme.mono(9.5, weight: .medium))
                    .foregroundStyle(MSATheme.muted)
            }
        }
        .foregroundStyle(color)
        .padding(.horizontal, 7)
        .padding(.vertical, 3)
        .background(MSATheme.raised2)
        .clipShape(Capsule())
        .overlay(Capsule().strokeBorder(MSATheme.hairStrong, lineWidth: 1))
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Margin used \(MSAFormat.pct(used, decimals: 1)) of equity" + (cap.map { ", cap \(MSAFormat.pct($0, decimals: 0))" } ?? ""))
    }

    @ViewBuilder
    private var chartSubToolbar: some View {
        HStack(spacing: 6) {
            if chartMode == .equity {
                ForEach(EquityWindow.allCases) { w in
                    miniToolbarPill(w.rawValue, active: equityWindow == w) {
                        equityWindow = w
                        MSAHaptics.selection()
                    }
                }
                Spacer()
                miniToolbarPill(showBenchmarks ? "Twins ON" : "Twins OFF", active: showBenchmarks) {
                    showBenchmarks.toggle()
                    MSAHaptics.selection()
                }
            } else {
                ForEach(MarketPlotStyle.allCases) { s in
                    miniToolbarPill(s.rawValue, active: marketPlotStyle == s) {
                        marketPlotStyle = s
                        MSAHaptics.selection()
                    }
                }
                Divider().frame(height: 14).overlay(MSATheme.hairStrong)
                ForEach(MarketWindow.allCases) { mw in
                    miniToolbarPill(mw.label, active: marketWindow == mw) {
                        marketWindow = mw
                        MSAHaptics.selection()
                    }
                }
                Spacer()
                if !store.ticks.isEmpty {
                    miniToolbarPill("Ticks \(store.ticks.count)", active: showTicksRibbon) {
                        showTicksRibbon.toggle()
                        MSAHaptics.selection()
                    }
                }
            }
        }
    }

    private func miniToolbarPill(_ label: String, active: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(label)
                .font(MSATheme.mono(10, weight: .bold))
                .foregroundStyle(active ? MSATheme.calm : MSATheme.muted)
                .padding(.horizontal, 8)
                .padding(.vertical, 5)
                .background(active ? MSATheme.calm.opacity(0.15) : MSATheme.raised)
                .clipShape(Capsule())
                .overlay(
                    Capsule()
                        .strokeBorder(active ? MSATheme.calm.opacity(0.45) : MSATheme.hair, lineWidth: 1)
                )
        }
        .buttonStyle(.plain)
    }

    // MARK: - Scrubbing Crosshair Readout HUD (#5)

    @ViewBuilder
    private func scrubReadoutBanner(for target: Date) -> some View {
        if chartMode == .equity {
            let pts = filteredEquityPoints
            if let nearest = pts.min(by: { abs($0.0.timeIntervalSince(target)) < abs($1.0.timeIntervalSince(target)) }) {
                let startEq = store.equityHistory?.startingEquity ?? store.snapshot?.portfolio.startingEquity ?? nearest.1
                let delta = nearest.1 - startEq
                HStack(spacing: 8) {
                    Text(Self.scrubTime(nearest.0))
                        .foregroundStyle(MSATheme.info)
                    Text("Eq \(MSAFormat.usd(nearest.1, decimals: 2))")
                        .foregroundStyle(MSATheme.text)
                    Text(MSAFormat.signedUSD(delta, decimals: 2))
                        .foregroundStyle(MSATheme.signedColor(delta))
                    if let tb = nearest.2 {
                        Text("T-Bill \(MSAFormat.usd(tb, decimals: 0))")
                            .foregroundStyle(MSATheme.muted)
                    }
                    if let cfd = nearest.3 {
                        Text("CFD \(MSAFormat.usd(cfd, decimals: 0))")
                            .foregroundStyle(MSATheme.negative)
                    }
                    Spacer()
                }
                .font(MSATheme.mono(10, weight: .semibold))
                .padding(.horizontal, 9)
                .padding(.vertical, 6)
                .background(MSATheme.raised2)
                .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
            }
        } else {
            let bPts = filteredBarPoints
            if let nearest = bPts.min(by: { abs($0.0.timeIntervalSince(target)) < abs($1.0.timeIntervalSince(target)) }) {
                let b = nearest.1
                let tk = store.selectedCommodity?.tick
                HStack(spacing: 6) {
                    Text(Self.scrubTime(nearest.0))
                        .foregroundStyle(MSATheme.info)
                    Text("O \(MSAFormat.price(b.open, tick: tk)) H \(MSAFormat.price(b.high, tick: tk)) L \(MSAFormat.price(b.low, tick: tk)) C \(MSAFormat.price(b.close, tick: tk))")
                        .foregroundStyle(MSATheme.text)
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)
                    Spacer(minLength: 2)
                    Text("F̃ \(MSAFormat.signed(b.fTilde, decimals: 2))")
                        .foregroundStyle(b.fTilde > 0.5 ? MSATheme.panic : MSATheme.muted)
                }
                .font(MSATheme.mono(9.5, weight: .semibold))
                .padding(.horizontal, 9)
                .padding(.vertical, 6)
                .background(MSATheme.raised2)
                .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
            }
        }
    }

    /// Three tick dates inset from both plot edges so centred labels never clip ("16…").
    static func insetAxisDates(from first: Date, to last: Date) -> [Date] {
        let span = last.timeIntervalSince(first)
        guard span > 0 else { return [first] }
        return [0.12, 0.5, 0.86].map { first.addingTimeInterval(span * $0) }
    }

    static func axisLabel(_ d: Date, span: TimeInterval) -> String {
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        if span >= 2 * 86_400 {
            df.dateFormat = "d MMM"
        } else if span >= 6 * 3_600 {
            df.dateFormat = "d/M HH:mm"
        } else {
            df.dateFormat = "HH:mm"
        }
        return df.string(from: d)
    }

    private static func scrubTime(_ d: Date) -> String {
        let df = DateFormatter()
        df.dateFormat = "MM-dd HH:mm"
        return df.string(from: d)
    }

    private var filteredEquityPoints: [(Date, Double, Double?, Double?)] {
        let all = (store.equityHistory?.points ?? []).compactMap { p -> (Date, Double, Double?, Double?)? in
            guard let d = p.date else { return nil }
            return (d, p.equity, p.ledgers?["tbill_cash"], p.ledgers?["cfd_realistic"])
        }
        switch equityWindow {
        case .all:
            return all
        case .recent:
            return Array(all.suffix(120))
        case .live:
            if let liveSince = store.equityHistory?.liveSinceDate {
                let livePts = all.filter { $0.0 >= liveSince }
                if livePts.count >= 2 { return livePts }
            }
            return Array(all.suffix(60))
        }
    }

    private var filteredBarPoints: [(Date, BarPoint)] {
        store.bars.suffix(marketWindow.rawValue).compactMap { b -> (Date, BarPoint)? in
            guard let d = b.date else { return nil }
            return (d, b)
        }
    }

    @ViewBuilder
    private var equityChartCanvas: some View {
        let pts = filteredEquityPoints

        if pts.count >= 2 {
            let values = pts.map(\.1) + (showBenchmarks ? (pts.compactMap(\.2) + pts.compactMap(\.3)) : [])
            let minV = values.min() ?? 0
            let maxV = values.max() ?? 1
            let span = max(1.0, maxV - minV)
            let domain = (minV - span * 0.10)...(maxV + span * 0.10)
            let startEq = store.equityHistory?.startingEquity ?? store.snapshot?.portfolio.startingEquity ?? pts[0].1
            let isGain = (pts.last?.1 ?? startEq) >= startEq
            let lineColor = isGain ? MSATheme.calm : MSATheme.negative
            let nearestScrub = scrubbedDate.flatMap { t in
                pts.min(by: { abs($0.0.timeIntervalSince(t)) < abs($1.0.timeIntervalSince(t)) })
            }

            Chart {
                if domain.contains(startEq) {
                    RuleMark(y: .value("Start", startEq))
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [4, 4]))
                        .foregroundStyle(MSATheme.hairStrong)
                }

                if equityWindow == .all, let liveSince = store.equityHistory?.liveSinceDate {
                    RuleMark(x: .value("Live Start", liveSince))
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [3, 3]))
                        .foregroundStyle(MSATheme.info.opacity(0.65))
                        .annotation(position: .top, alignment: .leading) {
                            Text("LIVE")
                                .font(MSATheme.mono(8.5, weight: .bold))
                                .foregroundStyle(MSATheme.info)
                                .padding(.horizontal, 4)
                                .padding(.vertical, 1)
                                .background(MSATheme.raised)
                                .clipShape(RoundedRectangle(cornerRadius: 3))
                        }
                }

                ForEach(Array(pts.enumerated()), id: \.offset) { _, item in
                    AreaMark(
                        x: .value("Time", item.0),
                        yStart: .value("Base", domain.lowerBound),
                        yEnd: .value("Equity", item.1)
                    )
                    .foregroundStyle(
                        LinearGradient(
                            colors: [lineColor.opacity(0.26), lineColor.opacity(0.0)],
                            startPoint: .top,
                            endPoint: .bottom
                        )
                    )

                    LineMark(
                        x: .value("Time", item.0),
                        y: .value("Equity", item.1),
                        series: .value("Book", "Primary")
                    )
                    .foregroundStyle(lineColor)
                    .lineStyle(StrokeStyle(lineWidth: 2))

                    if showBenchmarks, let tbill = item.2 {
                        LineMark(
                            x: .value("Time", item.0),
                            y: .value("T-Bill", tbill),
                            series: .value("Book", "T-Bill")
                        )
                        .foregroundStyle(MSATheme.muted.opacity(0.75))
                        .lineStyle(StrokeStyle(lineWidth: 1.2, dash: [4, 3]))
                    }

                    if showBenchmarks, let cfd = item.3 {
                        LineMark(
                            x: .value("Time", item.0),
                            y: .value("CFD Reality", cfd),
                            series: .value("Book", "CFD Reality")
                        )
                        .foregroundStyle(MSATheme.negative.opacity(0.8))
                        .lineStyle(StrokeStyle(lineWidth: 1.2, dash: [3, 3]))
                    }
                }

                if let hit = nearestScrub {
                    RuleMark(x: .value("Scrub X", hit.0))
                        .foregroundStyle(MSATheme.text.opacity(0.45))
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [2, 2]))
                    RuleMark(y: .value("Scrub Y", hit.1))
                        .foregroundStyle(MSATheme.text.opacity(0.35))
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [2, 2]))
                    PointMark(x: .value("Scrub X", hit.0), y: .value("Scrub Y", hit.1))
                        .symbolSize(60)
                        .foregroundStyle(MSATheme.text)
                }
            }
            .chartYScale(domain: domain)
            .chartXAxis {
                let first = pts.first?.0 ?? Date()
                let last = pts.last?.0 ?? Date()
                AxisMarks(values: Self.insetAxisDates(from: first, to: last)) { val in
                    AxisGridLine(stroke: StrokeStyle(lineWidth: 0.5)).foregroundStyle(MSATheme.hair)
                    AxisValueLabel(centered: false, anchor: .top) {
                        if let d = val.as(Date.self) {
                            Text(Self.axisLabel(d, span: last.timeIntervalSince(first)))
                                .font(MSATheme.mono(9))
                                .foregroundStyle(MSATheme.muted)
                                .fixedSize()
                        }
                    }
                }
            }
            .chartYAxis {
                AxisMarks(position: .trailing, values: .automatic(desiredCount: 4)) { val in
                    AxisGridLine(stroke: StrokeStyle(lineWidth: 0.5)).foregroundStyle(MSATheme.hair)
                    AxisValueLabel {
                        if let num = val.as(Double.self) {
                            Text(MSAFormat.usd(num, decimals: 0))
                                .font(MSATheme.mono(9))
                                .foregroundStyle(MSATheme.muted)
                        }
                    }
                }
            }
            .chartXSelection(value: $scrubbedDate)
        } else {
            emptyChartState("Loading equity curve…")
        }
    }

    @ViewBuilder
    private var marketPriceChartCanvas: some View {
        let barPts = filteredBarPoints

        if barPts.count >= 2 {
            let tickPts = showTicksRibbon ? store.ticks.suffix(180).compactMap { t -> (Date, Double)? in
                guard let d = t.date, let firstBarDate = barPts.first?.0, d >= firstBarDate else { return nil }
                return (d, t.price)
            } : []

            let lows = barPts.map { $0.1.low } + tickPts.map(\.1)
            let highs = barPts.map { $0.1.high } + tickPts.map(\.1)
            let minP = lows.min() ?? 0
            let maxP = highs.max() ?? 1
            let span = max(0.0001, maxP - minP)
            let domain = (minP - span * 0.08)...(maxP + span * 0.08)
            let accent = MSATheme.regimeColor(store.selectedCommodity?.regime.state)
            let openPos = store.snapshot?.portfolio.positions.first(where: { $0.root == store.selectedRoot })
            let bodyWidth: MarkDimension = barPts.count <= 35 ? .fixed(6) : (barPts.count <= 100 ? .fixed(3.5) : .fixed(2))
            let nearestScrub = scrubbedDate.flatMap { t in
                barPts.min(by: { abs($0.0.timeIntervalSince(t)) < abs($1.0.timeIntervalSince(t)) })
            }

            Chart {
                if marketPlotStyle == .candles {
                    ForEach(Array(barPts.enumerated()), id: \.offset) { _, pair in
                        let b = pair.1
                        let isUp = b.close >= b.open
                        let cColor = isUp ? MSATheme.positive : MSATheme.negative
                        let bodyLo = min(b.open, b.close)
                        let bodyHi = max(b.open, b.close) == bodyLo ? bodyLo + span * 0.004 : max(b.open, b.close)

                        RectangleMark(
                            x: .value("Time", pair.0),
                            yStart: .value("Low", b.low),
                            yEnd: .value("High", b.high),
                            width: .fixed(1.2)
                        )
                        .foregroundStyle(cColor.opacity(0.85))

                        RectangleMark(
                            x: .value("Time", pair.0),
                            yStart: .value("Open", bodyLo),
                            yEnd: .value("Close", bodyHi),
                            width: bodyWidth
                        )
                        .foregroundStyle(cColor)
                    }
                } else {
                    ForEach(Array(barPts.enumerated()), id: \.offset) { _, pair in
                        AreaMark(
                            x: .value("Time", pair.0),
                            yStart: .value("Low", pair.1.low),
                            yEnd: .value("High", pair.1.high)
                        )
                        .foregroundStyle(accent.opacity(0.16))

                        LineMark(
                            x: .value("Time", pair.0),
                            y: .value("Close", pair.1.close),
                            series: .value("Series", "BarClose")
                        )
                        .foregroundStyle(accent)
                        .lineStyle(StrokeStyle(lineWidth: 1.8))
                    }
                }

                // Sub-bar live ticks ribbon
                if !tickPts.isEmpty {
                    ForEach(Array(tickPts.enumerated()), id: \.offset) { _, tp in
                        LineMark(
                            x: .value("Tick Time", tp.0),
                            y: .value("Tick Price", tp.1),
                            series: .value("Series", "LiveTicks")
                        )
                        .foregroundStyle(MSATheme.info.opacity(0.9))
                        .lineStyle(StrokeStyle(lineWidth: 1.3))
                    }
                }

                if let pos = openPos {
                    RuleMark(y: .value("Entry", pos.entryPrice))
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [5, 3]))
                        .foregroundStyle(MSATheme.info)
                    RuleMark(y: .value("Stop", pos.stopPrice))
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [3, 3]))
                        .foregroundStyle(MSATheme.panic)
                }

                ForEach(store.fills.suffix(25)) { fill in
                    if let fd = fill.date, domain.contains(fill.price) {
                        PointMark(
                            x: .value("Fill Time", fd),
                            y: .value("Fill Price", fill.price)
                        )
                        .symbol(fill.side.lowercased() == "buy" ? .triangle : .diamond)
                        .symbolSize(55)
                        .foregroundStyle(fill.side.lowercased() == "buy" ? MSATheme.long : MSATheme.short)
                    }
                }

                if let hit = nearestScrub {
                    RuleMark(x: .value("Scrub X", hit.0))
                        .foregroundStyle(MSATheme.text.opacity(0.45))
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [2, 2]))
                    RuleMark(y: .value("Scrub Y", hit.1.close))
                        .foregroundStyle(MSATheme.text.opacity(0.35))
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [2, 2]))
                    PointMark(x: .value("Scrub X", hit.0), y: .value("Scrub Y", hit.1.close))
                        .symbolSize(55)
                        .foregroundStyle(MSATheme.text)
                }
            }
            .chartYScale(domain: domain)
            .chartXAxis {
                let first = barPts.first?.0 ?? Date()
                let last = barPts.last?.0 ?? Date()
                AxisMarks(values: Self.insetAxisDates(from: first, to: last)) { val in
                    AxisGridLine(stroke: StrokeStyle(lineWidth: 0.5)).foregroundStyle(MSATheme.hair)
                    AxisValueLabel(centered: false, anchor: .top) {
                        if let d = val.as(Date.self) {
                            Text(Self.axisLabel(d, span: last.timeIntervalSince(first)))
                                .font(MSATheme.mono(9))
                                .foregroundStyle(MSATheme.muted)
                                .fixedSize()
                        }
                    }
                }
            }
            .chartYAxis {
                AxisMarks(position: .trailing, values: .automatic(desiredCount: 4)) { val in
                    AxisGridLine(stroke: StrokeStyle(lineWidth: 0.5)).foregroundStyle(MSATheme.hair)
                    AxisValueLabel {
                        if let num = val.as(Double.self) {
                            Text(MSAFormat.price(num, tick: store.selectedCommodity?.tick))
                                .font(MSATheme.mono(9))
                                .foregroundStyle(MSATheme.muted)
                        }
                    }
                }
            }
            .chartXSelection(value: $scrubbedDate)
        } else {
            emptyChartState("Loading \(store.selectedRoot) price bars…")
        }
    }

    private func emptyChartState(_ label: String) -> some View {
        ZStack {
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(MSATheme.raised)
            HStack(spacing: 8) {
                ProgressView().tint(MSATheme.calm)
                Text(label)
                    .font(MSATheme.mono(11.5))
                    .foregroundStyle(MSATheme.muted)
            }
        }
    }

    // MARK: - Selected Market Execution Strip + Trading Switch

    private func selectedMarketControlStrip(_ comm: CommoditySnapshot) -> some View {
        SurfaceCard(padding: 12) {
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 6) {
                        Text(comm.root)
                            .font(MSATheme.mono(15, weight: .bold))
                            .foregroundStyle(MSATheme.text)
                        Text(CommodityUniverse.friendly(comm.root, fallback: comm.name))
                            .font(.system(size: 13.5, weight: .semibold))
                            .foregroundStyle(MSATheme.text2)
                            .lineLimit(1)
                    }
                    HStack(spacing: 8) {
                        Text("\(comm.displayContract) · \(MSAFormat.price(comm.displayPrice, tick: comm.tick))")
                            .font(MSATheme.mono(11.5, weight: .medium))
                            .foregroundStyle(MSATheme.muted)
                        Text(MSAFormat.signedPct(comm.changePct))
                            .font(MSATheme.mono(11.5, weight: .semibold))
                            .foregroundStyle(MSATheme.signedColor(comm.changePct))
                        if comm.heldContracts != 0 {
                            Text("\(comm.heldContracts > 0 ? "LONG" : "SHORT") \(MSAFormat.lots(abs(comm.heldContracts)))")
                                .font(MSATheme.mono(10, weight: .bold))
                                .foregroundStyle(MSATheme.directionColor(comm.heldContracts))
                        }
                    }
                }

                Spacer(minLength: 6)

                ExecutionSwitchButton(
                    isTrading: comm.activeTrading,
                    compact: false,
                    isBusy: store.busyKeys.contains("comm:\(comm.root)")
                ) {
                    store.toggleCommodityTrading(comm.root)
                }
                .accessibilityIdentifier("hero-trading-switch")
            }
        }
    }

    // MARK: - Horizontal 8-Market Quick Switcher

    private var quickMarketSwitcherStrip: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(store.orderedCommodities) { c in
                    let isSelected = (c.root == store.selectedRoot)
                    Button {
                        store.selectMarket(c.root)
                    } label: {
                        HStack(spacing: 6) {
                            Circle()
                                .fill(c.activeTrading ? MSATheme.calm : MSATheme.faint)
                                .frame(width: 6, height: 6)
                            Text(c.root)
                                .font(MSATheme.mono(12, weight: .bold))
                                .foregroundStyle(isSelected ? MSATheme.text : MSATheme.text2)
                            Text(MSAFormat.price(c.displayPrice, tick: c.tick))
                                .font(MSATheme.mono(11))
                                .foregroundStyle(MSATheme.muted)
                            if c.heldContracts != 0 {
                                Text("\(c.heldContracts > 0 ? "+" : "")\(MSAFormat.lots(c.heldContracts))")
                                    .font(MSATheme.mono(10, weight: .bold))
                                    .foregroundStyle(MSATheme.directionColor(c.heldContracts))
                            }
                        }
                        .padding(.horizontal, 11)
                        .padding(.vertical, 8)
                        .background(isSelected ? MSATheme.raised2 : MSATheme.panel)
                        .clipShape(Capsule())
                        .overlay(
                            Capsule()
                                .strokeBorder(isSelected ? MSATheme.selection.opacity(0.85) : MSATheme.hair, lineWidth: isSelected ? 1.5 : 1)
                        )
                    }
                    .buttonStyle(.plain)
                    .accessibilityAddTraits(isSelected ? .isSelected : [])
                }
            }
        }
    }

    // MARK: - Direction, Sentiment & Sizing Telemetry

    private func signalAndSizingCard(_ comm: CommoditySnapshot) -> some View {
        SurfaceCard(padding: 14) {
            HStack {
                Text("SIGNAL & SIZING TELEMETRY")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.6)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                Text("Cap: \(comm.bindingCap)")
                    .font(MSATheme.mono(10.5))
                    .foregroundStyle(MSATheme.text2)
            }

            VStack(spacing: 9) {
                BipolarGaugeBar(label: "Direction D (H5 Carry + H6 Trend)", value: comm.direction)
                BipolarGaugeBar(label: "Carry Component (H5)", value: comm.carryComp)
                BipolarGaugeBar(label: "Trend Component (H6)", value: comm.trendComp)
            }

            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                MetricTile(
                    label: "Fear F̃",
                    value: MSAFormat.signed(comm.fTilde, decimals: 2),
                    valueColor: comm.fTilde > 0.5 ? MSATheme.panic : MSATheme.text,
                    detail: (comm.conflictDf ?? 0) > 0 ? "ΔF +\(String(format: "%.2f", comm.conflictDf ?? 0))" : "Slow \(MSAFormat.signed(comm.fSlow, decimals: 2))"
                )
                MetricTile(
                    label: "Greed G̃",
                    value: MSAFormat.signed(comm.gTilde, decimals: 2),
                    valueColor: comm.gTilde > 0.5 ? MSATheme.euphoria : MSATheme.text,
                    detail: "IV30 \(String(format: "%.1f%%", comm.iv30Pct))"
                )
                MetricTile(
                    label: "Target Lots",
                    value: MSAFormat.lots(comm.targetContracts),
                    valueColor: MSATheme.directionColor(comm.targetContracts),
                    detail: "Frac \(String(format: "%+.2f", comm.fractionalTarget))"
                )
                MetricTile(
                    label: "M_Fear × Reg",
                    value: String(format: "×%.2f", comm.mFear * comm.mRegime),
                    detail: "F \(String(format: "%.2f", comm.mFear)) · R \(String(format: "%.2f", comm.mRegime))"
                )
                MetricTile(
                    label: "M_Corr × Evt",
                    value: String(format: "×%.2f", comm.mCorr * comm.mEvent),
                    detail: comm.eventBlackout ? "BLACKOUT" : "Session \(comm.sessionOpen ? "ON" : "OFF")"
                )
                MetricTile(
                    label: "Margin / Lot",
                    value: MSAFormat.usd(comm.marginPerContract, decimals: 0),
                    detail: "\(comm.execSymbol) ×\(MSAFormat.lots(comm.pointValue))"
                )
            }
        }
    }

    // MARK: - 3-Point Futures Curve

    private func termStructureCard(_ comm: CommoditySnapshot) -> some View {
        let backwardated = comm.f1 >= comm.f3
        return SurfaceCard(padding: 14) {
            HStack {
                Text("FUTURES TERM STRUCTURE")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.6)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                Text(backwardated ? "BACKWARDATION" : "CONTANGO")
                    .font(MSATheme.mono(10, weight: .bold))
                    .foregroundStyle(backwardated ? MSATheme.calm : MSATheme.anxiety)
            }

            HStack(spacing: 8) {
                MetricTile(label: "F1 · \(comm.heldContract)", value: MSAFormat.price(comm.f1, tick: comm.tick), detail: "Roll in \(comm.daysToRoll)d")
                MetricTile(label: "F2 · \(comm.secondContract)", value: MSAFormat.price(comm.f2, tick: comm.tick), detail: comm.rollDate)
                MetricTile(label: "F3 · \(comm.thirdContract)", value: MSAFormat.price(comm.f3, tick: comm.tick), detail: "RY \(MSAFormat.signedPct(comm.rollYieldSa * 100, decimals: 1))")
            }
        }
    }

    private var loadingPlaceholderCard: some View {
        SurfaceCard(padding: 22) {
            HStack(spacing: 12) {
                ProgressView().tint(MSATheme.calm)
                VStack(alignment: .leading, spacing: 3) {
                    Text("Connecting to \(store.preset.name)…")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundStyle(MSATheme.text)
                    Text(store.preset.consoleBaseURL)
                        .font(MSATheme.mono(11))
                        .foregroundStyle(MSATheme.muted)
                }
            }
        }
    }
}
