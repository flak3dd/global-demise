import Foundation

enum WeightGroupID: String, CaseIterable, Identifiable, Sendable {
    case margin
    case risk
    case tempo

    var id: String { rawValue }
}

struct WeightMetricReadout: Identifiable, Sendable {
    enum FormatKind: Sendable {
        case percent
        case multiplier
        case atr
        case rMultiple
    }

    let fieldKey: String
    let shortLabel: String
    let kind: FormatKind

    var id: String { fieldKey }

    func format(_ value: Double?) -> String {
        guard let value else { return "off" }
        switch kind {
        case .percent:
            let pct = value * 100.0
            return pct < 10.0 ? String(format: "%.1f%%", pct) : String(format: "%.0f%%", pct)
        case .multiplier:
            return String(format: "%.2f×", value)
        case .atr:
            return String(format: "%.2f ATR", value)
        case .rMultiple:
            return String(format: "%.1fR", value)
        }
    }

    /// Compact "base → effective" readout. Shows a single value when unchanged; when shifted, ATR values
    /// drop to one decimal and print the unit once ("3.0→2.3 ATR") so the pill never truncates.
    func formatTransition(base: Double?, effective: Double?) -> String {
        guard let effective else { return "off" }
        guard let base, abs(base - effective) > 1e-4 else { return format(effective) }
        switch kind {
        case .atr:
            return String(format: "%.1f→%.1f ATR", base, effective)
        default:
            return "\(format(base))→\(format(effective))"
        }
    }
}

struct WeightGroupSpec: Identifiable, Sendable {
    let group: WeightGroupID
    let title: String
    let subtitle: String
    let symbol: String
    let metrics: [WeightMetricReadout]

    var id: String { group.rawValue }
    var key: String { group.rawValue }

    static let budget: Double = 100.0
    static let uniformShare: Double = budget / Double(all.count) // 33.3333...

    static let all: [WeightGroupSpec] = [
        WeightGroupSpec(
            group: .margin,
            title: "Margin Level & Sizing",
            subtitle: "Margin ceiling, vol-target size & reserve",
            symbol: "gauge.with.dots.needle.67percent",
            metrics: [
                WeightMetricReadout(fieldKey: "max_margin_frac", shortLabel: "Margin", kind: .percent),
                WeightMetricReadout(fieldKey: "size_mult", shortLabel: "Size", kind: .multiplier),
                WeightMetricReadout(fieldKey: "tactical_reserve_frac", shortLabel: "Reserve", kind: .percent),
            ]
        ),
        WeightGroupSpec(
            group: .risk,
            title: "Risk & Stop Cushion",
            subtitle: "Stop-risk cap, ATR stops & gap-loss cap",
            symbol: "shield.lefthalf.filled",
            metrics: [
                WeightMetricReadout(fieldKey: "risk_mult", shortLabel: "Risk", kind: .multiplier),
                WeightMetricReadout(fieldKey: "dir_k_stop", shortLabel: "Stop", kind: .atr),
                WeightMetricReadout(fieldKey: "max_gap_loss_frac", shortLabel: "Gap", kind: .percent),
            ]
        ),
        WeightGroupSpec(
            group: .tempo,
            title: "Execution Tempo",
            subtitle: "Rebalance band, urgency gate & R-target",
            symbol: "bolt.horizontal.fill",
            metrics: [
                WeightMetricReadout(fieldKey: "rebalance_band", shortLabel: "Band", kind: .percent),
                WeightMetricReadout(fieldKey: "tactical_horizon_mult", shortLabel: "Horiz", kind: .multiplier),
                WeightMetricReadout(fieldKey: "tactical_target_r", shortLabel: "Target", kind: .rMultiple),
            ]
        ),
    ]
}

struct ProfileFieldSpec: Identifiable, Sendable {
    let key: String
    let group: WeightGroupID
    let label: String
    let min: Double
    let max: Double
    let step: Double
    let neutral: Double
    /// Zero-weight conservative anchor when base == neutral (`config.py PROFILE_AXIS`).
    let pZero: Double
    /// Unit-factor active step above `f = 1` when base == neutral (`config.py PROFILE_AXIS`).
    let dActive: Double
    let nullable: Bool
    let onDefault: Double?

    var id: String { key }

    static let budget: Double = WeightGroupSpec.budget
    static let uniformShare: Double = WeightGroupSpec.uniformShare

    /// Mirrors `backend/src/macrosentiment/config.py::weighted_profile` monotonically across all presets (33.33 pts = ×1.0).
    func effectiveValue(base: Double?, weight: Double) -> Double? {
        guard let base else { return nil }
        let f = weight / WeightGroupSpec.uniformShare
        let raw: Double
        if abs(f - 1.0) <= 1e-9 {
            raw = base
        } else if f > 1.0 {
            raw = base + dActive * (f - 1.0)
        } else {
            let anchor = dActive >= 0.0
                ? Swift.min(pZero, base - 0.5 * dActive)
                : Swift.max(pZero, base - 0.5 * dActive)
            raw = anchor + (base - anchor) * f
        }
        return Swift.min(max, Swift.max(min, raw))
    }

    static let byKey: [String: ProfileFieldSpec] = Dictionary(uniqueKeysWithValues: all.map { ($0.key, $0) })

    static let all: [ProfileFieldSpec] = [
        ProfileFieldSpec(key: "max_margin_frac", group: .margin, label: "Margin cap (of equity)", min: 0.05, max: 0.95, step: 0.01, neutral: 0.40, pZero: 0.20, dActive: 0.30, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "size_mult", group: .margin, label: "Size × (vol target)", min: 0.25, max: 3.0, step: 0.05, neutral: 1.0, pZero: 0.50, dActive: 0.75, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "tactical_reserve_frac", group: .margin, label: "Tactical margin reserve", min: 0.0, max: 0.5, step: 0.01, neutral: 0.10, pZero: 0.05, dActive: 0.075, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "min_lot_frac", group: .margin, label: "Hold 1 lot if frac ≥", min: 0.0, max: 1.0, step: 0.05, neutral: 0.60, pZero: 0.85, dActive: -0.15, nullable: true, onDefault: 0.5),

        ProfileFieldSpec(key: "risk_mult", group: .risk, label: "Stop-risk × (hard cap)", min: 0.25, max: 3.0, step: 0.05, neutral: 1.0, pZero: 0.50, dActive: 0.75, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "dir_k_stop", group: .risk, label: "Direction stop (ATRs)", min: 1.0, max: 8.0, step: 0.25, neutral: 4.0, pZero: 5.00, dActive: -1.75, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "max_gap_loss_frac", group: .risk, label: "Gap-loss cap / pos", min: 0.0, max: 0.10, step: 0.005, neutral: 0.02, pZero: 0.01, dActive: 0.015, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "tactical_risk_cap_mult", group: .risk, label: "Tactical risk cap ×", min: 0.25, max: 3.0, step: 0.05, neutral: 1.0, pZero: 0.50, dActive: 0.75, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "tactical_k_stop_mult", group: .risk, label: "Tactical stop ×", min: 0.25, max: 3.0, step: 0.05, neutral: 1.2, pZero: 1.50, dActive: -0.40, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "trail_atr_mult", group: .risk, label: "Trailing stop (ATRs)", min: 0.5, max: 5.0, step: 0.1, neutral: 2.0, pZero: 2.75, dActive: -1.00, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "trim_frac", group: .risk, label: "Overlay trim step", min: 0.0, max: 0.5, step: 0.01, neutral: 0.08, pZero: 0.05, dActive: 0.07, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "trim_max_cum", group: .risk, label: "Overlay trim cap", min: 0.0, max: 1.0, step: 0.01, neutral: 0.25, pZero: 0.20, dActive: 0.15, nullable: false, onDefault: nil),

        ProfileFieldSpec(key: "rebalance_band", group: .tempo, label: "Rebalance no-trade band", min: 0.0, max: 0.5, step: 0.01, neutral: 0.25, pZero: 0.35, dActive: -0.19, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "entry_threshold", group: .tempo, label: "Entry threshold |D|", min: 0.0, max: 0.5, step: 0.01, neutral: 0.06, pZero: 0.12, dActive: -0.06, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "h3_min_urgency", group: .tempo, label: "H3 narrative urgency", min: 0.0, max: 1.0, step: 0.01, neutral: 0.65, pZero: 0.75, dActive: -0.15, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "tactical_horizon_mult", group: .tempo, label: "Tactical horizon ×", min: 0.25, max: 4.0, step: 0.05, neutral: 1.25, pZero: 2.50, dActive: -0.75, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "tactical_target_r", group: .tempo, label: "Tactical target (R)", min: 0.5, max: 5.0, step: 0.1, neutral: 2.5, pZero: 3.00, dActive: -1.00, nullable: false, onDefault: nil),
        ProfileFieldSpec(key: "hold_frac", group: .tempo, label: "Exit hysteresis (lots)", min: 0.0, max: 5.0, step: 0.05, neutral: 0.5, pZero: 0.75, dActive: -0.50, nullable: true, onDefault: 0.5),
    ]
}

struct WeightFocusPreset: Identifiable, Sendable {
    let id: String
    let label: String
    let weights: [String: Double]

    static let all: [WeightFocusPreset] = [
        WeightFocusPreset(id: "margin", label: "High Margin (60/20/20)", weights: ["margin": 60.0, "risk": 20.0, "tempo": 20.0]),
        WeightFocusPreset(id: "risk", label: "Fortress Risk (20/60/20)", weights: ["margin": 20.0, "risk": 60.0, "tempo": 20.0]),
        WeightFocusPreset(id: "tempo", label: "Fast Tempo (20/20/60)", weights: ["margin": 20.0, "risk": 20.0, "tempo": 60.0]),
    ]

    /// Title without the ratio suffix, e.g. "Fortress Risk".
    var title: String {
        guard let idx = label.firstIndex(of: "(") else { return label }
        return label[..<idx].trimmingCharacters(in: .whitespaces)
    }

    /// Ratio suffix, e.g. "20/60/20".
    var ratio: String {
        guard let open = label.firstIndex(of: "("), let close = label.lastIndex(of: ")"), open < close else { return "" }
        return String(label[label.index(after: open)..<close])
    }

    /// True when `weights` match this preset within ±0.5 pt.
    func matches(_ weights: [String: Double]) -> Bool {
        self.weights.allSatisfy { k, v in abs((weights[k] ?? -1000) - v) <= 0.5 }
    }
}

enum ProfileWeightBalancer {
    static func uniformWeights() -> [String: Double] {
        let u = WeightGroupSpec.uniformShare
        return ["margin": u, "risk": u, "tempo": u]
    }

    /// ±1-pt precision nudge for one group, honouring pins and the zero-sum budget.
    static func step(
        current: [String: Double],
        key: String,
        delta: Double,
        locked: Set<String> = [],
        autoBalance: Bool = true
    ) -> [String: Double] {
        let u = WeightGroupSpec.uniformShare
        let pinnedOthers = locked.subtracting([key]).reduce(0.0) { $0 + max(0, current[$1] ?? u) }
        let maxAllowed = max(0.0, WeightGroupSpec.budget - pinnedOthers)
        let cur = current[key] ?? u
        // Snap to whole points so repeated taps land on clean values (33.3 → 34 → 35 …).
        let target = delta >= 0 ? (cur + delta).rounded(.down) : (cur + delta).rounded(.up)
        let snapped = abs(target - cur) < 0.05 ? cur + delta : target
        let clamped = min(maxAllowed, max(0.0, snapped))
        return rebalance(current: current, updates: [key: clamped], locked: locked, autoBalance: autoBalance)
    }

    /// VoiceOver / readout value: weight rounded to whole points.
    static func accessibilityPoints(_ weight: Double) -> String {
        let pts = Int(weight.rounded())
        return pts == 1 ? "1 point" : "\(pts) points"
    }

    static func normalizeServerWeights(_ raw: [String: Double]?) -> [String: Double]? {
        guard let raw, !raw.isEmpty else { return nil }
        let u = WeightGroupSpec.uniformShare
        if raw["margin"] != nil || raw["risk"] != nil || raw["tempo"] != nil {
            return [
                "margin": max(0.0, raw["margin"] ?? u),
                "risk": max(0.0, raw["risk"] ?? u),
                "tempo": max(0.0, raw["tempo"] ?? u),
            ]
        }
        // Fallback projection if connected to a legacy 18-key server
        var sums: [WeightGroupID: (sum: Double, count: Int)] = [
            .margin: (0, 0),
            .risk: (0, 0),
            .tempo: (0, 0),
        ]
        for spec in ProfileFieldSpec.all {
            if let v = raw[spec.key] {
                let cur = sums[spec.group] ?? (0, 0)
                sums[spec.group] = (cur.sum + max(0.0, v), cur.count + 1)
            }
        }
        let m = sums[.margin]!.count > 0 ? sums[.margin]!.sum / Double(sums[.margin]!.count) : 1.0
        let r = sums[.risk]!.count > 0 ? sums[.risk]!.sum / Double(sums[.risk]!.count) : 1.0
        let t = sums[.tempo]!.count > 0 ? sums[.tempo]!.sum / Double(sums[.tempo]!.count) : 1.0
        let tot = m + r + t
        guard tot > 1e-9 else { return uniformWeights() }
        return [
            "margin": (m / tot) * WeightGroupSpec.budget,
            "risk": (r / tot) * WeightGroupSpec.budget,
            "tempo": (t / tot) * WeightGroupSpec.budget,
        ]
    }

    static func rebalance(
        current: [String: Double],
        updates: [String: Double],
        locked: Set<String> = [],
        autoBalance: Bool = true,
        budget: Double = WeightGroupSpec.budget
    ) -> [String: Double] {
        let keys = WeightGroupSpec.all.map(\.key)
        let u = budget / Double(keys.count)
        var base: [String: Double] = [:]
        for k in keys {
            base[k] = max(0.0, current[k] ?? u)
        }

        let pinned = locked.filter { updates[$0] == nil && base[$0] != nil }
        let pinnedSum = min(budget, pinned.reduce(0.0) { $0 + (base[$1] ?? 0.0) })
        let pool = max(0.0, budget - pinnedSum)

        var cleanUpd: [String: Double] = [:]
        var updSum = 0.0
        for (k, raw) in updates where base[k] != nil {
            let clamped = min(pool, max(0.0, raw))
            cleanUpd[k] = clamped
            updSum += clamped
        }
        if updSum > pool && updSum > 0 {
            let scale = pool / updSum
            for k in cleanUpd.keys { cleanUpd[k] = (cleanUpd[k] ?? 0) * scale }
            updSum = pool
        }

        let peers = keys.filter { cleanUpd[$0] == nil && !pinned.contains($0) }
        let peerSum = peers.reduce(0.0) { $0 + (base[$1] ?? 0.0) }
        let rem = max(0.0, pool - updSum)

        var out = base
        for (k, v) in cleanUpd { out[k] = v }

        if !autoBalance {
            if peerSum > rem && peerSum > 1e-9 {
                let factor = rem / peerSum
                for k in peers { out[k] = (base[k] ?? 0) * factor }
            }
        } else if !peers.isEmpty {
            if peerSum > 1e-9 {
                let factor = rem / peerSum
                for k in peers { out[k] = (base[k] ?? 0) * factor }
            } else {
                let even = rem / Double(peers.count)
                for k in peers { out[k] = even }
            }
        }

        let total = out.values.reduce(0.0, +)
        if total > budget {
            let candidates = peers.isEmpty ? Array(cleanUpd.keys) : peers
            if let top = candidates.max(by: { (out[$0] ?? 0) < (out[$1] ?? 0) }) {
                out[top] = max(0.0, (out[top] ?? 0) - (total - budget))
            }
        }
        return out
    }
}
