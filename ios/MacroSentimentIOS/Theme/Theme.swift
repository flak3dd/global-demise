import SwiftUI
import UIKit

enum MSATheme {
    // Elevation & Surfaces
    static let bg = Color(hex: 0x07090D)
    static let rail = Color(hex: 0x0B0E14)
    static let panel = Color(hex: 0x0F131B)
    static let raised = Color(hex: 0x141A24)
    static let raised2 = Color(hex: 0x1B2230)

    // Hairlines
    static let hair = Color(hex: 0x1E2634)
    static let hairStrong = Color(hex: 0x2C384E)

    // Text Hierarchy
    static let text = Color(hex: 0xEDF0F5)
    static let text2 = Color(hex: 0xC5CCD8)
    static let muted = Color(hex: 0x8490A3)
    static let faint = Color(hex: 0x586376)

    // Regime & Semantic Accents
    static let calm = Color(hex: 0x2DD4BF)
    static let anxiety = Color(hex: 0xF59E0B)
    static let panic = Color(hex: 0xF43F5E)
    static let euphoria = Color(hex: 0xC084FC)
    static let geo = Color(hex: 0xF97316)

    static let positive = Color(hex: 0x2DD4BF)
    static let negative = Color(hex: 0xFB7185)
    static let info = Color(hex: 0x60A5FA)
    static let kill = Color(hex: 0xDC2626)

    // Direction hues — deliberately NOT green/red so a profitable short never reads as a loss.
    // Green/red (`positive` / `negative`) stay reserved for P&L.
    static let long = Color(hex: 0x7CB8FF)
    static let short = Color(hex: 0xB49BFF)

    /// Neutral selection outline (selected chips / cards) — never a regime colour.
    static let selection = Color(hex: 0xEDF0F5)

    /// Direction colour for a signed position / signal value (LONG > 0, SHORT < 0, flat neutral).
    static func directionColor(_ value: Double) -> Color {
        if value > 0.00001 { return long }
        if value < -0.00001 { return short }
        return text2
    }

    static func regimeColor(_ state: String?) -> Color {
        switch (state ?? "calm").lowercased() {
        case "calm": return calm
        case "anxiety": return anxiety
        case "panic": return panic
        case "euphoria": return euphoria
        default: return calm
        }
    }

    static func breakerColor(_ state: String?) -> Color {
        switch (state ?? "normal").lowercased() {
        case "normal": return calm
        case "probation", "risk_halved": return anxiety
        case "halted", "locked": return panic
        default: return muted
        }
    }

    static func signedColor(_ value: Double) -> Color {
        if value > 0.00001 { return positive }
        if value < -0.00001 { return negative }
        return text2
    }

    static func mono(_ size: CGFloat, weight: Font.Weight = .medium) -> Font {
        .system(size: size, weight: weight, design: .monospaced).monospacedDigit()
    }
}

extension Color {
    init(hex: UInt32, alpha: Double = 1.0) {
        let r = Double((hex >> 16) & 0xFF) / 255.0
        let g = Double((hex >> 8) & 0xFF) / 255.0
        let b = Double(hex & 0xFF) / 255.0
        self.init(.sRGB, red: r, green: g, blue: b, opacity: alpha)
    }
}

// MARK: - Institutional Number & Time Formatters

enum MSAFormat {
    private static let usdWhole: NumberFormatter = {
        let nf = NumberFormatter()
        nf.numberStyle = .currency
        nf.currencySymbol = "$"
        nf.maximumFractionDigits = 0
        nf.minimumFractionDigits = 0
        return nf
    }()

    private static let usdCents: NumberFormatter = {
        let nf = NumberFormatter()
        nf.numberStyle = .currency
        nf.currencySymbol = "$"
        nf.maximumFractionDigits = 2
        nf.minimumFractionDigits = 2
        return nf
    }()

    /// Rounds to the displayed precision and normalises `-0.0` → `0.0` so we never render "-$0" / "-0.00".
    static func roundedForDisplay(_ val: Double, decimals: Int) -> Double {
        guard val.isFinite else { return 0 }
        let scale = pow(10.0, Double(max(0, decimals)))
        let r = (val * scale).rounded() / scale
        return r == 0 ? 0 : r
    }

    static func usd(_ val: Double, decimals: Int = 2) -> String {
        let f = decimals == 0 ? usdWhole : usdCents
        let v = roundedForDisplay(val, decimals: decimals == 0 ? 0 : 2)
        return f.string(from: NSNumber(value: v)) ?? String(format: "$%.2f", v)
    }

    /// Shared signed-currency formatter: "+$12.30", "-$4.00", "$0" (never "-$0" / "+$0").
    static func signedUSD(_ val: Double, decimals: Int = 2) -> String {
        let d = decimals == 0 ? 0 : 2
        let v = roundedForDisplay(val, decimals: d)
        let absStr = usd(abs(v), decimals: d)
        if v > 0 { return "+" + absStr }
        if v < 0 { return "-" + absStr }
        return absStr
    }

    /// Canonical P&L string used on every tab (Terminal hero, Book, Fleet) so the same number reads identically.
    static func pnl(_ val: Double) -> String { signedUSD(val, decimals: 2) }

    /// Canonical account-equity string used on every tab.
    static func equity(_ val: Double) -> String { usd(val, decimals: 2) }

    static func pct(_ val: Double, decimals: Int = 2) -> String {
        String(format: "%.\(decimals)f%%", roundedForDisplay(val, decimals: decimals))
    }

    static func signedPct(_ val: Double, decimals: Int = 2) -> String {
        let v = roundedForDisplay(val, decimals: decimals)
        if v > 0 { return String(format: "+%.\(decimals)f%%", v) }
        return String(format: "%.\(decimals)f%%", v)
    }

    static func signed(_ val: Double, decimals: Int = 2) -> String {
        let v = roundedForDisplay(val, decimals: decimals)
        if v > 0 { return String(format: "+%.\(decimals)f", v) }
        return String(format: "%.\(decimals)f", v)
    }

    static func price(_ val: Double, tick: Double? = nil) -> String {
        let decimals: Int
        if let tick, tick > 0 {
            if tick >= 1 { decimals = 0 }
            else if tick >= 0.1 { decimals = 1 }
            else if tick >= 0.01 { decimals = 2 }
            else if tick >= 0.001 { decimals = 3 }
            else { decimals = 4 }
        } else {
            decimals = abs(val) >= 100 ? 2 : 3
        }
        return String(format: "%.\(decimals)f", val)
    }

    static func lots(_ val: Double) -> String {
        if abs(val.rounded() - val) < 0.001 {
            return String(format: "%.0f", val)
        }
        return String(format: "%.2f", val)
    }

    /// Compact age for badges: "45s", "3m", "2h".
    static func compactAge(seconds: Int?) -> String {
        guard let s = seconds, s >= 0 else { return "—" }
        if s < 60 { return "\(s)s" }
        if s < 3600 { return "\(s / 60)m" }
        return "\(s / 3600)h"
    }

    static func relativeAge(seconds: Int?) -> String {
        guard let s = seconds else { return "—" }
        if s < 5 { return "just now" }
        if s < 60 { return "\(s)s ago" }
        if s < 3600 { return "\(s / 60)m ago" }
        return "\(s / 3600)h ago"
    }

    static func shortTimestamp(_ iso: String?) -> String {
        guard let d = MSADateParser.parse(iso) else {
            return iso?.suffix(8).description ?? "—"
        }
        let df = DateFormatter()
        df.dateFormat = "MM-dd HH:mm"
        return df.string(from: d)
    }
}

// MARK: - Haptics

@MainActor
enum MSAHaptics {
    static func impact() {
        UIImpactFeedbackGenerator(style: .medium).impactOccurred()
    }

    static func selection() {
        UISelectionFeedbackGenerator().selectionChanged()
    }

    static func success() {
        UINotificationFeedbackGenerator().notificationOccurred(.success)
    }

    static func error() {
        UINotificationFeedbackGenerator().notificationOccurred(.error)
    }
}
