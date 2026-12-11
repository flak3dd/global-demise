import SwiftUI

struct ControlsTabView: View {
    @ObservedObject var store: ConsoleStore
    @State private var showKillConfirm = false
    @State private var showFlattenConfirm = false
    @State private var showResetBreakerSheet = false
    @AppStorage(BiometricGate.defaultsKey) private var biometricGateEnabled: Bool = true

    var body: some View {
        MSATabScroll {
            ConnectionStatusHeader(store: store)
            AuthGateBanner(store: store)

            engineMasterControlsCard

            if let br = store.snapshot?.breaker {
                circuitBreakerCard(br)
            }

            if store.pilotStatus != nil || store.burninStatus != nil {
                stage1BurnInCard
            }

            securityIslandAndAlertsCard

            strategySwitchesCard

            ProfileSlidersCard(store: store)
                .id("profile-sliders")

            auditEventsCard
        }
        .refreshable {
            await store.refreshManual()
        }
        .alert("Engage Portfolio Kill Switch?", isPresented: $showKillConfirm) {
            Button("Cancel", role: .cancel) {}
            Button("Engage Kill Switch", role: .destructive) {
                Task {
                    if await BiometricGate.authorize(reason: "Authorize Portfolio Kill Switch") {
                        store.engageKillSwitch()
                    } else {
                        store.showToast("Biometric Check Cancelled", subtitle: "Kill switch was not engaged", isError: true)
                    }
                }
            }
        } message: {
            let openCount = store.snapshot?.portfolio.positions.count ?? 0
            Text("Immediately flattens open futures contracts (\(openCount) open), sets engine to KILLED, and locks the circuit breaker until manual RESET.")
        }
        .confirmationDialog("Flatten all open paper positions?", isPresented: $showFlattenConfirm, titleVisibility: .visible) {
            Button("Flatten All Positions", role: .destructive) {
                Task {
                    if await BiometricGate.authorize(reason: "Authorize Flatten All Positions") {
                        store.flattenAllPositions()
                    } else {
                        store.showToast("Biometric Check Cancelled", subtitle: "Positions unchanged", isError: true)
                    }
                }
            }
            Button("Cancel", role: .cancel) {}
        }
        .sheet(isPresented: $showResetBreakerSheet) {
            BreakerResetSheet(store: store)
        }
    }

    // MARK: - Master Engine & Emergency Controls (#3 Biometric Guarded)

    private var engineMasterControlsCard: some View {
        let snap = store.snapshot
        let syncing = (snap == nil)
        let status = snap?.engine.status ?? ""
        let running = (status == "running" || status == "warming")
        let killed = (status == "killed")
        let accent: Color = syncing ? MSATheme.info : (killed ? MSATheme.panic : (running ? MSATheme.calm : MSATheme.anxiety))
        let runBusy = store.busyKeys.contains("engine:run")
        let killBusy = store.busyKeys.contains("engine:kill")

        return SurfaceCard(padding: 14, accentEdge: accent) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("ENGINE & EMERGENCY SWITCHES")
                        .font(.system(size: 10.5, weight: .bold))
                        .tracking(0.6)
                        .foregroundStyle(MSATheme.muted)
                    if let snap {
                        Text("Status: \(status.uppercased()) · Bars: \(snap.engine.barsProcessed.formatted())")
                            .font(MSATheme.mono(12, weight: .semibold))
                            .foregroundStyle(MSATheme.text)
                    } else {
                        HStack(spacing: 6) {
                            if store.connectionState != .offline {
                                ProgressView().controlSize(.mini).tint(MSATheme.info)
                            }
                            Text(store.connectionState == .offline ? "NO DATA · SERVER UNREACHABLE" : "SYNCING… waiting for first snapshot")
                                .font(MSATheme.mono(12, weight: .semibold))
                                .foregroundStyle(store.connectionState == .offline ? MSATheme.panic : MSATheme.info)
                        }
                    }
                }
                Spacer()
                HStack(spacing: 5) {
                    if biometricGateEnabled {
                        Image(systemName: "faceid")
                            .font(.system(size: 11, weight: .bold))
                            .foregroundStyle(MSATheme.calm)
                    }
                    Text(syncing ? "WAIT" : (store.controlsUnlocked ? "UNLOCKED" : "LOCKED"))
                        .font(MSATheme.mono(10, weight: .bold))
                        .foregroundStyle(syncing ? MSATheme.muted : (store.controlsUnlocked ? MSATheme.calm : MSATheme.anxiety))
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .background((syncing ? MSATheme.muted : (store.controlsUnlocked ? MSATheme.calm : MSATheme.anxiety)).opacity(0.14))
                .clipShape(Capsule())
            }

            // Row 1 — routine controls
            HStack(spacing: 8) {
                Button {
                    store.toggleEngineRunPause()
                } label: {
                    Label(syncing ? "Start" : (running ? "Pause" : "Start"), systemImage: running ? "pause.fill" : "play.fill")
                        .font(.system(size: 13, weight: .bold))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 10)
                        .foregroundStyle(syncing ? MSATheme.muted : MSATheme.bg)
                        .background(syncing ? MSATheme.raised2 : (running ? MSATheme.anxiety : MSATheme.calm))
                        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
                .buttonStyle(.plain)
                .disabled(syncing || killed || runBusy)
                .opacity(syncing ? 0.45 : 1)
                .redacted(reason: syncing ? .placeholder : [])

                Button {
                    showFlattenConfirm = true
                } label: {
                    Label("Flatten", systemImage: "arrow.down.right.and.arrow.up.left")
                        .font(.system(size: 13, weight: .semibold))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 10)
                        .foregroundStyle(syncing ? MSATheme.muted : MSATheme.text)
                        .background(MSATheme.raised2)
                        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 8, style: .continuous)
                                .strokeBorder(MSATheme.hairStrong, lineWidth: 1)
                        )
                }
                .buttonStyle(.plain)
                .disabled(syncing || store.busyKeys.contains("engine:flatten"))
                .opacity(syncing ? 0.45 : 1)
                .redacted(reason: syncing ? .placeholder : [])
            }

            // Danger zone — Kill is physically separated and requires press-and-hold
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 6) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 10, weight: .bold))
                    Text("DANGER ZONE")
                        .font(.system(size: 10, weight: .heavy))
                        .tracking(0.8)
                    Spacer()
                    Text(killed ? "Engine killed · reset breaker to resume" : "Hold 0.8 s → confirm → Face ID")
                        .font(MSATheme.mono(9.5, weight: .medium))
                        .foregroundStyle(MSATheme.muted)
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)
                }
                .foregroundStyle(MSATheme.kill)

                HoldToConfirmButton(
                    title: killed ? "Engine Killed" : "Hold to Kill All Trading",
                    holdingTitle: "Keep holding to arm Kill…",
                    systemImage: "xmark.octagon.fill",
                    tint: MSATheme.kill,
                    duration: 0.8,
                    isEnabled: !syncing && !killed && !killBusy
                ) {
                    if store.controlsUnlocked {
                        showKillConfirm = true
                    } else {
                        store.showServerSheet = true
                    }
                }
                .accessibilityIdentifier("kill-hold-button")
            }
            .padding(10)
            .background(MSATheme.kill.opacity(0.06))
            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(MSATheme.kill.opacity(0.35), style: StrokeStyle(lineWidth: 1, dash: [4, 3]))
            )
            .padding(.top, 4)
        }
    }

    // MARK: - Stage 1 Infrastructure Scope & 20-Session IBKR Paper Burn-In

    private var stage1BurnInCard: some View {
        let pilot = store.pilotStatus
        let lim = pilot?.activeLimits
        let bi = store.burninStatus ?? pilot?.burnin
        let stageNum = lim?.stage ?? bi?.pilotStage ?? 1
        let stageName = lim?.name ?? bi?.pilotName ?? "STAGE_1_MICRO_PILOT"
        let purpose = lim?.purpose ?? pilot?.stagePurpose ?? bi?.pilotPurpose ?? ""
        let isInfraOnly = purpose.uppercased().contains("INFRASTRUCTURE_ONLY")
        let biState = bi?.status ?? "NOT_STARTED"
        let credited = bi?.sessionsCredited ?? 0
        let target = bi?.sessionsTarget ?? 20
        let drillsPassed = bi?.killDrillsPassed ?? 0
        let drillsReq = bi?.killDrillsRequired ?? 4
        let halts = bi?.halts ?? 0
        let maxHalts = bi?.maxHalts ?? 3
        let busy = store.busyKeys.contains("burnin:action")
        let statusColor: Color = {
            switch biState {
            case "PASSED": return MSATheme.calm
            case "FAILED", "HALTED_PENDING_RCA": return MSATheme.panic
            case "IN_PROGRESS": return MSATheme.info
            default: return MSATheme.muted
            }
        }()
        let rootsStr = (lim?.allowedRoots?.isEmpty == false) ? (lim?.allowedRoots?.joined(separator: " / ") ?? "CL / GC") : "All 8"

        return SurfaceCard(padding: 14, accentEdge: isInfraOnly ? MSATheme.anxiety : statusColor) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("STAGE \(stageNum) PILOT & 20-SESSION IBKR BURN-IN")
                        .font(.system(size: 10.5, weight: .bold))
                        .tracking(0.6)
                        .foregroundStyle(MSATheme.muted)
                    Text(stageName)
                        .font(MSATheme.mono(12, weight: .semibold))
                        .foregroundStyle(MSATheme.text)
                }
                Spacer()
                Text(biState.replacingOccurrences(of: "_", with: " "))
                    .font(MSATheme.mono(9.5, weight: .bold))
                    .foregroundStyle(statusColor)
                    .padding(.horizontal, 7)
                    .padding(.vertical, 3)
                    .background(statusColor.opacity(0.15))
                    .clipShape(Capsule())
            }

            if isInfraOnly {
                HStack(spacing: 6) {
                    Text("INFRASTRUCTURE ONLY")
                        .font(MSATheme.mono(9, weight: .bold))
                        .foregroundStyle(MSATheme.anxiety)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(MSATheme.anxiety.opacity(0.16))
                        .clipShape(Capsule())
                    Text("\(rootsStr) · \(lim?.maxContractsPerRoot ?? 1)/root · \(lim?.maxTotalOpenContracts ?? 2) total lots · \(MSAFormat.usd(lim?.maxEffectiveEquityUsd ?? 25_000, decimals: 0)) cap")
                        .font(MSATheme.mono(10))
                        .foregroundStyle(MSATheme.text2)
                        .lineLimit(1)
                        .minimumScaleFactor(0.78)
                }
                Text("Validates broker order routing, reconciliation, audit & kill-switch — NOT alpha or copper diversification. Adding MHG requires a signed lot-cap review.")
                    .font(.system(size: 11))
                    .foregroundStyle(MSATheme.muted)
            }

            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                MetricTile(
                    label: "Sessions",
                    value: "\(credited)/\(target)",
                    valueColor: biState == "PASSED" ? MSATheme.calm : MSATheme.text,
                    detail: "\(bi?.sessionsPassed ?? 0) pass · \(bi?.sessionsExcused ?? 0) exc"
                )
                MetricTile(
                    label: "Kill Drills",
                    value: "\(drillsPassed)/\(drillsReq)",
                    detail: "< 2,000 ms"
                )
                MetricTile(
                    label: "Halts",
                    value: "\(halts)/\(maxHalts)",
                    valueColor: halts > 0 ? MSATheme.panic : MSATheme.calm,
                    detail: "3 halts = FAIL"
                )
            }

            if let dig = bi?.thresholdsDigest, !dig.isEmpty {
                Text("Frozen thresholds (\(bi?.sandbox ?? "ibkr_paper")): sha256 \(dig.prefix(16))…")
                    .font(MSATheme.mono(9.5))
                    .foregroundStyle(MSATheme.muted)
            } else {
                Text("Requires paid CME non-pro Level 1 real-time data on IBKR Paper (delayed 15m data fails pre-market gate).")
                    .font(.system(size: 10.5))
                    .foregroundStyle(MSATheme.muted)
            }

            HStack(spacing: 8) {
                if biState == "NOT_STARTED" || biState == "FAILED" {
                    Button {
                        MSAHaptics.selection()
                        store.startBurnInRun()
                    } label: {
                        Text(busy ? "Starting…" : "Start 20-Session Run")
                            .font(MSATheme.mono(11, weight: .bold))
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 8)
                            .foregroundStyle(MSATheme.bg)
                            .background(MSATheme.info)
                            .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                    }
                    .buttonStyle(.plain)
                    .disabled(busy)
                } else if biState == "IN_PROGRESS" {
                    Button {
                        MSAHaptics.selection()
                        store.runBurnInPremarketToday()
                    } label: {
                        Text(busy ? "Checking…" : "Run Pre-Market Check")
                            .font(MSATheme.mono(11, weight: .bold))
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 8)
                            .foregroundStyle(MSATheme.bg)
                            .background(MSATheme.calm)
                            .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                    }
                    .buttonStyle(.plain)
                    .disabled(busy)
                } else if biState == "PASSED" {
                    Button {
                        MSAHaptics.selection()
                        store.generateBurnInSignedReport()
                    } label: {
                        Text(busy ? "Signing…" : "Signed Audit Report")
                            .font(MSATheme.mono(11, weight: .bold))
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 8)
                            .foregroundStyle(MSATheme.bg)
                            .background(MSATheme.calm)
                            .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                    }
                    .buttonStyle(.plain)
                    .disabled(busy)
                }
            }
        }
    }

    // MARK: - Biometrics (#3), Live Activity (#1) & Alert Notifications (#6)

    private var securityIslandAndAlertsCard: some View {
        SurfaceCard(padding: 14, accentEdge: MSATheme.info) {
            HStack {
                Text("IOS SECURITY, DYNAMIC ISLAND & ALERTS")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.5)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                Button("Test Push") {
                    MSAHaptics.impact()
                    store.sendServerTestAlert()
                }
                .font(MSATheme.mono(10, weight: .bold))
                .foregroundStyle(MSATheme.info)
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .background(MSATheme.info.opacity(0.15))
                .clipShape(Capsule())
            }

            // Face ID Gate Toggle
            compactToggleRow(
                icon: "faceid",
                title: "Face ID Gate on Destructive Actions",
                subtitle: "\(BiometricGate.hardwareSummary) · Guards Kill, Flatten, Reset & Token",
                isOn: $biometricGateEnabled
            )

            // Dynamic Island & Lock Screen Live Activity Toggle
            compactToggleRow(
                icon: "platter.filled.top.iphone",
                title: "Dynamic Island & Lock Screen Live Activity",
                subtitle: store.liveActivity.statusNote ?? "Pins live P&L, regime & breaker state when backgrounded",
                isOn: Binding(
                    get: { store.liveActivity.isActive },
                    set: { _ in
                        MSAHaptics.impact()
                        store.liveActivity.toggle(with: store.snapshot, serverName: store.preset.shortBadgeLabel)
                    }
                )
            )

            Divider().overlay(MSATheme.hair)

            // Alert Notification Channels (stale_feed, breaker, rolls, disaster stops, CUSUM drift + fills/regime/fleet)
            Text(store.alerts.apnsStatusText)
                .font(MSATheme.mono(10))
                .foregroundStyle(MSATheme.muted)

            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                miniAlertPill(
                    label: "Stale Feed",
                    icon: "antenna.radiowaves.left.and.right.slash",
                    isOn: Binding(get: { store.alerts.notifyStaleFeed }, set: { store.alerts.notifyStaleFeed = $0; store.alerts.requestPermission() })
                )
                miniAlertPill(
                    label: "Breaker",
                    icon: "shield.lefthalf.filled",
                    isOn: Binding(get: { store.alerts.notifyBreaker }, set: { store.alerts.notifyBreaker = $0; store.alerts.requestPermission() })
                )
                miniAlertPill(
                    label: "Rolls ≤3d",
                    icon: "arrow.triangle.2.circlepath",
                    isOn: Binding(get: { store.alerts.notifyUpcomingRolls }, set: { store.alerts.notifyUpcomingRolls = $0; store.alerts.requestPermission() })
                )
                miniAlertPill(
                    label: "Disaster Stops",
                    icon: "exclamationmark.octagon.fill",
                    isOn: Binding(get: { store.alerts.notifyDisasterStops }, set: { store.alerts.notifyDisasterStops = $0; store.alerts.requestPermission() })
                )
                miniAlertPill(
                    label: "CUSUM Drift",
                    icon: "chart.line.uptrend.xyaxis",
                    isOn: Binding(get: { store.alerts.notifyCusumDrift }, set: { store.alerts.notifyCusumDrift = $0; store.alerts.requestPermission() })
                )
                miniAlertPill(
                    label: "Order Fills",
                    icon: "bolt.fill",
                    isOn: Binding(get: { store.alerts.notifyFills }, set: { store.alerts.notifyFills = $0; store.alerts.requestPermission() })
                )
                miniAlertPill(
                    label: "Panic Flips",
                    icon: "waveform.path.ecg",
                    isOn: Binding(get: { store.alerts.notifyRegimePanic }, set: { store.alerts.notifyRegimePanic = $0; store.alerts.requestPermission() })
                )
                miniAlertPill(
                    label: "GX10 Fleet",
                    icon: "server.rack",
                    isOn: Binding(get: { store.alerts.notifyFleetHealth }, set: { store.alerts.notifyFleetHealth = $0; store.alerts.requestPermission() })
                )
            }
        }
    }

    private func compactToggleRow(icon: String, title: String, subtitle: String, isOn: Binding<Bool>) -> some View {
        HStack(spacing: 10) {
            Image(systemName: icon)
                .font(.system(size: 15, weight: .semibold))
                .foregroundStyle(MSATheme.calm)
                .frame(width: 24)
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.system(size: 12.5, weight: .semibold))
                    .foregroundStyle(MSATheme.text)
                Text(subtitle)
                    .font(.system(size: 10.5))
                    .foregroundStyle(MSATheme.muted)
                    .lineLimit(2)
            }
            Spacer(minLength: 6)
            Toggle("", isOn: isOn)
                .labelsHidden()
                .tint(MSATheme.calm)
        }
        .padding(9)
        .background(MSATheme.raised)
        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
    }

    private func miniAlertPill(label: String, icon: String, isOn: Binding<Bool>) -> some View {
        Button {
            MSAHaptics.selection()
            isOn.wrappedValue.toggle()
        } label: {
            HStack(spacing: 6) {
                Image(systemName: icon)
                    .font(.system(size: 11, weight: .bold))
                    .foregroundStyle(isOn.wrappedValue ? MSATheme.calm : MSATheme.faint)
                Text(label)
                    .font(.system(size: 11.5, weight: .semibold))
                    .foregroundStyle(isOn.wrappedValue ? MSATheme.text : MSATheme.muted)
                Spacer()
                Text(isOn.wrappedValue ? "ON" : "OFF")
                    .font(MSATheme.mono(9.5, weight: .bold))
                    .foregroundStyle(isOn.wrappedValue ? MSATheme.calm : MSATheme.faint)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 8)
            .background(isOn.wrappedValue ? MSATheme.calm.opacity(0.12) : MSATheme.raised)
            .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .strokeBorder(isOn.wrappedValue ? MSATheme.calm.opacity(0.4) : MSATheme.hair, lineWidth: 1)
            )
        }
        .buttonStyle(.plain)
    }

    // MARK: - Circuit Breaker Status

    private func circuitBreakerCard(_ br: BreakerView) -> some View {
        let color = MSATheme.breakerColor(br.state)
        let needsReset = (br.state == "locked" || br.state == "halted" || store.snapshot?.engine.status == "killed")
        return SurfaceCard(padding: 14, accentEdge: color) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("PORTFOLIO CIRCUIT BREAKER")
                        .font(.system(size: 10.5, weight: .bold))
                        .tracking(0.6)
                        .foregroundStyle(MSATheme.muted)
                    Text("\(br.state.uppercased()) · Risk Scale (M_CB) ×\(String(format: "%.2f", br.riskScale))")
                        .font(MSATheme.mono(12.5, weight: .bold))
                        .foregroundStyle(color)
                }
                Spacer()
                if needsReset {
                    Button("Reset…") {
                        showResetBreakerSheet = true
                    }
                    .font(.system(size: 12, weight: .bold))
                    .foregroundStyle(MSATheme.bg)
                    .padding(.horizontal, 11)
                    .padding(.vertical, 6)
                    .background(MSATheme.anxiety)
                    .clipShape(Capsule())
                }
            }

            HStack(spacing: 8) {
                MetricTile(label: "20d Drawdown", value: MSAFormat.pct(br.dd20d * 100, decimals: 2), detail: "Halt \(MSAFormat.pct(br.haltDd20d * 100, decimals: 0))")
                MetricTile(label: "HWM Drawdown", value: MSAFormat.pct(br.ddHwm * 100, decimals: 2), detail: "Lock \(MSAFormat.pct(br.lockDdHwm * 100, decimals: 0))")
                MetricTile(label: "Daily DD", value: MSAFormat.pct(br.ddDaily * 100, decimals: 2), detail: br.dailyStopped ? "STOPPED" : "Stop \(MSAFormat.pct(br.dailyLossStop * 100, decimals: 1))")
            }
        }
    }

    // MARK: - Trading Rules & Strategy Switches (H1–H6)

    private var strategySwitchesCard: some View {
        let syncing = store.isSyncing
        let hyps = store.snapshot?.hypotheses ?? []
        let enabledCount = hyps.filter(\.enabled).count
        return SurfaceCard(padding: 14) {
            HStack {
                Text("TRADING RULES & STRATEGY SWITCHES (H1–H6)")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.5)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                Text(syncing ? "SYNCING…" : "\(enabledCount)/\(hyps.count) ON")
                    .font(MSATheme.mono(10.5, weight: .bold))
                    .foregroundStyle(syncing ? MSATheme.info : MSATheme.calm)
            }

            if syncing {
                ForEach(0..<3, id: \.self) { _ in
                    HStack(alignment: .top, spacing: 10) {
                        VStack(alignment: .leading, spacing: 4) {
                            Text("H0 Placeholder strategy rule")
                                .font(.system(size: 13, weight: .semibold))
                            Text("Waiting for the engine snapshot before switches can be changed.")
                                .font(.system(size: 11.5))
                        }
                        Spacer(minLength: 6)
                        Toggle("", isOn: .constant(false))
                            .labelsHidden()
                            .disabled(true)
                    }
                    .foregroundStyle(MSATheme.muted)
                    .redacted(reason: .placeholder)
                    .padding(10)
                    .background(MSATheme.raised)
                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
            }

            ForEach(hyps) { hyp in
                let busy = store.busyKeys.contains("hyp:\(hyp.id)")
                HStack(alignment: .top, spacing: 10) {
                    VStack(alignment: .leading, spacing: 4) {
                        HStack(spacing: 6) {
                            Text(hyp.id)
                                .font(MSATheme.mono(12, weight: .bold))
                                .foregroundStyle(MSATheme.calm)
                            Text(hyp.name)
                                .font(.system(size: 13, weight: .semibold))
                                .foregroundStyle(MSATheme.text)
                            if hyp.researchOnly {
                                Text("RESEARCH LOCK")
                                    .font(MSATheme.mono(8.5, weight: .bold))
                                    .foregroundStyle(MSATheme.anxiety)
                                    .padding(.horizontal, 5)
                                    .padding(.vertical, 2)
                                    .background(MSATheme.anxiety.opacity(0.14))
                                    .clipShape(Capsule())
                            }
                        }
                        Text(hyp.description)
                            .font(.system(size: 11.5))
                            .foregroundStyle(MSATheme.muted)
                            .fixedSize(horizontal: false, vertical: true)
                        Text("\(hyp.action) · \(hyp.track)")
                            .font(MSATheme.mono(10))
                            .foregroundStyle(MSATheme.faint)
                    }

                    Spacer(minLength: 6)

                    if hyp.isLocked {
                        Text("LOCK")
                            .font(MSATheme.mono(10.5, weight: .bold))
                            .foregroundStyle(MSATheme.faint)
                            .padding(.horizontal, 9)
                            .padding(.vertical, 6)
                            .background(MSATheme.raised2)
                            .clipShape(Capsule())
                    } else {
                        Toggle(
                            "",
                            isOn: Binding(
                                get: { hyp.enabled },
                                set: { _ in store.toggleHypothesis(hyp) }
                            )
                        )
                        .labelsHidden()
                        .tint(MSATheme.calm)
                        .disabled(busy)
                    }
                }
                .padding(10)
                .background(MSATheme.raised)
                .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
            }
        }
    }

    // MARK: - Live Operator Audit Log

    private var auditEventsCard: some View {
        SurfaceCard(padding: 14) {
            HStack {
                Text("SYSTEM ACTIVITY & OPERATOR AUDIT")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.6)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                Text("\(store.events.count) events")
                    .font(MSATheme.mono(10.5))
                    .foregroundStyle(MSATheme.faint)
            }

            if store.events.isEmpty {
                Text("No audit events loaded.")
                    .font(.system(size: 12))
                    .foregroundStyle(MSATheme.muted)
            } else {
                ForEach(store.events.prefix(20)) { ev in
                    HStack(alignment: .top, spacing: 8) {
                        Circle()
                            .fill(eventColor(ev.level))
                            .frame(width: 6, height: 6)
                            .padding(.top, 5)
                        VStack(alignment: .leading, spacing: 2) {
                            HStack {
                                Text(ev.kind.uppercased())
                                    .font(MSATheme.mono(10, weight: .bold))
                                    .foregroundStyle(eventColor(ev.level))
                                Spacer()
                                Text(MSAFormat.shortTimestamp(ev.ts))
                                    .font(MSATheme.mono(9.5))
                                    .foregroundStyle(MSATheme.faint)
                            }
                            Text(ev.message)
                                .font(.system(size: 11.5))
                                .foregroundStyle(MSATheme.text2)
                        }
                    }
                    .padding(8)
                    .background(MSATheme.raised)
                    .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                }
            }
        }
    }

    private func eventColor(_ level: String) -> Color {
        switch level.lowercased() {
        case "error": return MSATheme.panic
        case "warn": return MSATheme.anxiety
        case "trade": return MSATheme.calm
        default: return MSATheme.info
        }
    }
}

struct BreakerResetSheet: View {
    @ObservedObject var store: ConsoleStore
    @Environment(\.dismiss) private var dismiss
    @State private var confirmText: String = ""
    @State private var reviewer: String = "operator"
    @State private var note: String = ""

    var body: some View {
        NavigationStack {
            Form {
                Section("Acknowledgement") {
                    TextField("Type RESET to confirm", text: $confirmText)
                        .textInputAutocapitalization(.characters)
                        .autocorrectionDisabled()
                    TextField("Reviewer", text: $reviewer)
                    TextField("Audit note (optional)", text: $note)
                }
                Section {
                    Button("Authorize & Reset Breaker to Probation") {
                        Task {
                            guard await BiometricGate.authorize(reason: "Authorize Circuit Breaker Reset") else {
                                store.showToast("Biometric Check Cancelled", subtitle: "Breaker remains locked", isError: true)
                                return
                            }
                            if await store.resetCircuitBreaker(reviewer: reviewer, note: note) {
                                dismiss()
                            }
                        }
                    }
                    .disabled(confirmText.trimmingCharacters(in: .whitespaces) != "RESET")
                }
            }
            .navigationTitle("Reset Circuit Breaker")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
            }
        }
        .preferredColorScheme(.dark)
    }
}
