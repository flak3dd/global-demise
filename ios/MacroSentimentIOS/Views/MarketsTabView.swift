import SwiftUI

struct MarketsTabView: View {
    @ObservedObject var store: ConsoleStore
    @State private var sectorFilter: String = "all"
    @State private var detailCommodity: CommoditySnapshot?

    private let sectors: [(String, String)] = [
        ("all", "All 8"),
        ("energy", "Energy"),
        ("metals", "Metals"),
        ("grains", "Grains"),
    ]

    private var filteredCommodities: [CommoditySnapshot] {
        let all = store.orderedCommodities
        if sectorFilter == "all" { return all }
        return all.filter { $0.sector.lowercased() == sectorFilter }
    }

    var body: some View {
        MSATabScroll {
            ConnectionStatusHeader(store: store)
            AuthGateBanner(store: store)

            // Sector Filter + Active summary
            HStack {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(sectors, id: \.0) { key, title in
                            let selected = (sectorFilter == key)
                            Button {
                                sectorFilter = key
                                MSAHaptics.selection()
                            } label: {
                                Text(title)
                                    .font(.system(size: 12, weight: .semibold))
                                    .foregroundStyle(selected ? MSATheme.bg : MSATheme.text2)
                                    .padding(.horizontal, 12)
                                    .padding(.vertical, 6)
                                    .background(selected ? MSATheme.calm : MSATheme.panel)
                                    .clipShape(Capsule())
                                    .overlay(
                                        Capsule()
                                            .strokeBorder(selected ? MSATheme.calm : MSATheme.hair, lineWidth: 1)
                                    )
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }

                Spacer(minLength: 6)

                let activeCount = store.orderedCommodities.filter(\.activeTrading).count
                Text("\(activeCount)/\(store.orderedCommodities.count) TRADING")
                    .font(MSATheme.mono(10.5, weight: .bold))
                    .foregroundStyle(MSATheme.calm)
            }

            ForEach(filteredCommodities) { comm in
                commodityCard(comm)
            }
        }
        .refreshable {
            await store.refreshManual()
        }
        .sheet(item: $detailCommodity) { comm in
            CommodityDetailSheet(store: store, root: comm.root)
        }
    }

    private func commodityCard(_ comm: CommoditySnapshot) -> some View {
        let regimeColor = MSATheme.regimeColor(comm.regime.state)
        return SurfaceCard(padding: 13, accentEdge: comm.activeTrading ? regimeColor : nil) {
            HStack(alignment: .top, spacing: 10) {
                Button {
                    store.selectMarket(comm.root)
                    detailCommodity = comm
                } label: {
                    VStack(alignment: .leading, spacing: 5) {
                        HStack(spacing: 7) {
                            Text(comm.root)
                                .font(MSATheme.mono(15, weight: .bold))
                                .foregroundStyle(MSATheme.text)
                            Text(CommodityUniverse.friendly(comm.root, fallback: comm.name))
                                .font(.system(size: 13.5, weight: .semibold))
                                .foregroundStyle(MSATheme.text2)
                            RegimePill(state: comm.regime.state)
                        }

                        HStack(spacing: 10) {
                            Text(MSAFormat.price(comm.displayPrice, tick: comm.tick))
                                .font(MSATheme.mono(16, weight: .bold))
                                .foregroundStyle(MSATheme.text)
                            Text(MSAFormat.signedPct(comm.changePct))
                                .font(MSATheme.mono(12, weight: .semibold))
                                .foregroundStyle(MSATheme.signedColor(comm.changePct))
                            Text("\(comm.execSymbol) · \(comm.displayContract)")
                                .font(MSATheme.mono(11))
                                .foregroundStyle(MSATheme.muted)
                        }
                    }
                }
                .buttonStyle(.plain)

                Spacer(minLength: 4)

                ExecutionSwitchButton(
                    isTrading: comm.activeTrading,
                    compact: true,
                    isBusy: store.busyKeys.contains("comm:\(comm.root)")
                ) {
                    store.toggleCommodityTrading(comm.root)
                }
            }

            Divider().overlay(MSATheme.hair)

            Button {
                store.selectMarket(comm.root)
                detailCommodity = comm
            } label: {
                HStack(spacing: 12) {
                    statPair("Dir D", MSAFormat.signed(comm.direction, decimals: 2), color: MSATheme.signedColor(comm.direction))
                    statPair("Fear F̃", MSAFormat.signed(comm.fTilde, decimals: 2), color: comm.fTilde > 0.5 ? MSATheme.panic : MSATheme.text2)
                    statPair("Greed G̃", MSAFormat.signed(comm.gTilde, decimals: 2), color: comm.gTilde > 0.5 ? MSATheme.euphoria : MSATheme.text2)
                    statPair("Held / Tgt", "\(MSAFormat.lots(comm.heldContracts)) / \(MSAFormat.lots(comm.targetContracts))", color: comm.heldContracts != 0 ? MSATheme.calm : MSATheme.text2)
                    Spacer()
                    Image(systemName: "chevron.right")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(MSATheme.faint)
                }
            }
            .buttonStyle(.plain)
        }
    }

    private func statPair(_ label: String, _ value: String, color: Color) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label.uppercased())
                .font(.system(size: 9, weight: .semibold))
                .foregroundStyle(MSATheme.faint)
            Text(value)
                .font(MSATheme.mono(11.5, weight: .semibold))
                .foregroundStyle(color)
        }
    }
}

// MARK: - Deep-Dive Commodity Sheet (Curve, Signals Gate, COT/Vol, GROK Outlook)

struct CommodityDetailSheet: View {
    @ObservedObject var store: ConsoleStore
    let root: String
    @Environment(\.dismiss) private var dismiss
    @State private var outlook: OutlookView?

    private var comm: CommoditySnapshot? {
        store.snapshot?.commodities[root]
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                if let comm {
                    VStack(spacing: 12) {
                        SurfaceCard(padding: 14, accentEdge: MSATheme.regimeColor(comm.regime.state)) {
                            HStack {
                                VStack(alignment: .leading, spacing: 4) {
                                    Text("\(comm.name) (\(comm.root))")
                                        .font(.system(size: 17, weight: .bold))
                                        .foregroundStyle(MSATheme.text)
                                    Text("Exec \(comm.execSymbol) · Contract \(comm.displayContract) · Roll \(comm.rollDate) (\(comm.daysToRoll)d)")
                                        .font(MSATheme.mono(11))
                                        .foregroundStyle(MSATheme.muted)
                                }
                                Spacer()
                                ExecutionSwitchButton(
                                    isTrading: comm.activeTrading,
                                    compact: false,
                                    isBusy: store.busyKeys.contains("comm:\(comm.root)")
                                ) {
                                    store.toggleCommodityTrading(comm.root)
                                }
                            }

                            HStack(spacing: 8) {
                                MetricTile(label: "Last", value: MSAFormat.price(comm.displayPrice, tick: comm.tick), detail: MSAFormat.signedPct(comm.changePct))
                                MetricTile(label: "IV30", value: String(format: "%.1f%%", comm.iv30Pct), detail: comm.iv30Standin ? "RV Stand-in" : "Options IV")
                                MetricTile(label: "COT Rank", value: comm.cotPctRank != nil ? String(format: "%.0f%%", (comm.cotPctRank ?? 0) * 100) : "—", detail: comm.cotMmNetPctOi != nil ? String(format: "MM %.1f%%", comm.cotMmNetPctOi ?? 0) : "PIT Gated")
                            }
                        }

                        if let sigs = comm.signals, !sigs.isEmpty {
                            SurfaceCard(padding: 14) {
                                HStack {
                                    Text("PRE-TRADE SENTIMENT GATE")
                                        .font(.system(size: 10.5, weight: .bold))
                                        .tracking(0.6)
                                        .foregroundStyle(MSATheme.muted)
                                    Spacer()
                                    let ok = comm.signalsOk ?? true
                                    Text(ok ? "ALL FRESH" : "GATED")
                                        .font(MSATheme.mono(10, weight: .bold))
                                        .foregroundStyle(ok ? MSATheme.calm : MSATheme.anxiety)
                                }
                                ForEach(sigs.keys.sorted(), id: \.self) { key in
                                    if let s = sigs[key] {
                                        HStack {
                                            Circle()
                                                .fill(s.status == "ok" ? MSATheme.calm : (s.status == "n/a" ? MSATheme.faint : MSATheme.anxiety))
                                                .frame(width: 6, height: 6)
                                            Text(key)
                                                .font(MSATheme.mono(11.5))
                                                .foregroundStyle(MSATheme.text2)
                                            Spacer()
                                            Text(s.status.uppercased())
                                                .font(MSATheme.mono(10.5, weight: .bold))
                                                .foregroundStyle(s.status == "ok" ? MSATheme.calm : MSATheme.muted)
                                        }
                                    }
                                }
                            }
                        }

                        if let ec = comm.edgeCost {
                            SurfaceCard(padding: 14, accentEdge: ec.suppressed ? MSATheme.panic : (ec.clearsFriction ? MSATheme.calm : MSATheme.anxiety)) {
                                HStack {
                                    Text("PRE-TRADE EDGE VS COST · \(ec.action)")
                                        .font(.system(size: 10.5, weight: .bold))
                                        .tracking(0.6)
                                        .foregroundStyle(MSATheme.muted)
                                    Spacer()
                                    Text(ec.suppressed ? "AUTO-SUPPRESSED" : (ec.clearsFriction ? "CLEARS FRICTION" : "BELOW COST"))
                                        .font(MSATheme.mono(9.5, weight: .bold))
                                        .foregroundStyle(ec.suppressed ? MSATheme.panic : (ec.clearsFriction ? MSATheme.calm : MSATheme.anxiety))
                                }
                                HStack(spacing: 8) {
                                    MetricTile(
                                        label: "Gross Edge",
                                        value: String(format: "+%.2ft", ec.expectedEdgeTicks),
                                        detail: MSAFormat.usd(ec.expectedEdgeUsd, decimals: 2)
                                    )
                                    MetricTile(
                                        label: ec.marginModel == "cfd" ? "Spread + Swap + Slip" : "Comm + Slip",
                                        value: String(format: "-%.2ft", ec.totalCostTicks),
                                        detail: ec.marginModel == "cfd"
                                            ? String(
                                                format: "Sp %.1ft · Sw %.1ft · Sl %.1ft",
                                                ec.spreadTicks ?? 0,
                                                ec.financingTicks ?? 0,
                                                ec.slippageTicks
                                            )
                                            : String(format: "%.1ft + %.1ft", ec.commissionTicks, ec.slippageTicks)
                                    )
                                    MetricTile(
                                        label: "Net Edge",
                                        value: String(format: "%+.2ft", ec.netEdgeTicks),
                                        detail: MSAFormat.signedUSD(ec.netEdgeUsd)
                                    )
                                }
                            }
                        }

                        if let out = outlook ?? (store.selectedOutlook?.root == root ? store.selectedOutlook : nil) {
                            SurfaceCard(padding: 14) {
                                HStack {
                                    Text("GROK PRICE OUTLOOK CONE")
                                        .font(.system(size: 10.5, weight: .bold))
                                        .tracking(0.6)
                                        .foregroundStyle(MSATheme.muted)
                                    Spacer()
                                    if let cal = out.calibration, cal.probabilityTrusted, let pCal = out.pUpCalibrated {
                                        Text("Cal P↑ \(String(format: "%.0f%%", pCal * 100)) · BSS \(String(format: "%+.2f", cal.bssVsCoin ?? 0))")
                                            .font(MSATheme.mono(10.5, weight: .semibold))
                                            .foregroundStyle(MSATheme.calm)
                                    } else {
                                        Text("P↑ Stripped · Vol \(String(format: "%.1f%%", out.volAnnPct))")
                                            .font(MSATheme.mono(10.5, weight: .semibold))
                                            .foregroundStyle(MSATheme.anxiety)
                                    }
                                }

                                ForEach(out.horizons) { h in
                                    VStack(alignment: .leading, spacing: 4) {
                                        HStack {
                                            Text(h.horizon.uppercased())
                                                .font(MSATheme.mono(11.5, weight: .bold))
                                                .foregroundStyle(MSATheme.text)
                                            Text("(\(h.days)d · ±\(String(format: "%.1f%%", h.sdPct)))")
                                                .font(MSATheme.mono(10.5))
                                                .foregroundStyle(MSATheme.muted)
                                            Spacer()
                                            Text("Mid \(MSAFormat.price(h.mid, tick: comm.tick))")
                                                .font(MSATheme.mono(11.5, weight: .semibold))
                                                .foregroundStyle(MSATheme.info)
                                        }
                                        HStack {
                                            Text("68%: \(MSAFormat.price(h.lo68, tick: comm.tick)) – \(MSAFormat.price(h.hi68, tick: comm.tick))")
                                            Spacer()
                                            Text("95%: \(MSAFormat.price(h.lo95, tick: comm.tick)) – \(MSAFormat.price(h.hi95, tick: comm.tick))")
                                        }
                                        .font(MSATheme.mono(10))
                                        .foregroundStyle(MSATheme.muted)
                                    }
                                    .padding(9)
                                    .background(MSATheme.raised)
                                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                                }
                            }
                        }
                    }
                    .padding(14)
                }
            }
            .background(MSATheme.bg.ignoresSafeArea())
            .navigationTitle("\(root) Details")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("Done") { dismiss() }
                }
            }
            .task {
                if let api = store.client {
                    outlook = try? await api.outlook(root: root)
                }
            }
        }
        .preferredColorScheme(.dark)
    }
}
