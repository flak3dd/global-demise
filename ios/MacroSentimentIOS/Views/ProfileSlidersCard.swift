import SwiftUI

private enum SliderTuningMode: String, CaseIterable, Identifiable {
    case weights = "3-Slider Weights"
    case values = "Technical Values"

    var id: String { rawValue }
}

struct ProfileSlidersCard: View {
    @ObservedObject var store: ConsoleStore
    @State private var mode: SliderTuningMode = .weights
    @State private var autoBalance: Bool = true
    @State private var lockedKeys: Set<String> = []
    @State private var showAllFields: Bool = false
    @State private var isDragging: Bool = false
    @State private var localWeights: [String: Double] = ProfileWeightBalancer.uniformWeights()
    @State private var localValues: [String: Double] = [:]

    private var visibleSpecs: [ProfileFieldSpec] {
        showAllFields ? ProfileFieldSpec.all : Array(ProfileFieldSpec.all.prefix(6))
    }

    private var totalWeightAllocated: Double {
        WeightGroupSpec.all.reduce(0.0) { acc, grp in
            acc + (localWeights[grp.key] ?? WeightGroupSpec.uniformShare)
        }
    }

    private var liveMarginUsedPct: Double? {
        guard let p = store.snapshot?.portfolio, p.equity > 0 else { return nil }
        return (p.initialMarginUsed / p.equity) * 100.0
    }

    var body: some View {
        let activePreset = (store.snapshot?.engine.profileName ?? "balanced").lowercased()

        SurfaceCard(padding: 14) {
            // Header + Reset Button
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("STRATEGY PROFILE · 3-SLIDER WEIGHTS")
                        .font(.system(size: 10.5, weight: .bold))
                        .tracking(0.5)
                        .foregroundStyle(MSATheme.muted)
                    Text("Margin, Risk & Execution Zero-Sum Budget")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(MSATheme.text2)
                }
                Spacer()
                Button {
                    lockedKeys.removeAll()
                    if mode == .weights {
                        localWeights = ProfileWeightBalancer.uniformWeights()
                        store.resetProfileWeightsToUniform()
                    } else {
                        store.resetProfilePreset()
                    }
                } label: {
                    Text(mode == .weights ? "33.3 Each" : "Reset")
                        .font(MSATheme.mono(10.5, weight: .bold))
                        .foregroundStyle(MSATheme.text2)
                        .padding(.horizontal, 9)
                        .padding(.vertical, 5)
                        .background(MSATheme.raised2)
                        .clipShape(Capsule())
                }
                .buttonStyle(.plain)
            }

            // 1-Tap Base Preset Switcher (Balanced / Active / Patient)
            HStack(spacing: 6) {
                ForEach(["balanced", "active", "patient"], id: \.self) { p in
                    let isSel = (activePreset == p)
                    Button {
                        store.selectStrategyProfilePreset(p)
                    } label: {
                        Text(p.capitalized)
                            .font(.system(size: 12, weight: .bold))
                            .foregroundStyle(isSel ? MSATheme.bg : MSATheme.text2)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 6)
                            .background(isSel ? MSATheme.calm : MSATheme.raised)
                            .clipShape(Capsule())
                            .overlay(
                                Capsule()
                                    .strokeBorder(isSel ? MSATheme.calm : MSATheme.hair, lineWidth: 1)
                            )
                    }
                    .buttonStyle(.plain)
                }
            }

            Picker("Tuning Mode", selection: $mode) {
                ForEach(SliderTuningMode.allCases) { m in
                    Text(m.rawValue).tag(m)
                }
            }
            .pickerStyle(.segmented)

            if mode == .weights {
                focusPresetsAndModeStrip
                budgetBar
                ForEach(WeightGroupSpec.all) { grp in
                    macroWeightSliderCard(grp)
                }
            } else {
                ForEach(visibleSpecs) { spec in
                    directValueSliderRow(spec)
                }

                Button {
                    withAnimation(.easeInOut(duration: 0.2)) {
                        showAllFields.toggle()
                    }
                    MSAHaptics.selection()
                } label: {
                    HStack {
                        Spacer()
                        Text(showAllFields ? "Show Top 6 Overrides" : "Show All \(ProfileFieldSpec.all.count) Technical Knobs")
                            .font(MSATheme.mono(11, weight: .semibold))
                            .foregroundStyle(MSATheme.calm)
                        Image(systemName: showAllFields ? "chevron.up" : "chevron.down")
                            .font(.system(size: 10, weight: .bold))
                            .foregroundStyle(MSATheme.calm)
                        Spacer()
                    }
                    .padding(.vertical, 6)
                }
                .buttonStyle(.plain)
            }
        }
        .onAppear {
            syncFromSnapshot()
            if let demoBoost = ProcessInfo.processInfo.environment["MSA_DEMO_BOOST_MARGIN"],
               let targetPts = Double(demoBoost) {
                lockedKeys = ["risk"]
                localWeights = ProfileWeightBalancer.rebalance(
                    current: localWeights,
                    updates: ["margin": targetPts],
                    locked: lockedKeys,
                    autoBalance: true
                )
            }
        }
        .onChange(of: store.snapshot?.engine.profileWeights) { _, newWeights in
            guard !isDragging,
                  !store.busyKeys.contains("profile:weights"),
                  let norm = ProfileWeightBalancer.normalizeServerWeights(newWeights) else {
                return
            }
            localWeights = norm
        }
        .onChange(of: store.snapshot?.engine.profile) { _, newProf in
            guard !isDragging, let newProf else { return }
            for (k, v) in newProf {
                if let d = v.doubleValue { localValues[k] = d }
            }
        }
    }

    // MARK: - Focus Splits & Auto-Balance Toggle

    private var focusPresetsAndModeStrip: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                Button {
                    autoBalance.toggle()
                    MSAHaptics.selection()
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: autoBalance ? "arrow.triangle.2.circlepath" : "slider.horizontal.below.rectangle")
                            .font(.system(size: 9.5, weight: .bold))
                        Text(autoBalance ? "Auto-Balance" : "Slack Mode")
                            .font(MSATheme.mono(10, weight: .bold))
                    }
                    .foregroundStyle(autoBalance ? MSATheme.calm : MSATheme.anxiety)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 5)
                    .background((autoBalance ? MSATheme.calm : MSATheme.anxiety).opacity(0.14))
                    .clipShape(Capsule())
                    .overlay(
                        Capsule()
                            .strokeBorder((autoBalance ? MSATheme.calm : MSATheme.anxiety).opacity(0.45), lineWidth: 1)
                    )
                }
                .buttonStyle(.plain)

                ForEach(WeightFocusPreset.all) { fp in
                    Button {
                        MSAHaptics.impact()
                        lockedKeys.removeAll()
                        autoBalance = true
                        localWeights = fp.weights
                        store.commitProfileWeights(fp.weights, rebalance: true, locked: [])
                    } label: {
                        Text(fp.label)
                            .font(MSATheme.mono(10, weight: .semibold))
                            .foregroundStyle(MSATheme.text2)
                            .padding(.horizontal, 9)
                            .padding(.vertical, 5)
                            .background(MSATheme.raised)
                            .clipShape(Capsule())
                            .overlay(Capsule().strokeBorder(MSATheme.hairStrong, lineWidth: 1))
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }

    // MARK: - 3-Segment Zero-Sum Budget Bar

    private var budgetBar: some View {
        let used = min(100.0, max(0.0, totalWeightAllocated))
        let rem = max(0.0, 100.0 - used)
        let mShare = max(0.0, localWeights["margin"] ?? WeightGroupSpec.uniformShare) / 100.0
        let rShare = max(0.0, localWeights["risk"] ?? WeightGroupSpec.uniformShare) / 100.0
        let tShare = max(0.0, localWeights["tempo"] ?? WeightGroupSpec.uniformShare) / 100.0

        return VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 5) {
                Text(String(format: "%.1f / 100 pts", used))
                    .font(MSATheme.mono(10.5, weight: .bold))
                    .foregroundStyle(MSATheme.calm)
                if let pinned = lockedKeys.first {
                    Text("· \(pinned) pinned")
                        .font(MSATheme.mono(10, weight: .bold))
                        .foregroundStyle(MSATheme.anxiety)
                }
                Spacer(minLength: 4)
                if let mUsed = liveMarginUsedPct {
                    Text(String(format: "Used %.1f%% · ", mUsed))
                        .font(MSATheme.mono(9.5, weight: .medium))
                        .foregroundStyle(MSATheme.text2)
                }
                Text(rem > 0.05 ? String(format: "%.1f free", rem) : "1×=33.3")
                    .font(MSATheme.mono(9.5))
                    .foregroundStyle(rem > 0.05 ? MSATheme.anxiety : MSATheme.muted)
            }
            .lineLimit(1)
            .minimumScaleFactor(0.8)

            GeometryReader { geo in
                let w = max(0, geo.size.width - 4)
                HStack(spacing: 2) {
                    Capsule()
                        .fill(MSATheme.calm)
                        .frame(width: max(0, w * mShare))
                    Capsule()
                        .fill(MSATheme.anxiety)
                        .frame(width: max(0, w * rShare))
                    Capsule()
                        .fill(MSATheme.info)
                        .frame(width: max(0, w * tShare))
                    Spacer(minLength: 0)
                }
                .background(Capsule().fill(MSATheme.raised2))
                .clipShape(Capsule())
            }
            .frame(height: 6)
        }
        .padding(.vertical, 2)
    }

    // MARK: - 3-Slider Macro Weight Card

    private func groupAccent(_ group: WeightGroupID) -> Color {
        switch group {
        case .margin: return MSATheme.calm
        case .risk: return MSATheme.anxiety
        case .tempo: return MSATheme.info
        }
    }

    private func macroWeightSliderCard(_ grp: WeightGroupSpec) -> some View {
        let w = localWeights[grp.key] ?? WeightGroupSpec.uniformShare
        let isPinned = lockedKeys.contains(grp.key)
        let pinnedOthers = lockedKeys.subtracting([grp.key]).reduce(0.0) {
            $0 + (localWeights[$1] ?? WeightGroupSpec.uniformShare)
        }
        let maxDrag = max(0.0, 100.0 - pinnedOthers)
        let factor = w / WeightGroupSpec.uniformShare
        let isShifted = abs(factor - 1.0) > 0.015
        let accent = groupAccent(grp.group)

        return VStack(alignment: .leading, spacing: 7) {
            HStack(spacing: 7) {
                Button {
                    MSAHaptics.selection()
                    if isPinned {
                        lockedKeys.remove(grp.key)
                    } else if autoBalance {
                        // In a 3-slider zero-sum budget, pinning 1 slider keeps the other 2 trading 1-for-1 cleanly.
                        lockedKeys = [grp.key]
                    } else {
                        lockedKeys.insert(grp.key)
                    }
                } label: {
                    Image(systemName: isPinned ? "lock.fill" : "lock.open")
                        .font(.system(size: 10.5, weight: .bold))
                        .foregroundStyle(isPinned ? MSATheme.anxiety : MSATheme.faint)
                        .frame(width: 24, height: 24)
                        .background(isPinned ? MSATheme.anxiety.opacity(0.16) : MSATheme.raised2)
                        .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
                }
                .buttonStyle(.plain)

                Image(systemName: grp.symbol)
                    .font(.system(size: 12, weight: .bold))
                    .foregroundStyle(accent)

                VStack(alignment: .leading, spacing: 1) {
                    Text(grp.title)
                        .font(.system(size: 12.5, weight: .bold))
                        .foregroundStyle(MSATheme.text)
                        .lineLimit(1)
                    Text(grp.subtitle)
                        .font(.system(size: 10, weight: .regular))
                        .foregroundStyle(MSATheme.muted)
                        .lineLimit(1)
                }

                Spacer(minLength: 4)

                Text(String(format: "%.1f pts (×%.2f)", w, factor))
                    .font(MSATheme.mono(10.5, weight: .bold))
                    .foregroundStyle(isShifted ? accent : MSATheme.text2)
            }

            // Full 0...100 track — 33.3 pts sits naturally at 1/3 across the track
            Slider(
                value: Binding(
                    get: { w },
                    set: { rawNew in
                        let clamped = min(maxDrag, max(0.0, rawNew))
                        localWeights = ProfileWeightBalancer.rebalance(
                            current: localWeights,
                            updates: [grp.key: clamped],
                            locked: lockedKeys,
                            autoBalance: autoBalance
                        )
                    }
                ),
                in: 0...100,
                onEditingChanged: { editing in
                    isDragging = editing
                    if !editing {
                        MSAHaptics.selection()
                        store.commitProfileWeights(localWeights, rebalance: autoBalance, locked: lockedKeys)
                    }
                }
            )
            .tint(isPinned ? MSATheme.anxiety : accent)
            .disabled(isPinned)

            // Live Base → Effective Readout Pills
            HStack(spacing: 5) {
                ForEach(grp.metrics) { m in
                    if let spec = ProfileFieldSpec.byKey[m.fieldKey] {
                        let baseVal = store.snapshot?.engine.profile?[m.fieldKey]?.doubleValue ?? spec.neutral
                        let eff = spec.effectiveValue(base: baseVal, weight: w)
                        let metricShifted = eff != nil && abs((eff ?? baseVal) - baseVal) > 1e-4

                        HStack(spacing: 3) {
                            Text(m.shortLabel)
                                .font(.system(size: 9.5, weight: .medium))
                                .foregroundStyle(MSATheme.muted)
                            Text("\(m.format(baseVal))→\(m.format(eff))")
                                .font(MSATheme.mono(9.5, weight: metricShifted ? .bold : .medium))
                                .foregroundStyle(metricShifted ? accent : MSATheme.text2)
                        }
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 4)
                        .padding(.horizontal, 5)
                        .background(MSATheme.bg.opacity(0.65))
                        .clipShape(RoundedRectangle(cornerRadius: 5, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 5, style: .continuous)
                                .strokeBorder(metricShifted ? accent.opacity(0.35) : MSATheme.hair, lineWidth: 1)
                        )
                    }
                }
            }
        }
        .padding(10)
        .background(isPinned ? MSATheme.anxiety.opacity(0.07) : MSATheme.raised)
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(isPinned ? MSATheme.anxiety.opacity(0.4) : MSATheme.hair, lineWidth: 1)
        )
    }

    // MARK: - Direct Value Slider Row

    private func directValueSliderRow(_ spec: ProfileFieldSpec) -> some View {
        let serverVal = store.snapshot?.engine.profile?[spec.key]
        let isNull = (serverVal == nil || serverVal == .null) && spec.nullable
        let curVal = localValues[spec.key] ?? serverVal?.doubleValue ?? spec.neutral

        return VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(spec.label)
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(MSATheme.text)
                Spacer()
                if spec.nullable {
                    Button {
                        let nextVal: Double? = isNull ? (spec.onDefault ?? spec.neutral) : nil
                        if let v = nextVal { localValues[spec.key] = v }
                        store.commitProfileField(key: spec.key, value: nextVal)
                    } label: {
                        Text(isNull ? "OFF" : "ON")
                            .font(MSATheme.mono(9.5, weight: .bold))
                            .foregroundStyle(isNull ? MSATheme.muted : MSATheme.calm)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2)
                            .background((isNull ? MSATheme.muted : MSATheme.calm).opacity(0.14))
                            .clipShape(Capsule())
                    }
                    .buttonStyle(.plain)
                }
                Text(isNull ? "off" : fmtVal(curVal))
                    .font(MSATheme.mono(11.5, weight: .bold))
                    .foregroundStyle(MSATheme.calm)
                    .frame(minWidth: 48, alignment: .trailing)
            }

            if !isNull {
                Slider(
                    value: Binding(
                        get: { curVal },
                        set: { localValues[spec.key] = $0 }
                    ),
                    in: spec.min...spec.max,
                    step: spec.step,
                    onEditingChanged: { editing in
                        isDragging = editing
                        if !editing, let v = localValues[spec.key] {
                            store.commitProfileField(key: spec.key, value: v)
                        }
                    }
                )
                .tint(MSATheme.calm)
            }
        }
        .padding(8)
        .background(MSATheme.raised)
        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
    }

    // MARK: - Helpers

    private func syncFromSnapshot() {
        if let norm = ProfileWeightBalancer.normalizeServerWeights(store.snapshot?.engine.profileWeights) {
            localWeights = norm
        } else {
            localWeights = ProfileWeightBalancer.uniformWeights()
        }
        if let sp = store.snapshot?.engine.profile {
            for (k, v) in sp {
                if let d = v.doubleValue { localValues[k] = d }
            }
        }
    }

    private func fmtVal(_ v: Double) -> String {
        if v == floor(v) { return String(format: "%.1f", v) }
        if abs(v) < 0.1 { return String(format: "%.3f", v) }
        return String(format: "%.2f", v)
    }
}
