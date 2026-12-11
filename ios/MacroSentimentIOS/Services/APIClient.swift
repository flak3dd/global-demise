import Foundation

enum APIError: LocalizedError, Sendable {
    case invalidURL(String)
    case unauthorized(String)
    case httpStatus(Int, String)
    case transport(String)
    case decode(String)

    var errorDescription: String? {
        switch self {
        case .invalidURL(let raw):
            return "Invalid server URL: \(raw)"
        case .unauthorized(let msg):
            return msg.isEmpty ? "Operator API token required (401)" : msg
        case .httpStatus(let code, let detail):
            return detail.isEmpty ? "HTTP \(code)" : "HTTP \(code): \(detail)"
        case .transport(let msg):
            return msg
        case .decode(let msg):
            return "Response decode error: \(msg)"
        }
    }
}

struct APIClient: Sendable {
    let baseURL: URL
    let fleetURL: URL?
    let pumpURL: URL?
    let apiToken: String

    private static let session: URLSession = {
        let cfg = URLSessionConfiguration.default
        cfg.timeoutIntervalForRequest = 12
        cfg.timeoutIntervalForResource = 25
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        return URLSession(configuration: cfg)
    }()

    // MARK: - Core Read Endpoints

    func health() async throws -> HealthResponse {
        try await get("/api/health")
    }

    func state() async throws -> StateSnapshot {
        try await get("/api/state")
    }

    func equity(maxPoints: Int = 1200) async throws -> EquityHistory {
        try await get("/api/equity", query: [URLQueryItem(name: "max_points", value: "\(maxPoints)")])
    }

    func history(root: String, limit: Int = 240) async throws -> [BarPoint] {
        try await get("/api/history", query: [
            URLQueryItem(name: "root", value: root.uppercased()),
            URLQueryItem(name: "limit", value: "\(limit)"),
        ])
    }

    func ticks(root: String, limit: Int = 500) async throws -> [TickPoint] {
        do {
            return try await get("/api/ticks", query: [
                URLQueryItem(name: "root", value: root.uppercased()),
                URLQueryItem(name: "limit", value: "\(limit)"),
            ])
        } catch APIError.httpStatus(404, _) {
            return []
        }
    }

    func fills(root: String? = nil, limit: Int = 200) async throws -> [FillView] {
        var q = [URLQueryItem(name: "limit", value: "\(limit)")]
        if let root, !root.isEmpty {
            q.append(URLQueryItem(name: "root", value: root.uppercased()))
        }
        do {
            return try await get("/api/fills", query: q)
        } catch APIError.httpStatus(404, _) {
            return []
        }
    }

    func events(limit: Int = 120) async throws -> [EventView] {
        try await get("/api/events", query: [URLQueryItem(name: "limit", value: "\(limit)")])
    }

    func trades(limit: Int = 120) async throws -> [TradeView] {
        try await get("/api/trades", query: [URLQueryItem(name: "limit", value: "\(limit)")])
    }

    func conflicts() async throws -> ConflictsResponse {
        try await get("/api/conflicts")
    }

    func outlook(root: String) async throws -> OutlookView? {
        do {
            return try await get("/api/outlook/\(root.uppercased())")
        } catch APIError.httpStatus(404, _) {
            return nil
        }
    }

    // MARK: - GX10 Fleet (:8090), Pump.fun (:8092) & Sentinel Endpoints

    func fleetResults() async throws -> FleetResponse {
        guard let fleetURL else {
            throw APIError.invalidURL("No GX10 Fleet URL configured")
        }
        let req = try buildRequest(base: fleetURL, path: "/api/results", method: "GET", query: [], body: Optional<Data>.none, includeAuth: false)
        return try await execute(req)
    }

    func pumpStats() async throws -> PumpStatsResponse {
        guard let pumpURL else {
            throw APIError.invalidURL("No Pump.fun Analytics URL configured")
        }
        let req = try buildRequest(base: pumpURL, path: "/api/stats", method: "GET", query: [], body: Optional<Data>.none, includeAuth: false)
        return try await execute(req)
    }

    func pumpTrades(mode: String = "", limit: Int = 40) async throws -> PumpTradesResponse {
        guard let pumpURL else {
            throw APIError.invalidURL("No Pump.fun Analytics URL configured")
        }
        var q = [URLQueryItem(name: "limit", value: "\(limit)")]
        if !mode.isEmpty && mode != "all" {
            q.append(URLQueryItem(name: "mode", value: mode))
        }
        let req = try buildRequest(base: pumpURL, path: "/api/paper/trades", method: "GET", query: q, body: Optional<Data>.none, includeAuth: false)
        return try await execute(req)
    }

    func sentinelStatus() async throws -> SentinelStatusResponse? {
        do {
            return try await get("/api/sentinel")
        } catch APIError.httpStatus(404, _) {
            return nil
        }
    }

    // MARK: - Guarded Operator Control Endpoints

    func startEngine() async throws -> ActionResult {
        try await post("/api/engine/start")
    }

    func pauseEngine() async throws -> ActionResult {
        try await post("/api/engine/pause")
    }

    func flatten() async throws -> ActionResult {
        try await post("/api/engine/flatten")
    }

    func kill() async throws -> ActionResult {
        try await post("/api/engine/kill")
    }

    func resetBreaker(reviewer: String, note: String) async throws -> ActionResult {
        struct Payload: Encodable {
            let confirm = "RESET"
            let reviewer: String
            let note: String
        }
        return try await post("/api/breaker/reset", payload: Payload(reviewer: reviewer, note: note))
    }

    func setHypothesis(id: String, enabled: Bool) async throws -> ActionResult {
        struct Payload: Encodable { let enabled: Bool }
        let escaped = id.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? id
        return try await post("/api/hypotheses/\(escaped)", payload: Payload(enabled: enabled))
    }

    func selectCommodity(root: String) async throws -> ActionResult {
        struct Payload: Encodable { let root: String }
        return try await post("/api/commodities/select", payload: Payload(root: root.uppercased()))
    }

    func setCommodityActive(root: String, active: Bool) async throws -> ActionResult {
        struct Payload: Encodable { let active: Bool }
        return try await post("/api/commodities/\(root.uppercased())", payload: Payload(active: active))
    }

    func updateProfile(fields: [String: Double?]) async throws -> ActionResult {
        var jsonObj: [String: Any] = [:]
        for (k, v) in fields {
            jsonObj[k] = v as Any? ?? NSNull()
        }
        let body = try JSONSerialization.data(withJSONObject: jsonObj)
        let req = try buildRequest(base: baseURL, path: "/api/profile", method: "POST", query: [], body: body, includeAuth: true)
        return try await execute(req)
    }

    func resetProfile() async throws -> ActionResult {
        try await post("/api/profile/reset")
    }

    func setProfilePreset(_ profile: String) async throws -> ActionResult {
        struct Payload: Encodable { let profile: String }
        return try await post("/api/profile/preset", payload: Payload(profile: profile))
    }

    func setProfileWeights(_ weights: [String: Double], rebalance: Bool = false, locked: [String] = []) async throws -> ActionResult {
        struct Payload: Encodable {
            let weights: [String: Double]
            let rebalance: Bool
            let locked: [String]
        }
        return try await post("/api/profile/weights", payload: Payload(weights: weights, rebalance: rebalance, locked: locked))
    }

    func resetProfileWeights() async throws -> ActionResult {
        try await post("/api/profile/weights/reset")
    }

    // MARK: - Push Alerting (APNs Device Registration & Server Test)

    func registerAlertDevice(
        deviceToken: String,
        bundleId: String,
        sandbox: Bool,
        deviceName: String,
        enabledKinds: [String]
    ) async throws -> AlertDeviceRegisterResponse {
        struct Payload: Encodable {
            let device_token: String
            let bundle_id: String
            let sandbox: Bool
            let device_name: String
            let enabled_kinds: [String]
        }
        return try await post(
            "/api/alerts/devices",
            payload: Payload(
                device_token: deviceToken,
                bundle_id: bundleId,
                sandbox: sandbox,
                device_name: deviceName,
                enabled_kinds: enabledKinds
            )
        )
    }

    func sendServerTestAlert(message: String = "Test push triggered from MacroSentiment iOS.") async throws -> AlertTestResponse {
        struct Payload: Encodable { let message: String }
        return try await post("/api/alerts/test", payload: Payload(message: message))
    }

    // MARK: - Stage 1 Pilot & 20-Session IBKR Paper Burn-In

    func pilotStatus() async throws -> PilotStatusView {
        try await get("/api/pilot")
    }

    func burninStatus() async throws -> BurnInStatusView {
        try await get("/api/burnin")
    }

    func startBurnIn(operatorName: String = "ios_operator", sandbox: String = "ibkr_paper") async throws -> BurnInStatusView {
        struct Payload: Encodable {
            let `operator`: String
            let sandbox: String
        }
        return try await post("/api/burnin/start", payload: Payload(operator: operatorName, sandbox: sandbox))
    }

    func runBurnInPremarket(sessionDate: String) async throws -> BurnInPreMarketResponse {
        struct Payload: Encodable { let session_date: String }
        return try await post("/api/burnin/premarket", payload: Payload(session_date: sessionDate))
    }

    func generateBurnInReport(signer: String = "ios_operator") async throws -> BurnInReportResponse {
        struct Payload: Encodable { let signer: String }
        return try await post("/api/burnin/report", payload: Payload(signer: signer))
    }

    // MARK: - Request Builders

    private func get<T: Decodable>(_ path: String, query: [URLQueryItem] = []) async throws -> T {
        let req = try buildRequest(base: baseURL, path: path, method: "GET", query: query, body: nil, includeAuth: true)
        return try await execute(req)
    }

    private func post<T: Decodable>(_ path: String) async throws -> T {
        let req = try buildRequest(base: baseURL, path: path, method: "POST", query: [], body: nil, includeAuth: true)
        return try await execute(req)
    }

    private func post<P: Encodable, T: Decodable>(_ path: String, payload: P) async throws -> T {
        let body = try JSONEncoder().encode(payload)
        let req = try buildRequest(base: baseURL, path: path, method: "POST", query: [], body: body, includeAuth: true)
        return try await execute(req)
    }

    private func buildRequest(
        base: URL,
        path: String,
        method: String,
        query: [URLQueryItem],
        body: Data?,
        includeAuth: Bool
    ) throws -> URLRequest {
        guard var comps = URLComponents(url: base, resolvingAgainstBaseURL: false) else {
            throw APIError.invalidURL(base.absoluteString)
        }
        let basePath = comps.path.hasSuffix("/") ? String(comps.path.dropLast()) : comps.path
        comps.path = basePath + (path.hasPrefix("/") ? path : "/" + path)
        if !query.isEmpty {
            comps.queryItems = query
        }
        guard let url = comps.url else {
            throw APIError.invalidURL(base.absoluteString + path)
        }

        var req = URLRequest(url: url)
        req.httpMethod = method
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        if let body {
            req.httpBody = body
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let trimmedToken = apiToken.trimmingCharacters(in: .whitespacesAndNewlines)
        if includeAuth && !trimmedToken.isEmpty {
            req.setValue(trimmedToken, forHTTPHeaderField: "X-API-Key")
        }
        return req
    }

    private func execute<T: Decodable>(_ req: URLRequest) async throws -> T {
        let data: Data
        let resp: URLResponse
        do {
            (data, resp) = try await Self.session.data(for: req)
        } catch {
            throw APIError.transport(error.localizedDescription)
        }

        guard let http = resp as? HTTPURLResponse else {
            throw APIError.transport("Non-HTTP response from server")
        }

        if !(200...299).contains(http.statusCode) {
            let detail = Self.extractErrorDetail(from: data) ?? HTTPURLResponse.localizedString(forStatusCode: http.statusCode)
            if http.statusCode == 401 || http.statusCode == 403 {
                throw APIError.unauthorized(detail)
            }
            throw APIError.httpStatus(http.statusCode, detail)
        }

        do {
            return try JSONDecoder().decode(T.self, from: data)
        } catch {
            throw APIError.decode(error.localizedDescription)
        }
    }

    static func extractErrorDetail(from data: Data) -> String? {
        guard !data.isEmpty else { return nil }
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let detail = obj["detail"] {
            if let s = detail as? String { return s }
            // FastAPI 422 validation errors: [{"loc": [...], "msg": "...", "type": "..."}]
            if let arr = detail as? [[String: Any]] {
                let msgs = arr.compactMap { item -> String? in
                    guard let msg = item["msg"] as? String else { return nil }
                    if let loc = item["loc"] as? [Any], let last = loc.last {
                        return "\(last): \(msg)"
                    }
                    return msg
                }
                if !msgs.isEmpty { return msgs.joined(separator: "; ") }
            }
            if let dict = detail as? [String: Any], let msg = (dict["message"] ?? dict["msg"]) as? String {
                return msg
            }
            return "\(detail)"
        }
        return String(data: data.prefix(200), encoding: .utf8)
    }
}

extension APIError {
    /// HTTP status code when the server answered with a non-2xx response.
    var statusCode: Int? {
        switch self {
        case .httpStatus(let code, _): return code
        case .unauthorized: return 401
        default: return nil
        }
    }

    /// The server's `detail` message (falls back to the localized description for transport errors).
    var serverDetail: String {
        switch self {
        case .httpStatus(let code, let detail):
            return detail.isEmpty ? HTTPURLResponse.localizedString(forStatusCode: code) : detail
        case .unauthorized(let detail):
            return detail.isEmpty ? "Operator API token required" : detail
        default:
            return errorDescription ?? "Request failed"
        }
    }
}
