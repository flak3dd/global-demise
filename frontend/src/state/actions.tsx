import { createContext, useCallback, useContext, useMemo, useRef, useState, type ReactNode } from "react";
import { ApiError, setToken, type ConnectionState } from "../api/client";
import type { ActionResult } from "../api/types";
import { consoleStore } from "./store";

export type ToastTone = "ok" | "error" | "info";
export interface Toast {
  id: number;
  tone: ToastTone;
  title: string;
  detail?: string;
}

interface PendingAuth {
  label: string;
  retry: () => void;
}

interface ActionsApi {
  /** Runs a control call. 401 → inline token prompt + retry; 409/other → toast with server detail. */
  run: (key: string, label: string, fn: () => Promise<ActionResult>) => Promise<boolean>;
  busy: ReadonlySet<string>;
  toasts: readonly Toast[];
  dismiss: (id: number) => void;
  notify: (t: Omit<Toast, "id">) => void;
  auth: PendingAuth | null;
  submitToken: (token: string) => void;
  cancelAuth: () => void;
  /** Ask for a token without a pending action (e.g. stream rejected). */
  requestToken: (reason: string) => void;
}

const Ctx = createContext<ActionsApi | null>(null);

export function ActionsProvider({ children }: { children: ReactNode }) {
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
  const [toasts, setToasts] = useState<readonly Toast[]>([]);
  const [auth, setAuth] = useState<PendingAuth | null>(null);
  const seq = useRef(0);

  const dismiss = useCallback((id: number) => setToasts((ts) => ts.filter((t) => t.id !== id)), []);

  const notify = useCallback(
    (t: Omit<Toast, "id">) => {
      const id = ++seq.current;
      setToasts((ts) => [...ts.slice(-3), { ...t, id }]);
      window.setTimeout(() => dismiss(id), t.tone === "error" ? 9000 : 4000);
    },
    [dismiss],
  );

  const run = useCallback(
    async (key: string, label: string, fn: () => Promise<ActionResult>): Promise<boolean> => {
      setBusy((b) => new Set(b).add(key));
      try {
        const res = await fn();
        notify({ tone: res.ok ? "ok" : "error", title: label, detail: res.message });
        return res.ok;
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          setAuth({ label, retry: () => void run(key, label, fn) });
        } else if (err instanceof ApiError) {
          notify({
            tone: "error",
            title: err.status === 409 ? `${label} — refused` : `${label} — HTTP ${err.status}`,
            detail:
              err.status === 405
                ? // Route fell through to the static-files mount: the backend process predates this control.
                  `${err.message} — endpoint missing on the running backend; restart it (e.g. \`make live\`) to pick it up.`
                : err.message,
          });
        } else {
          notify({
            tone: "error",
            title: `${label} — backend unreachable`,
            detail: err instanceof Error ? err.message : String(err),
          });
        }
        return false;
      } finally {
        setBusy((b) => {
          const n = new Set(b);
          n.delete(key);
          return n;
        });
      }
    },
    [notify],
  );

  const submitToken = useCallback(
    (token: string) => {
      setToken(token.trim());
      const pending = auth;
      setAuth(null);
      consoleStore.reconnect();
      pending?.retry();
    },
    [auth],
  );

  const cancelAuth = useCallback(() => setAuth(null), []);
  const requestToken = useCallback((reason: string) => setAuth({ label: reason, retry: () => undefined }), []);

  const value = useMemo<ActionsApi>(
    () => ({ run, busy, toasts, dismiss, notify, auth, submitToken, cancelAuth, requestToken }),
    [run, busy, toasts, dismiss, notify, auth, submitToken, cancelAuth, requestToken],
  );
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useActions(): ActionsApi {
  const v = useContext(Ctx);
  if (!v) throw new Error("useActions must be used inside <ActionsProvider>");
  return v;
}

export type { ConnectionState };
