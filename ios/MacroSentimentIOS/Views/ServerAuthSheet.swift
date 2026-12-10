import SwiftUI
import UIKit

struct ServerAuthSheet: View {
    @ObservedObject var store: ConsoleStore
    @Environment(\.dismiss) private var dismiss

    @State private var selectedPresetID: String = ""
    @State private var consoleURLText: String = ""
    @State private var fleetURLText: String = ""
    @State private var tokenText: String = ""
    @State private var revealToken: Bool = false

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 14) {
                    // Presets Card
                    SurfaceCard(padding: 14, accentEdge: MSATheme.calm) {
                        Text("SERVER TARGET PRESET")
                            .font(.system(size: 10.5, weight: .bold))
                            .tracking(0.6)
                            .foregroundStyle(MSATheme.muted)

                        ForEach(ServerPreset.builtIn) { p in
                            let isChosen = (selectedPresetID == p.id)
                            Button {
                                selectedPresetID = p.id
                                consoleURLText = p.consoleBaseURL
                                fleetURLText = p.fleetBaseURL ?? ""
                                tokenText = KeychainStore.loadToken(for: p.keychainAccount)
                                MSAHaptics.selection()
                            } label: {
                                HStack {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(p.name)
                                            .font(.system(size: 13.5, weight: .bold))
                                            .foregroundStyle(MSATheme.text)
                                        Text(p.subtitle)
                                            .font(MSATheme.mono(10.5))
                                            .foregroundStyle(MSATheme.muted)
                                    }
                                    Spacer()
                                    Image(systemName: isChosen ? "checkmark.circle.fill" : "circle")
                                        .font(.system(size: 18))
                                        .foregroundStyle(isChosen ? MSATheme.calm : MSATheme.faint)
                                }
                                .padding(11)
                                .background(isChosen ? MSATheme.calm.opacity(0.12) : MSATheme.raised)
                                .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                                .overlay(
                                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                                        .strokeBorder(isChosen ? MSATheme.calm.opacity(0.55) : MSATheme.hair, lineWidth: 1)
                                )
                            }
                            .buttonStyle(.plain)
                        }
                    }

                    // Endpoint URLs
                    SurfaceCard(padding: 14) {
                        Text("ENDPOINT URLS")
                            .font(.system(size: 10.5, weight: .bold))
                            .tracking(0.6)
                            .foregroundStyle(MSATheme.muted)

                        VStack(alignment: .leading, spacing: 5) {
                            Text("MacroSentiment α Console URL (:8091 / :8000)")
                                .font(.system(size: 11.5, weight: .medium))
                                .foregroundStyle(MSATheme.text2)
                            TextField("http://100.67.13.78:8091", text: $consoleURLText)
                                .font(MSATheme.mono(12.5))
                                .textInputAutocapitalization(.never)
                                .autocorrectionDisabled()
                                .keyboardType(.URL)
                                .padding(10)
                                .background(MSATheme.raised)
                                .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                        }

                        VStack(alignment: .leading, spacing: 5) {
                            Text("GX10 Stack Fleet Dashboard URL (:8090, optional)")
                                .font(.system(size: 11.5, weight: .medium))
                                .foregroundStyle(MSATheme.text2)
                            TextField("http://100.67.13.78:8090", text: $fleetURLText)
                                .font(MSATheme.mono(12.5))
                                .textInputAutocapitalization(.never)
                                .autocorrectionDisabled()
                                .keyboardType(.URL)
                                .padding(10)
                                .background(MSATheme.raised)
                                .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                        }
                    }

                    // Operator Token (iOS Keychain)
                    SurfaceCard(padding: 14, accentEdge: MSATheme.anxiety) {
                        HStack {
                            Text("OPERATOR TOKEN (MSA_API_TOKEN)")
                                .font(.system(size: 10.5, weight: .bold))
                                .tracking(0.6)
                                .foregroundStyle(MSATheme.muted)
                            Spacer()
                            Text("iOS Keychain")
                                .font(MSATheme.mono(10, weight: .semibold))
                                .foregroundStyle(MSATheme.calm)
                        }

                        Text("Required on non-loopback servers (like GX10 Tailscale) to open the live WebSocket stream and operate trading switches.")
                            .font(.system(size: 11.5))
                            .foregroundStyle(MSATheme.muted)

                        HStack(spacing: 8) {
                            Group {
                                if revealToken {
                                    TextField("64-char hex MSA_API_TOKEN", text: $tokenText)
                                } else {
                                    SecureField("64-char hex MSA_API_TOKEN", text: $tokenText)
                                }
                            }
                            .font(MSATheme.mono(12))
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            .padding(10)
                            .background(MSATheme.raised)
                            .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))

                            Button {
                                if revealToken {
                                    revealToken = false
                                } else {
                                    Task {
                                        if await BiometricGate.authorize(reason: "Reveal saved MSA_API_TOKEN") {
                                            revealToken = true
                                        }
                                    }
                                }
                            } label: {
                                Image(systemName: revealToken ? "eye.slash.fill" : "eye.fill")
                                    .foregroundStyle(MSATheme.text2)
                                    .frame(width: 38, height: 38)
                                    .background(MSATheme.raised)
                                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                            }
                            .buttonStyle(.plain)
                        }

                        HStack(spacing: 8) {
                            Button {
                                if let clip = UIPasteboard.general.string {
                                    tokenText = clip.trimmingCharacters(in: .whitespacesAndNewlines)
                                    MSAHaptics.selection()
                                }
                            } label: {
                                Label("Paste Clipboard", systemImage: "doc.on.clipboard")
                                    .font(.system(size: 12, weight: .semibold))
                                    .padding(.horizontal, 11)
                                    .padding(.vertical, 7)
                                    .background(MSATheme.raised2)
                                    .clipShape(Capsule())
                            }
                            .buttonStyle(.plain)

                            if !tokenText.isEmpty {
                                Button {
                                    tokenText = ""
                                } label: {
                                    Text("Clear")
                                        .font(.system(size: 12, weight: .semibold))
                                        .foregroundStyle(MSATheme.negative)
                                        .padding(.horizontal, 11)
                                        .padding(.vertical, 7)
                                        .background(MSATheme.negative.opacity(0.14))
                                        .clipShape(Capsule())
                                }
                                .buttonStyle(.plain)
                            }
                            Spacer()
                        }
                    }

                    Button {
                        saveAndConnect()
                    } label: {
                        Text("Save & Connect")
                            .font(.system(size: 15, weight: .bold))
                            .foregroundStyle(MSATheme.bg)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 13)
                            .background(MSATheme.calm)
                            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                    }
                    .buttonStyle(.plain)
                }
                .padding(14)
            }
            .background(MSATheme.bg.ignoresSafeArea())
            .navigationTitle("Server & Operator Auth")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Close") { dismiss() }
                }
            }
            .onAppear {
                selectedPresetID = store.preset.id
                consoleURLText = store.preset.consoleBaseURL
                fleetURLText = store.preset.fleetBaseURL ?? ""
                tokenText = store.apiToken
            }
        }
        .preferredColorScheme(.dark)
    }

    private func saveAndConnect() {
        let cleanConsole = consoleURLText.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanFleet = fleetURLText.trimmingCharacters(in: .whitespacesAndNewlines)

        let builtPreset: ServerPreset
        if let match = ServerPreset.builtIn.first(where: { $0.id == selectedPresetID && $0.consoleBaseURL == cleanConsole && ($0.fleetBaseURL ?? "") == cleanFleet }) {
            builtPreset = match
        } else {
            builtPreset = ServerPreset(
                id: "custom",
                name: "Custom Endpoint",
                subtitle: cleanConsole,
                consoleBaseURL: cleanConsole,
                fleetBaseURL: cleanFleet.isEmpty ? nil : cleanFleet
            )
        }
        store.applyServerConfiguration(newPreset: builtPreset, newToken: tokenText)
        dismiss()
    }
}
