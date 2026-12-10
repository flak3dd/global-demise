import ActivityKit
import Foundation

@MainActor
final class LiveActivityManager: ObservableObject {
    @Published private(set) var isActive: Bool = false
    @Published private(set) var statusNote: String?

    private var currentActivity: Activity<TradingActivityAttributes>?

    init() {
        if let existing = Activity<TradingActivityAttributes>.activities.first {
            self.currentActivity = existing
            self.isActive = true
        }
    }

    func toggle(with snapshot: StateSnapshot?, serverName: String) {
        if isActive {
            Task { await stop() }
        } else if let snapshot {
            start(with: snapshot, serverName: serverName)
        }
    }

    func start(with snapshot: StateSnapshot, serverName: String) {
        guard ActivityAuthorizationInfo().areActivitiesEnabled else {
            statusNote = "Live Activities are disabled in iOS Settings."
            return
        }

        let state = Self.makeContentState(from: snapshot)
        let attrs = TradingActivityAttributes(
            serverName: serverName,
            specVersion: snapshot.engine.specVersion ?? "3.2"
        )

        do {
            let content = ActivityContent(state: state, staleDate: Date().addingTimeInterval(300))
            let activity = try Activity.request(attributes: attrs, content: content, pushType: nil)
            currentActivity = activity
            isActive = true
            statusNote = "Pinned to Dynamic Island & Lock Screen"
        } catch {
            statusNote = "Live Activity error: \(error.localizedDescription)"
        }
    }

    func updateIfNeeded(with snapshot: StateSnapshot) {
        guard let activity = currentActivity ?? Activity<TradingActivityAttributes>.activities.first else {
            isActive = false
            return
        }
        currentActivity = activity
        isActive = true
        let state = Self.makeContentState(from: snapshot)
        let content = ActivityContent(state: state, staleDate: Date().addingTimeInterval(300))
        Task {
            await activity.update(content)
        }
    }

    func stop() async {
        for act in Activity<TradingActivityAttributes>.activities {
            await act.end(nil, dismissalPolicy: .immediate)
        }
        currentActivity = nil
        isActive = false
        statusNote = "Live Activity ended"
    }

    private static func makeContentState(from snap: StateSnapshot) -> TradingActivityAttributes.ContentState {
        let root = snap.engine.selectedRoot
        let comm = snap.commodities[root]
        return TradingActivityAttributes.ContentState(
            equity: snap.portfolio.equity,
            netPnl: snap.portfolio.netPnl,
            returnPct: snap.portfolio.returnPct,
            selectedRoot: root,
            selectedPrice: comm?.displayPrice ?? 0,
            regime: comm?.regime.state ?? "calm",
            breakerState: snap.breaker.state,
            openPositions: snap.portfolio.positions.count,
            activeRootsCount: snap.engine.activeRoots.count,
            engineStatus: snap.engine.status,
            updatedAt: Date()
        )
    }
}
