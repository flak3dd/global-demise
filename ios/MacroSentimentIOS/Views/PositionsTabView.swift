import SwiftUI

private enum BlotterMode: String, CaseIterable, Identifiable {
    case open = "Open"
    case ledgers = "Ledgers"
    case trades = "Closed"
    case rolls = "Rolls"

    var id: String { rawValue }
}

struct PositionsTabView: View {
    @ObservedObject var store: ConsoleStore
    @State private var mode: BlotterMode = .open
    @State private var confirmFlatten = false

    var body: some View {
        MSATabScroll {
            ConnectionStatusHeader(store: store)
            AuthGateBanner(store: store)

            if let pf = store.snapshot?.portfolio {
                portfolioMarginSummary(pf)

                Picker("Book Section", selection: $mode) {
                    ForEach(BlotterMode.allCases) { m in
                        Text(m.rawValue).tag(m)
                    }
                }
                .pickerStyle(.segmented)

                switch mode {
                case .open:
                    openPositionsSection(pf)
                case .ledgers:
                    validationLedgersSection(pf)
                case .trades:
                    closedTradesSection
                case .rolls:
                    rollsSection(pf)
                }
            }
        }
        .refreshable {
            await store.refreshManual()
        }
        .confirmationDialog("Flatten all open paper positions?", isPresented: $confirmFlatten, titleVisibility: .visible) {
            Button("Flatten All Positions", role: .destructive) {
                store.flattenAllPositions()
            }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("Submits market close orders across all open futures legs immediately.")
        }
    }

    private func portfolioMarginSummary(_ pf: PortfolioView) -> some View {
        SurfaceCard(padding: 14) {
            HStack {
                Text("BOOK & MARGIN SUMMARY")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.6)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                if !pf.positions.isEmpty {
                    Button {
                        confirmFlatten = true
                    } label: {
                        Text("Flatten (\(pf.positions.count))")
                            .font(MSATheme.mono(10.5, weight: .bold))
                            .foregroundStyle(MSATheme.negative)
                            .padding(.horizontal, 9)
                            .padding(.vertical, 4)
                            .background(MSATheme.negative.opacity(0.14))
                            .clipShape(Capsule())
                    }
                    .buttonStyle(.plain)
                }
            }

            let eng = store.snapshot?.engine
            let isCfd = (eng?.marginModel ?? "cfd") == "cfd"
            let mcoBuf = eng?.cfdMinMcoBuffer ?? 2.0
            let grossLev = pf.equity > 0 ? pf.grossNotional / pf.equity : 0
            let capMult = pf.equity > 0 ? pf.grossNotionalCap / pf.equity : (isCfd ? (eng?.cfdMaxPortfolioLeverage ?? 5.0) : 3.0)
            let mcoLevel: Double? = pf.initialMarginUsed > 0 ? pf.equity / pf.initialMarginUsed : nil
            let mcoDetail: String = {
                if !isCfd { return "Free \(MSAFormat.usd(pf.marginFreeBook, decimals: 0))" }
                if let lvl = mcoLevel {
                    return String(format: "MCO %.1f× (min %.1f×)", lvl, mcoBuf)
                }
                return String(format: "MCO ∞ (min %.1f×)", mcoBuf)
            }()
            let mcoColor: Color = {
                guard isCfd, let lvl = mcoLevel else { return MSATheme.text }
                if lvl < mcoBuf { return MSATheme.panic }
                if lvl < mcoBuf * 1.25 { return MSATheme.anxiety }
                return MSATheme.calm
            }()

            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                MetricTile(label: "Equity", value: MSAFormat.usd(pf.equity, decimals: 0), detail: "Cash \(MSAFormat.usd(pf.cash, decimals: 0))")
                MetricTile(label: "Realized P&L", value: MSAFormat.signedUSD(pf.realizedPnl, decimals: 2), valueColor: MSATheme.signedColor(pf.realizedPnl), detail: "T-Bill +\(MSAFormat.usd(pf.cumulativeTbillInterest, decimals: 0))")
                MetricTile(label: "Unrealized", value: MSAFormat.signedUSD(pf.unrealizedPnl, decimals: 2), valueColor: MSATheme.signedColor(pf.unrealizedPnl), detail: "Fees -\(MSAFormat.usd(pf.cumulativeFees, decimals: 0))")
                MetricTile(label: isCfd ? "Init Margin (CFD)" : "Init Margin", value: MSAFormat.usd(pf.initialMarginUsed, decimals: 0), valueColor: mcoColor, detail: mcoDetail)
                MetricTile(label: "Gross Notional", value: MSAFormat.usd(pf.grossNotional, decimals: 0), detail: String(format: "%.2f× / %.1f× cap", grossLev, capMult))
                MetricTile(label: "Tactical Risk", value: MSAFormat.usd(pf.tacticalOpenRisk, decimals: 0), detail: "Cap \(MSAFormat.usd(pf.tacticalOpenRiskCap, decimals: 0))")
            }

            bookStrategySwitcher
        }
    }

    private var bookStrategySwitcher: some View {
        let activePreset = (store.snapshot?.engine.profileName ?? "balanced").lowercased()
        let canSwitch = store.supportsWeightGroups && !store.busyKeys.contains("profile:preset")

        return VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text("PRINCIPAL BOOK STRATEGY")
                    .font(.system(size: 10, weight: .bold))
                    .tracking(0.5)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                Text(store.supportsWeightGroups ? "Live switch" : "Update server to switch")
                    .font(MSATheme.mono(9.5))
                    .foregroundStyle(store.supportsWeightGroups ? MSATheme.muted : MSATheme.anxiety)
            }

            HStack(spacing: 6) {
                ForEach(["balanced", "active", "patient"], id: \.self) { p in
                    let isSel = (activePreset == p)
                    Button {
                        guard !isSel else { return }
                        MSAHaptics.selection()
                        store.selectStrategyProfilePreset(p)
                    } label: {
                        Text(p.capitalized)
                            .font(.system(size: 12, weight: .bold))
                            .foregroundStyle(isSel ? MSATheme.bg : MSATheme.text2)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 6)
                            .background(isSel ? MSATheme.calm : MSATheme.raised)
                            .clipShape(Capsule())
                            .overlay(
                                Capsule()
                                    .strokeBorder(isSel ? MSATheme.calm : MSATheme.hair, lineWidth: 1)
                            )
                    }
                    .buttonStyle(.plain)
                    .disabled(!canSwitch)
                    .opacity(canSwitch || isSel ? 1.0 : 0.5)
                }
            }
        }
        .padding(.top, 4)
    }

    @ViewBuilder
    private func openPositionsSection(_ pf: PortfolioView) -> some View {
        if pf.positions.isEmpty {
            SurfaceCard(padding: 20) {
                VStack(spacing: 6) {
                    Image(systemName: "checkmark.shield")
                        .font(.system(size: 24))
                        .foregroundStyle(MSATheme.calm)
                    Text("0 Open Positions (Flat)")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundStyle(MSATheme.text)
                    Text("Cash collateral accrues T-Bill yield while awaiting directional or tactical entry triggers.")
                        .font(.system(size: 12))
                        .foregroundStyle(MSATheme.muted)
                        .multilineTextAlignment(.center)
                }
                .frame(maxWidth: .infinity)
            }
        } else {
            ForEach(pf.positions) { pos in
                let isLong = pos.side.lowercased() == "long" || pos.qty > 0
                SurfaceCard(padding: 13, accentEdge: isLong ? MSATheme.positive : MSATheme.negative) {
                    HStack {
                        HStack(spacing: 6) {
                            Text(isLong ? "LONG" : "SHORT")
                                .font(MSATheme.mono(10.5, weight: .bold))
                                .foregroundStyle(isLong ? MSATheme.positive : MSATheme.negative)
                                .padding(.horizontal, 7)
                                .padding(.vertical, 3)
                                .background((isLong ? MSATheme.positive : MSATheme.negative).opacity(0.14))
                                .clipShape(Capsule())
                            Text("\(pos.contract) (\(pos.root))")
                                .font(MSATheme.mono(14, weight: .bold))
                                .foregroundStyle(MSATheme.text)
                            Text("×\(MSAFormat.lots(abs(pos.qty)))")
                                .font(MSATheme.mono(12.5, weight: .semibold))
                                .foregroundStyle(MSATheme.text2)
                        }
                        Spacer()
                        Text(MSAFormat.signedUSD(pos.unrealizedPnl, decimals: 2))
                            .font(MSATheme.mono(14.5, weight: .bold))
                            .foregroundStyle(MSATheme.signedColor(pos.unrealizedPnl))
                    }

                    HStack(spacing: 12) {
                        Text("Entry \(MSAFormat.price(pos.entryPrice))")
                        Text("Mark \(MSAFormat.price(pos.markPrice))")
                        Text("Stop \(MSAFormat.price(pos.stopPrice))")
                            .foregroundStyle(MSATheme.panic)
                        Spacer()
                        Text("\(pos.sleeve.uppercased()) · \(pos.hypothesis)")
                    }
                    .font(MSATheme.mono(10.5))
                    .foregroundStyle(MSATheme.muted)
                }
            }
        }
    }

    @ViewBuilder
    private func validationLedgersSection(_ pf: PortfolioView) -> some View {
        let ledgers = pf.ledgers ?? []
        SurfaceCard(padding: 14) {
            Text("PARALLEL VALIDATION & PROFILE SHADOW LEDGERS")
                .font(.system(size: 10.5, weight: .bold))
                .tracking(0.6)
                .foregroundStyle(MSATheme.muted)

            if ledgers.isEmpty {
                Text("No twin ledgers reported.")
                    .font(.system(size: 12))
                    .foregroundStyle(MSATheme.muted)
            } else {
                let activePreset = (store.snapshot?.engine.profileName ?? "balanced").lowercased()
                let canSwitch = store.supportsWeightGroups && !store.busyKeys.contains("profile:preset")

                ForEach(ledgers) { l in
                    let isPrimary = (l.id == "full_v32")
                    let rowPreset: String? = (l.id == "profile_active") ? "active" : (l.id == "profile_patient" ? "patient" : nil)
                    let isRunningRow = (rowPreset != nil && rowPreset == activePreset)

                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            HStack(spacing: 5) {
                                Text(l.label)
                                    .font(.system(size: 13, weight: (isPrimary || isRunningRow) ? .bold : .medium))
                                    .foregroundStyle((isPrimary || isRunningRow) ? MSATheme.calm : MSATheme.text)
                                    .lineLimit(1)
                                    .minimumScaleFactor(0.85)
                                if isPrimary {
                                    Text("PRIMARY · \(activePreset.uppercased())")
                                        .font(MSATheme.mono(8.5, weight: .bold))
                                        .foregroundStyle(MSATheme.calm)
                                        .padding(.horizontal, 5)
                                        .padding(.vertical, 2)
                                        .background(MSATheme.calm.opacity(0.15))
                                        .clipShape(Capsule())
                                } else if l.id == "cfd_realistic" {
                                    Text("CFD REALITY")
                                        .font(MSATheme.mono(8.5, weight: .bold))
                                        .foregroundStyle(MSATheme.info)
                                        .padding(.horizontal, 5)
                                        .padding(.vertical, 2)
                                        .background(MSATheme.info.opacity(0.15))
                                        .clipShape(Capsule())
                                } else if let preset = rowPreset {
                                    if isRunningRow {
                                        Text("RUNNING")
                                            .font(MSATheme.mono(8.5, weight: .bold))
                                            .foregroundStyle(MSATheme.calm)
                                            .padding(.horizontal, 5)
                                            .padding(.vertical, 2)
                                            .background(MSATheme.calm.opacity(0.15))
                                            .clipShape(Capsule())
                                    } else {
                                        Button {
                                            MSAHaptics.selection()
                                            store.selectStrategyProfilePreset(preset)
                                        } label: {
                                            Text("Use \(preset.capitalized)")
                                                .font(MSATheme.mono(9, weight: .bold))
                                                .foregroundStyle(MSATheme.calm)
                                                .padding(.horizontal, 7)
                                                .padding(.vertical, 2.5)
                                                .background(MSATheme.calm.opacity(0.12))
                                                .clipShape(Capsule())
                                                .overlay(Capsule().strokeBorder(MSATheme.calm.opacity(0.45), lineWidth: 1))
                                        }
                                        .buttonStyle(.plain)
                                        .disabled(!canSwitch)
                                        .opacity(canSwitch ? 1.0 : 0.45)
                                    }
                                }
                            }
                            Text("\(l.trades) trades · Max DD \(MSAFormat.pct(l.maxDdPct, decimals: 2))")
                                .font(MSATheme.mono(10.5))
                                .foregroundStyle(MSATheme.muted)
                            if l.id == "cfd_realistic" {
                                Text("CFD · 0% cash · Swap \(MSAFormat.usd(l.swapCost ?? 0, decimals: 2)) · Spread \(MSAFormat.usd(l.spreadCost ?? 0, decimals: 2)) · MCO \(l.mcoLiquidations ?? 0)")
                                    .font(MSATheme.mono(9.5))
                                    .foregroundStyle(MSATheme.info)
                            }
                        }
                        Spacer()
                        VStack(alignment: .trailing, spacing: 2) {
                            Text(MSAFormat.usd(l.equity, decimals: 2))
                                .font(MSATheme.mono(13, weight: .semibold))
                                .foregroundStyle(MSATheme.text)
                            Text(MSAFormat.signedPct(l.returnPct, decimals: 2))
                                .font(MSATheme.mono(11, weight: .semibold))
                                .foregroundStyle(MSATheme.signedColor(l.returnPct))
                        }
                    }
                    .padding(10)
                    .background((isPrimary || isRunningRow) ? MSATheme.calm.opacity(0.08) : MSATheme.raised)
                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
            }
        }
    }

    @ViewBuilder
    private var closedTradesSection: some View {
        SurfaceCard(padding: 14) {
            HStack {
                Text("CLOSED TRADES HISTORY")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.6)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                Text("\(store.trades.count) shown")
                    .font(MSATheme.mono(10.5))
                    .foregroundStyle(MSATheme.faint)
            }

            if store.trades.isEmpty {
                Text("No closed round-trip trades recorded yet in this live session.")
                    .font(.system(size: 12))
                    .foregroundStyle(MSATheme.muted)
            } else {
                ForEach(store.trades.prefix(40)) { tr in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("\(tr.side.uppercased()) \(tr.contract) ×\(MSAFormat.lots(tr.qty)) · \(tr.hypothesis)")
                                .font(MSATheme.mono(12, weight: .semibold))
                                .foregroundStyle(MSATheme.text)
                            Text("\(MSAFormat.price(tr.entryPrice)) → \(MSAFormat.price(tr.exitPrice)) · \(tr.exitReason)")
                                .font(MSATheme.mono(10.5))
                                .foregroundStyle(MSATheme.muted)
                        }
                        Spacer()
                        VStack(alignment: .trailing, spacing: 2) {
                            Text(MSAFormat.signedUSD(tr.netPnl, decimals: 2))
                                .font(MSATheme.mono(12.5, weight: .bold))
                                .foregroundStyle(MSATheme.signedColor(tr.netPnl))
                            Text(MSAFormat.shortTimestamp(tr.exitTs))
                                .font(MSATheme.mono(9.5))
                                .foregroundStyle(MSATheme.faint)
                        }
                    }
                    .padding(9)
                    .background(MSATheme.raised)
                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
            }
        }
    }

    @ViewBuilder
    private func rollsSection(_ pf: PortfolioView) -> some View {
        let rolls = pf.rolls ?? []
        SurfaceCard(padding: 14) {
            Text("CALENDAR SPREAD ROLLS")
                .font(.system(size: 10.5, weight: .bold))
                .tracking(0.6)
                .foregroundStyle(MSATheme.muted)

            if rolls.isEmpty {
                Text("No contract rolls executed yet (Total roll cost: \(MSAFormat.usd(pf.cumulativeRollCosts, decimals: 2))).")
                    .font(.system(size: 12))
                    .foregroundStyle(MSATheme.muted)
            } else {
                ForEach(rolls.suffix(30).reversed()) { r in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("\(r.fromContract) → \(r.toContract) ×\(MSAFormat.lots(r.qty))")
                                .font(MSATheme.mono(12, weight: .semibold))
                                .foregroundStyle(MSATheme.text)
                            Text("\(MSAFormat.price(r.nearExitPrice)) → \(MSAFormat.price(r.farEntryPrice)) · \(r.state)")
                                .font(MSATheme.mono(10.5))
                                .foregroundStyle(MSATheme.muted)
                        }
                        Spacer()
                        Text("Cost \(MSAFormat.usd(r.rollCostUsd, decimals: 2))")
                            .font(MSATheme.mono(11.5, weight: .semibold))
                            .foregroundStyle(MSATheme.text2)
                    }
                    .padding(9)
                    .background(MSATheme.raised)
                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
            }
        }
    }
}
