import SwiftUI
import UIKit

struct RootTabView: View {
    @ObservedObject var store: ConsoleStore
    @Environment(\.scenePhase) private var scenePhase

    init(store: ConsoleStore) {
        self.store = store
        let appearance = UITabBarAppearance()
        appearance.configureWithOpaqueBackground()
        appearance.backgroundColor = UIColor(red: 0.043, green: 0.055, blue: 0.078, alpha: 0.98)
        UITabBar.appearance().standardAppearance = appearance
        UITabBar.appearance().scrollEdgeAppearance = appearance
    }

    var body: some View {
        ZStack(alignment: .bottom) {
            TabView(selection: $store.activeTab) {
                TerminalTabView(store: store)
                    .tabItem {
                        Label("Terminal", systemImage: "chart.xyaxis.line")
                    }
                    .tag(0)

                MarketsTabView(store: store)
                    .tabItem {
                        Label("Markets", systemImage: "square.grid.2x2.fill")
                    }
                    .tag(1)

                PositionsTabView(store: store)
                    .tabItem {
                        Label("Book", systemImage: "briefcase.fill")
                    }
                    .tag(2)

                ControlsTabView(store: store)
                    .tabItem {
                        Label("Switches", systemImage: "slider.horizontal.3")
                    }
                    .tag(3)

                WorldFleetTabView(store: store)
                    .tabItem {
                        Label("Fleet & World", systemImage: "globe.americas.fill")
                    }
                    .tag(4)
            }
            .tint(MSATheme.calm)

            ToastOverlayView(toast: store.toast)
                .padding(.bottom, 58)
                .allowsHitTesting(false)
        }
        .sheet(isPresented: $store.showServerSheet) {
            ServerAuthSheet(store: store)
        }
        .onChange(of: scenePhase) { _, newPhase in
            if newPhase == .active, store.connectionState == .offline {
                store.reconnectAll()
            }
        }
    }
}
