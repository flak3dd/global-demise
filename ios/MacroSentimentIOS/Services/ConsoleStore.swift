import Combine
import Foundation
import SwiftUI
import WidgetKit

enum StreamConnectionState: String, Equatable, Sendable {
    case connecting
    case live
    case readOnlyAuthRequired
    case reconnecting
    case offline
}

struct ToastItem: Identifiable, Equatable, Sendable {
    let id = UUID()
    let title: String
    let subtitle: String?
    let isError: Bool
}

@MainActor
final class ConsoleStore: ObservableObject {
    // MARK: - Server & Auth State
    @Published var preset: ServerPreset
    @Published var apiToken: String
    @Published var showServerSheet: Bool = false

    // MARK: - Live Console State
    @Published private(set) var connectionState: StreamConnectionState = .connecting
    @Published private(set) var lastConnectionError: String?
    @Published var selectedRoot: String = "CL"
    @Published private(set) var snapshot: StateSnapshot?
    @Published private(set) var equityHistory: EquityHistory?
    @Published private(set) var bars: [BarPoint] = []
    @Published private(set) var ticks: [TickPoint] = []
    @Published private(set) var fills: [FillView] = []
    @Published private(set) var events: [EventView] = []
    @Published private(set) var trades: [TradeView] = []
    @Published private(set) var conflictsResponse: ConflictsResponse?
    @Published private(set) var selectedOutlook: OutlookView?
    /// Wall-clock time of the last message / snapshot received from the console server (drives STALE badge).
    @Published private(set) var lastServerUpdate: Date?
    /// Bumped whenever a profile write settles (success or rollback) so the slider card re-syncs to server truth.
    @Published private(set) var profileSyncToken: Int = 0
    private var queuedProfileWeights: (weights: [String: Double], rebalance: Bool, locked: Set<String>)?

    // MARK: - GX10 Fleet (:8090), Pump.fun (:8092) & Sentinel State
    @Published private(set) var fleet: FleetResponse?
    @Published private(set) var fleetError: String?
    @Published private(set) var fleetLastUpdated: Date?
    @Published private(set) var pumpStats: PumpStatsResponse?
    @Published private(set) var pumpTrades: PumpTradesResponse?
    @Published var pumpModeFilter: String = "all"
    @Published private(set) var sentinelStatus: SentinelStatusResponse?
    @Published private(set) var pilotStatus: PilotStatusView?
    @Published private(set) var burninStatus: BurnInStatusView?

    // MARK: - Live Activity & Alert Monitor Services
    let liveActivity = LiveActivityManager()
    let alerts = AlertMonitor()
    private var lastWidgetReload: Date = .distantPast
    private var subCancellables = Set<AnyCancellable>()

    // MARK: - Busy & Feedback State
    @Published private(set) var busyKeys: Set<String> = []
    @Published var toast: ToastItem?
    @Published var activeTab: Int = 0

    private static let presetDefaultsKey = "msa.ios.serverPreset.v1"

    private var wsTask: URLSessionWebSocketTask?
    private var streamLoopTask: Task<Void, Never>?
    private var fleetPollTask: Task<Void, Never>?
    private var fallbackPollTask: Task<Void, Never>?
    private var toastDismissTask: Task<Void, Never>?
    private var wsSessionGeneration: Int = 0

    private let wsURLSession: URLSession = {
        let cfg = URLSessionConfiguration.default
        cfg.timeoutIntervalForRequest = 15
        cfg.waitsForConnectivity = false
        return URLSession(configuration: cfg)
    }()

    init() {
        let env = ProcessInfo.processInfo.environment

        var initialPreset: ServerPreset = .gx10Tailscale
        if let data = UserDefaults.standard.data(forKey: Self.presetDefaultsKey),
           let decoded = try? JSONDecoder().decode(ServerPreset.self, from: data) {
            initialPreset = decoded
        }
        if let envPresetId = env["MSA_PRESET_ID"],
           let found = ServerPreset.builtIn.first(where: { $0.id == envPresetId }) {
            initialPreset = found
        }
        if let customURL = env["MSA_SERVER_URL"], !customURL.isEmpty {
            let fleetOverride = env["MSA_FLEET_URL"] ?? initialPreset.fleetBaseURL
            initialPreset = ServerPreset(
                id: "env-override",
                name: "Configured Server",
                subtitle: customURL,
                consoleBaseURL: customURL,
                fleetBaseURL: fleetOverride
            )
        }

        let loadedToken: String
        if let envToken = env["MSA_API_TOKEN"], !envToken.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let clean = envToken.trimmingCharacters(in: .whitespacesAndNewlines)
            KeychainStore.saveToken(clean, for: initialPreset.keychainAccount)
            loadedToken = clean
        } else {
            loadedToken = KeychainStore.loadToken(for: initialPreset.keychainAccount)
        }

        if let tabStr = env["MSA_INITIAL_TAB"], let tabIdx = Int(tabStr), (0...4).contains(tabIdx) {
            self.activeTab = tabIdx
        }

        self.preset = initialPreset
        self.apiToken = loadedToken

        liveActivity.objectWillChange
            .sink { [weak self] _ in self?.objectWillChange.send() }
            .store(in: &subCancellables)
        alerts.objectWillChange
            .sink { [weak self] _ in self?.objectWillChange.send() }
            .store(in: &subCancellables)

        NotificationCenter.default.publisher(for: .msaDidRegisterAPNsToken)
            .receive(on: RunLoop.main)
            .sink { [weak self] note in
                guard let self, let token = note.object as? String else { return }
                self.alerts.apnsDeviceToken = token
                self.alerts.apnsStatusText = "APNs token received · syncing with server…"
                Task { await self.registerAPNsTokenIfReady() }
            }
            .store(in: &subCancellables)

        NotificationCenter.default.publisher(for: .msaDidFailAPNsRegistration)
            .receive(on: RunLoop.main)
            .sink { [weak self] note in
                let msg = (note.object as? String) ?? "Unavailable (Simulator)"
                self?.alerts.apnsStatusText = "Local alerts active · APNs: \(msg)"
            }
            .store(in: &subCancellables)
    }

    var client: APIClient? {
        guard let base = preset.normalizedConsoleURL else { return nil }
        return APIClient(
            baseURL: base,
            fleetURL: preset.normalizedFleetURL,
            pumpURL: preset.normalizedPumpAnalyticsURL,
            apiToken: apiToken
        )
    }

    /// Controls are enabled when the engine doesn't require auth, or when we have a live authenticated stream / token.
    var controlsUnlocked: Bool {
        guard let snap = snapshot else { return false }
        if !snap.engine.authRequired { return true }
        return connectionState == .live && !apiToken.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var orderedCommodities: [CommoditySnapshot] {
        guard let map = snapshot?.commodities else { return [] }
        var result: [CommoditySnapshot] = []
        for root in CommodityUniverse.order {
            if let c = map[root] { result.append(c) }
        }
        for (k, v) in map where !CommodityUniverse.order.contains(k) {
            result.append(v)
        }
        return result
    }

    var selectedCommodity: CommoditySnapshot? {
        snapshot?.commodities[selectedRoot] ?? orderedCommodities.first
    }

    /// No snapshot has arrived yet — every control must be disabled and placeholders shown.
    var isSyncing: Bool { snapshot == nil }

    /// Server runs the 3-group weight engine (`engine.profile_schema == "groups-v1"`).
    var supportsWeightGroups: Bool { snapshot?.engine.supportsWeightGroups ?? false }

    func isFeedStale(now: Date = Date()) -> Bool {
        guard snapshot != nil else { return false }
        return FeedFreshness.isStale(lastUpdate: lastServerUpdate, now: now, tickInterval: snapshot?.engine.barIntervalS)
    }

    private func applyServerSnapshot(_ st: StateSnapshot) {
        snapshot = st
        lastServerUpdate = Date()
    }

    // MARK: - Lifecycle

    func start() {
        reconnectAll()
    }

    func stop() {
        wsSessionGeneration &+= 1
        streamLoopTask?.cancel()
        streamLoopTask = nil
        wsTask?.cancel(with: .goingAway, reason: nil)
        wsTask = nil
        fleetPollTask?.cancel()
        fleetPollTask = nil
        fallbackPollTask?.cancel()
        fallbackPollTask = nil
    }

    func applyServerConfiguration(newPreset: ServerPreset, newToken: String) {
        let trimmedToken = newToken.trimmingCharacters(in: .whitespacesAndNewlines)
        preset = newPreset
        apiToken = trimmedToken
        if let encoded = try? JSONEncoder().encode(newPreset) {
            UserDefaults.standard.set(encoded, forKey: Self.presetDefaultsKey)
        }
        if trimmedToken.isEmpty {
            KeychainStore.clearToken(for: newPreset.keychainAccount)
        } else {
            KeychainStore.saveToken(trimmedToken, for: newPreset.keychainAccount)
        }
        MSAHaptics.selection()
        reconnectAll()
    }

    func selectPresetAndLoadToken(_ chosen: ServerPreset) {
        let saved = KeychainStore.loadToken(for: chosen.keychainAccount)
        applyServerConfiguration(newPreset: chosen, newToken: saved)
    }

    func reconnectAll() {
        stop()
        alerts.resetBaseline()
        connectionState = .connecting
        lastConnectionError = nil

        let gen = wsSessionGeneration
        Task { [weak self] in
            await self?.bootstrapREST(generation: gen)
            await self?.refreshPumpOnce()
            await self?.refreshSentinelOnce()
        }
        startWebSocketLoop(generation: gen)
        startFleetPolling(generation: gen)
        startFallbackRESTPoller(generation: gen)
    }

    func refreshManual() async {
        let gen = wsSessionGeneration
        await bootstrapREST(generation: gen)
        await refreshFleetOnce()
        await refreshPumpOnce()
        await refreshSentinelOnce()
    }

    // MARK: - Initial & Root-Specific REST Hydration

    private func bootstrapREST(generation: Int) async {
        guard let api = client else {
            connectionState = .offline
            lastConnectionError = "Invalid server URL"
            return
        }

        do {
            let stateSnap = try await api.state()
            guard generation == wsSessionGeneration else { return }
            let firstLoad = (snapshot == nil)
            applyServerSnapshot(stateSnap)
            if firstLoad {
                selectedRoot = stateSnap.engine.selectedRoot
            }
            liveActivity.updateIfNeeded(with: stateSnap)
            alerts.evaluateSnapshot(stateSnap)
            if stateSnap.engine.authRequired && apiToken.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                connectionState = .readOnlyAuthRequired
            }
        } catch {
            guard generation == wsSessionGeneration else { return }
            if snapshot == nil {
                connectionState = .offline
            }
            lastConnectionError = error.localizedDescription
        }

        await loadSeriesForSelectedRoot(generation: generation)

        async let evTask = try? api.events(limit: 120)
        async let trTask = try? api.trades(limit: 120)
        async let eqTask = try? api.equity(maxPoints: 1000)
        async let cfTask = try? api.conflicts()

        let (ev, tr, eq, cf) = await (evTask, trTask, eqTask, cfTask)
        guard generation == wsSessionGeneration else { return }
        if let ev {
            events = ev.reversed()
            alerts.evaluateEvents(ev)
        }
        if let tr { trades = tr.reversed() }
        if let eq { equityHistory = eq }
        if let cf { conflictsResponse = cf }
        await registerAPNsTokenIfReady()
    }

    func loadSeriesForSelectedRoot(generation: Int? = nil) async {
        let gen = generation ?? wsSessionGeneration
        guard let api = client else { return }
        let root = selectedRoot

        async let histTask = try? api.history(root: root, limit: 220)
        async let tickTask = try? api.ticks(root: root, limit: 400)
        async let fillTask = try? api.fills(root: root, limit: 150)
        async let outTask = try? api.outlook(root: root)

        let (hist, tks, fls, out) = await (histTask, tickTask, fillTask, outTask)
        guard gen == wsSessionGeneration, selectedRoot == root else { return }
        if let hist { bars = hist }
        if let tks { ticks = tks }
        if let fls { fills = fls }
        if let out { selectedOutlook = out } else if let snapOut = snapshot?.outlook, snapOut.root == root {
            selectedOutlook = snapOut
        }
    }

    // MARK: - Live WebSocket Loop

    private func startWebSocketLoop(generation: Int) {
        streamLoopTask = Task { [weak self] in
            guard let self else { return }
            var attempt = 0
            while !Task.isCancelled && generation == self.wsSessionGeneration {
                guard let wsURL = self.preset.webSocketURL(token: self.apiToken) else {
                    self.connectionState = .offline
                    return
                }

                let task = self.wsURLSession.webSocketTask(with: wsURL)
                self.wsTask = task
                task.resume()

                do {
                    let firstMsg = try await task.receive()
                    guard generation == self.wsSessionGeneration else { return }
                    attempt = 0
                    self.connectionState = .live
                    self.lastConnectionError = nil
                    self.handleWSMessage(firstMsg)

                    while !Task.isCancelled && generation == self.wsSessionGeneration {
                        let nextMsg = try await task.receive()
                        guard generation == self.wsSessionGeneration else { return }
                        self.handleWSMessage(nextMsg)
                    }
                } catch {
                    guard !Task.isCancelled && generation == self.wsSessionGeneration else { return }
                    task.cancel(with: .goingAway, reason: nil)

                    // Inspect close code or check whether authRequired caused rejection (403 / 4401)
                    if let api = self.client, let st = try? await api.state() {
                        guard generation == self.wsSessionGeneration else { return }
                        self.applyServerSnapshot(st)
                        if st.engine.authRequired {
                            self.connectionState = .readOnlyAuthRequired
                            self.lastConnectionError = self.apiToken.isEmpty
                                ? "Enter MSA_API_TOKEN to unlock live WebSocket & trading switches."
                                : "Token rejected by server (check MSA_API_TOKEN)."
                            // Pause WS retries until user updates token or manually reconnects if token is missing/invalid
                            try? await Task.sleep(nanoseconds: 6_000_000_000)
                            continue
                        }
                    }

                    attempt += 1
                    self.connectionState = self.snapshot == nil ? .offline : .reconnecting
                    self.lastConnectionError = error.localizedDescription
                    let delaySec = min(8.0, pow(1.7, Double(min(attempt, 5))))
                    try? await Task.sleep(nanoseconds: UInt64(delaySec * 1_000_000_000))
                }
            }
        }
    }

    private func handleWSMessage(_ rawMessage: URLSessionWebSocketTask.Message) {
        let data: Data?
        switch rawMessage {
        case .string(let text):
            data = text.data(using: .utf8)
        case .data(let d):
            data = d
        @unknown default:
            data = nil
        }
        guard let data,
              let env = try? JSONDecoder().decode(WSMessageEnvelope.self, from: data) else {
            return
        }
        lastServerUpdate = Date()

        if let st = env.state {
            let previousRoot = snapshot?.engine.selectedRoot
            applyServerSnapshot(st)
            if snapshot == nil || (previousRoot == nil && selectedRoot.isEmpty) {
                selectedRoot = st.engine.selectedRoot
            }
            if let out = st.outlook, out.root == selectedRoot {
                selectedOutlook = out
            }
            liveActivity.updateIfNeeded(with: st)
            alerts.evaluateSnapshot(st, newFills: env.fills ?? [])
            if Date().timeIntervalSince(lastWidgetReload) > 60 {
                lastWidgetReload = Date()
                WidgetCenter.shared.reloadAllTimelines()
            }
        }

        if let barMap = env.bars, let b = barMap[selectedRoot] {
            if bars.last?.ts == b.ts {
                bars[bars.count - 1] = b
            } else {
                bars.append(b)
                if bars.count > 300 { bars.removeFirst(bars.count - 300) }
            }
            appendLiveEquityPoint(ts: b.ts, equity: b.equity)
        }

        if let tickMap = env.ticks, let t = tickMap[selectedRoot] {
            if ticks.last?.ts == t.ts {
                ticks[ticks.count - 1] = t
            } else {
                ticks.append(t)
                if ticks.count > 500 { ticks.removeFirst(ticks.count - 500) }
            }
            appendLiveEquityPoint(ts: t.ts, equity: t.equity)
        }

        if let newFills = env.fills, !newFills.isEmpty {
            let relevant = newFills.filter { $0.root == selectedRoot }
            if !relevant.isEmpty {
                let existingIds = Set(fills.map(\.id))
                for f in relevant where !existingIds.contains(f.id) {
                    fills.append(f)
                }
            }
        }

        if let newEvents = env.events, !newEvents.isEmpty {
            alerts.evaluateEvents(newEvents)
            let existing = Set(events.map(\.id))
            let fresh = newEvents.filter { !existing.contains($0.id) }.reversed()
            if !fresh.isEmpty {
                events.insert(contentsOf: fresh, at: 0)
                if events.count > 160 { events = Array(events.prefix(160)) }
            }
        }

        if let newTrades = env.trades, !newTrades.isEmpty {
            let existing = Set(trades.map(\.id))
            let fresh = newTrades.filter { !existing.contains($0.id) }.reversed()
            if !fresh.isEmpty {
                trades.insert(contentsOf: fresh, at: 0)
                if trades.count > 160 { trades = Array(trades.prefix(160)) }
            }
        }
    }

    private func appendLiveEquityPoint(ts: String, equity: Double) {
        guard var eq = equityHistory else { return }
        if eq.points.last?.ts == ts {
            eq.points[eq.points.count - 1].equity = equity
        } else {
            var ledgerMap: [String: Double] = [:]
            for l in snapshot?.portfolio.ledgers ?? [] {
                ledgerMap[l.id] = l.equity
            }
            eq.points.append(EquityPoint(ts: ts, equity: equity, ledgers: ledgerMap))
            if eq.points.count > 1400 {
                eq.points.removeFirst(eq.points.count - 1400)
            }
        }
        equityHistory = eq
    }

    // MARK: - GX10 Fleet Poller & Read-Only Fallback Poller

    private func startFleetPolling(generation: Int) {
        fleetPollTask = Task { [weak self] in
            guard let self else { return }
            while !Task.isCancelled && generation == self.wsSessionGeneration {
                await self.refreshFleetOnce()
                try? await Task.sleep(nanoseconds: 5_000_000_000)
            }
        }
    }

    func refreshFleetOnce() async {
        guard let api = client, preset.normalizedFleetURL != nil else {
            fleet = nil
            fleetError = nil
            return
        }
        do {
            let res = try await api.fleetResults()
            fleet = res
            fleetError = nil
            fleetLastUpdated = Date()
            alerts.evaluateFleet(res)
        } catch {
            fleetError = error.localizedDescription
        }
    }

    func refreshPumpOnce() async {
        guard let api = client, preset.normalizedPumpAnalyticsURL != nil else {
            pumpStats = nil
            pumpTrades = nil
            return
        }
        let mode = pumpModeFilter
        async let statsTask = try? api.pumpStats()
        async let tradesTask = try? api.pumpTrades(mode: mode, limit: 40)
        let (st, tr) = await (statsTask, tradesTask)
        if let st { pumpStats = st }
        if let tr { pumpTrades = tr }
    }

    func selectPumpMode(_ mode: String) {
        pumpModeFilter = mode
        MSAHaptics.selection()
        Task { await refreshPumpOnce() }
    }

    func refreshSentinelOnce() async {
        guard let api = client else { return }
        async let sentTask = try? api.sentinelStatus()
        async let pilotTask = try? api.pilotStatus()
        async let burninTask = try? api.burninStatus()
        let (s, p, b) = await (sentTask, pilotTask, burninTask)
        if let s {
            sentinelStatus = s
            alerts.evaluateSentinel(s)
        }
        if let p { pilotStatus = p }
        if let b { burninStatus = b }
    }

    func startBurnInRun() {
        guard let api = client else { return }
        let key = "burnin:action"
        guard !busyKeys.contains(key) else { return }
        busyKeys.insert(key)
        Task {
            defer { busyKeys.remove(key) }
            do {
                let res = try await api.startBurnIn()
                burninStatus = res
                await refreshSentinelOnce()
                showToast("Burn-In Started", subtitle: "20-session IBKR Paper run frozen (\(res.runId ?? ""))")
            } catch {
                showToast("Burn-In Start Failed", subtitle: error.localizedDescription, isError: true)
            }
        }
    }

    func runBurnInPremarketToday() {
        guard let api = client else { return }
        let key = "burnin:action"
        guard !busyKeys.contains(key) else { return }
        busyKeys.insert(key)
        let df = DateFormatter()
        df.dateFormat = "yyyy-MM-dd"
        df.timeZone = TimeZone(secondsFromGMT: 0)
        let today = df.string(from: Date())
        Task {
            defer { busyKeys.remove(key) }
            do {
                let res = try await api.runBurnInPremarket(sessionDate: today)
                await refreshSentinelOnce()
                if res.ok {
                    showToast("Pre-Market PASS", subtitle: "\(res.sessionDate) · \(res.realtimeDetail ?? "verified")")
                } else {
                    showToast("Pre-Market BLOCKED", subtitle: res.fails.joined(separator: "; "), isError: true)
                }
            } catch {
                showToast("Pre-Market Check Failed", subtitle: error.localizedDescription, isError: true)
            }
        }
    }

    func generateBurnInSignedReport() {
        guard let api = client else { return }
        let key = "burnin:action"
        guard !busyKeys.contains(key) else { return }
        busyKeys.insert(key)
        Task {
            defer { busyKeys.remove(key) }
            do {
                let res = try await api.generateBurnInReport()
                burninStatus = res.summary
                showToast("Audit Report Signed", subtitle: "\(res.signatureMode) · \(res.sha256.prefix(12))…")
            } catch {
                showToast("Report Failed", subtitle: error.localizedDescription, isError: true)
            }
        }
    }

    func registerAPNsTokenIfReady() async {
        guard let token = alerts.apnsDeviceToken, !token.isEmpty, let api = client else { return }
        #if DEBUG
        let isSandbox = true
        #else
        let isSandbox = false
        #endif
        let bundleId = Bundle.main.bundleIdentifier ?? "ai.macrosentiment.ios"
        let name = UIDevice.current.name
        do {
            let res = try await api.registerAlertDevice(
                deviceToken: token,
                bundleId: bundleId,
                sandbox: isSandbox,
                deviceName: name,
                enabledKinds: alerts.enabledServerKinds
            )
            alerts.apnsStatusText = "APNs registered (\(res.registeredDevices) device\(res.registeredDevices == 1 ? "" : "s"))"
        } catch {
            alerts.apnsStatusText = "APNs token ready · sync pending (\(error.localizedDescription))"
        }
    }

    func sendServerTestAlert() {
        alerts.sendTestAlert(equity: snapshot?.portfolio.equity)
        guard controlsUnlocked, let api = client else {
            showToast("Local Test Alert Sent", subtitle: "Unlock token to also test server webhooks/Telegram/APNs", isError: false)
            return
        }
        Task {
            do {
                let res = try await api.sendServerTestAlert()
                showToast(
                    res.ok ? "Push Test Dispatched" : "Push Test Partial Failure",
                    subtitle: res.note,
                    isError: !res.ok
                )
            } catch {
                showToast("Server Push Test Failed", subtitle: error.localizedDescription, isError: true)
            }
        }
    }

    private func startFallbackRESTPoller(generation: Int) {
        fallbackPollTask = Task { [weak self] in
            guard let self else { return }
            while !Task.isCancelled && generation == self.wsSessionGeneration {
                try? await Task.sleep(nanoseconds: 8_000_000_000)
                guard !Task.isCancelled && generation == self.wsSessionGeneration else { return }
                if self.connectionState != .live, let api = self.client {
                    if let st = try? await api.state() {
                        self.applyServerSnapshot(st)
                    }
                }
            }
        }
    }

    // MARK: - Operator Actions & Trading Switches

    func selectMarket(_ root: String) {
        let code = root.uppercased()
        guard code != selectedRoot else { return }
        selectedRoot = code
        bars = []
        ticks = []
        fills = []
        selectedOutlook = nil
        MSAHaptics.selection()

        Task {
            await loadSeriesForSelectedRoot()
            if controlsUnlocked, let api = client {
                _ = try? await api.selectCommodity(root: code)
            }
        }
    }

    func toggleCommodityTrading(_ root: String) {
        let code = root.uppercased()
        guard let current = snapshot?.commodities[code]?.activeTrading else { return }
        let nextState = !current
        let friendly = CommodityUniverse.friendly(code, fallback: snapshot?.commodities[code]?.name)

        guard controlsUnlocked else {
            showToast("Operator Token Required", subtitle: "Tap Unlock to enter MSA_API_TOKEN", isError: true)
            showServerSheet = true
            return
        }

        let key = "comm:\(code)"
        guard !busyKeys.contains(key), let api = client else { return }

        // Optimistic update
        snapshot?.commodities[code]?.activeTrading = nextState
        if nextState {
            if !(snapshot?.engine.activeRoots.contains(code) ?? false) {
                snapshot?.engine.activeRoots.append(code)
            }
        } else {
            snapshot?.engine.activeRoots.removeAll { $0 == code }
        }
        MSAHaptics.impact()

        Task {
            busyKeys.insert(key)
            defer { busyKeys.remove(key) }
            do {
                let res = try await api.setCommodityActive(root: code, active: nextState)
                MSAHaptics.success()
                showToast(
                    "\(friendly) → \(nextState ? "Active" : "Watching")",
                    subtitle: res.message ?? "\(code) \(nextState ? "active" : "watch-only")",
                    isError: false
                )
            } catch APIError.unauthorized(let detail) {
                snapshot?.commodities[code]?.activeTrading = current
                MSAHaptics.error()
                showToast("Authentication Required", subtitle: detail, isError: true)
                showServerSheet = true
            } catch {
                snapshot?.commodities[code]?.activeTrading = current
                MSAHaptics.error()
                showToast("Switch Failed", subtitle: error.localizedDescription, isError: true)
            }
        }
    }

    func toggleHypothesis(_ hyp: HypothesisView) {
        guard !hyp.isLocked else { return }
        guard controlsUnlocked else {
            showToast("Operator Token Required", subtitle: "Enter MSA_API_TOKEN to toggle strategy switches", isError: true)
            showServerSheet = true
            return
        }

        let key = "hyp:\(hyp.id)"
        guard !busyKeys.contains(key), let api = client else { return }
        let nextEnabled = !hyp.enabled

        if let idx = snapshot?.hypotheses.firstIndex(where: { $0.id == hyp.id }) {
            snapshot?.hypotheses[idx].enabled = nextEnabled
        }
        MSAHaptics.impact()

        Task {
            busyKeys.insert(key)
            defer { busyKeys.remove(key) }
            do {
                let res = try await api.setHypothesis(id: hyp.id, enabled: nextEnabled)
                MSAHaptics.success()
                showToast(
                    "\(hyp.id) \(nextEnabled ? "Enabled" : "Disabled")",
                    subtitle: res.message,
                    isError: false
                )
                if let freshEvents = try? await api.events(limit: 120) {
                    events = freshEvents.reversed()
                }
            } catch APIError.unauthorized(let detail) {
                if let idx = snapshot?.hypotheses.firstIndex(where: { $0.id == hyp.id }) {
                    snapshot?.hypotheses[idx].enabled = hyp.enabled
                }
                MSAHaptics.error()
                showToast("Authentication Required", subtitle: detail, isError: true)
                showServerSheet = true
            } catch {
                if let idx = snapshot?.hypotheses.firstIndex(where: { $0.id == hyp.id }) {
                    snapshot?.hypotheses[idx].enabled = hyp.enabled
                }
                MSAHaptics.error()
                showToast("Rule Toggle Failed", subtitle: error.localizedDescription, isError: true)
            }
        }
    }

    func toggleEngineRunPause() {
        guard let status = snapshot?.engine.status else { return }
        guard controlsUnlocked else {
            showServerSheet = true
            return
        }
        let running = (status == "running" || status == "warming")
        let key = "engine:run"
        guard !busyKeys.contains(key), let api = client else { return }
        MSAHaptics.impact()

        Task {
            busyKeys.insert(key)
            defer { busyKeys.remove(key) }
            do {
                let res = running ? try await api.pauseEngine() : try await api.startEngine()
                snapshot?.engine.status = running ? "paused" : "running"
                MSAHaptics.success()
                showToast(running ? "Engine Paused" : "Engine Running", subtitle: res.message, isError: false)
            } catch {
                MSAHaptics.error()
                showToast("Engine Control Failed", subtitle: error.localizedDescription, isError: true)
            }
        }
    }

    func flattenAllPositions() {
        guard !isSyncing else {
            showToast("Still Syncing", subtitle: "Controls unlock once the first engine snapshot arrives", isError: true)
            return
        }
        guard controlsUnlocked else {
            showServerSheet = true
            return
        }
        let key = "engine:flatten"
        guard !busyKeys.contains(key), let api = client else { return }
        MSAHaptics.impact()

        Task {
            busyKeys.insert(key)
            defer { busyKeys.remove(key) }
            do {
                let res = try await api.flatten()
                MSAHaptics.success()
                showToast("Positions Flattened", subtitle: res.message, isError: false)
                if let st = try? await api.state() { applyServerSnapshot(st) }
            } catch {
                MSAHaptics.error()
                showToast("Flatten Failed", subtitle: error.localizedDescription, isError: true)
            }
        }
    }

    func engageKillSwitch() {
        guard !isSyncing else {
            showToast("Still Syncing", subtitle: "Controls unlock once the first engine snapshot arrives", isError: true)
            return
        }
        guard controlsUnlocked else {
            showServerSheet = true
            return
        }
        let key = "engine:kill"
        guard !busyKeys.contains(key), let api = client else { return }
        MSAHaptics.error()

        Task {
            busyKeys.insert(key)
            defer { busyKeys.remove(key) }
            do {
                let res = try await api.kill()
                snapshot?.engine.status = "killed"
                snapshot?.breaker.state = "locked"
                showToast("Kill Switch Engaged", subtitle: res.message, isError: true)
                if let st = try? await api.state() { applyServerSnapshot(st) }
            } catch {
                showToast("Kill Switch Failed", subtitle: error.localizedDescription, isError: true)
            }
        }
    }

    func resetCircuitBreaker(reviewer: String, note: String) async -> Bool {
        guard controlsUnlocked, let api = client else {
            showServerSheet = true
            return false
        }
        let key = "breaker:reset"
        busyKeys.insert(key)
        defer { busyKeys.remove(key) }
        do {
            let res = try await api.resetBreaker(reviewer: reviewer, note: note)
            MSAHaptics.success()
            showToast("Circuit Breaker Reset", subtitle: res.message ?? "Entered 10-trade probation", isError: false)
            if let st = try? await api.state() { applyServerSnapshot(st) }
            return true
        } catch {
            MSAHaptics.error()
            showToast("Breaker Reset Failed", subtitle: error.localizedDescription, isError: true)
            return false
        }
    }

    // MARK: - Strategy Profile & 100-Point Influence Weight Controls (schema-gated, rollback on failure)

    /// Toast title/subtitle for a rejected profile write, surfacing the server's `detail` (409/405/422…).
    private func reportProfileWriteFailure(_ action: String, error: Error) {
        MSAHaptics.error()
        if let apiErr = error as? APIError {
            if case .unauthorized(let detail) = apiErr {
                showToast("Authentication Required", subtitle: detail, isError: true)
                showServerSheet = true
                return
            }
            let code = apiErr.statusCode.map { " (\($0))" } ?? ""
            var detail = apiErr.serverDetail
            if apiErr.statusCode == 404 || apiErr.statusCode == 405 {
                detail = "\(detail) — server does not support this endpoint; update the backend."
            }
            showToast("\(action) Rejected\(code)", subtitle: detail + " · Reverted to server values.", isError: true)
        } else {
            showToast("\(action) Failed", subtitle: error.localizedDescription + " · Reverted to server values.", isError: true)
        }
    }

    private func guardWeightEngineWritable(_ action: String) -> APIClient? {
        guard let snap = snapshot else {
            showToast("Still Syncing", subtitle: "Wait for the first snapshot before changing weights", isError: true)
            return nil
        }
        guard snap.engine.supportsWeightGroups else {
            showToast("Server Update Required", subtitle: "Server runs an older weight engine — \(action) is unavailable", isError: true)
            profileSyncToken &+= 1
            return nil
        }
        guard controlsUnlocked, let api = client else {
            showToast("Operator Token Required", subtitle: "Unlock controls to \(action)", isError: true)
            showServerSheet = true
            profileSyncToken &+= 1
            return nil
        }
        return api
    }

    /// Re-reads server truth after a profile write and tells the slider card to re-sync.
    private func settleProfileWrite(api: APIClient, rollbackWeights: [String: Double]?) async {
        if let st = try? await api.state() {
            applyServerSnapshot(st)
        } else if let rollbackWeights {
            snapshot?.engine.profileWeights = rollbackWeights
        }
        profileSyncToken &+= 1
    }

    func selectStrategyProfilePreset(_ presetName: String) {
        guard let api = guardWeightEngineWritable("switch strategy preset") else { return }
        let key = "profile:preset"
        guard !busyKeys.contains(key) else { return }
        MSAHaptics.impact()

        Task {
            busyKeys.insert(key)
            do {
                let res = try await api.setProfilePreset(presetName)
                MSAHaptics.success()
                showToast("Preset → \(presetName.capitalized)", subtitle: res.message, isError: false)
            } catch {
                reportProfileWriteFailure("Preset Switch", error: error)
            }
            busyKeys.remove(key)
            await settleProfileWrite(api: api, rollbackWeights: nil)
        }
    }

    func commitProfileWeights(_ weights: [String: Double], rebalance: Bool = true, locked: Set<String> = []) {
        guard let api = guardWeightEngineWritable("adjust Margin / Risk / Tempo") else { return }
        let key = "profile:weights"
        guard !busyKeys.contains(key) else {
            // Coalesce: send the latest weights as soon as the in-flight write settles.
            queuedProfileWeights = (weights, rebalance, locked)
            return
        }
        let serverWeights = snapshot?.engine.profileWeights
        snapshot?.engine.profileWeights = weights

        Task {
            busyKeys.insert(key)
            var failed = false
            do {
                let res = try await api.setProfileWeights(weights, rebalance: rebalance, locked: Array(locked))
                if queuedProfileWeights == nil {
                    MSAHaptics.success()
                    showToast("Influence Weights Updated", subtitle: res.message, isError: false)
                }
            } catch {
                failed = true
                queuedProfileWeights = nil
                snapshot?.engine.profileWeights = serverWeights
                reportProfileWriteFailure("Weight Update", error: error)
            }
            busyKeys.remove(key)
            if !failed, let next = queuedProfileWeights {
                queuedProfileWeights = nil
                commitProfileWeights(next.weights, rebalance: next.rebalance, locked: next.locked)
                return
            }
            await settleProfileWrite(api: api, rollbackWeights: failed ? serverWeights : nil)
        }
    }

    func resetProfileWeightsToUniform() {
        guard let api = guardWeightEngineWritable("reset weights") else { return }
        let key = "profile:weights"
        guard !busyKeys.contains(key) else { return }
        let serverWeights = snapshot?.engine.profileWeights
        snapshot?.engine.profileWeights = ProfileWeightBalancer.uniformWeights()
        Task {
            busyKeys.insert(key)
            var failed = false
            do {
                let res = try await api.resetProfileWeights()
                MSAHaptics.success()
                showToast("Weights Reset", subtitle: res.message, isError: false)
            } catch {
                failed = true
                snapshot?.engine.profileWeights = serverWeights
                reportProfileWriteFailure("Weight Reset", error: error)
            }
            busyKeys.remove(key)
            await settleProfileWrite(api: api, rollbackWeights: failed ? serverWeights : nil)
        }
    }

    func commitProfileField(key field: String, value: Double?) {
        guard snapshot != nil, controlsUnlocked, let api = client else {
            if snapshot != nil { showServerSheet = true }
            profileSyncToken &+= 1
            return
        }
        let busyKey = "profile:\(field)"
        guard !busyKeys.contains(busyKey) else { return }
        snapshot?.engine.profile?[field] = value.map { .number($0) } ?? .null

        Task {
            busyKeys.insert(busyKey)
            do {
                let res = try await api.updateProfile(fields: [field: value])
                MSAHaptics.success()
                showToast("Profile Updated", subtitle: res.message, isError: false)
            } catch {
                reportProfileWriteFailure("Profile Update", error: error)
            }
            busyKeys.remove(busyKey)
            await settleProfileWrite(api: api, rollbackWeights: nil)
        }
    }

    func resetProfilePreset() {
        guard snapshot != nil, controlsUnlocked, let api = client else {
            if snapshot != nil { showServerSheet = true }
            return
        }
        Task {
            do {
                let res = try await api.resetProfile()
                MSAHaptics.success()
                showToast("Profile Reset", subtitle: res.message, isError: false)
            } catch {
                reportProfileWriteFailure("Profile Reset", error: error)
            }
            await settleProfileWrite(api: api, rollbackWeights: nil)
        }
    }

    func showToast(_ title: String, subtitle: String? = nil, isError: Bool = false) {
        toastDismissTask?.cancel()
        withAnimation(.spring(response: 0.3, dampingFraction: 0.82)) {
            toast = ToastItem(title: title, subtitle: subtitle, isError: isError)
        }
        toastDismissTask = Task { [weak self] in
            // Errors carry server detail → keep them on screen long enough to read.
            try? await Task.sleep(nanoseconds: isError ? 6_500_000_000 : 3_200_000_000)
            guard !Task.isCancelled else { return }
            withAnimation(.easeOut(duration: 0.22)) {
                self?.toast = nil
            }
        }
    }
}
