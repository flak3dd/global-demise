import Foundation
import UIKit
import UserNotifications

extension Notification.Name {
    static let msaDidRegisterAPNsToken = Notification.Name("msa.didRegisterAPNsToken")
    static let msaDidFailAPNsRegistration = Notification.Name("msa.didFailAPNsRegistration")
}

@MainActor
final class AlertMonitor: NSObject, ObservableObject, UNUserNotificationCenterDelegate {
    @Published private(set) var authorizationStatus: UNAuthorizationStatus = .notDetermined
    @Published var apnsDeviceToken: String?
    @Published var apnsStatusText: String = "Local alerts ready · APNs awaiting token"

    @Published var notifyFills: Bool {
        didSet { UserDefaults.standard.set(notifyFills, forKey: "msa.alert.fills") }
    }
    @Published var notifyRegimePanic: Bool {
        didSet { UserDefaults.standard.set(notifyRegimePanic, forKey: "msa.alert.panic") }
    }
    @Published var notifyBreaker: Bool {
        didSet { UserDefaults.standard.set(notifyBreaker, forKey: "msa.alert.breaker") }
    }
    @Published var notifyStaleFeed: Bool {
        didSet { UserDefaults.standard.set(notifyStaleFeed, forKey: "msa.alert.staleFeed") }
    }
    @Published var notifyUpcomingRolls: Bool {
        didSet { UserDefaults.standard.set(notifyUpcomingRolls, forKey: "msa.alert.upcomingRolls") }
    }
    @Published var notifyDisasterStops: Bool {
        didSet { UserDefaults.standard.set(notifyDisasterStops, forKey: "msa.alert.disasterStops") }
    }
    @Published var notifyCusumDrift: Bool {
        didSet { UserDefaults.standard.set(notifyCusumDrift, forKey: "msa.alert.cusumDrift") }
    }
    @Published var notifyFleetHealth: Bool {
        didSet { UserDefaults.standard.set(notifyFleetHealth, forKey: "msa.alert.fleet") }
    }

    private var hasHydratedSnapshot = false
    private var hasHydratedFleet = false
    private var hasHydratedEvents = false
    private var hasHydratedSentinel = false
    private var previousRegimes: [String: String] = [:]
    private var previousBreaker: String?
    private var previousDailyStopped: Bool = false
    private var previousStaleRoots: Set<String> = []
    private var previousDataFault: Bool = false
    private var alertedRollKeys: Set<String> = []
    private var seenFillIDs: Set<Int> = []
    private var seenEventIDs: Set<Int> = []
    private var seenCusumKeys: Set<String> = []
    private var previousBotStates: [String: String] = [:]

    override init() {
        let ud = UserDefaults.standard
        self.notifyFills = ud.object(forKey: "msa.alert.fills") as? Bool ?? true
        self.notifyRegimePanic = ud.object(forKey: "msa.alert.panic") as? Bool ?? true
        self.notifyBreaker = ud.object(forKey: "msa.alert.breaker") as? Bool ?? true
        self.notifyStaleFeed = ud.object(forKey: "msa.alert.staleFeed") as? Bool ?? true
        self.notifyUpcomingRolls = ud.object(forKey: "msa.alert.upcomingRolls") as? Bool ?? true
        self.notifyDisasterStops = ud.object(forKey: "msa.alert.disasterStops") as? Bool ?? true
        self.notifyCusumDrift = ud.object(forKey: "msa.alert.cusumDrift") as? Bool ?? true
        self.notifyFleetHealth = ud.object(forKey: "msa.alert.fleet") as? Bool ?? true
        super.init()
        UNUserNotificationCenter.current().delegate = self
        registerNotificationCategories()
        Task { await refreshAuthorizationStatus() }
    }

    var enabledServerKinds: [String] {
        var kinds: [String] = ["test"]
        if notifyStaleFeed { kinds.append("stale_feed"); kinds.append("engine_down") }
        if notifyBreaker { kinds.append("breaker_transition") }
        if notifyUpcomingRolls { kinds.append("upcoming_roll") }
        if notifyDisasterStops { kinds.append("disaster_stop") }
        if notifyCusumDrift { kinds.append("cusum_alarm") }
        return kinds
    }

    private func registerNotificationCategories() {
        let ack = UNNotificationAction(identifier: "MSA_ACK", title: "Acknowledge", options: [])
        let openControls = UNNotificationAction(
            identifier: "MSA_OPEN_CONTROLS",
            title: "Open Controls",
            options: [.foreground]
        )
        let categories = [
            "MSA_STALE_FEED",
            "MSA_BREAKER_TRANSITION",
            "MSA_UPCOMING_ROLL",
            "MSA_DISASTER_STOP",
            "MSA_CUSUM_ALARM",
            "MSA_TEST",
        ].map {
            UNNotificationCategory(identifier: $0, actions: [openControls, ack], intentIdentifiers: [], options: [])
        }
        UNUserNotificationCenter.current().setNotificationCategories(Set(categories))
    }

    func requestPermission() {
        Task {
            let granted = (try? await UNUserNotificationCenter.current().requestAuthorization(
                options: [.alert, .sound, .badge]
            )) ?? false
            await refreshAuthorizationStatus()
            if granted {
                UIApplication.shared.registerForRemoteNotifications()
            }
        }
    }

    func refreshAuthorizationStatus() async {
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        authorizationStatus = settings.authorizationStatus
        if settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional {
            UIApplication.shared.registerForRemoteNotifications()
        }
    }

    func resetBaseline() {
        hasHydratedSnapshot = false
        hasHydratedFleet = false
        hasHydratedEvents = false
        hasHydratedSentinel = false
        previousRegimes.removeAll()
        previousBreaker = nil
        previousDailyStopped = false
        previousStaleRoots.removeAll()
        previousDataFault = false
        alertedRollKeys.removeAll()
        seenFillIDs.removeAll()
        seenEventIDs.removeAll()
        seenCusumKeys.removeAll()
        previousBotStates.removeAll()
    }

    func evaluateSnapshot(_ snap: StateSnapshot, newFills: [FillView] = []) {
        if !hasHydratedSnapshot {
            for (root, c) in snap.commodities {
                previousRegimes[root] = c.regime.state
                if c.stale { previousStaleRoots.insert(root) }
                if c.heldContracts != 0 && (c.inRollWindow || c.daysToRoll <= 3) {
                    alertedRollKeys.insert("\(root):\(c.heldContract):\(c.rollDate)")
                }
            }
            previousBreaker = snap.breaker.state
            previousDailyStopped = snap.breaker.dailyStopped
            previousDataFault = snap.engine.dataFault
            for f in newFills { seenFillIDs.insert(f.id) }
            hasHydratedSnapshot = true
            return
        }

        // 1. Order fills + Disaster stops
        for f in newFills where !seenFillIDs.contains(f.id) {
            seenFillIDs.insert(f.id)
            let isDisaster = f.reason.lowercased().contains("disaster_stop")
                || f.reason.lowercased().contains("margin_call")
            if isDisaster && notifyDisasterStops {
                postNotification(
                    title: "DISASTER STOP · \(f.execSymbol) (\(f.contract))",
                    body: "Stopped \(MSAFormat.lots(f.qty)) @ \(MSAFormat.price(f.price)) · P&L \(MSAFormat.signedUSD(f.realizedPnl ?? 0)). Review exposure & breaker.",
                    category: "MSA_DISASTER_STOP",
                    timeSensitive: true
                )
            } else if notifyFills {
                postNotification(
                    title: "Order Filled · \(f.side.uppercased()) \(f.contract)",
                    body: "×\(MSAFormat.lots(f.qty)) @ \(MSAFormat.price(f.price)) (\(f.hypothesis))",
                    category: "MSA_FILL",
                    timeSensitive: false
                )
            }
        }

        // 2. Stale feed / data fault transitions
        if notifyStaleFeed {
            if snap.engine.dataFault && !previousDataFault {
                postNotification(
                    title: "STALE / FAULTY FEED",
                    body: "Engine flagged a live data fault — new risk entries auto-frozen. Inspect provider health.",
                    category: "MSA_STALE_FEED",
                    timeSensitive: true
                )
            }
            for (root, c) in snap.commodities where c.activeTrading {
                if c.stale && !previousStaleRoots.contains(root) {
                    postNotification(
                        title: "Stale Feed · \(root)",
                        body: "\(c.name) quote went stale while trading active; entries frozen.",
                        category: "MSA_STALE_FEED",
                        timeSensitive: true
                    )
                }
                if c.stale { previousStaleRoots.insert(root) } else { previousStaleRoots.remove(root) }
            }
        }
        previousDataFault = snap.engine.dataFault

        // 3. Upcoming contract rolls on open positions (<= 3 days or roll window)
        if notifyUpcomingRolls {
            for (root, c) in snap.commodities where c.heldContracts != 0 {
                if c.inRollWindow || c.daysToRoll <= 3 {
                    let rKey = "\(root):\(c.heldContract):\(c.rollDate)"
                    if !alertedRollKeys.contains(rKey) {
                        alertedRollKeys.insert(rKey)
                        postNotification(
                            title: "Upcoming Roll · \(root) (\(c.daysToRoll)d)",
                            body: "\(c.execSymbol) \(c.heldContract) → \(c.secondContract) rolls \(c.rollDate) (\(MSAFormat.lots(c.heldContracts)) lots).",
                            category: "MSA_UPCOMING_ROLL",
                            timeSensitive: c.daysToRoll <= 1
                        )
                    }
                }
            }
        }

        // 4. Regime escalations into PANIC or EUPHORIA
        if notifyRegimePanic {
            for (root, c) in snap.commodities {
                let prev = previousRegimes[root]
                let cur = c.regime.state
                if let prev, prev != cur, (cur == "panic" || cur == "euphoria") {
                    postNotification(
                        title: "Regime Flip · \(root) → \(cur.uppercased())",
                        body: "\(c.name) transitioned from \(prev.uppercased()) to \(cur.uppercased()) (F̃ \(MSAFormat.signed(c.fTilde))).",
                        category: "MSA_REGIME",
                        timeSensitive: cur == "panic"
                    )
                }
                previousRegimes[root] = cur
            }
        }

        // 5. All circuit breaker state transitions + 2% CME daily loss stop
        if notifyBreaker {
            let curBr = snap.breaker.state
            let curDaily = snap.breaker.dailyStopped
            if let prev = previousBreaker, prev != curBr {
                let urgent = (curBr == "halted" || curBr == "locked")
                postNotification(
                    title: "Circuit Breaker · \(prev.uppercased()) → \(curBr.uppercased())",
                    body: "Portfolio risk scale M_CB is now ×\(String(format: "%.2f", snap.breaker.riskScale)).",
                    category: "MSA_BREAKER_TRANSITION",
                    timeSensitive: urgent
                )
            } else if curDaily && !previousDailyStopped {
                postNotification(
                    title: "Daily Loss Stop Tripped (2% CME)",
                    body: "Intraday drawdown hit daily stop; new risk halted until next CME session.",
                    category: "MSA_BREAKER_TRANSITION",
                    timeSensitive: true
                )
            }
            previousBreaker = curBr
            previousDailyStopped = curDaily
        }
    }

    func evaluateEvents(_ events: [EventView]) {
        if !hasHydratedEvents {
            for e in events { seenEventIDs.insert(e.id) }
            hasHydratedEvents = true
            return
        }
        for e in events where !seenEventIDs.contains(e.id) {
            seenEventIDs.insert(e.id)
            let kind = e.kind.lowercased()
            if notifyDisasterStops && (kind == "margin_call" || (kind == "protective_exit" && e.message.lowercased().contains("disaster_stop"))) {
                postNotification(
                    title: "DISASTER STOP · Action Required",
                    body: e.message,
                    category: "MSA_DISASTER_STOP",
                    timeSensitive: true
                )
            } else if notifyUpcomingRolls && kind == "upcoming_roll" {
                postNotification(
                    title: "Upcoming Contract Roll",
                    body: e.message,
                    category: "MSA_UPCOMING_ROLL",
                    timeSensitive: false
                )
            } else if notifyStaleFeed && (kind == "data_fault" || kind == "stale_feed") {
                postNotification(
                    title: "Feed Staleness Alert",
                    body: e.message,
                    category: "MSA_STALE_FEED",
                    timeSensitive: true
                )
            }
        }
    }

    func evaluateSentinel(_ status: SentinelStatusResponse) {
        let alarms = status.cusumAlarms ?? []
        let interrupts = status.recentInterrupts ?? []
        if !hasHydratedSentinel {
            for a in alarms {
                let series = a["series"]?.stringValue ?? "unknown"
                let ts = a["available_ts"]?.stringValue ?? ""
                seenCusumKeys.insert("\(series):\(ts)")
            }
            for intr in interrupts where intr["kind"]?.stringValue == "cusum_alarm" {
                let src = intr["source"]?.stringValue ?? "series"
                let ts = intr["available_ts"]?.stringValue ?? ""
                seenCusumKeys.insert("intr:\(src):\(ts)")
            }
            hasHydratedSentinel = true
            return
        }
        guard notifyCusumDrift else { return }
        for a in alarms {
            let series = a["series"]?.stringValue ?? "unknown"
            let ts = a["available_ts"]?.stringValue ?? ""
            let key = "\(series):\(ts)"
            if !seenCusumKeys.contains(key) {
                seenCusumKeys.insert(key)
                let sp = a["s_pos"]?.doubleValue ?? 0
                let sn = a["s_neg"]?.doubleValue ?? 0
                let h = a["h"]?.doubleValue ?? 5
                postNotification(
                    title: "CUSUM Drift Alarm · \(series)",
                    body: "Sentinel CUSUM breached h=\(String(format: "%.1f", h)) (S+ \(String(format: "%.2f", sp)), S− \(String(format: "%.2f", sn))). Audit calibration.",
                    category: "MSA_CUSUM_ALARM",
                    timeSensitive: true
                )
            }
        }
    }

    func evaluateFleet(_ fleet: FleetResponse) {
        if !hasHydratedFleet {
            for b in fleet.bots {
                previousBotStates[b.bot] = b.state.uppercased()
            }
            hasHydratedFleet = true
            return
        }

        guard notifyFleetHealth else { return }
        for b in fleet.bots {
            let cur = b.state.uppercased()
            let prev = previousBotStates[b.bot]
            if let prev, prev == "RUNNING", (cur == "STALE" || cur == "ERROR" || cur == "STOPPED") {
                postNotification(
                    title: "GX10 Bot Alert · \(b.bot)",
                    body: "State changed from RUNNING to \(cur).",
                    category: "MSA_FLEET",
                    timeSensitive: true
                )
            }
            previousBotStates[b.bot] = cur
        }
    }

    func sendTestAlert(equity: Double?) {
        Task {
            if authorizationStatus == .notDetermined {
                _ = try? await UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge])
                await refreshAuthorizationStatus()
            }
            let eqText = equity != nil ? MSAFormat.usd(equity ?? 0, decimals: 2) : "Connected"
            postNotification(
                title: "MacroSentiment α · Alert Channels Active",
                body: "Armed for stale_feed, breaker changes, rolls ≤3d, disaster stops & CUSUM drift (\(eqText)).",
                category: "MSA_TEST",
                timeSensitive: true
            )
        }
    }

    private func postNotification(title: String, body: String, category: String = "MSA_TEST", timeSensitive: Bool = false) {
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = body
        content.sound = .default
        content.categoryIdentifier = category
        if timeSensitive {
            content.interruptionLevel = .timeSensitive
        }

        let req = UNNotificationRequest(
            identifier: UUID().uuidString,
            content: content,
            trigger: nil
        )
        UNUserNotificationCenter.current().add(req)
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .list, .sound])
    }
}
