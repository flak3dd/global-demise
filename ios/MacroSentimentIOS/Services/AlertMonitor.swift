import Foundation
import UserNotifications

@MainActor
final class AlertMonitor: NSObject, ObservableObject, UNUserNotificationCenterDelegate {
    @Published private(set) var authorizationStatus: UNAuthorizationStatus = .notDetermined
    @Published var notifyFills: Bool {
        didSet { UserDefaults.standard.set(notifyFills, forKey: "msa.alert.fills") }
    }
    @Published var notifyRegimePanic: Bool {
        didSet { UserDefaults.standard.set(notifyRegimePanic, forKey: "msa.alert.panic") }
    }
    @Published var notifyBreaker: Bool {
        didSet { UserDefaults.standard.set(notifyBreaker, forKey: "msa.alert.breaker") }
    }
    @Published var notifyFleetHealth: Bool {
        didSet { UserDefaults.standard.set(notifyFleetHealth, forKey: "msa.alert.fleet") }
    }

    private var hasHydratedSnapshot = false
    private var hasHydratedFleet = false
    private var previousRegimes: [String: String] = [:]
    private var previousBreaker: String?
    private var seenFillIDs: Set<Int> = []
    private var previousBotStates: [String: String] = [:]

    override init() {
        let ud = UserDefaults.standard
        self.notifyFills = ud.object(forKey: "msa.alert.fills") as? Bool ?? true
        self.notifyRegimePanic = ud.object(forKey: "msa.alert.panic") as? Bool ?? true
        self.notifyBreaker = ud.object(forKey: "msa.alert.breaker") as? Bool ?? true
        self.notifyFleetHealth = ud.object(forKey: "msa.alert.fleet") as? Bool ?? true
        super.init()
        UNUserNotificationCenter.current().delegate = self
        Task { await refreshAuthorizationStatus() }
    }

    func requestPermission() {
        Task {
            _ = try? await UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge])
            await refreshAuthorizationStatus()
        }
    }

    func refreshAuthorizationStatus() async {
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        authorizationStatus = settings.authorizationStatus
    }

    func resetBaseline() {
        hasHydratedSnapshot = false
        hasHydratedFleet = false
        previousRegimes.removeAll()
        previousBreaker = nil
        seenFillIDs.removeAll()
        previousBotStates.removeAll()
    }

    func evaluateSnapshot(_ snap: StateSnapshot, newFills: [FillView] = []) {
        if !hasHydratedSnapshot {
            for (root, c) in snap.commodities {
                previousRegimes[root] = c.regime.state
            }
            previousBreaker = snap.breaker.state
            for f in newFills { seenFillIDs.insert(f.id) }
            hasHydratedSnapshot = true
            return
        }

        // 1. Order fills
        if notifyFills {
            for f in newFills where !seenFillIDs.contains(f.id) {
                seenFillIDs.insert(f.id)
                postNotification(
                    title: "Order Filled · \(f.side.uppercased()) \(f.contract)",
                    body: "×\(MSAFormat.lots(f.qty)) @ \(MSAFormat.price(f.price)) (\(f.hypothesis))"
                )
            }
        } else {
            for f in newFills { seenFillIDs.insert(f.id) }
        }

        // 2. Regime escalations into PANIC or EUPHORIA
        if notifyRegimePanic {
            for (root, c) in snap.commodities {
                let prev = previousRegimes[root]
                let cur = c.regime.state
                if let prev, prev != cur, (cur == "panic" || cur == "euphoria") {
                    postNotification(
                        title: "Regime Flip · \(root) → \(cur.uppercased())",
                        body: "\(c.name) transitioned from \(prev.uppercased()) to \(cur.uppercased()) (F̃ \(MSAFormat.signed(c.fTilde)))."
                    )
                }
                previousRegimes[root] = cur
            }
        }

        // 3. Circuit breaker state transitions
        if notifyBreaker {
            let curBr = snap.breaker.state
            if let prev = previousBreaker, prev != curBr, curBr != "normal" {
                postNotification(
                    title: "Circuit Breaker · \(curBr.uppercased())",
                    body: "Portfolio risk scale M_CB is now ×\(String(format: "%.2f", snap.breaker.riskScale))."
                )
            }
            previousBreaker = curBr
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
                    body: "State changed from RUNNING to \(cur)."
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
                title: "MacroSentiment α · Alert Channel Active",
                body: "Real-time fill, regime flip, breaker, and GX10 fleet alerts armed (\(eqText))."
            )
        }
    }

    private func postNotification(title: String, body: String) {
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = body
        content.sound = .default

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
