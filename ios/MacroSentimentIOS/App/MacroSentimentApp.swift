import SwiftUI

@main
struct MacroSentimentApp: App {
    @StateObject private var store = ConsoleStore()

    var body: some Scene {
        WindowGroup {
            RootTabView(store: store)
                .preferredColorScheme(.dark)
                .task {
                    store.start()
                }
        }
    }
}
