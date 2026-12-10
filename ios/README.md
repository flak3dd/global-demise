# MacroSentiment α — Native iPhone App (`ios/`)

Native **SwiftUI + Swift Charts + WidgetKit + ActivityKit + MapKit** iOS companion and operator console for **MacroSentiment α (v3.2)** and the **GX10 Tailscale Trading Bot Stack**.

## Capabilities Included

1. **Dynamic Island & Lock Screen Live Activity (`ActivityKit`)** — Pin live paper equity, net P&L, active regime (`CALM`/`ANXIETY`/`PANIC`/`EUPHORIA`), open contract count, and circuit-breaker health directly to the iPhone Dynamic Island and Lock Screen (`Shared/TradingActivityAttributes.swift`, `Services/LiveActivityManager.swift`, `MacroSentimentWidgets`).
2. **Home Screen, Lock Screen & StandBy Widgets (`WidgetKit`)** — Embedded `MacroSentimentWidgets.appex` extension providing `.systemSmall`, `.systemMedium`, and `.accessoryRectangular` widgets polling `:8091/api/state` and `:8090/api/results`.
3. **Face ID / Optic ID Biometric Gate (`LocalAuthentication`)** — Guards **Engage Kill Switch**, **Flatten All**, **Circuit Breaker `RESET`**, and unmasking `MSA_API_TOKEN` (`Services/BiometricGate.swift`).
4. **Interactive Strategy Profile & 100-Point Influence Weight Sliders** — Zero-sum `100.0 pt` influence sliders (`POST /api/profile/weights`) and direct parameter value sliders (`POST /api/profile`) with live `base → effective` preview and reset (`Views/ProfileSlidersCard.swift`).
5. **True OHLC Candlesticks, Sub-Bar Live Tick Ribbon & Crosshair Scrub HUD** — Toggleable `Candles` vs `Line` chart, `30B`/`90B`/`ALL` & `LIVE`/`120M`/`ALL` windows, `/api/ticks` sub-bar ribbon, and touch-drag OHLC + sentiment crosshair readout (`Views/TerminalTabView.swift`).
6. **First-Class Mobile & Push Alerting (`UserNotifications` + APNs + Telegram + Webhooks)** — Instant actionable notifications (with `.timeSensitive` interruption level and quick-action buttons) for **`stale_feed`**, **circuit-breaker state changes**, **upcoming contract rolls** (≤3d or entering roll window), **disaster stops / margin calls**, and **Sentinel CUSUM drift alarms**, plus fills, regime flips, and GX10 fleet health (`Services/AlertMonitor.swift`, `backend/src/macrosentiment/alerts.py`).
7. **Interactive Geopolitical Conflict Map (`MapKit`)** — Dark native `MapKit` view plotting CFR conflicts (`lat`/`lon`) as severity-scaled pins with region quick-zoom pills (`Global`, `MidEast`, `Europe`, `Asia`, `Africa`, `Americas`) and tap-through conflict dossiers (`Views/WorldFleetTabView.swift`).
8. **Pump.fun `:8092` Live Analytics & MSA-Sentinel Supervisor** — Native Pump.fun V3 bonding-curve telemetry + `ALL`/`LIVE`/`PAPER` sniper/TWAP trade blotter (`:8092/api/stats`, `/api/paper/trades`), plus **MSA-Sentinel** epistemic health (`N_eff`, panic episodes, provider feeds, CUSUM drift alarms, read-only SQLite counts via `/api/sentinel`) and algebraic **Twin Ablation Attribution** (`Views/WorldFleetTabView.swift`).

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

---

## First-Class Mobile & Push Alerting

Both the trading engine (`macrosentiment.engine`) and the read-only supervisor (`macrosentiment.sentinel`) route high-signal operational alerts through a shared non-blocking `AlertDispatcher` (`backend/src/macrosentiment/alerts.py`) with per-key cooldown deduplication and automatic secret redaction.

### Actionable Alert Triggers

| Kind | Source | Severity | Trigger Condition & Recommended Action |
| :--- | :--- | :--- | :--- |
| `stale_feed` | Engine + Sentinel + iOS | `critical` | Bar validation fault, live feed silent beyond `MSA_LIVE_STALE_GRACE_MIN`, or Sentinel sees >2 stalled passes during an open Globex session. New risk entries auto-freeze. |
| `breaker_transition` | Engine + Sentinel + iOS | `critical` / `warn` | Any portfolio circuit breaker state change (`normal`, `risk_halved`, `halted`, `probation`, `locked`), 2% CME daily loss stop, kill switch, or manual reset. |
| `upcoming_roll` | Engine + iOS | `warn` / `info` | Open direction-book position enters `days_to_roll <= MSA_ROLL_ALERT_DAYS` (default `3`) or the roll window, plus calendar-spread roll execution confirmation. |
| `disaster_stop` | Engine + iOS | `critical` | Protective `disaster_stop` or `margin_call` forced liquidation fill (bar or live sub-bar tick). |
| `cusum_alarm` | Sentinel + iOS | `warn` | Two-sided tabular CUSUM breaches threshold `h` on standardised forecast residuals or `full_v32 − tbill` excess returns. |

### 1. Apple Push Notification Service (APNs)

Receive alerts even when the iPhone app is terminated or backgrounded:

1. In **Xcode → Signing & Capabilities** on the `MacroSentimentIOS` target, add **Push Notifications** and **Background Modes → Remote notifications**.
2. In the [Apple Developer Portal](https://developer.apple.com/account/resources/authkeys/list), create an **Apple Push Notifications service (APNs)** `.p8` Auth Key and note your **Key ID** and **Team ID**.
3. Export the backend environment variables before launching the engine and Sentinel:
   ```bash
   export MSA_APNS_KEY_PATH="$HOME/.secrets/AuthKey_XXXXXXXXXX.p8"
   export MSA_APNS_KEY_ID="XXXXXXXXXX"
   export MSA_APNS_TEAM_ID="YYYYYYYYYY"
   export MSA_APNS_BUNDLE_ID="ai.macrosentiment.ios"
   export MSA_APNS_SANDBOX="1"   # set 0 for TestFlight / App Store builds
   # Optional: route APNs JSON through a custom relay gateway instead of direct HTTP/2
   # export MSA_APNS_RELAY_URL="https://push-relay.internal/apns"
   ```
4. Launch the iOS app on a physical iPhone and connect with your `MSA_API_TOKEN`: `MSAPushAppDelegate` automatically captures the device's APNs token and registers it via `POST /api/alerts/devices` (persisted in SQLite `alert_devices`). You can also statically seed tokens via `MSA_APNS_DEVICE_TOKENS="hex1,hex2"`.

### 2. Telegram Bot API

1. Create a bot via `@BotFather` and obtain your bot token and personal/group chat ID.
2. Export:
   ```bash
   export MSA_TELEGRAM_BOT_TOKEN="123456789:AA..."
   export MSA_TELEGRAM_CHAT_ID="987654321"
   # Sentinel inherits MSA_* automatically, or override with SENTINEL_TELEGRAM_*
   ```
   The bot token is automatically registered with `log_hygiene.install_token_redaction` so it is never written to logs.

### 3. Generic / Slack / Discord Webhooks (Optional HMAC-SHA256 Signing)

```bash
export MSA_ALERT_WEBHOOK_URLS="https://hooks.slack.com/services/...,https://discord.com/api/webhooks/..."
export MSA_ALERT_WEBHOOK_SECRET="your-hmac-shared-secret"   # sends X-MSA-Signature: sha256=<hex>
export MSA_ALERT_COOLDOWN_S="300"                           # per-key dedup window (seconds)
export MSA_ROLL_ALERT_DAYS="3"                              # warn N days before contract roll
```

Every webhook POST sends a `schema: "msa-alert.v1"` JSON body containing Slack-compatible `text`, Discord-compatible `content`, and the full structured `alert` object (`id`, `ts`, `kind`, `severity`, `title`, `message`, `action`, `source`, `data`).

### 4. End-to-End Verification

```bash
# Inspect configured channels & registered APNs device count (all secrets masked)
curl -s http://127.0.0.1:8000/api/alerts/status | jq

# Trigger a live test alert across all configured webhooks, Telegram, and APNs devices
curl -s -X POST http://127.0.0.1:8000/api/alerts/test \
  -H "X-API-Key: $MSA_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"message":"Manual verification from CLI"}' | jq
```

You can also tap **Test Push** inside the iOS **Controls** tab or the web console's **Risk & Circuit Breaker** panel.
