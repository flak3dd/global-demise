import SwiftUI
import UIKit

final class MSAPushAppDelegate: NSObject, UIApplicationDelegate {
    func application(
        _ application: UIApplication,
        didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
    ) {
        let hex = deviceToken.map { String(format: "%02x", $0) }.joined()
        NotificationCenter.default.post(name: .msaDidRegisterAPNsToken, object: hex)
    }

    func application(
        _ application: UIApplication,
        didFailToRegisterForRemoteNotificationsWithError error: Error
    ) {
        NotificationCenter.default.post(name: .msaDidFailAPNsRegistration, object: error.localizedDescription)
    }
}

@main
struct MacroSentimentApp: App {
    @UIApplicationDelegateAdaptor(MSAPushAppDelegate.self) private var appDelegate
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
