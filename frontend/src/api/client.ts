import type {
  ActionResult,
  AlertsStatusResponse,
  AlertTestResponse,
  BarPoint,
  BurnInPreMarketResponse,
  BurnInStatusResponse,
  ConflictsResponse,
  EquityHistory,
  EventView,
  FillView,
  HealthResponse,
  NewsItemView,
  OutlookView,
  PilotStatusResponse,
  ProfileUpdates,
  PublicLeaderboardResponse,
  ServerMessage,
  SleevesResponse,
  StateSnapshot,
  StrategyBacktestResponse,
  StrategyDetailResponse,
  StrategyListResponse,
  StrategySchemaBundle,
  StrategyShadowDeployResponse,
  StrategyValidateResponse,
  TickPoint,
  TradeView,
} from "./types";

// Optional operator token (backend MSA_API_TOKEN). Stored locally, sent as X-API-Key / ?token=.
const TOKEN_KEY = "msa.apiToken";
export const getToken = (): string => localStorage.getItem(TOKEN_KEY) ?? "";
export const setToken = (t: string): void => {
  if (t) localStorage.setItem(TOKEN_KEY, t);
  else localStorage.removeItem(TOKEN_KEY);
};

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

/** Extract a human-readable message from a FastAPI-style error body ({detail: str | [{msg}] | {...}}). */
function errorDetail(body: unknown): string | null {
  if (body === null || typeof body !== "object") return typeof body === "string" ? body : null;
  const b = body as { detail?: unknown; message?: unknown };
  const d = b.detail ?? b.message;
  if (d === undefined || d === null) return null;
  if (typeof d === "string") return d;
  if (Array.isArray(d)) {
    const parts = d.map((x) => {
      if (x && typeof x === "object" && "msg" in x) {
        const loc = Array.isArray((x as { loc?: unknown }).loc) ? (x as { loc: unknown[] }).loc.slice(1).join(".") : "";
        return `${loc ? `${loc}: ` : ""}${String((x as { msg: unknown }).msg)}`;
      }
      return typeof x === "string" ? x : JSON.stringify(x);
    });
    return parts.join("; ");
  }
  return JSON.stringify(d);
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body) headers.set("Content-Type", "application/json");
  const token = getToken();
  if (token) headers.set("X-API-Key", token);
  const res = await fetch(path, { ...init, headers });
  if (!res.ok) {
    let detail = res.statusText || `HTTP ${res.status}`;
    try {
      const text = await res.text();
      if (text) {
        try {
          detail = errorDetail(JSON.parse(text) as unknown) ?? detail;
        } catch {
          /* non-JSON error body (e.g. static-files 405 / proxy page): keep a short plain-text excerpt */
          const plain = text.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim();
          if (plain) detail = plain.slice(0, 200);
        }
      }
    } catch {
      /* body unreadable */
    }
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as T;
}

const post = <T = ActionResult>(path: string, body?: unknown) =>
  request<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

export const api = {
  health: () => request<HealthResponse>("/api/health"),
  state: () => request<StateSnapshot>("/api/state"),
  history: (root?: string, limit = 600) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (root) params.set("root", root);
    return request<BarPoint[]>(`/api/history?${params.toString()}`);
  },
  ticks: (root?: string, limit = 1500) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (root) params.set("root", root);
    return request<TickPoint[]>(`/api/ticks?${params.toString()}`);
  },
  fills: (root?: string, limit = 400) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (root) params.set("root", root);
    return request<FillView[]>(`/api/fills?${params.toString()}`);
  },
  events: (limit = 200) => request<EventView[]>(`/api/events?limit=${limit}`),
  /** Whole-run account equity curve (+ twin ledgers), min/max downsampled server-side. */
  equity: (maxPoints = 2000) => request<EquityHistory>(`/api/equity?max_points=${maxPoints}`),
  trades: (limit = 200) => request<TradeView[]>(`/api/trades?limit=${limit}`),
  news: (limit = 40) => request<NewsItemView[]>(`/api/news?limit=${limit}`),
  /** GROK World — CFR conflicts ⨝ live sentiment, conflict-channel ΔF and live headlines per market. */
  conflicts: () => request<ConflictsResponse>("/api/conflicts"),
  outlook: (root: string) => request<OutlookView>(`/api/outlook/${encodeURIComponent(root.toUpperCase())}`),
  alertsStatus: () => request<AlertsStatusResponse>("/api/alerts/status"),
  sendTestAlert: (message?: string) =>
    post<AlertTestResponse>("/api/alerts/test", message ? { message } : {}),

  pilotStatus: () => request<PilotStatusResponse>("/api/pilot"),
  burninStatus: () => request<BurnInStatusResponse>("/api/burnin"),
  burninStart: (operator = "operator", sandbox = "ibkr_paper") =>
    post<BurnInStatusResponse & { ok: boolean }>("/api/burnin/start", { operator, sandbox }),
  burninPremarket: (sessionDate: string) =>
    post<BurnInPreMarketResponse>("/api/burnin/premarket", { session_date: sessionDate }),
  burninReport: (signer = "operator") =>
    post<{ sha256: string; signature_mode: string; summary: BurnInStatusResponse }>("/api/burnin/report", {
      signer,
    }),

  start: () => post("/api/engine/start"),
  pause: () => post("/api/engine/pause"),
  setSpeed: (barIntervalS: number) => post("/api/engine/speed", { bar_interval_s: barIntervalS }),
  flatten: () => post("/api/engine/flatten"),
  kill: () => post("/api/engine/kill"),

  /** Requires explicit operator acknowledgement ("RESET"), reviewer & audit note. */
  resetBreaker: (note = "", reviewer = "operator") =>
    post("/api/breaker/reset", { confirm: "RESET", reviewer: reviewer || "operator", note }),

  setHypothesis: (id: string, enabled: boolean) =>
    post(`/api/hypotheses/${encodeURIComponent(id)}`, { enabled }),

  selectCommodity: (root: string) =>
    post("/api/commodities/select", { root: root.toUpperCase() }),

  setCommodityActive: (root: string, active: boolean) =>
    post(`/api/commodities/${encodeURIComponent(root.toUpperCase())}`, { active }),

  /** Adjust live strategy-profile parameters (console sliders); applies from the next sizing decision. */
  setProfile: (updates: ProfileUpdates) => post("/api/profile", updates),

  /** Restore the running profile's preset values (MSA_STRATEGY_PROFILE + MSA_* env overrides). */
  resetProfile: () => post("/api/profile/reset"),

  /** Switch the running base strategy-profile preset (`balanced` | `active` | `patient`) at runtime. */
  setProfilePreset: (profile: "balanced" | "active" | "patient") =>
    post("/api/profile/preset", { profile }),

  /** Set the 100-point parameter influence budget (weight sliders; Σ must stay ≤ 100). */
  setProfileWeights: (weights: Record<string, number>, rebalance = false, locked: string[] = []) =>
    post("/api/profile/weights", { weights, rebalance, locked }),

  /** Return the influence budget to the uniform split (the profile exactly as configured). */
  resetProfileWeights: () => post("/api/profile/weights/reset"),

  // ---- Declarative Strategy Manifests & Isolated Shadow Sleeves -----------------------------
  strategySchema: () => request<StrategySchemaBundle>("/api/strategies/schema"),
  strategies: () => request<StrategyListResponse>("/api/strategies"),
  strategyDetail: (strategyId: string) =>
    request<StrategyDetailResponse>(`/api/strategies/${encodeURIComponent(strategyId)}`),
  validateStrategy: (manifest: string | Record<string, unknown>, format: "yaml" | "json" | "auto" = "auto") =>
    post<StrategyValidateResponse>("/api/strategies/validate", { manifest, format }),
  deployStrategyShadow: (
    manifest: string | Record<string, unknown>,
    riskScale = 1.0,
    format: "yaml" | "json" | "auto" = "auto",
  ) => post<StrategyShadowDeployResponse>("/api/strategies/shadow", { manifest, format, risk_scale: riskScale }),
  backtestStrategy: (opts: {
    manifest: string | Record<string, unknown>;
    format?: "yaml" | "json" | "auto";
    starting_equity?: number;
    margin_model?: "cfd" | "cme";
    fractional?: boolean;
    walk_forward?: boolean;
    n_folds?: number;
  }) =>
    post<StrategyBacktestResponse>("/api/strategies/backtest", {
      format: "auto",
      starting_equity: 10_000,
      margin_model: "cfd",
      fractional: true,
      walk_forward: false,
      n_folds: 5,
      ...opts,
    }),
  sleeves: () => request<SleevesResponse>("/api/sleeves"),
  retireSleeve: (sleeveId: string, reason = "operator_retire") =>
    post<{ ok: boolean; sleeve: Record<string, unknown> }>(
      `/api/sleeves/${encodeURIComponent(sleeveId)}/retire`,
      { reason },
    ),
};

/** Optional direct client for a decoupled Public Strategy Arm instance (e.g. http://127.0.0.1:8010). */
export function createPublicArmClient(baseUrl: string, apiKey = "") {
  const root = baseUrl.replace(/\/+$/, "");
  const call = async <T>(path: string, init: RequestInit = {}): Promise<T> => {
    const headers = new Headers(init.headers);
    if (init.body) headers.set("Content-Type", "application/json");
    if (apiKey.trim()) headers.set("Authorization", `Bearer ${apiKey.trim()}`);
    const res = await fetch(`${root}${path}`, { ...init, headers });
    if (!res.ok) {
      let detail = res.statusText || `HTTP ${res.status}`;
      try {
        const parsed = (await res.json()) as unknown;
        detail = errorDetail(parsed) ?? detail;
      } catch {
        /* ignore non-JSON body */
      }
      throw new ApiError(res.status, detail);
    }
    return (await res.json()) as T;
  };
  return {
    health: () => call<Record<string, unknown>>("/public/health"),
    schema: () => call<StrategySchemaBundle>("/public/schema"),
    leaderboard: () => call<PublicLeaderboardResponse>("/public/leaderboard"),
    validate: (manifest: string, format: "yaml" | "json" | "auto" = "auto") =>
      call<StrategyValidateResponse>("/public/validate", {
        method: "POST",
        body: JSON.stringify({ manifest, format }),
      }),
    publish: (manifest: string, changeNote = "Published from Strategy Studio", visibility: "public" | "unlisted" = "public") =>
      call<{ ok: boolean; strategy: Record<string, unknown> }>("/public/strategies", {
        method: "POST",
        body: JSON.stringify({ manifest, format: "yaml", visibility, change_note: changeNote }),
      }),
    update: (strategyId: string, manifest: string, changeNote = "Updated from Strategy Studio") =>
      call<{ ok: boolean; strategy: Record<string, unknown> }>(`/public/strategies/${encodeURIComponent(strategyId)}`, {
        method: "PUT",
        body: JSON.stringify({ manifest, format: "yaml", change_note: changeNote }),
      }),
    submitBacktest: (strategyId: string, tier: "10k_cfd" | "10k_cme" | "250k_cme_whole", walkForward = false, sync = true) =>
      call<{ ok: boolean; job: Record<string, unknown> }>(
        `/public/strategies/${encodeURIComponent(strategyId)}/backtest`,
        {
          method: "POST",
          body: JSON.stringify({ tier, walk_forward: walkForward, sync }),
        },
      ),
    deployShadow: (strategyId: string, riskScale = 1.0) =>
      call<Record<string, unknown>>(`/public/strategies/${encodeURIComponent(strategyId)}/shadow`, {
        method: "POST",
        body: JSON.stringify({ risk_scale: riskScale }),
      }),
  };
}

export type ConnectionState = "connecting" | "open" | "closed";

/**
 * WebSocket stream with exponential-backoff reconnect.
 * Returns a disposer. On every (re)connect the server sends a `hello` with the full StateSnapshot.
 */
export function connectStream(
  onMessage: (msg: ServerMessage) => void,
  onConnection: (state: ConnectionState) => void,
): () => void {
  let ws: WebSocket | null = null;
  let retry = 0;
  let timer: number | undefined;
  let disposed = false;

  const open = () => {
    if (disposed) return;
    onConnection("connecting");
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const token = getToken();
    const qs = token ? `?token=${encodeURIComponent(token)}` : "";
    ws = new WebSocket(`${proto}://${location.host}/ws${qs}`);
    ws.onopen = () => {
      retry = 0;
      onConnection("open");
    };
    ws.onmessage = (ev) => {
      try {
        onMessage(JSON.parse(ev.data as string) as ServerMessage);
      } catch (err) {
        console.error("bad stream message", err);
      }
    };
    ws.onclose = () => {
      onConnection("closed");
      if (disposed) return;
      const delay = Math.min(10_000, 500 * 2 ** retry++);
      timer = window.setTimeout(open, delay);
    };
  };

  open();
  return () => {
    disposed = true;
    window.clearTimeout(timer);
    ws?.close();
  };
}
