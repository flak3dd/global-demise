# MacroSentiment α — Native iPhone App (`ios/`)

Native **SwiftUI + Swift Charts + WidgetKit + ActivityKit + MapKit** iOS companion and operator console for **MacroSentiment α (v3.2)** and the **GX10 Tailscale Trading Bot Stack**.

## Capabilities Included

1. **Dynamic Island & Lock Screen Live Activity (`ActivityKit`)** — Pin live paper equity, net P&L, active regime (`CALM`/`ANXIETY`/`PANIC`/`EUPHORIA`), open contract count, and circuit-breaker health directly to the iPhone Dynamic Island and Lock Screen (`Shared/TradingActivityAttributes.swift`, `Services/LiveActivityManager.swift`, `MacroSentimentWidgets`).
2. **Home Screen, Lock Screen & StandBy Widgets (`WidgetKit`)** — Embedded `MacroSentimentWidgets.appex` extension providing `.systemSmall`, `.systemMedium`, and `.accessoryRectangular` widgets polling `:8091/api/state` and `:8090/api/results`.
3. **Face ID / Optic ID Biometric Gate (`LocalAuthentication`)** — Guards **Engage Kill Switch**, **Flatten All**, **Circuit Breaker `RESET`**, and unmasking `MSA_API_TOKEN` (`Services/BiometricGate.swift`).
4. **Interactive Strategy Profile & 100-Point Influence Weight Sliders** — Zero-sum `100.0 pt` influence sliders (`POST /api/profile/weights`) and direct parameter value sliders (`POST /api/profile`) with live `base → effective` preview and reset (`Views/ProfileSlidersCard.swift`).
5. **True OHLC Candlesticks, Sub-Bar Live Tick Ribbon & Crosshair Scrub HUD** — Toggleable `Candles` vs `Line` chart, `30B`/`90B`/`ALL` & `LIVE`/`120M`/`ALL` windows, `/api/ticks` sub-bar ribbon, and touch-drag OHLC + sentiment crosshair readout (`Views/TerminalTabView.swift`).
6. **Real-Time Alert Notifications (`UserNotifications`)** — Foreground/background banner alerts on order fills, `PANIC`/`EUPHORIA` regime flips, circuit-breaker trips, and GX10 bot degradation, with per-channel toggles and a 1-tap **Test Alert** trigger (`Services/AlertMonitor.swift`).
7. **Interactive Geopolitical Conflict Map (`MapKit`)** — Dark native `MapKit` view plotting CFR conflicts (`lat`/`lon`) as severity-scaled pins with region quick-zoom pills (`Global`, `MidEast`, `Europe`, `Asia`, `Africa`, `Americas`) and tap-through conflict dossiers (`Views/WorldFleetTabView.swift`).
8. **Pump.fun `:8092` Live Analytics & MSA-Sentinel Supervisor** — Native Pump.fun V3 bonding-curve telemetry + `ALL`/`LIVE`/`PAPER` sniper/TWAP trade blotter (`:8092/api/stats`, `/api/paper/trades`), plus **MSA-Sentinel** epistemic health (`N_eff`, panic episodes, provider feeds, read-only SQLite counts via `/api/sentinel`) and algebraic **Twin Ablation Attribution** (`Views/WorldFleetTabView.swift`).

## Quick Start

```bash
make ios-sim     # Build App + WidgetKit Extension, boot iPhone 17 Pro Simulator, install & launch
make ios-test    # Run MacroSentimentIOSTests unit suite in Simulator
make ios-open    # Open ios/MacroSentimentIOS.xcodeproj in Xcode
```

## Physical iPhone Deployment

1. Connect your iPhone to Tailscale (`100.67.13.78:8090`, `:8091`, `:8092`).
2. Run `make ios-open` and select your Apple ID / Team under **Signing & Capabilities** for both `MacroSentimentIOS` and `MacroSentimentWidgets`, then press **`⌘R`**.
3. Tap **`Unlock`** (or the top-left **`GX10`** pill), tap **Paste Clipboard** to save `MSA_API_TOKEN` into the iOS Keychain, and tap **Save & Connect**.
