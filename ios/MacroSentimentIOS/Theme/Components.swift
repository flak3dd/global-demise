import SwiftUI

struct SurfaceCard<Content: View>: View {
    var padding: CGFloat = 14
    var accentEdge: Color? = nil
    @ViewBuilder let content: () -> Content

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            content()
        }
        .padding(padding)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(MSATheme.panel)
        .overlay(alignment: .top) {
            if let accentEdge {
                Rectangle()
                    .fill(accentEdge.opacity(0.85))
                    .frame(height: 2)
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(MSATheme.hair, lineWidth: 1)
        )
    }
}

struct RegimePill: View {
    let state: String

    var body: some View {
        let color = MSATheme.regimeColor(state)
        HStack(spacing: 5) {
            Circle()
                .fill(color)
                .frame(width: 6, height: 6)
            Text(state.uppercased())
                .font(MSATheme.mono(10, weight: .bold))
                .tracking(0.5)
        }
        .foregroundStyle(color)
        .padding(.horizontal, 8)
        .padding(.vertical, 4)
        .background(color.opacity(0.14))
        .clipShape(Capsule())
        .overlay(Capsule().strokeBorder(color.opacity(0.35), lineWidth: 1))
    }
}

/// Tactile Trading / Watching execution toggle mirroring `.mstrip-exec-toggle` on web.
struct ExecutionSwitchButton: View {
    let isTrading: Bool
    var compact: Bool = false
    let isBusy: Bool
    let action: () -> Void

    var body: some View {
        let activeColor = MSATheme.calm
        Button(action: action) {
            HStack(spacing: 6) {
                if isBusy {
                    ProgressView()
                        .controlSize(.mini)
                        .tint(isTrading ? activeColor : MSATheme.muted)
                } else {
                    Circle()
                        .fill(isTrading ? activeColor : MSATheme.faint)
                        .frame(width: 7, height: 7)
                        .shadow(color: isTrading ? activeColor.opacity(0.8) : .clear, radius: 4)
                }
                Text(compact ? (isTrading ? "ACTIVE" : "WATCH") : (isTrading ? "ACTIVE" : "WATCHING"))
                    .font(MSATheme.mono(compact ? 10.5 : 11, weight: .bold))
                    .tracking(0.4)
            }
            .foregroundStyle(isTrading ? activeColor : MSATheme.text2)
            .padding(.horizontal, compact ? 9 : 11)
            .padding(.vertical, compact ? 5 : 6)
            .background(isTrading ? activeColor.opacity(0.15) : MSATheme.raised)
            .clipShape(Capsule())
            .overlay(
                Capsule()
                    .strokeBorder(isTrading ? activeColor.opacity(0.55) : MSATheme.hairStrong, lineWidth: 1)
            )
        }
        .buttonStyle(.plain)
        .disabled(isBusy)
        .accessibilityLabel(isTrading ? "Active: trading enabled. Tap to switch to Watching." : "Watching only. Tap to make Active.")
    }
}

struct MetricTile: View {
    let label: String
    let value: String
    var valueColor: Color = MSATheme.text
    var detail: String? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(label.uppercased())
                .font(.system(size: 10, weight: .semibold))
                .tracking(0.4)
                .foregroundStyle(MSATheme.muted)
                .lineLimit(1)
                .minimumScaleFactor(0.75)
            Text(value)
                .font(MSATheme.mono(14, weight: .semibold))
                .foregroundStyle(valueColor)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
            if let detail {
                Text(detail)
                    .font(MSATheme.mono(10))
                    .foregroundStyle(MSATheme.faint)
                    .lineLimit(1)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10)
        .background(MSATheme.raised)
        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(MSATheme.hair, lineWidth: 1)
        )
    }
}

struct BipolarGaugeBar: View {
    let label: String
    /// Expected range [-1, 1]
    let value: Double

    var body: some View {
        let clamped = max(-1.0, min(1.0, value))
        // Direction signal (long vs short), not P&L → neutral direction hues.
        let color = clamped >= 0 ? MSATheme.long : MSATheme.short
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(label)
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                Text(MSAFormat.signed(value, decimals: 2))
                    .font(MSATheme.mono(11.5, weight: .semibold))
                    .foregroundStyle(MSATheme.directionColor(value))
            }
            GeometryReader { geo in
                let mid = geo.size.width / 2.0
                let span = abs(clamped) * mid
                ZStack(alignment: .leading) {
                    Capsule()
                        .fill(MSATheme.raised2)
                    Rectangle()
                        .fill(MSATheme.hairStrong)
                        .frame(width: 1)
                        .offset(x: mid)
                    Capsule()
                        .fill(color)
                        .frame(width: max(2, span))
                        .offset(x: clamped >= 0 ? mid : (mid - span))
                }
            }
            .frame(height: 6)
        }
    }
}

struct ConnectionStatusHeader: View {
    @ObservedObject var store: ConsoleStore

    var body: some View {
        HStack(spacing: 8) {
            // Re-evaluate staleness every few seconds even when no new messages arrive.
            TimelineView(.periodic(from: .now, by: 3)) { context in
                let stale = store.isFeedStale(now: context.date)
                Button {
                    store.showServerSheet = true
                } label: {
                    HStack(spacing: 6) {
                        Circle()
                            .fill(dotColor(stale: stale))
                            .frame(width: 7, height: 7)
                        Text(store.preset.shortBadgeLabel)
                            .font(MSATheme.mono(11, weight: .bold))
                            .foregroundStyle(MSATheme.text)
                            .lineLimit(1)
                        Text("·")
                            .foregroundStyle(MSATheme.faint)
                        Text(statusText(stale: stale, now: context.date))
                            .font(MSATheme.mono(10.5, weight: .semibold))
                            .foregroundStyle(dotColor(stale: stale))
                            .lineLimit(1)
                        Image(systemName: "chevron.down")
                            .font(.system(size: 9, weight: .bold))
                            .foregroundStyle(MSATheme.muted)
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 6)
                    .background(stale ? MSATheme.anxiety.opacity(0.12) : MSATheme.raised)
                    .clipShape(Capsule())
                    .overlay(Capsule().strokeBorder(stale ? MSATheme.anxiety.opacity(0.55) : MSATheme.hairStrong, lineWidth: 1))
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("server-status-pill")
                .accessibilityLabel("Server \(store.preset.shortBadgeLabel), \(statusText(stale: stale, now: context.date))")
            }

            Spacer()

            if let snap = store.snapshot {
                let status = snap.engine.status.lowercased()
                let isRunning = (status == "running" || status == "warming")
                Button {
                    store.toggleEngineRunPause()
                } label: {
                    HStack(spacing: 5) {
                        Image(systemName: isRunning ? "pause.fill" : "play.fill")
                            .font(.system(size: 10, weight: .bold))
                        Text(isRunning ? "Pause" : "Start")
                            .font(.system(size: 11.5, weight: .semibold))
                    }
                    .foregroundStyle(MSATheme.text)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 6)
                    .background(MSATheme.raised)
                    .clipShape(Capsule())
                    .overlay(Capsule().strokeBorder(MSATheme.hairStrong, lineWidth: 1))
                }
                .buttonStyle(.plain)
                .disabled(store.busyKeys.contains("engine:run"))
            }
        }
    }

    private func dotColor(stale: Bool) -> Color {
        if store.snapshot?.engine.status == "killed" { return MSATheme.panic }
        if stale { return MSATheme.anxiety }
        if store.snapshot?.engine.status == "paused" { return MSATheme.anxiety }
        if store.snapshot == nil, store.connectionState != .offline { return MSATheme.info }
        switch store.connectionState {
        case .live: return MSATheme.calm
        case .readOnlyAuthRequired: return MSATheme.anxiety
        case .connecting, .reconnecting: return MSATheme.info
        case .offline: return MSATheme.panic
        }
    }

    private func statusText(stale: Bool, now: Date) -> String {
        if let engStatus = store.snapshot?.engine.status {
            if engStatus == "killed" { return "KILLED" }
        }
        if stale {
            let age = store.lastServerUpdate.map { Int(now.timeIntervalSince($0)) }
            return "STALE · \(MSAFormat.compactAge(seconds: age))"
        }
        if store.snapshot?.engine.status == "paused" { return "PAUSED" }
        if store.snapshot == nil {
            return store.connectionState == .offline ? "OFFLINE" : "SYNCING…"
        }
        switch store.connectionState {
        case .live:
            return (store.snapshot?.engine.feed == "live") ? "LIVE" : "SIM"
        case .readOnlyAuthRequired:
            return "TOKEN REQ"
        case .connecting:
            return "SYNCING…"
        case .reconnecting:
            return "RETRYING"
        case .offline:
            return "OFFLINE"
        }
    }
}

struct AuthGateBanner: View {
    @ObservedObject var store: ConsoleStore

    var body: some View {
        if store.connectionState == .readOnlyAuthRequired {
            HStack(spacing: 10) {
                Image(systemName: "lock.shield.fill")
                    .font(.system(size: 16))
                    .foregroundStyle(MSATheme.anxiety)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Operator Token Required")
                        .font(.system(size: 12.5, weight: .semibold))
                        .foregroundStyle(MSATheme.text)
                    Text("Viewing read-only snapshot. Enter MSA_API_TOKEN for live stream & switches.")
                        .font(.system(size: 11))
                        .foregroundStyle(MSATheme.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 4)
                Button("Unlock") {
                    store.showServerSheet = true
                }
                .font(.system(size: 12, weight: .bold))
                .foregroundStyle(MSATheme.bg)
                .padding(.horizontal, 11)
                .padding(.vertical, 6)
                .background(MSATheme.anxiety)
                .clipShape(Capsule())
            }
            .padding(11)
            .background(MSATheme.anxiety.opacity(0.12))
            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(MSATheme.anxiety.opacity(0.4), lineWidth: 1)
            )
        } else if store.connectionState == .offline {
            HStack(spacing: 10) {
                Image(systemName: "wifi.exclamationmark")
                    .font(.system(size: 16))
                    .foregroundStyle(MSATheme.panic)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Server Unreachable")
                        .font(.system(size: 12.5, weight: .semibold))
                        .foregroundStyle(MSATheme.text)
                    Text(store.lastConnectionError ?? store.preset.consoleBaseURL)
                        .font(.system(size: 11))
                        .foregroundStyle(MSATheme.muted)
                        .lineLimit(2)
                }
                Spacer(minLength: 4)
                Button("Server") {
                    store.showServerSheet = true
                }
                .font(.system(size: 12, weight: .bold))
                .foregroundStyle(MSATheme.text)
                .padding(.horizontal, 11)
                .padding(.vertical, 6)
                .background(MSATheme.raised2)
                .clipShape(Capsule())
            }
            .padding(11)
            .background(MSATheme.panic.opacity(0.12))
            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(MSATheme.panic.opacity(0.4), lineWidth: 1)
            )
        }
    }
}

struct ToastOverlayView: View {
    let toast: ToastItem?

    var body: some View {
        if let toast {
            HStack(spacing: 10) {
                Image(systemName: toast.isError ? "exclamationmark.triangle.fill" : "checkmark.circle.fill")
                    .foregroundStyle(toast.isError ? MSATheme.negative : MSATheme.calm)
                VStack(alignment: .leading, spacing: 1) {
                    Text(toast.title)
                        .font(.system(size: 12.5, weight: .semibold))
                        .foregroundStyle(MSATheme.text)
                    if let sub = toast.subtitle, !sub.isEmpty {
                        Text(sub)
                            .font(MSATheme.mono(10.5))
                            .foregroundStyle(toast.isError ? MSATheme.text2 : MSATheme.muted)
                            .lineLimit(toast.isError ? 4 : 2)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            .background(MSATheme.raised2.opacity(0.97))
            .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .strokeBorder(toast.isError ? MSATheme.negative.opacity(0.45) : MSATheme.calm.opacity(0.45), lineWidth: 1)
            )
            .shadow(color: .black.opacity(0.45), radius: 12, y: 6)
            .padding(.horizontal, 16)
            .transition(.move(edge: .bottom).combined(with: .opacity))
        }
    }
}

// MARK: - Tab Scroll Container (bottom insets matched to the floating tab bar)

enum MSALayout {
    /// Identifier of the invisible last row in every tab (used by `MSA_SCROLL_TO=tab-bottom`).
    static let bottomAnchor = "tab-bottom"
    /// Extra breathing room below the last card, on top of the system tab-bar safe area,
    /// so the final card always scrolls fully clear of the floating (glass) tab bar.
    static let tabBarClearance: CGFloat = 24
    /// Height of the opaque scrim drawn under the tab bar so content behind it stays legible.
    static let tabBarScrimHeight: CGFloat = 120
}

/// Shared scroll container for the five root tabs: consistent padding, bottom clearance for the floating
/// tab bar, a legibility scrim behind it, and the `MSA_SCROLL_TO` launch hook.
struct MSATabScroll<Content: View>: View {
    var spacing: CGFloat = 12
    @ViewBuilder let content: () -> Content

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                VStack(spacing: spacing) {
                    content()
                    Color.clear
                        .frame(height: 1)
                        .id(MSALayout.bottomAnchor)
                }
                .padding(.horizontal, 14)
                .padding(.top, 8)
                .padding(.bottom, MSALayout.tabBarClearance)
            }
            .modifier(MSABottomEdgeEffect())
            .onAppear {
                if let target = ProcessInfo.processInfo.environment["MSA_SCROLL_TO"], !target.isEmpty {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) {
                        proxy.scrollTo(target, anchor: target == MSALayout.bottomAnchor ? .bottom : .top)
                    }
                }
            }
        }
        .background(MSATheme.bg.ignoresSafeArea())
        .overlay(alignment: .bottom) {
            // Sits *under* the floating tab bar (the bar is drawn above tab content) and fades content out.
            LinearGradient(
                stops: [
                    .init(color: MSATheme.bg.opacity(0.0), location: 0.0),
                    .init(color: MSATheme.bg.opacity(0.82), location: 0.45),
                    .init(color: MSATheme.bg.opacity(0.97), location: 1.0),
                ],
                startPoint: .top,
                endPoint: .bottom
            )
            .frame(height: MSALayout.tabBarScrimHeight)
            .ignoresSafeArea(.container, edges: .bottom)
            .allowsHitTesting(false)
        }
    }
}

private struct MSABottomEdgeEffect: ViewModifier {
    func body(content: Content) -> some View {
        if #available(iOS 26.0, *) {
            content.scrollEdgeEffectStyle(.hard, for: .bottom)
        } else {
            content
        }
    }
}

// MARK: - Press-and-Hold Confirmation (Kill switch)

/// Destructive button that only fires after a continuous press of `duration` seconds, with a progress fill.
/// The caller still runs its own confirm + biometric flow afterwards.
struct HoldToConfirmButton: View {
    let title: String
    var holdingTitle: String = "Keep holding…"
    let systemImage: String
    var tint: Color = MSATheme.kill
    var duration: Double = 0.8
    var isEnabled: Bool = true
    let onConfirmed: () -> Void

    @State private var progress: CGFloat = 0
    @State private var isPressing = false

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 9, style: .continuous)
        ZStack(alignment: .leading) {
            shape.fill(tint.opacity(0.16))
            GeometryReader { geo in
                shape
                    .fill(tint)
                    .frame(width: geo.size.width * progress)
            }
            HStack(spacing: 8) {
                Image(systemName: systemImage)
                    .font(.system(size: 14, weight: .bold))
                Text(isPressing ? holdingTitle : title)
                    .font(.system(size: 13.5, weight: .bold))
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
            .foregroundStyle(.white)
            .frame(maxWidth: .infinity)
        }
        .frame(height: 46)
        .clipShape(shape)
        .overlay(shape.strokeBorder(tint.opacity(0.85), lineWidth: 1.2))
        .contentShape(shape)
        .opacity(isEnabled ? 1 : 0.38)
        .onLongPressGesture(
            minimumDuration: duration,
            maximumDistance: 40,
            perform: {
                guard isEnabled else { return }
                MSAHaptics.impact()
                isPressing = false
                withAnimation(.easeOut(duration: 0.25)) { progress = 0 }
                onConfirmed()
            },
            onPressingChanged: { pressing in
                guard isEnabled else { return }
                isPressing = pressing
                if pressing {
                    MSAHaptics.selection()
                    withAnimation(.linear(duration: duration)) { progress = 1 }
                } else {
                    withAnimation(.easeOut(duration: 0.2)) { progress = 0 }
                }
            }
        )
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(title)
        .accessibilityHint("Press and hold to arm. A final confirmation and Face ID check follow.")
        .accessibilityAddTraits(.isButton)
        .accessibilityAction {
            if isEnabled { onConfirmed() }
        }
    }
}

// MARK: - Margin Utilisation Gauge (used vs reserve vs free, against the book margin cap)

struct MarginUtilisationGauge: View {
    let portfolio: PortfolioView

    var body: some View {
        let used = max(0, portfolio.initialMarginUsed)
        let reserve = max(0, portfolio.tacticalReserve)
        let free = max(0, portfolio.marginFreeBook)
        let cap = portfolio.marginCap
        let total = max(1, used + reserve + free)
        let usedOfCap = cap > 0 ? used / cap * 100.0 : 0
        let usedColor: Color = usedOfCap >= 85 ? MSATheme.panic : (usedOfCap >= 60 ? MSATheme.anxiety : MSATheme.calm)

        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("MARGIN UTILISATION")
                    .font(.system(size: 10.5, weight: .bold))
                    .tracking(0.6)
                    .foregroundStyle(MSATheme.muted)
                Spacer()
                Text("\(MSAFormat.pct(usedOfCap, decimals: 1)) of cap")
                    .font(MSATheme.mono(11, weight: .bold))
                    .foregroundStyle(usedOfCap > 0.05 ? usedColor : MSATheme.text2)
            }

            GeometryReader { geo in
                let w = geo.size.width
                HStack(spacing: 0) {
                    Rectangle().fill(usedColor).frame(width: w * used / total)
                    Rectangle().fill(MSATheme.info.opacity(0.45)).frame(width: w * reserve / total)
                    Rectangle().fill(MSATheme.raised2).frame(width: w * free / total)
                }
                .clipShape(Capsule())
                .overlay(Capsule().strokeBorder(MSATheme.hairStrong, lineWidth: 1))
            }
            .frame(height: 10)
            .accessibilityElement()
            .accessibilityLabel("Margin used \(MSAFormat.pct(usedOfCap, decimals: 0)) of cap")

            HStack(spacing: 12) {
                legend("Used", MSAFormat.usd(used, decimals: 0), color: usedColor)
                legend("Reserve", MSAFormat.usd(reserve, decimals: 0), color: MSATheme.info.opacity(0.7))
                legend("Free", MSAFormat.usd(free, decimals: 0), color: MSATheme.hairStrong)
                Spacer(minLength: 0)
            }

            Text("Cap \(MSAFormat.usd(cap, decimals: 0)) · \(MSAFormat.pct(portfolio.marginCapPct ?? 0, decimals: 0)) of equity · \(MSAFormat.pct(portfolio.marginUsedPct ?? 0, decimals: 1)) of equity in use")
                .font(MSATheme.mono(10))
                .foregroundStyle(MSATheme.muted)
                .lineLimit(2)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private func legend(_ label: String, _ value: String, color: Color) -> some View {
        HStack(spacing: 5) {
            RoundedRectangle(cornerRadius: 2).fill(color).frame(width: 8, height: 8)
            VStack(alignment: .leading, spacing: 0) {
                Text(label.uppercased())
                    .font(.system(size: 9, weight: .semibold))
                    .foregroundStyle(MSATheme.muted)
                Text(value)
                    .font(MSATheme.mono(11, weight: .semibold))
                    .foregroundStyle(MSATheme.text)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
        }
    }
}
