import type {
  ActionResult,
  BarPoint,
  ConflictsResponse,
  EquityHistory,
  EventView,
  FillView,
  HealthResponse,
  NewsItemView,
  OutlookView,
  ServerMessage,
  StateSnapshot,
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

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body) headers.set("Content-Type", "application/json");
  const token = getToken();
  if (token) headers.set("X-API-Key", token);
  const res = await fetch(path, { ...init, headers });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = (await res.json()) as { detail?: unknown };
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* non-JSON error body */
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
};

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
