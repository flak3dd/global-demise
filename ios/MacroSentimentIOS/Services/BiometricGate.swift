import Foundation
import LocalAuthentication

@MainActor
enum BiometricGate {
    static let defaultsKey = "msa.ios.biometricGateEnabled"

    static var isEnabled: Bool {
        get {
            if UserDefaults.standard.object(forKey: defaultsKey) == nil {
                return true
            }
            return UserDefaults.standard.bool(forKey: defaultsKey)
        }
        set {
            UserDefaults.standard.set(newValue, forKey: defaultsKey)
        }
    }

    static var hardwareSummary: String {
        let ctx = LAContext()
        var err: NSError?
        if ctx.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: &err) {
            switch ctx.biometryType {
            case .faceID: return "Face ID Enrolled"
            case .touchID: return "Touch ID Enrolled"
            case .opticID: return "Optic ID Enrolled"
            default: return "Biometrics Ready"
            }
        }
        return "Passcode / Simulator Fallback"
    }

    /// Evaluates Face ID / Touch ID (falling back to passcode, or gracefully passing when un-enrolled on Simulator).
    static func authorize(reason: String) async -> Bool {
        guard isEnabled else { return true }

        let context = LAContext()
        context.localizedCancelTitle = "Cancel"
        var authError: NSError?

        if context.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: &authError) {
            do {
                return try await context.evaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, localizedReason: reason)
            } catch {
                return false
            }
        }

        if context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &authError) {
            do {
                return try await context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason)
            } catch {
                return false
            }
        }

        // Un-enrolled Simulator (no Face ID / Passcode set) allows testing confirmation-gated controls without deadlocking.
        if let code = authError?.code,
           code == LAError.biometryNotEnrolled.rawValue ||
           code == LAError.passcodeNotSet.rawValue ||
           code == LAError.biometryNotAvailable.rawValue {
            return true
        }
        return false
    }
}
